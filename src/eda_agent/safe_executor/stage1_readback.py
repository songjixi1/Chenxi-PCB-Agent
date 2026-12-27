"""对照签署前冻结的端点表核实独立重开的原理图、宿主主板及导出归档。

预期按实例和来源 UID 隔离。逻辑脚指向一组独立焊盘 ID，物理覆盖按 ID 检查。
网表只证明官方脚网读数，归档几何候选仅能否决矛盾或缺证，不代替官方读回。
"""

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any

from eda_agent.circuit_graph.contacts import ContactState, Point, trace_page
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.eda_adapter.cbb_revision import _PART
from eda_agent.eda_adapter.pcb import FootprintInstance, read_host_pcb
from eda_agent.eda_adapter.pin_geometry import locate_pins, native_pin
from eda_agent.eda_adapter.records import Atom, Document
from eda_agent.eda_adapter.schematic import Finding, SchematicSnapshot, inspect_export
from eda_agent.eda_adapter.symbols import PinBinding, device_matches

from .archive_graph import _wires
from .archive_inventory import _physical
from .local_inventory import local_inventory, local_point, local_wires
from .pose_checks import Mismatch
from .supplement import _netlist

_AUTO = re.compile(r"\$[0-9]+N[0-9]+")
_SCOPE = ("project_uuid", "board_uuid", "schematic_uuid", "pcb_doc_uuid")
_IDENTITY = {"Unique ID", "Designator", "Symbol", "Device", "Footprint"}
_FIELDS = {"instance", "source_uid", "designator", "device", "footprint", "symbol", "page"}


def _digest(value: object) -> str:
    payload = json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise ValueError(detail)


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def validate_expected(expected: dict[str, Any]) -> None:
    """在审批和任何写入前校验独立预期，禁止从验收样本回填脚网。"""
    if (
        not isinstance(expected, dict)
        or expected.keys() != {"allow_remap", "components"}
        or type(expected["allow_remap"]) is not bool
        or not isinstance(expected["components"], list)
        or not expected["components"]
    ):
        raise ValueError("预期缺少明确的重映射策略或全量器件")
    identities: set[tuple[str, str]] = set()
    names: set[str] = set()
    for row in expected["components"]:
        if (
            not isinstance(row, dict)
            or row.keys() != _FIELDS | {"pins", "pads", "properties"}
            or not all(_text(row[k]) for k in _FIELDS)
        ):
            raise ValueError("预期缺少实例、来源、位号、页面或库引用")
        key = (row["instance"] if expected["allow_remap"] else "", row["source_uid"])
        _require(
            key not in identities and row["designator"] not in names, "预期 UID 或目标位号重复"
        )
        identities.add(key)
        names.add(row["designator"])
        props, pins, pads = row["properties"], row["pins"], row["pads"]
        if (
            not isinstance(props, dict)
            or props.keys() & _IDENTITY
            or any(not _text(k) or not isinstance(v, str) for k, v in props.items())
            or not isinstance(pins, dict)
            or not pins
            or not isinstance(pads, dict)
            or pins.keys() != pads.keys()
        ):
            raise ValueError("预期业务属性无效或逻辑脚和焊盘编号不一致")
        seen: set[str] = set()
        for number, net in pins.items():
            ids = pads[number]
            if (
                not _text(number)
                or not isinstance(net, str)
                or net != net.strip()
                or not isinstance(ids, list)
                or not ids
                or not all(_text(pid) for pid in ids)
                or len(set(ids)) != len(ids)
                or seen.intersection(ids)
            ):
                raise ValueError("预期脚网缺证或物理焊盘 ID 重复")
            seen.update(ids)


def endpoint_digest(expected: dict[str, Any]) -> str:
    validate_expected(expected)
    return _digest(expected)


def _host_pages(archive: SchematicSnapshot, board: str, schematic: str, pcb: str) -> dict[str, str]:
    titles: dict[str, str] = {}
    documents = {doc.uuid: doc for doc in archive.documents}
    for kind, host in (("SCH", schematic), ("PCB", pcb)):
        owned = [
            doc.uuid
            for doc in archive.documents
            if doc.kind == kind
            for r in doc.records
            if r.kind == "META" and r.data.get("board") == board and r.data.get("parent", "") == ""
        ]
        _require(owned == [host], "宿主文档缺失或不唯一")
    for owner in archive.owners:
        if owner.board != board:
            continue
        _require(owner.schematic == schematic and not owner.findings, "主板图页归属不符")
        (meta,) = [row for row in documents[owner.page].records if row.kind == "META"]
        title = meta.data.get("title")
        if not isinstance(title, str) or not _text(title) or title in titles.values():
            raise ValueError("主板图页名缺失或不唯一")
        titles[owner.page] = title
    _require(bool(titles), "缺少主板图页")
    return titles


def _pages(archive: SchematicSnapshot, ref: Any) -> dict[str, str]:
    titles = _host_pages(archive, ref.board_uuid, ref.schematic_uuid, ref.pcb_doc_uuid)
    if hasattr(ref, "page_uuid_by_name"):
        _require(
            {v: k for k, v in titles.items()} == ref.page_uuid_by_name
            and len(ref.page_names) == len(titles)
            and set(ref.page_names) == set(titles.values())
            and (not hasattr(ref, "page_uuid") or titles.get(ref.page_uuid) == ref.page_name),
            "图页范围不符",
        )
    elif hasattr(ref, "page_uuid"):
        _require(titles == {ref.page_uuid: ref.page_name}, "接收工程图页范围不符")
    else:
        _require(
            len(ref.page_uuids) == len(titles) and set(ref.page_uuids) == titles.keys(),
            "移动副本图页范围不符",
        )
    return titles


def _component_attr(
    row: Atom,
    parent: Atom,
    *,
    allow_silk: bool,
    native_order: bool = False,
) -> str:
    """按父件反算局部姿态，只有获准整理的可见位号允许独立移动。"""
    data: dict[str, Any] = dict(row.data)
    pose: dict[str, Any] = dict(parent.data)
    if "layerId" not in data:
        return (row.without_first_ticket or row.content_hash).hex()
    if native_order:
        # 仅在摘要副本中还原已核实的原生显示顺序分配，原始记录留作对账。
        data["zIndex"] = -1
    side = pose["layerId"]
    _require(data["layerId"] == side + 2, "子属性与父器件板面不一致")
    data.pop("layerId")
    if allow_silk and data.get("key") == "Designator" and data.get("valueVisible") is True:
        return _digest({k: v for k, v in data.items() if k not in ("x", "y", "angle")})
    if data.get("angle") is not None:
        # 4.1.128 底面文字基线的世界角为 180° - 父件角 - 局部角。
        angle = (
            180.0 - pose["angle"] - data["angle"] if side == 2 else data["angle"] - pose["angle"]
        )
        data["angle"] = round(angle, 6) % 360.0
    if data.get("x") is not None or data.get("y") is not None:
        # 坐标先撤销世界旋转，再撤销底面对局部 Y 的取反。
        sign = 1 if side == 1 else -1
        x, y = data["x"] - pose["x"], data["y"] - pose["y"]
        t = math.radians(pose["angle"])
        data["x"] = round(x * math.cos(t) + y * math.sin(t), 4) or 0.0
        data["y"] = round(sign * (y * math.cos(t) - x * math.sin(t)), 4) or 0.0
    return _digest(data)


def _orphan_resources(documents: tuple[Document, ...], *, local_layout: bool = True) -> set[str]:
    """仅排除无外部引用的辅助资源，保留未知类型与实体符号。"""
    symbols: set[str] = set()
    for doc in documents:
        if doc.kind != "SYMBOL" or doc.tombstones:
            continue
        codes = [r.data.get("docType") for r in doc.records if r.kind == "META"]
        # 图框和非电气图形要求无引脚，短接符号本身带引脚。
        if codes == [22] and local_layout:
            symbols.add(doc.uuid)
        elif (codes == [20] or (local_layout and codes == [21])) and not any(
            r.kind == "PIN" for r in doc.records
        ):
            symbols.add(doc.uuid)
    empty_footprints = ("", None) if local_layout else ("",)
    devices: set[str] = set()
    blobs: dict[str, set[str]] = {}
    for doc in documents:
        if doc.tombstones:
            continue
        if doc.kind == "BLOB" and all(r.kind == "BLOB" for r in doc.records):
            blobs[doc.uuid] = {r.local_id for r in doc.records}
        if doc.kind == "DEVICE" and len(doc.records) == 1 and doc.records[0].kind == "META":
            attrs = doc.records[0].data.get("attributes")
            if (
                isinstance(attrs, Mapping)
                and attrs.get("Footprint") in empty_footprints
                and isinstance(attrs.get("Symbol"), str)
                and attrs["Symbol"] in symbols
            ):
                devices.add(doc.uuid)

    candidates = symbols | devices | blobs.keys()
    if not candidates:
        return set()
    # 引用也可能藏在键式 ID、嵌套的库属性 JSON 或 blob:<记录 ID> 内。
    # 保守地把任何匹配都当引用，所有非候选文档（包括定义板）始终参与核验。
    # 本地布局导入时，CONFIG.META.defaultSheet 仅为新建图页默认模板偏好，不阻止编辑器回收未实例化图框定义。
    incoming: dict[str, set[str]] = {uid: set() for uid in candidates}
    for doc in documents:
        serialized = []
        for r in (doc.head, *doc.records, *doc.tombstones):
            data = dict(r.data)
            if local_layout and doc.kind == "CONFIG" and r.kind == "META" and r.local_id == "META":
                data.pop("defaultSheet", None)
            serialized.append((dict(r.header), data))
        payload = json.dumps(serialized, ensure_ascii=False)
        for uid in candidates - {doc.uuid}:
            if uid in payload or any(key in payload for key in blobs.get(uid, ())):
                incoming[uid].add(doc.uuid)
    unused = {uid for uid in devices if not incoming[uid]}
    unused |= {uid for uid in symbols if incoming[uid] <= unused}
    unused |= {uid for uid in blobs if incoming[uid] <= unused}
    return unused


def _parent_device_uuid(parent: Atom) -> str:
    attrs = parent.data.get("attrs")
    if not isinstance(attrs, Mapping):
        return ""
    dev = attrs.get("Device")
    if isinstance(dev, str) and dev.strip():
        return dev.strip()
    raw = attrs.get("DeviceName")
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return ""
        if isinstance(parsed, Mapping):
            uid = parsed.get("uuid")
            if isinstance(uid, str):
                return uid.strip()
    return ""


def _is_materialized_3d_title(row: Atom, parent: Atom, device_3d_titles: Mapping[str, str]) -> bool:
    """4.1.128 旋转器件时可能把 DEVICE 内既有 3D Model Title 物化为隐藏无坐标 ATTR。"""
    if (
        row.deleted
        or row.kind != "ATTR"
        or row.data.get("key") != "3D Model Title"
        or row.data.get("keyVisible") is not False
        or row.data.get("valueVisible") is not False
        or row.data.get("x") is not None
        or row.data.get("y") is not None
    ):
        return False
    expected = device_3d_titles.get(_parent_device_uuid(parent))
    return isinstance(expected, str) and bool(expected) and row.data.get("value") == expected


def _batch_digest(
    archive: SchematicSnapshot,
    host: str,
    *,
    allow_silk: bool,
    movable: frozenset[str] | None = None,
    tickets: dict[str, int] | None = None,
    local_layout: bool = False,
    pin_sync: list[dict[str, Any]] | None = None,
    sync_final: bool = False,
    native_order_ids: frozenset[str] = frozenset(),
) -> str:
    # 原批量计划只授权平移与旋转。母版派生的跨层恢复与丝印整理仅限差集内的新图元。
    ignored = {"x", "y", "angle"}
    if movable is not None:
        ignored.add("layerId")
    unused = _orphan_resources(archive.documents, local_layout=local_layout)
    split_net = pin_sync[0]["new"] if pin_sync else None
    added_net = False
    changed_pads = {(e["uid"], e["pin"]): e for e in pin_sync or []}
    seen_pads: set[tuple[str, str]] = set()
    device_3d_titles: dict[str, str] = {}
    for d in archive.documents:
        if d.kind == "DEVICE" and len(d.records) == 1 and d.records[0].kind == "META":
            attrs = d.records[0].data.get("attributes")
            if isinstance(attrs, Mapping) and isinstance(attrs.get("3D Model Title"), str):
                device_3d_titles[d.uuid] = attrs["3D Model Title"]
    rows = []
    for doc in archive.documents:
        if doc.uuid in unused:
            continue
        parents = {
            r.local_id: r
            for r in doc.records
            if r.kind == "COMPONENT" and doc.uuid == host and movable and r.local_id in movable
        }
        for row in (doc.head, *doc.records, *doc.tombstones):
            if (
                pin_sync
                and doc.uuid == host
                and row.kind == "NET"
                and json.loads(row.local_id) == ["NET", split_net]
            ):
                _require(
                    sync_final
                    and not added_net
                    and not row.deleted
                    and row.data
                    == {
                        "netType": None,
                        "specialColor": None,
                        "retLine": True,
                        "differentialName": None,
                        "isPositiveNet": False,
                        "equalLengthGroupName": None,
                    },
                    "新支路网络已存在、重复或含未授权属性",
                )
                added_net = True
                continue
            value = row.content_hash.hex()
            if local_layout and row.deleted is True and not row.data:
                value = _digest(("TOMBSTONE", doc.uuid, row.kind, row.local_id))
            elif tickets is not None and row.without_first_ticket is not None:
                first = row.header["firstTicket"]
                if type(first) is not int or first < 0:
                    raise ValueError("首次票号无效")
                tickets[_digest([doc.uuid, row.kind, row.local_id])] = first
                value = row.without_first_ticket.hex()
            if (
                local_layout
                and doc.kind in ("CONFIG", "BOARD")
                and row is doc.head
                and row.kind == "DOCHEAD"
            ):
                value = _digest({"docType": row.data.get("docType"), "uuid": row.data.get("uuid")})
            owner = str(row.data.get("parentId"))
            if pin_sync and doc.uuid == host and not row.deleted and row.kind == "PAD_NET":
                _, pid, number, _ = json.loads(row.local_id)
                if pid in parents:
                    attrs = parents[pid].data["attrs"]
                    if not isinstance(attrs, Mapping):
                        raise ValueError("拆网器件缺少属性")
                    pin = (attrs["Unique ID"], number)
                    if change := changed_pads.get(pin):
                        _require(
                            pin not in seen_pads
                            and row.data["padNet"] == change["new" if sync_final else "old"],
                            "拆网焊盘或网络不符",
                        )
                        seen_pads.add(pin)
                        value = _digest({k: v for k, v in row.data.items() if k != "padNet"})
            if not row.deleted and row.kind == "ATTR" and owner in parents:
                if _is_materialized_3d_title(row, parents[owner], device_3d_titles):
                    continue
                value = _component_attr(
                    row,
                    parents[owner],
                    allow_silk=allow_silk,
                    native_order=local_layout and sync_final and row.local_id in native_order_ids,
                )
            elif (
                doc.uuid == host
                and not row.deleted
                and (
                    (row.kind == "COMPONENT" and (movable is None or row.local_id in movable))
                    or (
                        allow_silk
                        and row.kind == "ATTR"
                        and row.data.get("key") == "Designator"
                        and movable is None
                    )
                )
            ):
                value = _digest({k: v for k, v in row.data.items() if k not in ignored})
            rows.append((doc.uuid, row.kind, row.local_id, row.deleted, value))
    _require(not pin_sync or sync_final == added_net, "新支路缺少唯一网络记录")
    _require(seen_pads == changed_pads.keys(), "拆网焊盘证据缺失")
    return _digest(sorted(rows))


def _pin_evidence(
    archive: SchematicSnapshot,
    project: str,
    binding: PinBinding,
    pins: dict[str, str],
    positions: dict[str, list[tuple[Terminal, Point | None]]],
    nets: dict[Terminal, str],
    *,
    mirror: bool,
) -> None:
    item = binding.instance
    for point in locate_pins(archive, project=project, binding=binding):
        terminal = Terminal(binding.page, item.uid or "", point.pin_id)
        position = point.derived_mil
        if mirror and item.source.data.get("isMirror") is True:
            pin = next(p for p in binding.pins if p.source.local_id == point.pin_id)
            x, y, _ = native_pin(item.source.data, pin.source.data)
            position = float(Decimal(str(x)) * 10), float(Decimal(str(y)) * -10)
        positions[binding.page].append((terminal, position))
        nets[terminal] = pins[point.number or ""]


def _check_geometry(
    archive: SchematicSnapshot,
    positions: dict[str, list[tuple[Terminal, Point | None]]],
    nets: dict[Terminal, str],
    cbb_uids: frozenset[str] | None = None,
    *,
    local_flags: dict[str, dict[Point, str]] | None = None,
) -> None:
    findings: list[Finding] = []
    wires = _wires(archive, frozenset(positions), findings)
    _require(not findings, "图页存在未解释的导线或属性")
    private: dict[str, tuple[str, str]] = {}
    for page, points in positions.items():
        page_wires = [w for w in wires if w.page == page]
        if local_flags is not None:
            page_wires = local_wires(page_wires, local_flags.get(page, {}))
            points = [(t, local_point(p) if p is not None else None) for t, p in points]
        result = trace_page(page, page_wires, points)
        # 原生裁切可能在单脚上保留仅承载显式网标的零长引线。
        # 仅接受该标记精确命中本次新增的唯一端点，且双网表及焊盘已独立证实同名。
        labelled_points: dict[Terminal, str] = {}
        for wire in page_wires:
            if wire.group not in result.incomplete:
                continue
            _require(bool(cbb_uids) and len(wire.segments) == 1, "归档导线分裂或退化")
            segment = wire.segments[0]
            hits = [pin for pin, point in points if point == segment.start]
            # 本地导出也会以零长 WIRE 记录两个直接重合的匿名脚。
            if local_flags is not None and segment.start == segment.end and len(hits) == 2:
                net = nets[hits[0]]
                group = (page, wire.group)
                _require(
                    _AUTO.fullmatch(net) is not None
                    and wire.net in (None, "", net)
                    and nets[hits[1]] == net
                    and private.setdefault(net, group) == group,
                    "同点引脚网络冲突或分裂",
                )
                labelled_points.update(dict.fromkeys(hits, wire.group))
                continue
            _require(
                segment.start == segment.end
                and len(hits) == 1
                and hits[0].uid in (cbb_uids or ())
                and bool(wire.net)
                and nets[hits[0]] == wire.net
                and not _AUTO.fullmatch(wire.net or ""),
                "退化导线缺少唯一命名端点",
            )
            labelled_points[hits[0]] = wire.group
        for contact in result.contacts:
            net = nets[contact.terminal]
            if contact.terminal in labelled_points:
                _require(
                    contact.state == ContactState.GROUP_INCOMPLETE
                    and contact.groups == (labelled_points[contact.terminal],),
                    "单点网标与其他线组冲突",
                )
                continue
            if not net:
                _require(contact.state == ContactState.NO_CONTACT, "未连接脚接触导线或位置不明")
                continue
            _require(contact.state == ContactState.ENDPOINT, "归档引脚无唯一导线端点")
            if _AUTO.fullmatch(net):
                group = (page, contact.groups[0])
                _require(private.setdefault(net, group) == group, "归档匿名网络分裂")
                _require(contact.explicit_net in (None, "", net), "归档匿名脚接入命名网")
            else:
                _require(contact.explicit_net == net, "归档引脚标签与原理图网表不同")
        for branch in result.branches:
            _require(len({nets[pin] for pin in branch.pins}) <= 1, "归档导线短接多个网络")


def _live_part(part: FootprintInstance, live: Any, pins: dict[str, str]) -> None:
    layer = getattr(live, "layer_id", getattr(live, "layer", None))
    for key, expected, actual in (
        ("primitive_id", part.source.local_id, live.primitive_id),
        ("designator", part.designator, live.designator),
        ("layer", 1 if part.side == "Top" else 2, layer),
        ("locked", part.locked, getattr(live, "locked", part.locked)),
        ("pin_nets", pins, getattr(live, "pin_nets", pins)),
    ):
        if type(actual) is not type(expected) or actual != expected:
            raise Mismatch(
                dict(
                    stage="画布与重开归档",
                    component=part.designator,
                    field=key,
                    expected=expected,
                    actual=actual,
                )
            )
    _pose(live, part.x_mil, part.y_mil, part.angle)


def _pose(live: Any, x: object, y: object, angle: object, *, tol: float = 0.0001) -> None:
    for i, (a, b) in enumerate(((live.x_mil, x), (live.y_mil, y), (live.angle_deg, angle))):
        if (
            not isinstance(a, (int, float))
            or isinstance(a, bool)
            or not math.isfinite(a)
            or not isinstance(b, (int, float))
            or isinstance(b, bool)
            or not math.isfinite(b)
        ):
            raise ValueError("画布与归档位姿缺证")
        delta = abs(a - b) if i != 2 else abs(math.remainder(a - b, 360.0))
        if delta > tol:
            raise Mismatch(
                dict(
                    stage="画布与归档位姿冲突",
                    component=live.designator,
                    field=("x_mil", "y_mil", "angle_deg")[i],
                    expected=b,
                    actual=a,
                )
            )


def _silkscreen(snapshot: Any, records: tuple[Atom, ...], *, tol: float = 0.0001) -> None:
    attrs = {
        r.local_id: r.data
        for r in records
        if r.kind == "ATTR" and r.data.get("key") == "Designator"
    }
    live = {row.attr_id: row for row in snapshot.silk_poses}
    _require(
        len(live) == len(snapshot.silk_poses) and attrs.keys() == live.keys(),
        "位号丝印身份重复或与归档覆盖不一致",
    )
    for aid, attr in attrs.items():
        row = live[aid]
        _require(
            row.parent_pid == attr.get("parentId")
            and row.designator == attr.get("value")
            and type(row.layer) is int
            and row.layer == attr.get("layerId")
            and type(row.visible) is bool
            and row.visible is attr.get("valueVisible"),
            "位号丝印的归属、显示或层不符",
        )
        _pose(row, attr.get("x"), attr.get("y"), attr.get("angle"), tol=tol)


def _retained(
    binding: PinBinding,
    part: FootprintInstance,
    docs: dict[str, Document],
    row: dict[str, Any],
    sch: dict[str, Any],
    pcb: dict[str, Any],
) -> str:
    """ECO 允许删除整件与修改批准的属性值，保留件其他属性和库定义不可漂移。"""
    props = row["properties"]
    encoded = []
    for item in (*binding.instance.attributes, *part.attributes):
        value = item.content_hash.hex()
        if item.data.get("key") in props:
            value = _digest({k: v for k, v in item.data.items() if k != "value"})
        encoded.append((item.local_id, value))
    refs = []
    for key in ("symbol", "device", "footprint"):
        doc = docs[row[key]]
        refs.append(sorted(r.content_hash.hex() for r in (doc.head, *doc.records, *doc.tombstones)))
    return _digest(
        [
            binding.instance.source.content_hash.hex(),
            part.source.content_hash.hex(),
            sorted(encoded),
            refs,
            [{k: v for k, v in view["props"].items() if k not in props} for view in (sch, pcb)],
        ]
    )


def _attrs(rows: tuple[Atom, ...]) -> dict[str, object]:
    result: dict[str, object] = {}
    for row in rows:
        name = row.data.get("key")
        if not isinstance(name, str) or name in result:
            raise ValueError("归档器件属性缺名或重复")
        result[name] = row.data.get("value")
    return result


_EMPTY_SIM = {
    "Sim Model",
    "Sim Model Title",
    "Sim Model Path",
    "NGSpice Model",
    "NGSpice Model Title",
    "NGspice Model Path",
}


def _empty_sim(attr: Atom, defaults: Mapping[str, Any]) -> bool:
    """仅允许器件定义和实例均显式留空的隐藏仿真字段，不能淹没失配或缺字段。"""
    key = attr.data.get("key")
    return (
        key in _EMPTY_SIM
        and attr.data.get("value") == ""
        and defaults.get(key) == ""
        and all(attr.data.get(k) in (False, None) for k in ("keyVisible", "valueVisible"))
        and attr.data.get("x") is None
        and attr.data.get("y") is None
    )


def _cbb_projection(archive: SchematicSnapshot, uids: frozenset[str]) -> SchematicSnapshot:
    """导入件可选显示属性允许为空。保留原记录和摘要，身份、端点、值另做强校验。"""
    optional = _PART | {"Name", "Value", "Reuse Block", "Channel ID", "Group ID", "Footprint"}
    libraries: dict[str, Mapping[str, Any]] = {
        doc.uuid: attrs
        for doc in archive.documents
        if doc.kind == "DEVICE"
        for meta in doc.records
        if meta.kind == "META" and isinstance(attrs := meta.data.get("attributes"), dict)
    }
    sheets = []
    for sheet in archive.sheets:
        empty = {
            (attr.line,)
            for part in sheet.instances
            if part.uid in uids
            for attr in part.attributes
            if (attr.data.get("key") in optional and attr.data.get("value", False) in (None, ""))
            or (
                attr.data.get("key") in _EMPTY_SIM
                and _empty_sim(attr, libraries.get(str(_attrs(part.attributes).get("Device")), {}))
            )
        }
        sheets.append(
            replace(
                sheet,
                findings=tuple(
                    f
                    for f in sheet.findings
                    if not (f.code == "ATTRIBUTE_VALUE_UNKNOWN" and f.lines in empty)
                ),
            )
        )
    return replace(archive, sheets=tuple(sheets))


def _verify(
    expected: dict[str, Any],
    snapshot: Any,
    scope: dict[str, Any] | None,
    *,
    cbb_uids: frozenset[str] | None,
    cbb_defaults: dict[str, tuple[str | None, str | None]] | None,
    arrange_silkscreen: bool,
    local_layout: bool,
    pin_sync: list[dict[str, Any]] | None = None,
    sync_final: bool = False,
) -> dict[str, Any]:
    digest = endpoint_digest(expected)
    sch_expected = {}
    if pin_sync and not sync_final:
        from .layout_pin_sync import after_sync

        _require(local_layout, "拆网仅适用于登记工作工程")
        sch_expected = {
            p["source_uid"]: p["pins"] for p in after_sync(expected, pin_sync)["components"]
        }
    if hasattr(snapshot, "copy_ref"):
        ref, components = snapshot.copy_ref, snapshot.pcb_components
    elif hasattr(snapshot, "receiver"):
        ref, components = snapshot.receiver, snapshot.components
    else:
        ref, components = snapshot, snapshot.poses
    actual_scope = {key: getattr(ref, key) for key in _SCOPE}
    _require(all(_text(v) for v in actual_scope.values()), "重开工程作用域缺证")
    if scope is not None:
        _require(all(scope[k] == v for k, v in actual_scope.items()), "重开工程作用域漂移")
    _require(
        isinstance(snapshot.archive_bytes, bytes) and bool(snapshot.archive_bytes), "缺少重开归档"
    )
    archive = inspect_export(snapshot.archive_bytes, max_bytes=64 << 20)
    # 本地副本可以含已实例化的原生模块。仅在已冻结的宿主范围内复用
    # 可空显示属性、镜像引脚与唯一单点网标的投影，禁止 UID 和网络重映射。
    projected = cbb_uids
    if local_layout:
        _require(ref is snapshot and not expected["allow_remap"], "本地布局不得重映射")
        projected = frozenset(row["source_uid"] for row in expected["components"])
    if projected and not local_layout:
        archive = _cbb_projection(archive, projected)
    pages = _pages(archive, ref)
    docs = {d.uuid: d for d in archive.documents}
    sch, pcb = (
        _netlist(json.dumps(raw, allow_nan=False), ref.project_uuid)
        for raw in (snapshot.schematic_netlist, snapshot.pcb_netlist)
    )
    local_flags = None
    # 增量复用也要保留既有器件的实际符号、网标及镜像引脚。空差集仅用于放置前。
    has_host = cbb_uids is not None and len(cbb_uids) < len(expected["components"])
    if local_layout or has_host:
        local = local_inventory(archive, ref.board_uuid, docs[ref.pcb_doc_uuid])
        archive, physical, board, local_flags = (
            local.archive,
            local.bindings,
            local.host,
            local.flags,
        )
    else:
        footprints = {uid: row["props"]["Footprint"] for uid, row in sch.items()}
        physical = _physical(archive, ref.board_uuid, footprints)
        board = read_host_pcb(
            archive,
            board=ref.board_uuid,
            primary_pcb=ref.pcb_doc_uuid,
            expected_version=docs[ref.pcb_doc_uuid].version or "",
            effective_footprints=footprints,
        )
    _require(not board.findings, "宿主 PCB 缺少完整的器件、封装或物理焊盘映射")
    if ref is snapshot:
        _silkscreen(snapshot, board.document.records, tol=1e-9 if local_layout else 0.0001)
    by_uid = {part.unique_id: part for part in components}
    by_name = {row["designator"]: row for row in expected["components"]}
    _require(
        len(by_uid) == len(components) == len(board.components) == len(by_name)
        and by_uid.keys()
        == sch.keys()
        == pcb.keys()
        == physical.keys()
        == {c.uid for c in board.components}
        and by_name.keys() == {c.designator for c in board.components},
        "预期、原理图、PCB、画布或归档器件清单不一致",
    )
    movable = None
    if local_layout:
        movable = frozenset(c.primitive_id for c in components)
    elif cbb_uids is not None:
        _require(
            hasattr(snapshot, "receiver") and cbb_uids <= by_uid.keys(),
            "母版位姿恢复范围缺失或超出宿主",
        )
        movable = frozenset(by_uid[u].primitive_id for u in cbb_uids)
    if hasattr(snapshot, "copy_ref"):
        for designator, query in snapshot.sch_components.items():
            present = designator in by_name
            _require(
                query.designator == designator and query.found is present,
                "原理图查询与归档存在性冲突",
            )
            if present:
                linked = physical[query.unique_id]
                _require(
                    linked.instance.source.local_id == query.primitive_id
                    and linked.instance.designator == designator
                    and pages[linked.page] == query.page_name,
                    "原理图查询与归档图元身份不符",
                )
    positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    nets: dict[Terminal, str] = {}
    forward: dict[tuple[str, str], str] = {}
    reverse: dict[str, tuple[str, str]] = {}
    mappings = []
    pad_count = 0
    added_connections = []
    for part in board.components:
        uid, name = part.uid, part.designator
        if not uid or not name or not _text(uid):
            raise ValueError("器件缺少明确身份")
        row = by_name[name]
        binding = physical[uid]
        item = binding.instance
        default_symbol, default_footprint = item.symbol, part.footprint
        if cbb_defaults is not None and projected and uid in projected:
            default_symbol, default_footprint = cbb_defaults[uid]
        elif has_host and uid not in (cbb_uids or ()):
            default_symbol, default_footprint = local.defaults[uid]
            _require(uid == row["source_uid"], "既有宿主 UID 不得重映射")
        _require(expected["allow_remap"] or row["source_uid"] == uid, "未批准器件 UID 重映射")
        _require(
            item.designator == name
            and pages[binding.page] == row["page"]
            and item.symbol == row["symbol"]
            and part.footprint == row["footprint"]
            and part.device == row["device"]
            and device_matches(
                docs[row["device"]], symbol=default_symbol, footprint=default_footprint
            ),
            "器件页面、位号、符号或库引用与预期冲突",
        )
        sch_attrs, pcb_attrs = _attrs(item.attributes), _attrs(part.attributes)
        common = {"Device": part.device, "Footprint": part.footprint, "Designator": name}
        for view in (sch[uid], pcb[uid]):
            _require(all(view["props"].get(k) == v for k, v in common.items()), "网表器件身份漂移")
        _require(
            sch[uid]["props"].get("Symbol") == item.symbol
            and sch_attrs.get("Device") == part.device
            and sch_attrs.get("Footprint") in (None, "", part.footprint),
            "原理图归档和网表器件引用冲突",
        )
        for key, value in row["properties"].items():
            if (
                cbb_uids is not None
                and uid in cbb_uids
                and (key == "Value" or "Manufacturer Part" in row["properties"])
            ):
                # 改版件可能继承私有设备属性，双网表、私有定义和所有显式覆盖必须一致。
                (meta,) = [a for a in docs[row["device"]].records if a.kind == "META"]
                props = meta.data["attributes"]
                _require(
                    isinstance(props, Mapping) and props.get(key) == value,
                    "私有器件参数与批准值不符",
                )
                sources = [props, sch_attrs, pcb_attrs, sch[uid]["props"], pcb[uid]["props"]]
                for source, attrs in ((item.source, sch_attrs), (part.source, pcb_attrs)):
                    embedded = source.data.get("attrs", {})
                    _require(
                        isinstance(embedded, Mapping) and embedded.get(key, value) == value,
                        "内嵌参数与批准值不符",
                    )
                    sources.append(embedded)
                    attrs.setdefault(key, value)
                if "Manufacturer Part" in row["properties"]:
                    _require(
                        all(
                            not fields.get(k) or fields[k] == row["properties"].get(k)
                            for fields in sources
                            for k in _PART
                        ),
                        "选型件出现计划外物料或采购绑定",
                    )
                else:
                    _require(
                        not any(fields.get(k) for fields in sources for k in _PART),
                        "待选型器件重新出现旧物料或采购绑定",
                    )
            _require(
                sch[uid]["props"].get(key) == sch_attrs.get(key) == value
                and pcb_attrs.get(key) == pcb[uid]["props"].get(key) == value,
                "器件业务属性与审批预期冲突",
            )
        pins = {k: v["net"] for k, v in sch[uid]["pinInfoMap"].items()}
        pcb_pins = {k: v["net"] for k, v in pcb[uid]["pinInfoMap"].items()}
        schematic_pins = pins
        if sch_expected:
            _require(
                schematic_pins == sch_expected[uid] and pcb_pins == row["pins"],
                f"{name} 实际图板接网与限定的拆网计划不一致",
            )
            pins = pcb_pins
        if pins != pcb_pins:
            number = next(
                k for k in sorted(pins.keys() | pcb_pins.keys()) if pins.get(k) != pcb_pins.get(k)
            )
            raise Mismatch(
                dict(
                    stage="图板网络核验",
                    component=name,
                    field=f"引脚网络.{number}",
                    expected=pins.get(number),
                    actual=pcb_pins.get(number),
                )
            )
        _require(
            pins.keys() == row["pins"].keys() == {p.number for p in binding.pins},
            "原理图、主板或预期逻辑引脚集合及网络不一致",
        )
        _live_part(part, by_uid[uid], pins)
        if local_layout or (cbb_uids is not None and uid not in cbb_uids):
            live = by_uid[uid]
            _require(
                abs(live.x_mil - part.x_mil) <= 1e-9
                and abs(live.y_mil - part.y_mil) <= 1e-9
                and abs(math.remainder(live.angle_deg - part.angle, 360.0)) <= 1e-9,
                "既有宿主归档与实测位姿不完全一致",
            )
        pads: dict[str, set[str]] = defaultdict(set)
        for pad in part.pad_nets:
            _require(
                pad.number in pins and pins[pad.number] == pad.net, "物理焊盘网络与逻辑引脚冲突"
            )
            if has_host and uid in (cbb_uids or ()):
                added_connections.append(
                    dict(
                        designator=name,
                        unique_id=uid,
                        pin=pad.number,
                        pad_id=pad.pad_id,
                        schematic_net=pins[pad.number],
                        pcb_net=pad.net,
                    )
                )
            pads[pad.number].add(pad.pad_id)
            pad_count += 1
        _require(pads == {k: set(ids) for k, ids in row["pads"].items()}, "物理焊盘集合与预期不同")
        for number, net in pins.items():
            original = row["pins"][number]
            if has_host and uid not in (cbb_uids or ()):
                _require(net == original, "既有宿主脚网变化")
            if not local_layout and _AUTO.fullmatch(original):
                key_pair = (row["instance"], original)
                _require(
                    _AUTO.fullmatch(net) is not None
                    and forward.setdefault(key_pair, net) == net
                    and reverse.setdefault(net, key_pair) == key_pair,
                    "匿名网合并、分裂或跨实例串接",
                )
            else:
                if net != original:
                    raise Mismatch(
                        dict(
                            stage="命名网或未连接脚变化",
                            component=name,
                            field=f"引脚.{number}",
                            expected=original,
                            actual=net,
                        )
                    )
        _pin_evidence(
            archive,
            ref.project_uuid,
            binding,
            schematic_pins,
            positions,
            nets,
            mirror=bool(projected) or has_host,
        )
        mappings.append(
            dict(
                instance=row["instance"],
                source_uid=row["source_uid"],
                designator=name,
                unique_id=uid,
                primitive_id=part.source.local_id,
                page_uuid=binding.page,
                sch_primitive_id=item.source.local_id,
            )
        )
        if hasattr(snapshot, "copy_ref"):
            mappings[-1]["retained_sha256"] = _retained(
                binding, part, docs, row, sch[uid], pcb[uid]
            )
    _check_geometry(
        archive,
        positions,
        nets,
        frozenset(by_uid) if has_host else projected,
        local_flags=local_flags,
    )
    changed = any(m["source_uid"] != m["unique_id"] for m in mappings)
    tickets: dict[str, int] | None = {} if projected else None
    return dict(
        expected_sha256=digest,
        archive_sha256=archive.archive_sha256,
        design_digest=archive.design_digest,
        scope=actual_scope,
        batch_invariant_sha256=_batch_digest(
            archive,
            ref.pcb_doc_uuid,
            movable=movable,
            tickets=tickets,
            local_layout=local_layout,
            pin_sync=pin_sync,
            sync_final=sync_final,
            allow_silk=(ref is snapshot and not local_layout)
            or (movable is not None and arrange_silkscreen),
        ),
        identity_status="REMAPPED" if changed else "VERIFIED_PRESERVED",
        uid_mapping=sorted(mappings, key=lambda m: m["designator"]),
        component_count=len(mappings),
        pin_count=len(nets),
        pad_count=pad_count,
        # 经过归档引脚接触、双网表及逐物理焊盘核对后才返回，始终不推断供电方向。
        **(
            {
                "added_connections": dict(
                    evidence_level="ARCHIVE_VERIFIED",
                    endpoints=added_connections,
                    electrically_verified=False,
                    direction="UNKNOWN",
                    polarity="UNKNOWN",
                    rated_current="UNKNOWN",
                )
            }
            if added_connections
            else {}
        ),
        **({"first_tickets": tickets} if tickets is not None else {}),
    )


def verify_endpoints(
    expected: dict[str, Any],
    snapshot: object,
    scope: dict[str, Any] | None = None,
    *,
    cbb_uids: frozenset[str] | None = None,
    cbb_defaults: dict[str, tuple[str | None, str | None]] | None = None,
    arrange_silkscreen: bool = False,
    local_layout: bool = False,
    pin_sync: list[dict[str, Any]] | None = None,
    sync_final: bool = False,
) -> dict[str, Any]:
    """只返回核实过的对齐事实。副本身份另行绑定，不回写源计划或修改其摘要。"""
    try:
        return _verify(
            expected,
            snapshot,
            scope,
            cbb_uids=cbb_uids,
            cbb_defaults=cbb_defaults,
            arrange_silkscreen=arrange_silkscreen,
            local_layout=local_layout,
            pin_sync=pin_sync,
            sync_final=sync_final,
        )
    except (KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError("归档、网表或独立预期字段缺失或无效") from exc
