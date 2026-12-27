"""案例 A 副本重开对照。只读对照没有执行预期，不能生成执行结论。"""

from dataclasses import dataclass
from fractions import Fraction

import contracts as c
from eda_agent.eda_adapter.content import design_digest
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.graph_diff import diff

from .binding import Binding
from .drc_readback import compare_drc
from .inspection import Inspection, inspect_capture
from .move_digest import MoveScope, move_digest
from .move_preflight import Placement
from .readback import CheckKey, Observation


@dataclass(frozen=True)
class Comparison:
    report: c.GraphDiffReport
    observations: tuple[Observation, ...]
    blockers: tuple[str, ...]


def _archive(data: Inspection, allowed: set[str]) -> str:
    """只在主板指定图元上剔除 x、y。保留全部其他字段、其他文档和删除记录。"""
    snapshot = inspect_export(data.evidence.archive, max_bytes=64 << 20)
    graph = data.graph
    if (
        snapshot.archive_sha256 != graph.provenance.archive_sha256
        or snapshot.design_digest != data.design_digest
        or {d.uuid: d.version for d in snapshot.documents} != data.versions
        or c.canonical_digest(graph) != graph.graph_digest
    ):
        raise ValueError("读回归档、版本或图摘要不一致")
    reconstructed = inspect_capture(
        data.evidence,
        graph.project.project_uuid,
        c.GraphLoadOptions(
            expected_board_uuid=graph.project.board_uuid,
            expected_primary_pcb_doc_uuid=graph.project.primary_pcb_doc_uuid,
            include_routing_primitives=True,
        ),
    )
    if reconstructed.graph.model_copy(update={"captured_at": graph.captured_at}) != graph:
        raise ValueError("复算图与归档及实测证据不符")
    rows = []
    found = set()
    for doc in snapshot.documents:
        hashes = []
        for atom in (*doc.records, *doc.tombstones):
            if (
                doc.uuid == graph.project.primary_pcb_doc_uuid
                and atom.kind == "COMPONENT"
                and atom.local_id in allowed
            ):
                if not atom.move_context or atom.local_id in found:
                    raise ValueError("移动图元缺少唯一可比坐标")
                hashes.append(atom.move_context)
                found.add(atom.local_id)
            elif (
                doc.uuid == graph.project.primary_pcb_doc_uuid
                and atom.kind == "ATTR"
                and not atom.deleted
                and atom.move_context is not None
                and atom.data.get("parentId") in allowed
            ):
                hashes.append(atom.move_context)
            else:
                hashes.append(atom.content_hash)
        rows.append((doc.head.content_hash, hashes))
    if found != allowed:
        raise ValueError("归档缺少目标封装")
    return design_digest(rows)


def _targets(
    before: Inspection, scope: MoveScope, binding: Binding
) -> dict[str, tuple[str, Placement]]:
    project = before.graph.project
    if (
        scope.project == project.project_uuid
        or scope.plan_id != binding.plan_id
        or move_digest(scope) != binding.plan_hash
        or (binding.copy_project, binding.copy_board, binding.copy_host)
        != (project.project_uuid, project.board_uuid, project.primary_pcb_doc_uuid)
        or binding.copy_graph != before.design_digest
        or binding.copy_sha256 != before.graph.provenance.archive_sha256
        or dict(binding.copy_versions) != before.versions
        or binding.preservation not in ("VERIFIED_PRESERVED", "REMAPPED")
    ):
        raise ValueError("副本读回基线与已登记计划不符")
    indexed = {t.operation: t for t in binding.targets if t.operation is not None}
    if (
        len(binding.targets) != len(before.graph.components)
        or {t.copy.uid for t in binding.targets} != before.graph.components.keys()
        or {t.source.uid for t in binding.targets if t.operation is None} != scope.protected
        or len(binding.targets) != len(scope.protected) + len(scope.steps)
        or indexed.keys() != {s.operation_id for s in scope.steps}
    ):
        raise ValueError("绑定的移动集或保护集不完整")
    result = {}
    for step in scope.steps:
        target = indexed[step.operation_id]
        if (
            target.source.uid != step.move.uid
            or target.source.primitive != step.primitive_id
            or target.source.footprint != step.footprint_id
            or target.source.state.placement != step.move.before
            or target.copy.state != target.source.state
            or step.move.after == step.move.before
            or target.copy.state.routed is not False
            or target.copy.state.locked is not False
        ):
            raise ValueError("源操作与副本绑定不一致")
        result[target.copy.uid] = (step.operation_id, step.move.after)
    for t in binding.targets:
        p = before.graph.pcb_placements.get(t.copy.uid)
        if (
            not p
            or p.primitive_id != t.copy.primitive
            or p.doc_uuid != binding.copy_host
            or p.locked is not t.copy.state.locked
            or p.routed is not t.copy.state.routed
            or before.graph.components[t.copy.uid].footprint_uuid != t.copy.footprint
            or not _matches(p, t.copy.state.placement, False)
        ):
            raise ValueError("写前封装与副本绑定不一致")
    return result


def _matches(place: c.PcbPlacement, end: Placement, moving: bool) -> bool:
    return (
        place.side.value == end.side
        and place.angle_deg == end.angle
        and all(
            abs(Fraction(str(x)) - Fraction(str(y))) <= (Fraction(1, 10000) if moving else 0)
            for x, y in ((place.x_mil, end.x_mil), (place.y_mil, end.y_mil))
        )
    )


def _expected(graph: c.UnifiedCircuitGraph, uid: str, end: Placement) -> c.VerificationExpectation:
    place = graph.pcb_placements[uid]
    ref = c.ScopedObjectRef(
        project_uuid=graph.project.project_uuid,
        doc_uuid=place.doc_uuid,
        object_type="PCB_FOOTPRINT",
        local_id=place.primitive_id,
    )
    return c.VerificationExpectation(
        target_scope_key=ref,
        checks=[
            c.ExpectedFieldCheck(
                field_name="x_mil", expected_value=end.x_mil, tolerance_mil=c.GEOMETRY_TOLERANCE_MIL
            ),
            c.ExpectedFieldCheck(
                field_name="y_mil", expected_value=end.y_mil, tolerance_mil=c.GEOMETRY_TOLERANCE_MIL
            ),
            c.ExpectedFieldCheck(field_name="angle_deg", expected_value=end.angle, tolerance_mil=0),
            c.ExpectedFieldCheck(
                field_name="side", expected_value=end.side, is_identity_or_net=True
            ),
        ],
    )


def compare_reopen(
    before: Inspection,
    after: Inspection,
    *,
    scope: MoveScope | None = None,
    binding: Binding | None = None,
) -> Comparison:
    """只比较同一工程的两次独立实读。有绑定时，预期来自计划、位置来自副本。"""
    a, b = before.graph, after.graph
    host = a.project.primary_pcb_doc_uuid
    board = a.project.board_uuid
    if (
        not board
        or not host
        or a.project != b.project
        or not before.evidence.session
        or not after.evidence.session
        or before.evidence.session == after.evidence.session
    ):
        raise ValueError("重开读回必须来自同一板卡的不同会话")
    if (scope is None) != (binding is None):
        raise ValueError("计划与副本绑定必须同时提供")
    moves = _targets(before, scope, binding) if scope and binding else {}
    expected = [_expected(a, uid, end) for uid, (_, end) in moves.items()]
    purpose = c.DiffPurpose.EXECUTION_READBACK if moves else c.DiffPurpose.CROSS_VERSION
    report = diff(a, b, purpose, expected or None)
    drc = compare_drc(before, after)
    report = report.model_copy(update={"erc_drc_comparison": drc})
    errors = []
    if drc.unknown_violations:
        errors.append("原生检查缺证或覆盖范围变化")
    if drc.new_violations or drc.resolved_violations:
        errors.append("原生违规对象或规则变化")
    if report.unexpected_changes or report.new_issues or report.routing_primitive_diffs:
        errors.append("存在计划外变化、新问题或布线差异")
    if report.missing_data_items or report.incomparable_items:
        errors.append("图差异缺证或存在不可比项")
    if (
        not report.identity_alignment
        or any(not item.verified for item in report.identity_alignment)
        or a.components != b.components
        or a.cross_doc_identity != b.cross_doc_identity
        or a.pcb_placements.keys() != b.pcb_placements.keys()
    ):
        errors.append("身份对齐未核实或组件引用漂移")
    if {k: v for k, v in before.versions.items() if k != host} != {
        k: v for k, v in after.versions.items() if k != host
    }:
        errors.append("非目标文档版本变化")
    allowed = {a.pcb_placements[uid].primitive_id for uid in moves}
    if _archive(before, allowed) != _archive(after, allowed):
        errors.append("归档出现许可坐标之外的内容变化")
    if moves:
        deltas = {
            a.pcb_placements[uid].primitive_id: (
                Fraction(str(end.x_mil)) - Fraction(str(a.pcb_placements[uid].x_mil)),
                Fraction(str(end.y_mil)) - Fraction(str(a.pcb_placements[uid].y_mil)),
            )
            for uid, (_, end) in moves.items()
        }
        bsnap = inspect_export(before.evidence.archive, max_bytes=64 << 20)
        asnap = inspect_export(after.evidence.archive, max_bytes=64 << 20)
        bhost = next(d for d in bsnap.documents if d.uuid == host)
        ahost = next(d for d in asnap.documents if d.uuid == host)
        battrs = {
            r.local_id: r.data
            for r in bhost.records
            if r.kind == "ATTR" and r.move_context is not None and r.data.get("parentId") in deltas
        }
        aattrs = {
            r.local_id: r.data
            for r in ahost.records
            if r.kind == "ATTR" and r.move_context is not None and r.data.get("parentId") in deltas
        }
        if battrs.keys() != aattrs.keys():
            errors.append("移动器件的子属性记录集合变化")
        else:
            for lid, bdata in battrs.items():
                adata = aattrs[lid]
                dx, dy = deltas[str(bdata["parentId"])]
                actual_dx = Fraction(str(adata["x"])) - Fraction(str(bdata["x"]))
                actual_dy = Fraction(str(adata["y"])) - Fraction(str(bdata["y"]))
                if (actual_dx, actual_dy) not in ((0, 0), (dx, dy)) and any(
                    abs(v) > Fraction(1, 10000) for v in (actual_dx - dx, actual_dy - dy)
                ):
                    errors.append("移动器件的子属性坐标发生非预期漂移")
    fields = {
        (e.target_scope_key.local_id, v.field_name): v.expected_value
        for e in expected
        for v in e.checks
    }
    checks = report.expected_vs_actual or []
    if (
        len(checks) != len(fields)
        or {(v.target_ref.local_id, v.field_name): v.expected_value for v in checks} != fields
        or any(
            not v.comparable
            or v.matches is not True
            or v.target_ref.doc_uuid != host
            or v.target_ref.project_uuid != a.project.project_uuid
            for v in checks
        )
    ):
        errors.append("移动预期缺失、不可比或实测不符")
    for uid, (_, end) in moves.items():
        start = a.pcb_placements[uid]
        actual = b.pcb_placements.get(uid)
        if actual and any(
            (source == target) != (source == result)
            for source, target, result in (
                (start.x_mil, end.x_mil, actual.x_mil),
                (start.y_mil, end.y_mil, actual.y_mil),
            )
        ):
            errors.append("目标未发生预期移动或未计划的坐标轴发生漂移")
    observations = []

    def observe(operation: str, kind: str, local: str, field: str, value: bool | None) -> None:
        observations.append(
            Observation(
                CheckKey(operation, host or "", kind, local, field), value is not None, value
            )
        )

    coverage = all(
        g.components.keys() == g.pcb_placements.keys()
        and g.coverage.entities_matched == g.coverage.entities_total == len(g.components) > 0
        and not (
            g.coverage.identities_unresolved
            or g.coverage.pins_excluded
            or g.coverage.pads_excluded
            or g.coverage.missing_items
            or g.provenance.source_conflicts
        )
        and all(cmp.library_verified for cmp in g.components.values())
        and g.pads
        and g.pins
        and all(p.resolved_net is not None and not p.geometry_conflict for p in g.pins.values())
        and all(p.pcb_net is not None and len(p.matched_pin_keys) == 1 for p in g.pads.values())
        for g in (a, b)
    )
    observe("board", "HOST_PCB", board, "coverage", coverage)
    observe(
        "board",
        "HOST_PCB",
        board,
        "networks",
        a.nets == b.nets
        and a.pins == b.pins
        and a.pads == b.pads
        and a.local_wires == b.local_wires,
    )
    observe(
        "board",
        "HOST_PCB",
        board,
        "routing",
        None
        if a.pcb_routing_primitives is None or b.pcb_routing_primitives is None
        else a.pcb_routing_primitives == b.pcb_routing_primitives
        and a.pcb_routing_summary == b.pcb_routing_summary,
    )
    observe(
        "board",
        "HOST_PCB",
        board,
        "outline",
        None
        if not (a.pcb_routing_summary.outline_verified and b.pcb_routing_summary.outline_verified)
        else a.pcb_routing_summary.board_outline_mil == b.pcb_routing_summary.board_outline_mil,
    )
    for uid, p in sorted(a.pcb_placements.items()):
        q = b.pcb_placements.get(uid)
        operation = moves[uid][0] if uid in moves else "protect"
        ident = bool(
            q
            and q.component_unique_id == p.component_unique_id == uid
            and q.doc_uuid == p.doc_uuid == host
            and q.primitive_id == p.primitive_id
            and a.components.get(uid) == b.components.get(uid)
        )
        identity_known = (
            a.components[uid].library_verified
            and uid in b.components
            and b.components[uid].library_verified
        )
        observe(
            operation,
            "COMPONENT",
            p.primitive_id,
            "identity",
            None if ident and not identity_known else ident,
        )
        observe(
            operation,
            "COMPONENT",
            p.primitive_id,
            "locked",
            None if not q or p.locked is None or q.locked is None else q.locked == p.locked,
        )
        observe(
            operation,
            "COMPONENT",
            p.primitive_id,
            "placement",
            None if not q else _matches(q, moves[uid][1], True) if uid in moves else q == p,
        )
        old = {k: v for k, v in a.pads.items() if v.component_unique_id == uid}
        new = {k: v for k, v in b.pads.items() if v.component_unique_id == uid}
        observe(operation, "COMPONENT", p.primitive_id, "pads", old == new if old and new else None)
    if any(item.matches is not True for item in observations):
        errors.append("逐件或整板检查缺证或不相符")
    return Comparison(report, tuple(observations), tuple(errors))
