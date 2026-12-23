"""历史电路资产功能完整性审计。

核心原则：
- 只有资产自身成员中带有明确角色/引脚/网络证据的外围，才算“资产自带”；
- 源工程共享电源网络上存在、但未纳入资产成员的电容、电阻、二极管只能列为外部候选，
  不能据此把资产宣称为完整电路；
- 当前确定性规则只覆盖 power/buck 与 power/ldo，其他类别明确标记 NOT_EVALUATED，
  不得把“未评估”当作“完整”；
- 仅消费资产快照或已解析的最终成员，不重新解析、不修改资产、不调用 EDA。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import Field

from contracts import ContractModel, ResolutionStatus
from eda_agent.module_engine.hierarchy import module_uid

from .models import AssetCategory, AssetComponent, CircuitAsset
from .project_parser import MinedComponent, MinedProject

RULE_VERSION = "phase4_2_function_completeness_r3"
RULE_SCOPE = (
    "先独立核对成员归属、相关待裁定器件和图板冲突。"
    "当前确定性规则覆盖 power/buck 与 power/ldo 的主器件、输入输出端口、"
    "功率电感两端、输入/输出滤波电容、反馈网络、自举电容与续流二极管复核。"
    "其他类别标记 NOT_EVALUATED"
)

_REQUIRED_COMPONENT_ROLE_CODES = frozenset(
    {
        "power_inductor",
        "input_capacitor",
        "output_capacitor",
        "feedback_network",
        "bootstrap_capacitor",
        "freewheel_diode",
    }
)
_BOOT_PINS = frozenset({"BOOT", "BST", "BS", "BOOTSTRAP", "BOOT1", "BST1"})
_FEEDBACK_PINS = frozenset({"FB", "VSENSE", "VFB", "ADJ", "FEEDBACK"})
_INPUT_FUNCTIONS = frozenset({"VIN", "IN", "VI", "VCC", "VS", "VBAT"})
_OUTPUT_FUNCTIONS = frozenset({"VOUT", "OUT", "VO"})
_SWITCH_FUNCTIONS = frozenset({"PH", "SW", "SWITCH", "LX"})
_GROUND_FUNCTIONS = frozenset({"GND", "PGND", "AGND", "VSS"})
_AUX_FUNCTIONS = frozenset(
    {"EN", "ENA", "ENB", "ENABLE", "SHDN", "ON/OFF", "NC", "N/C", "EP", "POWERPAD"}
)


class FunctionCompletenessStatus(StrEnum):
    """功能完整性裁决。"""

    COMPLETE_EVIDENCED = "COMPLETE_EVIDENCED"
    INCOMPLETE = "INCOMPLETE"
    NOT_EVALUATED = "NOT_EVALUATED"


class PeripheralStatus(StrEnum):
    """单个外围要求的状态。"""

    EVIDENCED_IN_ASSET = "EVIDENCED_IN_ASSET"
    MISSING_FROM_ASSET = "MISSING_FROM_ASSET"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


class PeripheralRequirement(ContractModel):
    """一条外围/功能要求及可追溯证据。"""

    code: str = Field(min_length=1)
    label: str = Field(min_length=1)
    required: bool = True
    blocking: bool = True
    status: PeripheralStatus
    member_designators: list[str] = Field(default_factory=list)
    external_candidates: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class FunctionCompletenessReport(ContractModel):
    """单个资产的功能完整性报告。"""

    schema_version: str = "phase4_2_function_completeness_report_v1"
    asset_id: str
    asset_name: str
    category: AssetCategory
    subcategory: str | None = None
    topology: str | None = None
    instance_id: str | None = None
    status: FunctionCompletenessStatus
    rule_version: str = RULE_VERSION
    requirements: list[PeripheralRequirement] = Field(default_factory=list)
    blocking_missing_codes: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def complete(self) -> bool:
        """仅当存在确定性评估且无阻断缺失时为真。"""
        return self.status is FunctionCompletenessStatus.COMPLETE_EVIDENCED


def _upper(value: str | None) -> str:
    return (value or "").strip().upper()


def _is_unconfirmed_ownership(component: AssetComponent) -> bool:
    # 旧快照没有逐件归属，不能从角色名倒推其已被确认。
    return _upper(component.attributes.get("historical.ownership")) != "EXCLUSIVE"


def _power_topology(part: MinedComponent | AssetComponent) -> str | None:
    """仅采信器件类别与拓扑属性。缺证、混合拓扑和矛盾属性都不套用单路模板。"""
    text = " ".join(
        [*part.device_tags, *(part.attributes.get(k, "") for k in ("Function", "Topology", "Type"))]
    ).lower()
    if re.search(r"升压|升降压|boost|step[- ]?up|buck[- /]?boost|反相", text):
        return None
    buck = bool(re.search(r"降压|\bbuck\b|step[- ]?down", text))
    ldo = bool(re.search(r"线性稳压|低压差稳压|\bldo\b|linear regulator", text))
    if buck == ldo:
        return None
    return "buck" if buck else "ldo"


def passive_kind(part: MinedComponent | AssetComponent) -> str | None:
    """按类别和带量纲数值判型，证据相互矛盾时不采信。"""
    tags = " ".join([*part.device_tags, part.attributes.get("Type", "")]).lower()
    if re.search(r"磁珠|共模|变压器|bead|transformer|发光|稳压二极管|led|tvs|esd", tags):
        return None
    value = (part.value or "").strip().replace("μ", "u").replace("µ", "u")
    # 容量与耐压组合标注仍须带明确单位，不能凭位号或裸数字判型。
    rated = re.fullmatch(r"(\d+(?:\.\d+)?\s*[pnum]?F)\s*/\s*\d+(?:\.\d+)?\s*V", value, re.I)
    if rated:
        value = rated[1]
    if re.fullmatch(r"0+(?:\.0+)?\s*[a-zΩ]*", value, re.I):
        return None
    kinds = {
        kind
        for kind, label, unit in (
            ("cap", r"电容|capacitor|mlcc", r"[pnum]?F"),
            ("ind", r"电感|inductor", r"[pnum]?H"),
            ("res", r"电阻|resistor", r"(?:[kM]|[mkM]?(?:Ω|ohm|R))"),
        )
        if re.search(label, tags) or re.fullmatch(r"\d+(?:\.\d+)?\s*" + unit, value, re.I)
    }
    return next(iter(kinds)) if len(kinds) == 1 else None


@dataclass(frozen=True)
class _WiredPart:
    """按脚号连接符号功能与焊盘网络。快照未保存的内部端点保持缺失。"""

    part: AssetComponent | MinedComponent
    pins: tuple[tuple[str, str, str], ...]  # 脚号、功能名、原样网络名
    pin_count: int
    names: frozenset[str]

    @classmethod
    def from_member(cls, part: MinedComponent) -> _WiredPart:
        by_number = part.pin_name_by_number()
        pins = tuple((p.number, _upper(by_number.get(p.number)), p.net) for p in part.pads)
        numbers = {pin.number for pin in part.pins}
        if len(numbers) != len(part.pins) or numbers != {p.number for p in part.pads}:
            pins = ()
        return cls(part, pins, len(part.pins), frozenset(_upper(p.name) for p in part.pins))

    @classmethod
    def from_snapshot(cls, asset: CircuitAsset, part: AssetComponent) -> _WiredPart:
        pins = tuple(
            (pin.pin_number or "", _upper(pin.pin_name), port.net_name)
            for port in asset.external_ports
            for pin in port.pin_mapping
            if pin.unique_id == part.unique_id and pin.designator == part.designator
        )
        return cls(part, pins, part.pad_count, frozenset(_upper(n) for n in part.pin_names))

    @property
    def mapped(self) -> bool:
        return (
            len(self.pins) == self.pin_count > 0
            and len({n for n, _, _ in self.pins}) == self.pin_count
            and all(n.strip() and net == net.strip() for n, _, net in self.pins)
        )

    @property
    def endpoints(self) -> set[str]:
        if not self.mapped or self.pin_count != 2:
            return set()
        nets = {net for _, _, net in self.pins}
        return nets if len(nets) == 2 and "" not in nets else set()

    def net(self, functions: Set[str]) -> str | None:
        nets = {net for _, name, net in self.pins if name in functions}
        return next(iter(nets)) if len(nets) == 1 and "" not in nets else None

    def evidence(self, *nets: str | None) -> str:
        # 证据按功能顺序列出脚号，端口改别名后仍能逐脚比对。
        refs = [
            f"{n}({name})" if name else n
            for target in nets
            for n, name, net in sorted(self.pins)
            if target and net == target
        ]
        return f"{self.part.designator}[{self.part.unique_id}]" + " → ".join(refs)


def _external_candidates(
    asset: CircuitAsset,
    *,
    nets: Set[str] | None = None,
    functions: Set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """从外部端口备注提取候选位号；仅做候选，不判定器件类型。"""
    candidates: list[str] = []
    evidence: list[str] = []
    net_names = {port.net_name for port in asset.external_ports}
    for port in asset.external_ports:
        port_nets = {port.net_name}
        port_functions = {_upper(function) for function in port.functions}
        if nets is not None:
            if not (port_nets & nets) and not (functions and port_functions & functions):
                continue
        elif functions and not (port_functions & functions):
            continue
        for note in port.notes:
            match = re.search(r"外部(?:连接)?器件[：:]\s*(.+)$", note.strip())
            raw = match.group(1) if match else note.strip()
            if not raw:
                continue
            parts = [
                part.strip()
                for part in re.split(r"[，,、;；\s]+", raw)
                if part.strip() and part.strip() not in net_names
            ]
            candidates.extend(parts)
            evidence.append(
                f"端口 {port.net_name}（{'/'.join(port.functions) or '未标注功能'}）"
                f"外部器件备注：{raw}"
            )
    return sorted(dict.fromkeys(candidates)), evidence


def _requirement(
    *,
    code: str,
    label: str,
    status: PeripheralStatus,
    required: bool = True,
    blocking: bool = True,
    members: list[str] | None = None,
    external: list[str] | None = None,
    evidence: list[str] | None = None,
    notes: list[str] | None = None,
) -> PeripheralRequirement:
    return PeripheralRequirement(
        code=code,
        label=label,
        required=required,
        blocking=blocking,
        status=status,
        member_designators=list(members or []),
        external_candidates=list(external or []),
        evidence=list(evidence or []),
        notes=list(notes or []),
    )


def _power_requirements(
    core: _WiredPart,
    members: list[_WiredPart],
    topology: str,
    *,
    asset: CircuitAsset | None = None,
    boundary_nets: Set[str] | None = None,
    board_scope: bool = False,
) -> list[PeripheralRequirement]:
    """仅检查单路稳压器。电气职责来自锚点引脚，网络字符串只参与相等性比较。"""
    parts = [p for p in members if p is not core]
    typed = [(p, passive_kind(p.part)) for p in parts]
    caps = [p for p, kind in typed if kind == "cap"]
    coils = [p for p, kind in typed if kind == "ind"]
    resistors = [p for p, kind in typed if kind == "res"]
    vin, gnd = core.net(_INPUT_FUNCTIONS), core.net(_GROUND_FUNCTIONS)
    sw = core.net(_SWITCH_FUNCTIONS)
    boot, fb = core.net(_BOOT_PINS), core.net(_FEEDBACK_PINS)
    output_type = _upper(core.part.attributes.get("Output Type"))
    fixed = output_type in {"固定", "固定输出", "FIXED"}
    adjustable = output_type in {"可调", "可调输出", "ADJUSTABLE"} or "ADJ" in core.names
    buck = topology == "buck"
    pinout = (
        core.mapped
        and all(name for _, name, _ in core.pins)
        and core.names == {name for _, name, _ in core.pins}
    )
    other_power = any(_power_topology(p.part) is not None for p in parts)
    known = (
        _INPUT_FUNCTIONS | _OUTPUT_FUNCTIONS | _GROUND_FUNCTIONS | _FEEDBACK_PINS | _AUX_FUNCTIONS
    )
    if buck:
        known |= _SWITCH_FUNCTIONS | _BOOT_PINS
    supported = (
        pinout
        and not other_power
        and core.names <= known
        and not any(name in {"NC", "N/C"} and net for _, name, net in core.pins)
    )
    requirements = [
        _requirement(
            code="power_ic",
            label="主电源器件",
            status=PeripheralStatus.EVIDENCED_IN_ASSET if supported else PeripheralStatus.UNKNOWN,
            members=[core.part.designator],
            evidence=[
                f"{core.evidence()} 的主器件类型为 {topology}",
                *(
                    []
                    if supported
                    else ["主器件逐脚映射缺失、引脚超出规则范围或存在多路及拓扑冲突"]
                ),
            ],
        )
    ]

    def opposite(candidates: list[_WiredPart], net: str | None) -> set[str]:
        return {end for p in candidates if net in p.endpoints for end in p.endpoints if end != net}

    # 输出由独立的输出脚、反馈采样或分压上臂定位，再检验电感两端。
    # 未知输出不能直接用“电感另一端”循环证明。固定输出无反馈脚时需输出滤波佐证。
    vout = core.net(_OUTPUT_FUNCTIONS)
    if buck and not core.names & _OUTPUT_FUNCTIONS:
        if fixed and core.names & _FEEDBACK_PINS:
            vout = fb
        elif fixed:
            outputs = opposite(coils, sw) & opposite(caps, gnd)
            vout = next(iter(outputs)) if len(outputs) == 1 else None
        elif fb:
            upper = opposite(resistors, fb) - {gnd}
            vout = next(iter(upper)) if len(upper) == 1 else None
    if vin == gnd:
        vin = None
    if sw in (vin, gnd):
        sw = None
    if vout in (vin, gnd, sw, boot) or (vout == fb and not fixed):
        vout = None

    def port(code: str, label: str, net: str | None, via: list[_WiredPart]) -> None:
        refs = [p.evidence(net) for p in via if net and any(n == net for _, _, n in p.pins)]
        if boundary_nets is not None and net not in boundary_nets:
            refs = []
        if asset and code != "ground_port":
            saved = asset.electrical_params.get(code.replace("_port", "_nets"))
            if not isinstance(saved, list) or saved != [net]:
                refs = []
        requirements.append(
            _requirement(
                code=code,
                label=label,
                status=PeripheralStatus.EVIDENCED_IN_ASSET if refs else PeripheralStatus.UNKNOWN,
                evidence=refs or [f"{label}缺少唯一、无冲突的引脚网络证据"],
            )
        )

    port("input_port", "电源输入端口", vin, [core])
    port("ground_port", "电源参考地", gnd, [core])
    port("output_port", "电源输出端口", vout, [core, *coils, *resistors] if buck else [core])

    def branch(
        code: str,
        label: str,
        candidates: list[_WiredPart],
        path: tuple[str | None, ...],
        functions: Set[str],
        *,
        required: bool = True,
        applicable: bool = True,
    ) -> None:
        # 一条路径的每段都须由同一只双端器件跨接。不能用两件各接一端来拼证据。
        segments = list(zip(path[:-1], path[1:], strict=True))
        hits = [[p for p in candidates if a and b and p.endpoints == {a, b}] for a, b in segments]
        proven = [p for group in hits for p in group]
        evidence = [
            f"{label}第 {index} 段 {p.evidence(a, b)}"
            for index, ((a, b), group) in enumerate(zip(segments, hits, strict=True), 1)
            for p in group
        ]
        anchor_pins = [f"{n}({name})" for n, name, _ in sorted(core.pins) if name in functions]
        if anchor_pins:
            evidence.append(f"锚点 {core.evidence()} 的相关引脚为 " + "、".join(anchor_pins))
        if board_scope and applicable:
            evidence.append("需核实的网络路径为 " + " → ".join(n or "待核" for n in path))
        outside: list[str] = []
        if asset is not None:
            focus = {"feedback_network": fb, "freewheel_diode": sw}.get(code, path[0])
            focus_nets = {focus} if focus else set()
            if not focus and code in {"input_capacitor", "output_capacitor"}:
                hints = asset.electrical_params.get(code.replace("_capacitor", "_nets"))
                if isinstance(hints, list):
                    focus_nets.update(h for h in hints if isinstance(h, str))
            outside, notes = _external_candidates(asset, nets=focus_nets, functions=functions)
            if not proven:
                evidence.extend(notes)
            for part in asset.components:
                if _is_unconfirmed_ownership(part) and part.role == code:
                    evidence.append(f"低置信度或归属未确认的候选 {part.designator} 未计入完整性")
        if not applicable:
            status = PeripheralStatus.NOT_APPLICABLE
            evidence = [f"主器件引脚与属性未要求外接{label}"]
        elif not candidates and code in {"power_inductor", "input_capacitor", "output_capacitor"}:
            status = PeripheralStatus.MISSING_FROM_ASSET
            evidence.append(f"最终成员中没有可核实的{label}器件")
        elif None in path or len(set(path)) != len(path):
            status = PeripheralStatus.UNKNOWN
            evidence.append(f"{label}关键端点缺失、重合或存在歧义")
        elif all(hits):
            status = PeripheralStatus.EVIDENCED_IN_ASSET
        elif not required:
            status = PeripheralStatus.UNKNOWN
            evidence.append(f"尚无{label}的确证，需人工复核")
        elif any(not p.mapped for p in candidates):
            status = PeripheralStatus.UNKNOWN
            evidence.append(f"{label}缺少完整的逐脚映射")
        else:
            status = PeripheralStatus.MISSING_FROM_ASSET
            evidence.append(f"最终成员内未找到符合两端连接的{label}")
        if status == PeripheralStatus.UNKNOWN:
            evidence.extend(
                f"{p.evidence()} 仅为候选，未核实两端" for p in candidates if not p.mapped
            )
        requirements.append(
            _requirement(
                code=code,
                label=label,
                status=status,
                required=required and applicable,
                blocking=required and applicable,
                members=sorted({p.part.designator for p in proven}) if applicable else [],
                external=outside,
                evidence=evidence,
            )
        )

    if buck:
        if len(opposite(coils, sw)) > 1:
            sw = None
        branch("power_inductor", "功率电感（开关脚至输出）", coils, (sw, vout), _SWITCH_FUNCTIONS)
    # 快照中的角色只能限定候选范围，不能代替实际两端。母版直接按双端路径核验。
    for code, label, rail, functions in (
        ("input_capacitor", "输入滤波电容", vin, _INPUT_FUNCTIONS),
        ("output_capacitor", "输出滤波电容", vout, _OUTPUT_FUNCTIONS),
    ):
        filters = [
            p
            for p in caps
            if not isinstance(p.part, AssetComponent)
            or p.part.role
            in {
                code,
                code.replace("_capacitor", "_cap"),
                code.replace("_capacitor", "_filter_capacitor"),
            }
        ]
        branch(code, label, filters, (rail, gnd), functions)
    sense = bool(core.names & _FEEDBACK_PINS)
    if fixed and sense and not adjustable:
        # 固定输出带采样脚时，直接回接也必须有证据。
        direct = fb is not None and fb == vout
        requirements.append(
            _requirement(
                code="feedback_network",
                label="固定输出采样",
                status=PeripheralStatus.EVIDENCED_IN_ASSET if direct else PeripheralStatus.UNKNOWN,
                evidence=[core.evidence(fb) + (" 直连输出" if direct else " 未核实直连输出")],
            )
        )
    else:
        if fb in (sw, boot, vin) or fixed:
            fb = None
        branch(
            "feedback_network",
            "反馈分压（输出至反馈脚至地）",
            resistors,
            (vout, fb, gnd),
            _FEEDBACK_PINS,
            applicable=adjustable
            or sense
            or not pinout
            or (not fixed and (buck or core.pin_count != 3)),
        )
    if buck:
        if boot in (vin, gnd, fb):
            boot = None
        branch(
            "bootstrap_capacitor",
            "自举电容（自举脚至开关脚）",
            caps,
            (boot, sw),
            _BOOT_PINS,
            applicable=not pinout or bool(core.names & _BOOT_PINS),
        )
        # 仅有明确同步整流证据时才豁免。否则缺少续流路径即保留阻断。
        rectification = _upper(core.part.attributes.get("Synchronous Rectification"))
        diodes = [
            p
            for p in parts
            if p.net({"A", "ANODE"}) == gnd
            and p.net({"K", "CATHODE"}) == sw
            and not re.search(
                r"发光|稳压二极管|led|tvs|esd|zener",
                " ".join([*p.part.device_tags, p.part.attributes.get("Type", "")]),
                re.I,
            )
        ]
        branch(
            "freewheel_diode",
            "续流二极管（阳极接地、阴极接开关脚）",
            diodes,
            (gnd, sw),
            _SWITCH_FUNCTIONS,
            applicable=rectification not in {"是", "YES", "TRUE", "1"},
        )
    return requirements


def board_power_requirements(
    members: tuple[MinedComponent, ...],
) -> dict[str, tuple[str, list[PeripheralRequirement]]]:
    """按主件分别核验整板双端支路。仅证明板上有这条路径，不宣称专属或选型合格。"""
    parts = [_WiredPart.from_member(p) for p in members]
    branches = [part for part in parts if part.pin_count == 2]
    results = {}
    for core in parts:
        topology = _power_topology(core.part)
        if topology and core.pin_count >= 3:
            results[core.part.unique_id] = (
                topology,
                _power_requirements(core, branches, topology, board_scope=True),
            )
    return results


def _source_blockers(asset: CircuitAsset) -> list[PeripheralRequirement]:
    """即使同类角色已有其他确定成员，也不能掩盖待裁定归属或独立的电气冲突。"""
    unconfirmed = {
        component.unique_id
        for component in asset.components
        if _is_unconfirmed_ownership(component)
    }
    conflicts: set[str] = set()
    for item in asset.evidence:
        details = item.details
        # 仅显式证明与局部裁切无关的外部提示可以排除。旧资产保持保守判定。
        if (
            details.get("resolution_status") == ResolutionStatus.PENDING
            and (details.get("in_draft") or details.get("blocks_local_extraction") is not False)
        ) or (details.get("in_draft") and details.get("ownership") != "EXCLUSIVE"):
            unconfirmed.add(str(details.get("component_unique_id") or "（缺少 UID）"))
        problems = details.get("source_conflicts")
        if problems:
            if isinstance(problems, (list, tuple)):
                conflicts.update(str(problem) for problem in problems)
            else:
                conflicts.add(str(problems))
    blockers: list[PeripheralRequirement] = []
    if unconfirmed:
        blockers.append(
            _requirement(
                code="ownership",
                label="模块边界归属待确认",
                status=PeripheralStatus.UNKNOWN,
                evidence=[
                    "成员或关联候选的归属未确认，器件 UID 为 " + "、".join(sorted(unconfirmed))
                ],
            )
        )
    if conflicts:
        blockers.append(
            _requirement(
                code="source_conflicts",
                label="图板电气冲突",
                status=PeripheralStatus.UNKNOWN,
                evidence=sorted(conflicts),
            )
        )
    return blockers


def _report(
    asset_id: str,
    name: str,
    category: AssetCategory,
    subcategory: str | None,
    topology: str | None,
    requirements: list[PeripheralRequirement],
) -> FunctionCompletenessReport:
    blocking = [
        item.code
        for item in requirements
        if item.blocking
        and item.status
        not in {PeripheralStatus.EVIDENCED_IN_ASSET, PeripheralStatus.NOT_APPLICABLE}
    ]
    if category is not AssetCategory.POWER or topology not in {"buck", "ldo"}:
        status = FunctionCompletenessStatus.NOT_EVALUATED
        notes = ["缺少适用的单路降压或线性稳压拓扑证据，不得标记为完整电路"]
    else:
        status = (
            FunctionCompletenessStatus.INCOMPLETE
            if blocking
            else FunctionCompletenessStatus.COMPLETE_EVIDENCED
        )
        notes = [
            "只计最终成员中有逐脚连接证据的外围，外部同网器件不计入。",
            "仅核验所列拓扑，不代表电气验证、额定值校核或实板验收。",
        ]
        if topology == "buck":
            notes.append("整流方式未标注时须核实续流路径，不能推定同步整流。")
    return FunctionCompletenessReport(
        asset_id=asset_id,
        asset_name=name,
        category=category,
        subcategory=subcategory,
        topology=topology,
        status=status,
        requirements=requirements,
        blocking_missing_codes=blocking,
        notes=notes,
    )


def audit_module_function_completeness(
    project: MinedProject,
    effective_uids: Set[str],
    anchor_uid: str,
    *,
    boundary_nets: Set[str] | None = None,
) -> FunctionCompletenessReport:
    """在换绑后的成员或脱源母版上复核。调用方另行核验归属、版本与图板一致性。"""
    parts = project.component_by_uid()
    if (
        anchor_uid not in effective_uids
        or not effective_uids <= parts.keys()
        or len(parts) != len(project.components)
    ):
        raise ValueError("功能复核需要明确的锚点与唯一、可定位的最终成员")
    anchor = parts[anchor_uid]
    topology = _power_topology(anchor)
    # 与外部候选、网络别名和文件位置无关。版本与来源仍由调用方的绑定记录确定。
    asset_id = module_uid([anchor_uid], effective_uids)
    requirements: list[PeripheralRequirement] = []
    if topology:
        wired = {uid: _WiredPart.from_member(parts[uid]) for uid in sorted(effective_uids)}
        requirements = _power_requirements(
            wired[anchor_uid], list(wired.values()), topology, boundary_nets=boundary_nets
        )
    return _report(
        asset_id,
        anchor.designator,
        AssetCategory.POWER if topology else AssetCategory.UNKNOWN,
        topology,
        topology,
        requirements,
    )


def audit_asset_function_completeness(asset: CircuitAsset) -> FunctionCompletenessReport:
    """快照只能证明已保存的成员端点，缺失的内部逐脚映射不得由角色补齐。"""
    sub = (asset.subcategory or "").strip().lower()
    declared = str(asset.electrical_params.get("topology") or "").strip().lower()
    topology = sub or declared
    requirements = _source_blockers(asset)
    if asset.category is AssetCategory.POWER and topology in {"buck", "ldo"}:
        members = [
            _WiredPart.from_snapshot(asset, part)
            for part in sorted(asset.components, key=lambda p: p.unique_id)
            if not _is_unconfirmed_ownership(part) and part.unique_id in asset.member_uids
        ]
        cores = [
            p
            for p in members
            if isinstance(p.part, AssetComponent) and p.part.role.strip().lower() == "power_ic"
        ]
        if (
            len(cores) != 1
            or (declared and declared != topology)
            or _power_topology(cores[0].part) != topology
            or (
                asset.pcb_reference.anchor_uid
                and asset.pcb_reference.anchor_uid != cores[0].part.unique_id
            )
        ):
            requirements.append(
                _requirement(
                    code="power_ic",
                    label="主电源器件",
                    status=PeripheralStatus.UNKNOWN,
                    evidence=["缺少唯一已确认的主器件、锚点或一致的拓扑证据"],
                )
            )
        else:
            requirements.extend(_power_requirements(cores[0], members, topology, asset=asset))
    return _report(
        asset.asset_id,
        asset.name,
        asset.category,
        asset.subcategory,
        topology or None,
        requirements,
    )


def summarize_function_completeness(
    reports: Iterable[FunctionCompletenessReport],
    *,
    rule_scope: str = RULE_SCOPE,
) -> dict[str, Any]:
    """汇总工作流所选资产的功能完整性结论。"""
    rows = list(reports)
    incomplete = [row for row in rows if row.status is FunctionCompletenessStatus.INCOMPLETE]
    not_evaluated = [row for row in rows if row.status is FunctionCompletenessStatus.NOT_EVALUATED]
    if not rows:
        status = "NOT_EVALUATED"
    elif incomplete:
        status = "INCOMPLETE"
    elif not_evaluated:
        status = "NOT_EVALUATED"
    else:
        status = "COMPLETE_EVIDENCED"
    blocking_issues: list[str] = []
    for row in incomplete:
        labels = [
            requirement.label
            for requirement in row.requirements
            if requirement.blocking
            and requirement.status
            not in {PeripheralStatus.EVIDENCED_IN_ASSET, PeripheralStatus.NOT_APPLICABLE}
        ]
        prefix = f"实例 {row.instance_id}" if row.instance_id else f"资产 {row.asset_id}"
        blocking_issues.append(
            f"{prefix}（{row.asset_name}）功能外围不完整："
            + ("、".join(labels) if labels else "存在阻断缺失")
        )
    return {
        "schema_version": "phase4_2_function_completeness_summary_v1",
        "rule_version": RULE_VERSION,
        "rule_scope": rule_scope,
        "status": status,
        "complete": status == "COMPLETE_EVIDENCED",
        "asset_count": len(rows),
        "incomplete_instance_ids": [row.instance_id for row in incomplete if row.instance_id],
        "not_evaluated_instance_ids": [row.instance_id for row in not_evaluated if row.instance_id],
        "blocking_issues": blocking_issues,
        "assets": [row.model_dump(mode="json") for row in rows],
    }


def audit_assets_completeness(assets: Iterable[CircuitAsset]) -> dict[str, Any]:
    """对一批资产执行完整性审计并返回可落盘摘要。"""
    audit_rows = [audit_asset_function_completeness(asset) for asset in assets]
    evaluated = [
        row for row in audit_rows if row.status is not FunctionCompletenessStatus.NOT_EVALUATED
    ]
    complete = [
        row for row in audit_rows if row.status is FunctionCompletenessStatus.COMPLETE_EVIDENCED
    ]
    incomplete = [row for row in audit_rows if row.status is FunctionCompletenessStatus.INCOMPLETE]
    return {
        "schema_version": "phase4_2_asset_completeness_audit_v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "rule_version": RULE_VERSION,
        "rule_scope": RULE_SCOPE,
        "asset_count": len(audit_rows),
        "evaluated_count": len(evaluated),
        "complete_count": len(complete),
        "incomplete_count": len(incomplete),
        "not_evaluated_count": len(audit_rows) - len(evaluated),
        "power_asset_count": len(evaluated),
        "reports": [row.model_dump(mode="json") for row in audit_rows],
        "blocking_asset_ids": [row.asset_id for row in incomplete],
        "notes": [
            "本审计以资产成员与明确角色证据为准，不自动把共享电源网络上的外部器件并入资产",
            "未评估类别不得被表述为完整；如需认证，必须补充对应类别的确定性规则",
            "本审计不执行任何 EDA 写入、不提升资产质量等级、不替代人工电气复核",
        ],
    }


def required_component_role_codes(report: FunctionCompletenessReport) -> list[str]:
    """返回需要由资产成员自带的元件类外围角色代码。"""
    return [
        requirement.code
        for requirement in report.requirements
        if requirement.required
        and requirement.blocking
        and requirement.code in _REQUIRED_COMPONENT_ROLE_CODES
    ]
