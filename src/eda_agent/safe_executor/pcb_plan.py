"""把公开分区、计划和实读基线关联到已有的移动预检。此处不产生操作或审批。"""

import contracts as c

from .archive_moves import check_archive_moves
from .geometry import FootprintBounds, _ticks
from .inspection import Inspection
from .move_digest import MoveScope, MoveStep, move_digest
from .move_preflight import LiveState, Move, Placement


def validate_partition(graph: c.UnifiedCircuitGraph, partition: c.ModulePartitionResult) -> None:
    """复核上游分区的来源与覆盖。允许分析待裁定分区，但不允许据此展开移动。"""
    part = c.ModulePartitionResult.model_validate(partition.model_dump())
    if (
        graph.schema_version != c.SCHEMA_VERSION
        or part.schema_version != graph.schema_version
        or part.graph_digest != graph.graph_digest
        or graph.graph_digest != c.canonical_digest(graph)
        or part.partition_digest != c.canonical_digest(part)
        or set(part.coverage_check.all_physical_component_ids) != graph.components.keys()
    ):
        raise ValueError("分区版本、摘要或物理实体全集与源图不符")
    members = {uid: m.module_id for m in part.modules for uid in m.member_component_ids}
    seen = set()
    for record in part.resolved_ambiguity_history:
        uid = record.component_unique_id
        if (
            uid in seen
            or not record.resolution_record
            or uid not in graph.components
            or record.designator != graph.components[uid].designator
            or (
                uid not in part.shared_component_ids
                if record.resolution_status == c.ResolutionStatus.DEFERRED_TO_SHARED
                else members.get(uid) != record.resolved_module_id
            )
        ):
            raise ValueError("裁定历史与有效归属不符")
        seen.add(uid)


def _placement(x: float, y: float, side: c.BoardSide, angle: float) -> Placement:
    for value in (x, y):
        _ticks(value)
    from math import isfinite

    if type(angle) not in (int, float) or not isfinite(angle):
        raise ValueError("角度必须为有限度数")
    if side not in (c.BoardSide.TOP, c.BoardSide.BOTTOM):
        raise ValueError("未知板面")
    return Placement(x, y, "Top" if side == c.BoardSide.TOP else "Bottom", angle)


def _step(
    graph: c.UnifiedCircuitGraph,
    doc: c.DocumentRef,
    op: c.TypedOperation,
    spec: c.ComponentMoveSpec,
) -> MoveStep:
    uid = spec.component_unique_id
    comp = graph.components[uid]
    place = graph.pcb_placements[uid]
    payload = op.payload
    scope = c.ScopedObjectRef(
        project_uuid=doc.project_uuid,
        doc_uuid=doc.doc_uuid,
        object_type="PCB_FOOTPRINT",
        local_id=place.primitive_id,
    )
    if (
        op.schema_version != graph.schema_version
        or op.reversibility_candidate != c.ReversibilityCandidate.CANDIDATE_REVERSIBLE
        or not isinstance(payload, c.PcbMoveComponentPayload)
        or payload.component_unique_id != uid
        or op.target_scope_key != scope
        or op.expected_doc_version != doc.doc_version
        or comp.unique_id != uid
        or place.component_unique_id != uid
        or place.doc_uuid != doc.doc_uuid
        or comp.pcb_primitive_id != place.primitive_id
        or not comp.footprint_uuid
        or comp.designator != spec.designator
        or op.target_identity
        != {
            "unique_id": uid,
            "primitive_id": place.primitive_id,
            "footprint_uuid": comp.footprint_uuid,
            "designator": comp.designator,
        }
    ):
        raise ValueError("移动操作与主板、文档版本或封装身份不符")
    before = _placement(place.x_mil, place.y_mil, place.side, place.angle_deg)
    after = _placement(
        payload.target_x_mil, payload.target_y_mil, payload.target_side, payload.target_angle_deg
    )
    state = op.expected_before_state
    if (
        before
        != _placement(spec.before_x_mil, spec.before_y_mil, spec.before_side, spec.before_angle_deg)
        or after
        != _placement(spec.target_x_mil, spec.target_y_mil, spec.target_side, spec.target_angle_deg)
        or before == after
        or place.locked is not False
        or place.routed is not False
        or state
        != {
            "x_mil": before.x_mil,
            "y_mil": before.y_mil,
            "angle_deg": before.angle,
            "side": before.side,
        }
        or any(isinstance(v, bool) for v in state.values())
        or sorted(op.preconditions) != ["INSIDE_BOARD_OUTLINE", "NOT_LOCKED", "NOT_ROUTED"]
    ):
        raise ValueError("移动前提、写前位姿或目标坐标不符")
    verification = op.verification_expectation
    checks = {item.field_name: item for item in verification.checks}
    expected = {
        "x_mil": after.x_mil,
        "y_mil": after.y_mil,
        "angle_deg": after.angle,
        "side": after.side,
    }
    if (
        verification.target_scope_key != scope
        or verification.geometry_tolerance_mil != c.GEOMETRY_TOLERANCE_MIL
        or len(verification.checks) != len(expected)
        or checks.keys() != expected.keys()
        or any(
            isinstance(item.expected_value, bool)
            or item.expected_value != expected[key]
            or item.is_identity_or_net != (key == "side")
            or (
                item.tolerance_mil != (None if key == "side" else c.GEOMETRY_TOLERANCE_MIL)
                and not (key == "angle_deg" and item.tolerance_mil is None)
            )
            for key, item in checks.items()
        )
    ):
        raise ValueError("读回预期与实际操作不符或容差异常")
    return MoveStep(
        op.op_id,
        op.idempotency_key,
        place.primitive_id,
        comp.footprint_uuid,
        Move(uid, before, after),
    )


def project_moves(
    baseline: Inspection, partition: c.ModulePartitionResult, plan: c.PCBOrganizePlan
) -> MoveScope:
    graph = baseline.graph
    validate_partition(graph, partition)
    if partition.requires_user_confirmation or partition.ambiguous_components:
        raise ValueError("存在待人工裁定的模块归属")
    plan = c.PCBOrganizePlan.model_validate(plan.model_dump(), strict=True)
    project = graph.project
    host = plan.target_pcb_doc
    if (
        plan.schema_version != graph.schema_version
        or plan.plan_hash != c.canonical_digest(plan)
        or plan.project != project
        or project.project_role != c.ProjectRole.SOURCE_READONLY
        or not project.board_uuid
        or host.board_uuid != project.board_uuid
        or host.doc_uuid != project.primary_pcb_doc_uuid
        or host not in graph.documents
        or any(baseline.versions.get(d.doc_uuid) != d.doc_version for d in graph.documents)
        or plan.source_graph_digest != graph.graph_digest
        or plan.source_partition_digest != partition.partition_digest
    ):
        raise ValueError("计划与源工程、主板、版本或摘要不符")
    members = {uid: m.module_id for m in partition.modules for uid in m.member_component_ids}
    zones: dict[str, c.PcbZoneSpec] = {}
    for zone in plan.zones:
        for uid in zone.component_ids:
            if uid in zones or members.get(uid) != zone.module_id:
                raise ValueError("分区目标重复或模块归属不符")
            zones[uid] = zone
    specs = {s.component_unique_id: s for s in plan.placements}
    protected = frozenset(plan.untouched_component_ids)
    if (
        not specs
        or len(specs) != len(plan.placements)
        or len(protected) != len(plan.untouched_component_ids)
        or protected != graph.components.keys() - specs.keys()
        or not specs.keys() <= zones.keys()
        or not specs.keys() <= graph.pcb_placements.keys()
        or len(specs) != len(plan.operations)
    ):
        raise ValueError("计划、分区、移动集与保护集不守恒")
    steps = []
    for op in plan.operations:
        uid = op.target_identity.get("unique_id", "")
        if uid not in specs:
            raise ValueError("操作目标不在计划内")
        spec = specs[uid]
        box = zones[uid].bbox_mil
        if not (
            box.min_x_mil <= spec.target_x_mil <= box.max_x_mil
            and box.min_y_mil <= spec.target_y_mil <= box.max_y_mil
        ):
            raise ValueError("目标原点越出模块分区")
        steps.append(_step(graph, host, op, spec))
    scope = MoveScope(
        plan.schema_version,
        plan.plan_id,
        project.project_uuid,
        project.board_uuid,
        host.doc_uuid,
        tuple(sorted(baseline.versions.items())),
        baseline.design_digest,
        partition.partition_digest,
        protected,
        tuple(steps),
    )
    move_digest(scope)
    return scope


def check_source(
    baseline: Inspection,
    scope: MoveScope,
    plan: c.PCBOrganizePlan,
    *,
    limit: int,
    clearance_mil: float,
) -> str:
    """只用采集证据复核。规划器给出的估算包围盒不作为独立几何证据。"""
    graph = baseline.graph
    current = {}
    bounds = {}
    for uid, place in graph.pcb_placements.items():
        origin = _placement(place.x_mil, place.y_mil, place.side, place.angle_deg)
        current[uid] = LiveState(origin, place.locked, place.routed)
        box = place.bbox_mil
        if not box or not box.verified or "ESTIMATE" in box.source.upper():
            raise ValueError("缺少经核实的封装包围盒")
        bounds[uid] = FootprintBounds(
            origin,
            box.min_x_mil,
            box.min_y_mil,
            box.max_x_mil,
            box.max_y_mil,
            box.source,
            box.verified,
        )
    return check_archive_moves(
        baseline.evidence.archive,
        max_bytes=limit,
        expected_sha256=graph.provenance.archive_sha256 or "",
        scope=scope,
        project=graph.project.project_uuid,
        board=graph.project.board_uuid or "",
        primary=plan.target_pcb_doc.doc_uuid,
        kind=plan.target_pcb_doc.doc_type.value,
        version=plan.target_pcb_doc.doc_version,
        current=current,
        planned=tuple(
            Move(
                s.component_unique_id,
                _placement(s.before_x_mil, s.before_y_mil, s.before_side, s.before_angle_deg),
                _placement(s.target_x_mil, s.target_y_mil, s.target_side, s.target_angle_deg),
            )
            for s in plan.placements
        ),
        bounds=bounds,
        clearance_mil=clearance_mil,
        exported=True,
        effective={
            uid: x.footprint_uuid
            for uid, x in graph.components.items()
            if x.library_verified and x.footprint_uuid
        }
        if "pcb_check" in baseline.evidence.supplement
        else None,
    )
