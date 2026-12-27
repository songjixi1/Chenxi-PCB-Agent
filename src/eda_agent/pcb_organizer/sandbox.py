"""离线研究轨道：分层几何约束、焊盘级 HPWL 评价、假设检验与多策略局部搜索。

双轨隔离边界：
- 本模块仅运行于离线研究轨道，绝不生成 TypedOperation、不触发审批、不接触真实 EDA 写入。
- 固定件与可移动件严格分离；未知几何件禁止移动并对其采用双朝向保守静止保护区。
- 既有基线问题（板边探出、紧凑 AABB 重叠、无关网表冲突）单列记录、禁止新增或恶化，不再全板连坐。
- UNKNOWN（如缺 Courtyard）绝不伪装为已通过，所有候选强制输出动态计算的“已排除碰撞 / 未验证净距 / 写入资格”三清单。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations, product
from math import dist, fsum, hypot
from typing import Any

import contracts as c

from .constraints import SCALE, Box, Plane, _board, _outward_ticks, envelope
from .topology import Topology, build_topology

Point = tuple[float, float]


@dataclass(frozen=True)
class PadState:
    pad_key: str
    pad_id: str
    pad_number: str
    net_name: str
    local_x: float
    local_y: float
    local_box: tuple[float, float, float, float]
    through_hole: bool


@dataclass(frozen=True)
class ComponentGeom:
    uid: str
    designator: str
    value: str | None
    side: str
    angle_deg: float
    origin: Point
    local_body: tuple[float, float, float, float] | None
    local_full: tuple[float, float, float, float] | None
    local_courtyard: tuple[float, float, float, float] | None
    pads: tuple[PadState, ...]
    live_pad_centers: dict[str, Point]
    conservative_static_box: Box | None
    through_hole: bool
    projection_verified: bool
    default_fixed: bool
    fixed_reasons: tuple[str, ...]


@dataclass(frozen=True)
class SafetyDisclosure:
    """强制透明三清单：全部数据由实时计算动态生成，绝不硬编码、绝不把 UNKNOWN 伪装成已通过。"""

    excluded_collisions: tuple[str, ...]
    unverified_clearances: tuple[str, ...]
    write_eligibility: str


@dataclass(frozen=True)
class Pose:
    x_mil: float
    y_mil: float
    angle_deg: float


@dataclass(frozen=True)
class LayoutMetrics:
    pad_metric_grade: str
    evaluated_signal_net_count: int
    evaluated_signal_pad_count: int
    pad_internal_hpwl_mil: float
    pad_boundary_hpwl_mil: float
    pad_total_hpwl_mil: float
    origin_internal_hpwl_mil: float
    origin_boundary_hpwl_mil: float
    origin_total_hpwl_mil: float
    mean_radius_mil: dict[str, float]
    avg_mean_radius_mil: float
    # 通道外围相对位置一致性偏差（基于同构通道的相对位移自动/按配置计算，不特化位号）
    relative_consistency_dev_mil: float
    min_group_origin_gap_mil: float
    moved_count: int
    total_movement_mil: float
    rotated_count: int
    net_pad_hpwl_mil: dict[str, float]
    net_origin_hpwl_mil: dict[str, float]


@dataclass(frozen=True)
class LayoutStrategy:
    name: str
    description: str
    weight_pad_internal: float = 1.0
    weight_pad_boundary: float = 1.0
    weight_radius: float = 0.5
    weight_consistency: float = 0.35
    weight_movement: float = 0.15
    weight_moved_count: float = 4.0
    weight_overlap_penalty: float = 0.0
    allow_orthogonal_rotation: bool = False
    max_shift_mil: float = 160.0
    clearance_pad_mil: float = 8.0
    clearance_body_mil: float = 6.0
    clearance_board_mil: float = 12.0
    extra_fixed_uids: frozenset[str] = field(default_factory=frozenset)
    movable_uids: frozenset[str] | None = None
    require_no_total_hpwl_degradation: bool = False
    forbid_any_net_degradation: bool = False
    per_net_weights: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class HypothesisResult:
    label: str
    accepted: bool
    violations: tuple[str, ...]
    origin_hpwl_delta_mil: float
    pad_hpwl_delta_mil: float
    pad_internal_delta_mil: float
    pad_boundary_delta_mil: float
    worsened_nets_count: int
    improved_nets_count: int
    resolved_top_overlaps: tuple[str, ...]
    net_deltas: dict[str, dict[str, float]]
    engineering_feedback: str
    before: LayoutMetrics
    after: LayoutMetrics
    disclosure: SafetyDisclosure


@dataclass(frozen=True)
class MoveRecord:
    uid: str
    designator: str
    group: str | None
    before: Pose
    after: Pose
    distance_mil: float
    rotated: bool
    reason: str


@dataclass(frozen=True)
class SandboxCandidate:
    strategy: LayoutStrategy
    status: str
    cost_before: float
    cost_after: float
    before: LayoutMetrics
    after: LayoutMetrics
    moves: tuple[MoveRecord, ...]
    worsened_nets_count: int
    improved_nets_count: int
    net_pad_deltas: dict[str, float]
    resolved_top_overlaps: tuple[str, ...]
    trials: int
    accepted_steps: int
    rejected_counts: dict[str, int]
    disclosure: SafetyDisclosure
    pros: tuple[str, ...]
    cons: tuple[str, ...]
    recommendation: str


def _rotate_pt(x: float, y: float, angle_deg: float) -> Point:
    turns = int(angle_deg % 360 / 90)
    rx, ry = x, y
    for _ in range(turns):
        rx, ry = -ry, rx
    return rx, ry


def _project_local_box(local_box: tuple[float, float, float, float], pose: Pose) -> Box:
    x0, y0, x1, y1 = local_box
    a, b = _rotate_pt(x0, y0, pose.angle_deg)
    c_x, d_y = _rotate_pt(x1, y1, pose.angle_deg)
    min_x = pose.x_mil + min(a, c_x)
    max_x = pose.x_mil + max(a, c_x)
    min_y = pose.y_mil + min(b, d_y)
    max_y = pose.y_mil + max(b, d_y)
    return (
        _outward_ticks(min_x, upper=False),
        _outward_ticks(min_y, upper=False),
        _outward_ticks(max_x, upper=True),
        _outward_ticks(max_y, upper=True),
    )


def _conservative_bottom_union_box(
    local_full: tuple[float, float, float, float], x_mil: float, y_mil: float, angle_deg: float
) -> Box:
    """对未经客户端独立回读的底层镜像器件，取镜像与非镜像双朝向的外接并集作为保守静止保护区。"""
    x0, y0, x1, y1 = local_full
    boxes = [
        _project_local_box((x0, y0, x1, y1), Pose(x_mil, y_mil, angle_deg)),
        _project_local_box((x0, -y1, x1, -y0), Pose(x_mil, y_mil, angle_deg)),
    ]
    return envelope(boxes)


def _overlap_depth(a: Box, b: Box) -> int:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    if ox > 0 and oy > 0:
        return min(ox, oy)
    return 0


def _signed_gap_mil(a: Box, b: Box) -> float:
    dx = max(a[0] - b[2], b[0] - a[2])
    dy = max(a[1] - b[3], b[1] - a[3])
    if max(dx, dy) < 0:
        return round(max(dx, dy) / SCALE, 4)
    return round(hypot(max(0, dx), max(0, dy)) / SCALE, 4)


def _near(a: Box, b: Box, gap: int) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0] or a[3] + gap < b[1] or b[3] + gap < a[1])


def _inside_planes(planes: list[Plane], box: Box, gap: int) -> bool:
    left, bottom, right, top = box
    return not any(
        a * (left if a > 0 else right) + k * (bottom if k > 0 else top) + d
        <= gap * (abs(a) + abs(k))
        for a, k, d in planes
    )


class SandboxWorkspace:
    """承载真实单板的离线研究几何与拓扑状态，所有统计与披露均动态计算，零工程位号硬编码。"""

    def __init__(
        self,
        graph: c.UnifiedCircuitGraph,
        partition: c.ModulePartitionResult,
        pcb_check: dict[str, Any],
        *,
        anchor_value: str | None = None,
        live_bottom_pads: dict[str, list[dict[str, Any]]] | None = None,
        prohibited_regions: tuple[tuple[float, float, float, float], ...] = (),
        extra_fixed_designators: frozenset[str] = frozenset(),
        symmetry_group_pairs: tuple[tuple[str, str], ...] | None = None,
    ) -> None:
        self.graph = graph
        self.partition = partition
        self.topology: Topology = build_topology(graph, partition, anchor_value)
        self.planes, self.board_area_mil2 = _board(graph.pcb_routing_summary)
        self.shapes: dict[str, dict[str, Any]] = {
            r["uuid"]: r["result"] for r in pcb_check["footprints"]
        }
        self.courtyard_count = sum(
            1 for s in self.shapes.values() if s.get("courtyardBBox") is not None
        )
        self.prohibited_regions: tuple[Box, ...] = tuple(
            (
                _outward_ticks(x0, upper=False),
                _outward_ticks(y0, upper=False),
                _outward_ticks(x1, upper=True),
                _outward_ticks(y1, upper=True),
            )
            for x0, y0, x1, y1 in prohibited_regions
        )
        self.owners: dict[str, str] = {u: g.key for g in self.topology.groups for u in g.members}
        live_map = live_bottom_pads or {}

        self.components: dict[str, ComponentGeom] = {}
        self.base_poses: dict[str, Pose] = {}
        for uid, item in sorted(graph.components.items()):
            place = graph.pcb_placements[uid]
            self.base_poses[uid] = Pose(place.x_mil, place.y_mil, place.angle_deg)
            shape = self.shapes[item.footprint_uuid or ""]
            bb, fb, cb = shape.get("bodyBBox"), shape.get("fullBBox"), shape.get("courtyardBBox")
            local_body = (
                (float(bb["minX"]), float(bb["minY"]), float(bb["maxX"]), float(bb["maxY"]))
                if isinstance(bb, dict)
                else None
            )
            local_full = (
                (float(fb["minX"]), float(fb["minY"]), float(fb["maxX"]), float(fb["maxY"]))
                if isinstance(fb, dict)
                else None
            )
            local_cy = (
                (float(cb["minX"]), float(cb["minY"]), float(cb["maxX"]), float(cb["maxY"]))
                if isinstance(cb, dict)
                else None
            )

            pad_by_id = {p.pad_id: p for p in graph.pads.values() if p.component_unique_id == uid}
            pads_list: list[PadState] = []
            drilled = False
            for raw_pad in shape["pads"]:
                pid = raw_pad["padId"]
                ent = pad_by_id[pid]
                is_th = any(k in raw_pad for k in ("holeType", "holeDiameter", "slotSize"))
                if is_th:
                    drilled = True
                pb = raw_pad["bbox"]
                pads_list.append(
                    PadState(
                        pad_key=ent.pad_key,
                        pad_id=pid,
                        pad_number=str(raw_pad["padNumber"]),
                        net_name=ent.pcb_net or "",
                        local_x=float(raw_pad["x"]),
                        local_y=float(raw_pad["y"]),
                        local_box=(
                            float(pb["minX"]),
                            float(pb["minY"]),
                            float(pb["maxX"]),
                            float(pb["maxY"]),
                        ),
                        through_hole=is_th,
                    )
                )

            proj_ok = place.side == c.BoardSide.TOP and place.angle_deg % 90 == 0
            live_centers: dict[str, Point] = {}
            if place.primitive_id in live_map:
                for lp in live_map[place.primitive_id]:
                    raw_id = str(lp.get("id", ""))
                    if raw_id.startswith(place.primitive_id):
                        short_pid = raw_id[len(place.primitive_id) :]
                        if short_pid in pad_by_id:
                            live_centers[pad_by_id[short_pid].pad_key] = (
                                float(lp["x"]),
                                float(lp["y"]),
                            )

            reasons: list[str] = []
            if not proj_ok:
                reasons.append(f"{place.side.value}镜像/非正交固定保护")
            if drilled:
                reasons.append("通孔器件")
            if place.locked is True:
                reasons.append("已锁定")
            if uid in self.topology.external:
                reasons.append("多通道共享外部锚点")
            if item.designator in extra_fixed_designators:
                reasons.append("策略指定固定件")
            if uid in self.topology.protected:
                reasons.append(self.topology.protected[uid])

            static_box: Box | None = None
            if local_full is not None:
                if proj_ok:
                    static_box = _project_local_box(local_full, self.base_poses[uid])
                else:
                    static_box = _conservative_bottom_union_box(
                        local_full, place.x_mil, place.y_mil, place.angle_deg
                    )
            if (
                proj_ok
                and static_box is not None
                and not _inside_planes(self.planes, static_box, 0)
            ):
                if "板边/圆角探出件" not in reasons:
                    reasons.append("板边/圆角探出件")

            self.components[uid] = ComponentGeom(
                uid=uid,
                designator=item.designator,
                value=item.value,
                side=place.side.value,
                angle_deg=place.angle_deg,
                origin=(place.x_mil, place.y_mil),
                local_body=local_body,
                local_full=local_full,
                local_courtyard=local_cy,
                pads=tuple(pads_list),
                live_pad_centers=live_centers,
                conservative_static_box=static_box,
                through_hole=drilled,
                projection_verified=proj_ok,
                default_fixed=bool(reasons),
                fixed_reasons=tuple(dict.fromkeys(reasons)),
            )

        # 动态识别同构通道配对（绝不硬编码任何器件位号）
        self.consistency_pairs: tuple[tuple[str, str], ...] = (
            symmetry_group_pairs
            if symmetry_group_pairs is not None
            else self._infer_isomorphic_group_pairs()
        )

        # 精确区分纯顶层 fullBBox 重叠对 与 含底层双朝向保守保护框的总重叠对
        self.base_full_boxes = self._all_full_boxes(self.base_poses)
        self.base_body_boxes = self._all_body_boxes(self.base_poses)
        self.base_pad_boxes = self._all_pad_boxes(self.base_poses)
        self.base_full_overlaps: dict[tuple[str, str], int] = {}
        self.base_top_full_overlaps: dict[tuple[str, str], int] = {}
        self.base_body_overlaps: dict[tuple[str, str], int] = {}
        for u, v in combinations(sorted(self.components), 2):
            fu, fv = self.base_full_boxes.get(u), self.base_full_boxes.get(v)
            if fu and fv:
                depth = _overlap_depth(fu, fv)
                if depth > 0:
                    self.base_full_overlaps[(u, v)] = depth
                    if (
                        self.components[u].projection_verified
                        and self.components[v].projection_verified
                    ):
                        self.base_top_full_overlaps[(u, v)] = depth
            bu, bv = self.base_body_boxes.get(u), self.base_body_boxes.get(v)
            if bu and bv:
                depth = _overlap_depth(bu, bv)
                if depth > 0:
                    self.base_body_overlaps[(u, v)] = depth

        self.reliable_links = [
            link for link in self.topology.links if link.reliable and len(link.endpoints) >= 2
        ]
        self.signal_links = [link for link in self.reliable_links if not link.resource]
        self.evaluated_signal_pad_keys: frozenset[str] = frozenset(
            pk for link in self.signal_links for pk in self.graph.nets[link.key].pad_keys
        )
        self.verified_pad_count = sum(
            len(comp.pads) if comp.projection_verified else len(comp.live_pad_centers)
            for comp in self.components.values()
        )
        self.unprojected_components = tuple(
            sorted(
                comp.designator for comp in self.components.values() if not comp.projection_verified
            )
        )
        self.missing_pad_components = tuple(
            sorted(
                comp.designator
                for comp in self.components.values()
                if not comp.projection_verified and len(comp.live_pad_centers) < len(comp.pads)
            )
        )
        self.pad_metric_grade = (
            "VERIFIED_ALL_PADS" if not self.missing_pad_components else "DEGRADED_ORIGIN_FALLBACK"
        )
        self.base_prohibited_pad_hits: dict[str, int] = {
            u: self._prohibited_pad_hits(self.base_pad_boxes.get(u, ()), 0) for u in self.components
        }
        self.base_metrics = self.measure(self.base_poses)

    def _infer_isomorphic_group_pairs(self) -> tuple[tuple[str, str], ...]:
        """按封装组成与 Y 坐标邻近自动配对同构通道，完全不依赖任何器件位号。"""
        by_sig: dict[tuple[str, ...], list[str]] = {}
        for g in self.topology.groups:
            sig = tuple(sorted(self.graph.components[u].footprint_uuid or "" for u in g.members))
            by_sig.setdefault(sig, []).append(g.key)
        pairs: list[tuple[str, str]] = []
        group_map = {g.key: g for g in self.topology.groups}
        for keys in by_sig.values():
            if len(keys) < 2:
                continue
            # 按锚点 Y 排序，相邻 Y 组成左右对照对
            ordered = sorted(
                keys,
                key=lambda k: (
                    round(self.base_poses[group_map[k].anchor].y_mil / 200.0),
                    self.base_poses[group_map[k].anchor].x_mil,
                ),
            )
            for i in range(0, len(ordered) - 1, 2):
                pairs.append((ordered[i], ordered[i + 1]))
        return tuple(pairs)

    def _resolve_uid(self, key: str) -> str:
        if key in self.components:
            return key
        match = next((u for u, comp in self.components.items() if comp.designator == key), "")
        if not match:
            raise ValueError(f"未知器件标识: {key}")
        return match

    def _pad_center(self, comp: ComponentGeom, pad: PadState, pose: Pose) -> Point:
        if comp.projection_verified:
            rx, ry = _rotate_pt(pad.local_x, pad.local_y, pose.angle_deg)
            return round(pose.x_mil + rx, 6), round(pose.y_mil + ry, 6)
        if pad.pad_key in comp.live_pad_centers:
            return comp.live_pad_centers[pad.pad_key]
        return pose.x_mil, pose.y_mil

    def _all_full_boxes(self, poses: dict[str, Pose]) -> dict[str, Box]:
        result: dict[str, Box] = {}
        for u, comp in self.components.items():
            if comp.projection_verified and comp.local_full is not None:
                result[u] = _project_local_box(comp.local_full, poses[u])
            elif comp.conservative_static_box is not None:
                result[u] = comp.conservative_static_box
        return result

    def _all_body_boxes(self, poses: dict[str, Pose]) -> dict[str, Box]:
        result: dict[str, Box] = {}
        for u, comp in self.components.items():
            if comp.projection_verified and comp.local_body is not None:
                result[u] = _project_local_box(comp.local_body, poses[u])
            elif comp.conservative_static_box is not None:
                result[u] = comp.conservative_static_box
        return result

    def _all_pad_boxes(self, poses: dict[str, Pose]) -> dict[str, list[Box]]:
        result: dict[str, list[Box]] = {}
        for u, comp in self.components.items():
            if comp.projection_verified:
                result[u] = [_project_local_box(p.local_box, poses[u]) for p in comp.pads]
            elif comp.live_pad_centers:
                r = 32 * SCALE
                boxes = []
                for px, py in comp.live_pad_centers.values():
                    ix = _outward_ticks(px, upper=False)
                    iy = _outward_ticks(py, upper=False)
                    boxes.append((ix - r, iy - r, ix + r, iy + r))
                result[u] = boxes
        return result

    def _relative_consistency_deviation(self, poses: dict[str, Pose]) -> float:
        """基于同构通道的同封装外围件相对偏移，计算镜像/点对称一致性偏差（无任何位号硬编码）。"""
        group_map = {g.key: g for g in self.topology.groups}
        dev = 0.0
        for left_key, right_key in self.consistency_pairs:
            lg, rg = group_map.get(left_key), group_map.get(right_key)
            if lg is None or rg is None:
                continue
            ld, rd = poses[lg.anchor], poses[rg.anchor]
            left_by_fp: dict[str, list[str]] = {}
            right_by_fp: dict[str, list[str]] = {}
            for u in lg.members:
                if u != lg.anchor and self.components[u].projection_verified:
                    left_by_fp.setdefault(self.graph.components[u].footprint_uuid or "", []).append(
                        u
                    )
            for u in rg.members:
                if u != rg.anchor and self.components[u].projection_verified:
                    right_by_fp.setdefault(
                        self.graph.components[u].footprint_uuid or "", []
                    ).append(u)
            for fp, lus in sorted(left_by_fp.items()):
                rus = right_by_fp.get(fp, [])
                if len(lus) != len(rus):
                    continue
                for lu, ru in zip(sorted(lus), sorted(rus), strict=True):
                    ls, rs = poses[lu], poses[ru]
                    ldx, ldy = ls.x_mil - ld.x_mil, ls.y_mil - ld.y_mil
                    rdx, rdy = rs.x_mil - rd.x_mil, rs.y_mil - rd.y_mil
                    dev += min(hypot(ldx + rdx, ldy - rdy), hypot(ldx + rdx, ldy + rdy))
        return dev

    def measure(self, poses: dict[str, Pose]) -> LayoutMetrics:
        pad_centers: dict[str, Point] = {}
        for u, comp in self.components.items():
            pose = poses[u]
            for pad in comp.pads:
                pad_centers[pad.pad_key] = self._pad_center(comp, pad, pose)

        net_pad: dict[str, float] = {}
        net_org: dict[str, float] = {}
        pad_int = pad_bnd = org_int = org_bnd = 0.0
        for link in self.reliable_links:
            net = self.graph.nets[link.key]
            oxs = [poses[u].x_mil for u in link.endpoints]
            oys = [poses[u].y_mil for u in link.endpoints]
            o_len = max(oxs) - min(oxs) + max(oys) - min(oys)
            net_org[link.key] = round(o_len, 4)

            pxs = [pad_centers[pk][0] for pk in net.pad_keys if pk in pad_centers]
            pys = [pad_centers[pk][1] for pk in net.pad_keys if pk in pad_centers]
            p_len = (max(pxs) - min(pxs) + max(pys) - min(pys)) if pxs else o_len
            net_pad[link.key] = round(p_len, 4)

            if not link.resource:
                is_internal = len({self.owners.get(u) for u in link.endpoints}) == 1
                if is_internal:
                    pad_int += p_len
                    org_int += o_len
                else:
                    pad_bnd += p_len
                    org_bnd += o_len

        radius: dict[str, float] = {}
        origin_boxes: dict[str, tuple[float, float, float, float]] = {}
        for g in self.topology.groups:
            ax, ay = poses[g.anchor].x_mil, poses[g.anchor].y_mil
            others = [u for u in g.members if u != g.anchor]
            radius[g.key] = round(
                fsum(dist((ax, ay), (poses[u].x_mil, poses[u].y_mil)) for u in others)
                / max(1, len(others)),
                4,
            )
            xs = [poses[u].x_mil for u in g.members]
            ys = [poses[u].y_mil for u in g.members]
            origin_boxes[g.key] = (min(xs), min(ys), max(xs), max(ys))

        gaps = [
            hypot(max(0.0, x[0] - y[2], y[0] - x[2]), max(0.0, x[1] - y[3], y[1] - x[3]))
            for x, y in combinations(origin_boxes.values(), 2)
        ]
        consistency_dev = self._relative_consistency_deviation(poses)

        moved = rotated = 0
        movement = 0.0
        for u in sorted(poses):
            bp, np_ = self.base_poses[u], poses[u]
            d = dist((bp.x_mil, bp.y_mil), (np_.x_mil, np_.y_mil))
            if d > 1e-6 or bp.angle_deg != np_.angle_deg:
                moved += 1
                movement += d
            if bp.angle_deg != np_.angle_deg:
                rotated += 1

        return LayoutMetrics(
            pad_metric_grade=self.pad_metric_grade,
            evaluated_signal_net_count=len(self.signal_links),
            evaluated_signal_pad_count=len(self.evaluated_signal_pad_keys),
            pad_internal_hpwl_mil=round(pad_int, 4),
            pad_boundary_hpwl_mil=round(pad_bnd, 4),
            pad_total_hpwl_mil=round(pad_int + pad_bnd, 4),
            origin_internal_hpwl_mil=round(org_int, 4),
            origin_boundary_hpwl_mil=round(org_bnd, 4),
            origin_total_hpwl_mil=round(org_int + org_bnd, 4),
            mean_radius_mil=radius,
            avg_mean_radius_mil=round(fsum(radius.values()) / max(1, len(radius)), 4),
            relative_consistency_dev_mil=round(consistency_dev, 4),
            min_group_origin_gap_mil=round(min(gaps) if gaps else 0.0, 4),
            moved_count=moved,
            total_movement_mil=round(movement, 4),
            rotated_count=rotated,
            net_pad_hpwl_mil=net_pad,
            net_origin_hpwl_mil=net_org,
        )

    def inspect_pair_gaps(
        self,
        pairs: list[tuple[str, str]],
        poses: dict[str, Pose] | None = None,
    ) -> list[dict[str, Any]]:
        """计算任意器件对的精确 fullBBox 间距、bodyBBox 间距与最小焊盘间距（mil）。"""
        active_poses = poses or self.base_poses
        full_boxes = self._all_full_boxes(active_poses)
        body_boxes = self._all_body_boxes(active_poses)
        pad_boxes = self._all_pad_boxes(active_poses)
        rows: list[dict[str, Any]] = []
        for a_key, b_key in pairs:
            u, v = self._resolve_uid(a_key), self._resolve_uid(b_key)
            fu, fv = full_boxes.get(u), full_boxes.get(v)
            bu, bv = body_boxes.get(u), body_boxes.get(v)
            pus, pvs = pad_boxes.get(u, []), pad_boxes.get(v, [])
            pad_gap = (
                min(_signed_gap_mil(pu, pv) for pu in pus for pv in pvs) if pus and pvs else None
            )
            rows.append(
                {
                    "pair": f"{self.components[u].designator} ↔ {self.components[v].designator}",
                    "full_bbox_gap_mil": _signed_gap_mil(fu, fv) if fu and fv else None,
                    "body_bbox_gap_mil": _signed_gap_mil(bu, bv) if bu and bv else None,
                    "min_pad_gap_mil": pad_gap,
                }
            )
        return rows

    def _prohibited_pad_hits(self, pad_boxes: list[Box] | tuple[Box, ...], gap: int) -> int:
        if not self.prohibited_regions or not pad_boxes:
            return 0
        hits = 0
        for pb in pad_boxes:
            if any(_near(pb, reg, gap) for reg in self.prohibited_regions):
                hits += 1
        return hits

    def _resolved_top_overlaps(self, poses: dict[str, Pose]) -> tuple[str, ...]:
        full_boxes = self._all_full_boxes(poses)
        resolved = []
        for u, v in sorted(self.base_top_full_overlaps):
            fu, fv = full_boxes.get(u), full_boxes.get(v)
            if fu and fv and _overlap_depth(fu, fv) == 0:
                resolved.append(
                    f"{self.components[u].designator} ↔ {self.components[v].designator}"
                )
        return tuple(resolved)

    def check_moves(
        self,
        poses: dict[str, Pose],
        moved_uids: set[str],
        strategy: LayoutStrategy,
    ) -> list[str]:
        violations: list[str] = []
        pad_gap = _outward_ticks(strategy.clearance_pad_mil, upper=True)
        body_gap = _outward_ticks(strategy.clearance_body_mil, upper=True)
        board_gap = _outward_ticks(strategy.clearance_board_mil, upper=True)

        full_boxes = self._all_full_boxes(poses)
        body_boxes = self._all_body_boxes(poses)
        pad_boxes = self._all_pad_boxes(poses)

        for u in sorted(moved_uids):
            comp = self.components[u]
            if not comp.projection_verified or comp.default_fixed or u in strategy.extra_fixed_uids:
                violations.append(f"禁止移动固定或未核验器件 {comp.designator}")
                continue
            bp, np_ = self.base_poses[u], poses[u]
            if dist((bp.x_mil, bp.y_mil), (np_.x_mil, np_.y_mil)) > strategy.max_shift_mil:
                violations.append(f"{comp.designator} 超过位移上限 {strategy.max_shift_mil} mil")
            if np_.angle_deg != bp.angle_deg and (
                not strategy.allow_orthogonal_rotation or np_.angle_deg % 90
            ):
                violations.append(f"{comp.designator} 非授权或非正交旋转")

            fb = full_boxes[u]
            bb = body_boxes[u]
            if not _inside_planes(self.planes, fb, board_gap):
                violations.append(
                    f"{comp.designator} 越出板框或距板边不足 {strategy.clearance_board_mil} mil"
                )

            if self.prohibited_regions:
                new_proh_hits = self._prohibited_pad_hits(pad_boxes.get(u, ()), pad_gap)
                if new_proh_hits > self.base_prohibited_pad_hits.get(u, 0):
                    violations.append(
                        f"{comp.designator} 焊盘侵入标准化 PROHIBIT 禁区（净距要求 {strategy.clearance_pad_mil} mil）"
                    )

            for v, other_comp in self.components.items():
                if v == u:
                    continue
                pair = (u, v) if u < v else (v, u)
                for pu in pad_boxes.get(u, ()):
                    for pv in pad_boxes.get(v, ()):
                        if _near(pu, pv, pad_gap):
                            violations.append(
                                f"焊盘碰撞或净距不足({strategy.clearance_pad_mil} mil): {comp.designator} ↔ {other_comp.designator}"
                            )
                            break
                    else:
                        continue
                    break

                if (
                    not other_comp.projection_verified
                    and other_comp.conservative_static_box is not None
                ):
                    if _near(fb, other_comp.conservative_static_box, body_gap):
                        violations.append(
                            f"侵入未核验底层器件保守保护区: {comp.designator} ↔ {other_comp.designator}"
                        )
                    continue

                ob = body_boxes.get(v)
                if ob is not None:
                    base_b_ov = self.base_body_overlaps.get(pair, 0)
                    new_b_ov = _overlap_depth(bb, ob)
                    if base_b_ov == 0:
                        if _near(bb, ob, body_gap):
                            violations.append(
                                f"本体 bodyBBox 碰撞或净距不足: {comp.designator} ↔ {other_comp.designator}"
                            )
                    elif new_b_ov > base_b_ov:
                        violations.append(
                            f"恶化既有本体重叠: {comp.designator} ↔ {other_comp.designator}"
                        )

                of = full_boxes.get(v)
                if of is not None:
                    base_f_ov = self.base_full_overlaps.get(pair, 0)
                    new_f_ov = _overlap_depth(fb, of)
                    if base_f_ov == 0 and new_f_ov > 0:
                        violations.append(
                            f"新增 fullBBox 外框重叠: {comp.designator} ↔ {other_comp.designator}"
                        )
                    elif base_f_ov > 0 and new_f_ov > base_f_ov:
                        violations.append(
                            f"恶化既有 fullBBox 重叠: {comp.designator} ↔ {other_comp.designator}"
                        )
        return list(dict.fromkeys(violations))

    def disclosure(self, strategy: LayoutStrategy) -> SafetyDisclosure:
        """100% 由实时计算结果动态拼接三清单，绝不硬编码任何计数或器件名称。"""
        excluded = [
            f"移动件焊盘对全板焊盘净距 > {strategy.clearance_pad_mil} mil"
            f"（全板 {self.verified_pad_count}/{len(self.graph.pads)} 焊盘坐标已核验；"
            f"信号 HPWL 覆盖 {len(self.signal_links)} 条可靠非公共信号网、{len(self.evaluated_signal_pad_keys)} 个焊盘端点）",
            f"移动件本体 bodyBBox 无新增碰撞（最小净距 > {strategy.clearance_body_mil} mil）",
            f"移动件距内接圆角板框净距 > {strategy.clearance_board_mil} mil",
            f"全板 fullBBox 外框重叠无新增、无恶化（既有顶层重叠 {len(self.base_top_full_overlaps)} 对，"
            f"含未投影件双朝向保守框共 {len(self.base_full_overlaps)} 对，均单列记录）",
        ]
        if self.unprojected_components:
            excluded.append(
                f"移动件未侵入 {len(self.unprojected_components)} 件未投影器件"
                f"（{', '.join(self.unprojected_components)}）的双朝向保守静止保护区"
            )
        if self.prohibited_regions:
            excluded.append(
                f"移动件焊盘未新侵入 {len(self.prohibited_regions)} 条标准化 PROHIBIT 区域"
                f"（净距 > {strategy.clearance_pad_mil} mil）"
            )
        unverified = [
            f"courtyardBBox 覆盖为 {self.courtyard_count}/{len(self.shapes)}，未取得工艺 Courtyard 净距证明",
            "3D 器件高度与机械外壳装配净距未核验",
        ]
        if self.missing_pad_components:
            unverified.insert(
                0,
                f"【指标降级 {self.pad_metric_grade}】缺少 {len(self.missing_pad_components)} 件未投影器件"
                f"（{', '.join(self.missing_pad_components)}）的实测焊盘坐标，已回退到器件原点估算，不可与完整实测基线直接比较",
            )
        if self.prohibited_regions:
            unverified.append(
                f"标准化 PROHIBIT 区域（{len(self.prohibited_regions)} 条，如禁铜区）已纳入移动件焊盘禁入检查，但仍不代表全板机械装配禁布区"
            )
        if self.graph.coverage.preexisting_issues:
            unverified.append(
                f"既有 {len(self.graph.coverage.preexisting_issues)} 处网表不一致保留未改（对应冲突网已单列排除）"
            )
        if self.graph.pcb_routing_summary.track_count or self.graph.pcb_routing_summary.via_count:
            unverified.insert(0, "当前输入图包含既有走线/过孔，仅限离线无布线假设研究")
        unverified.append("离线沙盒仅检验静态目标位姿，未覆盖真实写入重开与原生 DRC 闭环")
        return SafetyDisclosure(
            excluded_collisions=tuple(excluded),
            unverified_clearances=tuple(unverified),
            write_eligibility="OFFLINE_EXPLORATION_ONLY",
        )

    def _signal_net_deltas(
        self, after: LayoutMetrics
    ) -> tuple[dict[str, dict[str, float]], int, int]:
        net_deltas: dict[str, dict[str, float]] = {}
        worsened = improved = 0
        signal_keys = {link.key for link in self.signal_links}
        for k in sorted(signal_keys):
            p_before = self.base_metrics.net_pad_hpwl_mil[k]
            p_after = after.net_pad_hpwl_mil[k]
            o_before = self.base_metrics.net_origin_hpwl_mil[k]
            o_after = after.net_origin_hpwl_mil[k]
            p_delta = round(p_after - p_before, 4)
            o_delta = round(o_after - o_before, 4)
            if p_delta > 1e-4:
                worsened += 1
            elif p_delta < -1e-4:
                improved += 1
            if abs(p_delta) > 1e-4 or abs(o_delta) > 1e-4:
                net_deltas[k] = {
                    "origin_before": o_before,
                    "origin_after": o_after,
                    "origin_delta": o_delta,
                    "pad_before": p_before,
                    "pad_after": p_after,
                    "pad_delta": p_delta,
                }
        return net_deltas, worsened, improved

    def evaluate_hypothesis(
        self,
        label: str,
        proposed_moves: dict[str, Pose],
        *,
        strategy: LayoutStrategy | None = None,
    ) -> HypothesisResult:
        strat = strategy or LayoutStrategy(
            name="hypothesis-check",
            description="单次假设检验",
            allow_orthogonal_rotation=True,
        )
        poses = dict(self.base_poses)
        moved_uids = set()
        for key, pose in proposed_moves.items():
            uid = self._resolve_uid(key)
            poses[uid] = pose
            moved_uids.add(uid)

        violations = self.check_moves(poses, moved_uids, strat)
        after = self.measure(poses)
        before = self.base_metrics
        net_deltas, worsened, improved = self._signal_net_deltas(after)
        resolved_overlaps = self._resolved_top_overlaps(poses)

        o_delta = round(after.origin_total_hpwl_mil - before.origin_total_hpwl_mil, 4)
        p_delta = round(after.pad_total_hpwl_mil - before.pad_total_hpwl_mil, 4)
        pi_delta = round(after.pad_internal_hpwl_mil - before.pad_internal_hpwl_mil, 4)
        pb_delta = round(after.pad_boundary_hpwl_mil - before.pad_boundary_hpwl_mil, 4)

        if violations:
            feedback = f"假设被硬约束拒绝（{len(violations)} 项）：" + "；".join(violations[:3])
        elif o_delta < 0 and p_delta > 0:
            bad_nets = [
                f"{k}({v['pad_delta']:+.2f} mil)"
                for k, v in net_deltas.items()
                if v["pad_delta"] > 0
            ]
            feedback = (
                f"【焊盘级反例警告】器件原点 HPWL 看似改善 {abs(o_delta):.2f} mil，"
                f"但实际焊盘级 HPWL 反而恶化 +{p_delta:.2f} mil（恶化网络：{', '.join(bad_nets)}）。"
                "建议撤销该平移，检查焊盘朝向或改用其他移动/旋转方案。"
            )
        elif p_delta < 0:
            extra = (
                f"，且消除 {len(resolved_overlaps)} 对既有顶层包络重叠" if resolved_overlaps else ""
            )
            feedback = (
                f"假设通过全部硬约束，{len(self.signal_links)} 条信号网焊盘级总 HPWL 改善 {abs(p_delta):.2f} mil"
                f"（组内 {pi_delta:+.2f}，外部 {pb_delta:+.2f}；恶化网 {worsened}/{len(self.signal_links)}）{extra}。"
            )
        else:
            feedback = f"假设通过硬约束，焊盘级总 HPWL 变化 {p_delta:+.2f} mil（恶化网 {worsened}/{len(self.signal_links)}）。"

        disc = self.disclosure(strat)
        if violations:
            disc = SafetyDisclosure(
                excluded_collisions=(
                    f"【硬约束未通过】本假设触发 {len(violations)} 项硬约束违规，不适用碰撞排除声明："
                    + "；".join(violations[:3]),
                ),
                unverified_clearances=disc.unverified_clearances,
                write_eligibility="REJECTED_BY_HARD_CONSTRAINTS",
            )

        return HypothesisResult(
            label=label,
            accepted=not violations,
            violations=tuple(violations),
            origin_hpwl_delta_mil=o_delta,
            pad_hpwl_delta_mil=p_delta,
            pad_internal_delta_mil=pi_delta,
            pad_boundary_delta_mil=pb_delta,
            worsened_nets_count=worsened,
            improved_nets_count=improved,
            resolved_top_overlaps=resolved_overlaps,
            net_deltas=net_deltas,
            engineering_feedback=feedback,
            before=before,
            after=after,
            disclosure=disc,
        )

    def _score(self, m: LayoutMetrics, s: LayoutStrategy, poses: dict[str, Pose]) -> float:
        weighted_extra = 0.0
        if s.per_net_weights:
            for net_key, w in s.per_net_weights.items():
                if net_key in m.net_pad_hpwl_mil:
                    weighted_extra += w * m.net_pad_hpwl_mil[net_key]
        overlap_cost = 0.0
        if s.weight_overlap_penalty > 0:
            full_boxes = self._all_full_boxes(poses)
            for u, v in self.base_top_full_overlaps:
                fu, fv = full_boxes.get(u), full_boxes.get(v)
                if fu and fv:
                    overlap_cost += s.weight_overlap_penalty * (_overlap_depth(fu, fv) / SCALE)
        return round(
            s.weight_pad_internal * m.pad_internal_hpwl_mil
            + s.weight_pad_boundary * m.pad_boundary_hpwl_mil
            + weighted_extra
            + s.weight_radius * fsum(m.mean_radius_mil.values())
            + s.weight_consistency * m.relative_consistency_dev_mil
            + s.weight_movement * m.total_movement_mil
            + s.weight_moved_count * m.moved_count
            + overlap_cost,
            6,
        )

    def optimize_strategy(self, strategy: LayoutStrategy) -> SandboxCandidate:
        poses = dict(self.base_poses)
        current = self.base_metrics
        cost_before = self._score(current, strategy, poses)
        best_cost = cost_before
        trials = accepted_steps = 0
        rejected: dict[str, int] = {}

        movable_in_groups: list[str] = []
        group_movable_units: list[tuple[str, ...]] = []
        for g in self.topology.groups:
            gm = tuple(
                u
                for u in g.members
                if not self.components[u].default_fixed
                and u not in strategy.extra_fixed_uids
                and (strategy.movable_uids is None or u in strategy.movable_uids)
            )
            if len(gm) >= 2:
                group_movable_units.append(gm)
            movable_in_groups.extend(gm)

        units: list[tuple[str, ...]] = [*group_movable_units, *[(u,) for u in movable_in_groups]]
        signal_keys = [link.key for link in self.signal_links]

        for step in (60.0, 30.0, 15.0, 8.0, 4.0, 2.0):
            for unit in units:
                chosen_poses: dict[str, Pose] | None = None
                chosen_metrics = current
                chosen_cost = best_cost
                for dx, dy in product((-step, 0.0, step), repeat=2):
                    if dx == 0.0 and dy == 0.0:
                        continue
                    trials += 1
                    cand = dict(poses)
                    for u in unit:
                        p = poses[u]
                        cand[u] = Pose(round(p.x_mil + dx, 4), round(p.y_mil + dy, 4), p.angle_deg)
                    moved_set = {u for u in cand if cand[u] != self.base_poses[u]}
                    issues = self.check_moves(cand, moved_set, strategy)
                    if issues:
                        reason = issues[0].split(":")[0]
                        rejected[reason] = rejected.get(reason, 0) + 1
                        continue
                    metrics = self.measure(cand)
                    if strategy.require_no_total_hpwl_degradation and (
                        metrics.pad_total_hpwl_mil > current.pad_total_hpwl_mil + 1e-4
                    ):
                        rejected["总焊盘HPWL退化"] = rejected.get("总焊盘HPWL退化", 0) + 1
                        continue
                    if strategy.forbid_any_net_degradation and any(
                        metrics.net_pad_hpwl_mil[k] > self.base_metrics.net_pad_hpwl_mil[k] + 1e-4
                        for k in signal_keys
                    ):
                        rejected["单网焊盘HPWL退化"] = rejected.get("单网焊盘HPWL退化", 0) + 1
                        continue
                    score = self._score(metrics, strategy, cand)
                    if score < chosen_cost - 1e-6:
                        chosen_cost = score
                        chosen_poses = cand
                        chosen_metrics = metrics
                if chosen_poses is not None:
                    poses = chosen_poses
                    current = chosen_metrics
                    best_cost = chosen_cost
                    accepted_steps += 1

        if strategy.allow_orthogonal_rotation:
            for u in movable_in_groups:
                chosen_poses = None
                chosen_metrics = current
                chosen_cost = best_cost
                for ang in (0.0, 90.0, 180.0, 270.0):
                    if poses[u].angle_deg % 360 == ang:
                        continue
                    trials += 1
                    cand = dict(poses)
                    cand[u] = Pose(poses[u].x_mil, poses[u].y_mil, ang)
                    moved_set = {k for k in cand if cand[k] != self.base_poses[k]}
                    issues = self.check_moves(cand, moved_set, strategy)
                    if issues:
                        reason = issues[0].split(":")[0]
                        rejected[reason] = rejected.get(reason, 0) + 1
                        continue
                    metrics = self.measure(cand)
                    if strategy.forbid_any_net_degradation and any(
                        metrics.net_pad_hpwl_mil[k] > self.base_metrics.net_pad_hpwl_mil[k] + 1e-4
                        for k in signal_keys
                    ):
                        rejected["单网焊盘HPWL退化"] = rejected.get("单网焊盘HPWL退化", 0) + 1
                        continue
                    score = self._score(metrics, strategy, cand)
                    if score < chosen_cost - 1e-6:
                        chosen_cost = score
                        chosen_poses = cand
                        chosen_metrics = metrics
                if chosen_poses is not None:
                    poses = chosen_poses
                    current = chosen_metrics
                    best_cost = chosen_cost
                    accepted_steps += 1

        moves: list[MoveRecord] = []
        for u in sorted(poses, key=lambda x: self.components[x].designator):
            bp, np_ = self.base_poses[u], poses[u]
            d = round(dist((bp.x_mil, bp.y_mil), (np_.x_mil, np_.y_mil)), 4)
            rot = bp.angle_deg != np_.angle_deg
            if d > 1e-6 or rot:
                moves.append(
                    MoveRecord(
                        uid=u,
                        designator=self.components[u].designator,
                        group=self.owners.get(u),
                        before=bp,
                        after=np_,
                        distance_mil=d,
                        rotated=rot,
                        reason=f"{strategy.name}: 优化焊盘连接与局部布局",
                    )
                )

        net_deltas_full, worsened, improved = self._signal_net_deltas(current)
        net_pad_deltas = {k: v["pad_delta"] for k, v in net_deltas_full.items()}
        resolved_overlaps = self._resolved_top_overlaps(poses)

        p_delta = round(current.pad_total_hpwl_mil - self.base_metrics.pad_total_hpwl_mil, 2)
        c_delta = round(
            current.relative_consistency_dev_mil - self.base_metrics.relative_consistency_dev_mil, 2
        )
        rad_delta = round(current.avg_mean_radius_mil - self.base_metrics.avg_mean_radius_mil, 2)
        pros = []
        cons = []
        if p_delta < 0:
            pros.append(
                f"{len(self.signal_links)} 条信号网焊盘级总 HPWL 缩短 {abs(p_delta):.2f} mil"
                f"（组内 {current.pad_internal_hpwl_mil - self.base_metrics.pad_internal_hpwl_mil:+.2f}"
                f" / 外部 {current.pad_boundary_hpwl_mil - self.base_metrics.pad_boundary_hpwl_mil:+.2f} mil）"
            )
        if worsened == 0 and improved > 0:
            pros.append(f"单网零恶化（0/{len(self.signal_links)} 信号网变长，{improved} 条净改善）")
        if resolved_overlaps:
            pros.append(
                f"消除 {len(resolved_overlaps)} 对既有顶层包络重叠（{', '.join(resolved_overlaps)}）"
            )
        if c_delta < 0:
            pros.append(f"通道外围相对位置一致性偏差降低 {abs(c_delta):.2f} mil")
        if rad_delta < 0:
            pros.append(f"各组平均半径收紧 {abs(rad_delta):.2f} mil")
        if not pros:
            pros.append("全部硬约束通过且未破坏既有基线")

        if worsened > 0:
            worst = sorted(net_pad_deltas.items(), key=lambda kv: -kv[1])[:3]
            cons.append(
                f"有 {worsened}/{len(self.signal_links)} 条信号网焊盘估算变长（最显著："
                + "、".join(f"{k} {v:+.1f} mil" for k, v in worst if v > 0)
                + "）"
            )
        if current.moved_count:
            cons.append(
                f"需调整 {current.moved_count} 件器件（总位移 {current.total_movement_mil:.1f} mil）"
            )
        if current.rotated_count:
            cons.append(f"包含 {current.rotated_count} 件正交旋转，需核对丝印极性与贴片方向")
        cons.append("缺少 Courtyard 工艺边界证据，仅作离线候选对比（OFFLINE_EXPLORATION_ONLY）")

        rec = (
            f"在 {strategy.description} 下，通过 {trials} 次确定性校验接受 {accepted_steps} 步改善，"
            f"信号网焊盘总 HPWL 变化 {p_delta:+.2f} mil，恶化网 {worsened}/{len(self.signal_links)}，"
            f"相对位置一致性偏差变化 {c_delta:+.2f} mil。"
        )
        return SandboxCandidate(
            strategy=strategy,
            status="OFFLINE_CANDIDATE" if moves else "NO_IMPROVEMENT",
            cost_before=cost_before,
            cost_after=best_cost,
            before=self.base_metrics,
            after=current,
            moves=tuple(moves),
            worsened_nets_count=worsened,
            improved_nets_count=improved,
            net_pad_deltas=net_pad_deltas,
            resolved_top_overlaps=resolved_overlaps,
            trials=trials,
            accepted_steps=accepted_steps,
            rejected_counts=dict(sorted(rejected.items())),
            disclosure=self.disclosure(strategy),
            pros=tuple(pros),
            cons=tuple(cons),
            recommendation=rec,
        )


DEFAULT_STRATEGIES: tuple[LayoutStrategy, ...] = (
    LayoutStrategy(
        name="策略A·焊盘线长优先",
        description="优先缩短通道相关信号网焊盘级总 HPWL，允许正交旋转优化焊盘朝向",
        weight_pad_internal=1.4,
        weight_pad_boundary=1.2,
        weight_radius=0.3,
        weight_consistency=0.1,
        weight_movement=0.05,
        weight_moved_count=2.0,
        allow_orthogonal_rotation=True,
        max_shift_mil=180.0,
    ),
    LayoutStrategy(
        name="策略B·通道一致性与紧凑平衡",
        description="兼顾焊盘级 HPWL、同构通道外围相对位置一致性与紧凑度，保留原角度",
        weight_pad_internal=1.0,
        weight_pad_boundary=0.8,
        weight_radius=0.8,
        weight_consistency=1.2,
        weight_movement=0.12,
        weight_moved_count=3.0,
        allow_orthogonal_rotation=False,
        max_shift_mil=140.0,
    ),
    LayoutStrategy(
        name="策略C·最小扰动精调",
        description="在较小位移半径内保角度微调，高位移惩罚，总焊盘 HPWL 不退化",
        weight_pad_internal=1.2,
        weight_pad_boundary=1.0,
        weight_radius=0.4,
        weight_consistency=0.2,
        weight_movement=0.6,
        weight_moved_count=8.0,
        allow_orthogonal_rotation=False,
        max_shift_mil=80.0,
        require_no_total_hpwl_degradation=True,
    ),
    LayoutStrategy(
        name="策略D·单网零恶化与局部净距优先",
        description="禁止任何一条评价信号网变长，同时消除既有紧凑对包络重叠并提升四路一致性",
        weight_pad_internal=1.0,
        weight_pad_boundary=1.0,
        weight_radius=0.0,
        weight_consistency=1.0,
        weight_movement=0.05,
        weight_moved_count=2.0,
        weight_overlap_penalty=30.0,
        allow_orthogonal_rotation=False,
        max_shift_mil=90.0,
        forbid_any_net_degradation=True,
    ),
)
