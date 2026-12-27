"""电路模块自动发现：确定性拓扑 + 器件库语义 + 网络证据，拒绝只凭位号/名称下结论。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from contracts import (
    AmbiguousComponent,
    EvidenceItem,
    EvidenceSource,
    ModuleCandidate,
    ModulePartitionResult,
    NetClass,
    PortDirection,
    ResolutionStatus,
)
from eda_agent.circuit_graph.source_guard import relevant_pending, source_conflicts
from eda_agent.module_engine import (
    NetClassification,
    analyze_ambiguous_components,
    classify_nets,
    partition_modules,
)

from . import device_terms
from .models import (
    AssetCategory,
    AssetComponent,
    AssetPort,
    AssetPortCategory,
    AssetProvenance,
    CircuitAsset,
    ComponentInstanceRef,
    DiscoverySummary,
    MiningReport,
    ModuleCandidateSummary,
    OwnershipBinding,
    PcbAssetReference,
    PlacementRecord,
    PortPinMapping,
    QualityLevel,
    ReuseCapability,
    ReuseStatus,
    SchematicAssetReference,
    ValidationStatus,
)
from .module_check import DEFAULT_NEIGHBOR_MIL
from .ownership import load_ownership
from .project_parser import MinedComponent, MinedProject

_VOLTAGE_NET = re.compile(r"^(?:\+|V)?(\d+)(?:V(\d+))?V?$", re.I)
_VOLTAGE_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*V\s*(?:~|～|-|to)\s*(\d+(?:\.\d+)?)\s*V", re.I)
_CURRENT = re.compile(r"(\d+(?:\.\d+)?)\s*(m?A)\b", re.I)
_RESISTANCE = re.compile(r"(\d+(?:\.\d+)?)\s*(m?Ω|m?ohm|R)\b", re.I)
_VOLTAGE_SINGLE = re.compile(r"(\d+(?:\.\d+)?)\s*V\b", re.I)
_MCU_SIGNATURE = {"swdio", "swclk", "nrst"}
_SUPPORT_CAP_TAGS = ("电容", "mlcc", "cap", "钽电容")
_SUPPORT_RES_TAGS = ("电阻", "res", "采样电阻", "分流器")
_SUPPORT_IND_TAGS = ("电感", "inductor")
_SUPPORT_DIODE_TAGS = ("二极管", "肖特基", "整流")
_DIODE_MPN_PREFIX = re.compile(r"^(?:SS\d|MBR|BAT|1N\d|US1|ES1|FR\d|M7)", re.I)
_POWER_PERIPHERAL_ROLES = frozenset(
    {
        "power_inductor",
        "freewheel_diode",
        "feedback_or_compensation",
        "bootstrap_cap",
        "input_capacitor",
        "output_capacitor",
    }
)
_TVS_TAGS = ("瞬态抑制", "tvs", "esd", "静电", "压敏", "tvs二极管")
_CONNECTOR_TAGS = ("连接器", "端子", "排针", "排母", "插座", "接线端子")
_SWITCH_TAGS = ("开关", "按键", "按钮", "switch")
_FUSE_TAGS = ("保险丝", "熔断", "自恢复")
_MOTOR_TAGS = ("电机驱动", "h桥", "h-bridge", "有刷直流电机", "无刷直流电机", "步进电机驱动")
_BUCK_TERMS = ("降压", "buck", "step-down", "step down")
_BOOST_TERMS = ("升压", "boost", "step-up", "step up")
_BUCK_BOOST_TERMS = ("升降压", "buck-boost", "buck boost", "buck/boost")
_LDO_TERMS = ("线性稳压", "ldo", "low dropout", "低压差")
_OPAMP_TERMS = ("运算放大器", "运放", "比较器", "op amp", "opamp", "operational amplifier")
_LOGIC_TAGS = (
    "逻辑器件",
    "逻辑芯片",
    "缓冲器",
    "反相器",
    "与门",
    "或门",
    "与非门",
    "电平转换",
    "锁存器",
    "移位寄存器",
    "收发器",
)


@dataclass(slots=True)
class ModuleDraft:
    """模块候选草稿；在组装为 CircuitAsset 前完成成员/端口/证据统一核验。"""

    name: str
    category: AssetCategory
    subcategory: str | None
    members: set[str]
    anchor_uid: str | None
    evidence: list[EvidenceItem]
    confidence: float
    electrical_params: dict[str, Any] = field(default_factory=dict)
    known_issues: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    needs_review: bool = False
    member_roles: dict[str, str] = field(default_factory=dict)
    member_ownership: dict[str, str] = field(default_factory=dict)
    output_nets: set[str] = field(default_factory=set)
    input_nets: set[str] = field(default_factory=set)
    bus_nets: dict[str, str] = field(default_factory=dict)
    analog_nets: set[str] = field(default_factory=set)
    reset_nets: set[str] = field(default_factory=set)
    clock_nets: set[str] = field(default_factory=set)
    power_nets: set[str] = field(default_factory=set)
    # 稳定资产 ID 使用的锚点/核心成员快照；后续继承早期分区补充的外围不改变资产 ID。
    identity_members: set[str] | None = None


@dataclass(slots=True)
class MiningContext:
    """单个历史工程的挖掘上下文。"""

    project: MinedProject
    components: dict[str, MinedComponent]
    net_classes: dict[str, NetClassification]
    net_components: dict[str, set[str]]
    mcu_uids: set[str]
    ownership: OwnershipBinding | None = None

    def class_of(self, net: str) -> NetClassification | None:
        return self.net_classes.get(net)

    def is_power_or_ground(self, net: str) -> bool:
        classification = self.net_classes.get(net)
        return classification.is_power_or_ground if classification is not None else False

    def component_nets(self, uid: str) -> set[str]:
        component = self.components.get(uid)
        if component is None:
            return set()
        return component.nets()


def _text(component: MinedComponent) -> str:
    return component.semantic_text()


def _contains(text: str, terms: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(term.lower() in lowered for term in terms)


def _tags(component: MinedComponent, terms: tuple[str, ...]) -> bool:
    joined = " ".join(component.device_tags).lower()
    return any(term.lower() in joined for term in terms)


def _is_connector(component: MinedComponent) -> bool:
    text = _text(component)
    return _tags(component, _CONNECTOR_TAGS) or "connector" in text or "terminal" in text


def _is_switch(component: MinedComponent) -> bool:
    return _tags(component, _SWITCH_TAGS) and not _is_connector(component)


def _is_tvs(component: MinedComponent) -> bool:
    name = (component.part_name or component.mpn or "").upper()
    type_text = str(component.device_attributes.get("Type") or "").upper()
    return (
        _tags(component, _TVS_TAGS)
        or "TVS" in type_text
        or name.startswith(("SMBJ", "SMAJ", "SMCJ", "PESD", "ESD", "TVS"))
    )


def _is_fuse(component: MinedComponent) -> bool:
    return _tags(component, _FUSE_TAGS)


def _is_cace(component: MinedComponent) -> bool:
    return _tags(component, _SUPPORT_CAP_TAGS) or bool(
        component.value and re.match(r"^\d+(?:\.\d+)?\s*[pnuµm]?f$", component.value.strip(), re.I)
    )


def _is_resistor(component: MinedComponent) -> bool:
    if _is_tvs(component):
        return False
    return _tags(component, _SUPPORT_RES_TAGS) or (
        component.part_name or component.mpn or ""
    ).upper().startswith(("RES", "HOLRT"))


def _is_inductor(component: MinedComponent) -> bool:
    return _tags(component, _SUPPORT_IND_TAGS) or bool(
        component.value and re.search(r"\d+(?:\.\d+)?\s*[uµm]?H\b", component.value)
    )


def _is_diode(component: MinedComponent) -> bool:
    if _is_tvs(component):
        return False
    return _tags(component, _SUPPORT_DIODE_TAGS) and not _contains(
        _text(component), ("发光二极管", "led")
    )


def _is_crystal(component: MinedComponent) -> bool:
    # 不能用“晶体”泛匹配：“三极管/MOS管/晶体管”会被误判为晶振。
    tags = " ".join(component.device_tags).lower()
    part = (component.part_name or component.mpn or "").upper()
    return any(
        term in tags for term in ("晶振", "晶体谐振", "谐振器", "crystal", "xtal")
    ) or part.startswith(("HC-49", "SMD3225", "SMD2520", "XTAL"))


def _is_two_terminal_passive(component: MinedComponent) -> bool:
    return len(component.pads) == 2 and any(
        (
            _is_cace(component),
            _is_resistor(component),
            _is_inductor(component),
            _is_diode(component),
            _is_crystal(component),
        )
    )


def _is_ic(component: MinedComponent) -> bool:
    if _is_connector(component) or _is_switch(component):
        return False
    if len(component.pads) > 6:
        return True
    text = _text(component)
    return _contains(
        text,
        (
            "芯片",
            "集成电路",
            "单片机",
            "处理器",
            "逻辑器件",
            "运算放大",
            "稳压",
            "电机驱动",
            "接口芯片",
        ),
    )


def _is_mcu(component: MinedComponent) -> bool:
    text = _text(component)
    pins = {pin.name.lower() for pin in component.pins if pin.name}
    if _tags(component, ("单片机", "微控制器", "mcu", "mpu", "处理器", "cpu", "soc")):
        return True
    if _contains(text, device_terms.MCU_TERMS) and len(component.pads) >= 16:
        return True
    return _MCU_SIGNATURE <= pins and len(component.pads) >= 16


def _is_mcu_dev_board(component: MinedComponent) -> bool:
    return (
        _tags(component, ("开发板", "开发工具"))
        and len(component.pads) >= 16
        and _contains(_text(component), device_terms.MCU_TERMS)
    )


def _is_motor_driver(component: MinedComponent) -> bool:
    text = _text(component)
    if _tags(component, _MOTOR_TAGS) or _contains(text, _MOTOR_TAGS):
        return True
    attrs = component.device_attributes
    return "number of h-bridges" in " ".join(str(key).lower() for key in attrs) or (
        "h桥" in text or "h-bridge" in text
    )


def _is_buck_boost(component: MinedComponent) -> bool:
    text = _text(component)
    attrs = component.device_attributes
    function = f"{attrs.get('Function', '')} {attrs.get('Topology', '')}".lower()
    return _contains(text, _BUCK_BOOST_TERMS) or "升降压" in function


def _is_buck(component: MinedComponent) -> bool:
    text = _text(component)
    attrs = component.device_attributes
    function = f"{attrs.get('Function', '')} {attrs.get('Topology', '')}".lower()
    if _is_buck_boost(component) or _contains(text, _BOOST_TERMS) or "升压" in function:
        return False
    return _contains(text, _BUCK_TERMS) or "降压" in function


def _is_boost(component: MinedComponent) -> bool:
    text = _text(component)
    attrs = component.device_attributes
    function = f"{attrs.get('Function', '')} {attrs.get('Topology', '')}".lower()
    if _is_buck_boost(component) or _contains(text, _BUCK_TERMS) or "降压" in function:
        return False
    return _contains(text, _BOOST_TERMS) or "升压" in function


def _is_ldo(component: MinedComponent) -> bool:
    return _contains(_text(component), _LDO_TERMS)


def _is_comm(component: MinedComponent) -> bool:
    text = _text(component)
    if _tags(
        component,
        (
            "接口芯片",
            "usb芯片",
            "rs485",
            "rs-485",
            "rs232",
            "can收发",
            "串口芯片",
            "以太网",
            "usb转串口",
        ),
    ):
        return True
    part = (component.part_name or component.mpn or "").upper()
    return any(family in part for family in device_terms.COMMUNICATION) or _contains(
        text, ("usb转串口", "rs-485", "rs485收发", "can收发器")
    )


def _is_opamp(component: MinedComponent) -> bool:
    return _contains(_text(component), _OPAMP_TERMS)


def _is_logic(component: MinedComponent) -> bool:
    if _tags(component, _LOGIC_TAGS):
        return True
    part = (component.part_name or component.mpn or "").upper()
    return any(family.upper() in part for family in device_terms.LOGIC)


def _pin_names(component: MinedComponent) -> set[str]:
    return {pin.name.lower() for pin in component.pins if pin.name}


def _pin_names_on_net(component: MinedComponent, net: str) -> list[str]:
    names_by_number = component.pin_name_by_number()
    result: list[str] = []
    for pad in component.pads:
        if pad.net != net:
            continue
        name = names_by_number.get(pad.number)
        if name and name not in result:
            result.append(name)
    return result


def _matches_names(names: list[str], pattern: str) -> bool:
    regex = re.compile(pattern, re.I)
    return any(regex.search(name) for name in names)


def _has_pin(component: MinedComponent, pattern: str) -> bool:
    return _matches_names(sorted(_pin_names(component)), pattern)


def _pin_nets(component: MinedComponent, pattern: str) -> set[str]:
    names_by_number = component.pin_name_by_number()
    regex = re.compile(pattern, re.I)
    nets: set[str] = set()
    for pad in component.pads:
        if not pad.net:
            continue
        name = names_by_number.get(pad.number)
        if name and regex.search(name):
            nets.add(pad.net)
    return nets


def _direct_neighbors(ctx: MiningContext, uid: str) -> set[str]:
    result: set[str] = set()
    for net in ctx.component_nets(uid):
        result |= ctx.net_components.get(net, set()) - {uid}
    return result


def _passive_neighbors(ctx: MiningContext, uid: str, *, include_switches: bool = False) -> set[str]:
    result: set[str] = set()
    for other in _direct_neighbors(ctx, uid):
        comp = ctx.components.get(other)
        if comp is None:
            continue
        if _is_ic(comp) or _is_connector(comp):
            continue
        if _is_two_terminal_passive(comp) or (include_switches and _is_switch(comp)):
            result.add(other)
    return result


def _passives_on_net(ctx: MiningContext, net: str) -> set[str]:
    return {
        uid
        for uid in ctx.net_components.get(net, set())
        if uid in ctx.components
        and (_is_two_terminal_passive(ctx.components[uid]) or _is_switch(ctx.components[uid]))
        and not _is_connector(ctx.components[uid])
        and not _is_ic(ctx.components[uid])
    }


def _net_label(ctx: MiningContext, net: str) -> str:
    comps = sorted(ctx.net_components.get(net, set()))
    names = [ctx.components[uid].designator for uid in comps if uid in ctx.components]
    return f"{net}[{','.join(names[:6])}{'…' if len(names) > 6 else ''}]"


def _voltage_from_net(net: str) -> float | None:
    stripped = net.strip().replace("V3", "V3").replace("v", "V")
    match = _VOLTAGE_NET.match(stripped)
    if not match:
        return None
    if match.group(2) is not None:
        return float(f"{match.group(1)}.{match.group(2)}")
    return float(match.group(1))


def _parse_voltage_range(text: str) -> tuple[float, float] | None:
    match = _VOLTAGE_RANGE.search(text)
    if match:
        return float(match.group(1)), float(match.group(2))
    return None


def _parse_single_voltage(text: str) -> float | None:
    match = _VOLTAGE_SINGLE.search(text)
    if match:
        return float(match.group(1))
    return None


def _parse_current(text: str) -> float | None:
    match = _CURRENT.search(text)
    if not match:
        return None
    value = float(match.group(1))
    return value / 1000.0 if match.group(2).lower() == "ma" else value


def _parse_resistance(text: str) -> float | None:
    match = _RESISTANCE.search(text)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("m"):
        return value / 1000.0
    return value


def _new_evidence(
    source: EvidenceSource,
    summary: str,
    *,
    weight: float = 0.7,
    details: dict[str, Any] | None = None,
) -> EvidenceItem:
    return EvidenceItem(source=source, summary=summary, weight=weight, details=details or {})


def _is_ground(ctx: MiningContext, net: str) -> bool:
    classification = ctx.class_of(net)
    return classification is not None and classification.net_class is NetClass.GROUND


def _asset_id(project: MinedProject, draft: ModuleDraft) -> str:
    seed = json.dumps(
        {
            "source": project.project_id,
            "category": draft.category.value,
            "subcategory": draft.subcategory,
            "members": sorted(
                draft.identity_members if draft.identity_members is not None else draft.members
            ),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return f"asset-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


def _selected_attributes(component: MinedComponent) -> dict[str, str]:
    selected: dict[str, str] = {}
    keys = (
        "Value",
        "Manufacturer Part",
        "LCSC Part Name",
        "Supplier Part",
        "Supplier Footprint",
        "Manufacturer",
        "Datasheet",
        "Description",
        "Type",
        "Function",
        "Topology",
        "Input Voltage",
        "Output Voltage",
        "Output Current",
        "Output Current (Max)",
        "Peak Current",
        "Number of H-bridges",
        "Voltage - Supply",
        "Voltage Dropout",
        "Dropout Voltage",
        "Switching Frequency",
        "Tolerance",
        "Power(Watts)",
    )
    for key in keys:
        value = component.attributes.get(key)
        if value:
            selected[key] = value[:2000]
    for key, value in component.attributes.items():
        if key in selected:
            continue
        if re.search(
            r"(voltage|current|power|frequency|channel|interface|protocol|topology|function|h-bridge)",
            key,
            re.I,
        ):
            selected[key] = value[:500]
    return selected


def _component_record(
    component: MinedComponent, role: str, *, ownership: str | None = None
) -> AssetComponent:
    attributes = _selected_attributes(component)
    if ownership:
        attributes["historical.ownership"] = ownership
    return AssetComponent(
        unique_id=component.unique_id,
        designator=component.designator,
        value=component.value,
        mpn=component.mpn,
        part_name=component.part_name,
        device_uuid=component.device_uuid,
        footprint_uuid=component.footprint_uuid,
        role=role,
        pad_count=len(component.pads),
        pin_names=sorted({pin.name for pin in component.pins if pin.name}),
        device_tags=list(component.device_tags),
        attributes=attributes,
        schematic_doc_uuids=sorted({page for page, _ in component.schematic_refs}),
        schematic_primitive_ids=sorted({primitive for _, primitive in component.schematic_refs}),
        pcb_primitive_id=component.pcb_primitive_id,
    )


def _protocol_from_text(text: str) -> str | None:
    lowered = text.lower()
    for protocol, pattern in (
        ("RS485", r"rs-?485|485"),
        ("CAN", r"\bcan\b|can[hl]"),
        ("USB", r"usb|d\+|d-|dp|dm"),
        ("I2C", r"i2c|sda|scl"),
        ("SPI", r"spi|mosi|miso|sck"),
        ("UART", r"uart|txd?|rxd?"),
        ("SWD", r"swd|swdio|swclk"),
    ):
        if re.search(pattern, lowered):
            return protocol
    return None


def _port_for_net(
    ctx: MiningContext,
    draft: ModuleDraft,
    member_set: set[str],
    net: str,
) -> AssetPort:
    classification = ctx.class_of(net)
    if classification is not None and classification.net_class is NetClass.GROUND:
        category = AssetPortCategory.GROUND
        direction = PortDirection.POWER
    elif classification is not None and classification.net_class is NetClass.POWER:
        category = AssetPortCategory.POWER
        direction = PortDirection.POWER
    elif net in draft.power_nets:
        category = AssetPortCategory.POWER
        direction = PortDirection.POWER
    elif net in draft.bus_nets:
        category = AssetPortCategory.BUS
        direction = PortDirection.BIDIR
    elif net in draft.output_nets:
        category = AssetPortCategory.SIGNAL
        direction = PortDirection.OUT
    elif net in draft.input_nets:
        category = AssetPortCategory.CONTROL
        direction = PortDirection.IN
    elif net in draft.reset_nets:
        category = AssetPortCategory.RESET
        direction = PortDirection.BIDIR
    elif net in draft.clock_nets:
        category = AssetPortCategory.CLOCK
        direction = PortDirection.BIDIR
    elif net in draft.analog_nets:
        category = AssetPortCategory.ANALOG
        direction = PortDirection.BIDIR
    else:
        category = AssetPortCategory.SIGNAL
        direction = PortDirection.BIDIR

    functions: set[str] = set()
    for uid in member_set:
        component = ctx.components.get(uid)
        if component is None:
            continue
        for name in _pin_names_on_net(component, net):
            functions.add(name)
    if category in (AssetPortCategory.POWER, AssetPortCategory.GROUND):
        direction = PortDirection.POWER

    protocol: str | None = draft.bus_nets.get(net)
    if protocol is None:
        protocol = _protocol_from_text(net)
    if protocol is None:
        protocol = _protocol_from_text(" ".join(sorted(functions)))
    external = ctx.net_components.get(net, set()) - member_set
    is_power = classification is not None and classification.is_power_or_ground
    pin_mapping: list[PortPinMapping] = []
    for uid in sorted(member_set):
        component = ctx.components.get(uid)
        if component is None:
            continue
        pin_names = component.pin_name_by_number()
        pin_types = component.pin_type_by_number()
        for pad in sorted(
            (pad for pad in component.pads if pad.net == net), key=lambda p: p.number
        ):
            pin_mapping.append(
                PortPinMapping(
                    unique_id=uid,
                    designator=component.designator,
                    pin_number=pad.number or None,
                    pin_name=pin_names.get(pad.number),
                    pin_type=pin_types.get(pad.number),
                )
            )
    return AssetPort(
        net_name=net,
        category=category,
        direction=direction,
        protocol=protocol,
        functions=sorted(functions),
        connected_internal_pins=sum(
            1
            for uid in member_set
            if uid in ctx.components
            for pad in ctx.components[uid].pads
            if pad.net == net
        ),
        connected_external_components=len(external),
        is_shared_power=bool(is_power and external),
        direction_basis="由引脚功能名、网络语义与外部连接关系确定性推断",
        confidence=0.85 if functions else 0.55,
        notes=[
            f"外部连接器件：{', '.join(sorted(ctx.components[uid].designator for uid in external if uid in ctx.components)[:8])}"
        ]
        if external
        else [],
        pin_mapping=pin_mapping,
    )


def compute_content_digest(asset: CircuitAsset) -> str:
    data = asset.model_dump(mode="json")
    for key in (
        "content_digest",
        "revision",
        "created_at",
        "updated_at",
        "review_history",
        "duplicate_suggestions",
        "quality_level",
        "validation_status",
        "known_issues",
        "notes",
    ):
        data.pop(key, None)
    provenance = data.get("provenance")
    if isinstance(provenance, dict):
        provenance.pop("discovered_at", None)
        provenance.pop("source_path", None)
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_asset(ctx: MiningContext, draft: ModuleDraft) -> CircuitAsset:
    project = ctx.project
    valid_members = sorted(uid for uid in draft.members if uid in ctx.components)
    member_set = set(valid_members)
    issues = list(draft.known_issues)
    if len(valid_members) != len(draft.members):
        issues.append("候选成员中存在无法解析的器件 UID，已剔除")
    if not valid_members:
        raise ValueError("模块候选没有有效成员")

    touched_nets: set[str] = set()
    for uid in valid_members:
        touched_nets |= ctx.component_nets(uid)
    internal_nets: list[str] = []
    external_nets: list[str] = []
    for net in sorted(touched_nets):
        connected = ctx.net_components.get(net, set())
        if not ctx.is_power_or_ground(net) and connected and connected <= member_set:
            internal_nets.append(net)
        else:
            external_nets.append(net)

    ports = [_port_for_net(ctx, draft, member_set, net) for net in external_nets]
    components = [
        _component_record(
            ctx.components[uid],
            draft.member_roles.get(uid, "support"),
            ownership=draft.member_ownership.get(uid),
        )
        for uid in valid_members
    ]

    evidence = list(draft.evidence)
    if internal_nets:
        evidence.append(
            _new_evidence(
                EvidenceSource.TOPOLOGY,
                f"{len(internal_nets)} 条网络完全闭合在模块成员内部，作为模块边界证据",
                weight=0.8,
                details={"internal_nets": internal_nets[:40]},
            )
        )
    if external_nets:
        evidence.append(
            _new_evidence(
                EvidenceSource.TOPOLOGY,
                f"模块有 {len(external_nets)} 条外接网络，已区分电源/地与信号端口",
                weight=0.7,
                details={"external_ports": [port.net_name for port in ports[:40]]},
            )
        )
    anchor = draft.anchor_uid if draft.anchor_uid in member_set else valid_members[0]
    anchor_component = ctx.components[anchor]
    if anchor_component.device_tags:
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                f"锚点器件库分类标签：{'、'.join(anchor_component.device_tags)}",
                weight=0.7,
                details={"uid": anchor, "designator": anchor_component.designator},
            )
        )
    pin_names = sorted(
        {pin.name for uid in valid_members for pin in ctx.components[uid].pins if pin.name}
    )
    if pin_names:
        evidence.append(
            _new_evidence(
                EvidenceSource.PIN_FUNCTION,
                f"成员引脚功能名可核实：{'、'.join(pin_names[:18])}",
                weight=0.65,
                details={"pin_names": pin_names[:80]},
            )
        )

    missing_schematic = False
    missing_placement = False
    for uid in valid_members:
        component = ctx.components[uid]
        if not component.schematic_refs:
            issues.append(f"成员 {component.designator} 缺少原理图实例引用")
            missing_schematic = True
        if component.placement is None:
            issues.append(f"成员 {component.designator} 缺少 PCB 位姿")
            missing_placement = True
        if not component.library_verified:
            issues.append(f"成员 {component.designator} 的器件库引用未完全核实")

    pages = {page.page_uuid: page for page in project.pages}
    page_uuids: set[str] = set()
    for uid in valid_members:
        for page, _primitive in ctx.components[uid].schematic_refs:
            page_uuids.add(page)
    schematic_docs_set: set[str] = set()
    for page in page_uuids:
        page_info = pages.get(page)
        if page_info is not None and page_info.schematic_uuid:
            schematic_docs_set.add(page_info.schematic_uuid)
    schematic_docs = sorted(schematic_docs_set)
    schematic_ref = SchematicAssetReference(
        project_id=project.project_id,
        schematic_doc_uuids=schematic_docs,
        page_doc_uuids=sorted(page_uuids),
        page_names=sorted({pages[page].title for page in page_uuids if page in pages}),
        instances=[
            ComponentInstanceRef(unique_id=uid, doc_uuid=page, primitive_id=primitive)
            for uid, page, primitive in _component_refs(ctx, valid_members)
        ],
        notes=["原理图页与实例引用直接来自归档；引脚网络仍为派生/待核实状态"],
    )
    if not page_uuids:
        issues.append("成员缺少可定位的原理图页引用")
    placements_raw: list[tuple[MinedComponent, Any]] = [
        (ctx.components[uid], ctx.components[uid].placement)
        for uid in valid_members
        if ctx.components[uid].placement is not None
    ]
    chosen_anchor_uid: str | None = draft.anchor_uid
    if placements_raw:
        chosen_anchor_uid = (
            draft.anchor_uid
            if draft.anchor_uid in {item[0].unique_id for item in placements_raw}
            else placements_raw[0][0].unique_id
        )
        anchor_placement = next(
            (p for c, p in placements_raw if c.unique_id == chosen_anchor_uid),
            placements_raw[0][1],
        )
        placement_records = [
            PlacementRecord(
                unique_id=component.unique_id,
                designator=component.designator,
                x_mil=placement.x_mil,
                y_mil=placement.y_mil,
                relative_x_mil=round(placement.x_mil - anchor_placement.x_mil, 4),
                relative_y_mil=round(placement.y_mil - anchor_placement.y_mil, 4),
                angle_deg=placement.angle_deg,
                side=placement.side,
                footprint_uuid=component.footprint_uuid,
                locked=placement.locked,
            )
            for component, placement in placements_raw
        ]
    else:
        chosen_anchor_uid = draft.anchor_uid
        placement_records = []
        issues.append("模块成员缺少 PCB 相对布局证据")
    pcb_ref = PcbAssetReference(
        project_id=project.project_id,
        host_pcb_doc_uuid=project.pcb_doc_uuid,
        board_uuid=project.board_uuid,
        archive_sha256=project.sha256,
        anchor_uid=chosen_anchor_uid,
        placements=placement_records,
        notes=["Placement Asset 来源于历史 PCB 位姿，不含布线；复用前需重新检查板框与器件碰撞"],
    )

    all_have_schematic = all(bool(ctx.components[uid].schematic_refs) for uid in valid_members)
    all_have_placement = all(ctx.components[uid].placement is not None for uid in valid_members)
    reuse = ReuseCapability(
        schematic=all_have_schematic,
        placement=all_have_placement,
        routed=False,
        schematic_status=(
            ReuseStatus.REQUIRES_VERIFICATION if all_have_schematic else ReuseStatus.NOT_IMPLEMENTED
        ),
        placement_status=(
            ReuseStatus.REQUIRES_VERIFICATION if all_have_placement else ReuseStatus.NOT_IMPLEMENTED
        ),
        routed_status=ReuseStatus.NOT_IMPLEMENTED,
        notes=[
            "原理图与 PCB 布局复用层次已区分；本轮未实现通用 Routed Asset",
            "历史资产未经电气验证，任何真实 EDA 写入前必须经人工审批与 SafeExecutor",
        ],
    )

    structural_uncertain = draft.needs_review or missing_schematic or missing_placement
    validation = (
        ValidationStatus.NEEDS_REVIEW if structural_uncertain else ValidationStatus.UNVERIFIED
    )
    quality = QualityLevel.UNVERIFIED if structural_uncertain else QualityLevel.PARSED

    asset = CircuitAsset(
        asset_id=_asset_id(project, draft),
        name=draft.name,
        category=draft.category,
        subcategory=draft.subcategory,
        source_project=project.project_id,
        source_project_name=project.name,
        source_sha256=project.sha256,
        source_design_digest=project.design_digest,
        member_uids=valid_members,
        components=components,
        internal_nets=internal_nets,
        external_ports=ports,
        schematic_reference=schematic_ref,
        pcb_reference=pcb_ref,
        confidence=max(0.0, min(1.0, draft.confidence)),
        validation_status=validation,
        quality_level=quality,
        known_issues=sorted(dict.fromkeys(issues)),
        evidence=evidence,
        tags=sorted(dict.fromkeys(draft.tags)),
        electrical_params=draft.electrical_params,
        reuse=reuse,
        provenance=AssetProvenance(
            ownership=ctx.ownership,
            source_format=project.format,
            source_project_id=project.project_id,
            source_project_name=project.name,
            source_path=project.path,
            source_sha256=project.sha256,
            design_digest=project.design_digest,
            discovery_method="确定性 PCB 焊盘网表拓扑 + 器件库标签/参数 + 原理图引脚功能名",
            parse_warnings=list(project.warnings),
        ),
        content_digest="pending",
        notes="历史资产仅完成结构解析；电气与板级验证状态必须由工程师后续确认",
    )
    asset = asset.model_copy(update={"content_digest": compute_content_digest(asset)})
    return asset


def _component_refs(ctx: MiningContext, member_uids: list[str]) -> list[tuple[str, str, str]]:
    result: list[tuple[str, str, str]] = []
    for uid in member_uids:
        for page, primitive in ctx.components[uid].schematic_refs:
            result.append((uid, page, primitive))
    return result


# ---------------------------------------------------------------------------
# 确定性功能模块检测
# ---------------------------------------------------------------------------


def _detect_mcu(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped:
            continue
        if not (_is_mcu(component) or _is_mcu_dev_board(component)):
            continue
        dev_board = _is_mcu_dev_board(component) and not _tags(
            component, ("单片机", "微控制器", "mcu", "mpu")
        )
        members: set[str] = {component.unique_id}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        reset_nets: set[str] = set()
        clock_nets: set[str] = set()
        support_roles: dict[str, str] = {}
        reset_primary = {"NRST", "RST", "RESET", "XRS", "MCLR", "RESET_N"}
        clock_primary = {
            "XIN",
            "XOUT",
            "XTAL_IN",
            "XTAL_OUT",
            "OSC_IN",
            "OSC_OUT",
            "OSC32_IN",
            "OSC32_OUT",
            "HFXIN",
            "HFXOUT",
            "LFXIN",
            "LFXOUT",
            "HSE",
            "LSE",
        }
        boot_primary = {"BOOT", "BOOT0", "BOOT1"}
        for net in sorted(ctx.component_nets(component.unique_id)):
            if ctx.is_power_or_ground(net):
                continue
            names = _pin_names_on_net(component, net)
            primaries = {name.split("/", 1)[0].strip().upper() for name in names}
            net_upper = net.upper()
            is_reset = bool(primaries & reset_primary) or bool(
                re.search(r"(?:^|_)(?:NRST|RST|RESET)(?:_|$)", net_upper)
            )
            # 只接受主引脚名或网络名明确的振荡器引脚；禁止用 CLK_OUT 等复用功能名猜时钟。
            is_clock = bool(primaries & clock_primary) or bool(
                re.search(r"(?:^|_)(?:OSC_IN|OSC_OUT|XTAL_IN|XTAL_OUT|XIN|XOUT)(?:_|$)", net_upper)
            )
            is_rosc = (
                "ROSC" in primaries
                or any(re.search(r"(?:^|/)ROSC(?:/|$)", name.upper()) for name in names)
                or bool(re.search(r"(?:^|_)ROSC(?:_|$)", net_upper))
            )
            is_boot = bool(primaries & boot_primary) or bool(
                re.search(r"(?:^|_)BOOT\d?(?:_|$)", net_upper)
            )
            if is_reset:
                reset_nets.add(net)
                for other in _passives_on_net(ctx, net):
                    other_component = ctx.components[other]
                    if _is_ic(other_component) or _is_connector(other_component):
                        continue
                    members.add(other)
                    support_roles[other] = "reset_support"
            if is_clock:
                clock_nets.add(net)
                for other in _passives_on_net(ctx, net):
                    other_component = ctx.components[other]
                    if _is_ic(other_component) or _is_connector(other_component):
                        continue
                    members.add(other)
                    support_roles[other] = "clock_support"
            if is_rosc:
                clock_nets.add(net)
                for other in _passives_on_net(ctx, net):
                    other_component = ctx.components[other]
                    if _is_ic(other_component) or _is_connector(other_component):
                        continue
                    if _is_resistor(other_component) or _is_cace(other_component):
                        members.add(other)
                        support_roles[other] = "oscillator_resistor"
            if is_boot:
                for other in _passives_on_net(ctx, net):
                    other_component = ctx.components[other]
                    if _is_ic(other_component) or _is_connector(other_component):
                        continue
                    members.add(other)
                    support_roles[other] = "boot_config"
        # 晶体由实际器件类型识别；只有真实晶体网络才补入负载电容。
        for other in _direct_neighbors(ctx, component.unique_id):
            crystal_component = ctx.components.get(other)
            if crystal_component is None or crystal_component.unique_id in members:
                continue
            if _is_crystal(crystal_component):
                members.add(other)
                support_roles[other] = "clock_crystal"
                for net in ctx.component_nets(other):
                    if ctx.is_power_or_ground(net):
                        continue
                    clock_nets.add(net)
                    for cap in _passives_on_net(ctx, net):
                        if cap != component.unique_id and _is_cace(ctx.components[cap]):
                            members.add(cap)
                            support_roles[cap] = "clock_load_cap"
        if dev_board:
            issues.append("历史工程使用 MCU 开发板；板载最小系统细节在当前归档中不可见")
        if not reset_nets:
            issues.append("未识别到复位网络外围器件")
        if not clock_nets and not any(_is_crystal(ctx.components[uid]) for uid in members):
            issues.append("未识别到外部时钟或晶振网络；可能使用内部时钟，需人工确认")
        if len(members) == 1:
            issues.append("仅识别到主控器件，未识别到最小系统外围；不得据此宣称完整最小系统")
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "主控器件库分类/型号证据："
                + (
                    "、".join(component.device_tags)
                    or (component.part_name or component.mpn or "未知")
                ),
                weight=0.8,
                details={"designator": component.designator, "part": component.part_name},
            )
        )
        if _pin_names(component):
            evidence.append(
                _new_evidence(
                    EvidenceSource.PIN_FUNCTION,
                    "主控引脚功能名包含 MCU 特征：" + "、".join(sorted(_pin_names(component))[:24]),
                    weight=0.75,
                )
            )
        if reset_nets or clock_nets:
            evidence.append(
                _new_evidence(
                    EvidenceSource.TOPOLOGY,
                    f"通过 {sorted(reset_nets | clock_nets)} 与复位/时钟外围形成实际网络连接",
                    weight=0.8,
                    details={"reset_nets": sorted(reset_nets), "clock_nets": sorted(clock_nets)},
                )
            )
        part = _name_part(component)
        family = next(
            (family for family in device_terms.MCU_TERMS if family in _text(component)), None
        )
        supply_nets, supply_voltages = _supply_info(ctx, component)
        electrical = {
            "part": component.mpn or component.part_name,
            "manufacturer_part": component.device_attributes.get("Manufacturer Part"),
            "manufacturer": component.device_attributes.get("Manufacturer"),
            "pin_count": len(component.pads),
            "family": family,
            "has_reset_circuit_evidence": bool(reset_nets),
            "has_clock_circuit_evidence": bool(clock_nets),
            "is_development_board": dev_board,
            "supply_nets": supply_nets,
            "supply_voltages_v": supply_voltages,
            "features": _mcu_features(component),
        }
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_MCU_{'DevBoard' if dev_board else 'Minimum_System'}_{component.designator}",
                category=AssetCategory.MCU,
                subcategory="mcu_dev_board" if dev_board else "mcu_minimum_system",
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.84 if not dev_board and len(members) > 1 else 0.68,
                electrical_params=electrical,
                known_issues=issues,
                tags=[
                    "mcu",
                    family or "unknown_mcu",
                    "development_board" if dev_board else "minimum_system",
                ],
                needs_review=bool(issues),
                member_roles={component.unique_id: "anchor", **support_roles},
                reset_nets=reset_nets,
                clock_nets=clock_nets,
            )
        )
    return drafts


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")
    return cleaned or "unnamed"


def _detect_motor_drivers(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped:
            continue
        if not _is_motor_driver(component):
            continue
        members: set[str] = {component.unique_id}
        roles: dict[str, str] = {component.unique_id: "motor_driver"}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        output_nets = _pin_nets(component, r"^(?:OUT|OUTPUT|O[AB]\d*|A[12]|B[12]|MOTOR)\d*$")
        input_nets = _pin_nets(component, r"^(?:IN\d*|PWM|PH|EN[AB]?\d*|DIR|STEP|SLEEP|FAULT)$")
        sense_nets = _pin_nets(component, r"(?:ISEN|SENSE|CURRENT|IPROPI|^IS\d*$|^CS\d*$)")
        if not output_nets:
            issues.append("未通过引脚名识别到电机输出网络；可能是无引脚名或非标准符号")
        if not input_nets:
            issues.append("未通过引脚名识别到控制输入网络")
        # 当前感知/采样电阻
        shunt_candidates = {
            uid
            for uid in _direct_neighbors(ctx, component.unique_id)
            if _is_resistor(ctx.components[uid])
            and not _is_ic(ctx.components[uid])
            and (
                ctx.component_nets(uid)
                & (
                    sense_nets
                    | {
                        n
                        for n in ctx.component_nets(component.unique_id)
                        if re.search(r"(^|_)(IS|CS|SENSE)", n, re.I)
                    }
                )
            )
        }
        if not sense_nets:
            # 没有引脚名时，用网络名与采样电阻标签兜底，但明示证据较弱。
            shunt_candidates |= {
                uid
                for uid in _direct_neighbors(ctx, component.unique_id)
                if _is_resistor(ctx.components[uid])
                and _tags(ctx.components[uid], ("采样电阻", "分流器"))
            }
        for shunt in sorted(shunt_candidates):
            members.add(shunt)
            support_roles[shunt] = "current_sense_shunt"
            evidence.append(
                _new_evidence(
                    EvidenceSource.COMPONENT_ATTR,
                    f"采样电阻 {ctx.components[shunt].designator} 与驱动器的电流感知端共享网络",
                    weight=0.8,
                    details={"driver": component.unique_id, "shunt": shunt},
                )
            )
        # 输出网络上的二极管/电容/电阻（不含连接器、IC）属于本地输出侧外围。
        for net in sorted(output_nets):
            for uid in _passives_on_net(ctx, net):
                if uid == component.unique_id:
                    continue
                other = ctx.components[uid]
                if _is_ic(other) or _is_connector(other):
                    continue
                if other.unique_id in members:
                    continue
                members.add(uid)
                support_roles[uid] = "output_support"
        # 若完全无引脚名，用连接到驱动器且只连接非电源信号网络的二端器件做弱兜底。
        if not output_nets and not input_nets:
            for net in sorted(ctx.component_nets(component.unique_id)):
                if ctx.is_power_or_ground(net) or re.search(
                    r"^(SDA|SCL|SWD|TX|RX|USB|CAN)", net, re.I
                ):
                    continue
                others = ctx.net_components.get(net, set()) - {component.unique_id}
                if len(others) == 1 and any(_is_connector(ctx.components[o]) for o in others):
                    output_nets.add(net)
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "电机驱动器件证据："
                + (
                    "、".join(component.device_tags)
                    or (component.description or component.part_name or "未知")
                ),
                weight=0.85,
                details={"designator": component.designator},
            )
        )
        if output_nets or input_nets:
            evidence.append(
                _new_evidence(
                    EvidenceSource.PIN_FUNCTION,
                    f"电机驱动引脚功能证据：输出 {sorted(output_nets)}，控制 {sorted(input_nets)}",
                    weight=0.8,
                    details={"output_nets": sorted(output_nets), "input_nets": sorted(input_nets)},
                )
            )
        if not output_nets:
            issues.append("电机输出端口证据不足，需人工确认引脚/网络映射")
        if not input_nets:
            issues.append("控制输入端口证据不足，需人工确认来自主控或缓冲器的网络")
        if not sense_nets and not shunt_candidates:
            issues.append("未识别到电流采样外围（可能未设计或使用非标准采样方式）")
        if not _pin_names(component):
            issues.append("缺少可用的原理图引脚功能名，分类证据存在降级")
        output_current = _parse_current(
            str(
                component.device_attributes.get("Output Current")
                or component.device_attributes.get("Output Current (Max)")
                or ""
            )
        )
        peak_current = _parse_current(str(component.device_attributes.get("Peak Current") or ""))
        part = _name_part(component)
        motor_tags = ["motor_driver", _safe_name(part).lower()]
        if shunt_candidates:
            motor_tags.append("current_sense")
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_MotorDriver_{component.designator}",
                category=AssetCategory.MOTOR_DRIVER,
                subcategory="dc_motor_driver"
                if not _contains(_text(component), ("无刷", "bldc", "步进", "stepper"))
                else "motor_driver",
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.88 if output_nets and input_nets and not issues else 0.7,
                electrical_params={
                    "part": component.mpn or component.part_name,
                    "channels": 1,
                    "output_current_a": output_current,
                    "peak_current_a": peak_current,
                    "output_nets": sorted(output_nets),
                    "control_nets": sorted(input_nets),
                    "sense_nets": sorted(sense_nets),
                    "number_of_h_bridges": component.device_attributes.get("Number of H-bridges"),
                    "motor_type": "dc_brushed"
                    if "有刷" in _text(component)
                    or not _contains(_text(component), ("无刷", "bldc"))
                    else "bldc",
                    "supply_nets": _supply_info(ctx, component)[0],
                    "supply_voltages_v": _supply_info(ctx, component)[1],
                },
                known_issues=issues
                + ["输入/输出滤波与去耦电容位于共享网络，未自动纳入成员，需人工确认"],
                tags=motor_tags,
                needs_review=bool(issues),
                member_roles={**roles, **support_roles},
                output_nets=output_nets,
                input_nets=input_nets,
            )
        )
    return drafts


def _detect_power(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped:
            continue
        # 未覆盖的升降压拓扑不得硬套 Buck/Boost 规则；保守跳过，等待独立拓扑模板。
        if _is_buck_boost(component):
            continue
        is_buck = _is_buck(component)
        is_boost = _is_boost(component)
        is_ldo = _is_ldo(component)
        if not is_buck and not is_boost and not is_ldo:
            continue
        members: set[str] = {component.unique_id}
        roles: dict[str, str] = {component.unique_id: "power_ic"}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        output_nets: set[str] = set()
        input_nets = _pin_nets(component, r"^(?:VIN|IN|VI|VCC|VS|VBAT)\b|^(?:VIN|IN|VI)\d*$")
        switch_nets: set[str] = set()
        switch_inductors: list[str] = []
        fb_nets: set[str] = set()
        if is_buck:
            switch_nets = _pin_nets(component, r"^(?:SW|SWITCH|LX|PH)\d*$")
            boot_nets = _pin_nets(component, r"^(?:BOOT|BST)\d*$")
            fb_nets = _pin_nets(component, r"^(?:FB|VSENSE|VFB|ADJ|FEEDBACK)\d*$")
            comp_nets = _pin_nets(component, r"^COMP\d*$")
            en_nets = _pin_nets(component, r"^(?:EN|ENABLE|SHDN)\d*$")
            # 电感：优先接在开关引脚网络上的电感。
            inductors = [
                uid
                for uid in _direct_neighbors(ctx, component.unique_id)
                if _is_inductor(ctx.components[uid])
            ]
            switch_inductors = [uid for uid in inductors if ctx.component_nets(uid) & switch_nets]
            if not switch_inductors:
                switch_inductors = inductors
            if not switch_nets and switch_inductors:
                switch_nets = {
                    net for uid in switch_inductors for net in ctx.component_nets(uid)
                } & ctx.component_nets(component.unique_id)
            if switch_inductors:
                for uid in sorted(switch_inductors):
                    members.add(uid)
                    support_roles[uid] = "power_inductor"
                    other_nets = ctx.component_nets(uid) - switch_nets
                    for other_net in other_nets:
                        classification = ctx.class_of(other_net)
                        if (
                            classification is not None
                            and classification.net_class is NetClass.GROUND
                        ):
                            continue
                        output_nets.add(other_net)
                    evidence.append(
                        _new_evidence(
                            EvidenceSource.TOPOLOGY,
                            f"电感 {ctx.components[uid].designator} 与降压 IC 的开关网络 {sorted(switch_nets)} 连通",
                            weight=0.85,
                            details={"inductor": uid, "switch_nets": sorted(switch_nets)},
                        )
                    )
            else:
                issues.append("未识别到开关降压拓扑中的功率电感")
            # 续流二极管：接在开关网络上的非 TVS 二极管。
            for uid in sorted(
                {other for net in switch_nets for other in ctx.net_components.get(net, set())}
                - members
            ):
                other = ctx.components[uid]
                if _is_diode(other) or _is_tvs(other):
                    if _is_tvs(other):
                        continue
                    members.add(uid)
                    support_roles[uid] = "freewheel_diode"
                    evidence.append(
                        _new_evidence(
                            EvidenceSource.TOPOLOGY,
                            f"续流二极管 {other.designator} 与开关网络相连",
                            weight=0.75,
                        )
                    )
            for uid in sorted(
                uid
                for net in boot_nets
                for uid in _passives_on_net(ctx, net)
                if _is_cace(ctx.components[uid])
            ):
                members.add(uid)
                support_roles[uid] = "bootstrap_cap"
            for net in sorted(fb_nets | comp_nets):
                if ctx.is_power_or_ground(net):
                    continue
                for uid in _passives_on_net(ctx, net):
                    if (
                        uid in members
                        or _is_ic(ctx.components[uid])
                        or _is_connector(ctx.components[uid])
                    ):
                        continue
                    members.add(uid)
                    support_roles[uid] = "feedback_or_compensation"
            for net in sorted(en_nets):
                if ctx.is_power_or_ground(net):
                    continue
                external = ctx.net_components.get(net, set()) - {component.unique_id}
                if external and all(
                    not _is_ic(ctx.components[uid]) and not _is_connector(ctx.components[uid])
                    for uid in external
                ):
                    for uid in _passives_on_net(ctx, net):
                        members.add(uid)
                        support_roles[uid] = "enable_support"
            # 输出网络优先来自电感另一侧；若缺失则尝试由 VOUT/OUT 引脚判定。
            if not output_nets:
                output_nets |= _pin_nets(component, r"^(?:VOUT|OUT|VO)\d*$")
            if not output_nets:
                # 名称语义兜底：从器件属性或附近网络不含 SW 的电源语义网络。
                for net in ctx.component_nets(component.unique_id):
                    if net in switch_nets or ctx.is_power_or_ground(net):
                        continue
                    if re.match(r"^(\d+V\d*|\+?\d+V|\d+\.\d+V)$", net.strip(), re.I):
                        output_nets.add(net)
        elif is_boost:
            # Boost：输入 -> 电感 -> SW；输出由 VOUT/OUT 引脚决定，不能从电感另一端推断。
            switch_nets = _pin_nets(component, r"^(?:SW|SWITCH|LX|PH)\d*$")
            fb_nets = _pin_nets(component, r"^(?:FB|VSENSE|VFB|ADJ|FEEDBACK)\d*$")
            comp_nets = _pin_nets(component, r"^COMP\d*$")
            en_nets = _pin_nets(component, r"^(?:EN|ENABLE|SHDN)\d*$")
            output_nets |= _pin_nets(component, r"^(?:VOUT|OUT|VO)\d*$")
            inductors = [
                uid
                for uid in _direct_neighbors(ctx, component.unique_id)
                if _is_inductor(ctx.components[uid])
            ]
            switch_inductors = [
                uid for uid in inductors if ctx.component_nets(uid) & (switch_nets | input_nets)
            ]
            if not switch_inductors:
                switch_inductors = inductors
            if not switch_nets and switch_inductors:
                switch_nets = {
                    net for uid in switch_inductors for net in ctx.component_nets(uid)
                } & (ctx.component_nets(component.unique_id) - input_nets)
            for uid in sorted(switch_inductors):
                members.add(uid)
                support_roles[uid] = "power_inductor"
                evidence.append(
                    _new_evidence(
                        EvidenceSource.TOPOLOGY,
                        f"电感 {ctx.components[uid].designator} 与升压 IC 的输入/开关网络连通",
                        weight=0.8,
                        details={
                            "inductor": uid,
                            "switch_nets": sorted(switch_nets),
                            "input_nets": sorted(input_nets),
                        },
                    )
                )
            if not switch_inductors:
                issues.append("未识别到升压拓扑中的功率电感")
            for net in sorted(fb_nets | comp_nets):
                if ctx.is_power_or_ground(net):
                    continue
                for uid in _passives_on_net(ctx, net):
                    if (
                        uid in members
                        or _is_ic(ctx.components[uid])
                        or _is_connector(ctx.components[uid])
                    ):
                        continue
                    members.add(uid)
                    support_roles[uid] = "feedback_or_compensation"
            for net in sorted(en_nets):
                if ctx.is_power_or_ground(net):
                    continue
                external = ctx.net_components.get(net, set()) - {component.unique_id}
                if external and all(
                    not _is_ic(ctx.components[uid]) and not _is_connector(ctx.components[uid])
                    for uid in external
                ):
                    for uid in _passives_on_net(ctx, net):
                        members.add(uid)
                        support_roles[uid] = "enable_support"
        else:
            # LDO：直接由输出引脚识别，辅助网络按私有被动件归并。
            vout_nets = _pin_nets(component, r"^(?:VOUT|OUT|VO)\d*$")
            output_nets |= vout_nets
            if not output_nets:
                target = _parse_single_voltage(
                    str(component.device_attributes.get("Output Voltage") or "")
                )
                for net in sorted(ctx.component_nets(component.unique_id)):
                    if net in input_nets:
                        continue
                    if not ctx.is_power_or_ground(net):
                        continue
                    classification = ctx.class_of(net)
                    if classification is not None and classification.net_class is NetClass.GROUND:
                        continue
                    hint = _voltage_from_net(net)
                    if target is not None and hint is not None and abs(target - hint) < 0.05:
                        output_nets.add(net)
            if not input_nets:
                for net in sorted(ctx.component_nets(component.unique_id)):
                    if net in output_nets:
                        continue
                    classification = ctx.class_of(net)
                    if classification is not None and classification.net_class is NetClass.GROUND:
                        continue
                    if ctx.is_power_or_ground(net):
                        input_nets.add(net)
            if not input_nets:
                # 引脚名缺失时，尝试用器件属性的工作电压与网络电压匹配。
                input_nets |= _pin_nets(component, r"^(?:VIN|IN|VI)\d*$")
            for net in sorted(ctx.component_nets(component.unique_id)):
                if ctx.is_power_or_ground(net) or net in input_nets or net in output_nets:
                    continue
                names = _pin_names_on_net(component, net)
                if _matches_names(names, r"^(?:ADJ|BYP|FB|EN|ENABLE|NR)\d*$"):
                    for uid in _passives_on_net(ctx, net):
                        if (
                            uid in members
                            or _is_ic(ctx.components[uid])
                            or _is_connector(ctx.components[uid])
                        ):
                            continue
                        members.add(uid)
                        support_roles[uid] = "adjust_or_enable_support"
                        if _matches_names(names, r"^EN") and not any(
                            _is_ic(ctx.components[x]) for x in ctx.net_components.get(net, set())
                        ):
                            pass
        if not output_nets:
            issues.append("未识别到电源输出网络，端口和电压证据不足")
        if not input_nets:
            issues.append("未识别到电源输入网络，电压范围证据不足")
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "稳压器件库参数证据："
                + (
                    "；".join(
                        f"{key}={component.device_attributes.get(key)}"
                        for key in (
                            "LCSC Part Name",
                            "Topology",
                            "Function",
                            "Input Voltage",
                            "Output Voltage",
                            "Output Current",
                        )
                        if component.device_attributes.get(key)
                    )
                    or "、".join(component.device_tags)
                    or component.part_name
                    or "未知"
                ),
                weight=0.85,
                details={"designator": component.designator},
            )
        )
        output_voltage_hint = None
        for net in sorted(output_nets):
            hint = _voltage_from_net(net)
            if hint is not None:
                output_voltage_hint = hint
                break
        input_voltage_hint = None
        for net in sorted(input_nets):
            hint = _voltage_from_net(net)
            if hint is not None:
                input_voltage_hint = hint
                break
        attr_output_voltage = str(component.device_attributes.get("Output Voltage") or "")
        output_range = _parse_voltage_range(attr_output_voltage)
        output_single = (
            None if output_range is not None else _parse_single_voltage(attr_output_voltage)
        )
        input_attr = str(
            component.device_attributes.get("Input Voltage")
            or component.device_attributes.get("Voltage - Supply")
            or ""
        )
        input_range = _parse_voltage_range(input_attr)
        input_single = None if input_range is not None else _parse_single_voltage(input_attr)
        output_current = _parse_current(
            str(
                component.device_attributes.get("Output Current")
                or component.device_attributes.get("Output Current (Max)")
                or ""
            )
        )
        if (is_buck or is_boost) and not switch_inductors:
            issues.append("开关拓扑证据不完整（缺少电感），需人工确认是否为控制器方案")
        if not _pin_names(component):
            issues.append("缺少可用的原理图引脚功能名，稳压拓扑证据存在降级")
        if output_voltage_hint is None and output_single is None and output_range is None:
            issues.append("输出设定电压未知（仅能确认器件型号码）")
        part = _name_part(component)
        sub = "buck" if is_buck else ("boost" if is_boost else "ldo")
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_{sub.upper()}_{component.designator}",
                category=AssetCategory.POWER,
                subcategory=sub,
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.9
                if (
                    (is_buck and switch_inductors and output_nets and input_nets)
                    or (is_boost and switch_inductors and output_nets and input_nets)
                    or (is_ldo and output_nets and input_nets)
                )
                else 0.7,
                electrical_params={
                    "part": component.mpn or component.part_name,
                    "topology": sub,
                    "input_voltage_range_v": list(input_range) if input_range else None,
                    "input_voltage_v": input_voltage_hint
                    if input_voltage_hint is not None
                    else input_single,
                    "input_voltage_hint_from_net_v": input_voltage_hint,
                    "input_nets": sorted(input_nets),
                    "output_voltage_range_v": list(output_range) if output_range else None,
                    "output_voltage_v": output_voltage_hint
                    if output_voltage_hint is not None
                    else output_single,
                    "output_voltage_note": "由输出网络名或器件属性推断，尚未计算反馈分压比",
                    "output_voltage_hint_from_net_v": output_voltage_hint,
                    "output_current_max_a": output_current,
                    "output_nets": sorted(output_nets),
                    "switching_frequency_hz": component.device_attributes.get(
                        "Switching Frequency"
                    ),
                    "has_inductor": bool((is_buck or is_boost) and switch_inductors),
                    "has_feedback_network": bool((is_buck or is_boost) and fb_nets),
                },
                known_issues=issues
                + [
                    "输入/输出滤波电容与其他去耦电容由共享电源网络连接，未自动纳入成员；实际电容选型需复核"
                ],
                tags=["power", sub, _safe_name(part).lower()],
                needs_review=bool(issues),
                member_roles={**roles, **support_roles},
                output_nets=output_nets,
                input_nets=input_nets,
                power_nets=input_nets | output_nets,
            )
        )
    return drafts


def _detect_communication(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped or not _is_comm(component):
            continue
        members: set[str] = {component.unique_id}
        roles: dict[str, str] = {component.unique_id: "communication_ic"}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        bus_nets: dict[str, str] = {}
        uart_nets: set[str] = set()
        protocol = "unknown"
        component_text = _text(component)
        for candidate_protocol, pattern in (
            ("RS485", r"rs-?485|485"),
            ("CAN", r"\bcan\b|canh|canl"),
            ("USB", r"usb|d\+|d-|dp|dm"),
            ("RS232", r"rs-?232"),
        ):
            if re.search(pattern, component_text) or re.search(
                pattern, component.part_name or "", re.I
            ):
                protocol = candidate_protocol
                break
        bus_pattern = {
            "RS485": r"^(?:A|B|485_A|485_B|RS485_A|RS485_B|A\+|B-)$",
            "CAN": r"^(?:CANH|CANL|CAN_H|CAN_L)$",
            "USB": r"^(?:D\+|D-|DP|DM|USB_DP|USB_DM)$",
            "RS232": r"^(?:TXD?|RXD?|T1OUT|R1IN|T2OUT|R2IN)$",
        }.get(protocol, "")
        if bus_pattern:
            bus_nets = {
                net: protocol
                for pin in component.pins
                if pin.name and re.search(bus_pattern, pin.name, re.I)
                for pad in component.pads
                if pad.number == pin.number and pad.net
                for net in [pad.net]
            }
        #  USB-UART 芯片的 USB 差分对和 UART 边需要分别保留。
        usb_pin_nets = _pin_nets(component, r"^(?:D\+|D-|DP|DM|USB_DP|USB_DM)$")
        if usb_pin_nets:
            bus_nets.update({net: "USB" for net in usb_pin_nets})
        uart_nets |= _pin_nets(component, r"^(?:TXD?|RXD?)\d*$")
        # 私有网络上的被动件（USB-UART 晶振、上下拉等）纳入；连接器/MCU 排除。
        for net in sorted(ctx.component_nets(component.unique_id)):
            if ctx.is_power_or_ground(net):
                continue
            names = _pin_names_on_net(component, net)
            if _matches_names(names, r"(?:DE|RE|R\\?S|SHDN|EN|MODE)"):
                continue
            for uid in _passives_on_net(ctx, net):
                if uid == component.unique_id or uid in members:
                    continue
                if len(ctx.net_components.get(net, set()) - {component.unique_id}) <= 3:
                    members.add(uid)
                    support_roles[uid] = "communication_support"
        # 总线侧 ESD/TVS 与终端电阻属于接口外围，按标签包含。
        for net in sorted(set(bus_nets) | uart_nets):
            for uid in ctx.net_components.get(net, set()) - members:
                other = ctx.components.get(uid)
                if other is None or _is_ic(other) or _is_connector(other):
                    continue
                if _is_tvs(other) or _is_resistor(other) or _is_cace(other):
                    members.add(uid)
                    support_roles[uid] = "bus_protection_or_termination"
        for uid in sorted(members):
            other = ctx.components[uid]
            if _is_crystal(other):
                for net in ctx.component_nets(uid):
                    for cap in _passives_on_net(ctx, net):
                        if cap not in members and _is_cace(ctx.components[cap]):
                            members.add(cap)
                            support_roles[cap] = "clock_load_cap"
        if protocol == "unknown":
            # 接口芯片未能给出具体协议时，不伪造协议。
            protocol = "interface"
            issues.append("未能从器件库/引脚确定具体通信协议，协议证据不足")
        if not bus_nets and not uart_nets:
            issues.append("未识别到总线或串口引脚网络")
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "通信/接口器件库证据："
                + (
                    "、".join(component.device_tags)
                    or component.part_name
                    or component.mpn
                    or "未知"
                ),
                weight=0.8,
                details={"designator": component.designator, "protocol": protocol},
            )
        )
        if bus_nets or uart_nets:
            evidence.append(
                _new_evidence(
                    EvidenceSource.PIN_FUNCTION,
                    f"通信协议 {protocol} 的引脚网络证据：总线 {sorted(bus_nets)}，UART {sorted(uart_nets)}",
                    weight=0.75,
                )
            )
        part = _name_part(component)
        sub = f"{protocol.lower()}_{'bridge' if protocol == 'USB' and uart_nets else 'transceiver'}"
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_{protocol}_{component.designator}",
                category=AssetCategory.COMMUNICATION,
                subcategory=sub,
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.85
                if protocol not in ("unknown", "interface") and (bus_nets or uart_nets)
                else 0.65,
                electrical_params={
                    "part": component.mpn or component.part_name,
                    "protocol": protocol,
                    "bus_nets": sorted(bus_nets),
                    "uart_nets": sorted(uart_nets),
                    "channels": 1,
                },
                known_issues=issues
                + ["通信参数（波特率、终端匹配、隔离耐压等）未从历史工程完整核实"],
                tags=["communication", protocol.lower(), _safe_name(part).lower()],
                needs_review=bool(issues),
                member_roles={**roles, **support_roles},
                bus_nets=bus_nets,
            )
        )
    return drafts


def _detect_analog(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped or not _is_opamp(component):
            continue
        members: set[str] = {component.unique_id}
        roles: dict[str, str] = {component.unique_id: "analog_ic"}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        analog_nets: set[str] = set()
        frontier = {component.unique_id}
        seen = {component.unique_id}
        for _ in range(2):
            next_frontier: set[str] = set()
            for uid in sorted(frontier):
                for net in sorted(ctx.component_nets(uid)):
                    if ctx.is_power_or_ground(net):
                        continue
                    connected = ctx.net_components.get(net, set())
                    if any(
                        other in ctx.components
                        and (_is_ic(ctx.components[other]) or _is_connector(ctx.components[other]))
                        for other in connected - {uid}
                    ):
                        analog_nets.add(net)
                        continue
                    if len(connected) <= 4:
                        for other in _passives_on_net(ctx, net):
                            if other not in members and other not in seen:
                                members.add(other)
                                support_roles[other] = "analog_feedback_or_filter"
                                next_frontier.add(other)
            frontier = next_frontier
            seen |= frontier
        for net in sorted(ctx.component_nets(component.unique_id)):
            if ctx.is_power_or_ground(net) or net in analog_nets:
                continue
            if any(
                other not in members
                and not _is_ic(ctx.components[other])
                and not _is_connector(ctx.components[other])
                for other in ctx.net_components.get(net, set())
            ):
                analog_nets.add(net)
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "模拟器件库证据："
                + (
                    "、".join(component.device_tags)
                    or component.part_name
                    or component.mpn
                    or "未知"
                ),
                weight=0.8,
                details={"designator": component.designator},
            )
        )
        if not _pin_names(component):
            issues.append("缺少原理图引脚功能名，运放输入/输出端口证据不足")
        if len(members) == 1:
            issues.append("仅识别到运放器件，未识别到反馈/滤波外围；需人工确认")
        part = _name_part(component)
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_OpAmp_{component.designator}",
                category=AssetCategory.ANALOG,
                subcategory="operational_amplifier",
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.8 if len(members) > 1 else 0.65,
                electrical_params={
                    "part": component.mpn or component.part_name,
                    "device_tags": list(component.device_tags),
                },
                known_issues=issues,
                tags=["analog", "opamp", _safe_name(part).lower()],
                needs_review=bool(issues),
                member_roles={**roles, **support_roles},
                analog_nets=analog_nets,
            )
        )
    return drafts


def _detect_logic(ctx: MiningContext, skipped: set[str]) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped or not _is_logic(component):
            continue
        members: set[str] = {component.unique_id}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        for net in sorted(ctx.component_nets(component.unique_id)):
            if ctx.is_power_or_ground(net):
                continue
            connected = ctx.net_components.get(net, set())
            if any(
                other in ctx.components and _is_ic(ctx.components[other])
                for other in connected - {component.unique_id}
            ):
                continue
            for uid in _passives_on_net(ctx, net):
                if uid not in members and _is_two_terminal_passive(ctx.components[uid]):
                    # 仅纳入网络规模很小的本地上下拉；避免把总线终端并入逻辑模块。
                    if len(connected) <= 3:
                        members.add(uid)
                        support_roles[uid] = "logic_support"
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                "逻辑器件库证据："
                + (
                    "、".join(component.device_tags)
                    or component.part_name
                    or component.mpn
                    or "未知"
                ),
                weight=0.75,
            )
        )
        if len(members) == 1:
            issues.append("仅识别到逻辑器件本体，未识别外围网络；需人工确认是否构成可复用模块")
        if not _pin_names(component):
            issues.append("缺少原理图引脚功能名，逻辑功能与端口映射未完全核实")
        part = _name_part(component)
        drafts.append(
            ModuleDraft(
                name=f"{_safe_name(part)}_Logic_{component.designator}",
                category=AssetCategory.LOGIC,
                subcategory="logic_buffer_or_gate",
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.72 if not issues else 0.55,
                electrical_params={"part": component.mpn or component.part_name},
                known_issues=issues,
                tags=["logic", _safe_name(part).lower()],
                needs_review=True,
                member_roles={component.unique_id: "logic_ic", **support_roles},
            )
        )
    return drafts


def _detect_protection(ctx: MiningContext) -> list[ModuleDraft]:
    drafted_rails: set[str] = set()
    drafts: list[ModuleDraft] = []
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if not _is_tvs(component) and not _is_fuse(component):
            continue
        non_ground = [net for net in sorted(ctx.component_nets(component.unique_id))]
        rails = []
        for net in non_ground:
            classification = ctx.class_of(net)
            if classification is not None and classification.net_class.value == "GROUND":
                continue
            if ctx.is_power_or_ground(net):
                rails.append(net)
        if not rails:
            # 保护器件连接在总线或信号域时也保留，但不当作电源保护。
            rails = non_ground[:1]
        for rail in rails:
            if rail in drafted_rails:
                continue
            drafted_rails.add(rail)
            members: set[str] = {component.unique_id}
            support_roles: dict[str, str] = {}
            evidence: list[EvidenceItem] = []
            issues: list[str] = []
            # 收集同母线上的保护器件。
            for uid in sorted(ctx.net_components.get(rail, set())):
                if uid == component.unique_id:
                    continue
                other = ctx.components.get(uid)
                if other is None or _is_connector(other):
                    continue
                if _is_tvs(other) or _is_fuse(other):
                    members.add(uid)
                    support_roles[uid] = "protection_device"
            # 沿开关/保险丝向上游回溯（最多 3 跳），纳入保护路径上的开关，连接器只作外部接口。
            upstream_nets: set[str] = set()
            frontier = {rail}
            for _ in range(3):
                next_frontier: set[str] = set()
                for net in sorted(frontier):
                    for uid in ctx.net_components.get(net, set()):
                        other = ctx.components.get(uid)
                        if other is None or uid == component.unique_id:
                            continue
                        if _is_connector(other):
                            upstream_nets.add(net)
                            continue
                        if _is_switch(other) or _is_fuse(other):
                            members.add(uid)
                            support_roles[uid] = "input_switch_or_fuse"
                            next_frontier |= ctx.component_nets(uid) - {net}
                        elif _is_ic(other):
                            # 主控或后级电源芯片不是输入保护模块的成员。
                            upstream_nets.add(net)
                frontier = {net for net in next_frontier if not ctx.is_power_or_ground(net)}
            if not any(
                _is_switch(ctx.components[uid]) or _is_fuse(ctx.components[uid]) for uid in members
            ):
                issues.append("未识别到输入开关/保险丝；保护模块仅包含保护器件")
            evidence.append(
                _new_evidence(
                    EvidenceSource.COMPONENT_ATTR,
                    "保护器件库证据："
                    + (
                        "、".join(component.device_tags)
                        or component.part_name
                        or component.mpn
                        or "未知"
                    ),
                    weight=0.8,
                    details={"protected_net": rail},
                )
            )
            evidence.append(
                _new_evidence(
                    EvidenceSource.NET_SEMANTIC,
                    f"保护器件与受保护母线 {rail} 及地网络实际连接",
                    weight=0.75,
                )
            )
            protected_voltage = _voltage_from_net(rail)
            if protected_voltage is None:
                protected_voltage = _parse_single_voltage(
                    str(
                        component.device_attributes.get("Voltage - Supply")
                        or component.device_attributes.get("Working Voltage")
                        or ""
                    )
                )
            drafts.append(
                ModuleDraft(
                    name=f"Protection_{_safe_name(rail)}_{component.designator}",
                    category=AssetCategory.PROTECTION,
                    subcategory="tvs_input_protection"
                    if _is_tvs(component)
                    else "fuse_or_input_protection",
                    members=members,
                    anchor_uid=component.unique_id,
                    evidence=evidence,
                    confidence=0.82,
                    electrical_params={
                        "protected_net": rail,
                        "protected_voltage_v": protected_voltage,
                        "upstream_nets": sorted(upstream_nets),
                        "tvs_part": component.mpn or component.part_name,
                    },
                    known_issues=issues + ["浪涌/钳位电压等级与保险丝熔断特性未进行确定性校验"],
                    tags=["protection", _safe_name(rail).lower()],
                    needs_review=bool(issues),
                    member_roles={component.unique_id: "protection_device", **support_roles},
                    input_nets=upstream_nets,
                    power_nets={rail} | upstream_nets,
                )
            )
    return drafts


def _detect_signal_acquisition(
    ctx: MiningContext, skipped: set[str], claimed_members: set[str]
) -> list[ModuleDraft]:
    drafts: list[ModuleDraft] = []
    # 1) 采样电阻 / 分流器（未被电机驱动资产纳入的独立电流采样）
    for component in sorted(ctx.components.values(), key=lambda item: item.designator):
        if component.unique_id in skipped or component.unique_id in claimed_members:
            continue
        is_shunt = _tags(component, ("采样电阻", "分流器")) or (
            component.attributes.get("Type") == "采样电阻"
        )
        if not is_shunt:
            continue
        members: set[str] = {component.unique_id}
        support_roles: dict[str, str] = {}
        evidence: list[EvidenceItem] = []
        issues: list[str] = []
        non_ground = [
            net for net in ctx.component_nets(component.unique_id) if not _is_ground(ctx, net)
        ]
        if not non_ground:
            issues.append("采样电阻未找到非地信号网络")
        signal_nets = set(non_ground)
        for net in sorted(signal_nets):
            for uid in _passives_on_net(ctx, net):
                if uid != component.unique_id and uid not in members:
                    members.add(uid)
                    support_roles[uid] = "sense_filter"
            if any(
                other in ctx.components and _is_ic(ctx.components[other])
                for other in ctx.net_components.get(net, set()) - members
            ):
                evidence.append(
                    _new_evidence(
                        EvidenceSource.TOPOLOGY,
                        f"采样网络 {net} 连接到控制/采集器件",
                        weight=0.75,
                    )
                )
        if not any(
            other in ctx.components and _is_ic(ctx.components[other])
            for net in signal_nets
            for other in ctx.net_components.get(net, set()) - members
        ):
            issues.append("采样信号未连接到可核实的采集/控制器件")
        shunt_value = (
            component.value
            or component.attributes.get("LCSC Part Name")
            or component.attributes.get("Type")
        )
        evidence.append(
            _new_evidence(
                EvidenceSource.COMPONENT_ATTR,
                f"电流采样器件证据：{shunt_value or '未知'}",
                weight=0.75,
            )
        )
        part = component.designator
        drafts.append(
            ModuleDraft(
                name=f"CurrentSense_{part}",
                category=AssetCategory.SIGNAL_ACQUISITION,
                subcategory="current_sense_shunt",
                members=members,
                anchor_uid=component.unique_id,
                evidence=evidence,
                confidence=0.75 if not issues else 0.55,
                electrical_params={
                    "sense_type": "current_shunt",
                    "shunt_resistance_ohm": _parse_resistance(
                        str(component.value or component.attributes.get("LCSC Part Name") or "")
                    ),
                    "signal_nets": sorted(signal_nets),
                },
                known_issues=issues,
                tags=["signal_acquisition", "current_sense"],
                needs_review=bool(issues),
                member_roles={component.unique_id: "shunt", **support_roles},
                analog_nets=signal_nets,
            )
        )

    # 2) 电压分压检测：电阻跨接电源与 MCU 信号网络，并有下分压电阻到地。
    for net in sorted(ctx.net_components):
        if ctx.is_power_or_ground(net) or not ctx.net_components.get(net):
            continue
        connected = ctx.net_components[net]
        mcus = [uid for uid in connected if uid in ctx.mcu_uids]
        if not mcus:
            continue
        upper_resistors: set[str] = set()
        lower_resistors: set[str] = set()
        for uid in connected:
            resistor_component = ctx.components.get(uid)
            if resistor_component is None or not _is_resistor(resistor_component):
                continue
            other_nets = ctx.component_nets(uid) - {net}
            if any(
                ctx.is_power_or_ground(other) and not _is_ground(ctx, other) for other in other_nets
            ):
                upper_resistors.add(uid)
        signal_pin_names = [
            name
            for uid in connected
            if uid in ctx.mcu_uids
            for name in _pin_names_on_net(ctx.components[uid], net)
        ]
        if not (upper_resistors or signal_pin_names):
            continue
        if not upper_resistors:
            continue
        # 下分压电阻：连接同信号网络与地；如果找不到，则证据不足。
        for uid in connected:
            lower_component = ctx.components.get(uid)
            if (
                lower_component is None
                or not _is_resistor(lower_component)
                or uid in upper_resistors
            ):
                continue
            if any(_is_ground(ctx, other) for other in ctx.component_nets(uid)):
                lower_resistors.add(uid)
        if not lower_resistors:
            continue
        divider_members = upper_resistors | lower_resistors
        overlap_note = (
            "部分分压电阻已被其他资产识别，当前候选保留但需人工消重"
            if divider_members & claimed_members
            else ""
        )
        divider_roles = {uid: "divider_resistor" for uid in upper_resistors | lower_resistors}
        divider_issues: list[str] = []
        if overlap_note:
            divider_issues.append(overlap_note)
        if not any(
            re.search(r"adc|vref|sense|mon|bat|volt|temp", name, re.I) for name in signal_pin_names
        ):
            divider_issues.append("主控引脚名未明确标注 ADC/采样功能，需人工确认该分压是否用于采集")
        divider_evidence = [
            _new_evidence(
                EvidenceSource.TOPOLOGY,
                f"电压分压网络由电源经上分压电阻到 {net}，再经下分压电阻到地",
                weight=0.75,
                details={"upper": sorted(upper_resistors), "lower": sorted(lower_resistors)},
            )
        ]
        drafts.append(
            ModuleDraft(
                name=f"VoltageSense_{_safe_name(net)}",
                category=AssetCategory.SIGNAL_ACQUISITION,
                subcategory="voltage_divider",
                members=divider_members,
                anchor_uid=sorted(upper_resistors)[0],
                evidence=divider_evidence,
                confidence=0.6 if divider_issues else 0.75,
                electrical_params={"sense_type": "voltage_divider", "signal_nets": [net]},
                known_issues=divider_issues,
                tags=["signal_acquisition", "voltage_sense"],
                needs_review=bool(divider_issues),
                member_roles=divider_roles,
                analog_nets={net},
            )
        )
    return drafts


# ---------------------------------------------------------------------------
# 汇总入口
# ---------------------------------------------------------------------------


def _partition_summary(
    partition: ModulePartitionResult | None, assets: list[CircuitAsset]
) -> tuple[list[ModuleCandidateSummary], list[str], list[str]]:
    candidates: list[ModuleCandidateSummary] = [
        ModuleCandidateSummary(
            candidate_id=f"candidate-{asset.asset_id}",
            name=asset.name,
            category=asset.category,
            member_uids=list(asset.member_uids),
            confidence=asset.confidence,
            validation_status=asset.validation_status,
            evidence_summary=[item.summary for item in asset.evidence],
            asset_id=asset.asset_id,
        )
        for asset in assets
    ]
    ambiguous: list[str] = []
    unassigned: list[str] = []
    if partition is None:
        return candidates, ambiguous, unassigned
    asset_members = {uid for asset in assets for uid in asset.member_uids}
    for item in partition.ambiguous_components:
        line = (
            f"{item.designator}({item.component_unique_id}):{item.reason_code.value}:"
            f"{','.join(item.candidate_module_ids)}"
        )
        ambiguous.append(line)
    unassigned.extend(partition.unassigned_component_ids)
    for module in partition.modules:
        overlap = len(set(module.member_component_ids) & asset_members)
        if module.member_component_ids and overlap / len(module.member_component_ids) >= 0.5:
            continue
        candidates.append(
            ModuleCandidateSummary(
                candidate_id=f"candidate-{module.module_id}",
                name=module.name,
                category=AssetCategory.OTHER,
                member_uids=list(module.member_component_ids),
                confidence=module.confidence,
                validation_status=ValidationStatus.NEEDS_REVIEW,
                evidence_summary=[item.summary for item in module.evidence],
                asset_id=None,
            )
        )
    return candidates, ambiguous, unassigned


def _enrich_net_classes(
    project: MinedProject, components: dict[str, MinedComponent]
) -> dict[str, NetClassification]:
    """在既有语义分类上补充显式电压轨名与引脚功能证据（仍禁止仅凭高扇出判电源）。"""
    if project.graph is None:
        return {}
    classes = classify_nets(project.graph)
    rail_pattern = re.compile(r"^(?:[+-]?\d+(?:\.\d+)?V(?:\d+)?|\d+V\d+)$", re.I)
    power_pin_pattern = re.compile(r"^(?:VIN|VCC|VDD|VBAT|VSYS|VM|VBUS|AVDD|DVDD|PVDD|PWR)\b", re.I)
    ground_pin_pattern = re.compile(r"^(?:GND|VSS|PGND|AGND|DGND|EARTH|COM)\b", re.I)
    for net, endpoints in project.nets.items():
        current = classes.get(net)
        if current is not None and current.is_power_or_ground:
            continue
        evidence: list[EvidenceItem] = []
        if rail_pattern.match(net.strip()):
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.NET_SEMANTIC,
                    summary=f"网络名 {net} 具有明确电压轨语义",
                    details={"net": net},
                )
            )
        power_pins = set()
        ground_pins = set()
        for uid, _pad_id, number in endpoints:
            component = components.get(uid)
            if component is None:
                continue
            name = component.pin_name_by_number().get(number)
            if not name:
                continue
            if power_pin_pattern.match(name):
                power_pins.add(f"{component.designator}.{name}")
            if ground_pin_pattern.match(name):
                ground_pins.add(f"{component.designator}.{name}")
        if power_pins:
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.PIN_FUNCTION,
                    summary=f"网络 {net} 连接电源引脚 {sorted(power_pins)[:6]}",
                    details={"pins": sorted(power_pins)[:20]},
                )
            )
        if ground_pins:
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.PIN_FUNCTION,
                    summary=f"网络 {net} 连接地引脚 {sorted(ground_pins)[:6]}",
                    details={"pins": sorted(ground_pins)[:20]},
                )
            )
        if not evidence:
            continue
        if power_pins and ground_pins:
            net_class = NetClass.UNKNOWN
        elif ground_pins:
            net_class = NetClass.GROUND
        elif power_pins:
            net_class = NetClass.POWER
        else:
            # 仅有电压轨网络名时，按名称语义判为电源轨。
            net_class = NetClass.POWER
        classes[net] = NetClassification(
            net_key=net,
            net_class=net_class,
            evidence=tuple(evidence),
            fanout=len({uid for uid, _pad, _number in endpoints}),
        )
    return classes


def _name_part(component: MinedComponent) -> str:
    for candidate in (component.mpn, component.part_name, component.value):
        if candidate and re.search(r"[A-Za-z0-9]", candidate):
            return candidate
    return component.designator


def _supply_info(ctx: MiningContext, component: MinedComponent) -> tuple[list[str], list[float]]:
    nets = _pin_nets(component, r"^(?:VIN|VDD|VDDA|VCC|VM|VS|VBAT|VSYS|VBUS|VCORE)\d*$")
    voltages = sorted({voltage for net in nets if (voltage := _voltage_from_net(net)) is not None})
    return sorted(nets), voltages


def _mcu_features(component: MinedComponent) -> list[str]:
    pin_text = " ".join(pin.name for pin in component.pins if pin.name)
    text = f"{pin_text} {_text(component)}"
    features: set[str] = set()
    patterns = {
        "CAN": r"can(?:-?fd)?|can[hl]",
        "USB": r"usb|d\+|d-",
        "UART": r"uart|txd?|rxd?",
        "I2C": r"i2c|sda|scl",
        "SPI": r"spi|mosi|miso|sck",
        "ADC": r"adc|vref|a\d+_\d+|ain\d*",
        "SWD": r"swdio|swclk",
        "JTAG": r"jtag|tms|tck|tdi|tdo",
        "RTC": r"rtc",
        "OPAMP": r"opa\d*|opamp",
    }
    for feature, pattern in patterns.items():
        if re.search(pattern, text, re.I):
            features.add(feature)
    return sorted(features)


def _legacy_member_role(ctx: MiningContext, draft: ModuleDraft, component: MinedComponent) -> str:
    """为早期分区/局部导线补充来的成员分配可被完整性审计识别的角色。"""
    nets = component.nets()
    if draft.category is AssetCategory.MOTOR_DRIVER:
        if _is_connector(component):
            return "interface_peripheral"
        if (
            _is_two_terminal_passive(component)
            and nets
            and all(ctx.is_power_or_ground(net) for net in nets)
        ):
            return "local_power_decoupling"
        return "module_peripheral"

    if draft.category is AssetCategory.POWER:
        anchor = ctx.components.get(draft.anchor_uid or "")
        input_nets = set(draft.input_nets)
        output_nets = set(draft.output_nets)
        feedback_nets: set[str] = set()
        switch_nets: set[str] = set()
        boot_nets: set[str] = set()
        if anchor is not None:
            if not input_nets:
                input_nets = _pin_nets(anchor, r"^(?:VIN|IN|VI|VCC|VS|VBAT)\b|^(?:VIN|IN|VI)\d*$")
            if not output_nets:
                output_nets = _pin_nets(anchor, r"^(?:VOUT|OUT|VO)\d*$")
            feedback_nets = _pin_nets(anchor, r"^(?:FB|VSENSE|VFB|ADJ|FEEDBACK|COMP)\d*$")
            switch_nets = _pin_nets(anchor, r"^(?:SW|SWITCH|LX|PH)\d*$")
            boot_nets = _pin_nets(anchor, r"^(?:BOOT|BST)\d*$")
        has_ground = any(_is_ground(ctx, net) for net in nets)
        if _is_cace(component):
            if nets & input_nets and has_ground:
                return "input_capacitor"
            if nets & output_nets and has_ground:
                return "output_capacitor"
            if nets & boot_nets:
                return "bootstrap_cap"
            if nets & feedback_nets:
                return "feedback_or_compensation"
        if nets & feedback_nets:
            return "feedback_or_compensation"
        part = (component.part_name or component.mpn or "").upper()
        looks_like_diode = _is_diode(component) or bool(_DIODE_MPN_PREFIX.match(part))
        if looks_like_diode and nets & switch_nets and has_ground:
            return "freewheel_diode"
        if _is_inductor(component) and nets & switch_nets:
            return "power_inductor"
        if _is_connector(component):
            return "interface_peripheral"
        if (
            _is_two_terminal_passive(component)
            and nets
            and all(ctx.is_power_or_ground(net) for net in nets)
        ):
            return "local_power_decoupling"
        return "module_peripheral"

    if _is_connector(component):
        return "interface_peripheral"
    if (
        _is_two_terminal_passive(component)
        and nets
        and all(ctx.is_power_or_ground(net) for net in nets)
    ):
        return "local_power_decoupling"
    return "module_peripheral"


def _pending_power_neighbors(
    ctx: MiningContext, partition: ModulePartitionResult, anchor_uid: str
) -> dict[str, float]:
    """纯供电锚点可能尚无分区 ID。只展示同页同电源域内的就近候选，不裁定归属。"""
    pending = {
        a.component_unique_id
        for a in partition.ambiguous_components
        if a.reason_code.value == "SHARED_POWER_BRANCH"
    }
    anchor = ctx.components[anchor_uid]
    ref = anchor.placement
    if anchor_uid not in pending or not ref or len(anchor.schematic_refs) != 1:
        return {}
    nearby = {}
    for uid in pending - {anchor_uid}:
        part = ctx.components[uid]
        loc = part.placement
        if (
            not loc
            or loc.doc_uuid != ref.doc_uuid
            or len(part.schematic_refs) != 1
            or part.schematic_refs[0][0] != anchor.schematic_refs[0][0]
            or not part.nets() <= anchor.nets()
        ):
            continue
        distance = math.hypot(loc.x_mil - ref.x_mil, loc.y_mil - ref.y_mil)
        if distance <= DEFAULT_NEIGHBOR_MIL:
            nearby[uid] = distance
    return nearby


def _apply_legacy_partition_evidence(
    ctx: MiningContext,
    drafts: list[ModuleDraft],
    partition: ModulePartitionResult,
) -> None:
    """把早期 partition_modules/局部导线证据并入当前检测器的外围成员。

    当前类别检测器仍负责电源/驱动等锚点识别；早期分区只提供已有拓扑归属，不另起一套识别算法。
    仅并入非锚点外围，不跨公共电源/地网络扩张，也不替换当前类别判断。
    """
    project = ctx.project
    if project.graph is None:
        return

    modules_by_anchor: dict[str, ModuleCandidate] = {
        anchor: module for module in partition.modules for anchor in module.anchor_component_ids
    }
    all_anchors = {draft.anchor_uid for draft in drafts if draft.anchor_uid}
    sch_conflicts = {
        item.component_unique_id
        for item in partition.ambiguous_components
        if item.reason_code.value == "SCH_PCB_CONFLICT"
    }
    for draft in drafts:
        anchor_uid = draft.anchor_uid
        if not anchor_uid:
            continue
        if draft.category not in (AssetCategory.POWER, AssetCategory.MOTOR_DRIVER):
            continue
        added_any = False
        module = modules_by_anchor.get(anchor_uid)
        if module is not None:
            added: list[str] = []
            for uid in sorted(module.member_component_ids):
                if uid == anchor_uid or uid in draft.members or uid in all_anchors:
                    continue
                component = ctx.components.get(uid)
                if component is None:
                    continue
                role = _legacy_member_role(ctx, draft, component)
                if draft.category is AssetCategory.POWER and role not in _POWER_PERIPHERAL_ROLES:
                    continue
                draft.members.add(uid)
                draft.member_roles[uid] = role
                added.append(component.designator)
            if added:
                added_any = True
                draft.evidence.append(
                    _new_evidence(
                        EvidenceSource.TOPOLOGY,
                        f"复用早期模块分区 {module.module_id} 的外围归属："
                        f"{'、'.join(sorted(added))}；未并入其他模块锚点器件",
                        weight=0.8,
                        details={"module_id": module.module_id, "added": sorted(added)},
                    )
                )

        if draft.category is AssetCategory.POWER:
            local_added: list[str] = []
            for item in analyze_ambiguous_components(
                project.graph, partition, component_unique_ids=[anchor_uid]
            ):
                for relation in item.local_wire_relations:
                    net = relation.explicit_net_name
                    if not net:
                        continue
                    net_class = ctx.class_of(net)
                    if net_class is None or net_class.net_class is not NetClass.POWER:
                        continue
                    branch = project.graph.local_wires.get(relation.branch_key)
                    if branch is not None:
                        branch_uids = {
                            project.graph.pins[pin_key].component_unique_id
                            for pin_key in branch.connected_pin_keys
                            if pin_key in project.graph.pins
                        }
                        if branch_uids & (all_anchors - {anchor_uid}):
                            continue
                    for neighbor in relation.neighbor_details:
                        uid = str(neighbor.get("unique_id") or "")
                        if (
                            not uid
                            or uid in draft.members
                            or uid in all_anchors
                            or uid in sch_conflicts
                        ):
                            continue
                        component = ctx.components.get(uid)
                        if component is None:
                            continue
                        if (
                            len(component.pads) != 2
                            or _is_ic(component)
                            or _is_connector(component)
                        ):
                            continue
                        component_nets = component.nets()
                        if not component_nets or not all(
                            ctx.is_power_or_ground(component_net)
                            for component_net in component_nets
                        ):
                            continue
                        role = _legacy_member_role(ctx, draft, component)
                        if role not in _POWER_PERIPHERAL_ROLES:
                            continue
                        draft.members.add(uid)
                        draft.member_roles[uid] = role
                        local_added.append(component.designator)
            if local_added:
                added_any = True
                draft.evidence.append(
                    _new_evidence(
                        EvidenceSource.LOCAL_WIRE,
                        f"复用同页局部电源导线纳入外围：{'、'.join(sorted(local_added))}",
                        weight=0.85,
                        details={"added": sorted(local_added)},
                    )
                )

            nearby = _pending_power_neighbors(ctx, partition, anchor_uid) if module is None else {}
            if module is not None or nearby:
                has_input_cap = any(
                    "input" in role.lower() and "cap" in role.lower()
                    for role in draft.member_roles.values()
                )
                has_output_cap = any(
                    "output" in role.lower() and "cap" in role.lower()
                    for role in draft.member_roles.values()
                )
                recommended_added: list[str] = []
                for ambiguous in sorted(
                    partition.ambiguous_components,
                    key=lambda row: (
                        nearby.get(row.component_unique_id, 0),
                        row.component_unique_id,
                    ),
                ):
                    if ambiguous.reason_code.value != "SHARED_POWER_BRANCH":
                        continue
                    if module is None:
                        if ambiguous.component_unique_id not in nearby:
                            continue
                    elif ambiguous.recommended_module_id != module.module_id:
                        continue
                    component = ctx.components.get(ambiguous.component_unique_id)
                    if component is None or component.unique_id in draft.members:
                        continue
                    if component.unique_id in all_anchors or component.unique_id in sch_conflicts:
                        continue
                    if (
                        len(component.pads) != 2
                        or not _is_cace(component)
                        or not component.nets()
                        or not all(ctx.is_power_or_ground(net) for net in component.nets())
                    ):
                        continue
                    role = _legacy_member_role(ctx, draft, component)
                    if role == "input_capacitor" and not has_input_cap:
                        has_input_cap = True
                    elif role == "output_capacitor" and not has_output_cap:
                        has_output_cap = True
                    else:
                        continue
                    draft.members.add(component.unique_id)
                    draft.member_roles[component.unique_id] = role
                    draft.member_ownership[component.unique_id] = "CANDIDATE_LOW_CONFIDENCE"
                    recommended_added.append(f"{component.designator}:{role}")
                if recommended_added:
                    added_any = True
                    draft.evidence.append(
                        _new_evidence(
                            EvidenceSource.PCB_PROXIMITY,
                            "按共享电源支路的邻近推荐保留输入/输出电容候选："
                            + "、".join(sorted(recommended_added)),
                            weight=0.45,
                            details={
                                "added": sorted(recommended_added),
                                **({"anchor_distance_mil": nearby} if nearby else {}),
                            },
                        )
                    )
                    draft.known_issues = list(
                        dict.fromkeys(
                            [
                                *draft.known_issues,
                                "输入/输出电容中部分成员来自共享电源支路邻近推荐，"
                                "属于低置信度归属，需工程师复核",
                            ]
                        )
                    )

        if added_any:
            draft.known_issues = list(
                dict.fromkeys(
                    (
                        "已根据早期分区或局部导线补充外围候选，归属以逐件证据为准，"
                        "共享电源或地网络上的其余器件仍需人工确认"
                        if "未自动纳入成员" in issue
                        else issue
                    )
                    for issue in draft.known_issues
                )
            )


def _apply_reviewed_members(
    ctx: MiningContext, drafts: list[ModuleDraft], partition: ModulePartitionResult
) -> None:
    """在所有探测器与外围补充之后应用裁定，避免被邻近关系重新加回。"""
    if not partition.resolved_ambiguity_history:
        return
    owners = {uid: mod.module_id for mod in partition.modules for uid in mod.member_component_ids}
    for decision in partition.resolved_ambiguity_history:
        uid = decision.component_unique_id
        target = decision.resolved_module_id
        matches = [d for d in drafts if target and owners.get(d.anchor_uid or "") == target]
        for draft in drafts:
            if draft.anchor_uid == uid:
                # 保留锚点自身作可追溯的参考。共享锚点不可当作可独占裁切的成员。
                continue
            matches_target = target is not None and owners.get(draft.anchor_uid or "") == target
            if uid in draft.members and not matches_target:
                draft.members.remove(uid)
                draft.member_roles.pop(uid, None)
                draft.member_ownership.pop(uid, None)
            if matches_target and len(matches) == 1 and uid not in draft.members:
                # 同一粗分区可能对应多个功能草稿，不能只凭分区裁定向所有草稿复制器件。
                if not any(other.anchor_uid == uid for other in drafts):
                    draft.members.add(uid)
                    draft.member_roles[uid] = _legacy_member_role(ctx, draft, ctx.components[uid])


def _record_ownership_evidence(
    ctx: MiningContext, drafts: list[ModuleDraft], partition: ModulePartitionResult | None
) -> None:
    """按最终成员集记录分区事实。草稿纳入、邻近推荐均不能代替归属裁定。"""
    graph = ctx.project.graph
    if graph is None:
        return
    owners: dict[str, str] = {}
    states: dict[str, str] = {}
    decisions: dict[str, AmbiguousComponent] = {}
    related: dict[str, set[str]] = defaultdict(set)
    if partition is not None:
        for module in partition.modules:
            owners.update(dict.fromkeys(module.member_component_ids, module.module_id))
        states.update(dict.fromkeys(partition.shared_component_ids, "SHARED"))
        states.update(dict.fromkeys(partition.unassigned_component_ids, "UNASSIGNED"))
        for item in [*partition.resolved_ambiguity_history, *partition.ambiguous_components]:
            uid = item.component_unique_id
            decisions[uid] = item
            if item.resolution_status == ResolutionStatus.PENDING:
                states[uid] = item.resolution_status.value
            for mid in item.candidate_module_ids:
                related[mid].add(uid)
            if item.recommended_module_id:
                related[item.recommended_module_id].add(uid)

    for draft in drafts:
        anchor_module = owners.get(draft.anchor_uid or "")
        # 只关联分区明确列名的候选，不沿同名电源网络扩展，也不把外部候选并入成员。
        local_pending = (
            relevant_pending(graph, draft.members, partition) if partition else frozenset()
        )
        # 完整展示分区的关联提示，单独标出实际裁切边界需要解决的歧义。
        relevant = set(draft.members) | local_pending
        for member in draft.members:
            if member in owners:
                relevant.update(related[owners[member]])
        for uid in sorted(relevant):
            in_draft = uid in draft.members
            module_id = owners.get(uid)
            state = states.get(uid, "UNKNOWN")
            if module_id is not None and anchor_module is not None:
                state = "EXCLUSIVE" if module_id == anchor_module else "OTHER_MODULE"
            if in_draft:
                state = draft.member_ownership.setdefault(uid, state)
            component = ctx.components.get(uid)
            details: dict[str, Any] = {
                "partition_digest": partition.partition_digest if partition else None,
                "component_unique_id": uid,
                "designator": component.designator if component else None,
                "in_draft": in_draft,
                "ownership": state,
                "module_id": module_id,
                "reason_code": None,
                "candidate_module_ids": [],
                "conflicting_signals": [],
            }
            if uid in decisions:
                details.update(decisions[uid].model_dump(mode="json"))
                if decisions[uid].resolution_status == ResolutionStatus.PENDING:
                    details["blocks_local_extraction"] = uid in local_pending
            label = "草稿成员" if in_draft else "关联器件"
            summary = f"{label} {details['designator']}（{uid}）归属状态 {state}"
            if details["reason_code"]:
                if details["resolution_status"] != state:
                    summary += f"，裁定状态 {details['resolution_status']}"
                summary += f"，原因 {details['reason_code']}"
            draft.evidence.append(
                _new_evidence(EvidenceSource.TOPOLOGY, summary, weight=0.0, details=details)
            )
            if (in_draft and state != "EXCLUSIVE") or uid in local_pending:
                draft.needs_review = True
                draft.known_issues.append(f"{summary}，需复核模块边界")

        # 电气反证与分区相互独立，即使分区失败或某个成员已裁定，也须检查。
        conflicts = source_conflicts(graph, draft.members)
        if conflicts:
            summary = "图板证据冲突，禁止提取：" + "、".join(conflicts)
            draft.needs_review = True
            draft.known_issues.append(summary)
            draft.evidence.append(
                _new_evidence(
                    EvidenceSource.TOPOLOGY,
                    summary,
                    weight=0.0,
                    details={"source_conflicts": list(conflicts)},
                )
            )


def mine_project(
    project: MinedProject,
    *,
    library_root: Path | None = None,
    expected_ownership: OwnershipBinding | None = None,
) -> MiningReport:
    """对单个已解析工程执行模块发现；返回完整审计报告与资产候选。"""
    if expected_ownership and (library_root is None or not project.graph or not project.components):
        raise ValueError("无法按指定归属版本重新挖掘")
    if project.graph is None or not project.components:
        return MiningReport(
            project_id=project.project_id,
            project_name=project.name,
            source_sha256=project.sha256,
            design_digest=project.design_digest,
            summary=DiscoverySummary(
                warnings=["工程未形成可用板级连通图，未执行模块发现；不得伪造模块结果"]
                + list(project.warnings)
            ),
            assets=[],
            module_candidates=[],
        )
    net_components: dict[str, set[str]] = defaultdict(set)
    for net, endpoints in project.nets.items():
        for uid, _pad_id, _number in endpoints:
            net_components[net].add(uid)
    components = {component.unique_id: component for component in project.components}
    net_classes = _enrich_net_classes(project, components)
    mcu_uids = {
        component.unique_id
        for component in project.components
        if _is_mcu(component) or _is_mcu_dev_board(component)
    }
    ctx = MiningContext(
        project=project,
        components=components,
        net_classes=net_classes,
        net_components=dict(net_components),
        mcu_uids=mcu_uids,
    )
    drafts: list[ModuleDraft] = []
    claimed_anchors: set[str] = set()
    claimed_members: set[str] = set()
    for detector in (
        _detect_mcu,
        _detect_motor_drivers,
        _detect_power,
        _detect_communication,
        _detect_analog,
        _detect_logic,
    ):
        found = detector(ctx, claimed_anchors)
        for draft in found:
            if draft.anchor_uid and draft.anchor_uid in claimed_anchors:
                continue
            drafts.append(draft)
            if draft.anchor_uid:
                claimed_anchors.add(draft.anchor_uid)
            claimed_members |= draft.members
    for draft in _detect_protection(ctx):
        drafts.append(draft)
        if draft.anchor_uid:
            claimed_anchors.add(draft.anchor_uid)
    for draft in _detect_signal_acquisition(ctx, claimed_anchors, claimed_members):
        drafts.append(draft)
        if draft.anchor_uid:
            claimed_anchors.add(draft.anchor_uid)
        claimed_members |= draft.members
    for draft in drafts:
        if draft.identity_members is None:
            draft.identity_members = set(draft.members)
    messages: list[str] = []
    partition: ModulePartitionResult | None
    try:
        partition = partition_modules(project.graph)
        if partition.graph_digest != project.graph.graph_digest:
            raise ValueError("分区与源图摘要不一致")
    except Exception as exc:  # noqa: BLE001 - 允许保留草稿，但不能确认归属
        partition = None
        messages.append(f"模块分区失败，草稿成员归属未知：{type(exc).__name__}：{exc}")
    if partition is None and (expected_ownership or library_root is not None):
        raise ValueError("无法重建分区，禁止覆盖库中已复核的归属")
    if partition is not None:
        if library_root is not None:
            partition, ctx.ownership = load_ownership(
                project, partition, library_root, expected=expected_ownership
            )
        _apply_legacy_partition_evidence(ctx, drafts, partition)
        _apply_reviewed_members(ctx, drafts, partition)
    _record_ownership_evidence(ctx, drafts, partition)

    assets: list[CircuitAsset] = []
    seen_assets: set[str] = set()
    for draft in drafts:
        try:
            asset = _build_asset(ctx, draft)
        except ValueError as exc:
            messages.append(f"候选 {draft.name} 被舍弃：{exc}")
            continue
        if asset.asset_id in seen_assets:
            messages.append(f"候选 {draft.name} 与已有资产 {asset.asset_id} 重复，保留首个")
            continue
        seen_assets.add(asset.asset_id)
        assets.append(asset)
    candidates, ambiguous, unassigned = _partition_summary(partition, assets)
    category_counts: dict[str, int] = defaultdict(int)
    for asset in assets:
        category_counts[asset.category.value] += 1
    needs_review = sum(
        1 for asset in assets if asset.validation_status == ValidationStatus.NEEDS_REVIEW
    )
    summary = DiscoverySummary(
        categories=dict(sorted(category_counts.items())),
        candidate_count=len(candidates),
        asset_count=len(assets),
        needs_review_count=needs_review,
        ambiguous_components=ambiguous,
        ambiguity_evidence=list(partition.ambiguous_components) if partition else [],
        resolved_ambiguity_history=list(partition.resolved_ambiguity_history) if partition else [],
        ownership=ctx.ownership,
        graph_digest=project.graph.graph_digest,
        partition_digest=partition.partition_digest if partition else None,
        unassigned_components=unassigned,
        warnings=messages,
    )
    return MiningReport(
        project_id=project.project_id,
        project_name=project.name,
        source_sha256=project.sha256,
        design_digest=project.design_digest,
        summary=summary,
        assets=assets,
        module_candidates=candidates,
    )
