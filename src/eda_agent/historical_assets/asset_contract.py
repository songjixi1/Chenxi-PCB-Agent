"""Asset Contract：把历史电路资产转换为可验证、可追溯的模块接口契约。

本模块不重新定义 CircuitAsset，而是在第一阶段资产模型之上建立端口级电气契约：

- 字段值必须来自历史归档中的器件库属性、器件描述、引脚功能或实际网络拓扑；
- 仅由网络名称猜出的电压/电流/协议只能标记为 PARTIAL/UNKNOWN，不能进入确定性 PASS；
- 未获得的电气参数一律为 UNKNOWN，并保留“未知字段”清单；
- 不修改 assets、不改写人工审核等级，不调用任何真实 EDA 会话或写入接口。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field, model_validator

from contracts import (
    DEFAULT_HASH_EXCLUDED_FIELDS,
    ContractModel,
    EvidenceSource,
    PortDirection,
    VersionedContractModel,
    canonical_digest,
)

from .models import (
    AssetCategory,
    AssetComponent,
    AssetPort,
    CircuitAsset,
    PortPinMapping,
    QualityLevel,
    ValidationStatus,
    utc_now,
)
from .storage import atomic_write_json, read_json

_VOLTAGE_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*V\s*(?:~|～|至|到|—|-)\s*(\d+(?:\.\d+)?)\s*V", re.I)
_CURRENT_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*A\s*(?:~|～|至|到|—|-)\s*(\d+(?:\.\d+)?)\s*A", re.I)
_VOLTAGE_SINGLE = re.compile(r"(\d+(?:\.\d+)?)\s*V\b", re.I)
_CURRENT_SINGLE = re.compile(r"(\d+(?:\.\d+)?)\s*A\b", re.I)
_SUPPLY_PREFIX_RANGE = re.compile(
    r"(?:电源电压|供电电压|工作电压|Supply\s*Voltage|Voltage\s*-\s*Supply)[:：\s]*"
    r"(\d+(?:\.\d+)?)\s*V\s*(?:~|～|至|到|—|-)\s*(\d+(?:\.\d+)?)\s*V",
    re.I,
)
_SUPPLY_SUFFIX_RANGE = re.compile(
    r"(\d+(?:\.\d+)?)\s*V\s*(?:~|～|至|到|—|-)\s*(\d+(?:\.\d+)?)\s*V\s*的?"
    r"(?:电源电压|供电电压|工作电压)",
    re.I,
)
_SUPPLY_PREFIX_SINGLE = re.compile(
    r"(?:电源电压|供电电压|工作电压|Supply\s*Voltage|Voltage\s*-\s*Supply)[:：\s]*"
    r"(\d+(?:\.\d+)?)\s*V\b",
    re.I,
)

_INPUT_KEYS = {
    "inputvoltage",
    "输入电压",
    "工作电压",
    "voltagesupply",
    "电源电压",
    "供电电压",
}
_OUTPUT_KEYS = {"outputvoltage", "输出电压"}
_OUTPUT_CURRENT_KEYS = {"outputcurrent", "输出电流"}
_PEAK_CURRENT_KEYS = {"peakcurrent", "峰值电流"}
_TOPOLOGY_KEYS = {"topology", "function", "功能类型", "拓扑", "类型"}
_OUTPUT_TYPE_KEYS = {"outputtype", "输出类型"}
_CHANNEL_KEYS = {"numberofhbridges", "h桥数量", "channels"}
_INTERESTING_KEYS = {
    "inputvoltage",
    "outputcurrent",
    "输出电流",
    "outputvoltage",
    "输出电压",
    "outputtype",
    "输出类型",
    "peakcurrent",
    "峰值电流",
    "topology",
    "function",
    "功能类型",
    "lcscpartname",
    "description",
    "描述",
    "voltagesupply",
    "numberofhbridges",
    "h桥数量",
    "workingvoltage",
    "工作电压",
    "supplyvoltage",
    "电源电压",
    "供电电压",
}

_POWER_ROLES = {
    "POWER_INPUT",
    "POWER_OUTPUT",
    "POWER_REFERENCE",
    "POWER_INTERNAL",
    "GROUND",
    "PROTECTION",
}


class ParameterStatus(StrEnum):
    """参数证据状态：未知参数不得被兼容性检查当作已知。"""

    KNOWN = "KNOWN"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class EvidenceBasis(StrEnum):
    """参数或接口判断的证据依据。"""

    COMPONENT_LIBRARY_ATTRIBUTE = "COMPONENT_LIBRARY_ATTRIBUTE"
    COMPONENT_DESCRIPTION = "COMPONENT_DESCRIPTION"
    PIN_FUNCTION = "PIN_FUNCTION"
    NET_TOPOLOGY = "NET_TOPOLOGY"
    NET_NAME_ONLY = "NET_NAME_ONLY"
    ARCHIVE_ASSET_PARAM = "ARCHIVE_ASSET_PARAM"
    REQUIREMENT = "REQUIREMENT"
    UNKNOWN = "UNKNOWN"


class ContractElectricalType(StrEnum):
    """接口电气类型。"""

    POWER = "POWER"
    GROUND = "GROUND"
    DIGITAL = "DIGITAL"
    ANALOG = "ANALOG"
    COMMUNICATION = "COMMUNICATION"
    CLOCK = "CLOCK"
    RESET = "RESET"
    MOTOR = "MOTOR"
    UNKNOWN = "UNKNOWN"


class ContractPortRole(StrEnum):
    """端口在模块接口中的电气角色。"""

    POWER_INPUT = "POWER_INPUT"
    POWER_OUTPUT = "POWER_OUTPUT"
    POWER_REFERENCE = "POWER_REFERENCE"
    POWER_INTERNAL = "POWER_INTERNAL"
    GROUND = "GROUND"
    SIGNAL_INPUT = "SIGNAL_INPUT"
    SIGNAL_OUTPUT = "SIGNAL_OUTPUT"
    SIGNAL_BIDIR = "SIGNAL_BIDIR"
    PROTECTION = "PROTECTION"
    UNKNOWN = "UNKNOWN"


class ContractEvidence(ContractModel):
    """契约字段的可追溯证据。"""

    evidence_id: str = Field(min_length=1)
    source: EvidenceSource
    summary: str = Field(min_length=1)
    basis: EvidenceBasis
    used_for: list[str] = Field(default_factory=list)
    weight: float = Field(default=0.7, ge=0.0, le=1.0)
    asset_evidence_index: int | None = None


class ElectricalRange(ContractModel):
    """带证据状态的电压/电流范围。"""

    status: ParameterStatus = ParameterStatus.UNKNOWN
    min_value: float | None = None
    max_value: float | None = None
    nominal_value: float | None = None
    unit: str = ""
    basis: EvidenceBasis = EvidenceBasis.UNKNOWN
    evidence_ids: list[str] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="after")
    def _validate(self) -> ElectricalRange:
        if self.status is ParameterStatus.UNKNOWN:
            if any(
                value is not None for value in (self.min_value, self.max_value, self.nominal_value)
            ):
                raise ValueError("UNKNOWN 参数不得携带数值")
        else:
            if self.min_value is None and self.max_value is None and self.nominal_value is None:
                raise ValueError("KNOWN/PARTIAL 参数必须携带至少一个数值")
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError("参数范围最小值不得大于最大值")
        return self

    def known_bounds(self) -> tuple[float | None, float | None]:
        """返回已知边界；nominal 会被视为上下界相同的已知值。"""
        if self.nominal_value is not None:
            return self.nominal_value, self.nominal_value
        return self.min_value, self.max_value


class ContractParameter(ContractModel):
    """模块级或端口级参数及其证据状态。"""

    name: str = Field(min_length=1)
    value: Any = None
    status: ParameterStatus
    basis: EvidenceBasis
    evidence_ids: list[str] = Field(default_factory=list)
    note: str = ""


class ContractPort(ContractModel):
    """模块端口契约。"""

    port_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    direction: PortDirection
    electrical_type: ContractElectricalType
    role: ContractPortRole
    role_status: ParameterStatus
    voltage_range: ElectricalRange
    current_range: ElectricalRange
    protocol: str | None = None
    protocol_status: ParameterStatus = ParameterStatus.UNKNOWN
    protocol_basis: EvidenceBasis = EvidenceBasis.UNKNOWN
    pin_mapping: list[PortPinMapping] = Field(default_factory=list)
    pin_mapping_status: ParameterStatus = ParameterStatus.UNKNOWN
    functions: list[str] = Field(default_factory=list)
    connected_internal_pins: int = Field(default=0, ge=0)
    connected_external_components: int = Field(default=0, ge=0)
    is_shared_power: bool = False
    source_evidence: list[ContractEvidence] = Field(default_factory=list)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    notes: list[str] = Field(default_factory=list)


class ContractMember(ContractModel):
    """契约侧成员快照。"""

    unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    value: str | None = None
    mpn: str | None = None
    part_name: str | None = None
    role: str = "member"
    pad_count: int = Field(default=0, ge=0)
    pin_names: list[str] = Field(default_factory=list)
    device_tags: list[str] = Field(default_factory=list)


class AssetContract(VersionedContractModel):
    """CircuitAsset 的接口契约；不替代资产本体，也不自动提升资产质量等级。"""

    contract_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    category: AssetCategory
    subcategory: str | None = None
    source_project: str = Field(min_length=1)
    source_project_name: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    asset_revision: int = Field(ge=1)
    asset_content_digest: str = Field(min_length=1)
    quality_level: QualityLevel
    validation_status: ValidationStatus
    members: list[ContractMember] = Field(default_factory=list)
    ports: list[ContractPort] = Field(default_factory=list)
    internal_nets: list[str] = Field(default_factory=list)
    parameters: list[ContractParameter] = Field(default_factory=list)
    unknown_fields: list[str] = Field(default_factory=list)
    known_issues: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    source_evidence: list[ContractEvidence] = Field(default_factory=list)
    topology: str | None = None
    generated_at: datetime = Field(default_factory=utc_now)
    contract_digest: str = "pending"

    @model_validator(mode="after")
    def _validate(self) -> AssetContract:
        if len({port.port_id for port in self.ports}) != len(self.ports):
            raise ValueError("契约端口 port_id 不得重复")
        if len({port.name for port in self.ports}) != len(self.ports):
            raise ValueError("契约端口名称不得重复")
        if len({member.unique_id for member in self.members}) != len(self.members):
            raise ValueError("契约成员 unique_id 不得重复")
        return self


@dataclass(slots=True)
class _Fact:
    designator: str
    key: str
    value: str
    source: EvidenceSource
    basis: EvidenceBasis
    summary: str
    asset_evidence_index: int | None = None
    evidence_id: str = ""
    used_for: list[str] = field(default_factory=list)


def _sha(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _normalize_key(key: str) -> str:
    return re.sub(r"[\s_\-/()（）:：]+", "", key.strip().lower())


def _to_float(value: str) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", value)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _parse_range(text: str, unit: str) -> tuple[float, float] | None:
    pattern = _VOLTAGE_RANGE if unit == "V" else _CURRENT_RANGE
    match = pattern.search(text)
    if not match:
        return None
    return float(match.group(1)), float(match.group(2))


def _parse_single(text: str, unit: str) -> float | None:
    pattern = _VOLTAGE_SINGLE if unit == "V" else _CURRENT_SINGLE
    match = pattern.search(text)
    if not match:
        return None
    return float(match.group(1))


def _parse_supply_range(text: str) -> tuple[float, float] | None:
    for pattern in (_SUPPLY_PREFIX_RANGE, _SUPPLY_SUFFIX_RANGE):
        match = pattern.search(text)
        if match:
            return float(match.group(1)), float(match.group(2))
    return None


def _parse_supply_single(text: str) -> float | None:
    match = _SUPPLY_PREFIX_SINGLE.search(text)
    if match:
        return float(match.group(1))
    return None


def _fact_evidence_id(asset_id: str, fact: _Fact) -> str:
    seed = (
        f"{asset_id}|{fact.designator}|{_normalize_key(fact.key)}|{fact.value}|{fact.source.value}"
    )
    return "ev-" + _sha(seed)


def _make_fact(
    asset_id: str,
    *,
    designator: str,
    key: str,
    value: str,
    source: EvidenceSource,
    basis: EvidenceBasis,
    summary: str,
    asset_evidence_index: int | None = None,
) -> _Fact:
    fact = _Fact(
        designator=designator,
        key=key,
        value=value,
        source=source,
        basis=basis,
        summary=summary,
        asset_evidence_index=asset_evidence_index,
    )
    fact.evidence_id = _fact_evidence_id(asset_id, fact)
    return fact


def _split_param_summary(summary: str) -> list[tuple[str, str]]:
    """解析 miner 生成的“键=值；键=值”器件库证据摘要。"""
    parts = re.split(r"[；;]", summary)
    result: list[tuple[str, str]] = []
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key and value:
            result.append((key, value))
    return result


def _description_segments(text: str) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for segment in re.split(r"[;；]", text):
        match = re.match(r"\s*([^:=：]{1,30})\s*[:：=]\s*(.+?)\s*$", segment)
        if match:
            result.append((match.group(1).strip(), match.group(2).strip()))
    return result


def _collect_facts(asset: CircuitAsset) -> list[_Fact]:
    facts: list[_Fact] = []
    seen: set[tuple[str, str, str, str]] = set()

    def add(fact: _Fact) -> None:
        key = (
            fact.designator,
            _normalize_key(fact.key),
            fact.value,
            fact.source.value,
        )
        if key in seen:
            return
        seen.add(key)
        facts.append(fact)

    for index, evidence in enumerate(asset.evidence):
        if evidence.source is not EvidenceSource.COMPONENT_ATTR:
            continue
        summary = evidence.summary
        designator = str(evidence.details.get("designator") or "")
        for key, value in _split_param_summary(summary):
            add(
                _make_fact(
                    asset.asset_id,
                    designator=designator,
                    key=key,
                    value=value,
                    source=EvidenceSource.COMPONENT_ATTR,
                    basis=EvidenceBasis.ARCHIVE_ASSET_PARAM,
                    summary=summary,
                    asset_evidence_index=index,
                )
            )

    for component in asset.components:
        for raw_key, raw_value in component.attributes.items():
            value = str(raw_value).strip()
            if not value:
                continue
            normalized = _normalize_key(raw_key)
            if not (
                normalized in _INTERESTING_KEYS
                or normalized in _INPUT_KEYS
                or normalized in _OUTPUT_KEYS
                or normalized in _OUTPUT_CURRENT_KEYS
                or normalized in _PEAK_CURRENT_KEYS
                or normalized in _TOPOLOGY_KEYS
                or normalized in _OUTPUT_TYPE_KEYS
                or normalized in _CHANNEL_KEYS
            ):
                continue
            add(
                _make_fact(
                    asset.asset_id,
                    designator=component.designator,
                    key=raw_key,
                    value=value,
                    source=EvidenceSource.COMPONENT_ATTR,
                    basis=EvidenceBasis.COMPONENT_LIBRARY_ATTRIBUTE,
                    summary=f"器件 {component.designator} 属性 {raw_key}: {value}",
                )
            )
            if _normalize_key(raw_key) in {"description", "描述"}:
                for segment_key, segment_value in _description_segments(value):
                    add(
                        _make_fact(
                            asset.asset_id,
                            designator=component.designator,
                            key=segment_key,
                            value=segment_value,
                            source=EvidenceSource.COMPONENT_ATTR,
                            basis=EvidenceBasis.COMPONENT_DESCRIPTION,
                            summary=f"器件 {component.designator} 描述片段 {segment_key}: {segment_value}",
                        )
                    )
    return facts


def _role_priority(component: AssetComponent) -> int:
    return {
        "power_ic": 100,
        "motor_driver": 100,
        "mcu": 100,
        "logic_ic": 90,
        "analog_ic": 90,
        "communication_ic": 90,
        "protection_device": 80,
        "anchor": 60,
        "power_inductor": 10,
        "output_support": 10,
        "current_sense_shunt": 20,
        "reset_support": 10,
        "oscillator_resistor": 10,
    }.get(component.role, 0)


def _primary_component(asset: CircuitAsset, facts: list[_Fact]) -> AssetComponent | None:
    if not asset.components:
        return None
    by_designator: dict[str, list[_Fact]] = {}
    for fact in facts:
        by_designator.setdefault(fact.designator, []).append(fact)

    def score(component: AssetComponent) -> tuple[int, int, int]:
        component_facts = by_designator.get(component.designator, [])
        electrical = sum(
            1
            for fact in component_facts
            if _normalize_key(fact.key)
            in _INPUT_KEYS | _OUTPUT_KEYS | _OUTPUT_CURRENT_KEYS | _PEAK_CURRENT_KEYS
        )
        return (_role_priority(component), electrical, component.pad_count)

    return max(asset.components, key=score)


def _facts_for(
    asset: CircuitAsset,
    component: AssetComponent | None,
    facts: list[_Fact],
) -> list[_Fact]:
    if component is None:
        return list(facts)
    own = [fact for fact in facts if fact.designator == component.designator]
    generic = [fact for fact in facts if fact.designator == ""]
    return [*own, *generic]


@dataclass(slots=True)
class _ElectricalFacts:
    input_range: tuple[float, float] | None = None
    input_max: float | None = None
    input_fact: _Fact | None = None
    output_range: tuple[float, float] | None = None
    output_nominal: float | None = None
    output_fact: _Fact | None = None
    output_current: float | None = None
    output_current_fact: _Fact | None = None
    peak_current: float | None = None
    peak_current_fact: _Fact | None = None
    fixed_output: bool | None = None
    topology_fact: _Fact | None = None
    topology_hint: str | None = None
    contradictions: list[str] = field(default_factory=list)


def _extract_electrical_facts(
    facts: list[_Fact],
    *,
    asset_category: AssetCategory,
    asset_subcategory: str | None,
    has_feedback_network: bool,
) -> _ElectricalFacts:
    result = _ElectricalFacts()
    input_candidates: list[tuple[tuple[float, float] | None, float | None, _Fact]] = []
    output_ranges: list[tuple[float, float]] = []
    output_nominals: list[float] = []
    output_facts: list[_Fact] = []

    for fact in facts:
        key = _normalize_key(fact.key)
        if key in _INPUT_KEYS:
            parsed = _parse_range(fact.value, "V")
            if parsed:
                input_candidates.append((parsed, None, fact))
            else:
                single = _parse_single(fact.value, "V")
                if single is not None:
                    input_candidates.append((None, single, fact))
        if key in _OUTPUT_KEYS:
            parsed = _parse_range(fact.value, "V")
            if parsed:
                output_ranges.append(parsed)
                output_facts.append(fact)
            else:
                single = _parse_single(fact.value, "V")
                if single is not None:
                    output_nominals.append(single)
                    output_facts.append(fact)
        if key in _OUTPUT_CURRENT_KEYS:
            single = _parse_single(fact.value, "A")
            if single is not None and result.output_current is None:
                result.output_current = single
                result.output_current_fact = fact
        if key in _PEAK_CURRENT_KEYS:
            single = _parse_single(fact.value, "A")
            if single is not None and result.peak_current is None:
                result.peak_current = single
                result.peak_current_fact = fact
        if key in _TOPOLOGY_KEYS and result.topology_fact is None:
            result.topology_fact = fact
        if key in _OUTPUT_TYPE_KEYS:
            lowered = fact.value.lower()
            if "固定" in fact.value or "fixed" in lowered:
                result.fixed_output = True
            elif "可调" in fact.value or "adjust" in lowered:
                result.fixed_output = False
        if key in {"description", "描述"}:
            parsed = _parse_supply_range(fact.value)
            if parsed:
                input_candidates.append((parsed, None, fact))
            else:
                single = _parse_supply_single(fact.value)
                if single is not None:
                    input_candidates.append((None, single, fact))

    # 优先使用带明确字段名的输入范围，其次使用描述中的电源语境。
    ordered = sorted(
        input_candidates,
        key=lambda item: (
            0 if _normalize_key(item[2].key) in _INPUT_KEYS else 1,
            0 if item[0] is not None else 1,
        ),
    )
    if ordered:
        result.input_range, result.input_max, result.input_fact = ordered[0]
        for candidate_range, candidate_max, candidate_fact in ordered[1:]:
            if candidate_range and result.input_range and candidate_range != result.input_range:
                result.contradictions.append(
                    f"输入电压范围证据不一致：{result.input_fact.summary if result.input_fact else ''}"
                    f" 与 {candidate_fact.summary}"
                )
            if (
                candidate_max is not None
                and result.input_max is not None
                and abs(candidate_max - result.input_max) > 0.05
            ):
                result.contradictions.append(
                    f"输入电压上限证据不一致：{result.input_max}V 与 {candidate_max}V"
                )

    if output_ranges and output_nominals:
        result.contradictions.append("输出电压同时存在精确值与范围证据，按范围/可调处理")
    if output_nominals:
        result.output_nominal = output_nominals[0]
        result.output_fact = output_facts[0]
    if output_ranges:
        result.output_range = output_ranges[0]
        result.output_fact = output_facts[0]

    if result.topology_fact is not None:
        text = result.topology_fact.value.lower()
        if "升压" in text or "boost" in text:
            result.topology_hint = "boost"
        elif "降压" in text or "buck" in text:
            result.topology_hint = "buck"
        elif "线性" in text or "ldo" in text or "low dropout" in text:
            result.topology_hint = "ldo"

    asset_topology = asset_subcategory
    if result.topology_hint and asset_topology and result.topology_hint != asset_topology:
        result.contradictions.append(
            f"资产子类拓扑 {asset_topology} 与器件库拓扑证据 {result.topology_hint} 不一致"
        )
    if result.fixed_output is False and has_feedback_network:
        result.contradictions.append(
            "输出电压需反馈分压设定，资产参数中的网络名电压不可作为实际输出证据"
        )
    if (
        asset_category is AssetCategory.POWER
        and has_feedback_network
        and result.fixed_output is not True
        and result.output_nominal is not None
    ):
        # 可调电源的“输出网络名”只说明设计目标，不是反馈分压计算结果。
        result.output_nominal = None
        result.output_fact = None
    return result


def _range_known(
    min_value: float | None,
    max_value: float | None,
    nominal_value: float | None,
    *,
    unit: str,
    basis: EvidenceBasis,
    evidence_ids: list[str],
    note: str = "",
) -> ElectricalRange:
    if nominal_value is not None:
        return ElectricalRange(
            status=ParameterStatus.KNOWN,
            min_value=nominal_value,
            max_value=nominal_value,
            nominal_value=nominal_value,
            unit=unit,
            basis=basis,
            evidence_ids=evidence_ids,
            note=note,
        )
    if min_value is not None and max_value is not None:
        return ElectricalRange(
            status=ParameterStatus.KNOWN,
            min_value=min_value,
            max_value=max_value,
            unit=unit,
            basis=basis,
            evidence_ids=evidence_ids,
            note=note,
        )
    if min_value is not None or max_value is not None:
        return ElectricalRange(
            status=ParameterStatus.PARTIAL,
            min_value=min_value,
            max_value=max_value,
            unit=unit,
            basis=basis,
            evidence_ids=evidence_ids,
            note=note or "仅获得单边界，缺少另一边界证据",
        )
    return ElectricalRange(status=ParameterStatus.UNKNOWN, unit=unit)


def _output_range(
    electrical: _ElectricalFacts,
    *,
    has_feedback_network: bool,
) -> tuple[ElectricalRange, ElectricalRange | None]:
    """返回实际输出范围与可调电源能力范围（若有）。"""
    evidence_ids = [electrical.output_fact.evidence_id] if electrical.output_fact else []
    basis = electrical.output_fact.basis if electrical.output_fact else EvidenceBasis.UNKNOWN
    capability: ElectricalRange | None = None
    if electrical.output_range is not None:
        capability = ElectricalRange(
            status=ParameterStatus.KNOWN,
            min_value=electrical.output_range[0],
            max_value=electrical.output_range[1],
            unit="V",
            basis=basis,
            evidence_ids=evidence_ids,
            note="器件库可调/固定输出能力范围",
        )
    if electrical.output_range is not None and (
        electrical.fixed_output is True or not has_feedback_network
    ):
        return (
            ElectricalRange(
                status=ParameterStatus.KNOWN,
                min_value=electrical.output_range[0],
                max_value=electrical.output_range[1],
                unit="V",
                basis=basis,
                evidence_ids=evidence_ids,
                note="固定输出器件的器件库输出范围证据",
            ),
            capability,
        )
    if electrical.output_nominal is not None:
        return (
            _range_known(
                None,
                None,
                electrical.output_nominal,
                unit="V",
                basis=basis,
                evidence_ids=evidence_ids,
                note="器件库精确输出电压证据",
            ),
            capability,
        )
    if electrical.output_range is not None:
        return (
            ElectricalRange(
                status=ParameterStatus.UNKNOWN,
                unit="V",
                evidence_ids=evidence_ids,
                note="仅获得可调输出能力范围；实际设定值未由反馈网络计算证实",
            ),
            capability,
        )
    return (
        ElectricalRange(
            status=ParameterStatus.UNKNOWN,
            unit="V",
            evidence_ids=evidence_ids,
            note="未获得可核实的实际输出电压证据",
        ),
        capability,
    )


def _input_range(electrical: _ElectricalFacts) -> ElectricalRange:
    evidence_ids = [electrical.input_fact.evidence_id] if electrical.input_fact else []
    basis = electrical.input_fact.basis if electrical.input_fact else EvidenceBasis.UNKNOWN
    if electrical.input_range is not None:
        return _range_known(
            electrical.input_range[0],
            electrical.input_range[1],
            None,
            unit="V",
            basis=basis,
            evidence_ids=evidence_ids,
            note="器件库输入/电源电压范围证据",
        )
    if electrical.input_max is not None:
        return _range_known(
            None,
            electrical.input_max,
            None,
            unit="V",
            basis=basis,
            evidence_ids=evidence_ids,
            note="仅获得单个电压值，保守按上限使用，下限需人工复核",
        )
    return ElectricalRange(
        status=ParameterStatus.UNKNOWN,
        unit="V",
        evidence_ids=evidence_ids,
        note="未获得可核实的输入/电源电压范围证据",
    )


def _current_range(
    value: float | None,
    fact: _Fact | None,
    *,
    note: str = "",
) -> ElectricalRange:
    if value is None:
        return ElectricalRange(
            status=ParameterStatus.UNKNOWN,
            unit="A",
            evidence_ids=[fact.evidence_id] if fact else [],
            note=note or "未获得可核实的电流能力/需求证据",
        )
    return _range_known(
        0.0,
        value,
        None,
        unit="A",
        basis=fact.basis if fact else EvidenceBasis.UNKNOWN,
        evidence_ids=[fact.evidence_id] if fact else [],
        note=note or "器件库最大输出/驱动电流证据",
    )


def _port_id(asset_id: str, net_name: str) -> str:
    return "port-" + _sha(f"{asset_id}|{net_name}")


def _functions_upper(port: AssetPort) -> set[str]:
    return {function.upper() for function in port.functions}


def _has_any(values: set[str], patterns: tuple[str, ...]) -> bool:
    return any(any(pattern in value for pattern in patterns) for value in values)


def _role_for_port(
    asset: CircuitAsset,
    port: AssetPort,
    *,
    topology: str | None,
) -> tuple[ContractPortRole, ParameterStatus]:
    functions = _functions_upper(port)
    params = asset.electrical_params
    input_nets = {str(net) for net in params.get("input_nets") or []}
    output_nets = {str(net) for net in params.get("output_nets") or []}
    supply_nets = {str(net) for net in params.get("supply_nets") or []}
    control_nets = {str(net) for net in params.get("control_nets") or []}
    sense_nets = {str(net) for net in params.get("sense_nets") or []}

    if port.category.value == "ground":
        return ContractPortRole.GROUND, ParameterStatus.KNOWN

    if _has_any(functions, ("VCORE", "VCAP", "VDDCORE")):
        return ContractPortRole.POWER_INTERNAL, ParameterStatus.KNOWN

    if port.category.value == "power":
        if _has_any(functions, ("VOUT",)) or _has_any(functions, ("OUTPUT",)):
            return ContractPortRole.POWER_OUTPUT, ParameterStatus.KNOWN
        if _has_any(functions, ("VIN", "VCC", "VDD", "VM", "VBAT", "VSUPPLY")):
            return ContractPortRole.POWER_INPUT, ParameterStatus.KNOWN
        if _has_any(functions, ("VREF", "VREF+", "VREF-")):
            return ContractPortRole.POWER_REFERENCE, ParameterStatus.KNOWN
        if _has_any(functions, ("VCORE",)):
            return ContractPortRole.POWER_INTERNAL, ParameterStatus.KNOWN
        if asset.category is AssetCategory.PROTECTION:
            return ContractPortRole.PROTECTION, ParameterStatus.UNKNOWN
        if port.net_name in output_nets and port.net_name not in input_nets:
            return ContractPortRole.POWER_OUTPUT, ParameterStatus.KNOWN
        if port.net_name in input_nets and port.net_name not in output_nets:
            return ContractPortRole.POWER_INPUT, ParameterStatus.KNOWN
        if port.net_name in supply_nets:
            return ContractPortRole.POWER_INPUT, ParameterStatus.PARTIAL
        if (
            asset.category is AssetCategory.POWER
            and topology in ("buck", "boost", "ldo")
            and _has_any(functions, ("FB", "VSENSE", "FEEDBACK"))
        ):
            return ContractPortRole.POWER_OUTPUT, ParameterStatus.PARTIAL
        return ContractPortRole.UNKNOWN, ParameterStatus.UNKNOWN

    if asset.category is AssetCategory.MOTOR_DRIVER:
        if port.net_name in output_nets:
            return ContractPortRole.SIGNAL_OUTPUT, ParameterStatus.KNOWN
        if port.net_name in control_nets:
            return ContractPortRole.SIGNAL_INPUT, ParameterStatus.KNOWN
        if port.net_name in sense_nets:
            return ContractPortRole.SIGNAL_OUTPUT, ParameterStatus.KNOWN

    if port.direction is PortDirection.IN:
        return ContractPortRole.SIGNAL_INPUT, ParameterStatus.KNOWN
    if port.direction is PortDirection.OUT:
        return ContractPortRole.SIGNAL_OUTPUT, ParameterStatus.KNOWN
    if port.direction is PortDirection.BIDIR:
        return ContractPortRole.SIGNAL_BIDIR, ParameterStatus.KNOWN
    return ContractPortRole.UNKNOWN, ParameterStatus.UNKNOWN


def _electrical_type_for_port(
    asset: CircuitAsset,
    port: AssetPort,
    role: ContractPortRole,
    *,
    topology: str | None,
) -> ContractElectricalType:
    functions = _functions_upper(port)
    if role is ContractPortRole.GROUND or port.category.value == "ground":
        return ContractElectricalType.GROUND
    if role in (
        ContractPortRole.POWER_INPUT,
        ContractPortRole.POWER_OUTPUT,
        ContractPortRole.POWER_REFERENCE,
        ContractPortRole.POWER_INTERNAL,
    ):
        return ContractElectricalType.POWER
    if role is ContractPortRole.PROTECTION:
        return ContractElectricalType.POWER
    if role is ContractPortRole.UNKNOWN and port.category.value == "power":
        return ContractElectricalType.POWER
    if (
        port.protocol
        or asset.category is AssetCategory.COMMUNICATION
        or port.category.value == "bus"
    ):
        return ContractElectricalType.COMMUNICATION
    if port.category.value == "clock":
        return ContractElectricalType.CLOCK
    if port.category.value == "reset":
        return ContractElectricalType.RESET
    if port.category.value == "analog" or asset.category is AssetCategory.ANALOG:
        return ContractElectricalType.ANALOG
    if asset.category is AssetCategory.MOTOR_DRIVER:
        sense_nets = {str(net) for net in asset.electrical_params.get("sense_nets") or []}
        if port.net_name in sense_nets or _has_any(functions, ("ISEN",)):
            return ContractElectricalType.ANALOG
        output_nets = {str(net) for net in asset.electrical_params.get("output_nets") or []}
        if role is ContractPortRole.SIGNAL_OUTPUT and port.net_name in output_nets:
            return ContractElectricalType.MOTOR
    analog_signal = _has_any(
        functions,
        (
            "ISEN",
            "ADC",
            "AIN",
            "A0_",
            "A1_",
            "INA",
            "INB",
            "OUTA",
            "OUTB",
            "VREF",
            "VSENSE",
            "FB",
        ),
    )
    digital_signal = _has_any(
        functions,
        (
            "IN1",
            "IN2",
            "OUT1",
            "OUT2",
            "PA",
            "PB",
            "PC",
            "PD",
            "PE",
            "A1",
            "B1",
            "DIR",
            "OE",
            "SWD",
            "RST",
            "NRST",
        ),
    )
    if analog_signal and digital_signal:
        # MCU 等器件同一引脚常同时具备 GPIO 与 ADC 复用能力；目标复用功能未确定前不得猜方向/类型。
        return ContractElectricalType.UNKNOWN
    if analog_signal:
        return ContractElectricalType.ANALOG
    if digital_signal:
        return ContractElectricalType.DIGITAL
    if functions:
        return ContractElectricalType.DIGITAL
    return ContractElectricalType.UNKNOWN


def _direction_for_role(port: AssetPort, role: ContractPortRole) -> PortDirection:
    if role is ContractPortRole.POWER_INPUT:
        return PortDirection.IN
    if role is ContractPortRole.POWER_OUTPUT:
        return PortDirection.OUT
    if role in (ContractPortRole.POWER_REFERENCE, ContractPortRole.POWER_INTERNAL):
        return PortDirection.IN
    if role is ContractPortRole.GROUND:
        return PortDirection.POWER
    if role is ContractPortRole.PROTECTION:
        return PortDirection.UNKNOWN
    if role is ContractPortRole.SIGNAL_INPUT:
        return PortDirection.IN
    if role is ContractPortRole.SIGNAL_OUTPUT:
        return PortDirection.OUT
    if role is ContractPortRole.SIGNAL_BIDIR:
        return PortDirection.BIDIR
    return port.direction


_PROTOCOL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "RS485": ("RS485", "RS-485", "485"),
    "RS232": ("RS232", "RS-232", "232"),
    "CAN": ("CAN", "CANFD", "CANH", "CANL"),
    "USB": ("USB", "DP", "DM", "D+", "D-"),
    "UART": ("UART", "TXD", "RXD", "TX", "RX"),
    "I2C": ("I2C", "SDA", "SCL"),
    "SPI": ("SPI", "MOSI", "MISO", "SCK", "SS"),
    "SWD": ("SWD", "SWDIO", "SWCLK"),
}


def _protocol_tokens(protocol: str) -> tuple[str, ...]:
    normalized = protocol.upper().replace("_", "-")
    return _PROTOCOL_SYNONYMS.get(normalized, (protocol.upper(),))


def _protocol_status(
    asset: CircuitAsset,
    port: AssetPort,
    primary: AssetComponent | None,
) -> tuple[ParameterStatus, EvidenceBasis]:
    if not port.protocol:
        return ParameterStatus.UNKNOWN, EvidenceBasis.UNKNOWN
    tokens = _protocol_tokens(port.protocol)
    functions = {function.upper().replace("-", "").replace("_", "") for function in port.functions}
    if any(
        token.upper().replace("-", "").replace("_", "") in function
        for token in tokens
        for function in functions
    ):
        return ParameterStatus.KNOWN, EvidenceBasis.PIN_FUNCTION
    if primary is not None:
        tags = " ".join(primary.device_tags).upper()
        values = " ".join(str(value) for value in primary.attributes.values()).upper()
        haystack = (
            tags.replace("-", "").replace("_", "") + " " + values.replace("-", "").replace("_", "")
        )
        if any(token.upper().replace("-", "").replace("_", "") in haystack for token in tokens):
            return ParameterStatus.KNOWN, EvidenceBasis.COMPONENT_LIBRARY_ATTRIBUTE
    net = port.net_name.upper().replace("-", "").replace("_", "")
    if any(token.upper().replace("-", "").replace("_", "") in net for token in tokens):
        return ParameterStatus.PARTIAL, EvidenceBasis.NET_NAME_ONLY
    return ParameterStatus.UNKNOWN, EvidenceBasis.UNKNOWN


def _pin_mapping_status(pin_mapping: list[PortPinMapping]) -> ParameterStatus:
    if not pin_mapping:
        return ParameterStatus.UNKNOWN
    if all(pin.pin_number for pin in pin_mapping) and all(pin.pin_name for pin in pin_mapping):
        return ParameterStatus.KNOWN
    if any(pin.pin_number for pin in pin_mapping):
        return ParameterStatus.PARTIAL
    return ParameterStatus.UNKNOWN


def _make_port_evidence(
    asset_id: str,
    *,
    summary: str,
    source: EvidenceSource,
    basis: EvidenceBasis,
    used_for: list[str],
    weight: float = 0.7,
    asset_evidence_index: int | None = None,
) -> ContractEvidence:
    return ContractEvidence(
        evidence_id="ev-" + _sha(f"{asset_id}|{summary}|{basis.value}|{','.join(used_for)}"),
        source=source,
        summary=summary,
        basis=basis,
        used_for=used_for,
        weight=weight,
        asset_evidence_index=asset_evidence_index,
    )


def _build_port(
    asset: CircuitAsset,
    port: AssetPort,
    *,
    primary: AssetComponent | None,
    electrical: _ElectricalFacts,
    module_input_range: ElectricalRange,
    module_output_range: ElectricalRange,
    module_output_capability: ElectricalRange | None,
    module_output_current: ElectricalRange,
    topology: str | None,
) -> tuple[ContractPort, list[str], list[str]]:
    role, role_status = _role_for_port(asset, port, topology=topology)
    electrical_type = _electrical_type_for_port(asset, port, role, topology=topology)
    direction = _direction_for_role(port, role)

    if role is ContractPortRole.GROUND:
        voltage = ElectricalRange(
            status=ParameterStatus.KNOWN,
            min_value=0.0,
            max_value=0.0,
            nominal_value=0.0,
            unit="V",
            basis=EvidenceBasis.NET_TOPOLOGY,
            note="地网络为 0V 参考电位",
        )
        current = ElectricalRange(status=ParameterStatus.UNKNOWN, unit="A")
    elif role is ContractPortRole.POWER_INPUT or role is ContractPortRole.POWER_REFERENCE:
        voltage = module_input_range
        current = ElectricalRange(status=ParameterStatus.UNKNOWN, unit="A")
    elif role is ContractPortRole.POWER_OUTPUT:
        voltage = module_output_range
        current = module_output_current
    elif role is ContractPortRole.SIGNAL_OUTPUT and asset.category is AssetCategory.MOTOR_DRIVER:
        voltage = ElectricalRange(status=ParameterStatus.UNKNOWN, unit="V")
        current = module_output_current
    else:
        voltage = ElectricalRange(status=ParameterStatus.UNKNOWN, unit="V")
        current = ElectricalRange(status=ParameterStatus.UNKNOWN, unit="A")

    protocol_status, protocol_basis = _protocol_status(asset, port, primary)
    pin_status = _pin_mapping_status(port.pin_mapping)

    notes: list[str] = [port.direction_basis]
    notes.extend(port.notes)
    if role is ContractPortRole.PROTECTION:
        notes.append("保护器件端口不作为普通电源输入/输出自动配对")
    if voltage.status is ParameterStatus.UNKNOWN and role in (
        ContractPortRole.POWER_INPUT,
        ContractPortRole.POWER_OUTPUT,
    ):
        notes.append("未获得可追溯电压参数，保持 UNKNOWN，禁止用网络名推断")
    if protocol_status is ParameterStatus.PARTIAL:
        notes.append("协议仅由网络名推断，未获得引脚功能或器件库证据")
    if pin_status is ParameterStatus.UNKNOWN:
        notes.append("缺少器件引脚—网络物理映射")

    evidence: list[ContractEvidence] = []
    evidence.append(
        _make_port_evidence(
            asset.asset_id,
            summary=(
                f"端口 {port.net_name} 连接 {port.connected_internal_pins} 个成员引脚与 "
                f"{port.connected_external_components} 个外部器件"
            ),
            source=EvidenceSource.TOPOLOGY,
            basis=EvidenceBasis.NET_TOPOLOGY,
            used_for=["role", "connectivity"],
            weight=0.7,
        )
    )
    if port.functions:
        evidence.append(
            _make_port_evidence(
                asset.asset_id,
                summary=f"端口 {port.net_name} 可核实引脚功能：{'、'.join(port.functions[:12])}",
                source=EvidenceSource.PIN_FUNCTION,
                basis=EvidenceBasis.PIN_FUNCTION,
                used_for=["role", "electrical_type", "protocol"],
                weight=0.75,
            )
        )
    if voltage.evidence_ids:
        basis = voltage.basis
        evidence.append(
            _make_port_evidence(
                asset.asset_id,
                summary=(
                    f"端口 {port.net_name} 电压依据 {basis.value}："
                    f"{electrical.output_fact.summary if role is ContractPortRole.POWER_OUTPUT and electrical.output_fact else (electrical.input_fact.summary if electrical.input_fact else '器件库参数')}"
                ),
                source=EvidenceSource.COMPONENT_ATTR,
                basis=basis,
                used_for=["voltage_range"],
                weight=0.8,
            )
        )
    if current.evidence_ids:
        evidence.append(
            _make_port_evidence(
                asset.asset_id,
                summary=f"端口 {port.net_name} 电流依据：器件库输出/驱动电流属性",
                source=EvidenceSource.COMPONENT_ATTR,
                basis=current.basis,
                used_for=["current_range"],
                weight=0.8,
            )
        )
    if protocol_status is ParameterStatus.PARTIAL:
        evidence.append(
            _make_port_evidence(
                asset.asset_id,
                summary=f"端口 {port.net_name} 的协议 {port.protocol} 仅由网络名推断",
                source=EvidenceSource.NET_SEMANTIC,
                basis=EvidenceBasis.NET_NAME_ONLY,
                used_for=["protocol"],
                weight=0.4,
            )
        )

    unknown_fields: list[str] = []
    if role_status is ParameterStatus.UNKNOWN:
        unknown_fields.append(f"port:{port.net_name}:role")
    if voltage.status is ParameterStatus.UNKNOWN and role not in (
        ContractPortRole.GROUND,
        ContractPortRole.SIGNAL_INPUT,
        ContractPortRole.SIGNAL_OUTPUT,
        ContractPortRole.SIGNAL_BIDIR,
    ):
        unknown_fields.append(f"port:{port.net_name}:voltage_range")
    if current.status is ParameterStatus.UNKNOWN and role in (
        ContractPortRole.POWER_OUTPUT,
        ContractPortRole.POWER_INPUT,
    ):
        unknown_fields.append(f"port:{port.net_name}:current_range")
    if pin_status is ParameterStatus.UNKNOWN:
        unknown_fields.append(f"port:{port.net_name}:pin_mapping")
    if port.protocol and protocol_status is not ParameterStatus.KNOWN:
        unknown_fields.append(f"port:{port.net_name}:protocol")

    confidence = port.confidence
    if role_status is ParameterStatus.PARTIAL:
        confidence -= 0.1
    elif role_status is ParameterStatus.UNKNOWN:
        confidence -= 0.2
    if pin_status is ParameterStatus.UNKNOWN:
        confidence -= 0.1
    if voltage.status is ParameterStatus.UNKNOWN and role in (
        ContractPortRole.POWER_INPUT,
        ContractPortRole.POWER_OUTPUT,
    ):
        confidence -= 0.05
    notes.append("电压/电流参数仅在证据状态为 KNOWN/PARTIAL 时参与确定性比较；UNKNOWN 不参与放行")
    contract_port = ContractPort(
        port_id=_port_id(asset.asset_id, port.net_name),
        name=port.net_name,
        direction=direction,
        electrical_type=electrical_type,
        role=role,
        role_status=role_status,
        voltage_range=voltage,
        current_range=current,
        protocol=port.protocol,
        protocol_status=protocol_status,
        protocol_basis=protocol_basis,
        pin_mapping=list(port.pin_mapping),
        pin_mapping_status=pin_status,
        functions=list(port.functions),
        connected_internal_pins=port.connected_internal_pins,
        connected_external_components=port.connected_external_components,
        is_shared_power=port.is_shared_power,
        source_evidence=evidence,
        confidence=max(0.2, min(0.95, round(confidence, 3))),
        notes=notes,
    )
    if (
        role is ContractPortRole.POWER_OUTPUT
        and module_output_capability is not None
        and voltage.status is ParameterStatus.UNKNOWN
    ):
        notes.append("输出电压只有能力范围证据，未设定实际反馈分压，不作为实际输出")
    return contract_port, unknown_fields, notes


def _build_parameters(
    *,
    asset: CircuitAsset,
    primary: AssetComponent | None,
    electrical: _ElectricalFacts,
    module_input_range: ElectricalRange,
    module_output_range: ElectricalRange,
    module_output_capability: ElectricalRange | None,
    output_current_range: ElectricalRange,
    peak_current_range: ElectricalRange,
    topology: str | None,
) -> list[ContractParameter]:
    def evidence_ids(*facts: _Fact | None) -> list[str]:
        return [fact.evidence_id for fact in facts if fact is not None]

    parameters: list[ContractParameter] = []
    part = asset.electrical_params.get("part") or (
        primary.mpn or primary.part_name if primary is not None else None
    )
    if part:
        parameters.append(
            ContractParameter(
                name="part",
                value=str(part),
                status=ParameterStatus.KNOWN,
                basis=(
                    EvidenceBasis.ARCHIVE_ASSET_PARAM
                    if asset.electrical_params.get("part")
                    else EvidenceBasis.COMPONENT_LIBRARY_ATTRIBUTE
                ),
                note="器件型号来自资产参数或器件库属性",
            )
        )
    if topology:
        parameters.append(
            ContractParameter(
                name="topology",
                value=topology,
                status=ParameterStatus.KNOWN,
                basis=(
                    electrical.topology_fact.basis
                    if electrical.topology_fact
                    else EvidenceBasis.ARCHIVE_ASSET_PARAM
                ),
                evidence_ids=evidence_ids(electrical.topology_fact),
                note="拓扑来自器件库属性/描述；若与资产子类不一致已列入 limitations",
            )
        )
    parameters.append(
        ContractParameter(
            name="input_voltage_range_v",
            value=None
            if module_input_range.status is ParameterStatus.UNKNOWN
            else [module_input_range.min_value, module_input_range.max_value],
            status=module_input_range.status,
            basis=module_input_range.basis,
            evidence_ids=module_input_range.evidence_ids,
            note=module_input_range.note,
        )
    )
    parameters.append(
        ContractParameter(
            name="output_voltage_actual_v",
            value=None
            if module_output_range.status is ParameterStatus.UNKNOWN
            else [module_output_range.min_value, module_output_range.max_value],
            status=module_output_range.status,
            basis=module_output_range.basis,
            evidence_ids=module_output_range.evidence_ids,
            note=module_output_range.note,
        )
    )
    if module_output_capability is not None:
        parameters.append(
            ContractParameter(
                name="output_voltage_capability_range_v",
                value=[
                    module_output_capability.min_value,
                    module_output_capability.max_value,
                ],
                status=module_output_capability.status,
                basis=module_output_capability.basis,
                evidence_ids=module_output_capability.evidence_ids,
                note=module_output_capability.note,
            )
        )
    parameters.append(
        ContractParameter(
            name="output_current_max_a",
            value=None
            if output_current_range.status is ParameterStatus.UNKNOWN
            else output_current_range.max_value,
            status=output_current_range.status,
            basis=output_current_range.basis,
            evidence_ids=output_current_range.evidence_ids,
            note=output_current_range.note,
        )
    )
    if peak_current_range.status is not ParameterStatus.UNKNOWN:
        parameters.append(
            ContractParameter(
                name="peak_current_a",
                value=peak_current_range.max_value,
                status=peak_current_range.status,
                basis=peak_current_range.basis,
                evidence_ids=peak_current_range.evidence_ids,
                note=peak_current_range.note,
            )
        )
    if electrical.fixed_output is not None:
        parameters.append(
            ContractParameter(
                name="fixed_output",
                value=electrical.fixed_output,
                status=ParameterStatus.KNOWN,
                basis=EvidenceBasis.COMPONENT_LIBRARY_ATTRIBUTE,
                evidence_ids=evidence_ids(electrical.output_fact),
                note="固定/可调输出类型来自器件库属性",
            )
        )
    for contradiction in electrical.contradictions:
        parameters.append(
            ContractParameter(
                name="contradiction",
                value=contradiction,
                status=ParameterStatus.UNKNOWN,
                basis=EvidenceBasis.UNKNOWN,
                note="证据冲突，禁止自动修复或自动放行",
            )
        )
    return parameters


def build_asset_contract(asset: CircuitAsset) -> AssetContract:
    """由 CircuitAsset 构建强类型接口契约（只读、确定性、可审计）。"""
    facts = _collect_facts(asset)
    primary = _primary_component(asset, facts)
    primary_facts = _facts_for(asset, primary, facts)

    has_feedback_network = bool(asset.electrical_params.get("has_feedback_network"))
    electrical = _extract_electrical_facts(
        primary_facts,
        asset_category=asset.category,
        asset_subcategory=asset.subcategory,
        has_feedback_network=has_feedback_network,
    )
    topology = electrical.topology_hint or asset.subcategory
    if topology not in ("buck", "boost", "ldo"):
        topology = asset.subcategory if asset.subcategory in ("buck", "boost", "ldo") else None

    module_input_range = _input_range(electrical)
    module_output_range, module_output_capability = _output_range(
        electrical, has_feedback_network=has_feedback_network
    )
    module_output_current = _current_range(
        electrical.output_current,
        electrical.output_current_fact,
        note="器件库输出电流参数证据",
    )
    module_peak_current = _current_range(
        electrical.peak_current,
        electrical.peak_current_fact,
        note="器件库峰值电流参数证据",
    )

    ports: list[ContractPort] = []
    unknown_fields: list[str] = []
    limitations: list[str] = list(electrical.contradictions)
    for port in asset.external_ports:
        contract_port, port_unknowns, _port_notes = _build_port(
            asset,
            port,
            primary=primary,
            electrical=electrical,
            module_input_range=module_input_range,
            module_output_range=module_output_range,
            module_output_capability=module_output_capability,
            module_output_current=module_output_current,
            topology=topology,
        )
        ports.append(contract_port)
        unknown_fields.extend(port_unknowns)

    if asset.quality_level.value in ("UNVERIFIED", "PARSED"):
        limitations.append(
            f"资产质量等级 {asset.quality_level.value}，仅完成结构/契约解析，未完成人工审核或电气验证"
        )
    for issue in asset.known_issues:
        if issue not in limitations:
            limitations.append(issue)

    source_evidence: list[ContractEvidence] = []
    for fact in primary_facts:
        source_evidence.append(
            ContractEvidence(
                evidence_id=fact.evidence_id,
                source=fact.source,
                summary=fact.summary,
                basis=fact.basis,
                used_for=["electrical_parameter"],
                asset_evidence_index=fact.asset_evidence_index,
            )
        )

    parameters = _build_parameters(
        asset=asset,
        primary=primary,
        electrical=electrical,
        module_input_range=module_input_range,
        module_output_range=module_output_range,
        module_output_capability=module_output_capability,
        output_current_range=module_output_current,
        peak_current_range=module_peak_current,
        topology=topology,
    )
    for parameter in parameters:
        if parameter.status is ParameterStatus.UNKNOWN and parameter.name not in ("contradiction",):
            unknown_fields.append(f"parameter:{parameter.name}")

    members = [
        ContractMember(
            unique_id=component.unique_id,
            designator=component.designator,
            value=component.value,
            mpn=component.mpn,
            part_name=component.part_name,
            role=component.role,
            pad_count=component.pad_count,
            pin_names=list(component.pin_names),
            device_tags=list(component.device_tags),
        )
        for component in asset.components
    ]
    contract_id = "contract-" + _sha(f"{asset.asset_id}|{asset.content_digest}", 16)
    contract = AssetContract(
        contract_id=contract_id,
        asset_id=asset.asset_id,
        asset_name=asset.name,
        category=asset.category,
        subcategory=asset.subcategory,
        source_project=asset.source_project,
        source_project_name=asset.source_project_name,
        source_path=asset.provenance.source_path,
        source_sha256=asset.source_sha256,
        asset_revision=asset.revision,
        asset_content_digest=asset.content_digest,
        quality_level=asset.quality_level,
        validation_status=asset.validation_status,
        members=members,
        ports=ports,
        internal_nets=list(asset.internal_nets),
        parameters=parameters,
        unknown_fields=sorted(dict.fromkeys(unknown_fields)),
        known_issues=list(asset.known_issues),
        limitations=sorted(dict.fromkeys(limitations)),
        source_evidence=source_evidence,
        topology=topology,
    )
    digest = canonical_digest(
        contract.model_copy(update={"contract_digest": "pending"}),
        exclude_fields=DEFAULT_HASH_EXCLUDED_FIELDS | {"generated_at"},
    )
    return contract.model_copy(update={"contract_digest": digest})


class AssetContractStore:
    """契约 JSON 持久化：独立于资产本体，不修改资产质量等级。"""

    def __init__(self, library_root: Path) -> None:
        self.root = library_root / "contracts"
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, asset_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", asset_id).strip("_") or "asset"
        return self.root / f"{safe}.json"

    def save(self, contract: AssetContract) -> Path:
        path = self._path(contract.asset_id)
        atomic_write_json(path, contract.model_dump(mode="json"))
        return path

    def load(self, asset_id: str) -> AssetContract:
        raw = read_json(self._path(asset_id))
        if not isinstance(raw, dict):
            raise FileNotFoundError(f"契约不存在：{asset_id}")
        return AssetContract.model_validate(raw)

    def list_asset_ids(self) -> list[str]:
        return sorted(path.stem for path in self.root.glob("*.json"))

    def save_all(self, contracts: list[AssetContract]) -> list[Path]:
        return [self.save(contract) for contract in contracts]


def summarize_contract(contract: AssetContract) -> dict[str, Any]:
    """用于 CLI/报告的轻量摘要。"""
    return {
        "contract_id": contract.contract_id,
        "asset_id": contract.asset_id,
        "asset_name": contract.asset_name,
        "category": contract.category.value,
        "quality_level": contract.quality_level.value,
        "validation_status": contract.validation_status.value,
        "port_count": len(contract.ports),
        "known_ports": sum(
            1 for port in contract.ports if port.voltage_range.status is ParameterStatus.KNOWN
        ),
        "unknown_field_count": len(contract.unknown_fields),
        "topology": contract.topology,
    }
