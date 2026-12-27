"""本地布局签前、导入和重开共用的只读图板绑定。保留原始文档和摘要。"""

import math
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from eda_agent.circuit_graph.contacts import Point, Wire
from eda_agent.eda_adapter.cbb_revision import _PART
from eda_agent.eda_adapter.pcb import HostPcb, read_host_pcb
from eda_agent.eda_adapter.pin_geometry import native_pin
from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.symbols import PinBinding, bind_pins, device_matches, symbol_roles

from .archive_graph import _instance_reference
from .archive_inventory import _physical
from .historical_source import _meta

_DISPLAY = _PART | {
    "Name",
    "Value",
    "Reuse Block",
    "Group ID",
    "Channel ID",
    "Supplier Footprint",
    "3D Model",
    "3D Model Title",
    "3D Model Transform",
    "Drawed",
    "Reviewed",
    "Color",
}
_DRAWING_FIELDS = {
    "lineGroup",
    "startX",
    "startY",
    "endX",
    "endY",
    "yAxisDirection",
    "fillColor",
    "fillStyle",
    "strokeColor",
    "strokeStyle",
    "strokeWidth",
    "locked",
    "zIndex",
}


@dataclass(frozen=True)
class LocalInventory:
    archive: SchematicSnapshot
    host: HostPcb
    bindings: dict[str, PinBinding]
    defaults: dict[str, tuple[str, str]]
    flags: dict[str, dict[Point, str]]


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("图页器件或库引用缺失")
    return value


def _device(docs: dict[str, Document], uid: str) -> dict[str, Any]:
    doc = docs.get(uid)
    if not doc or doc.kind != "DEVICE":
        raise ValueError("图页 Device 未解析")
    attrs = _meta(doc).get("attributes")
    if not isinstance(attrs, dict):
        raise ValueError("器件库默认属性缺失")
    return attrs


def local_point(point: Point) -> Point:
    # 图页平移后，分数 mil 的导线和引脚也可能仅差一个浮点尾数。仍限制在 8 ULP 内。
    def clean(v: float) -> float:
        rounded = round(v, 10)
        return rounded if abs(v - rounded) <= min(1e-11, 8 * math.ulp(v)) else v

    return clean(point[0]), clean(point[1])


def _flag(binding: PinBinding, attrs: dict[str, Any], library: dict[str, Any]) -> tuple[Point, str]:
    item = binding.instance
    if (
        item.uid
        or item.designator
        or len(binding.pins) != 1
        or library.get("Symbol") != item.symbol
        or library.get("Footprint") not in ("", None)
        or attrs.get("Footprint") not in ("", None)
    ):
        raise ValueError("网标与器件身份冲突")
    pin = binding.pins[0]
    # 网标可没有显示脚名，脚号和几何仍须完整。
    blank_names = {
        (a.line,)
        for a in pin.attributes
        if a.data.get("key") == "Pin Name" and a.data.get("value") == ""
    }
    if any(
        f.code != "ATTRIBUTE_VALUE_UNKNOWN" or f.lines not in blank_names for f in binding.findings
    ):
        raise ValueError("网标引脚缺证")
    name = _text(
        attrs.get("Global Net Name") or attrs.get("Name") or library.get("Global Net Name")
    )
    if attrs.get("Name") and attrs["Name"] != name:
        raise ValueError("网标名称冲突")
    x, y, _ = native_pin(item.source.data, pin.source.data)
    return local_point((x * 10, -y * 10)), name


def local_wires(wires: list[Wire], flags: dict[Point, str]) -> list[Wire]:
    """仅用精确落在唯一线组端点的库网标补充线组名。"""
    result = []
    used: set[Point] = set()
    for wire in wires:
        segments = tuple(
            replace(s, start=local_point(s.start), end=local_point(s.end)) for s in wire.segments
        )
        ends = {p for s in segments for p in (s.start, s.end)}
        hits = ends & flags.keys()
        names = {flags[p] for p in hits}
        if wire.net:
            names.add(wire.net)
        if len(names) > 1 or hits & used:
            raise ValueError("网标与线组冲突")
        used.update(hits)
        result.append(replace(wire, segments=segments, net=next(iter(names), wire.net)))
    if used != flags.keys():
        raise ValueError("网标缺少唯一导线端点")
    return result


def _references(
    binding: PinBinding,
    docs: dict[str, Document],
    roles: dict[str, str],
    attrs: dict[str, Any],
    library: dict[str, Any],
) -> tuple[str, tuple[str, str]]:
    item = binding.instance
    device = _text(attrs.get("Device"))
    symbol, footprint = _text(library.get("Symbol")), _text(library.get("Footprint"))
    if not device_matches(docs[device], symbol=symbol, footprint=footprint):
        raise ValueError("库默认引用冲突")
    # 导出可保留同源符号副本。实例脚号仍须逐一核对实际封装。
    if item.symbol != symbol:
        source = _meta(docs[_text(item.symbol)]).get("source")
        if (
            roles.get(symbol) != "PART"
            or not isinstance(source, str)
            or not source.strip()
            or _meta(docs[symbol]).get("source") != source
        ):
            raise ValueError("器件符号与库来源冲突")
    explicit = attrs.get("Footprint")
    fp = footprint if explicit in (None, "") else _text(explicit)
    embedded = item.source.data.get("attrs", {})
    identity = {
        "Device": device,
        "Symbol": item.symbol,
        "Footprint": fp,
        "Unique ID": item.uid,
        "Designator": item.designator,
    }
    if not isinstance(embedded, Mapping) or any(
        embedded.get(k, v) != v for k, v in identity.items()
    ):
        raise ValueError("原理图内嵌身份与实例属性冲突")
    if _instance_reference(binding, "Device") != device or _instance_reference(
        binding, "Footprint"
    ) not in (None, fp):
        raise ValueError("原理图器件或封装引用冲突")
    return fp, (symbol, footprint)


def _check_port(attrs: Mapping[str, Any], embedded: object) -> None:
    """端口须有明确的网络名，实例和内嵌字段均不能带物理身份。"""
    _text(attrs.get("Name"))
    if not isinstance(embedded, Mapping) or any(
        embedded.get(k) not in ("", None) or attrs.get(k) not in ("", None)
        for k in ("Footprint", "Designator", "Unique ID")
    ):
        raise ValueError("网络端口不能带有物理器件身份")
    if any(embedded.get(k, attrs.get(k)) != attrs.get(k) for k in ("Name", "Device", "Symbol")):
        raise ValueError("网络端口内嵌名称或库引用冲突")


def local_inventory(snapshot: SchematicSnapshot, board: str, pcb: Document) -> LocalInventory:
    docs = {d.uuid: d for d in snapshot.documents}
    pages = {o.page for o in snapshot.owners if o.board == board}
    roles = symbol_roles(snapshot)
    defaults = {}
    effective = {}
    devices = {}
    allowed: set[tuple[str, tuple[int, ...]]] = set()
    flags: dict[str, dict[Point, str]] = defaultdict(dict)
    flag_lines = set()
    all_bindings = bind_pins(snapshot)
    for binding in all_bindings:
        if binding.page not in pages:
            continue
        item = binding.instance
        role = roles.get(item.symbol or "")
        attrs = {str(a.data["key"]): a.data.get("value") for a in item.attributes}
        library = _device(docs, _text(attrs["Device"])) if "Device" in attrs else {}
        optional = _DISPLAY | library.keys()
        if role == "PART":
            uid = _text(item.uid)
            if uid in effective:
                raise ValueError("多单元器件身份不唯一")
            effective[uid], defaults[uid] = _references(binding, docs, roles, attrs, library)
            devices[uid] = attrs["Device"]
            optional.add("Footprint")
        elif role in ("NETFLAG", "NETPORT") and "Device" in attrs:
            if role == "NETPORT":
                _check_port(attrs, item.source.data.get("attrs", {}))
            pos, name = _flag(binding, attrs, library)
            if pos in flags[binding.page]:
                raise ValueError("同点网标重复")
            flags[binding.page][pos] = name
            flag_lines.add(item.source.line)
            optional.update({"Footprint", "Global Net Name"})
        # 仅投影当前页 COMPONENT 的显式空值；缺字段、错误类型及重复键均保留诊断。
        for attr in item.attributes:
            key = str(attr.data["key"])
            if (
                role == "NETPORT"
                and item.source.line in flag_lines
                and key in ("Unique ID", "Designator")
                and attr.data.get("value", False) in ("", None)
            ):
                allowed.add(("ATTRIBUTE_VALUE_UNKNOWN", (attr.line,)))
                continue
            if key.strip().casefold() == "net":
                raise ValueError("器件上的网络属性未绑定引脚或线组")
            if key not in optional:
                continue
            key = key.strip().casefold()
            if key in {
                "unique id",
                "designator",
                "device",
                "symbol",
                "net",
                "no_connect",
                "pin number",
                "pin name",
                "pin type",
            }:
                continue
            if key in {"footprint", "global net name"} and not (
                item.source.line in flag_lines or (key == "footprint" and role == "PART")
            ):
                continue
            if attr.data.get("value", False) in ("", None):
                allowed.add(("ATTRIBUTE_VALUE_UNKNOWN", (attr.line,)))

    host = read_host_pcb(
        snapshot,
        board=board,
        primary_pcb=pcb.uuid,
        expected_version=pcb.version or "",
        effective_footprints=effective,
    )
    if host.findings or {c.uid for c in host.components} != effective.keys():
        raise ValueError("宿主身份、图元或焊盘不完整")
    parts = {_text(c.uid): c for c in host.components}
    for uid, c in parts.items():
        embedded = c.source.data.get("attrs", {})
        if (
            devices[uid] != c.device
            or not isinstance(embedded, Mapping)
            or embedded.get("Footprint", c.footprint) != c.footprint
            or embedded.get("Device", c.device) != c.device
            or (
                effective[uid] != defaults[uid][1]
                and not any(a.data.get("key") == "Footprint" for a in c.attributes)
            )
        ):
            raise ValueError("PCB 器件或封装与原理图冲突")

    # NO_CONNECT 必须能反查本页实际引脚，且该脚所有焊盘确实无网。
    free: set[tuple[str, str]] = set()
    for binding in all_bindings:
        item = binding.instance
        if binding.page in pages and item.uid in parts and roles.get(item.symbol or "") == "PART":
            pads = parts[item.uid].pad_nets
            for pin in binding.pins:
                if {p.net for p in pads if p.number == pin.number} == {""}:
                    free.add((binding.page, item.source.local_id + "-" + pin.source.local_id))
    sheets = []
    for sheet in snapshot.sheets:
        if sheet.document.uuid in pages:
            ids = {r.local_id for r in sheet.document.records}
            parents = {r.data.get("parentId") for r in sheet.document.records if r.kind == "ATTR"}
            for r in sheet.document.records:
                if (
                    r.kind == "LINE"
                    and r.data.get("lineGroup") not in ids
                    and r.local_id not in parents
                    and r.data.keys() <= _DRAWING_FIELDS
                ):
                    allowed.add(("LINE_GROUP_DANGLING", (r.line,)))
                if r.kind == "ATTR" and r.data.get("key") == "NO_CONNECT":
                    parent = (sheet.document.uuid, str(r.data.get("parentId")))
                    if parent not in free:
                        raise ValueError("不连接标记缺少本页未连接引脚")
                    free.remove(parent)
                    allowed.add(("ATTRIBUTE_PARENT_MISSING", (r.line,)))
            sheet = replace(
                sheet, findings=tuple(f for f in sheet.findings if (f.code, f.lines) not in allowed)
            )
        sheets.append(sheet)
    archive = replace(snapshot, sheets=tuple(sheets))
    bindings = _physical(archive, board, local_flags=frozenset(flag_lines))
    if bindings.keys() != effective.keys():
        raise ValueError("图板物理器件覆盖不一致")
    return LocalInventory(archive, host, bindings, defaults, flags)
