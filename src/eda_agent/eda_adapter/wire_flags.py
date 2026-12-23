"""复用历史验证过的单脚网标定位，只在唯一线组顶点读取名称。"""

import math
from collections import defaultdict
from dataclasses import dataclass

from .pin_geometry import Point, _candidate
from .schematic import SchematicSnapshot, Sheet, WireGroup, connected_vertices
from .symbols import PinBinding, bind_pins, symbol_roles


@dataclass(frozen=True, slots=True)
class Flag:
    primitive: str
    name: str
    point: Point
    ulp: int


def _auxiliary(
    binding: PinBinding, devices: dict[str, dict[str, object]]
) -> tuple[dict[str, object], dict[str, object]] | None:
    attributes: dict[str, object] = {}
    for row in binding.instance.attributes:
        key = str(row.data.get("key"))
        if key in attributes:
            return None
        attributes[key] = row.data.get("value")
    base = devices.get(str(attributes.get("Device")))
    if (
        not base
        or base.get("Symbol") != binding.instance.symbol
        or binding.instance.designator
        or attributes.get("Footprint")
    ):
        return None
    return attributes, base


def _flag_name(binding: PinBinding, devices: dict[str, dict[str, object]], role: str) -> str | None:
    metadata = _auxiliary(binding, devices)
    if not metadata:
        return None
    attributes, base = metadata
    if role == "NETPORT":
        name = attributes.get("Name")
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            return None
        if any(attributes.get(key) not in (None, "", name) for key in ("NET", "Global Net Name")):
            return None
        return name
    name = attributes.get("Global Net Name", base.get("Global Net Name"))
    if name is None and attributes.get("Name") == base.get("Global Net Name"):
        # 部分实例有空覆盖项，需要显示名与已绑定器件全局名两个字段一致。
        name = base.get("Global Net Name")
    if not isinstance(name, str) or not name or name.strip() != name:
        return None
    if any(attributes.get(key) not in (None, "", name) for key in ("NET", "Name")):
        return None
    return name


def _flag_distance(a: Point, b: Point) -> int:
    # 仅旗标坐标允许末位舍入，不能吸附相邻脚或普通线段。超过两位一律拒绝。
    for steps in range(3):
        if a == b:
            return steps
        a = math.nextafter(a[0], b[0]), math.nextafter(a[1], b[1])
    return 3


def _vertices(group: WireGroup) -> set[Point]:
    if len(group.segments) == 1 and group.segments[0].start_mil == group.segments[0].end_mil:
        return {group.segments[0].start_mil}
    try:
        return connected_vertices(group.segments)
    except ValueError:
        return set()


def _flag(sheet: Sheet, point: Point, primitive: str, name: str) -> tuple[str, Flag] | None:
    matches = [
        (group, vertex, delta)
        for group in sheet.groups
        for vertex in _vertices(group)
        if (delta := _flag_distance(point, vertex)) <= 2
    ]
    if len(matches) != 1:
        return None
    group, vertex, delta = matches[0]
    # 有冲突也要把网标交给上层与 WIRE.NET 对照，不能静默删除反证。
    if group.source.kind != "WIRE":
        return None
    if any(
        seg.contains(vertex)
        for other in sheet.groups
        if other is not group
        for seg in other.segments
    ):
        return None
    return group.source.local_id, Flag(primitive, name, vertex, delta)


def _devices(snapshot: SchematicSnapshot) -> dict[str, dict[str, object]]:
    devices: dict[str, dict[str, object]] = {}
    for document in snapshot.documents:
        if document.kind == "DEVICE":
            metas = [r for r in document.records if r.kind == "META"]
            if len(metas) == 1 and isinstance(attrs := metas[0].data.get("attributes"), dict):
                devices[document.uuid] = attrs
    return devices


def flags_by_wire(snapshot: SchematicSnapshot) -> dict[tuple[str, str], tuple[Flag, ...]]:
    """只绑定可核验的全局网标与端口，保留同线多个名称，绝不据此推断短接。"""
    devices = _devices(snapshot)
    sheets = {sheet.document.uuid: sheet for sheet in snapshot.sheets}
    roles = symbol_roles(snapshot)
    flags: dict[tuple[str, str], list[Flag]] = defaultdict(list)
    for binding in bind_pins(snapshot):
        instance = binding.instance
        role = roles.get(instance.symbol or "", "")
        if role not in ("NETFLAG", "NETPORT") or binding.findings or len(binding.pins) != 1:
            continue
        name = _flag_name(binding, devices, role)
        point = _candidate(instance.source, binding.pins[0].source)
        if name and point is not None:
            hit = _flag(sheets[binding.page], point, instance.source.local_id, name)
            if hit:
                flags[binding.page, hit[0]].append(hit[1])
    return {key: tuple(values) for key, values in flags.items()}
