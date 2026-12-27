"""Circuit Composition Planner：跨工程模块检索、选择、接口映射与组合规划。

规划器只输出待人工确认的 CompositionPlan；真实 EDA 写入必须另经 SafeExecutor 人工审批。
LLM 仅提供受 Schema/grounding 校验的模块与端口建议，确定性兼容性引擎拥有最终裁决权。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from contracts import DEFAULT_HASH_EXCLUDED_FIELDS, canonical_digest

from .asset_contract import (
    AssetContract,
    ContractElectricalType,
    ContractPort,
    ContractPortRole,
    ElectricalRange,
    EvidenceBasis,
    ParameterStatus,
    build_asset_contract,
)
from .compat import evaluate_asset
from .compatibility import (
    build_pair_report,
    combine_verdicts,
    evaluate_power_link,
    evaluate_signal_link,
    evaluate_system_checks,
    summarize_verdict,
)
from .composition_models import (
    CompositionCbbInstanceSpec,
    CompositionDisposition,
    CompositionExecutionSpec,
    CompositionPlan,
    DesignatorConflict,
    InterfaceBinding,
    ModuleCompatibilityReport,
    ModuleInstance,
    NetworkMapping,
    PortLink,
    SourceProjectRef,
    UidConflict,
    UidMapping,
)
from .library import AssetLibrary
from .llm import LLMError, LLMProvider, extract_json_object, provider_from_env
from .models import (
    AssetCategory,
    AssetMatch,
    CircuitAsset,
    ComparisonRow,
    CompatibilityCheck,
    CompatibilityReport,
    CompatibilityVerdict,
    DesignGap,
    DesignPlan,
    DesignRequirement,
    LLMAuditRecord,
    LLMTokenUsage,
    ModificationItem,
    NotImplementedItem,
    PlanStatus,
    QualityLevel,
    Relation,
    RequirementItem,
    SearchResult,
)
from .planner import (
    _asset_part_label,
    _quality_rank,
    _query_for_item,
    _source_recency,
    build_design_plan,
    parse_requirement,
)

_POWER_ROLES = {
    ContractPortRole.POWER_INPUT,
    ContractPortRole.POWER_OUTPUT,
    ContractPortRole.POWER_REFERENCE,
    ContractPortRole.POWER_INTERNAL,
}
_POWER_SINK_ROLES = {ContractPortRole.POWER_INPUT, ContractPortRole.POWER_REFERENCE}
_POWER_SOURCE_ROLES = {ContractPortRole.POWER_OUTPUT}
_SIGNAL_ROLES = {
    ContractPortRole.SIGNAL_INPUT,
    ContractPortRole.SIGNAL_OUTPUT,
    ContractPortRole.SIGNAL_BIDIR,
}
_VOLTAGE_NAME = re.compile(r"(\d+(?:\.\d+)?)V(\d+)?", re.I)
_SAFE_NET = re.compile(r"[^A-Za-z0-9_]+")
_AI_NET = re.compile(r"^\$")


class LLMModuleSuggestion(BaseModel):
    """LLM 模块选择建议（受 grounding 校验）。"""

    model_config = ConfigDict(extra="forbid")
    asset_id: str
    requirement_description: str | None = None
    reason: str = ""


class LLMPortLinkSuggestion(BaseModel):
    """LLM 端口连接建议（必须通过确定性兼容性检查）。"""

    model_config = ConfigDict(extra="forbid")
    source_asset: str
    source_port: str
    target_asset: str
    target_port: str
    target_net_name: str | None = None
    reason: str = ""


class LLMCompositionSuggestion(BaseModel):
    """LLM 组合建议的顶层 Schema。"""

    model_config = ConfigDict(extra="forbid")
    modules: list[LLMModuleSuggestion] = Field(default_factory=list)
    port_links: list[LLMPortLinkSuggestion] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


@dataclass(slots=True)
class _Candidate:
    asset: CircuitAsset
    contract: AssetContract
    match: AssetMatch
    report: CompatibilityReport
    evidence_score: float


@dataclass(slots=True)
class _SelectionDraft:
    asset: CircuitAsset
    contract: AssetContract
    role: str
    item: RequirementItem
    reasons: list[str]
    required_modifications: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _LinkDraft:
    kind: str
    target_net_name: str
    source_instance: str | None
    source_port: str | None
    target_instance: str | None
    target_port: str | None
    external_supply: bool
    external_load: bool
    source_voltage_v: float | None
    basis: str
    checks: list[CompatibilityCheck]
    notes: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> CompatibilityVerdict:
        if not self.checks:
            return CompatibilityVerdict.NEEDS_REVIEW
        return _combine_checks(self.checks)


def _combine_checks(checks: list[CompatibilityCheck]) -> CompatibilityVerdict:
    verdicts = {check.verdict for check in checks}
    for verdict in (
        CompatibilityVerdict.INCOMPATIBLE,
        CompatibilityVerdict.NEEDS_REVIEW,
        CompatibilityVerdict.UNKNOWN,
    ):
        if verdict in verdicts:
            return verdict
    return CompatibilityVerdict.COMPATIBLE


def _sha(value: str, length: int = 16) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _blocking_kinds(candidate: _Candidate) -> set[str]:
    return {
        check.kind
        for check in candidate.report.checks
        if check.verdict is CompatibilityVerdict.INCOMPATIBLE
    }


def _is_viable_for_item(candidate: _Candidate, item: RequirementItem) -> bool:
    """Phase 2 可行性：电源后级允许“外部单级输入电压不匹配”，由电源树重新验证。"""
    if candidate.report.overall_verdict is not CompatibilityVerdict.INCOMPATIBLE:
        return True
    if item.category is AssetCategory.POWER:
        return _blocking_kinds(candidate) <= {"SUPPLY_VOLTAGE"}
    return False


def _quality_level_rank(quality: QualityLevel) -> int:
    return {
        QualityLevel.UNVERIFIED: 0,
        QualityLevel.PARSED: 1,
        QualityLevel.REVIEWED: 2,
        QualityLevel.ELECTRICALLY_VERIFIED: 3,
        QualityLevel.BOARD_TESTED: 4,
    }[quality]


def _norm_name(name: str) -> str:
    return re.sub(r"[\s\-_/]+", "", name).strip().lower()


def _safe(value: str) -> str:
    cleaned = _SAFE_NET.sub("_", value).strip("_")
    return cleaned or "NET"


def _to_float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def _supply_voltage(requirement: DesignRequirement) -> float | None:
    return _to_float(requirement.electrical_params.get("supply_voltage_v"))


def _format_voltage(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return f"{int(round(value))}V"
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text.replace(".", "V") + "V" if "." in text else f"{text}V"


def _voltage_from_name(name: str) -> float | None:
    match = _VOLTAGE_NAME.search(name)
    if not match:
        return None
    whole = float(match.group(1))
    decimal = match.group(2)
    if decimal:
        return float(f"{int(whole)}.{decimal}")
    return whole


def _port_by_name(contract: AssetContract, name: str) -> ContractPort | None:
    return next((port for port in contract.ports if port.name == name), None)


def _power_ports(contract: AssetContract, roles: set[ContractPortRole]) -> list[ContractPort]:
    return [port for port in contract.ports if port.role in roles]


def _voltage_accepts(source: ElectricalRange, sink: ElectricalRange) -> bool:
    """返回源输出范围是否可能被接收端接受（不产生确定冲突）。"""
    if source.status is ParameterStatus.UNKNOWN:
        return True
    source_min, source_max = source.min_value, source.max_value
    if source.nominal_value is not None:
        source_min = source_max = source.nominal_value
    sink_min, sink_max = sink.min_value, sink.max_value
    if sink.nominal_value is not None:
        sink_min = sink_max = sink.nominal_value
    if sink_max is not None and source_min is not None and source_min > sink_max + 1e-9:
        return False
    if sink_min is not None and source_max is not None and source_max < sink_min - 1e-9:
        return False
    return True


def _range_contains_value(electrical: ElectricalRange, value: float) -> bool:
    if electrical.status is ParameterStatus.UNKNOWN:
        return True
    if electrical.nominal_value is not None:
        return abs(electrical.nominal_value - value) <= 0.05
    if electrical.min_value is not None and value < electrical.min_value - 0.05:
        return False
    if electrical.max_value is not None and value > electrical.max_value + 0.05:
        return False
    return True


def _contract_evidence_score(
    contract: AssetContract,
    asset: CircuitAsset,
    category: AssetCategory,
) -> float:
    total_ports = len(contract.ports) or 1
    mapped = sum(1 for port in contract.ports if port.pin_mapping_status is ParameterStatus.KNOWN)
    score = 0.2 * mapped / total_ports
    if category is AssetCategory.POWER:
        outputs = _power_ports(contract, _POWER_SOURCE_ROLES)
        inputs = _power_ports(contract, _POWER_SINK_ROLES)
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in outputs):
            score += 0.35
        elif any(port.voltage_range.status is ParameterStatus.PARTIAL for port in outputs):
            score += 0.15
        if any(port.current_range.status is ParameterStatus.KNOWN for port in outputs):
            score += 0.25
        if any(port.role_status is ParameterStatus.KNOWN for port in outputs):
            score += 0.05
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in inputs):
            score += 0.15
        elif any(port.voltage_range.status is ParameterStatus.PARTIAL for port in inputs):
            score += 0.07
    elif category is AssetCategory.MOTOR_DRIVER:
        outputs = [
            port
            for port in contract.ports
            if port.role is ContractPortRole.SIGNAL_OUTPUT
            and port.electrical_type is ContractElectricalType.MOTOR
        ]
        inputs = _power_ports(contract, _POWER_SINK_ROLES)
        controls = [port for port in contract.ports if port.role is ContractPortRole.SIGNAL_INPUT]
        if any(port.current_range.status is ParameterStatus.KNOWN for port in outputs):
            score += 0.3
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in inputs):
            score += 0.15
        elif any(port.voltage_range.status is ParameterStatus.PARTIAL for port in inputs):
            score += 0.07
        if controls and all(port.direction.value != "UNKNOWN" for port in controls):
            score += 0.15
    elif category is AssetCategory.MCU:
        inputs = _power_ports(contract, _POWER_SINK_ROLES)
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in inputs):
            score += 0.25
        if not bool(asset.electrical_params.get("is_development_board")):
            score += 0.25
        if any(
            parameter.name == "part" and parameter.status is ParameterStatus.KNOWN
            for parameter in contract.parameters
        ):
            score += 0.1
    elif category is AssetCategory.COMMUNICATION:
        protocol_ports = [port for port in contract.ports if port.protocol]
        if any(port.protocol_status is ParameterStatus.KNOWN for port in protocol_ports):
            score += 0.35
        inputs = _power_ports(contract, _POWER_SINK_ROLES)
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in inputs):
            score += 0.15
    elif category in (AssetCategory.LOGIC, AssetCategory.ANALOG, AssetCategory.SIGNAL_ACQUISITION):
        inputs = _power_ports(contract, _POWER_SINK_ROLES)
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in inputs):
            score += 0.2
        if category in (AssetCategory.ANALOG, AssetCategory.SIGNAL_ACQUISITION) and any(
            port.electrical_type is ContractElectricalType.ANALOG for port in contract.ports
        ):
            score += 0.15
    elif category is AssetCategory.PROTECTION:
        if any(port.voltage_range.status is ParameterStatus.KNOWN for port in contract.ports):
            score += 0.15
        if asset.electrical_params.get("protected_voltage_v") is not None:
            score += 0.1
    return min(1.0, round(score, 4))


def _sort_key(
    candidate: _Candidate,
    used_projects: set[str],
) -> tuple[Any, ...]:
    return (
        -candidate.evidence_score,
        -candidate.match.score,
        -_quality_rank(candidate.asset),
        0 if candidate.asset.source_project_name in used_projects else -1,
        -_source_recency(candidate.asset),
        candidate.asset.asset_id,
    )


class _ScopedLibrary:
    """只暴露组合选中资产的只读资产库视图，用于生成组合范围的 DesignPlan。"""

    def __init__(self, assets: list[CircuitAsset], *, root: Any = "") -> None:
        self._assets = {asset.asset_id: asset for asset in assets}
        self.root = root
        self.load_errors: list[str] = []
        payload = json.dumps(
            sorted(
                (asset.asset_id, asset.content_digest, asset.revision)
                for asset in self._assets.values()
            ),
            ensure_ascii=False,
        )
        self._digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def list_assets(self) -> list[CircuitAsset]:
        return list(self._assets.values())

    def get_asset(self, asset_id: str) -> CircuitAsset:
        return self._assets[asset_id]

    def manifest_digest(self) -> str:
        return self._digest

    def search(
        self,
        query: str,
        *,
        category: AssetCategory | None = None,
        limit: int = 30,
    ) -> SearchResult:
        tokens = [token for token in re.split(r"[\s,，;；、/|]+", query.lower()) if token]
        matches: list[AssetMatch] = []
        for asset in self._assets.values():
            if category is not None and asset.category is not category:
                continue
            text = " ".join(
                (
                    asset.name,
                    asset.category.value,
                    asset.subcategory or "",
                    " ".join(asset.tags),
                    " ".join(
                        f"{component.designator} {component.mpn or ''} "
                        f"{component.part_name or ''} {component.value or ''}"
                        for component in asset.components
                    ),
                    " ".join(f"{key}:{value}" for key, value in asset.electrical_params.items()),
                )
            ).lower()
            matched_terms = [token for token in tokens if token in text]
            score = 1.0 if not tokens else 0.5 + 0.5 * len(matched_terms) / max(len(tokens), 1)
            matches.append(
                AssetMatch(
                    asset_id=asset.asset_id,
                    name=asset.name,
                    category=asset.category,
                    score=round(score, 4),
                    quality_level=asset.quality_level,
                    matched_terms=matched_terms,
                    reasons=["组合范围 DesignPlan 视图中的已选资产"],
                    caveats=["该 DesignPlan 仅使用组合方案已选模块，非全库规划结果"],
                )
            )
        matches.sort(key=lambda match: (-match.score, match.asset_id))
        return SearchResult(
            query=query,
            category=category,
            total=len(matches),
            matches=matches[:limit],
        )


def _gather_candidates(
    requirement: DesignRequirement,
    item: RequirementItem,
    library: AssetLibrary,
    contract_cache: dict[str, AssetContract],
    *,
    preferred_asset_ids: set[str] | None = None,
) -> list[_Candidate]:
    if preferred_asset_ids:
        # 操作者显式首选资产：只在该类别内缩小候选范围，仍完整执行确定性兼容性与质量门禁。
        result = library.search("", category=item.category, limit=500)
    else:
        query = _query_for_item(requirement, item)
        result = library.search(query, category=item.category, limit=50)
        if not result.matches:
            result = library.search("", category=item.category, limit=50)
    candidates: list[_Candidate] = []
    matches = result.matches if preferred_asset_ids else result.matches[:25]
    for match in matches:
        if preferred_asset_ids and match.asset_id not in preferred_asset_ids:
            continue
        try:
            asset = library.get_asset(match.asset_id)
        except Exception:
            continue
        contract = contract_cache.get(asset.asset_id)
        if contract is None:
            contract = build_asset_contract(asset)
            contract_cache[asset.asset_id] = contract
        report = evaluate_asset(asset, requirement, item)
        candidates.append(
            _Candidate(
                asset=asset,
                contract=contract,
                match=match,
                report=report,
                evidence_score=_contract_evidence_score(contract, asset, item.category),
            )
        )
    return candidates


def _candidate_catalog(
    candidates_by_item: list[tuple[RequirementItem, list[_Candidate]]],
) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for item, candidates in candidates_by_item:
        rows: list[dict[str, Any]] = []
        for candidate in candidates[:8]:
            rows.append(
                {
                    "asset_id": candidate.asset.asset_id,
                    "name": candidate.asset.name,
                    "category": candidate.asset.category.value,
                    "source_project": candidate.asset.source_project_name,
                    "quality_level": candidate.asset.quality_level.value,
                    "evidence_score": candidate.evidence_score,
                    "compatibility_with_requirement": candidate.report.overall_verdict.value,
                    "ports": [
                        {
                            "name": port.name,
                            "role": port.role.value,
                            "direction": port.direction.value,
                            "electrical_type": port.electrical_type.value,
                            "voltage_status": port.voltage_range.status.value,
                            "voltage": {
                                "min": port.voltage_range.min_value,
                                "max": port.voltage_range.max_value,
                                "nominal": port.voltage_range.nominal_value,
                                "basis": port.voltage_range.basis.value,
                            },
                            "current_status": port.current_range.status.value,
                            "current": {
                                "max": port.current_range.max_value,
                                "basis": port.current_range.basis.value,
                            },
                            "protocol": port.protocol,
                            "protocol_status": port.protocol_status.value,
                        }
                        for port in candidate.contract.ports[:24]
                    ],
                    "known_issues": candidate.asset.known_issues[:5],
                }
            )
        catalog.append(
            {
                "requirement": item.description,
                "category": item.category.value,
                "quantity": item.quantity,
                "key_params": item.key_params,
                "candidates": rows,
            }
        )
    return catalog


def _build_composition_prompt(
    requirement: DesignRequirement,
    catalog: list[dict[str, Any]],
) -> str:
    payload = {
        "requirement_text": requirement.raw_text,
        "supply_voltage_v": requirement.electrical_params.get("supply_voltage_v"),
        "requirements": [
            {
                "description": item.description,
                "category": item.category.value,
                "quantity": item.quantity,
                "key_params": item.key_params,
            }
            for item in requirement.requirements
        ],
        "candidate_catalog": catalog,
    }
    return (
        "请根据下列设计需求与历史资产候选目录，提出跨工程模块选择与接口连接建议。\n"
        "只允许使用目录中真实存在的 asset_id 与 port 名称；不得虚构型号、电压、电流、协议或来源工程。\n"
        "请严格输出 JSON，字段为 modules、port_links、notes；"
        "其中 notes 必须是字符串数组，不能是单个字符串。\n"
        "modules 每项：asset_id、requirement_description、reason。\n"
        "port_links 每项：source_asset、source_port、target_asset、target_port、"
        "target_net_name、reason。\n"
        "你的建议只作为候选，最终兼容性与质量门禁由确定性引擎裁决。\n\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True)
    )


def _numeric_claims_grounded(text: str, prompt: str) -> bool:
    normalized_prompt = prompt.lower().replace(" ", "")
    for match in re.finditer(r"(\d+(?:\.\d+)?)\s*([VvAa])", text):
        token = (match.group(1) + match.group(2)).lower()
        if token not in normalized_prompt:
            return False
    return True


def _call_composition_llm(
    provider: LLMProvider,
    prompt: str,
) -> tuple[LLMCompositionSuggestion | None, LLMAuditRecord]:
    audit_id = uuid.uuid4().hex
    notes: list[str] = []
    completion = None
    latency_ms: int | None = None
    started = time.perf_counter()
    try:
        completion = provider.complete(
            purpose="circuit_composition",
            system=(
                "你是硬件组合规划助手。你只能从给定资产目录中选择模块和端口，"
                "输出必须是严格 JSON，不得编造资产、型号、电气参数或网络。"
            ),
            user=prompt,
        )
        latency_ms = max(0, round((time.perf_counter() - started) * 1000))
        parsed = extract_json_object(completion.text)
        suggestion = LLMCompositionSuggestion.model_validate(parsed)
        accepted = True
        notes.append("LLM 输出通过 Schema 校验；仍需确定性兼容性引擎裁决")
        usage = completion.usage or LLMTokenUsage(
            call_count=1,
            cost_basis="USAGE_NOT_REPORTED",
        )
        return suggestion, LLMAuditRecord(
            audit_id=audit_id,
            provider=completion.provider,
            model=completion.model,
            purpose="circuit_composition",
            prompt=prompt,
            raw_response=completion.text,
            parsed=parsed,
            accepted=accepted,
            fallback=False,
            notes=notes,
            usage=usage,
            latency_ms=latency_ms,
        )
    except (LLMError, ValueError, ValidationError) as exc:
        if latency_ms is None:
            latency_ms = max(0, round((time.perf_counter() - started) * 1000))
        notes.append(f"LLM 组合建议不可用，回退确定性规划：{type(exc).__name__}: {exc}")
        if completion is not None:
            usage = completion.usage or LLMTokenUsage(
                call_count=1,
                cost_basis="USAGE_NOT_REPORTED",
            )
        else:
            usage = LLMTokenUsage(call_count=0, cost_basis="NO_PROVIDER_RESPONSE")
        return None, LLMAuditRecord(
            audit_id=audit_id,
            provider=provider.provider_name,
            model=provider.model,
            purpose="circuit_composition",
            prompt=prompt,
            raw_response=completion.text if completion is not None else "",
            parsed={},
            accepted=False,
            fallback=True,
            notes=notes,
            usage=usage,
            latency_ms=latency_ms,
        )


def _llm_asset_preferences(
    suggestion: LLMCompositionSuggestion | None,
    catalog: list[dict[str, Any]],
    prompt: str,
) -> tuple[dict[str, list[str]], list[str]]:
    """按需求条目返回 LLM 资产偏好；拒绝目录外/未 grounding 的建议。"""
    by_item: dict[str, list[str]] = {}
    notes: list[str] = []
    if suggestion is None:
        return by_item, notes
    catalog_ids = {
        row["asset_id"]
        for item in catalog
        for row in item.get("candidates", [])
        if isinstance(row.get("asset_id"), str)
    }
    for choice in suggestion.modules:
        if choice.asset_id not in catalog_ids:
            notes.append(f"拒绝目录外资产建议：{choice.asset_id}")
            continue
        if not _numeric_claims_grounded(choice.reason, prompt):
            notes.append(f"拒绝包含未 grounding 数值的资产建议理由：{choice.asset_id}")
            continue
        item_description = choice.requirement_description or ""
        if not item_description:
            for item in catalog:
                if any(row["asset_id"] == choice.asset_id for row in item.get("candidates", [])):
                    item_description = str(item["requirement"])
                    break
        if not item_description:
            notes.append(f"无法将资产建议对应到需求条目：{choice.asset_id}")
            continue
        by_item.setdefault(item_description, []).append(choice.asset_id)
    return by_item, notes


def _choose_with_llm(
    viable: list[_Candidate],
    *,
    used_projects: set[str],
    llm_ids: list[str],
) -> tuple[_Candidate | None, list[str]]:
    if not viable:
        return None, []
    ranked = sorted(viable, key=lambda candidate: _sort_key(candidate, used_projects))
    best = ranked[0]
    notes: list[str] = []
    for asset_id in llm_ids:
        candidate = next((c for c in ranked if c.asset.asset_id == asset_id), None)
        if candidate is None:
            notes.append(f"LLM 建议资产 {asset_id} 不在当前可选候选中，已忽略")
            continue
        if candidate.evidence_score + 0.15 < best.evidence_score:
            notes.append(
                f"LLM 建议资产 {asset_id} 的证据评分 {candidate.evidence_score} "
                f"明显低于确定性命中 {best.evidence_score}，已拒绝"
            )
            continue
        notes.append(
            f"采纳 LLM 建议资产 {asset_id}；确定性兼容性裁决仍为 "
            f"{candidate.report.overall_verdict.value}"
        )
        return candidate, notes
    return best, notes


def _select_power_chain(
    requirement: DesignRequirement,
    item: RequirementItem,
    candidates: list[_Candidate],
    *,
    used_asset_ids: set[str],
    llm_ids: list[str],
    version_locks: dict[str, str],
) -> tuple[list[_SelectionDraft], list[str]]:
    supply = _supply_voltage(requirement)
    nodes: list[_Candidate] = []
    for candidate in candidates:
        if candidate.asset.asset_id in used_asset_ids:
            continue
        if candidate.asset.category is not AssetCategory.POWER:
            continue
        if candidate.contract.topology not in ("buck", "ldo"):
            continue
        outputs = _power_ports(candidate.contract, _POWER_SOURCE_ROLES)
        inputs = _power_ports(candidate.contract, _POWER_SINK_ROLES)
        if not outputs or not inputs:
            continue
        output_port = next(
            (port for port in outputs if port.voltage_range.status is not ParameterStatus.UNKNOWN),
            None,
        )
        input_port = next(
            (port for port in inputs if port.role is ContractPortRole.POWER_INPUT),
            inputs[0],
        )
        if output_port is None:
            continue
        if input_port.voltage_range.status is ParameterStatus.UNKNOWN:
            continue
        nodes.append(candidate)

    if not nodes:
        return [], ["没有同时具备已知输入范围与已知输出电压的降压/线性电源候选"]

    def output_range(candidate: _Candidate) -> tuple[float | None, float | None]:
        outputs = _power_ports(candidate.contract, _POWER_SOURCE_ROLES)
        port = next(
            (p for p in outputs if p.voltage_range.status is not ParameterStatus.UNKNOWN),
            outputs[0],
        )
        if port.voltage_range.nominal_value is not None:
            value = port.voltage_range.nominal_value
            return value, value
        return port.voltage_range.min_value, port.voltage_range.max_value

    def input_range(candidate: _Candidate) -> ElectricalRange:
        inputs = _power_ports(candidate.contract, _POWER_SINK_ROLES)
        port = next(
            (p for p in inputs if p.role is ContractPortRole.POWER_INPUT),
            inputs[0],
        )
        return port.voltage_range

    best_chain: list[_Candidate] = []
    best_score = -1.0

    def chain_score(chain: list[_Candidate]) -> float:
        score = len(chain) * 3.0 + sum(candidate.evidence_score for candidate in chain)
        if len({candidate.asset.source_project_name for candidate in chain}) >= 2:
            score += 1.0
        if any(candidate.asset.asset_id in llm_ids for candidate in chain):
            score += 0.1
        return score

    def dfs(
        chain: list[_Candidate],
        current_voltage: float,
        locks: dict[str, str],
    ) -> None:
        nonlocal best_chain, best_score
        if chain:
            score = chain_score(chain)
            if score > best_score or (
                abs(score - best_score) < 1e-9 and len(chain) > len(best_chain)
            ):
                best_score = score
                best_chain = list(chain)
        if len(chain) >= 3:
            return
        used = {candidate.asset.asset_id for candidate in chain}
        for candidate in nodes:
            if candidate.asset.asset_id in used:
                continue
            project_name = candidate.asset.source_project_name
            locked_sha = locks.get(project_name)
            if locked_sha is not None and locked_sha != candidate.asset.source_sha256:
                continue
            if not _range_contains_value(input_range(candidate), current_voltage):
                continue
            out_min, out_max = output_range(candidate)
            if out_min is None or out_max is None:
                continue
            if out_max >= current_voltage - 0.05 or out_min < 0:
                continue
            next_locks = dict(locks)
            next_locks.setdefault(project_name, candidate.asset.source_sha256)
            chain.append(candidate)
            dfs(chain, out_max, next_locks)
            chain.pop()

    if supply is not None:
        dfs([], supply, dict(version_locks))
    else:
        # 需求未给出输入电压时，按器件契约的输入/输出范围搜索可串联电源链；
        # 首级输入保持未解决，绝不猜测外部供电电压。
        for node in nodes:
            project_name = node.asset.source_project_name
            locked_sha = version_locks.get(project_name)
            if locked_sha is not None and locked_sha != node.asset.source_sha256:
                continue
            out_min, out_max = output_range(node)
            if out_min is None or out_max is None:
                continue
            next_locks = dict(version_locks)
            next_locks.setdefault(project_name, node.asset.source_sha256)
            dfs([node], out_max, next_locks)
    chain = best_chain
    if not chain:
        return [], (
            ["未找到可从需求输入电压开始的电源链"]
            if supply is not None
            else ["需求未给出输入电压，未找到可按契约输出电压串联的电源链"]
        )

    drafts: list[_SelectionDraft] = []
    stage_notes: list[str] = []
    chain_input_note = (
        f"跨工程电源链选择：输入 {supply}V 起，按契约电压证据串联"
        if supply is not None
        else "需求未给出输入电压；按器件契约输入/输出范围构建跨级电源链，首级输入保持未解决"
    )
    required_modifications = ["电源链各级输入电压、输出电流、上电时序与热设计需工程师复核"]
    if supply is None:
        required_modifications.append("需求未给出输入电压，电源链首级外部供电必须由工程师补充确认")
    for index, candidate in enumerate(chain):
        stage_notes.append(
            f"电源链第 {index + 1} 级：{candidate.asset.name}，"
            f"拓扑 {candidate.contract.topology}，证据评分 {candidate.evidence_score}"
        )
        drafts.append(
            _SelectionDraft(
                asset=candidate.asset,
                contract=candidate.contract,
                role="power_stage",
                item=item,
                reasons=[
                    chain_input_note,
                    *stage_notes,
                    *candidate.match.reasons[:2],
                ],
                required_modifications=list(required_modifications),
            )
        )
    return drafts, []


def _select_for_item(
    requirement: DesignRequirement,
    item: RequirementItem,
    candidates: list[_Candidate],
    *,
    used_asset_ids: set[str],
    used_projects: set[str],
    llm_ids: list[str],
    version_locks: dict[str, str],
) -> tuple[list[_SelectionDraft], list[str], DesignGap | None]:
    viable = [
        candidate
        for candidate in candidates
        if _is_viable_for_item(candidate, item)
        and candidate.asset.asset_id not in used_asset_ids
        and (
            candidate.asset.source_project_name not in version_locks
            or version_locks[candidate.asset.source_project_name] == candidate.asset.source_sha256
        )
    ]
    if not viable:
        if candidates:
            incompatible = [
                c
                for c in candidates
                if c.report.overall_verdict is CompatibilityVerdict.INCOMPATIBLE
            ]
            reason = (
                "；".join(
                    f"{check.kind}: {check.detail}"
                    for check in incompatible[0].report.checks
                    if check.verdict is CompatibilityVerdict.INCOMPATIBLE
                )[:400]
                if incompatible
                else "历史库存在候选但均被前序需求占用"
            )
            reason = "历史库候选均不兼容：" + reason if incompatible else reason
        else:
            reason = "历史资产库中未检索到该功能类别的资产"
        return (
            [],
            [],
            DesignGap(
                category=item.category,
                quantity_needed=item.quantity,
                description=f"{item.description}（数量需求 {item.quantity}）",
                reason=reason,
                suggested_action="REDESIGN_OR_ACQUIRE_NEW_ASSET",
            ),
        )

    if item.category is AssetCategory.POWER and not item.key_params.get("output_voltage_v"):
        chain, chain_notes = _select_power_chain(
            requirement,
            item,
            viable,
            used_asset_ids=used_asset_ids,
            llm_ids=llm_ids,
            version_locks=version_locks,
        )
        if chain:
            return chain, chain_notes, None

    chosen, llm_notes = _choose_with_llm(viable, used_projects=used_projects, llm_ids=llm_ids)
    assert chosen is not None
    drafts: list[_SelectionDraft] = []
    base_reasons = [
        f"检索得分 {chosen.match.score}；兼容性裁决 {chosen.report.overall_verdict.value}",
        f"契约证据评分 {chosen.evidence_score}",
        *chosen.match.reasons[:2],
        *llm_notes,
    ]
    required_modifications: list[str] = []
    if chosen.asset.quality_level.value in ("UNVERIFIED", "PARSED"):
        required_modifications.append(
            f"资产当前质量等级 {chosen.asset.quality_level.value}，使用前必须人工审核"
        )

    if item.quantity > 1:
        if item.category is AssetCategory.MOTOR_DRIVER:
            family = [
                candidate
                for candidate in viable
                if candidate.asset.source_project == chosen.asset.source_project
                and candidate.asset.source_sha256 == chosen.asset.source_sha256
                and _asset_part_label(candidate.asset) == _asset_part_label(chosen.asset)
            ]
            family.sort(key=lambda candidate: _sort_key(candidate, used_projects))
            if len(family) >= item.quantity:
                selected_family = family[: item.quantity]
                for index, candidate in enumerate(selected_family, start=1):
                    drafts.append(
                        _SelectionDraft(
                            asset=candidate.asset,
                            contract=candidate.contract,
                            role="motor_driver",
                            item=item,
                            reasons=[
                                *base_reasons,
                                f"同源同构通道 {index}/{item.quantity}；保持同一历史版本",
                            ],
                            required_modifications=list(required_modifications),
                        )
                    )
                return drafts, llm_notes, None
        for index in range(item.quantity):
            drafts.append(
                _SelectionDraft(
                    asset=chosen.asset,
                    contract=chosen.contract,
                    role=chosen.asset.category.value,
                    item=item,
                    reasons=[
                        *base_reasons,
                        f"历史同构实例不足，复用该资产第 {index + 1}/{item.quantity} 个实例",
                    ],
                    required_modifications=[
                        *required_modifications,
                        "多实例复用必须按实例作用域重命名所有非共享网络并验证零串扰",
                    ],
                )
            )
        return drafts, llm_notes, None

    role = {
        AssetCategory.POWER: "power_rail",
        AssetCategory.MCU: "mcu",
        AssetCategory.MOTOR_DRIVER: "motor_driver",
        AssetCategory.PROTECTION: "protection",
        AssetCategory.LOGIC: "logic",
        AssetCategory.ANALOG: "analog",
        AssetCategory.COMMUNICATION: "communication",
        AssetCategory.SIGNAL_ACQUISITION: "signal_acquisition",
    }.get(item.category, "functional")
    drafts.append(
        _SelectionDraft(
            asset=chosen.asset,
            contract=chosen.contract,
            role=role,
            item=item,
            reasons=base_reasons,
            required_modifications=required_modifications,
        )
    )
    return drafts, llm_notes, None


def _instance_id_for(draft: _SelectionDraft, index: int) -> str:
    if draft.role == "mcu":
        return "mcu"
    if draft.role == "motor_driver":
        return f"motor{index}"
    if draft.role == "power_rail":
        voltage = draft.item.key_params.get("output_voltage_v")
        if voltage:
            return f"power_{_safe(str(voltage))}"
        return f"power{index}"
    if draft.role == "power_stage":
        return f"power_stage{index}"
    return f"{draft.asset.category.value}{index}"


def _build_modules(
    drafts: list[_SelectionDraft],
) -> tuple[list[ModuleInstance], list[str], list[str]]:
    modules: list[ModuleInstance] = []
    reasons: list[str] = []
    notes: list[str] = []
    asset_seen: dict[str, int] = {}
    counter: dict[str, int] = {}
    for draft in drafts:
        caption = {
            "mcu": "mcu",
            "motor_driver": "motor_driver",
            "power_rail": "power_rail",
            "power_stage": "power_stage",
        }.get(draft.role, draft.asset.category.value)
        counter[caption] = counter.get(caption, 0) + 1
        index = counter[caption]
        instance_id = _instance_id_for(draft, index)
        if any(module.instance_id == instance_id for module in modules):
            instance_id = f"{instance_id}_{len(modules) + 1}"
        asset_seen[draft.asset.asset_id] = asset_seen.get(draft.asset.asset_id, 0) + 1
        anchor_uid = draft.asset.pcb_reference.anchor_uid
        anchor_designator = next(
            (
                component.designator
                for component in draft.asset.components
                if component.unique_id == anchor_uid
            ),
            None,
        )
        ordered_members = sorted(draft.asset.components, key=lambda component: component.designator)
        modules.append(
            ModuleInstance(
                instance_id=instance_id,
                asset_id=draft.asset.asset_id,
                asset_name=draft.asset.name,
                category=draft.asset.category,
                role=draft.role,
                instance_index=index,
                reused_instance=asset_seen[draft.asset.asset_id] > 1,
                source_project=draft.asset.source_project,
                source_project_name=draft.asset.source_project_name,
                source_path=draft.asset.provenance.source_path,
                source_sha256=draft.asset.source_sha256,
                ownership=draft.asset.provenance.ownership,
                asset_revision=draft.asset.revision,
                asset_content_digest=draft.asset.content_digest,
                quality_level=draft.asset.quality_level,
                validation_status=draft.asset.validation_status,
                contract_id=draft.contract.contract_id,
                contract_digest=draft.contract.contract_digest,
                member_uids=[component.unique_id for component in ordered_members],
                member_designators=[component.designator for component in ordered_members],
                anchor_designator=anchor_designator,
                reasons=draft.reasons,
                requirements_covered=[draft.item.description],
                required_modifications=draft.required_modifications,
            )
        )
        reasons.extend(draft.reasons)
    return modules, reasons, notes


def _port_ref(instance_id: str, port_name: str) -> str:
    return f"{instance_id}.{port_name}"


def _link_id(draft: _LinkDraft) -> str:
    seed = (
        f"{draft.kind}|{draft.target_net_name}|{draft.source_instance}|{draft.source_port}|"
        f"{draft.target_instance}|{draft.target_port}|{draft.external_supply}|{draft.external_load}"
    )
    return "link-" + _sha(seed, 16)


def _build_connectivity(
    *,
    modules: list[ModuleInstance],
    contracts_by_instance: dict[str, AssetContract],
    requirement: DesignRequirement,
    chain_instance_ids: list[str],
    llm_links: list[LLMPortLinkSuggestion],
    prompt: str,
) -> tuple[
    list[InterfaceBinding],
    list[PortLink],
    list[NetworkMapping],
    list[Relation],
    list[Relation],
    list[CompatibilityCheck],
    list[str],
]:
    supply = _supply_voltage(requirement)
    valid_links: list[_LinkDraft] = []
    notes: list[str] = []
    used_ports: set[tuple[str, str]] = set()
    asset_instances: dict[str, list[str]] = {}
    for module in modules:
        asset_instances.setdefault(module.asset_id, []).append(module.instance_id)

    def add_llm_links() -> None:
        for suggestion in llm_links:
            source_candidates = asset_instances.get(suggestion.source_asset, [])
            target_candidates = asset_instances.get(suggestion.target_asset, [])
            if len(source_candidates) != 1 or len(target_candidates) != 1:
                notes.append(
                    f"拒绝 LLM 端口连接 {suggestion.source_asset}.{suggestion.source_port}"
                    f" -> {suggestion.target_asset}.{suggestion.target_port}：资产实例不唯一或不存在"
                )
                continue
            if not _numeric_claims_grounded(suggestion.reason, prompt):
                notes.append(
                    f"拒绝 LLM 端口连接：理由包含未 grounding 数值 "
                    f"{suggestion.source_port}->{suggestion.target_port}"
                )
                continue
            source_instance = source_candidates[0]
            target_instance = target_candidates[0]
            source_contract = contracts_by_instance[source_instance]
            target_contract = contracts_by_instance[target_instance]
            source_port = _port_by_name(source_contract, suggestion.source_port)
            target_port = _port_by_name(target_contract, suggestion.target_port)
            if source_port is None or target_port is None:
                notes.append(
                    f"拒绝 LLM 端口连接：端口不存在 "
                    f"{suggestion.source_asset}.{suggestion.source_port} -> "
                    f"{suggestion.target_asset}.{suggestion.target_port}"
                )
                continue
            if (source_instance, source_port.name) in used_ports or (
                target_instance,
                target_port.name,
            ) in used_ports:
                notes.append(
                    f"拒绝 LLM 端口连接：端口已被其它连接占用 "
                    f"{source_port.name}->{target_port.name}"
                )
                continue
            source_is_power = source_port.role in _POWER_ROLES
            target_is_power = target_port.role in _POWER_ROLES
            if source_is_power and target_is_power:
                checks = evaluate_power_link(
                    source_contract,
                    source_port,
                    target_contract,
                    target_port,
                    source_instance=source_instance,
                    sink_instance=target_instance,
                    target_net_name=suggestion.target_net_name
                    or (source_port.name if not _AI_NET.match(source_port.name) else "LLM_POWER"),
                )
                kind = "POWER"
            elif source_port.role in _SIGNAL_ROLES and target_port.role in _SIGNAL_ROLES:
                checks = evaluate_signal_link(
                    source_contract,
                    source_port,
                    target_contract,
                    target_port,
                    target_net_name=suggestion.target_net_name or source_port.name,
                )
                kind = "SIGNAL"
            else:
                notes.append(
                    f"拒绝 LLM 端口连接：角色类型不支持 {source_port.role.value} -> "
                    f"{target_port.role.value}"
                )
                continue
            if any(check.verdict is CompatibilityVerdict.INCOMPATIBLE for check in checks):
                notes.append(
                    f"拒绝 LLM 端口连接：确定性检查不兼容 {source_port.name}->{target_port.name}"
                )
                continue
            target_net = suggestion.target_net_name or source_port.name
            if _safe(target_net) != target_net:
                target_net = _safe(target_net)
                notes.append(f"LLM 目标网络名含非法字符，已规范化为 {target_net}")
            draft = _LinkDraft(
                kind=kind,
                target_net_name=target_net,
                source_instance=source_instance,
                source_port=source_port.name,
                target_instance=target_instance,
                target_port=target_port.name,
                external_supply=False,
                external_load=False,
                source_voltage_v=None,
                basis="LLM 建议 + 确定性方向/类型/协议/电压检查",
                checks=checks,
                notes=[f"LLM 理由：{suggestion.reason}"] if suggestion.reason else [],
            )
            valid_links.append(draft)
            used_ports.add((source_instance, source_port.name))
            used_ports.add((target_instance, target_port.name))
            notes.append(
                f"采纳 LLM 端口连接建议 {source_port.name} -> {target_port.name}，"
                f"确定性裁决 {draft.verdict.value}"
            )

    add_llm_links()

    # 构建电源输出轨记录（以源端口网络名作为目标网络名）。
    rails: list[dict[str, Any]] = []
    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        for port in _power_ports(contract, _POWER_SOURCE_ROLES):
            if (module.instance_id, port.name) in used_ports:
                continue
            if not _AI_NET.match(port.name):
                target_net = port.name
            elif port.voltage_range.nominal_value is not None:
                target_net = _format_voltage(port.voltage_range.nominal_value)
            else:
                target_net = "RAIL_" + _safe(port.name)
            rails.append(
                {
                    "instance": module.instance_id,
                    "port": port,
                    "target_net": target_net,
                    "voltage": port.voltage_range,
                }
            )
    external_voltage = supply
    external_net = f"VIN_{_safe(_format_voltage(supply))}" if supply is not None else "VIN_EXTERNAL"

    chain_prev: dict[str, str | None] = {}
    for index, instance_id in enumerate(chain_instance_ids):
        chain_prev[instance_id] = chain_instance_ids[index - 1] if index > 0 else None

    def external_candidate(sink_instance: str, sink_port: ContractPort) -> dict[str, Any] | None:
        if external_voltage is None:
            return None
        external_range = ElectricalRange(
            status=ParameterStatus.KNOWN,
            min_value=external_voltage,
            max_value=external_voltage,
            nominal_value=external_voltage,
            unit="V",
            basis=EvidenceBasis.REQUIREMENT,
            note="外部供电电压来自结构化设计需求，非历史资产参数",
        )
        # 用一个临时外部范围比较，避免把需求电压写入持久契约。
        if not _voltage_accepts(external_range, sink_port.voltage_range):
            return None
        return {
            "instance": None,
            "port": None,
            "target_net": external_net,
            "voltage": external_range,
            "external": True,
        }

    def choose_source(
        sink_instance: str,
        sink_port: ContractPort,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        if sink_instance in chain_prev:
            previous = chain_prev[sink_instance]
            if previous is None:
                if external_voltage is not None:
                    return external_candidate(sink_instance, sink_port), [
                        "电源链首级按需求输入电压接入外部供电"
                    ]
                return None, ["电源链首级缺少需求输入电压"]
            previous_contract = contracts_by_instance[previous]
            previous_outputs = _power_ports(previous_contract, _POWER_SOURCE_ROLES)
            if not previous_outputs:
                return None, [f"电源链上级 {previous} 没有电源输出端口"]
            rail = next(
                (
                    row
                    for row in rails
                    if row["instance"] == previous and row["port"].name == previous_outputs[0].name
                ),
                None,
            )
            return rail, [f"按电源链顺序连接上级 {previous} 的输出"]

        candidates: list[tuple[dict[str, Any], bool, CompatibilityVerdict, str]] = []
        for rail in rails:
            if rail["instance"] == sink_instance:
                continue
            verdict, detail = _voltage_verdict_for_contracts(
                rail["voltage"], sink_port.voltage_range
            )
            if verdict is CompatibilityVerdict.INCOMPATIBLE:
                continue
            name_match = _norm_name(rail["target_net"]) == _norm_name(sink_port.name)
            if not name_match:
                value = _voltage_from_name(sink_port.name)
                if value is not None:
                    name_match = _range_contains_value(rail["voltage"], value)
            candidates.append((rail, name_match, verdict, detail))
        external = external_candidate(sink_instance, sink_port)
        if external is not None:
            external_name_match = _norm_name(external["target_net"]) == _norm_name(sink_port.name)
            if not external_name_match:
                value = _voltage_from_name(sink_port.name)
                if value is not None and external_voltage is not None:
                    external_name_match = abs(value - external_voltage) <= 0.05
            external_verdict, external_detail = _voltage_verdict_for_contracts(
                external["voltage"],
                sink_port.voltage_range,
            )
            candidates.append((external, external_name_match, external_verdict, external_detail))
        if not candidates:
            return None, ["没有电压证据可接受且不冲突的电源源"]
        named = [row for row in candidates if row[1]]
        if len(named) == 1:
            return named[0][0], [f"按端口/电压名称匹配：{named[0][3]}"]
        if len(named) > 1:
            verdict_rank = {
                CompatibilityVerdict.COMPATIBLE: 0,
                CompatibilityVerdict.UNKNOWN: 1,
                CompatibilityVerdict.NEEDS_REVIEW: 2,
                CompatibilityVerdict.INCOMPATIBLE: 3,
            }
            named.sort(key=lambda row: (verdict_rank[row[2]], row[0]["target_net"]))
            if verdict_rank[named[0][2]] < verdict_rank[named[1][2]]:
                return named[0][0], [f"多个名称命中中唯一更优：{named[0][3]}"]
            return None, ["存在多个名称命中的电源源，拒绝自动猜测"]
        if sink_port.voltage_range.status is ParameterStatus.UNKNOWN and not named:
            return None, ["接收端输入电压范围未知且没有端口/电压名称匹配，拒绝仅凭唯一候选自动连接"]
        if len(candidates) == 1:
            return candidates[0][0], [f"唯一无冲突候选：{candidates[0][3]}"]
        compatible = [row for row in candidates if row[2] is CompatibilityVerdict.COMPATIBLE]
        if len(compatible) == 1:
            return compatible[0][0], [f"唯一电压兼容候选：{compatible[0][3]}"]
        return None, ["存在多个电源源候选，缺少唯一性证据，保持未解决"]

    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        for port in _power_ports(contract, _POWER_SINK_ROLES):
            if (module.instance_id, port.name) in used_ports:
                continue
            source, decision_notes = choose_source(module.instance_id, port)
            notes.extend(decision_notes)
            if source is None:
                continue
            source_instance: str | None = None
            source_port_name: str | None = None
            if source.get("external"):
                checks = evaluate_power_link(
                    None,
                    None,
                    contract,
                    port,
                    source_instance=None,
                    sink_instance=module.instance_id,
                    target_net_name=source["target_net"],
                    external_supply_voltage=external_voltage,
                )
                draft = _LinkDraft(
                    kind="POWER",
                    target_net_name=source["target_net"],
                    source_instance=None,
                    source_port=None,
                    target_instance=module.instance_id,
                    target_port=port.name,
                    external_supply=True,
                    external_load=False,
                    source_voltage_v=external_voltage,
                    basis="需求给出输入电压 + 模块电源输入角色契约",
                    checks=checks,
                    notes=list(decision_notes),
                )
            else:
                source_instance = str(source["instance"])
                source_port = source["port"]
                source_port_name = source_port.name
                source_contract = contracts_by_instance[source_instance]
                checks = evaluate_power_link(
                    source_contract,
                    source_port,
                    contract,
                    port,
                    source_instance=source_instance,
                    sink_instance=module.instance_id,
                    target_net_name=source["target_net"],
                    external_supply_voltage=None,
                )
                draft = _LinkDraft(
                    kind="POWER",
                    target_net_name=source["target_net"],
                    source_instance=source_instance,
                    source_port=source_port.name,
                    target_instance=module.instance_id,
                    target_port=port.name,
                    external_supply=False,
                    external_load=False,
                    source_voltage_v=None,
                    basis="端口角色 + 电压证据 + 名称匹配",
                    checks=checks,
                    notes=list(decision_notes),
                )
            valid_links.append(draft)
            used_ports.add((module.instance_id, port.name))
            if source_instance is not None and source_port_name is not None:
                used_ports.add((source_instance, source_port_name))

    # 信号：先验证 LLM 建议，再对同名端口做保守配对。
    signal_ports: list[tuple[str, ContractPort]] = []
    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        for port in contract.ports:
            if port.role in _SIGNAL_ROLES and (module.instance_id, port.name) not in used_ports:
                signal_ports.append((module.instance_id, port))
    by_name: dict[str, list[tuple[str, ContractPort]]] = {}
    for instance_id, port in signal_ports:
        by_name.setdefault(_norm_name(port.name), []).append((instance_id, port))

    def orientation(
        left: tuple[str, ContractPort],
        right: tuple[str, ContractPort],
    ) -> tuple[tuple[str, ContractPort], tuple[str, ContractPort]] | None:
        left_dir = left[1].direction.value
        right_dir = right[1].direction.value
        if left_dir == "IN" and right_dir in ("OUT", "BIDIR"):
            return right, left
        if right_dir == "IN" and left_dir in ("OUT", "BIDIR"):
            return left, right
        if left_dir == "OUT" and right_dir == "BIDIR":
            return left, right
        if right_dir == "OUT" and left_dir == "BIDIR":
            return right, left
        if left_dir == "BIDIR" and right_dir == "BIDIR":
            return left, right
        return None

    for entries in by_name.values():
        if len(entries) < 2:
            continue
        # 本轮保守处理：同名网络仅允许两个端口自动配对。
        unique_instances = {entry[0] for entry in entries}
        if len(unique_instances) != 2 or len(entries) != 2:
            notes.append(
                "同名信号网络 " + entries[0][1].name + " 出现在多个实例，拒绝自动合并，需人工确认"
            )
            continue
        oriented = orientation(entries[0], entries[1])
        if oriented is None:
            notes.append(f"同名信号端口 {entries[0][1].name} 方向不构成源到汇，未自动连接")
            continue
        source_entry, sink_entry = oriented
        source_instance, source_port = source_entry
        sink_instance, sink_port = sink_entry
        target_net = (
            source_port.name
            if _norm_name(source_port.name) == _norm_name(sink_port.name)
            else source_port.name
        )
        checks = evaluate_signal_link(
            contracts_by_instance[source_instance],
            source_port,
            contracts_by_instance[sink_instance],
            sink_port,
            target_net_name=target_net,
        )
        draft = _LinkDraft(
            kind="SIGNAL",
            target_net_name=target_net,
            source_instance=source_instance,
            source_port=source_port.name,
            target_instance=sink_instance,
            target_port=sink_port.name,
            external_supply=False,
            external_load=False,
            source_voltage_v=None,
            basis="同名信号端口 + 方向/类型/协议确定性检查（仅提案）",
            checks=checks,
            notes=["仅因历史网络名一致而提出的连接，不代表目标工程已验证"],
        )
        valid_links.append(draft)
        used_ports.add((source_instance, source_port.name))
        used_ports.add((sink_instance, sink_port.name))

    # 外部接口与未解决端口。
    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        for port in contract.ports:
            if (module.instance_id, port.name) in used_ports:
                continue
            if port.role is ContractPortRole.GROUND:
                continue
            if port.role in _POWER_SINK_ROLES:
                continue
            if port.role in _POWER_SOURCE_ROLES:
                target = port.name if not _AI_NET.match(port.name) else _safe(port.name)
                draft = _LinkDraft(
                    kind="POWER",
                    target_net_name=target,
                    source_instance=module.instance_id,
                    source_port=port.name,
                    target_instance=None,
                    target_port=None,
                    external_supply=False,
                    external_load=True,
                    source_voltage_v=None,
                    basis="电源输出未被模块使用，标记为外部负载/待确认",
                    checks=[],
                    notes=["电源输出当前无内部负载；需外部负载或重新规划"],
                )
                valid_links.append(draft)
                used_ports.add((module.instance_id, port.name))
            elif port.role in _SIGNAL_ROLES or port.electrical_type in (
                ContractElectricalType.MOTOR,
                ContractElectricalType.COMMUNICATION,
                ContractElectricalType.ANALOG,
                ContractElectricalType.CLOCK,
                ContractElectricalType.RESET,
            ):
                target = f"EXT_{_safe(module.instance_id)}_{_safe(port.name)}"
                is_input = port.role is ContractPortRole.SIGNAL_INPUT
                draft = _LinkDraft(
                    kind="SIGNAL",
                    target_net_name=target,
                    source_instance=None if is_input else module.instance_id,
                    source_port=None if is_input else port.name,
                    target_instance=module.instance_id if is_input else None,
                    target_port=port.name if is_input else None,
                    external_supply=False,
                    external_load=True,
                    source_voltage_v=None,
                    basis="未被内部模块消费的接口，标记为外部接口/未解决",
                    checks=[],
                    notes=[
                        "保留为外部接口候选，需连接器/外部电路确认"
                        if not is_input
                        else "输入端口未被内部模块驱动，需外部信号源或设计补充"
                    ],
                )
                valid_links.append(draft)
                used_ports.add((module.instance_id, port.name))

    port_links = [
        PortLink(
            link_id=_link_id(draft),
            kind=draft.kind,
            target_net_name=draft.target_net_name,
            source_instance=draft.source_instance,
            source_port=draft.source_port,
            source_asset_id=(
                next(
                    (
                        module.asset_id
                        for module in modules
                        if module.instance_id == draft.source_instance
                    ),
                    None,
                )
            ),
            target_instance=draft.target_instance,
            target_port=draft.target_port,
            target_asset_id=(
                next(
                    (
                        module.asset_id
                        for module in modules
                        if module.instance_id == draft.target_instance
                    ),
                    None,
                )
            ),
            external_supply=draft.external_supply,
            external_load=draft.external_load,
            source_voltage_v=draft.source_voltage_v,
            verdict=draft.verdict,
            basis=draft.basis,
            checks=draft.checks,
            notes=draft.notes,
        )
        for draft in valid_links
    ]

    # 每实例端口的接口绑定。
    bindings: list[InterfaceBinding] = []
    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        for port in contract.ports:
            linked = [
                link
                for link in port_links
                if (link.source_instance == module.instance_id and link.source_port == port.name)
                or (link.target_instance == module.instance_id and link.target_port == port.name)
            ]
            port_target_net = linked[0].target_net_name if linked else None
            if port.role is ContractPortRole.GROUND:
                disposition = CompositionDisposition.SHARED_GROUND
                status = CompatibilityVerdict.COMPATIBLE
                port_target_net = "GND"
                binding_notes = ["所有模块地端口映射到共同 GND；共地回流路径仍需按实际布局验证"]
            elif port.role is ContractPortRole.POWER_INTERNAL:
                disposition = CompositionDisposition.INTERNAL
                status = CompatibilityVerdict.NEEDS_REVIEW
                port_target_net = None
                binding_notes = [
                    "内部稳压/核心电压节点，不应引出为普通外部接口；"
                    "历史资产边界未纳入相关去耦电容，需人工复核"
                ]
            elif linked:
                link = linked[0]
                if link.external_load:
                    disposition = CompositionDisposition.EXTERNAL_INTERFACE
                elif link.kind == "SIGNAL":
                    disposition = CompositionDisposition.SIGNAL_LINK
                elif link.kind == "POWER":
                    disposition = CompositionDisposition.SHARED_POWER
                else:
                    disposition = CompositionDisposition.UNRESOLVED
                status = link.verdict
                binding_notes = list(link.notes)
            elif port.role in _POWER_SINK_ROLES:
                disposition = CompositionDisposition.UNRESOLVED
                status = CompatibilityVerdict.UNKNOWN
                binding_notes = ["未找到有证据的电压兼容电源源，保持未解决"]
            else:
                disposition = CompositionDisposition.UNRESOLVED
                status = CompatibilityVerdict.UNKNOWN
                binding_notes = ["端口未形成可验证的接口映射"]
            bindings.append(
                InterfaceBinding(
                    binding_id="bind-" + _sha(f"{module.instance_id}|{port.name}", 14),
                    instance_id=module.instance_id,
                    asset_id=module.asset_id,
                    port_name=port.name,
                    port_role=port.role.value,
                    target_net_name=port_target_net,
                    disposition=disposition,
                    status=status,
                    link_ids=[link.link_id for link in linked],
                    notes=binding_notes,
                )
            )

    # 目标网络映射汇总。
    network_groups: dict[str, list[InterfaceBinding]] = {}
    for binding in bindings:
        if binding.target_net_name:
            network_groups.setdefault(binding.target_net_name, []).append(binding)
    links_by_net: dict[str, list[PortLink]] = {}
    for link in port_links:
        links_by_net.setdefault(link.target_net_name, []).append(link)
    network_mappings: list[NetworkMapping] = []
    for net_name, group in sorted(network_groups.items()):
        role = "SIGNAL"
        if net_name == "GND" or any(
            binding.port_role == ContractPortRole.GROUND.value for binding in group
        ):
            role = "GROUND"
        elif any(
            binding.port_role
            in {
                ContractPortRole.POWER_INPUT.value,
                ContractPortRole.POWER_OUTPUT.value,
                ContractPortRole.POWER_REFERENCE.value,
            }
            for binding in group
        ):
            role = "POWER"
        elif any(
            binding.disposition is CompositionDisposition.EXTERNAL_INTERFACE for binding in group
        ):
            role = "EXTERNAL"
        net_links = links_by_net.get(net_name, [])
        if net_links:
            status = _combine_checks([check for link in net_links for check in link.checks])
        elif role == "GROUND":
            status = CompatibilityVerdict.COMPATIBLE
        else:
            status = _worst_binding_status(group)
        network_mappings.append(
            NetworkMapping(
                target_net_name=net_name,
                role=role,
                port_refs=sorted(
                    _port_ref(binding.instance_id, binding.port_name) for binding in group
                ),
                status=status,
                notes=[
                    "目标网络映射由组合规划生成，尚未写入目标工程",
                    *([f"共 {len(net_links)} 条端口连接"] if net_links else []),
                ],
            )
        )

    power_tree: list[Relation] = []
    signal_tree: list[Relation] = []
    for link in port_links:
        if link.kind == "POWER":
            if link.external_supply:
                power_tree.append(
                    Relation(
                        kind="POWER",
                        from_asset=None,
                        from_port=None,
                        to_asset=link.target_instance,
                        to_port=link.target_port,
                        target=link.target_net_name,
                        description=(
                            f"外部输入 {link.source_voltage_v}V 接入 "
                            f"{link.target_instance}.{link.target_port}"
                        ),
                        status=link.verdict.value,
                    )
                )
            elif link.source_instance and link.target_instance:
                power_tree.append(
                    Relation(
                        kind="POWER",
                        from_asset=link.source_instance,
                        from_port=link.source_port,
                        to_asset=link.target_instance,
                        to_port=link.target_port,
                        target=link.target_net_name,
                        description=(
                            f"{link.source_instance}.{link.source_port} -> "
                            f"{link.target_instance}.{link.target_port}"
                        ),
                        status=link.verdict.value,
                    )
                )
            elif link.external_load and link.source_instance:
                power_tree.append(
                    Relation(
                        kind="POWER",
                        from_asset=link.source_instance,
                        from_port=link.source_port,
                        target=link.target_net_name,
                        description=f"{link.source_instance}.{link.source_port} 输出未分配内部负载",
                        status=link.verdict.value,
                    )
                )
        elif link.kind == "SIGNAL":
            signal_tree.append(
                Relation(
                    kind="SIGNAL",
                    from_asset=link.source_instance,
                    from_port=link.source_port,
                    to_asset=link.target_instance,
                    to_port=link.target_port,
                    target=link.target_net_name,
                    description=(
                        f"{link.source_instance or '外部'}.{link.source_port or '?'} -> "
                        f"{link.target_instance or '外部'}.{link.target_port or '?'}"
                    ),
                    status=link.verdict.value,
                )
            )

    all_checks = [check for link in port_links for check in link.checks]
    return bindings, port_links, network_mappings, power_tree, signal_tree, all_checks, notes


def _voltage_verdict_for_contracts(
    source: ElectricalRange,
    sink: ElectricalRange,
) -> tuple[CompatibilityVerdict, str]:
    if source.status is ParameterStatus.UNKNOWN or sink.status is ParameterStatus.UNKNOWN:
        if sink.status is ParameterStatus.UNKNOWN and source.status is ParameterStatus.KNOWN:
            return CompatibilityVerdict.UNKNOWN, "接收端电压范围未知"
        if source.status is ParameterStatus.UNKNOWN and sink.status is ParameterStatus.KNOWN:
            return CompatibilityVerdict.UNKNOWN, "源端电压范围未知"
        return CompatibilityVerdict.UNKNOWN, "双方电压证据不完整"
    source_min, source_max = source.min_value, source.max_value
    if source.nominal_value is not None:
        source_min = source_max = source.nominal_value
    sink_min, sink_max = sink.min_value, sink.max_value
    if sink.nominal_value is not None:
        sink_min = sink_max = sink.nominal_value
    if source_min is None or source_max is None or sink_min is None or sink_max is None:
        if (sink_max is not None and source_min is not None and source_min > sink_max + 1e-9) or (
            sink_min is not None and source_max is not None and source_max < sink_min - 1e-9
        ):
            return CompatibilityVerdict.INCOMPATIBLE, "已知边界发生冲突"
        return CompatibilityVerdict.UNKNOWN, "范围证据缺少单边界"
    if source_min >= sink_min - 1e-9 and source_max <= sink_max + 1e-9:
        return (
            CompatibilityVerdict.COMPATIBLE,
            f"{source_min}~{source_max}V 位于 {sink_min}~{sink_max}V",
        )
    if source_max < sink_min or source_min > sink_max:
        return (
            CompatibilityVerdict.INCOMPATIBLE,
            f"{source_min}~{source_max}V 与 {sink_min}~{sink_max}V 不相交",
        )
    return CompatibilityVerdict.INCOMPATIBLE, "源输出范围未完全落在接收端允许范围"


def _worst_binding_status(bindings: list[InterfaceBinding]) -> CompatibilityVerdict:
    for verdict in (
        CompatibilityVerdict.INCOMPATIBLE,
        CompatibilityVerdict.NEEDS_REVIEW,
        CompatibilityVerdict.UNKNOWN,
    ):
        if any(binding.status is verdict for binding in bindings):
            return verdict
    return CompatibilityVerdict.COMPATIBLE


def _build_uid_map(
    modules: list[ModuleInstance],
) -> tuple[list[UidMapping], list[UidConflict], list[DesignatorConflict]]:
    mappings: list[UidMapping] = []
    by_uid: dict[str, list[str]] = {}
    by_designator: dict[str, list[str]] = {}
    for module in modules:
        designators = list(module.member_designators)
        for index, unique_id in enumerate(module.member_uids):
            designator = designators[index] if index < len(designators) else unique_id
            mappings.append(
                UidMapping(
                    instance_id=module.instance_id,
                    asset_id=module.asset_id,
                    source_project=module.source_project,
                    source_sha256=module.source_sha256,
                    source_unique_id=unique_id,
                    source_designator=designator,
                    target_scope=module.instance_id,
                    target_reference=f"{module.instance_id}:{unique_id}",
                    resolution="SCOPED_BY_INSTANCE",
                    notes=[
                        "跨工程 UID 不全局复用；真实目标工程由 SafeExecutor/CBB 实例化重新分配身份",
                        "来源 UID 与位号保留在规划与提取 manifest 中供追溯",
                    ],
                )
            )
            by_uid.setdefault(unique_id, []).append(module.instance_id)
        for designator in designators:
            by_designator.setdefault(designator, []).append(module.instance_id)
    uid_conflicts = [
        UidConflict(
            source_unique_id=unique_id,
            instances=sorted(set(instances)),
            resolution="INSTANCE_SCOPED",
            resolved=True,
            note="重复来源 UID 已按实例作用域隔离；未把不同工程同名 UID 视为同一对象",
        )
        for unique_id, instances in sorted(by_uid.items())
        if len(instances) > 1
    ]
    designator_conflicts = [
        DesignatorConflict(
            designator=designator,
            instances=sorted(set(instances)),
            resolution="CBB_INSTANTIATION_RENAMES",
            resolved=True,
            note="真实 CBB 实例化会追加实例后缀；需在重开验收中核对位号与网表",
        )
        for designator, instances in sorted(by_designator.items())
        if len(instances) > 1
    ]
    return mappings, uid_conflicts, designator_conflicts


def _build_execution_spec(
    *,
    composition_id: str,
    modules: list[ModuleInstance],
    contracts_by_instance: dict[str, AssetContract],
    bindings: list[InterfaceBinding],
) -> CompositionExecutionSpec:
    binding_map = {(binding.instance_id, binding.port_name): binding for binding in bindings}
    target_usage: dict[str, int] = {}
    for binding in bindings:
        if binding.target_net_name:
            target_usage[binding.target_net_name] = target_usage.get(binding.target_net_name, 0) + 1
    specs: list[CompositionCbbInstanceSpec] = []
    for index, module in enumerate(modules):
        contract = contracts_by_instance[module.instance_id]
        net_renames: dict[str, str] = {}
        for port in contract.ports:
            port_binding = binding_map.get((module.instance_id, port.name))
            target_net = port_binding.target_net_name if port_binding is not None else None
            if target_net is None:
                prefix = (
                    "PRIV"
                    if port_binding is not None
                    and port_binding.disposition is CompositionDisposition.INTERNAL
                    else "UNRESOLVED"
                )
                target_net = f"{prefix}_{_safe(module.instance_id)}_{_safe(port.name)}"
            if target_net != port.name:
                net_renames[port.name] = target_net
        shared_nets = sorted(
            {
                binding.target_net_name
                for binding in bindings
                if binding.instance_id == module.instance_id
                and binding.target_net_name is not None
                and target_usage.get(binding.target_net_name, 0) > 1
            }
        )
        cbb_name = f"C_{_safe(module.instance_id)}_{_safe(module.asset_name)}"[:70]
        specs.append(
            CompositionCbbInstanceSpec(
                instance_id=module.instance_id,
                asset_id=module.asset_id,
                cbb_name=cbb_name,
                source_archive_path=module.source_path,
                source_archive_sha256=module.source_sha256,
                component_designators=list(module.member_designators),
                anchor_designator=module.anchor_designator,
                net_renames=net_renames,
                shared_nets=shared_nets,
                schematic_x_10mil=150.0 + (index % 4) * 500.0,
                schematic_y_10mil=-200.0 - (index // 4) * 320.0,
                pcb_anchor_x_mil=600.0 + (index % 4) * 1800.0,
                pcb_anchor_y_mil=600.0 + (index // 4) * 1500.0,
                notes=[
                    "仅作为离线 CBB 提取与待审批执行规格",
                    "PCB 坐标为规划占位，未执行板框/碰撞/丝印验证",
                    "shared_nets 是 SafeExecutor CBB 计划共享网络白名单（含电源/地/确实有意共享的信号）",
                ],
            )
        )
    payload = json.dumps(
        [spec.model_dump(mode="json") for spec in specs],
        ensure_ascii=False,
        sort_keys=True,
    )
    return CompositionExecutionSpec(
        execution_plan_id="cbb-exec-" + _sha(f"{composition_id}|{payload}", 16),
        cbb_instances=specs,
        board_width_mil=8400.0,
        board_height_mil=6000.0,
        notes=[
            "执行规格状态为 NOT_EXECUTED_AWAITING_HUMAN_APPROVAL",
            "真实 EDA 写入必须由 SafeExecutor 在真实人工审批令牌、独立目标工程副本与重开验收下执行",
            "本轮不启动 EDA 会话，不修改任何历史源工程",
        ],
    )


def _composition_id(requirement: DesignRequirement, library: AssetLibrary) -> str:
    seed = f"{requirement.raw_text}|{library.manifest_digest()}"
    return "composition-" + _sha(seed, 16)


def _source_project_refs(modules: list[ModuleInstance]) -> list[SourceProjectRef]:
    """同名工程、同一工程的不同归档版本分别保留来源明细。"""
    grouped: dict[tuple[str, str], list[ModuleInstance]] = {}
    for module in modules:
        grouped.setdefault((module.source_project, module.source_sha256), []).append(module)
    refs = [
        SourceProjectRef(
            project_id=project_id,
            project_name=items[0].source_project_name,
            source_sha256=sha,
            asset_ids=sorted({item.asset_id for item in items}),
            instance_ids=[item.instance_id for item in items],
            count=len(items),
        )
        for (project_id, sha), items in grouped.items()
    ]
    return sorted(refs, key=lambda ref: (ref.project_name, ref.project_id, ref.source_sha256))


def build_composition_plan(
    requirement: DesignRequirement,
    library: AssetLibrary,
    *,
    llm_provider: LLMProvider | None = None,
    llm_requested: bool = False,
    preferred_asset_ids: list[str] | None = None,
) -> CompositionPlan:
    """跨工程组合规划主入口；输出待人工确认的 CompositionPlan。

    ``preferred_asset_ids`` 仅用于把候选范围缩小到操作者明确指定的历史资产，
    仍必须通过确定性需求兼容性、模块间兼容性与质量证据门禁；不会被提升为 REVIEWED，
    也不会绕过 UNKNOWN/NEEDS_REVIEW。
    """
    requirement = requirement.model_copy(deep=True)
    preferred_ids = {
        str(asset_id).strip() for asset_id in (preferred_asset_ids or []) if str(asset_id).strip()
    }
    audit_records: list[LLMAuditRecord] = []
    provider = llm_provider
    if provider is None and llm_requested:
        audit_records.append(
            LLMAuditRecord(
                audit_id=uuid.uuid4().hex,
                provider="unavailable",
                model="none",
                purpose="circuit_composition",
                prompt="",
                raw_response="",
                parsed={},
                accepted=False,
                fallback=True,
                notes=["未配置 EDA_AGENT_LLM_API_KEY / EDA_AGENT_LLM_MODEL，已回退确定性组合规划"],
                usage=LLMTokenUsage(call_count=0, cost_basis="NO_PROVIDER_RESPONSE"),
            )
        )

    contract_cache: dict[str, AssetContract] = {}
    candidates_by_item: list[tuple[RequirementItem, list[_Candidate]]] = []
    comparisons: list[ComparisonRow] = []
    for item in requirement.requirements:
        candidates = _gather_candidates(
            requirement,
            item,
            library,
            contract_cache,
            preferred_asset_ids=preferred_ids or None,
        )
        candidates_by_item.append((item, candidates))
        for candidate in candidates:
            notes = [
                candidate.report.summary,
                f"契约证据评分 {candidate.evidence_score}",
                f"来源 {candidate.asset.source_project_name}",
                *[
                    check.detail
                    for check in candidate.report.checks
                    if check.verdict is CompatibilityVerdict.INCOMPATIBLE
                ][:2],
            ]
            if (
                item.category is AssetCategory.POWER
                and candidate.report.overall_verdict is CompatibilityVerdict.INCOMPATIBLE
                and _blocking_kinds(candidate) <= {"SUPPLY_VOLTAGE"}
            ):
                notes.append(
                    "基础规划器的 SUPPLY_VOLTAGE 按单级直连评估；Phase 2 组合规划将其作为电源树后级，由实际输入轨重新验证"
                )
            comparisons.append(
                ComparisonRow(
                    requirement=item.description,
                    category=item.category,
                    asset_id=candidate.asset.asset_id,
                    asset_name=candidate.asset.name,
                    applicability=candidate.report.overall_verdict,
                    score=candidate.match.score,
                    notes=notes,
                )
            )

    catalog = _candidate_catalog(candidates_by_item)
    prompt = ""
    llm_suggestion: LLMCompositionSuggestion | None = None
    llm_preferences: dict[str, list[str]] = {}
    if provider is not None:
        prompt = _build_composition_prompt(requirement, catalog)
        llm_suggestion, audit = _call_composition_llm(provider, prompt)
        audit_records.append(audit)
        llm_preferences, preference_notes = _llm_asset_preferences(llm_suggestion, catalog, prompt)
        if preference_notes:
            audit = audit.model_copy(
                update={
                    "notes": [*audit.notes, *preference_notes],
                }
            )
            audit_records[-1] = audit

    llm_links = list(llm_suggestion.port_links) if llm_suggestion is not None else []

    used_asset_ids: set[str] = set()
    used_projects: set[str] = set()
    version_locks: dict[str, str] = {}
    drafts: list[_SelectionDraft] = []
    gaps: list[DesignGap] = []
    selection_notes: list[str] = []
    for item, candidates in candidates_by_item:
        selected, item_selection_notes, gap = _select_for_item(
            requirement,
            item,
            candidates,
            used_asset_ids=used_asset_ids,
            used_projects=used_projects,
            llm_ids=llm_preferences.get(item.description, []),
            version_locks=version_locks,
        )
        selection_notes.extend(item_selection_notes)
        if gap is not None:
            gaps.append(gap)
        for draft in selected:
            used_projects.add(draft.asset.source_project_name)
            version_locks.setdefault(
                draft.asset.source_project_name,
                draft.asset.source_sha256,
            )
            used_asset_ids.add(draft.asset.asset_id)
            drafts.append(draft)

    if audit_records and selection_notes:
        llm_selection_notes = [note for note in selection_notes if "LLM" in note]
        if llm_selection_notes:
            audit_records[-1] = audit_records[-1].model_copy(
                update={"notes": [*audit_records[-1].notes, *llm_selection_notes]}
            )

    modules, module_reasons, module_notes = _build_modules(drafts)
    contracts_by_instance = {
        module.instance_id: contract_cache[module.asset_id]
        for module in modules
        if module.asset_id in contract_cache
    }
    # 补充通过其他路径选入但尚未构建契约的资产。
    for module in modules:
        if module.instance_id not in contracts_by_instance:
            asset = library.get_asset(module.asset_id)
            contract = build_asset_contract(asset)
            contract_cache[asset.asset_id] = contract
            contracts_by_instance[module.instance_id] = contract

    chain_instance_ids = [module.instance_id for module in modules if module.role == "power_stage"]
    bindings, links, network_mappings, power_tree, signal_tree, link_checks, link_notes = (
        _build_connectivity(
            modules=modules,
            contracts_by_instance=contracts_by_instance,
            requirement=requirement,
            chain_instance_ids=chain_instance_ids,
            llm_links=llm_links,
            prompt=prompt,
        )
    )
    if audit_records and llm_links:
        llm_link_notes = [note for note in link_notes if "LLM" in note]
        if llm_link_notes:
            audit_records[-1] = audit_records[-1].model_copy(
                update={"notes": [*audit_records[-1].notes, *llm_link_notes]}
            )

    # 组合 UID 与位号冲突处理。
    uid_mappings, uid_conflicts, designator_conflicts = _build_uid_map(modules)

    # Pair 兼容性报告：按实例对聚合连接检查。
    checks_by_pair: dict[tuple[str, str], list[CompatibilityCheck]] = {}
    for link in links:
        if not link.source_instance or not link.target_instance:
            continue
        pair = tuple(sorted((link.source_instance, link.target_instance)))
        checks_by_pair.setdefault((pair[0], pair[1]), []).extend(link.checks)
    pair_reports: list[ModuleCompatibilityReport] = []
    for (instance_a, instance_b), pair_checks in sorted(checks_by_pair.items()):
        pair_reports.append(
            build_pair_report(
                instance_a=instance_a,
                instance_b=instance_b,
                contract_a=contracts_by_instance[instance_a],
                contract_b=contracts_by_instance[instance_b],
                checks=pair_checks,
            )
        )

    system_checks = evaluate_system_checks(
        modules=modules,
        contracts_by_instance=contracts_by_instance,
        links=links,
        bindings=bindings,
        uid_conflicts=uid_conflicts,
        requirement=requirement,
        network_mappings=network_mappings,
    )
    overall_verdict = combine_verdicts(pair_reports, system_checks)
    all_checks_by_id: dict[str, CompatibilityCheck] = {}
    for check in [*system_checks, *[check for report in pair_reports for check in report.checks]]:
        all_checks_by_id[check.check_id] = check

    # 组合范围 DesignPlan：只暴露已选资产，复用第一阶段确定性规划器。
    selected_assets_by_id = {
        module.asset_id: library.get_asset(module.asset_id) for module in modules
    }
    scoped_library = _ScopedLibrary(
        list(selected_assets_by_id.values()),
        root=library.root,
    )
    scoped_requirement = requirement.model_copy(deep=True)
    scoped_requirement_changed = False
    scoped_items: list[RequirementItem] = []

    def derived_power_items(item_description: str) -> list[RequirementItem]:
        voltages: list[float] = []
        for module in modules:
            if item_description not in module.requirements_covered:
                continue
            if module.category is not AssetCategory.POWER:
                continue
            contract = contracts_by_instance[module.instance_id]
            for port in contract.ports:
                if port.role is not ContractPortRole.POWER_OUTPUT:
                    continue
                if port.voltage_range.status is not ParameterStatus.KNOWN:
                    continue
                value = port.voltage_range.nominal_value
                if value is None and port.voltage_range.min_value is not None:
                    if port.voltage_range.min_value == port.voltage_range.max_value:
                        value = port.voltage_range.min_value
                if value is not None and all(
                    abs(value - existing) > 0.005 for existing in voltages
                ):
                    voltages.append(value)
        result: list[RequirementItem] = []
        for value in sorted(voltages):
            label = f"{value:g}"
            result.append(
                RequirementItem(
                    category=AssetCategory.POWER,
                    quantity=1,
                    description=f"{label}V 电源轨（组合链派生）",
                    required=True,
                    key_params={"output_voltage_v": label},
                    confidence=0.7,
                )
            )
        return result

    derived_power_used = False
    for req_item in scoped_requirement.requirements:
        if req_item.category is AssetCategory.POWER and not req_item.key_params.get(
            "output_voltage_v"
        ):
            derived = derived_power_items(req_item.description)
            if derived:
                scoped_items.extend(derived)
                scoped_requirement_changed = True
                derived_power_used = True
                continue
        if req_item.category is AssetCategory.POWER and "input_voltage_v" in req_item.key_params:
            params = {
                key: value for key, value in req_item.key_params.items() if key != "input_voltage_v"
            }
            scoped_items.append(req_item.model_copy(update={"key_params": params}))
            scoped_requirement_changed = True
        else:
            scoped_items.append(req_item)
    scoped_electrical = dict(scoped_requirement.electrical_params)
    if "supply_voltage_v" in scoped_electrical:
        scoped_electrical.pop("supply_voltage_v")
        scoped_requirement_changed = True
    if scoped_requirement_changed:
        scoped_requirement = scoped_requirement.model_copy(
            update={
                "requirements": scoped_items,
                "electrical_params": scoped_electrical,
            }
        )
        module_notes.append(
            "组合范围 DesignPlan 使用去除电源单级输入直连检查的需求副本；"
            "实际输入级由 CompositionPlan 电源树与确定性兼容性引擎验证"
        )
        if derived_power_used:
            module_notes.append(
                "组合范围 DesignPlan 的电源条目由 CompositionPlan 所选电源链输出电压派生；"
                "原始需求仍完整保留在 CompositionPlan.requirement"
            )
    scoped_plan: DesignPlan = build_design_plan(
        scoped_requirement,
        cast(AssetLibrary, scoped_library),
    )
    if {selection.asset_id for selection in scoped_plan.selected_assets} != set(
        selected_assets_by_id
    ):
        module_notes.append(
            "组合范围 DesignPlan 的资产集合与组合规划选择不完全一致；"
            "以 CompositionPlan.modules 与契约兼容性结果为准"
        )

    # 风险、修改项与验收要求。
    modifications: list[ModificationItem] = list(scoped_plan.modifications_required)
    seen_mod: set[tuple[str, str, str]] = set()
    for modification in modifications:
        seen_mod.add((modification.target, modification.description, modification.reason))
    for module in modules:
        if _quality_level_rank(module.quality_level) < _quality_level_rank(
            QualityLevel.ELECTRICALLY_VERIFIED
        ):
            key = (
                module.instance_id,
                "人工审核并补充电气/板级验证证据",
                f"资产质量等级 {module.quality_level.value}，未达到电气验证等级",
            )
            if key not in seen_mod:
                seen_mod.add(key)
                modifications.append(
                    ModificationItem(
                        target=module.instance_id,
                        description=key[1],
                        reason=key[2],
                        action="REVIEW",
                        severity="HIGH",
                    )
                )
        for note in module.required_modifications:
            key = (module.instance_id, note, "组合/多实例复用规划")
            if key not in seen_mod:
                seen_mod.add(key)
                modifications.append(
                    ModificationItem(
                        target=module.instance_id,
                        description=note,
                        reason="历史资产复用、多实例隔离或组合接口需要在目标工程复核",
                        action="VERIFY",
                        severity="HIGH",
                    )
                )
    for link in links:
        if link.verdict is CompatibilityVerdict.COMPATIBLE:
            continue
        key = (
            f"{link.source_instance or 'EXTERNAL'}.{link.source_port or '?'} -> "
            f"{link.target_instance or 'EXTERNAL'}.{link.target_port or '?'}",
            f"网络 {link.target_net_name} 连接裁决为 {link.verdict.value}",
            "组合接口存在未关闭的兼容性检查项",
        )
        if key not in seen_mod:
            seen_mod.add(key)
            modifications.append(
                ModificationItem(
                    target=key[0],
                    description=key[1],
                    reason=key[2],
                    action="VERIFY"
                    if link.verdict is not CompatibilityVerdict.INCOMPATIBLE
                    else "REDESIGN",
                    severity="HIGH"
                    if link.verdict is CompatibilityVerdict.INCOMPATIBLE
                    else "MEDIUM",
                )
            )
    for binding in bindings:
        if binding.disposition is CompositionDisposition.UNRESOLVED:
            key = (
                _port_ref(binding.instance_id, binding.port_name),
                "端口未形成可验证的目标网络映射",
                "缺少电压/方向/协议证据或唯一电源源",
            )
            if key not in seen_mod:
                seen_mod.add(key)
                modifications.append(
                    ModificationItem(
                        target=key[0],
                        description=key[1],
                        reason=key[2],
                        action="VERIFY",
                        severity="MEDIUM",
                    )
                )

    redesign_items = list(gaps)
    for plan_gap in scoped_plan.redesign_items:
        if not any(
            gap.category is plan_gap.category and gap.description == plan_gap.description
            for gap in redesign_items
        ):
            redesign_items.append(plan_gap)

    risks: list[str] = []
    for gap in redesign_items:
        risks.append(f"历史资产无法覆盖「{gap.description}」：{gap.reason}")
    for module in modules:
        if module.quality_level.value in ("UNVERIFIED", "PARSED"):
            risks.append(
                f"{module.instance_id}（{module.asset_name}）质量等级 {module.quality_level.value}，"
                "未经人工审核/电气验证"
            )
        contract = contracts_by_instance[module.instance_id]
        risks.extend(contract.known_issues[:5])
    for link in links:
        if link.verdict is not CompatibilityVerdict.COMPATIBLE:
            risks.append(f"连接 {link.target_net_name} 裁决 {link.verdict.value}：{link.basis}")
    for report in pair_reports:
        if report.overall_verdict is CompatibilityVerdict.INCOMPATIBLE:
            risks.append(
                f"模块对 {report.instance_a}/{report.instance_b} 存在阻断性不兼容：{report.summary}"
            )
    risks.extend(link_notes)
    risks.extend(module_notes)
    risks.extend(scoped_plan.unresolved_risks[:5])
    if audit_records:
        risks.extend(f"LLM 审计：{note}" for record in audit_records for note in record.notes[:3])
    if not any(record.accepted for record in audit_records):
        risks.append("本轮未获得可采纳的 LLM 组合建议；结果完全来自确定性子系统")

    unknown_information = list(requirement.unknowns)
    for module in modules:
        contract = contracts_by_instance[module.instance_id]
        if contract.unknown_fields:
            unknown_information.append(
                f"{module.instance_id} 存在 {len(contract.unknown_fields)} 个 UNKNOWN/PARTIAL 契约字段"
            )
    unknown_information.extend(
        [
            "历史资产均未达到 REVIEWED 及以上等级；组合方案的电气结论不能作为生产签核",
            "目标工程板框、安装孔、限高、连接器位置与器件碰撞尚未建立",
            "系统电源预算、上电时序、热设计、保护阈值与 EMC 尚未复算",
            "目标引脚分配、复用功能与网络—引脚冲突尚未建立",
        ]
    )

    acceptance_criteria = [
        "所有模块必须可追溯到来源工程、源文件 SHA-256、成员 UID、资产版本与接口契约",
        "跨工程组合至少引用两个独立来源工程；重复 UID 必须按实例作用域处理并留痕",
        "所有外部端口必须有证据支持的接口映射；UNKNOWN 参数不得自动转换为 COMPATIBLE",
        "目标工程若执行，必须在独立副本中经 SafeExecutor 与真实人工审批令牌执行",
        "保存、关闭、独立重开后必须验证器件身份、全部焊盘网络、共享/私有网络隔离与 PCB 位姿",
        "任何 INCOMPATIBLE/NEEDS_REVIEW/UNKNOWN 项未关闭前不得进入真实 EDA 写入",
    ]
    for gap in redesign_items:
        acceptance_criteria.append(f"补齐未覆盖功能：{gap.description}")

    execution_preconditions = [
        "工程师逐项审核资产契约、成员边界、外部端口与质量等级；当前没有任何资产自动升级为 REVIEWED",
        "人工确认 CompositionPlan 与组合接口映射；真实 EDA 写入前生成绑定哈希的 CBB 实例化计划",
        "获得真实人工审批令牌；AI/Agent 不得代批",
        "目标工程使用独立副本或新建接收工程；历史源工程只读且源 SHA-256 前后一致",
        "所有阻断性兼容性问题关闭；UNKNOWN/NEEDS_REVIEW 项有书面处理结论",
        "真实执行后独立重开，验证模块身份、网络、内部私有网隔离与 PCB 相对位姿",
    ]

    not_implemented = [
        NotImplementedItem(
            item="真实 EDA 目标工程创建与 CBB 模块实例化",
            reason=(
                "当前未获得目标工程与真实人工审批令牌；本轮只完成离线规划、确定性兼容性、"
                "合同与待审批执行规格。禁止在未获确认时写入真实 EDA"
            ),
            required_interface="SafeExecutor CBB 执行器 + 真实人工审批 + 独立新接收工程",
            status="BLOCKED_AWAITING_HUMAN_APPROVAL",
        ),
        NotImplementedItem(
            item="真实目标板框内布局、碰撞与丝印验证",
            reason="历史 Placement 仅提供相对位姿；目标板框与封装 bbox 未建立",
            required_interface="目标板框几何、pcb_organizer 硬约束与 SafeExecutor PCB 写回",
            status="NOT_IMPLEMENTED",
        ),
        NotImplementedItem(
            item="真实保存、关闭、独立重开与 GraphDiff 验收",
            reason="离线 CBB 提取与 manifest 复核不等同于 EDA 客户端重开验收",
            required_interface="SafeExecutor 独立重开、GraphDiff/等价验证与回执",
            status="NOT_IMPLEMENTED",
        ),
        NotImplementedItem(
            item="通用 Routed Asset 局部走线复用",
            reason="本轮明确不实现通用 Routed Asset",
            required_interface="受限局部走线恢复、逐图元几何/网络验证与 DRC 读回",
            status="NOT_IMPLEMENTED",
        ),
    ]

    execution_spec = _build_execution_spec(
        composition_id=_composition_id(requirement, library),
        modules=modules,
        contracts_by_instance=contracts_by_instance,
        bindings=bindings,
    )

    source_projects = _source_project_refs(modules)
    versions: dict[str, set[str]] = {}
    for source in source_projects:
        versions.setdefault(source.project_name, set()).add(source.source_sha256)
    for project_name, shas in versions.items():
        if len(shas) > 1:
            risks.append(
                f"来源工程 {project_name} 在组合中混用了 {len(shas)} 个版本：{sorted(shas)}"
            )
    unique_projects = {source.project_id for source in source_projects}

    notes = [
        "本计划为跨工程组合规划，状态 AWAITING_USER_CONFIRMATION；未执行真实 EDA 写入",
        "历史资产质量等级未被自动提升；所有 PARSED/UNVERIFIED 仍保持原等级",
        "接口映射、电源链与网络连接均为提案；必须在目标工程经人工确认与重开验证",
        "shared_nets 字段用于 SafeExecutor CBB 计划共享网络白名单；包含电源/地及确实有意共享的信号",
    ]
    notes.extend(link_notes[:10])
    notes.extend(module_notes[:10])
    notes.extend(scoped_plan.notes[:5])
    if preferred_ids:
        notes.append(
            "操作者显式首选资产："
            + "、".join(sorted(preferred_ids))
            + "；仍完整执行兼容性、质量与未知证据门禁"
        )
    if not audit_records:
        notes.append("本轮未启用 LLM；组合建议来自确定性契约与资产库检索")
    elif not any(record.accepted for record in audit_records):
        notes.append("LLM 未提供可用组合建议或已被确定性门禁拒绝，结果回退为确定性路径")

    composition_id = _composition_id(requirement, library)
    composition_draft = CompositionPlan(
        composition_id=composition_id,
        status=PlanStatus.AWAITING_USER_CONFIRMATION,
        requirement=requirement,
        design_plan=scoped_plan,
        comparisons=comparisons,
        modules=modules,
        source_projects=source_projects,
        cross_project=len(unique_projects) >= 2,
        cross_project_source_count=len(unique_projects),
        contracts=[
            contract_cache[asset_id]
            for asset_id in sorted(selected_assets_by_id)
            if asset_id in contract_cache
        ],
        interface_bindings=bindings,
        port_links=links,
        network_mappings=network_mappings,
        power_tree=power_tree,
        signal_tree=signal_tree,
        compatibility_reports=pair_reports,
        compatibility_checks=sorted(
            all_checks_by_id.values(), key=lambda check: (check.rule_id, check.check_id)
        ),
        overall_verdict=overall_verdict,
        uid_mappings=uid_mappings,
        uid_conflicts=uid_conflicts,
        designator_conflicts=designator_conflicts,
        modifications_required=modifications,
        redesign_items=redesign_items,
        unresolved_risks=sorted(dict.fromkeys(risks)),
        unknown_information=sorted(dict.fromkeys(unknown_information)),
        acceptance_criteria=sorted(dict.fromkeys(acceptance_criteria)),
        execution_preconditions=execution_preconditions,
        not_implemented=not_implemented,
        execution_spec=execution_spec,
        llm_audit=audit_records,
        library_digest=library.manifest_digest(),
        power_chain_instance_ids=chain_instance_ids,
        notes=sorted(dict.fromkeys(notes)),
    )
    digest = canonical_digest(
        composition_draft.model_copy(update={"plan_digest": "pending"}),
        exclude_fields=DEFAULT_HASH_EXCLUDED_FIELDS | {"created_at", "plan_digest"},
    )
    return composition_draft.model_copy(update={"plan_digest": digest})


def plan_composition(
    text: str,
    library: AssetLibrary,
    *,
    use_llm: bool = False,
    llm_provider: LLMProvider | None = None,
    preferred_asset_ids: list[str] | None = None,
) -> CompositionPlan:
    """便捷入口：确定性解析需求，再执行跨工程组合规划。"""
    requirement, _audits = parse_requirement(text)
    provider = llm_provider
    if provider is None and use_llm:
        provider = provider_from_env()
    return build_composition_plan(
        requirement,
        library,
        llm_provider=provider,
        llm_requested=use_llm,
        preferred_asset_ids=preferred_asset_ids,
    )


def render_composition_markdown(plan: CompositionPlan) -> str:
    """生成可人工审查的跨工程组合方案 Markdown。"""
    lines: list[str] = []
    lines.append("# 跨工程电路组合方案（待人工确认）")
    lines.append("")
    lines.append(f"- 组合方案 ID：`{plan.composition_id}`")
    lines.append(f"- 状态：`{plan.status.value}`")
    lines.append(f"- 总体兼容性：`{plan.overall_verdict.value}`")
    lines.append(f"- 跨工程来源数：**{plan.cross_project_source_count}**")
    lines.append(f"- 目标板：{plan.requirement.target_board_name or '未命名'}")
    lines.append(f"- 原始需求：{plan.requirement.raw_text}")
    lines.append("")
    lines.append("## 1. 来源工程")
    for source in plan.source_projects:
        lines.append(
            f"- {source.project_name}（`{source.project_id}`，SHA-256 `{source.source_sha256[:12]}…`，"
            f"{source.count} 个实例）：{', '.join(source.asset_ids)}"
        )
    lines.append("")
    lines.append("## 2. 选用历史模块")
    for module in plan.modules:
        lines.append(
            f"- **{module.instance_id}**：{module.asset_name}（`{module.asset_id}`，"
            f"{module.category.value}/{module.role}），来源 {module.source_project_name}，"
            f"质量 {module.quality_level.value}/{module.validation_status.value}，"
            f"成员 UID {', '.join(module.member_uids)}"
        )
        for reason in module.reasons[:2]:
            lines.append(f"  - {reason}")
    lines.append("")
    lines.append("## 3. 目标网络与端口连接")
    for mapping in plan.network_mappings:
        if mapping.role == "GROUND":
            continue
        lines.append(
            f"- `{mapping.target_net_name}`（{mapping.role}，{mapping.status.value}）："
            f"{', '.join(mapping.port_refs[:12])}"
        )
    lines.append("")
    lines.append("## 4. 电源树")
    for relation in plan.power_tree:
        lines.append(
            f"- [{relation.status}] {relation.description}（目标网络 `{relation.target}`）"
        )
    lines.append("")
    lines.append("## 5. 接口处置")
    counts: dict[str, int] = {}
    for binding in plan.interface_bindings:
        counts[binding.disposition.value] = counts.get(binding.disposition.value, 0) + 1
    for key, value in sorted(counts.items()):
        lines.append(f"- {key}: {value}")
    unresolved = [
        binding for binding in plan.interface_bindings if binding.disposition.value == "UNRESOLVED"
    ]
    if unresolved:
        lines.append("- 未解决端口：")
        for binding in unresolved[:30]:
            lines.append(
                f"  - {binding.instance_id}.{binding.port_name}（{binding.port_role}）："
                + "；".join(binding.notes[:2])
            )
    lines.append("")
    lines.append("## 6. 确定性兼容性")
    by_verdict = summarize_verdict(plan.compatibility_checks)
    lines.append(f"- 检查统计：{by_verdict}")
    lines.append(f"- 模块 Pair 报告 {len(plan.compatibility_reports)} 份")
    for report in plan.compatibility_reports:
        lines.append(
            f"  - {report.instance_a}/{report.instance_b}：{report.overall_verdict.value}，"
            f"{report.summary}"
        )
    blocking = [
        check
        for check in plan.compatibility_checks
        if check.verdict is CompatibilityVerdict.INCOMPATIBLE
    ]
    if blocking:
        lines.append("- 阻断性检查：")
        for check in blocking[:20]:
            lines.append(f"  - [{check.rule_id}] {check.kind}：{check.detail}")
    lines.append("")
    lines.append("## 7. UID/位号冲突处理")
    lines.append(f"- UID 重名冲突组：{len(plan.uid_conflicts)}，全部按实例作用域隔离")
    lines.append(f"- 位号冲突组：{len(plan.designator_conflicts)}，由 CBB 实例化重命名")
    lines.append("")
    lines.append("## 8. 必须修改 / 缺口 / 风险")
    for modification in plan.modifications_required[:25]:
        lines.append(
            f"- 修改：{modification.target}：{modification.description}（{modification.reason}）"
        )
    for gap in plan.redesign_items:
        lines.append(f"- 缺口：{gap.category.value} {gap.description}：{gap.reason}")
    for risk in plan.unresolved_risks[:25]:
        lines.append(f"- 风险：{risk}")
    lines.append("")
    lines.append("## 9. 执行规格（待人工审批，未执行）")
    if plan.execution_spec is not None:
        lines.append(f"- 执行规格 ID：`{plan.execution_spec.execution_plan_id}`")
        lines.append(f"- 状态：`{plan.execution_spec.status}`")
        lines.append(f"- CBB 实例数：{len(plan.execution_spec.cbb_instances)}")
        for spec in plan.execution_spec.cbb_instances:
            lines.append(
                f"  - {spec.instance_id} -> `{spec.cbb_name}`，"
                f"共享网络 {spec.shared_nets}，重命名 {spec.net_renames}"
            )
    for missing in plan.not_implemented:
        lines.append(f"- 未实现/阻塞：**{missing.item}**（{missing.status}）：{missing.reason}")
    lines.append("")
    lines.append("## 10. 执行前置条件")
    for condition in plan.execution_preconditions:
        lines.append(f"- {condition}")
    if plan.llm_audit:
        lines.append("")
        lines.append("## 11. LLM 审计")
        for record in plan.llm_audit:
            lines.append(
                f"- {record.purpose}：provider={record.provider} model={record.model} "
                f"accepted={record.accepted} fallback={record.fallback}"
            )
            for note in record.notes[:5]:
                lines.append(f"  - {note}")
    return "\n".join(lines) + "\n"
