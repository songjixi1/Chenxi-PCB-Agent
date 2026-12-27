"""确定性分层局部搜索。结果只含分析数据，无执行操作或审批。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from itertools import combinations, product
from math import dist, fsum, hypot

import contracts as c

from .constraints import SCALE, Box, Geometry, LayoutEvidence, Point, check_layout, envelope
from .layout_quality import LayoutQualityGate, LayoutQualityMetrics
from .topology import Topology, build_topology


@dataclass(frozen=True)
class ComponentTarget:
    designator: str
    value: str | None
    group: str | None
    before: Point | None
    target: Point | None
    side: str | None
    angle_deg: float | None
    locked: bool | None
    routed: bool | None
    distance_mil: float | None
    fixed_reasons: tuple[str, ...]
    geometry_status: str = "A_MISSING_SOURCE"
    courtyard_verified: bool = False


@dataclass(frozen=True)
class Metrics:
    mean_radius_mil: dict[str, float]
    origin_gap_mil: dict[str, float]
    envelope_gap_mil: dict[str, float] | None
    hpwl_mil: dict[str, float]
    internal_mil: float
    boundary_mil: float
    movement_mil: float
    moved: int
    preserved_fraction: float
    area_fraction: float | None
    cost: float | None
    interface_hpwl_mil: float | None = None
    objective_cost: float | None = None


@dataclass(frozen=True)
class LayoutPlan:
    graph_digest: str
    partition_digest: str
    status: str
    geometry_status: str
    blockers: tuple[str, ...]
    board_area_mil2: float | None
    routing_records: dict[str, int]
    topology: Topology
    components: dict[str, ComponentTarget]
    before: Metrics | None
    after: Metrics | None
    trials: int
    rejected: dict[str, int]
    accepted_costs: tuple[float, ...]
    courtyard_status: str = "UNKNOWN"
    geometry_audit_counts: dict[str, int] = field(default_factory=dict)
    preexisting_issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    before_quality: LayoutQualityMetrics | None = None
    after_quality: LayoutQualityMetrics | None = None


def _gap(x: Box, y: Box) -> float:
    # 重叠时用负的最小分离距离，区分刚好相接与继续挤入。
    dx, dy = max(x[0] - y[2], y[0] - x[2]), max(x[1] - y[3], y[1] - x[3])
    return (max(dx, dy) if max(dx, dy) < 0 else hypot(max(0, dx), max(0, dy))) / SCALE


def _measure(
    topology: Topology,
    geom: Geometry,
    points: dict[str, Point],
    boxes: dict[str, Box],
) -> Metrics:
    owners = {u: g.key for g in topology.groups for u in g.members}
    radius = {}
    origins = {}
    physical = {}
    for group in topology.groups:
        others = [u for u in group.members if u != group.anchor]
        radius[group.key] = fsum(dist(points[group.anchor], points[u]) for u in others) / max(
            1, len(others)
        )
        xs, ys = zip(*(points[u] for u in group.members), strict=True)
        origins[group.key] = min(xs), min(ys), max(xs), max(ys)
        if all(u in boxes for u in group.members):
            physical[group.key] = envelope([boxes[u] for u in group.members])
    gaps = {}
    real_gaps: dict[str, float] | None = {} if len(physical) == len(origins) else None
    for a, b in combinations(origins, 2):
        x, y = origins[a], origins[b]
        key = f"{a} ↔ {b}"
        gaps[key] = hypot(max(0, x[0] - y[2], y[0] - x[2]), max(0, x[1] - y[3], y[1] - x[3]))
        if real_gaps is not None:
            real_gaps[key] = _gap(physical[a], physical[b])
    estimates = {}
    internal = boundary = 0.0
    for link in topology.links:
        if not link.reliable or len(link.endpoints) < 2:
            continue
        xs, ys = zip(*(points[u] for u in link.endpoints), strict=True)
        length = max(xs) - min(xs) + max(ys) - min(ys)
        estimates[link.key] = length
        if not link.resource:
            if len({owners.get(u) for u in link.endpoints}) == 1:
                internal += length
            else:
                boundary += length
    moved = sum(points[u] != geom.origin[u] for u in points)
    movement = fsum(dist(points[u], geom.origin[u]) for u in sorted(points))
    fraction = None
    if geom.area_mil2 and len(boxes) == len(points):
        fraction = (
            sum((r - left) * (t - b) for left, b, r, t in boxes.values())
            / SCALE**2
            / geom.area_mil2
        )
    # 等效 mil 成本。超过 80 mil 的组间空隙不再奖励，避免无意义拉远。
    crowding = sum(max(0, 80 - gap) for gap in (real_gaps or {}).values())
    cost = (
        internal + boundary + 0.5 * fsum(radius.values()) + crowding + 0.25 * movement + 5 * moved
    )
    return Metrics(
        radius,
        gaps,
        real_gaps,
        estimates,
        internal,
        boundary,
        movement,
        moved,
        1 - moved / len(points),
        fraction,
        round(cost, 8) if real_gaps is not None else None,
    )


def _selection_cost(metrics: Metrics | None) -> float | None:
    if metrics is None:
        return None
    return metrics.objective_cost if metrics.objective_cost is not None else metrics.cost


def _with_quality_metrics(
    metrics: Metrics,
    points: dict[str, Point],
    quality: LayoutQualityGate | None,
    interface_weight: float,
) -> Metrics:
    if quality is None:
        return metrics
    interface = quality.interface_hpwl(points)
    objective = None
    if metrics.cost is not None:
        objective = round(metrics.cost + interface_weight * interface, 8)
    return replace(
        metrics,
        interface_hpwl_mil=interface,
        objective_cost=objective,
    )


def _improves(
    candidate: Metrics,
    current: Metrics,
    topology: Topology,
    critical_nets: tuple[str, ...] = (),
) -> bool:
    old, new = current.envelope_gap_mil, candidate.envelope_gap_mil
    candidate_cost = (
        candidate.objective_cost if candidate.objective_cost is not None else candidate.cost
    )
    current_cost = current.objective_cost if current.objective_cost is not None else current.cost
    return (
        candidate_cost is not None
        and current_cost is not None
        and candidate_cost < current_cost
        and candidate.internal_mil <= current.internal_mil
        and candidate.boundary_mil <= current.boundary_mil
        and all(candidate.mean_radius_mil[k] <= v for k, v in current.mean_radius_mil.items())
        and old is not None
        and new is not None
        and all(new[k] >= min(80, v) for k, v in old.items())
        and all(
            candidate.hpwl_mil[link.key] <= current.hpwl_mil[link.key]
            for link in topology.links
            if link.resource and link.key in current.hpwl_mil
        )
        and all(
            candidate.hpwl_mil[key] <= current.hpwl_mil[key]
            for key in critical_nets
            if key in current.hpwl_mil and key in candidate.hpwl_mil
        )
    )


def optimize_layout(
    graph: c.UnifiedCircuitGraph,
    partition: c.ModulePartitionResult,
    *,
    anchor_value: str | None = None,
    evidence: LayoutEvidence | None = None,
    quality: LayoutQualityGate | None = None,
    critical_nets: Iterable[str] | None = None,
    interface_weight: float = 0.0,
    max_shift_mil: float = 150.0,
) -> LayoutPlan:
    """计算只读候选。未知板级证据直接关闭搜索，未知单件状态冻结该件。"""
    if interface_weight < 0:
        raise ValueError("接口网络权重不得为负")
    if max_shift_mil <= 0:
        raise ValueError("最大位移必须为正")
    if interface_weight > 0 and quality is None:
        raise ValueError("启用接口网络目标必须提供质量门禁")
    effective = evidence or LayoutEvidence(graph.graph_digest)
    topology = build_topology(graph, partition, anchor_value)
    checks = check_layout(graph, topology, effective)
    preserve = effective.baseline_policy == "preserve"
    critical = tuple(sorted(set(critical_nets or ())))
    geom = checks.geometry
    points = geom.origin.copy()
    before = None
    if graph.components.keys() == points.keys() and points:
        before = _measure(topology, geom, points, geom.boxes)
    if critical and before is not None:
        missing = [key for key in critical if key not in before.hpwl_mil]
        if missing:
            raise ValueError(f"关键网络不在可靠布局估算内：{missing}")
    before_quality = quality.metrics(points) if quality is not None else None
    if before is not None:
        before = _with_quality_metrics(before, points, quality, interface_weight)
    current = before
    owners = {u: g.key for g in topology.groups for u in g.members}
    trials = 0
    rejected: Counter[str] = Counter()
    history: list[float] = []
    if not checks.blockers and current is not None and current.cost is not None:
        # 先整组平移，再微调外围件。八邻域固定顺序，同分保留先到者。
        units = [g.members for g in topology.groups]
        units += [(u,) for g in topology.groups for u in g.members if u != g.anchor]
        # 5 mil 以下按二进制细化，避免在边界前留出无法再探索的 2～4 mil。
        for step in (80, 40, 20, 10, 5, 4, 2, 1):
            for unit in units:
                if any(u in checks.fixed for u in unit):
                    continue
                best = current
                assert best is not None
                best_cost = _selection_cost(best)
                assert best_cost is not None
                chosen = points
                for dx, dy in product((-step, 0, step), repeat=2):
                    if dx == dy == 0:
                        continue
                    trials += 1
                    candidate = points.copy()
                    for u in unit:
                        x, y = points[u]
                        candidate[u] = round(x + dx, 4), round(y + dy, 4)
                    if any(dist(geom.origin[u], candidate[u]) > max_shift_mil for u in unit):
                        rejected[f"超过 {max_shift_mil:g} mil 位移上限"] += 1
                        continue
                    boxes = geom.translated(candidate)
                    moved_candidate = {u for u in candidate if candidate[u] != geom.origin[u]}
                    check_set = moved_candidate if preserve else set(candidate)
                    issues = geom.violations(candidate, check_set)
                    if issues:
                        rejected[issues[0]] += 1
                        continue
                    score = _measure(topology, geom, candidate, boxes)
                    score = _with_quality_metrics(score, candidate, quality, interface_weight)
                    if not _improves(score, current, topology, critical):
                        rejected["没有满足非退化条件的改善"] += 1
                        continue
                    score_cost = _selection_cost(score)
                    if score_cost is None or score_cost >= best_cost:
                        continue
                    if quality is not None:
                        new_defects = quality.new_defects(candidate)
                        if new_defects:
                            rejected[f"质量门禁新引入：{new_defects[0]}"] += 1
                            continue
                    best_cost = score_cost
                    chosen, best = candidate, score
                if chosen is not points:
                    assert best is not None
                    points, current = chosen, best
                    history.append(best_cost)
        if history:
            final_moved = {u for u in points if points[u] != geom.origin[u]}
            final_issues = geom.violations(points, final_moved if preserve else set(points))
            final_boxes = geom.translated(points)
            final_metrics = _measure(topology, geom, points, final_boxes)
            final_metrics = _with_quality_metrics(final_metrics, points, quality, interface_weight)
            if final_issues or final_metrics != current:
                raise ValueError("最终布局复算不一致")
    after_quality = quality.metrics(points) if quality is not None else None
    blockers = list(checks.blockers)
    status = "NO_FEASIBLE_PLAN"
    if history:
        status = "CANDIDATE_ONLY"
    elif not blockers:
        if trials:
            status = "NO_IMPROVEMENT"
        else:
            blockers.append("BLOCKED 所有搜索单元均受保护")
    components = {}
    for u, item in sorted(graph.components.items()):
        p = graph.pcb_placements.get(u)
        comp_geom_status = checks.geometry_audit.get(u, "A_MISSING_SOURCE")
        components[u] = ComponentTarget(
            item.designator,
            item.value,
            owners.get(u),
            geom.origin.get(u),
            points.get(u),
            p.side.value if p else None,
            p.angle_deg if p else None,
            p.locked if p else None,
            p.routed if p else None,
            dist(geom.origin[u], points[u]) if p else None,
            tuple(checks.fixed.get(u, [])),
            comp_geom_status,
            comp_geom_status == "E_COMPLETE",
        )
    geometry_status = (
        "PASS"
        if not checks.blockers
        else ("BLOCKED" if any(s.startswith("BLOCKED") for s in checks.blockers) else "UNKNOWN")
    )
    audit_counts = dict(sorted(Counter(checks.geometry_audit.values()).items()))
    return LayoutPlan(
        graph_digest=graph.graph_digest,
        partition_digest=partition.partition_digest,
        status=status,
        geometry_status=geometry_status,
        blockers=tuple(blockers),
        board_area_mil2=geom.area_mil2,
        routing_records=checks.records,
        topology=topology,
        components=components,
        before=before,
        after=current,
        trials=trials,
        rejected=dict(sorted(rejected.items())),
        accepted_costs=tuple(history),
        courtyard_status=checks.courtyard_status,
        geometry_audit_counts=audit_counts,
        preexisting_issues=tuple(checks.preexisting_issues),
        warnings=tuple(checks.warnings),
        before_quality=before_quality,
        after_quality=after_quality,
    )
