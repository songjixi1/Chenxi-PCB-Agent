"""ECO 规划引擎：只读复用 Codex eco_engine 影响分析内核，生成完整六要素 ECOPlan。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from contracts import (
    AISuggestion,
    DocType,
    EcoChangeItem,
    EcoImpactReport,
    EcoItemExecutionMode,
    ECOPlan,
    EcoUpdateComponentValuePayload,
    ExpectedFieldCheck,
    ModulePartitionResult,
    OperationType,
    ReversibilityCandidate,
    RiskLevel,
    ScopedObjectRef,
    TypedOperation,
    UnifiedCircuitGraph,
    VerificationExpectation,
    canonical_digest,
)
from eda_agent.eco_engine.impact import Ownership
from eda_agent.eco_engine.review import (
    Circuit,
    Hint,
    Pin,
    Request,
    ValueChange,
    intent_digest,
    review_changes,
)

from .electrical import (
    ComponentOperatingCondition,
    ElectricalMarginCheck,
    MarginStatus,
    evaluate_electrical_margin,
)
from .intent_parser import StructuredEcoIntent, parse_eco_intent


@dataclass(frozen=True, slots=True)
class EcoPlanningOptions:
    """ECO 规划可选配置（默认零可执行操作：未实测原语一律保持 ANALYSIS_ONLY）。"""

    plan_id: str | None = None
    explicit_remove_modules: tuple[str, ...] | None = None
    explicit_value_edits: tuple[tuple[str, str, str], ...] | None = None
    operating_conditions: dict[str, ComponentOperatingCondition] = field(default_factory=dict)
    verified_pinless: frozenset[str] = frozenset()
    # 未经真实 EDA 实测放行的原语默认不启用；仅显式声明已放行集合时才展开受控操作。
    verified_executable_ops: frozenset[OperationType] = frozenset()
    # 若为 True，电气安全裕量为 UNKNOWN 时亦不允许标为 EXECUTABLE（默认保守为 True）。
    require_known_margin_for_execution: bool = True


@dataclass(frozen=True, slots=True)
class EcoPlanningResult:
    """ECO 规划完整只读产物：包含契约 ECOPlan 及配套电气裕量与验收检查明细。"""

    plan: ECOPlan
    structured_intent: StructuredEcoIntent
    margin_checks: tuple[ElectricalMarginCheck, ...]
    acceptance_checks: tuple[str, ...]
    analysis_only_reason: str | None
    review_summary: dict[str, Any]


def _project_ownership(partition: ModulePartitionResult) -> Ownership:
    return Ownership(
        graph_digest=partition.graph_digest,
        partition_digest=partition.partition_digest,
        exclusive={m.module_id: tuple(m.member_component_ids) for m in partition.modules},
        shared=tuple(partition.shared_component_ids),
        pending=tuple(a.component_unique_id for a in partition.ambiguous_components),
        unassigned=tuple(partition.unassigned_component_ids),
        requires_confirmation=partition.requires_user_confirmation,
    )


def _project_circuit(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    *,
    verified_pinless: frozenset[str],
) -> Circuit:
    """将 UnifiedCircuitGraph 投影为 Codex eco_engine.review.Circuit（保持空网与缺证分离）。"""
    entities = frozenset(graph.components.keys())
    nets: dict[str, tuple[Pin, ...]] = {}
    pin_to_net: dict[Pin, str] = {}

    for net_key, net in sorted(graph.nets.items()):
        if net.is_explicit_empty:
            continue
        endpoints: list[Pin] = []
        for pkey in net.pin_keys:
            pin = graph.pins.get(pkey)
            if pin is None:
                continue
            ep: Pin = (pin.component_unique_id, pin.pin_key)
            endpoints.append(ep)
            pin_to_net[ep] = net_key
        if endpoints:
            nets[net_key] = tuple(endpoints)

    pins: dict[Pin, str | None] = {}
    for pin in graph.pins.values():
        ep = (pin.component_unique_id, pin.pin_key)
        if ep in pin_to_net:
            pins[ep] = pin_to_net[ep]
        elif pin.resolved_net == "":
            pins[ep] = ""
        else:
            pins[ep] = None

    coverage_complete = (
        graph.coverage.identities_unresolved == 0 and not graph.coverage.missing_items
    )
    return Circuit(
        project=graph.project.project_uuid,
        graph_digest=graph.graph_digest,
        partition_digest=partition.partition_digest,
        entities=entities,
        pins=pins,
        nets=nets,
        coverage_complete=coverage_complete,
        verified_pinless=verified_pinless,
    )


def _project_hints(suggestions: list[AISuggestion] | None) -> tuple[Hint, ...]:
    if not suggestions:
        return ()
    return tuple(
        Hint(
            suggestion_id=s.suggestion_id,
            kind=s.kind.value,
            input_digest=s.input_digest,
            schema_valid=s.schema_valid,
            payload=s.payload,
        )
        for s in suggestions
    )


def _build_value_update_operation(
    *,
    graph: UnifiedCircuitGraph,
    component_uid: str,
    before_value: str,
    after_value: str,
    partition_digest: str,
) -> TypedOperation:
    comp = graph.components[component_uid]
    sch_doc_uuid = (
        comp.schematic_doc_uuids[0]
        if comp.schematic_doc_uuids
        else next(
            (d.doc_uuid for d in graph.documents if d.doc_type == DocType.SCHEMATIC_PAGE),
            "SCH_UNSCOPED",
        )
    )
    sch_doc = next((d for d in graph.documents if d.doc_uuid == sch_doc_uuid), None)
    scope = ScopedObjectRef(
        project_uuid=graph.project.project_uuid,
        doc_uuid=sch_doc_uuid,
        object_type="SCH_COMPONENT",
        local_id=component_uid,
    )
    op_id = f"op-eco-val-{component_uid}"
    idem_seed = canonical_digest(
        {
            "graph": graph.graph_digest,
            "partition": partition_digest,
            "op_id": op_id,
            "before": before_value,
            "after": after_value,
        }
    )
    return TypedOperation(
        op_id=op_id,
        op_type=OperationType.ECO_UPDATE_COMPONENT_VALUE,
        target_scope_key=scope,
        expected_doc_version=sch_doc.doc_version if sch_doc is not None else None,
        target_identity={
            "unique_id": component_uid,
            "designator": comp.designator,
            "device_uuid": comp.device_uuid or "",
            "footprint_uuid": comp.footprint_uuid or "",
        },
        payload=EcoUpdateComponentValuePayload(
            component_unique_id=component_uid,
            before_value=before_value,
            after_value=after_value,
        ),
        preconditions=[
            "COMPONENT_IN_EXCLUSIVE_MODULE",
            "OBSERVED_VALUE_MATCHES_BEFORE",
            "ELECTRICAL_MARGIN_REVIEWED",
        ],
        verification_expectation=VerificationExpectation(
            target_scope_key=scope,
            checks=[
                ExpectedFieldCheck(
                    field_name="value",
                    expected_value=after_value,
                    is_identity_or_net=True,
                )
            ],
            description=f"核验器件 {comp.designator} 参数由 {before_value} 更新为 {after_value}",
        ),
        risk_level=RiskLevel.MEDIUM,
        reversibility_candidate=ReversibilityCandidate.CANDIDATE_REVERSIBLE,
        expected_before_state={"value": before_value},
        idempotency_key=f"idem-eco-val-{idem_seed[:16]}",
    )


def compute_eco_intent_digest(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    user_intent: str,
    *,
    verified_pinless: frozenset[str] = frozenset(),
) -> str:
    """复用 Codex eco_engine.review.intent_digest 计算意图输入绑定摘要。"""
    circuit = _project_circuit(graph, partition, verified_pinless=verified_pinless)
    return intent_digest(circuit, user_intent)


def build_eco_plan(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    user_intent: str,
    *,
    suggestions: list[AISuggestion] | None = None,
    options: EcoPlanningOptions | None = None,
) -> EcoPlanningResult:
    """生成完整六要素 ECOPlan（只读复用 eco_engine 影响分析，未实测原语严守 ANALYSIS_ONLY）。"""
    cfg = options or EcoPlanningOptions()

    if partition.graph_digest != graph.graph_digest:
        raise ValueError(
            "ModulePartitionResult.graph_digest 与 UnifiedCircuitGraph.graph_digest 不一致"
        )

    structured = parse_eco_intent(
        user_intent,
        graph,
        partition,
        explicit_remove_modules=cfg.explicit_remove_modules,
        explicit_value_edits=cfg.explicit_value_edits,
        suggestions=suggestions,
    )
    if structured.unresolved_mentions:
        raise ValueError(
            f"改版需求存在未解析目标，拒绝生成计划: {list(structured.unresolved_mentions)}"
        )
    if not structured.remove_module_ids and not structured.value_edits:
        raise ValueError("未能从改版需求中解析出有效的模块裁剪或器件改值目标")

    # 1. 逐项评估器件参数与电气安全裕量（缺参数/缺工况严格标 UNKNOWN，严禁 LLM 猜测）。
    margin_checks: list[ElectricalMarginCheck] = []
    margin_by_uid: dict[str, ElectricalMarginCheck] = {}
    for edit in structured.value_edits:
        comp = graph.components[edit.component_unique_id]
        check = evaluate_electrical_margin(
            comp,
            before_value=edit.before_value,
            after_value=edit.after_value,
            condition=cfg.operating_conditions.get(edit.component_unique_id),
        )
        margin_checks.append(check)
        margin_by_uid[edit.component_unique_id] = check

    # 2. 若分区仍存在未裁定歧义：直接返回带 blocking_ambiguities 且 operations=[] 的阻断态 ECOPlan。
    if partition.requires_user_confirmation or partition.ambiguous_components:
        blocked_items: list[EcoChangeItem] = []
        for idx, mod_id in enumerate(structured.remove_module_ids, start=1):
            blocked_items.append(
                EcoChangeItem(
                    change_id=f"chg-rem-{idx:02d}",
                    action="REMOVE_MODULE",
                    target_ids=[mod_id],
                    execution_mode=EcoItemExecutionMode.ANALYSIS_ONLY,
                    rationale="分区存在待裁定歧义器件，已强制阻断审批与执行（仅作分析留痕）。",
                )
            )
        for idx, edit in enumerate(structured.value_edits, start=1):
            mchk = margin_by_uid[edit.component_unique_id]
            blocked_items.append(
                EcoChangeItem(
                    change_id=f"chg-val-{idx:02d}",
                    action="UPDATE_COMPONENT_VALUE",
                    target_ids=[edit.component_unique_id],
                    execution_mode=EcoItemExecutionMode.ANALYSIS_ONLY,
                    rationale=f"分区存在待裁定歧义阻断执行；电气裕量[{mchk.status.value}]：{mchk.summary}",
                )
            )
        constraints = [
            "BLOCKED_BY_PENDING_AMBIGUITIES",
            *(f"PROTECT_SHARED:{uid}" for uid in partition.shared_component_ids),
            *(
                f"ELECTRICAL_MARGIN_{m.status.value}:{m.component_unique_id}:{m.summary}"
                for m in margin_checks
            ),
        ]
        plan_id = cfg.plan_id or f"plan-eco-blocked-{partition.partition_digest[:10]}"
        draft = ECOPlan(
            plan_id=plan_id,
            plan_hash="placeholder",
            project=graph.project,
            source_graph_digest=graph.graph_digest,
            source_partition_digest=partition.partition_digest,
            user_intent=structured.raw_intent,
            intent_suggestions=list(suggestions or []),
            change_items=blocked_items,
            impact_analysis=EcoImpactReport(
                protected_component_ids=sorted(graph.components.keys()),
                protected_shared_resources=sorted(partition.shared_component_ids),
            ),
            preserved_constraints=constraints,
            blocking_ambiguities=list(partition.ambiguous_components),
            operations=[],
        )
        final_plan = draft.model_copy(update={"plan_hash": canonical_digest(draft)})
        return EcoPlanningResult(
            plan=final_plan,
            structured_intent=structured,
            margin_checks=tuple(margin_checks),
            acceptance_checks=("MUST_RESOLVE_ALL_BLOCKING_AMBIGUITIES_BEFORE_APPROVAL",),
            analysis_only_reason="BLOCKED_BY_PENDING_AMBIGUITIES",
            review_summary={
                "status": "BLOCKED_BY_AMBIGUITY",
                "pending_count": len(partition.ambiguous_components),
            },
        )

    # 3. 完整只读复用 Codex eco_engine.review.review_changes 执行确定性影响分析。
    ownership = _project_ownership(partition)
    circuit = _project_circuit(graph, partition, verified_pinless=cfg.verified_pinless)
    eco_request = Request(
        intent=structured.raw_intent,
        remove_modules=structured.remove_module_ids,
        values=tuple(
            ValueChange(e.component_unique_id, e.before_value, e.after_value)
            for e in structured.value_edits
        ),
    )
    observed_values: dict[str, tuple[str, ...]] = {
        uid: ((comp.value.strip(),) if comp.value and comp.value.strip() else ())
        for uid, comp in graph.components.items()
    }
    review = review_changes(
        circuit=circuit,
        ownership=ownership,
        request=eco_request,
        observed_values=observed_values,
        hints=_project_hints(suggestions),
    )

    # 4. 组装六要素 ECOPlan（未实测原语与裕量 FAIL/UNKNOWN 项严守 ANALYSIS_ONLY）。
    change_items: list[EcoChangeItem] = []
    operations: list[TypedOperation] = []
    analysis_reasons: list[str] = []

    for idx, mod_id in enumerate(structured.remove_module_ids, start=1):
        # 删除器件与原理图/PCB 同步在 4.1.128 尚未证实，强制 ANALYSIS_ONLY，绝不伪装为可执行操作。
        analysis_reasons.append(f"REMOVE_MODULE({mod_id}) 未经真实 EDA 实测放行")
        change_items.append(
            EcoChangeItem(
                change_id=f"chg-rem-{idx:02d}",
                action="REMOVE_MODULE",
                target_ids=[mod_id],
                execution_mode=EcoItemExecutionMode.ANALYSIS_ONLY,
                rationale=(
                    "模块裁剪及原理图/PCB 同步原语尚未经真实 EDA 4.1.128 实测证实，"
                    "严格保持 ANALYSIS_ONLY，仅输出确定性影响分析与保护约束。"
                ),
            )
        )

    val_op_verified = OperationType.ECO_UPDATE_COMPONENT_VALUE in cfg.verified_executable_ops
    for idx, edit in enumerate(structured.value_edits, start=1):
        mchk = margin_by_uid[edit.component_unique_id]
        can_execute = val_op_verified and mchk.status != MarginStatus.FAIL
        if cfg.require_known_margin_for_execution and mchk.status == MarginStatus.UNKNOWN:
            can_execute = False

        if can_execute:
            op = _build_value_update_operation(
                graph=graph,
                component_uid=edit.component_unique_id,
                before_value=edit.before_value,
                after_value=edit.after_value,
                partition_digest=partition.partition_digest,
            )
            operations.append(op)
            change_items.append(
                EcoChangeItem(
                    change_id=f"chg-val-{idx:02d}",
                    action="UPDATE_COMPONENT_VALUE",
                    target_ids=[edit.component_unique_id],
                    execution_mode=EcoItemExecutionMode.EXECUTABLE,
                    operation_ids=[op.op_id],
                    rationale=f"原语已获白名单放行；电气裕量[{mchk.status.value}]：{mchk.summary}",
                )
            )
        else:
            if not val_op_verified:
                reason = "ECO_UPDATE_COMPONENT_VALUE 未经真实 EDA 实测放行"
            elif mchk.status == MarginStatus.FAIL:
                reason = f"电气安全裕量不通过({mchk.summary})"
            else:
                reason = f"电气安全裕量 UNKNOWN({mchk.summary})"
            analysis_reasons.append(f"UPDATE_VALUE({edit.designator}): {reason}")
            change_items.append(
                EcoChangeItem(
                    change_id=f"chg-val-{idx:02d}",
                    action="UPDATE_COMPONENT_VALUE",
                    target_ids=[edit.component_unique_id],
                    execution_mode=EcoItemExecutionMode.ANALYSIS_ONLY,
                    rationale=f"保持 ANALYSIS_ONLY（{reason}）；电气裕量[{mchk.status.value}]：{mchk.summary}",
                )
            )

    dangling_keys = sorted(pin_key for _, pin_key in review.removal.isolated_pins)
    impact = EcoImpactReport(
        direct_component_ids=sorted(review.direct),
        removed_component_ids=sorted(review.removal.removed),
        protected_component_ids=sorted(review.untouched),
        protected_shared_resources=sorted(review.removal.protected_shared),
        internal_nets=sorted(review.removal.internal_nets),
        cascaded_boundary_nets=sorted(review.removal.boundary_nets),
        dangling_pin_keys=dangling_keys,
    )

    preserved_constraints: list[str] = [
        f"PROTECT_SHARED_RESOURCES:{','.join(impact.protected_shared_resources) or 'NONE'}",
        f"PROTECT_UNTOUCHED_COUNT:{len(impact.protected_component_ids)}",
    ]
    if dangling_keys:
        preserved_constraints.append(f"DISCLOSED_DANGLING_PINS:{','.join(dangling_keys)}")
    for mchk in margin_checks:
        preserved_constraints.append(
            f"ELECTRICAL_MARGIN_{mchk.status.value}:{mchk.component_unique_id}:{mchk.summary}"
        )

    acceptance_checks: list[str] = [
        "VERIFY_PROTECTED_SHARED_RESOURCES_UNCHANGED",
        "VERIFY_UNTOUCHED_COMPONENTS_ZERO_DRIFT",
        "VERIFY_PREEXISTING_ISSUES_NOT_SILENTLY_ALTERED",
    ]
    if dangling_keys:
        acceptance_checks.append("REVIEW_DISCLOSED_DANGLING_PINS_WITH_ENGINEER")
    if operations:
        acceptance_checks.append("VERIFY_ALL_TYPED_OPERATION_EXPECTATIONS_ON_REOPEN_READBACK")
    else:
        acceptance_checks.append("ANALYSIS_ONLY_PLAN_NO_EDA_WRITE_OPERATIONS")

    plan_seed = canonical_digest(
        {
            "graph": graph.graph_digest,
            "partition": partition.partition_digest,
            "intent": structured.raw_intent,
            "remove": list(structured.remove_module_ids),
            "edits": [
                (e.component_unique_id, e.before_value, e.after_value)
                for e in structured.value_edits
            ],
        }
    )
    plan_id = cfg.plan_id or f"plan-eco-{plan_seed[:12]}"
    draft = ECOPlan(
        plan_id=plan_id,
        plan_hash="placeholder",
        project=graph.project,
        source_graph_digest=graph.graph_digest,
        source_partition_digest=partition.partition_digest,
        user_intent=structured.raw_intent,
        intent_suggestions=list(suggestions or []),
        change_items=change_items,
        impact_analysis=impact,
        preserved_constraints=preserved_constraints,
        blocking_ambiguities=[],
        operations=operations,
    )
    final_plan = draft.model_copy(update={"plan_hash": canonical_digest(draft)})

    return EcoPlanningResult(
        plan=final_plan,
        structured_intent=structured,
        margin_checks=tuple(margin_checks),
        acceptance_checks=tuple(acceptance_checks),
        analysis_only_reason="; ".join(analysis_reasons) if analysis_reasons else None,
        review_summary={
            "eco_engine_status": review.status,
            "matched_hints": list(review.matched_hints),
            "affected_net_count": len(review.nets),
            "executable_op_count": len(operations),
        },
    )
