"""自然语言只读布局计划的统一产品入口。

该服务只组合统一图、模块分区、布局证据、质量门禁与确定性搜索，不触及
``eda_adapter`` 或 ``safe_executor`` 写入接口。CLI 与 Agent 工具复用同一
入口，保证自然语言解析、目标定义和执行判定一致。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import contracts as c
from eda_agent.module_engine import partition_modules

from .constraints import LayoutEvidence
from .generic_board import check_connector_edge_placement
from .layout_bundle import LayoutBundle
from .layout_quality import LayoutQualityGate, LayoutQualityMetrics
from .layout_request import LayoutRequest
from .optimizer import LayoutPlan, Metrics, optimize_layout
from .topology import build_topology


def _metrics_summary(metrics: Metrics | None) -> dict[str, Any] | None:
    if metrics is None:
        return None
    return {
        "internal_hpwl_mil": metrics.internal_mil,
        "boundary_hpwl_mil": metrics.boundary_mil,
        "mean_radius_mil": metrics.mean_radius_mil,
        "movement_mil": metrics.movement_mil,
        "moved": metrics.moved,
        "preserved_fraction": metrics.preserved_fraction,
        "area_fraction": metrics.area_fraction,
        "cost": metrics.cost,
        "interface_hpwl_mil": metrics.interface_hpwl_mil,
        "objective_cost": metrics.objective_cost,
    }


def _quality_summary(metrics: LayoutQualityMetrics | None) -> dict[str, Any] | None:
    if metrics is None:
        return None
    return {
        "critical_total_mil": metrics.critical_total_mil,
        "interface_signal_total_mil": metrics.interface_signal_total_mil,
        "objective_total_mil": metrics.objective_total_mil,
        "ratsnest_crossings": metrics.ratsnest_crossings,
        "physical_min_gap_mil": metrics.physical_min_gap_mil,
        "physical_min_pair": metrics.physical_min_pair,
        "oob_count": metrics.oob_count,
        "body_overlap_count": metrics.body_overlap_count,
        "pad_overlap_count": metrics.pad_overlap_count,
        "pad_body_overlap_count": metrics.pad_body_overlap_count,
        "silk_defect_counts": metrics.silk_defect_counts,
        "connector_violation_count": metrics.connector_violation_count,
        "parallel_decoupling_violation_count": metrics.parallel_decoupling_violation_count,
        "body_geometry_verified": metrics.body_geometry_verified,
        "defect_token_count": len(metrics.defect_tokens),
    }


def _quality_acceptance(plan: LayoutPlan) -> dict[str, Any]:
    """把整板物理质量结论与既有缺陷回归结论严格分开。"""
    before = plan.before_quality
    after = plan.after_quality
    before_tokens = set(before.defect_tokens) if before is not None else set()
    after_tokens = set(after.defect_tokens) if after is not None else set()
    new_defects = sorted(after_tokens - before_tokens)
    resolved_defects = sorted(before_tokens - after_tokens)
    geometry_ok = plan.geometry_status == "PASS" and not plan.blockers

    def _not_worse(before_value: float | None, after_value: float | None) -> bool:
        if before_value is None or after_value is None:
            return False
        return after_value <= before_value + 1e-6

    objective_not_worse = (
        before is not None
        and after is not None
        and _not_worse(before.objective_total_mil, after.objective_total_mil)
    )
    interface_not_worse = (
        before is not None
        and after is not None
        and _not_worse(before.interface_signal_total_mil, after.interface_signal_total_mil)
    )
    critical_not_worse = (
        before is not None
        and after is not None
        and _not_worse(before.critical_total_mil, after.critical_total_mil)
    )
    regression_passed = (
        geometry_ok
        and not new_defects
        and objective_not_worse
        and interface_not_worse
        and critical_not_worse
    )
    board_physical_passed = (
        geometry_ok
        and after is not None
        and not after.defect_tokens
        and not plan.preexisting_issues
        and after.body_geometry_verified
    )
    if board_physical_passed:
        board_status = "BOARD_PHYSICAL_QUALITY_PASS"
    elif not geometry_ok:
        board_status = "BLOCKED"
    elif after is not None and after.defect_tokens:
        board_status = "NOT_PASSED_EXISTING_DEFECTS"
    elif not (after is not None and after.body_geometry_verified):
        board_status = "INSUFFICIENT_GEOMETRY_EVIDENCE"
    else:
        board_status = "NOT_PASSED"
    return {
        "board_physical_quality": {
            "status": board_status,
            "passed": board_physical_passed,
            "after_defect_count": len(after_tokens),
            "preexisting_issue_count": len(plan.preexisting_issues),
            "body_geometry_verified": bool(after is not None and after.body_geometry_verified),
            "note": ("仅表示布局物理几何质量；不能替代真实布线与完整原生 DRC、电气验证或生产签核"),
        },
        "existing_defect_regression": {
            "status": "PASS" if regression_passed else "FAIL",
            "passed": regression_passed,
            "new_defects": new_defects,
            "resolved_defects": resolved_defects,
            "objective_not_worse": objective_not_worse,
            "interface_not_worse": interface_not_worse,
            "critical_not_worse": critical_not_worse,
            "geometry_blockers": list(plan.blockers),
        },
        "accepted_basis": (
            "BOARD_PHYSICAL_QUALITY_PASS"
            if board_physical_passed
            else "REGRESSION_ONLY_EXISTING_DEFECTS"
            if regression_passed
            else "NOT_ACCEPTED"
        ),
        "note": ("既有缺陷不恶化（回归门禁）不得写成整板质量通过；既有缺陷与新增缺陷始终分列"),
    }


@dataclass(frozen=True)
class LayoutPlanOutcome:
    request: LayoutRequest
    plan: LayoutPlan
    critical_nets: tuple[str, ...]
    interface_nets: tuple[str, ...]
    objective_nets: tuple[str, ...]
    connector_designators: tuple[str, ...]
    objective_definition: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> dict[str, Any]:
        plan = self.plan
        before_tokens = (
            set(plan.before_quality.defect_tokens) if plan.before_quality is not None else set()
        )
        after_tokens = (
            set(plan.after_quality.defect_tokens) if plan.after_quality is not None else set()
        )
        moved = [
            {
                "uid": uid,
                "designator": item.designator,
                "group": item.group,
                "before": item.before,
                "target": item.target,
                "distance_mil": item.distance_mil,
                "fixed_reasons": list(item.fixed_reasons),
            }
            for uid, item in sorted(plan.components.items())
            if item.distance_mil is not None and item.distance_mil > 0
        ]
        return {
            "request": self.request.to_dict(),
            "plan_status": plan.status,
            "geometry_status": plan.geometry_status,
            "graph_digest": plan.graph_digest,
            "partition_digest": plan.partition_digest,
            "blockers": list(plan.blockers),
            "warnings": list(plan.warnings),
            "preexisting_issue_count": len(plan.preexisting_issues),
            "preexisting_issues": list(plan.preexisting_issues),
            "trials": plan.trials,
            "accepted_steps": len(plan.accepted_costs),
            "rejected": plan.rejected,
            "critical_nets": list(self.critical_nets),
            "interface_nets": list(self.interface_nets),
            "objective_nets": list(self.objective_nets),
            "objective_definition": self.objective_definition,
            "connector_designators": list(self.connector_designators),
            "moved": moved,
            "before": _metrics_summary(plan.before),
            "after": _metrics_summary(plan.after),
            "before_quality": _quality_summary(plan.before_quality),
            "after_quality": _quality_summary(plan.after_quality),
            "quality_new_defects": sorted(after_tokens - before_tokens),
            "quality_resolved_defects": sorted(before_tokens - after_tokens),
            "quality_acceptance": _quality_acceptance(plan),
            "read_only": True,
            "writes_performed": 0,
        }


def _connectors(
    graph: c.UnifiedCircuitGraph,
    board: dict[str, Any],
    evidence_interface: dict[str, bool],
) -> tuple[str, ...]:
    uids = {uid for uid, flag in evidence_interface.items() if flag}
    if uids:
        return tuple(
            sorted(graph.components[uid].designator for uid in uids if uid in graph.components)
        )
    poses = {
        item.designator: (
            placement.x_mil,
            placement.y_mil,
            placement.angle_deg,
        )
        for uid, placement in graph.pcb_placements.items()
        for item in (graph.components[uid],)
    }
    detected = check_connector_edge_placement(board, poses)
    return tuple(sorted(str(row["designator"]) for row in detected["checked_connectors"]))


def plan_layout(
    graph: c.UnifiedCircuitGraph,
    *,
    evidence: LayoutEvidence,
    board: dict[str, Any],
    request: LayoutRequest,
    partition: c.ModulePartitionResult | None = None,
    connector_designators: tuple[str, ...] | None = None,
) -> LayoutPlanOutcome:
    effective_partition = partition or partition_modules(graph)
    topology = build_topology(graph, effective_partition, request.anchor_value)
    interface_uids = {
        uid for uid, flag in evidence.interface.items() if flag and uid in graph.components
    }
    connectors = (
        tuple(sorted(connector_designators))
        if connector_designators is not None
        else _connectors(graph, board, evidence.interface)
    )
    resource_nets = {
        key
        for key, net in graph.nets.items()
        if net.power_symbol_names or net.net_class in (c.NetClass.POWER, c.NetClass.GROUND)
    }
    interface_nets = tuple(
        sorted(
            {
                str(pad.pcb_net)
                for pad in graph.pads.values()
                if pad.component_unique_id in interface_uids and pad.pcb_net
            }
            - resource_nets
        )
    )
    owners = {uid: group.key for group in topology.groups for uid in group.members}
    critical = tuple(
        sorted(
            link.key
            for link in topology.links
            if link.reliable
            and not link.resource
            and len(link.endpoints) >= 2
            and len({owners.get(uid) for uid in link.endpoints}) > 1
        )
    )
    all_signal = tuple(
        sorted(
            link.key
            for link in topology.links
            if link.reliable and not link.resource and len(link.endpoints) >= 2
        )
    )
    objective = (
        all_signal
        if request.protect_all_signal_nets
        else tuple(sorted(set(critical) | set(interface_nets)))
    )
    quality = LayoutQualityGate(
        graph,
        board,
        critical_nets=critical,
        objective_nets=objective,
        connector_designators=connectors if connectors else None,
    )
    plan = optimize_layout(
        graph,
        effective_partition,
        anchor_value=request.anchor_value,
        evidence=evidence,
        quality=quality,
        critical_nets=critical,
        interface_weight=request.interface_weight,
        max_shift_mil=request.max_shift_mil,
    )
    return LayoutPlanOutcome(
        request=request,
        plan=plan,
        critical_nets=critical,
        interface_nets=interface_nets,
        objective_nets=objective,
        connector_designators=connectors,
        objective_definition=(
            "ALL_RELIABLE_SIGNAL_NETS"
            if request.protect_all_signal_nets
            else "CRITICAL_AND_INTERFACE_NETS"
        ),
    )


def plan_layout_from_bundle(
    bundle: LayoutBundle,
    request: LayoutRequest,
) -> LayoutPlanOutcome:
    return plan_layout(
        bundle.graph,
        evidence=bundle.evidence,
        board=bundle.board,
        request=request,
        partition=bundle.partition,
    )
