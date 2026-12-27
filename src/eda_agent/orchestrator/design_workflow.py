"""统一设计工作流：需求 → 历史资产 → 兼容性 → 组合 → 质量门禁 → 初始布局 → 待审批计划。

本模块只编排现有确定性入口：

- ``historical_assets.composition.plan_composition`` 负责需求解析、历史资产检索、
  接口契约兼容性、跨工程组合与组合执行规格；
- ``historical_assets.initial_layout.build_initial_layout`` 只读派生离线 PCB 初始布局；
- ``pcb_organizer.layout_service.plan_layout`` 负责确定性布局搜索与布局质量评价。

它不调用真实 EDA 写入接口、不签发审批、不生成 PCB 的 ``TypedOperation``，也不把
“既有缺陷不恶化”混称为“整板质量通过”。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eda_agent.historical_assets.completeness import (
    FunctionCompletenessReport,
    audit_asset_function_completeness,
    summarize_function_completeness,
)
from eda_agent.historical_assets.composition import plan_composition
from eda_agent.historical_assets.composition_models import CompositionPlan
from eda_agent.historical_assets.initial_layout import (
    InitialLayoutResult,
    build_initial_layout,
)
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.historical_assets.llm import LLMProvider
from eda_agent.historical_assets.quality_gate import AssetReuseQualityReport
from eda_agent.pcb_organizer import parse_layout_request, plan_layout
from eda_agent.pcb_organizer.layout_service import LayoutPlanOutcome

_PENDING = "AWAITING_HUMAN_APPROVAL"
_BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class LoadedQualityReport:
    """单份历史资产复用质量报告及其来源摘要。"""

    report: AssetReuseQualityReport
    source_file: str
    source_sha256: str


@dataclass(frozen=True, slots=True)
class DesignWorkflowResult:
    """统一设计工作流的完整、可审计结果。"""

    workflow_id: str
    requirement: str
    composition_plan: CompositionPlan
    initial_layout: InitialLayoutResult | None
    layout_outcome: LayoutPlanOutcome | None
    quality_gate: dict[str, Any]
    pending_approval_plan: dict[str, Any]
    quality_report_files: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]
    function_completeness: tuple[FunctionCompletenessReport, ...] = ()

    def summary(self) -> dict[str, Any]:
        """返回适合 CLI / Agent 阅读的紧凑摘要。"""
        plan = self.composition_plan
        layout = self.layout_outcome.summary() if self.layout_outcome is not None else None
        completeness = summarize_function_completeness(self.function_completeness)
        initial_layout: dict[str, Any] | None = None
        if self.initial_layout is not None:
            initial_layout = {
                "derived_planning_board": True,
                "project_name": self.initial_layout.bundle.graph.project.project_name,
                "project_uuid": self.initial_layout.bundle.graph.project.project_uuid,
                "graph_digest": self.initial_layout.bundle.graph.graph_digest,
                "partition_digest": self.initial_layout.bundle.partition.partition_digest
                if self.initial_layout.bundle.partition is not None
                else None,
                "component_count": len(self.initial_layout.bundle.graph.components),
                "pad_count": len(self.initial_layout.bundle.graph.pads),
                "net_count": len(self.initial_layout.bundle.graph.nets),
                "module_count": len(self.initial_layout.bundle.partition.modules)
                if self.initial_layout.bundle.partition is not None
                else 0,
                "capture_scope": self.initial_layout.bundle.graph.provenance.capture_scope,
                "source_project_count": len(
                    {proof["source_project"] for proof in self.initial_layout.source_proofs}
                ),
                "source_archives_verified": True,
                "notes": list(self.initial_layout.notes),
            }
        return {
            "workflow_id": self.workflow_id,
            "requirement": self.requirement,
            "stages": self._stages(),
            "requirement_understanding": {
                "raw_text": plan.requirement.raw_text,
                "target_board_name": plan.requirement.target_board_name,
                "electrical_params": dict(plan.requirement.electrical_params),
                "requirements": [
                    {
                        "description": item.description,
                        "category": item.category.value,
                        "quantity": item.quantity,
                        "key_params": dict(item.key_params),
                    }
                    for item in plan.requirement.requirements
                ],
            },
            "composition": {
                "composition_id": plan.composition_id,
                "status": plan.status.value,
                "overall_verdict": plan.overall_verdict.value,
                "cross_project": plan.cross_project,
                "cross_project_source_count": plan.cross_project_source_count,
                "module_count": len(plan.modules),
                "modules": [
                    {
                        "instance_id": module.instance_id,
                        "asset_id": module.asset_id,
                        "asset_name": module.asset_name,
                        "source_project_name": module.source_project_name,
                        "quality_level": module.quality_level.value,
                        "validation_status": module.validation_status.value,
                        "member_designators": list(module.member_designators),
                    }
                    for module in plan.modules
                ],
                "source_projects": [
                    {
                        "project_name": source.project_name,
                        "project_id": source.project_id,
                        "count": source.count,
                    }
                    for source in plan.source_projects
                ],
                "comparison_count": len(plan.comparisons),
                "compatibility_check_count": len(plan.compatibility_checks),
                "execution_spec_status": (
                    plan.execution_spec.status if plan.execution_spec is not None else None
                ),
                "plan_digest": plan.plan_digest,
            },
            "quality_gate": self.quality_gate,
            "initial_layout": initial_layout,
            "layout": None
            if layout is None
            else {
                "plan_status": layout["plan_status"],
                "geometry_status": layout["geometry_status"],
                "blockers": layout["blockers"],
                "trials": layout["trials"],
                "accepted_steps": layout["accepted_steps"],
                "moved": layout["moved"],
                "before": layout["before"],
                "after": layout["after"],
                "before_quality": layout["before_quality"],
                "after_quality": layout["after_quality"],
                "quality_new_defects": layout["quality_new_defects"],
                "quality_resolved_defects": layout["quality_resolved_defects"],
                "preexisting_issue_count": layout["preexisting_issue_count"],
                "quality_acceptance": layout["quality_acceptance"],
                "read_only": True,
                "writes_performed": 0,
            },
            "pending_approval_plan": {
                "schema_version": self.pending_approval_plan.get("schema_version"),
                "status": self.pending_approval_plan.get("status"),
                "approval_issued": self.pending_approval_plan.get("approval_issued"),
                "real_eda_write_allowed": self.pending_approval_plan.get("real_eda_write_allowed"),
                "writes_performed": self.pending_approval_plan.get("writes_performed"),
                "blocking_issues": self.pending_approval_plan.get("blocking_issues"),
                "required_human_actions": self.pending_approval_plan.get("required_human_actions"),
                "execution_spec_status": (
                    self.pending_approval_plan.get("execution_spec", {}).get("status")
                    if isinstance(self.pending_approval_plan.get("execution_spec"), dict)
                    else None
                ),
                "function_completeness_status": completeness["status"],
                "complete_circuit_candidate": completeness["complete"],
            },
            "quality_report_files": list(self.quality_report_files),
            "function_completeness": completeness,
            "llm": {
                "requested": bool(plan.llm_audit),
                "mode": _llm_mode(plan),
                "usage": summarize_plan_llm_usage(plan),
                "records": [
                    {
                        "provider": record.provider,
                        "model": record.model,
                        "purpose": record.purpose,
                        "accepted": record.accepted,
                        "fallback": record.fallback,
                        "notes": list(record.notes),
                        "latency_ms": record.latency_ms,
                        "usage": (
                            record.usage.model_dump(mode="json")
                            if record.usage is not None
                            else None
                        ),
                    }
                    for record in plan.llm_audit
                ],
            },
            "read_only": True,
            "writes_performed": 0,
            "real_eda_write_attempted": False,
            "notes": list(self.notes),
        }

    def _stages(self) -> list[dict[str, Any]]:
        gate = self.quality_gate
        return [
            {
                "name": "REQUIREMENT_UNDERSTANDING",
                "status": "COMPLETED",
                "detail": f"解析需求条目 {len(self.composition_plan.requirement.requirements)} 项",
            },
            {
                "name": "HISTORICAL_ASSET_RETRIEVAL",
                "status": "COMPLETED",
                "detail": (
                    f"比较候选记录 {len(self.composition_plan.comparisons)} 条，"
                    f"覆盖来源工程 {self.composition_plan.cross_project_source_count} 个"
                ),
            },
            {
                "name": "COMPATIBILITY_CHECK",
                "status": "COMPLETED",
                "detail": (
                    f"兼容性检查 {len(self.composition_plan.compatibility_checks)} 项，"
                    f"总体裁决 {self.composition_plan.overall_verdict.value}"
                ),
            },
            {
                "name": "CROSS_PROJECT_COMPOSITION",
                "status": "COMPLETED",
                "detail": (
                    f"选用历史模块 {len(self.composition_plan.modules)} 个，"
                    f"组合状态 {self.composition_plan.status.value}"
                ),
            },
            {
                "name": "QUALITY_GATE",
                "status": str(gate["status"]),
                "detail": (
                    f"资产复用={gate['asset_reuse']['status']}；"
                    f"功能完整性={gate['function_completeness']['status']}；"
                    f"整板质量={'通过' if gate['whole_board_quality_passed'] else '未通过'}；"
                    f"既有缺陷回归={gate['layout_regression']['status']}"
                ),
            },
            {
                "name": "PCB_INITIAL_LAYOUT",
                "status": (
                    self.layout_outcome.plan.status
                    if self.layout_outcome is not None
                    else "NOT_RUN_QUALITY_GATE_BLOCKED"
                ),
                "detail": (
                    f"派生初始布局 {len(self.initial_layout.bundle.graph.components)} 件；"
                    f"布局试算 {self.layout_outcome.plan.trials} 次"
                    if self.layout_outcome is not None and self.initial_layout is not None
                    else "质量门禁未放行，未派生初始布局，也未执行布局搜索"
                ),
            },
            {
                "name": "PENDING_APPROVAL_EXECUTION_PLAN",
                "status": str(self.pending_approval_plan["status"]),
                "detail": "待真实人工审批；未签发审批令牌，未执行真实 EDA 写入",
            },
        ]

    def to_dict(self) -> dict[str, Any]:
        """返回可完整落盘的审计文档。"""
        initial_layout: dict[str, Any] | None = None
        if self.initial_layout is not None:
            initial_layout = {
                "graph": self.initial_layout.bundle.graph.model_dump(mode="json"),
                "board": self.initial_layout.bundle.board,
                "evidence": {
                    "graph_digest": self.initial_layout.bundle.evidence.graph_digest,
                    "declared_in": "layout_evidence.json（由 layout_bundle 写出）",
                },
                "partition": (
                    self.initial_layout.bundle.partition.model_dump(mode="json")
                    if self.initial_layout.bundle.partition is not None
                    else None
                ),
                "source_proofs": list(self.initial_layout.source_proofs),
                "notes": list(self.initial_layout.notes),
            }
        return {
            "schema_version": "unified_design_workflow_v1",
            "summary": self.summary(),
            "composition_plan": self.composition_plan.model_dump(mode="json"),
            "initial_layout": initial_layout,
            "layout_plan": (
                self.layout_outcome.to_dict() if self.layout_outcome is not None else None
            ),
            "quality_gate": self.quality_gate,
            "function_completeness": [
                report.model_dump(mode="json") for report in self.function_completeness
            ],
            "pending_approval_plan": self.pending_approval_plan,
            "read_only": True,
            "writes_performed": 0,
            "real_eda_write_attempted": False,
        }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _report_files(paths: Iterable[Path]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(path.rglob("*.json")))
        else:
            raise ValueError(f"质量报告路径不存在：{path}")
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in files:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def _extract_reports(payload: Any) -> list[AssetReuseQualityReport]:
    if isinstance(payload, dict):
        if payload.get("report_schema") == "asset_reuse_quality_report_v1":
            fields = AssetReuseQualityReport.model_fields
            return [
                AssetReuseQualityReport.model_validate(
                    {key: value for key, value in payload.items() if key in fields}
                )
            ]
        if isinstance(payload.get("asset_reports"), list):
            rows: list[AssetReuseQualityReport] = []
            for item in payload["asset_reports"]:
                rows.extend(_extract_reports(item))
            return rows
        if isinstance(payload.get("report"), dict):
            return _extract_reports(payload["report"])
    if isinstance(payload, list):
        rows = []
        for item in payload:
            rows.extend(_extract_reports(item))
        return rows
    return []


def load_quality_reports(paths: Iterable[Path]) -> dict[str, LoadedQualityReport]:
    """加载单份报告或包含 ``asset_reports`` 的汇总文件；无效 JSON 显式报错。"""
    found: dict[str, LoadedQualityReport] = {}
    for path in _report_files(paths):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"无法读取质量报告 {path}：{exc}") from exc
        reports = _extract_reports(payload)
        if not reports:
            continue
        digest = _sha256(path)
        for report in reports:
            previous = found.get(report.asset_id)
            if previous is None or report.generated_at >= previous.report.generated_at:
                found[report.asset_id] = LoadedQualityReport(
                    report=report,
                    source_file=str(path),
                    source_sha256=digest,
                )
    return found


def assess_asset_quality(
    plan: CompositionPlan,
    reports: Mapping[str, LoadedQualityReport],
) -> dict[str, Any]:
    """按历史资产与质量证据逐项裁决；绝不把 UNKNOWN 或缺失证据当作通过。"""
    entries: list[dict[str, Any]] = []
    blocking: list[str] = []
    missing = False
    rejected = False
    manual_review = False
    production_ready = True
    for module in plan.modules:
        loaded = reports.get(module.asset_id)
        if loaded is None:
            missing = True
            production_ready = False
            blocking.append(f"缺少资产 {module.asset_id} 的质量复核报告")
            entries.append(
                {
                    "instance_id": module.instance_id,
                    "asset_id": module.asset_id,
                    "asset_name": module.asset_name,
                    "report_found": False,
                    "decision": "MISSING_QUALITY_EVIDENCE",
                    "production_reuse_allowed": False,
                    "quality_level_matches": False,
                    "drc_classification": "MISSING",
                }
            )
            continue
        report = loaded.report
        decision = report.decision.value
        if decision == "REJECT_REUSE":
            rejected = True
            blocking.append(f"资产 {module.asset_id} 的质量门禁裁决为 REJECT_REUSE")
        elif decision == "MANUAL_REVIEW_REQUIRED":
            manual_review = True
            blocking.append(f"资产 {module.asset_id} 必须先完成真实工程师人工复核")
        if not report.production_reuse_allowed:
            production_ready = False
        drc_checks = report.checks.get("drc")
        drc_class = (
            str(drc_checks.get("classification")) if isinstance(drc_checks, dict) else "MISSING"
        )
        quality_matches = report.quality_level_before == module.quality_level.value
        if not quality_matches:
            manual_review = True
            blocking.append(f"资产 {module.asset_id} 的质量等级较报告记录发生变化，必须重新复核")
        entries.append(
            {
                "instance_id": module.instance_id,
                "asset_id": module.asset_id,
                "asset_name": module.asset_name,
                "report_found": True,
                "decision": decision,
                "production_reuse_allowed": bool(report.production_reuse_allowed),
                "quality_level_before": report.quality_level_before,
                "quality_level_after": report.quality_level_after,
                "quality_level_matches": quality_matches,
                "validation_status": report.validation_status,
                "drc_classification": drc_class,
                "restrictions": list(report.restrictions),
                "finding_codes": [finding.code for finding in report.findings],
                "source_file": loaded.source_file,
                "source_sha256": loaded.source_sha256,
            }
        )
    if not plan.modules:
        status = "BLOCKED_NO_MODULES"
        production_ready = False
        blocking.append("组合计划没有选用任何历史模块")
    elif missing:
        status = "BLOCKED_MISSING_QUALITY_EVIDENCE"
    elif rejected:
        status = "BLOCKED_REJECT_REUSE"
    elif manual_review:
        status = "BLOCKED_HUMAN_REVIEW_REQUIRED"
    elif production_ready:
        status = "PRODUCTION_READY"
    else:
        status = "EXPERIMENTAL_ONLY"
    return {
        "status": status,
        "production_ready": production_ready,
        "blocking_issues": blocking,
        "assets": entries,
        "evidence_policy": (
            "缺失/UNKNOWN/REJECT_REUSE 不得视为通过；EXPERIMENTAL_ONLY 只允许实验性复用，"
            "不等于生产签核或电气验证"
        ),
    }


def _llm_mode(plan: CompositionPlan) -> str:
    if not plan.llm_audit:
        return "DISABLED_DETERMINISTIC"
    if any(record.accepted and not record.fallback for record in plan.llm_audit):
        return "REAL_LLM_USED_WITH_DETERMINISTIC_GATES"
    return "LLM_REQUESTED_BUT_DETERMINISTIC_FALLBACK"


def summarize_plan_llm_usage(plan: CompositionPlan) -> dict[str, Any]:
    """汇总组合计划中的 LLM 调用次数、Token、缓存与费用。

    任一计量值只要存在未报告调用，聚合结果就保持 ``None``，不把未知值压低成 0。
    """
    records = list(plan.llm_audit)
    usages = [record.usage for record in records if record.usage is not None]
    call_count = sum(usage.call_count for usage in usages)
    fields = (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
        "total_tokens",
    )
    result: dict[str, Any] = {
        "call_count": call_count,
        "records_with_usage": len(usages),
        "records_total": len(records),
    }
    for field in fields:
        values = [getattr(usage, field) for usage in usages]
        result[field] = (
            sum(value for value in values if value is not None)
            if values and all(value is not None for value in values)
            else None
        )
    costs = [usage.cost_usd for usage in usages]
    result["cost_usd"] = (
        round(sum(value for value in costs if value is not None), 8)
        if costs and all(value is not None for value in costs)
        else None
    )
    bases = sorted({usage.cost_basis for usage in usages})
    result["cost_basis"] = bases if bases else ["NO_USAGE_RECORD"]
    latencies = [record.latency_ms for record in records if record.latency_ms is not None]
    result["latency_ms_total"] = sum(latencies) if latencies else None
    return result


def _workflow_id(plan: CompositionPlan, layout: LayoutPlanOutcome | None) -> str:
    layout_parts = (
        [
            layout.plan.graph_digest,
            layout.plan.partition_digest,
            layout.plan.status,
        ]
        if layout is not None
        else ["NOT_RUN_QUALITY_GATE_BLOCKED"]
    )
    seed = "|".join(
        [
            plan.composition_id,
            plan.overall_verdict.value,
            *layout_parts,
        ]
    )
    return "workflow-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _required_human_actions(
    plan: CompositionPlan,
    quality_gate: Mapping[str, Any],
) -> list[str]:
    actions = [
        "由真实工程师复核历史资产来源、组合接口语义与全部 UNKNOWN/NEEDS_REVIEW 兼容性结论",
        "由真实工程师核对 CBB 执行规格并按既有审批门控独立签批；AI 与外部 Agent 不得代批",
        "若需执行 PCB 布局变更，必须先将候选布局另行转换为绑定计划哈希的 SafeExecutor 计划并重新审批",
        "真实写入必须在隔离副本完成，布线后执行完整原生 DRC、保存关闭独立重开验收",
    ]
    if quality_gate.get("production_ready") is not True:
        actions.append(
            "当前资产质量门禁不是生产就绪：仅可开展实验性验证，不得宣称生产复用或整板质量通过"
        )
    completeness = quality_gate.get("function_completeness") or {}
    if completeness and completeness.get("complete") is not True:
        actions.append(
            "当前历史资产功能完整性未通过（"
            + str(completeness.get("status", "UNKNOWN"))
            + "）：必须补齐或替换缺失外围并重新规划，严禁把该候选宣称为完整电路"
        )
    if plan.execution_spec is not None:
        actions.append(
            f"审批前请核对执行规格 {plan.execution_spec.execution_plan_id} 的 CBB 实例、网络重命名与共享白名单"
        )
    return actions


def _pending_approval_plan(
    workflow_id: str,
    plan: CompositionPlan,
    layout: LayoutPlanOutcome | None,
    quality_gate: Mapping[str, Any],
) -> dict[str, Any]:
    layout_candidate: dict[str, Any] | None = None
    layout_summary = layout.summary() if layout is not None else None
    blocking: list[str] = []
    if plan.overall_verdict.value == "INCOMPATIBLE":
        blocking.append("组合总体兼容性为 INCOMPATIBLE")
    if not plan.modules:
        blocking.append("组合没有可执行的模块")
    blocking.extend(str(item) for item in quality_gate["asset_reuse"]["blocking_issues"])
    if quality_gate["asset_reuse"]["status"] not in (
        "EXPERIMENTAL_ONLY",
        "PRODUCTION_READY",
    ):
        blocking.append(f"资产复用质量门禁未放行：{quality_gate['asset_reuse']['status']}")
    if layout is None or layout_summary is None:
        blocking.append("质量门禁未放行，未进入初始布局与布局搜索")
    else:
        acceptance = layout_summary["quality_acceptance"]
        if layout_summary["plan_status"] not in ("CANDIDATE_ONLY", "NO_IMPROVEMENT"):
            blocking.append(f"布局计划状态不是可评审候选：{layout_summary['plan_status']}")
        if acceptance["existing_defect_regression"]["status"] != "PASS":
            blocking.append("既有缺陷回归门禁未通过")
        if layout_summary["blockers"]:
            blocking.append(f"布局存在阻断项：{layout_summary['blockers'][0]}")
        layout_candidate = {
            "plan_status": layout_summary["plan_status"],
            "graph_digest": layout_summary["graph_digest"],
            "partition_digest": layout_summary["partition_digest"],
            "typed_operation_generated": False,
            "approval_ready": False,
            "note": (
                "本阶段只输出布局候选，尚未转换为 TypedOperation；"
                "真实 PCB 写入必须另行生成计划、预检并由真实工程师审批"
            ),
            "quality_acceptance": acceptance,
        }
    status = _PENDING if not blocking else _BLOCKED
    return {
        "schema_version": "unified_design_pending_approval_v1",
        "workflow_id": workflow_id,
        "status": status,
        "approval_issued": False,
        "human_approval_required": True,
        "real_eda_write_allowed": False,
        "writes_performed": 0,
        "composition_id": plan.composition_id,
        "composition_plan_digest": plan.plan_digest,
        "composition_status": plan.status.value,
        "execution_spec": (
            plan.execution_spec.model_dump(mode="json") if plan.execution_spec is not None else None
        ),
        "layout_candidate": layout_candidate,
        "quality_gate": {
            "overall_status": quality_gate["status"],
            "whole_board_quality_passed": quality_gate["whole_board_quality_passed"],
            "asset_reuse_status": quality_gate["asset_reuse"]["status"],
            "layout_regression_status": quality_gate["layout_regression"]["status"],
            "layout_board_physical_quality_status": quality_gate["layout_board_physical_quality"][
                "status"
            ],
        },
        "function_completeness": {
            "status": quality_gate.get("function_completeness", {}).get("status"),
            "complete": quality_gate.get("function_completeness", {}).get("complete"),
            "blocking_issues": list(
                quality_gate.get("function_completeness", {}).get("blocking_issues", [])
            ),
            "rule_scope": quality_gate.get("function_completeness", {}).get("rule_scope"),
        },
        "complete_circuit_candidate": bool(
            quality_gate.get("function_completeness", {}).get("complete")
        ),
        "blocking_issues": blocking,
        "required_human_actions": _required_human_actions(plan, quality_gate),
        "execution_preconditions": list(plan.execution_preconditions),
        "execution_status": "NOT_EXECUTED_AWAITING_HUMAN_APPROVAL"
        if status == _PENDING
        else "BLOCKED",
        "notes": [
            "本文件是待审批评审包，不是已签发的 ApprovalRecord",
            "没有真实 EDA 写入，也没有生成 PCB TypedOperation",
            "整板质量通过、既有缺陷不恶化与实验性复用是三个独立结论，不得互相替代",
        ],
    }


def _quality_gate(
    plan: CompositionPlan,
    layout: LayoutPlanOutcome | None,
    reports: Mapping[str, LoadedQualityReport],
    asset_reuse: Mapping[str, Any] | None = None,
    function_completeness: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    assessed = dict(asset_reuse) if asset_reuse is not None else assess_asset_quality(plan, reports)
    completeness = (
        dict(function_completeness)
        if function_completeness is not None
        else summarize_function_completeness(())
    )
    function_complete = completeness.get("status") == "COMPLETE_EVIDENCED"
    drc_ready = all(
        entry.get("drc_classification") == "PASSED" for entry in assessed["assets"]
    ) and bool(assessed["assets"])
    whole_board_reasons: list[str] = []
    if assessed["status"] != "PRODUCTION_READY":
        whole_board_reasons.append("历史资产复用质量门禁未达到生产就绪")
    if not function_complete:
        if completeness.get("status") == "INCOMPLETE":
            for issue in completeness.get("blocking_issues", []):
                whole_board_reasons.append(f"历史资产功能外围不完整：{issue}")
        else:
            whole_board_reasons.append(
                "历史资产未通过确定性功能完整性评估（非电源类别或缺少规则），不得视为完整电路"
            )
    if not drc_ready:
        whole_board_reasons.append("缺少目标板完整原生 DRC 0 项通过证据")
    if layout is None:
        physical = {
            "status": "NOT_RUN_QUALITY_GATE_BLOCKED",
            "passed": False,
            "after_defect_count": None,
            "preexisting_issue_count": None,
            "body_geometry_verified": None,
            "note": "质量门禁阻断，未派生初始布局，也未执行布局搜索",
        }
        regression = {
            "status": "NOT_RUN_QUALITY_GATE_BLOCKED",
            "passed": False,
            "new_defects": [],
            "resolved_defects": [],
            "objective_not_worse": None,
            "interface_not_worse": None,
            "critical_not_worse": None,
            "geometry_blockers": [],
        }
        whole_board_reasons.append("质量门禁阻断，布局物理质量未评估")
        whole_board_passed = False
        status = "BLOCKED_QUALITY_GATE"
    else:
        acceptance = layout.summary()["quality_acceptance"]
        physical = acceptance["board_physical_quality"]
        regression = acceptance["existing_defect_regression"]
        if physical["status"] != "BOARD_PHYSICAL_QUALITY_PASS":
            whole_board_reasons.append("整板布局物理质量未通过")
        whole_board_passed = (
            assessed["status"] == "PRODUCTION_READY"
            and function_complete
            and drc_ready
            and physical["status"] == "BOARD_PHYSICAL_QUALITY_PASS"
        )
        status = (
            "BOARD_QUALITY_PASS"
            if whole_board_passed
            else "NOT_PASSED_REGRESSION_ONLY"
            if regression["status"] == "PASS"
            else "BLOCKED"
        )
    return {
        "status": status,
        "whole_board_quality_passed": whole_board_passed,
        "whole_board_quality_reasons": whole_board_reasons,
        "asset_reuse": assessed,
        "function_completeness": completeness,
        "layout_board_physical_quality": physical,
        "layout_regression": regression,
        "drc_ready_for_production": drc_ready,
        "acceptance_policy": (
            "整板质量通过必须同时满足资产生产复用门禁、资产功能完整性、"
            "目标板完整原生 DRC 通过与整板布局物理质量通过；"
            "既有缺陷不恶化仅代表回归门禁，不得写成整板通过。"
        ),
    }


def run_design_workflow(
    requirement: str,
    library: AssetLibrary,
    *,
    quality_report_paths: Iterable[Path] = (),
    preferred_asset_ids: list[str] | None = None,
    use_llm: bool = False,
    llm_provider: LLMProvider | None = None,
    layout_requirement: str | None = None,
) -> DesignWorkflowResult:
    """执行统一设计工作流，返回待审批评审包；绝不执行真实写入。"""
    if not requirement.strip():
        raise ValueError("设计要求不能为空")
    composition = plan_composition(
        requirement,
        library,
        use_llm=use_llm,
        llm_provider=llm_provider,
        preferred_asset_ids=preferred_asset_ids,
    )
    loaded_reports = load_quality_reports(quality_report_paths)
    completeness_cache: dict[str, FunctionCompletenessReport] = {}
    completeness_reports: list[FunctionCompletenessReport] = []
    for module in composition.modules:
        report = completeness_cache.get(module.asset_id)
        if report is None:
            report = audit_asset_function_completeness(library.get_asset(module.asset_id))
            completeness_cache[module.asset_id] = report
        completeness_reports.append(report.model_copy(update={"instance_id": module.instance_id}))
    completeness_summary = summarize_function_completeness(completeness_reports)
    # 质量门禁位于初始布局之前；阻断时不再进入布局搜索。
    asset_reuse = assess_asset_quality(composition, loaded_reports)
    initial: InitialLayoutResult | None = None
    layout: LayoutPlanOutcome | None = None
    if asset_reuse["status"] in ("EXPERIMENTAL_ONLY", "PRODUCTION_READY"):
        initial = build_initial_layout(composition, library)
        request = parse_layout_request(layout_requirement or requirement, initial.bundle.graph)
        layout = plan_layout(
            initial.bundle.graph,
            evidence=initial.bundle.evidence,
            board=initial.bundle.board,
            request=request,
            partition=initial.bundle.partition,
        )
        quality = _quality_gate(
            composition,
            layout,
            loaded_reports,
            asset_reuse,
            completeness_summary,
        )
        initial_notes = initial.notes
    else:
        quality = _quality_gate(
            composition,
            None,
            loaded_reports,
            asset_reuse,
            completeness_summary,
        )
        initial_notes = (
            "资产复用质量门禁未放行，按链路顺序跳过初始布局与布局搜索。",
            "此次跳过不代表布局可行或不可行，只表示质量门禁尚未形成可规划前置条件。",
        )
    workflow_id = _workflow_id(composition, layout)
    pending = _pending_approval_plan(workflow_id, composition, layout, quality)
    quality_files = sorted(
        {(item.source_file, item.source_sha256) for item in loaded_reports.values()}
    )
    notes = (
        *initial_notes,
        f"功能完整性：{completeness_summary['status']}；"
        + (
            "所选资产具备确定性外围完整性证据。"
            if completeness_summary["complete"]
            else "不得将所选资产表述为完整电路，需补齐或替换缺失外围。"
        ),
        f"LLM 模式：{_llm_mode(composition)}；需求解析与全部门禁保持确定性。",
        "整板质量通过、既有缺陷不恶化与实验性复用分别判定，未混用。",
        "本工作流没有真实 EDA 写入、没有签发审批，也没有生成 PCB TypedOperation。",
    )
    return DesignWorkflowResult(
        workflow_id=workflow_id,
        requirement=requirement,
        composition_plan=composition,
        initial_layout=initial,
        layout_outcome=layout,
        quality_gate=quality,
        pending_approval_plan=pending,
        quality_report_files=tuple(
            {"path": path, "sha256": digest} for path, digest in quality_files
        ),
        notes=notes,
        function_completeness=tuple(completeness_reports),
    )


def render_design_workflow_markdown(result: DesignWorkflowResult) -> str:
    """生成适合人工评审的精简 Markdown 摘要。"""
    summary = result.summary()
    composition = summary["composition"]
    quality = summary["quality_gate"]
    layout = summary["layout"]
    pending = summary["pending_approval_plan"]
    lines = [
        "# 统一设计工作流报告",
        "",
        f"- 工作流：`{result.workflow_id}`",
        f"- 要求：{result.requirement}",
        f"- 最终状态：`{pending['status']}`",
        "- 真实 EDA 写入：0；审批签发：否",
        "",
        "## 1. 七阶段链路",
        "",
        "| 阶段 | 状态 | 摘要 |",
        "|---|---|---|",
    ]
    for stage in summary["stages"]:
        lines.append(f"| `{stage['name']}` | `{stage['status']}` | {stage['detail']} |")
    lines.extend(
        [
            "",
            "## 2. 跨工程组合",
            "",
            f"- CompositionPlan：`{composition['composition_id']}`（{composition['status']}）",
            f"- 总体兼容性：`{composition['overall_verdict']}`",
            f"- 来源工程数：{composition['cross_project_source_count']}",
            f"- 历史模块数：{composition['module_count']}",
            "",
            "| 实例 | 资产 | 来源工程 | 质量等级 |",
            "|---|---|---|---|",
        ]
    )
    for module in composition["modules"]:
        lines.append(
            f"| `{module['instance_id']}` | {module['asset_name']} | "
            f"{module['source_project_name']} | `{module['quality_level']}` |"
        )
    lines.extend(
        [
            "",
            "## 3. 质量门禁（严格分栏）",
            "",
            f"- 资产复用门禁：`{quality['asset_reuse']['status']}`",
            f"- 功能完整性：`{quality['function_completeness']['status']}`"
            f"（complete={quality['function_completeness']['complete']}）",
            f"- 整板质量通过：**{'是' if quality['whole_board_quality_passed'] else '否'}**",
            f"- 既有缺陷回归：`{quality['layout_regression']['status']}`",
            f"- 布局物理质量：`{quality['layout_board_physical_quality']['status']}`",
        ]
    )
    for issue in quality["function_completeness"]["blocking_issues"]:
        lines.append(f"- 功能完整性阻断：{issue}")
    if quality["function_completeness"]["status"] == "NOT_EVALUATED":
        lines.append("- 功能完整性说明：当前所选资产未被确定性完整性规则认证，不得视为完整电路。")
    for reason in quality["whole_board_quality_reasons"]:
        lines.append(f"- 整板未通过原因：{reason}")
    if summary["initial_layout"] is None or layout is None:
        lines.extend(
            [
                "",
                "## 4. 初始布局与布局优化",
                "",
                "- 资产复用质量门禁未放行，按链路顺序跳过初始布局与布局搜索；"
                "不能据此判定布局可行或不可行。",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "## 4. 初始布局与布局优化",
                "",
                f"- 派生规划板器件数：{summary['initial_layout']['component_count']}",
                f"- 布局状态：`{layout['plan_status']}`，几何状态：`{layout['geometry_status']}`",
                f"- 布局试算：{layout['trials']} 次，接受步骤：{layout['accepted_steps']}",
                f"- 布局前目标网络 HPWL：{layout['before_quality']['objective_total_mil']} mil",
                f"- 布局后目标网络 HPWL：{layout['after_quality']['objective_total_mil']} mil",
                f"- 既有缺陷 token：前 {layout['before_quality']['defect_token_count']}，"
                f"后 {layout['after_quality']['defect_token_count']}",
                f"- 新增缺陷：{layout['quality_new_defects']}",
            ]
        )
        for moved in layout["moved"]:
            lines.append(f"- 移动 {moved['designator']}：{moved['distance_mil']} mil")
    lines.extend(
        [
            "",
            "## 5. 待审批执行计划",
            "",
            f"- 状态：`{pending['status']}`",
            f"- 审批令牌：未签发（approval_issued={pending['approval_issued']}）",
            f"- 真实 EDA 写入允许：{pending['real_eda_write_allowed']}",
            f"- 执行规格状态：`{pending['execution_spec_status']}`",
        ]
    )
    for issue in pending["blocking_issues"]:
        lines.append(f"- 阻断：{issue}")
    lines.extend(["", "### 必需的人工动作", ""])
    for action in pending["required_human_actions"]:
        lines.append(f"1. {action}")
    usage = summary["llm"]["usage"]
    lines.extend(
        [
            "",
            "## 6. LLM 审计",
            "",
            f"- LLM 模式：`{summary['llm']['mode']}`",
        ]
    )
    if usage.get("call_count"):
        lines.append(
            "- 调用次数：{calls}；输入 Token：{input_tokens}；输出 Token：{output_tokens}；"
            "缓存命中输入：{cached}；费用：{cost}（{basis}）".format(
                calls=usage.get("call_count"),
                input_tokens=(
                    usage.get("input_tokens") if usage.get("input_tokens") is not None else "未报告"
                ),
                output_tokens=(
                    usage.get("output_tokens")
                    if usage.get("output_tokens") is not None
                    else "未报告"
                ),
                cached=(
                    usage.get("cached_input_tokens")
                    if usage.get("cached_input_tokens") is not None
                    else "未报告"
                ),
                cost=(
                    usage.get("cost_usd") if usage.get("cost_usd") is not None else "未配置/未报告"
                ),
                basis="、".join(usage.get("cost_basis", [])),
            )
        )
    for record in summary["llm"]["records"]:
        lines.append(
            f"- provider={record['provider']}, model={record['model']}, "
            f"accepted={record['accepted']}, fallback={record['fallback']}："
            f"{'; '.join(record['notes'])}"
        )
    lines.extend(["", "> 注：本报告不是生产签核、电气验证或真实 EDA 执行回执。", ""])
    return "\n".join(lines)
