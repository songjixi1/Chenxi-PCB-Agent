"""原生 CBB 增量放置后，核对获批非空宿主归档中已存在的物理图元。"""

from collections import Counter
from dataclasses import replace
from typing import Any

from eda_agent.eda_adapter.cbb_archive import _extract_device_refs, _map_pcb_net
from eda_agent.eda_adapter.cbb_live import (
    ReceiverProjectRef,
    _document_signature,
    _editor_hash,
    _is_default_sch_canvas,
    _is_pcb_ui_pref,
)
from eda_agent.eda_adapter.content import design_digest
from eda_agent.eda_adapter.pcb import _pad_net
from eda_agent.eda_adapter.pin_geometry import native_pin
from eda_agent.eda_adapter.records import Atom, Document, required_text
from eda_agent.eda_adapter.schematic import Finding, SchematicSnapshot, Segment, inspect_export
from eda_agent.eda_adapter.symbols import bind_pins

from .historical_source import MAX_ARCHIVE_BYTES, _meta, host_pcbs
from .local_inventory import local_point
from .stage1_readback import _digest, _pages


def _scope(snapshot: SchematicSnapshot, ref: ReceiverProjectRef) -> dict[str, Document]:
    pages = _pages(snapshot, ref)
    hosts = host_pcbs(snapshot.documents)
    if len(hosts) != 1 or hosts[0].uuid != ref.pcb_doc_uuid or _meta(hosts[0]).get("parent") != "":
        raise ValueError("归档宿主主板不唯一或与接收身份不符")
    docs = {d.uuid: d for d in snapshot.documents}
    ids = {ref.board_uuid, ref.schematic_uuid, ref.pcb_doc_uuid, *pages}
    # 同 UUID 的封装仍可能被替换。仅纳入宿主实际引用的库定义，不能混入定义板。
    refs = {
        (key.upper(), value)
        for uid in ids
        for row in docs[uid].records
        if row.kind == "ATTR"
        and isinstance(key := row.data.get("key"), str)
        and key in ("Device", "Symbol", "Footprint")
        and isinstance(value := row.data.get("value"), str)
        and value
    }
    for kind, uid in tuple(refs):
        if kind == "DEVICE" and uid in docs:
            symbol, footprint, _ = _extract_device_refs(docs[uid])
            if symbol:
                refs.add(("SYMBOL", symbol))
            if footprint:
                refs.add(("FOOTPRINT", footprint))
    for kind, uid in refs:
        if uid not in docs or docs[uid].kind != kind:
            raise ValueError("宿主引用的器件、符号或封装定义缺失")
        ids.add(uid)
    return {uid: docs[uid] for uid in sorted(ids)}


def _records(doc: Document) -> dict[str, Atom]:
    return {
        row.local_id: row
        for row in (*doc.records, *doc.tombstones)
        if row.deleted
        or not (
            (doc.kind == "PCB" and _is_pcb_ui_pref(row))
            or (doc.kind == "SCH_PAGE" and _is_default_sch_canvas(row))
        )
    }


def _check_wire_contacts(snapshot: SchematicSnapshot, page: str, added: dict[str, Atom]) -> None:
    """接入按命名网核准。新增线组必须有新件引脚，不能借旧线段形成额外接点。"""
    sheet = next(s for s in snapshot.sheets if s.document.uuid == page)
    pins = set()
    for binding in bind_pins(snapshot):
        item = binding.instance
        if binding.page != page or item.source.local_id not in added or not item.uid:
            continue
        for pin in binding.pins:
            x, y, _ = native_pin(item.source.data, pin.source.data)
            pins.add(local_point((x * 10, -y * 10)))

    old: list[Segment] = []
    new: list[Segment] = []
    for group in sheet.groups:
        segments = [
            replace(s, start_mil=local_point(s.start_mil), end_mil=local_point(s.end_mil))
            for s in group.segments
        ]
        if group.source.local_id not in added:
            old.extend(segments)
        else:
            if not any(s.start_mil in pins or s.end_mil in pins for s in segments):
                raise ValueError(f"新增线组没有本页新增器件引脚端点：{group.source.local_id}")
            new.extend(segments)

    # 只检查端点落线，允许两个线段内部交叉。两个方向都查，避免漏掉反向 T 接。
    old_ends = {p for s in old for p in (s.start_mil, s.end_mil)}
    new_ends = {p for s in new for p in (s.start_mil, s.end_mil)}
    if any(s.contains(p) for p in pins | new_ends for s in old) or any(
        s.contains(p) for p in old_ends for s in new
    ):
        raise ValueError("新增引脚或线组接触既有宿主导线")


def _check_additions(doc: Document, added: dict[str, Atom], snapshot: SchematicSnapshot) -> None:
    """器件差集与电气连接由端点校验负责；此处禁止新增图元附着到旧器件或旧线组。"""
    parts = {r.local_id for r in added.values() if r.kind == "COMPONENT"}
    wires = {r.local_id for r in added.values() if r.kind == "WIRE"}
    groups = {r.local_id for r in added.values() if r.kind == "GROUP"}
    pad_nets: set[str] = set()
    if doc.kind == "PCB":
        findings: list[Finding] = []
        for row in added.values():
            if row.kind == "PAD_NET":
                pad = _pad_net(row, findings)
                if pad.component_id not in parts or pad.net is None or findings:
                    raise ValueError("新增焊盘不属于新增器件或网络缺证")
                # 原生 NET 键可能统一大写。PAD_NET 与双网表仍需逐字相符。
                pad_nets.update((pad.net, pad.net.upper()))
    for row in added.values():
        kind, data = row.kind, row.data
        if not row.deleted and doc.kind in ("PCB", "SCH_PAGE"):
            group_fields = ("groupId", "parentId") if kind == "GROUP" else ("groupId",)
            for key in group_fields:
                group = data.get(key)
                if group is None or group == "" or (type(group) is int and group == 0):
                    continue
                if not isinstance(group, str) or group not in groups:
                    raise ValueError(f"新增图元挂靠既有或未知分组：{kind} {row.local_id}")
            if kind in ("COMPONENT", "GROUP"):
                continue
            if kind == "ATTR":
                parent = required_text(data, "parentId", row.line)
                if parent in parts or (doc.kind == "SCH_PAGE" and parent in wires):
                    continue
            if doc.kind == "PCB":
                if kind == "PAD_NET" or (kind == "NET" and _map_pcb_net(row, {})[0] in pad_nets):
                    continue
            elif (
                kind in ("WIRE", "RECT", "TEXT")  # 原生放置及模块框、标题和摘要
                or (kind == "LINE" and required_text(data, "lineGroup", row.line) in wires)
            ):
                continue
        raise ValueError(f"宿主 {doc.kind} 出现未授权新增图元：{kind} {row.local_id}")
    if doc.kind == "SCH_PAGE" and (wires or parts):
        _check_wire_contacts(snapshot, doc.uuid, added)


def verify_host_preservation(
    baseline: bytes,
    current: bytes | None,
    *,
    receiver: ReceiverProjectRef,
    importing: bool = False,
    syncing: bool = False,
    prior_tickets: dict[str, int] | None = None,
) -> dict[str, Any]:
    """同步和独立重开均须对照同一份已核验摘要的宿主基线。只读内存，缺证即拒绝。"""
    if not baseline or not current:
        raise ValueError("缺少宿主基线或实测归档")
    source = inspect_export(baseline, max_bytes=MAX_ARCHIVE_BYTES)
    actual = inspect_export(current, max_bytes=MAX_ARCHIVE_BYTES)
    before, after = _scope(source, receiver), _scope(actual, receiver)
    if (importing and (prior_tickets is not None or syncing)) or (
        syncing and prior_tickets is None
    ):
        raise ValueError("导入与同步的宿主票号基线不符")
    tickets: dict[str, int] = {}
    materialized: dict[str, list[int]] = {}
    kept: Counter[str] = Counter()
    added: Counter[str] = Counter()
    hashes = []
    for uid, doc in before.items():
        if uid not in after or after[uid].kind != doc.kind:
            raise ValueError(f"既有宿主文档缺失或类型改变：{doc.kind} {uid}")
        if _editor_hash(doc.head) != _editor_hash(after[uid].head):
            raise ValueError(f"既有宿主文档头改变：{doc.kind} {uid}")
        original, remaining = _records(doc), _records(after[uid])
        preserved = []
        for key, row in original.items():
            now = remaining.pop(key, None)
            digest = _editor_hash(row)
            if now is None or _editor_hash(now) != digest:
                raise ValueError(f"既有宿主 {doc.kind} 图元缺失或改变：{row.kind} {key}")
            if "firstTicket" in now.header:
                token = _digest([uid, row.kind, key])
                first = now.header["firstTicket"]
                if type(first) is not int or first < 0:
                    raise ValueError("首次票号无效")
                previous = (
                    row.header.get("firstTicket")
                    if prior_tickets is None
                    else prior_tickets.get(token)
                )
                if first != previous:
                    # 原生导入和同步可能首次改写记录外壳。新首次票号必须精确指回
                    # 同一原始图元的 ticket，且新 ticket 递增。设计内容已在上方逐条核对。
                    old, latest = row.header.get("ticket"), now.header.get("ticket")
                    if (
                        not (importing or syncing)
                        or previous is not None
                        or row.deleted
                        or "firstTicket" in row.header
                        or type(old) is not int
                        or first != old
                        or type(latest) is not int
                        or latest <= first
                    ):
                        raise ValueError(
                            f"既有宿主 {doc.kind} 图元首次票号新增或改变：{row.kind} {key}"
                        )
                    materialized[token] = [first, latest]
                tickets[token] = first
            preserved.append(digest)
            if not row.deleted:
                kept[f"{doc.kind}.{row.kind}"] += 1
        hashes.append((_editor_hash(doc.head), preserved))
        _check_additions(doc, remaining, actual)
        added.update(f"{doc.kind}.{row.kind}" for row in remaining.values())
    if not kept["PCB.COMPONENT"]:
        raise ValueError("宿主基线没有既有 PCB 器件")
    if importing and (
        added or _document_signature(source.documents) != _document_signature(actual.documents)
    ):
        raise ValueError("首次票号变化时须核实导入前后全部文档的设计签名")
    return {
        **({"first_tickets": tickets} if importing or prior_tickets is not None else {}),
        **({"materialized_tickets": materialized} if materialized else {}),
        "baseline_sha256": source.archive_sha256,
        "archive_sha256": actual.archive_sha256,
        "preserved_sha256": design_digest(hashes),
        "preserved_counts": dict(kept),
        "added_counts": dict(added),
    }
