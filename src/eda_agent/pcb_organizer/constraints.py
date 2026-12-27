"""只读规划的硬约束。所有几何均为当前板面和角度下的绝对投影，双面保守互斥。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from math import isfinite

import contracts as c

from .topology import Topology

Point = tuple[float, float]
Box = tuple[int, int, int, int]
SCALE = 10000
_QUANT = Decimal("0.0001")


@dataclass(frozen=True)
class LayoutEvidence:
    """补充证据须对应同一图。None 代表未查明，空元组表示已核实为空。"""

    graph_digest: str
    clearance_mil: float | None = None
    pad_bounds: dict[str, c.BBoxMil] = field(default_factory=dict)
    through_hole: dict[str, bool] = field(default_factory=dict)
    interface: dict[str, bool] = field(default_factory=dict)
    keepouts: tuple[c.BBoxMil, ...] | None = None
    # 含开槽、机械件、接口操作空间等。无法保守包络时必须留空为 None。
    obstacles: tuple[c.BBoxMil, ...] | None = None
    copper_present: bool | None = None
    # 分离保存 bodyBBox / fullBBox / courtyardBBox，严禁混用。
    body_bounds: dict[str, c.BBoxMil] = field(default_factory=dict)
    full_bounds: dict[str, c.BBoxMil] = field(default_factory=dict)
    courtyard_bounds: dict[str, c.BBoxMil] = field(default_factory=dict)
    # C 类证据：原始数据存在但投影失败（例如 Bottom 镜像尚缺独立实测核验）。
    projection_failures: dict[str, str] = field(default_factory=dict)
    # 归档已解析出的局部禁止区（例如仅限 PROHIBIT COPPER），仅留证，不冒充全板完备禁布区。
    parsed_regions: tuple[c.BBoxMil, ...] = ()
    # 独立封装身份核验（不依赖图内 library_verified 的保守推断）。
    footprint_verified: dict[str, bool] = field(default_factory=dict)
    # 以下为分对象硬净距。未提供时回退到 clearance_mil，保持旧调用完全兼容。
    component_clearance_mil: float | None = None
    edge_clearance_mil: float | None = None
    through_hole_clearance_mil: float | None = None
    # 仅限制铜焊盘的 PROHIBIT COPPER 区域；不得当作器件本体禁布区。
    copper_keepouts: tuple[c.BBoxMil, ...] = ()
    # strict：旧行为（既有违规直接阻断）；preserve：既有问题单列，只禁止新引入或恶化。
    baseline_policy: str = "strict"
    # True 时按实际板面分面检查：异面本体可投影重叠，只有通孔焊盘贯穿两面。
    # 默认 False 保留旧的双面保守互斥行为。
    side_aware: bool = False


def _ticks(v: float) -> int:
    if not isfinite(v):
        raise ValueError("非有限几何值")
    n = Decimal(str(v)) * SCALE
    if n != int(n):
        raise ValueError("几何精度超过 0.0001 mil")
    return int(n)


def _outward_ticks(v: float, *, upper: bool) -> int:
    """将包围盒边界保守外扩到 0.0001 mil，只外扩不内缩，并消除纯 IEEE-754 尾数。"""
    if not isfinite(v):
        raise ValueError("非有限几何值")
    clean = Decimal(str(round(v, 10)))
    quantized = clean.quantize(_QUANT, rounding=ROUND_CEILING if upper else ROUND_FLOOR)
    return int(quantized * SCALE)


def _box(b: c.BBoxMil) -> Box:
    if (
        not b.verified
        or not b.source.strip()
        or b.min_x_mil >= b.max_x_mil
        or b.min_y_mil >= b.max_y_mil
    ):
        raise ValueError("包围盒未核实或退化")
    return (
        _outward_ticks(b.min_x_mil, upper=False),
        _outward_ticks(b.min_y_mil, upper=False),
        _outward_ticks(b.max_x_mil, upper=True),
        _outward_ticks(b.max_y_mil, upper=True),
    )


def envelope(boxes: list[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _near(a: Box, b: Box, gap: int) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0] or a[3] + gap < b[1] or b[3] + gap < a[1])


def _overlap(a: Box, b: Box) -> bool:
    """严格内部相交；仅边界相接不算碰撞。"""
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


# 每条有向边的内侧半平面 ax + by + c >= 0。拒绝自交、凹形及退化轮廓。
Plane = tuple[int, int, int]


def _board(summary: c.PcbRoutingSummary) -> tuple[list[Plane], float]:
    vertices = [(_ticks(p.x_mil), _ticks(p.y_mil)) for p in summary.board_outline_mil]
    if (
        not summary.outline_verified
        or not 3 <= len(vertices) <= 1024
        or len(set(vertices)) != len(vertices)
    ):
        raise ValueError("板框未核实或顶点无效")
    edges = list(zip(vertices, vertices[1:] + vertices[:1], strict=True))
    area2 = sum(x * v - y * u for (x, y), (u, v) in edges)
    sign = 1 if area2 > 0 else -1
    planes = []
    for (x, y), (u, v) in edges:
        a, b, d = sign * (y - v), sign * (u - x), sign * (x * v - y * u)
        if any(a * i + b * j + d <= 0 for i, j in vertices if (i, j) not in ((x, y), (u, v))):
            raise ValueError("不支持非严格凸板框")
        planes.append((a, b, d))
    return planes, abs(area2) / (2 * SCALE * SCALE)


@dataclass
class Geometry:
    origin: dict[str, Point]
    # 组件物理包络（本体 + 焊盘 + 已核验 Courtyard），仅用于评价与空间估算。
    boxes: dict[str, Box]
    planes: list[Plane]
    area_mil2: float | None
    gap: int
    obstacles: list[tuple[str, Box]]
    bodies: dict[str, Box]
    pads: dict[str, list[tuple[str, Box]]]
    courtyards: dict[str, Box]
    sides: dict[str, str]
    through_hole: dict[str, bool]
    component_gap: int
    edge_gap: int
    hole_gap: int
    copper_keepouts: list[tuple[str, Box]]
    labels: dict[str, str] = field(default_factory=dict)
    side_aware: bool = False
    base_primitives: dict[str, list[tuple[str, str, Box]]] = field(default_factory=dict)

    def _label(self, uid: str) -> str:
        return self.labels.get(uid, uid)

    def _shift(self, box: Box, dx: int, dy: int) -> Box:
        return box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy

    def translated(self, points: dict[str, Point]) -> dict[str, Box]:
        result = {}
        for u, (left, b, r, t) in self.boxes.items():
            dx = _ticks(points[u][0]) - _ticks(self.origin[u][0])
            dy = _ticks(points[u][1]) - _ticks(self.origin[u][1])
            result[u] = left + dx, b + dy, r + dx, t + dy
        return result

    def translated_primitives(
        self, points: dict[str, Point]
    ) -> dict[str, list[tuple[str, str, Box]]]:
        """按本体/单个焊盘/Courtyard 返回绝对几何，禁止先合并成一个 L 形外包框。"""
        result: dict[str, list[tuple[str, str, Box]]] = {}
        for u, body in self.bodies.items():
            dx = _ticks(points[u][0]) - _ticks(self.origin[u][0])
            dy = _ticks(points[u][1]) - _ticks(self.origin[u][1])
            items: list[tuple[str, str, Box]] = [("body", "", self._shift(body, dx, dy))]
            items += [("pad", key, self._shift(box, dx, dy)) for key, box in self.pads.get(u, [])]
            if u in self.courtyards:
                items.append(("courtyard", "", self._shift(self.courtyards[u], dx, dy)))
            result[u] = items
        return result

    def _pair_gap(self, kind_u: str, kind_v: str, through_u: bool, through_v: bool) -> int:
        if kind_u == "body" and kind_v == "body":
            return max(self.component_gap, self.hole_gap if through_u or through_v else 0)
        if kind_u == "courtyard" or kind_v == "courtyard":
            return max(self.component_gap, self.hole_gap if through_u or through_v else 0)
        return max(self.gap, self.hole_gap if through_u or through_v else 0)

    def _pair_conflict(
        self,
        u: str,
        v: str,
        prim_u: list[tuple[str, str, Box]],
        prim_v: list[tuple[str, str, Box]],
        *,
        zero_gap: bool = False,
    ) -> bool:
        through_u, through_v = self.through_hole.get(u, True), self.through_hole.get(v, True)
        if self.side_aware and self.sides[u] != self.sides[v]:
            # 异面器件本体允许投影重叠；只有通孔焊盘天然贯穿两面，必须按孔净距互查。
            def conflicts(box_u: Box, box_v: Box) -> bool:
                return _overlap(box_u, box_v) if zero_gap else _near(box_u, box_v, self.hole_gap)

            if through_u:
                for kind_u, _, box_u in prim_u:
                    if kind_u != "pad":
                        continue
                    for _, _, box_v in prim_v:
                        if conflicts(box_u, box_v):
                            return True
            if through_v:
                for kind_v, _, box_v in prim_v:
                    if kind_v != "pad":
                        continue
                    for _, _, box_u in prim_u:
                        if conflicts(box_v, box_u):
                            return True
            return False
        for kind_u, _, box_u in prim_u:
            for kind_v, _, box_v in prim_v:
                if zero_gap:
                    if _overlap(box_u, box_v):
                        return True
                elif _near(
                    box_u,
                    box_v,
                    self._pair_gap(kind_u, kind_v, through_u, through_v),
                ):
                    return True
        return False

    def _edge_conflict(self, u: str, primitives: list[tuple[str, str, Box]]) -> bool:
        for _, _, box in primitives:
            left, bottom, right, top = box
            if any(
                a * (left if a > 0 else right) + k * (bottom if k > 0 else top) + d
                <= self.edge_gap * (abs(a) + abs(k))
                for a, k, d in self.planes
            ):
                return True
        return False

    def _keepout_conflict(self, u: str, primitives: list[tuple[str, str, Box]]) -> str | None:
        for kind, other in self.obstacles:
            if any(_near(box, other, self.gap) for _, _, box in primitives):
                return f"{kind}冲突 {self._label(u)}"
        for name, other in self.copper_keepouts:
            for kind, _, box in primitives:
                if kind == "pad" and _near(box, other, self.gap):
                    return f"{name}冲突 {self._label(u)}"
        return None

    def violations(
        self,
        points: dict[str, Point],
        moved: set[str],
        *,
        check_original: bool = True,
    ) -> list[str]:
        """仅对被移动的器件施加完整硬约束；未移动件保留既有事实，由调用方单列披露。"""
        target = self.translated_primitives(points)
        base = self.base_primitives or self.translated_primitives(self.origin)
        issues: list[str] = []
        seen: set[str] = set()

        def add(message: str) -> None:
            if message not in seen:
                seen.add(message)
                issues.append(message)

        for u in sorted(moved):
            prim_u = target[u]
            if self._edge_conflict(u, prim_u):
                add(f"板框越界或净距不足 {self._label(u)}")
            keepout = self._keepout_conflict(u, prim_u)
            if keepout is not None:
                add(keepout)
            for v in sorted(self.bodies.keys() - {u}):
                if self._pair_conflict(u, v, prim_u, target[v]):
                    labels = sorted((self._label(u), self._label(v)))
                    if self._pair_conflict(u, v, prim_u, target[v], zero_gap=True):
                        add(f"器件碰撞 {labels[0]} {labels[1]}")
                    else:
                        add(f"器件净距不足 {labels[0]} {labels[1]}")
                if check_original and self._pair_conflict(u, v, prim_u, base[v]):
                    add(f"占用原位置 {self._label(u)} {self._label(v)}")
        return issues

    def violation(self, points: dict[str, Point]) -> str | None:
        """兼容旧调用：按全板已移动口径检查。"""
        issues = self.violations(points, set(self.bodies), check_original=True)
        return issues[0] if issues else None


@dataclass
class Checks:
    geometry: Geometry
    blockers: list[str]
    fixed: dict[str, list[str]]
    records: dict[str, int]
    geometry_audit: dict[str, str] = field(default_factory=dict)
    courtyard_status: str = "UNKNOWN"
    preexisting_issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _optional_gap(value: float | None, label: str, fallback: int, errors: list[str]) -> int:
    if value is None:
        return fallback
    if value < 0:
        errors.append(f"UNKNOWN {label}")
        return fallback
    try:
        return _ticks(value)
    except ValueError:
        errors.append(f"UNKNOWN {label}")
        return fallback


def check_layout(
    graph: c.UnifiedCircuitGraph, topology: Topology, evidence: LayoutEvidence
) -> Checks:
    if evidence.graph_digest != graph.graph_digest:
        raise ValueError("几何证据与源图不匹配")
    if evidence.baseline_policy not in ("strict", "preserve"):
        raise ValueError("未知既有问题策略")
    preserve = evidence.baseline_policy == "preserve"
    board = graph.pcb_routing_summary
    host = graph.project.primary_pcb_doc_uuid
    if (
        not host
        or not graph.project.board_uuid
        or not any(
            d.doc_uuid == host
            and d.doc_type == c.DocType.HOST_PCB
            and d.board_uuid == graph.project.board_uuid
            for d in graph.documents
        )
    ):
        raise ValueError("无法核实宿主主板")
    if any(
        p.doc_uuid != host or p.component_unique_id != u for u, p in graph.pcb_placements.items()
    ):
        raise ValueError("混入非主板位姿或身份不符")
    errors: list[str] = []
    warnings: list[str] = []
    fixed: dict[str, list[str]] = defaultdict(list)
    for uid, reason in topology.protected.items():
        fixed[uid].append(reason)
    cov = graph.coverage
    if (
        board.host_pcb_doc_uuid != host
        or graph.pcb_placements.keys() != graph.components.keys()
        or cov.entities_matched != len(graph.components)
        or cov.entities_total != len(graph.components)
        or cov.identities_unresolved
        or cov.pins_excluded
        or cov.pads_excluded
        or graph.provenance.source_conflicts
    ):
        errors.append("UNKNOWN 采集覆盖、身份或来源不完整")
    missing_block = False
    if cov.missing_items and not preserve:
        missing_block = True
    elif preserve:
        for missing_item in cov.missing_items:
            if missing_item.code == "WIRE_INCOMPLETE":
                details = missing_item.details if isinstance(missing_item.details, dict) else {}
                groups = details.get("groups")
                count = len(groups) if isinstance(groups, list) else 0
                warnings.append(f"WARN 既有原理图导线组不完整 {count} 组，相关网络不参与布局估算")
            elif missing_item.code == "PLACEMENT_INCOMPLETE":
                details = missing_item.details if isinstance(missing_item.details, dict) else {}
                uids = details.get("uids")
                if not isinstance(uids, list) or not all(
                    isinstance(uid, str) and uid in evidence.full_bounds for uid in uids
                ):
                    missing_block = True
            else:
                missing_block = True
    if missing_block:
        errors.append("UNKNOWN 采集覆盖、身份或来源不完整")
    mapped = {
        entry.component_unique_id
        for entry in graph.cross_doc_identity
        if entry.matched
        and not entry.issues
        and entry.pcb_ref
        and entry.component_unique_id
        and entry.component_unique_id in graph.components
        and entry.component_unique_id in graph.pcb_placements
        and entry.pcb_ref.project_uuid == graph.project.project_uuid
        and entry.pcb_ref.doc_uuid == host
        and entry.pcb_ref.local_id == graph.pcb_placements[entry.component_unique_id].primitive_id
        and entry.footprint_uuid == graph.components[entry.component_unique_id].footprint_uuid
    }
    if (
        mapped != graph.components.keys()
        or len(mapped) != len(graph.cross_doc_identity)
        or len({p.primitive_id for p in graph.pcb_placements.values()}) != len(graph.components)
    ):
        errors.append("BLOCKED 主板身份映射不全或重复")
    indexed_pads = {k for net in graph.nets.values() for k in net.pad_keys}
    indexed_pins = {k for net in graph.nets.values() for k in net.pin_keys}
    if any(k not in indexed_pads and pad.pcb_net for k, pad in graph.pads.items()) or any(
        k not in indexed_pins and pin.resolved_net for k, pin in graph.pins.items()
    ):
        errors.append("UNKNOWN 网络索引不完整")
    unreliable = sorted(link.key for link in topology.links if not link.reliable)
    if unreliable:
        if preserve:
            warnings.append(
                f"WARN 目标网络存在冲突或端点不完整，已排除 {len(unreliable)} 条：{', '.join(unreliable)}"
            )
        else:
            errors.append("BLOCKED 目标网络存在冲突或端点不完整")
    if board.track_count:
        errors.append(f"BLOCKED 已有走线 {board.track_count}")
    if board.via_count:
        errors.append(f"BLOCKED 已有过孔 {board.via_count}")
    records: Counter[str] = Counter()
    for warning in cov.warnings:
        if warning.code == "ROUTING_EVIDENCE":
            for row in warning.details.get("records", []):
                if isinstance(row, list) and len(row) >= 2:
                    records[str(row[1])] += 1
        if warning.code == "ROUTING_NOT_ASSESSED":
            errors.append("UNKNOWN 布线未完全核实")
    routing_kinds = records.keys() & {
        "LINE",
        "ARC",
        "VIA",
        "TEARDROP",
        "FILL",
        "COPPER",
        "POUR",
        "POURED",
        "LAYER_FILL",
    }
    if graph.pcb_routing_primitives is None:
        errors.append("UNKNOWN 走线图元缺失")
    elif graph.pcb_routing_primitives or routing_kinds:
        errors.append("BLOCKED 存在布线、泪滴或区域图元")
    if evidence.copper_present is True or records.keys() & {
        "POUR",
        "POURED",
        "LAYER_FILL",
        "COPPER",
    }:
        errors.append("BLOCKED 已有铜皮或铺铜")
    elif evidence.copper_present is not False:
        errors.append("UNKNOWN 铜皮及铺铜")
    planes: list[Plane] = []
    area = None
    gap = 0
    component_gap = 0
    edge_gap = 0
    hole_gap = 0
    obstacles: list[tuple[str, Box]] = []
    copper_keepouts: list[tuple[str, Box]] = []
    try:
        planes, area = _board(board)
    except ValueError as exc:
        errors.append(f"UNKNOWN {exc}")
    if evidence.clearance_mil is None or evidence.clearance_mil < 0:
        errors.append("UNKNOWN 最小净距")
    else:
        try:
            gap = _ticks(evidence.clearance_mil)
        except ValueError:
            errors.append("UNKNOWN 最小净距无效")
    component_gap = _optional_gap(evidence.component_clearance_mil, "器件最小净距", gap, errors)
    edge_gap = _optional_gap(evidence.edge_clearance_mil, "板边最小净距", gap, errors)
    hole_gap = _optional_gap(evidence.through_hole_clearance_mil, "通孔最小净距", gap, errors)
    for name, items in (("禁布区", evidence.keepouts), ("机械及接口保护区", evidence.obstacles)):
        if items is None:
            errors.append(f"UNKNOWN {name}")
        else:
            try:
                obstacles.extend((name, _box(item)) for item in items)
            except ValueError as exc:
                errors.append(f"UNKNOWN {name} {exc}")
    for keepout in evidence.copper_keepouts:
        try:
            copper_keepouts.append(("铜禁布区", _box(keepout)))
        except ValueError as exc:
            errors.append(f"UNKNOWN 铜禁布区 {exc}")
    pads: dict[str, list[str]] = defaultdict(list)
    for k, pad in sorted(graph.pads.items()):
        if (
            pad.doc_uuid != host
            or pad.pad_key != k
            or pad.component_unique_id not in graph.components
        ):
            errors.append("BLOCKED 焊盘作用域或身份不符")
        pads[pad.component_unique_id].append(k)
    if graph.pads.keys() != evidence.pad_bounds.keys():
        errors.append("UNKNOWN 焊盘几何覆盖不全")
    boxes: dict[str, Box] = {}
    bodies: dict[str, Box] = {}
    pad_boxes: dict[str, list[tuple[str, Box]]] = {}
    courtyards: dict[str, Box] = {}
    sides: dict[str, str] = {}
    through_hole_map: dict[str, bool] = {}
    origin: dict[str, Point] = {}
    geometry_audit: dict[str, str] = {}
    courtyard_verified_count = 0
    for u, item in sorted(graph.components.items()):
        place = graph.pcb_placements.get(u)
        if place is None:
            fixed[u].append("UNKNOWN 缺少位姿")
            geometry_audit[u] = "A_MISSING_SOURCE"
            continue
        origin[u] = place.x_mil, place.y_mil
        sides[u] = place.side.value
        through_hole_map[u] = evidence.through_hole.get(u) is not False
        footprint_ok = item.library_verified or evidence.footprint_verified.get(u) is True
        if (
            item.unique_id != u
            or item.pcb_primitive_id != place.primitive_id
            or not item.footprint_uuid
            or not footprint_ok
        ):
            fixed[u].append("UNKNOWN 封装或库身份")
            errors.append("UNKNOWN 全板封装或库身份不完整")
        if item.is_multipart and not item.multipart_write_supported:
            fixed[u].append("多单元不支持")
        for state, label in (
            (place.locked, "锁定"),
            (place.routed, "已布线"),
            (evidence.through_hole.get(u), "通孔"),
            (evidence.interface.get(u), "接口"),
        ):
            if state is not False:
                fixed[u].append(label if state is True else f"UNKNOWN {label}状态")
        if u in evidence.projection_failures:
            geometry_audit[u] = "C_PROJECTION_FAILED"
            fixed[u].append(f"UNKNOWN 投影失败({evidence.projection_failures[u]})")
            continue
        # 严格分离 bodyBBox、fullBBox、courtyardBBox：绝不把 bodyBBox 冒充 fullBBox。
        full_src = place.bbox_mil or evidence.full_bounds.get(u)
        if (
            place.bbox_mil is not None
            and u in evidence.full_bounds
            and _box(place.bbox_mil) != _box(evidence.full_bounds[u])
        ):
            fixed[u].append("UNKNOWN fullBBox 与图内包围盒冲突")
            geometry_audit[u] = "B_PARTIAL_EVIDENCE"
            continue
        body_src = evidence.body_bounds.get(u)
        courtyard_src = evidence.courtyard_bounds.get(u)
        has_all_pads = bool(pads[u]) and all(k in evidence.pad_bounds for k in pads[u])
        has_any_pad = any(k in evidence.pad_bounds for k in pads[u])
        try:
            _ticks(place.x_mil)
            _ticks(place.y_mil)
            if body_src is not None:
                _box(body_src)
            if full_src is None:
                geometry_audit[u] = (
                    "B_PARTIAL_EVIDENCE"
                    if (has_any_pad or body_src is not None)
                    else "A_MISSING_SOURCE"
                )
                raise ValueError("封装边界缺失")
            if not has_all_pads:
                geometry_audit[u] = "B_PARTIAL_EVIDENCE"
                raise ValueError("焊盘几何缺失")
            body_box = _box(body_src) if body_src is not None else _box(full_src)
            individual_pads = [_box(evidence.pad_bounds[k]) for k in pads[u]]
            parts = [body_box, *individual_pads]
            if courtyard_src is not None:
                c_box = _box(courtyard_src)
                parts.append(c_box)
                courtyards[u] = c_box
                courtyard_verified_count += 1
                geometry_audit[u] = "E_COMPLETE"
            else:
                geometry_audit[u] = "D_NO_COURTYARD"
            bodies[u] = body_box
            pad_boxes[u] = list(zip(pads[u], individual_pads, strict=True))
            boxes[u] = envelope(parts)
        except ValueError as exc:
            fixed[u].append(f"UNKNOWN {exc}")
            geometry_audit.setdefault(u, "A_MISSING_SOURCE")
    if len(boxes) != len(graph.components):
        errors.append("UNKNOWN 全板封装及焊盘包络不完整")
    courtyard_status = (
        "VERIFIED"
        if graph.components and courtyard_verified_count == len(graph.components)
        else "UNKNOWN"
    )
    geom = Geometry(
        origin,
        boxes,
        planes,
        area,
        gap,
        obstacles,
        bodies,
        pad_boxes,
        courtyards,
        sides,
        through_hole_map,
        component_gap,
        edge_gap,
        hole_gap,
        copper_keepouts,
        labels={u: graph.components[u].designator for u in graph.components},
        side_aware=evidence.side_aware,
    )
    preexisting_issues: list[str] = []
    if planes and len(boxes) == len(graph.components):
        geom.base_primitives = geom.translated_primitives(geom.origin)
        preexisting_issues = geom.violations(geom.origin, set(geom.bodies), check_original=False)
        if preexisting_issues and not preserve:
            errors.append(f"BLOCKED 既有布局 {preexisting_issues[0]}")
    return Checks(
        geometry=geom,
        blockers=list(dict.fromkeys(errors)),
        fixed=dict(fixed),
        records=dict(sorted(records.items())),
        geometry_audit=geometry_audit,
        courtyard_status=courtyard_status,
        preexisting_issues=preexisting_issues,
        warnings=list(dict.fromkeys(warnings)),
    )
