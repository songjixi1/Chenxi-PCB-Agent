"""只读解释已选宿主板的归档记录。板卡、主 PCB 和版本均由调用方明确指定。"""

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from .records import Atom, Document, required_text
from .schematic import Finding, SchematicSnapshot


@dataclass(frozen=True, slots=True)
class PadNet:
    source: Atom
    component_id: str
    number: str
    pad_id: str
    net: str | None


@dataclass(frozen=True, slots=True)
class FootprintInstance:
    source: Atom
    uid: str | None
    designator: str | None
    device: str | None
    footprint: str | None
    x_mil: float
    y_mil: float
    angle: float
    side: Literal["Top", "Bottom"] | None
    locked: bool | None
    pad_nets: tuple[PadNet, ...]
    attributes: tuple[Atom, ...]


@dataclass(frozen=True, slots=True)
class HostPcb:
    board: str
    document: Document
    components: tuple[FootprintInstance, ...]
    findings: tuple[Finding, ...]


def _number(row: Atom, key: str) -> float:
    value = row.data.get(key)
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError(f"第 {row.line} 行缺少有效的 {key}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"第 {row.line} 行数值越界") from exc
    if not math.isfinite(number):
        raise ValueError(f"第 {row.line} 行数值越界")
    return number


def _pad_net(row: Atom, findings: list[Finding]) -> PadNet:
    try:
        key = json.loads(row.local_id)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"第 {row.line} 行焊盘键无法解码") from error
    if (
        not isinstance(key, list)
        or len(key) != 4
        or key[0] != "PAD_NET"
        or not all(isinstance(k, str) for k in key)
        or not key[1].strip()
    ):
        raise ValueError(f"第 {row.line} 行焊盘键不完整")
    _, component, number, pad_id = key
    for name, value in zip(("componentId", "padNum", "padId"), key[1:], strict=True):
        if name in row.data and row.data[name] != value:
            raise ValueError(f"第 {row.line} 行焊盘键与载荷冲突")
    net = row.data.get("padNet")
    if not isinstance(net, str) or (net and not net.strip()):
        net = None
        findings.append(Finding("PAD_NET_UNKNOWN", (row.line,)))
    if not number.strip() or not pad_id.strip():
        findings.append(Finding("PAD_IDENTITY_INCOMPLETE", (row.line,)))
    return PadNet(row, component, number, pad_id, net)


def _identity(attrs: tuple[Atom, ...], findings: list[Finding]) -> dict[str, str]:
    fields: dict[str, list[Atom]] = defaultdict(list)
    for row in attrs:
        name = row.data.get("key")
        if isinstance(name, str) and name in ("Unique ID", "Designator", "Device", "Footprint"):
            fields[name].append(row)
    result: dict[str, str] = {}
    for name, rows in fields.items():
        value = rows[0].data.get("value")
        if len(rows) != 1 or not isinstance(value, str) or not value.strip():
            findings.append(Finding("PCB_ATTRIBUTE_UNRESOLVED", tuple(r.line for r in rows)))
        else:
            result[name] = value
    return result


def component_uid(part: Atom, fields: tuple[Atom, ...], identity: dict[str, str]) -> str | None:
    """同一器件的实例内 UID 与独立属性必须一致，禁止回退到板图元 ID。"""
    uid = identity.get("Unique ID")
    # 实际导出常将物理 UID 留在实例内，其他键仍通过 ATTR 表示。
    embedded = part.data.get("attrs")
    if isinstance(embedded, dict) and "Unique ID" in embedded:
        value = embedded["Unique ID"]
        explicit = any(a.data.get("key") == "Unique ID" for a in fields)
        if not isinstance(value, str) or not value.strip() or (explicit and value != uid):
            raise ValueError("内嵌器件身份缺失或冲突")
        uid = value
    return uid


def _check_pads(
    component: Atom, pads: tuple[PadNet, ...], footprint: Document | None, findings: list[Finding]
) -> None:
    if footprint is None or footprint.kind != "FOOTPRINT":
        findings.append(Finding("FOOTPRINT_UNRESOLVED", (component.line,)))
        return
    defs = {p.local_id: p for p in footprint.records if p.kind == "PAD"}
    if not defs:
        findings.append(Finding("FOOTPRINT_PADS_MISSING", (component.line, footprint.head.line)))
    seen: dict[str, int] = {}
    for pad in pads:
        if not pad.pad_id.strip():
            continue
        if pad.pad_id in seen:
            findings.append(Finding("PAD_ID_COLLISION", (seen[pad.pad_id], pad.source.line)))
            continue
        seen[pad.pad_id] = pad.source.line
        definition = defs.get(pad.pad_id)
        if definition is None:
            findings.append(Finding("PAD_DEFINITION_MISSING", (pad.source.line,)))
        elif definition.data.get("num") != pad.number:
            findings.append(Finding("PAD_NUMBER_CONFLICT", (pad.source.line, definition.line)))
    for key, definition in defs.items():
        if key not in seen:
            findings.append(Finding("PAD_MAPPING_MISSING", (component.line, definition.line)))


def read_host_pcb(
    snapshot: SchematicSnapshot,
    *,
    board: str,
    primary_pcb: str,
    expected_version: str,
    effective_footprints: dict[str, str] | None = None,
) -> HostPcb:
    """按显式宿主绑定收集证据。仅限所选板卡和顶层 PCB，拒绝用顺序推断宿主。"""
    docs = {doc.uuid: doc for doc in snapshot.documents}
    doc = docs.get(primary_pcb)
    if (
        doc is None
        or doc.kind != "PCB"
        or board not in docs
        or docs[board].kind != "BOARD"
        or not any(owner.board == board for owner in snapshot.owners)
    ):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    meta = [row for row in doc.records if row.kind == "META"]
    if (
        len(meta) != 1
        or meta[0].local_id != "META"
        or meta[0].data.get("board") != board
        or meta[0].data.get("parent") != ""
    ):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    if not expected_version.strip() or doc.version != expected_version:
        raise ValueError("DOCUMENT_VERSION_CONFLICT")
    findings: list[Finding] = []
    parts = {r.local_id: r for r in doc.records if r.kind == "COMPONENT"}
    pads: dict[str, list[PadNet]] = defaultdict(list)
    attrs: dict[str, list[Atom]] = defaultdict(list)
    for row in doc.records:
        if row.kind == "PAD_NET":
            pad = _pad_net(row, findings)
            if pad.component_id not in parts:
                findings.append(Finding("PAD_COMPONENT_MISSING", (row.line,)))
            else:
                pads[pad.component_id].append(pad)
        elif row.kind == "ATTR":
            owner = required_text(row.data, "parentId", row.line)
            if owner not in parts or not row.local_id.startswith(owner):
                findings.append(Finding("PCB_ATTRIBUTE_PARENT_CONFLICT", (row.line,)))
            else:
                attrs[owner].append(row)
    instances = []
    seen: dict[str, int] = {}
    for local_id, part in parts.items():
        fields = tuple(attrs[local_id])
        identity = _identity(fields, findings)
        uid = component_uid(part, fields, identity)
        if uid is None:
            findings.append(Finding("PCB_UID_MISSING", (part.line,)))
        elif uid in seen:
            findings.append(Finding("PCB_UID_AMBIGUOUS", (seen[uid], part.line)))
        else:
            seen[uid] = part.line
        layer = part.data.get("layerId")
        side: Literal["Top", "Bottom"] | None = None
        if type(layer) is int and layer in (1, 2):
            side = "Top" if layer == 1 else "Bottom"
        else:
            findings.append(Finding("PCB_SIDE_UNKNOWN", (part.line,)))
        locked = part.data.get("locked")
        if not isinstance(locked, bool):
            locked = None
            findings.append(Finding("PCB_LOCK_UNKNOWN", (part.line,)))
        footprint = identity.get("Footprint")
        if effective_footprints is not None and uid:
            effective = effective_footprints.get(uid)
            if (
                not effective
                or (footprint and footprint != effective)
                or (not footprint and any(a.data.get("key") == "Footprint" for a in fields))
            ):
                raise ValueError("PCB 封装与有效实例不符")
            footprint = effective
        device = identity.get("Device")
        if not device or device not in docs or docs[device].kind != "DEVICE":
            findings.append(Finding("DEVICE_UNRESOLVED", (part.line,)))
        pad_nets = tuple(pads[local_id])
        _check_pads(part, pad_nets, docs.get(footprint) if footprint else None, findings)
        # PCB 格式数值已经是 mil；显示单位、图页缩放和图页 Y 轴变换均不适用。
        instances.append(
            FootprintInstance(
                part,
                uid,
                identity.get("Designator"),
                device,
                footprint,
                _number(part, "x"),
                _number(part, "y"),
                _number(part, "angle"),
                side,
                locked,
                pad_nets,
                fields,
            )
        )
    if not instances:
        findings.append(Finding("PCB_COMPONENTS_MISSING", (doc.head.line,)))
    return HostPcb(board, doc, tuple(instances), tuple(findings))
