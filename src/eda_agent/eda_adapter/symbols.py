"""在同一只读快照内解析图页元件 → 符号 → 分部 → 引脚。保留原始引用和缺失诊断。"""

from collections import defaultdict
from dataclasses import dataclass

from .records import Atom, Document, required_text
from .schematic import Finding, Instance, SchematicSnapshot, _attributes


@dataclass(frozen=True, slots=True)
class PinDefinition:
    source: Atom
    number: str | None
    name: str | None
    pin_type: str | None
    attributes: tuple[Atom, ...]


@dataclass(frozen=True, slots=True)
class PinBinding:
    page: str
    instance: Instance
    pins: tuple[PinDefinition, ...]
    findings: tuple[Finding, ...]


def _parts(document: Document) -> dict[str, tuple[tuple[PinDefinition, ...], tuple[Finding, ...]]]:
    attrs: dict[str, list[Atom]] = defaultdict(list)
    parts = {r.local_id: r for r in document.records if r.kind == "PART"}
    unscoped: list[Finding] = []
    grouped: dict[str, list[Atom]] = defaultdict(list)
    for row in document.records:
        if row.kind == "ATTR":
            # 符号分部自身的属性没有父图元，不能并入引脚属性。
            if row.data.get("parentId") == "" and row.data.get("partId") in parts:
                continue
            attrs[required_text(row.data, "parentId", row.line)].append(row)
        elif row.kind == "PIN":
            part = row.data.get("partId")
            if not isinstance(part, str) or part not in parts:
                unscoped.append(Finding("PIN_PART_UNKNOWN", (row.line,)))
            else:
                grouped[part].append(row)
    result = {}
    for part, source in parts.items():
        pins: list[PinDefinition] = []
        findings = list(unscoped)
        numbers: dict[str, list[int]] = defaultdict(list)
        for row in grouped[part]:
            raw = tuple(attrs[row.local_id])
            values = _attributes(raw, findings)
            number = values.get("Pin Number")
            if number is None:
                findings.append(Finding("PIN_NUMBER_MISSING", (row.line,)))
            else:
                numbers[number].append(row.line)
            pins.append(
                PinDefinition(row, number, values.get("Pin Name"), values.get("Pin Type"), raw)
            )
        for lines in numbers.values():
            if len(lines) > 1:
                findings.append(Finding("PIN_NUMBER_AMBIGUOUS", tuple(lines)))
        if not pins:
            findings.append(Finding("PART_PINS_MISSING", (source.line,)))
        result[part] = (tuple(pins), tuple(findings))
    return result


def bind_pins(snapshot: SchematicSnapshot) -> tuple[PinBinding, ...]:
    """只读绑定模板，拒绝从位号、唯一候选或几何邻近推断。模板坐标不等同于图页触点。"""
    symbols = {doc.uuid: doc for doc in snapshot.documents if doc.kind == "SYMBOL"}
    compiled = {uid: _parts(doc) for uid, doc in symbols.items()}
    bindings = []
    for sheet in snapshot.sheets:
        for instance in sheet.instances:
            symbol = instance.symbol
            part = instance.part
            pins: tuple[PinDefinition, ...] = ()
            findings: tuple[Finding, ...]
            if symbol is None or symbol not in compiled:
                findings = (Finding("SYMBOL_UNRESOLVED", (instance.source.line,)),)
            elif part is None or part not in compiled[symbol]:
                findings = (Finding("PART_UNRESOLVED", (instance.source.line,)),)
            else:
                pins, findings = compiled[symbol][part]
            bindings.append(PinBinding(sheet.document.uuid, instance, pins, findings))
    return tuple(bindings)


def symbol_roles(snapshot: SchematicSnapshot) -> dict[str, str]:
    """按符号库 META 的 docType 区分实体和网络标识，未知角色不得靠位号猜测。"""
    roles = {
        2: "PART",
        17: "BLOCK_SYMBOL",
        18: "NETFLAG",
        19: "NETPORT",
        20: "SHEET_SYMBOL",
        21: "NONEELEC_SYMBOL",
        22: "SHORT_SYMBOL",
    }
    result = {}
    for doc in snapshot.documents:
        if doc.kind != "SYMBOL":
            continue
        rows = [r for r in doc.records if r.kind == "META"]
        if len(rows) == 1 and rows[0].local_id == "META":
            code = rows[0].data.get("docType")
            if type(code) is int and code in roles:
                result[doc.uuid] = roles[code]
    return result


def device_matches(device: Document | None, *, symbol: str | None, footprint: str | None) -> bool:
    """同一器件库记录必须唯一指回图页符号和 PCB 封装。"""
    if device is None or device.kind != "DEVICE" or not symbol or not footprint:
        return False
    metas = [row for row in device.records if row.kind == "META"]
    if len(metas) != 1 or metas[0].local_id != "META":
        return False
    attrs = metas[0].data.get("attributes")
    return (
        isinstance(attrs, dict)
        and attrs.get("Symbol") == symbol
        and attrs.get("Footprint") == footprint
    )
