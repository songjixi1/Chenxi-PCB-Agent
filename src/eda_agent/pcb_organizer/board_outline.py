"""离线板框核验。环不重复存储首点，末点到首点也是一条边，单位 mil。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Literal

Point = tuple[float, float]
Box = tuple[float, float, float, float]
Polygon = tuple[Point, ...]
Kind = Literal["RECTANGLE", "ROUNDED_RECTANGLE", "POLYGON", "CIRCLE"]
_EPS = 1e-8
_JOIN = 0.5


class MissingOutline(ValueError):
    """区分未放入宿主的无板框模块与存在损坏板框记录的工程。"""


@dataclass(frozen=True, slots=True)
class BoardOutlineSpec:
    kind: Kind
    bounds: Box
    corner_radius_mil: float
    polygon_mil: Polygon
    holes_mil: tuple[Polygon, ...]
    area_mil2: float

    @property
    def irregular(self) -> bool:
        return bool(self.holes_mil) or self.kind in ("POLYGON", "CIRCLE")

    def as_dict(self) -> dict[str, Any]:
        x, y, r, t = self.bounds
        return dict(
            kind=self.kind,
            corner_radius_mil=self.corner_radius_mil,
            polygon_mil=self.polygon_mil,
            holes_mil=self.holes_mil,
            area_mil2=self.area_mil2,
            min_x=round(x, 4),
            min_y=round(y, 4),
            max_x=round(r, 4),
            max_y=round(t, 4),
            width_mil=round(r - x, 4),
            height_mil=round(t - y, 4),
            width_mm=round((r - x) * 0.0254, 2),
            height_mm=round((t - y) * 0.0254, 2),
        )


def from_outline(o: Mapping[str, Any]) -> BoardOutlineSpec:
    """已核验的板框字典或旧版矩形。异形板缺少顶点时绝不退回矩形。"""
    bounds = o["min_x"], o["min_y"], o["max_x"], o["max_y"]
    radius = o.get("corner_radius_mil", 0.0)
    poly = o.get("polygon_mil", ())
    kind = o.get("kind", "POLYGON" if poly else "ROUNDED_RECTANGLE" if radius else "RECTANGLE")
    holes = o.get("holes_mil", ())
    if isinstance(poly, list):
        poly = tuple((x, y) for x, y in poly)
    if isinstance(holes, list):
        holes = tuple(tuple((x, y) for x, y in ring) for ring in holes)
    if kind not in ("RECTANGLE", "ROUNDED_RECTANGLE", "CIRCLE", "POLYGON"):
        raise ValueError("未知板框类型")
    if (holes or kind in ("CIRCLE", "POLYGON")) and len(poly) < 3:
        raise ValueError("缺少板框多边形")
    x, y, r, t = bounds
    area = o.get("area_mil2")
    if area is None:
        area = (
            abs(_area(poly)) - sum(abs(_area(h)) for h in holes)
            if poly
            else (r - x) * (t - y) - (4 - math.pi) * radius**2
        )
    return BoardOutlineSpec(kind, bounds, radius, poly, holes, area)


def _edges(poly: Polygon) -> Iterator[tuple[Point, Point]]:
    return zip(poly, poly[1:] + poly[:1], strict=True)


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _area(poly: Polygon) -> float:
    return math.fsum(_cross(poly[0], a, b) for a, b in _edges(poly)) / 2


def _intersect(a: Point, b: Point, c: Point, d: Point) -> bool:
    for i in (0, 1):
        if max(min(a[i], b[i]), min(c[i], d[i])) > min(max(a[i], b[i]), max(c[i], d[i])) + _EPS:
            return False
    for p, q, u, v in ((a, b, c, d), (c, d, a, b)):
        s, t = _cross(p, q, u), _cross(p, q, v)
        if min(s, t) > _EPS or max(s, t) < -_EPS:
            return False
    return True


def _inside(p: Point, poly: Polygon) -> bool:
    # 边界接触由调用方单独排除。
    x, y = p
    hit = False
    for (u, v), (r, t) in _edges(poly):
        if (v > y) != (t > y) and x < u + (y - v) * (r - u) / (t - v):
            hit = not hit
    return hit


def _simple(poly: Polygon) -> Polygon:
    if len(poly) < 3 or not all(math.isfinite(v) for pt in poly for v in pt):
        raise ValueError("板框顶点无效")
    edges = list(_edges(poly))
    for i, (a, b) in enumerate(edges):
        c = poly[i - 1]
        if math.dist(a, b) <= _EPS or (
            abs(_cross(c, a, b)) <= _EPS
            and (b[0] - a[0]) * (c[0] - a[0]) + (b[1] - a[1]) * (c[1] - a[1]) > 0
        ):
            raise ValueError("板框边退化或折返")
        for j in range(i + 2, len(poly) - (i == 0)):
            if _intersect(a, b, *edges[j]):
                raise ValueError("板框自交")
    area = _area(poly)
    if not math.isfinite(area) or abs(area) <= _EPS:
        raise ValueError("板框面积无效")
    if area < 0:
        poly = poly[::-1]
    # 多段 LINE 与 BOARD 可以仅在同一直边上的分段数量不同。
    poly = tuple(
        p for i, p in enumerate(poly) if _cross(poly[i - 1], p, poly[(i + 1) % len(poly)]) != 0
    )
    start = poly.index(min(poly))
    return poly[start:] + poly[:start]


def _num(v: Any) -> float:
    if type(v) not in (float, int) or not math.isfinite(v):
        raise ValueError("板框坐标或参数无效")
    return float(v)


def _arc(center: Point, r: float, start: float, sweep: float) -> Polygon:
    # 矢高 2r sin²(步角/4) <= 0.2 mil。按象限分段，保留极值点。
    if not math.isfinite(r) or r <= 0 or not 0 < abs(sweep) <= math.tau:
        raise ValueError("板框圆弧无效")
    quarter = math.pi / 2
    step = min(quarter / 16, 4 * math.asin(math.sqrt(min(1, 0.1 / r))))
    if step <= 0 or abs(sweep) / step > 8192:
        raise ValueError("圆弧超出可核验精度范围")
    end = start + sweep
    stops = [
        i * quarter
        for i in range(-6, 7)
        if min(start, end) + 1e-12 < i * quarter < max(start, end) - 1e-12
    ]
    if sweep < 0:
        stops.reverse()
    points = []
    for stop in [*stops, end]:
        count = max(1, math.ceil(abs(stop - start) / step))
        for i in range(count):
            angle = start + (stop - start) * i / count
            points.append((center[0] + r * math.cos(angle), center[1] + r * math.sin(angle)))
        start = stop
    return tuple(points)


def _sweep(a: Point, b: Point, angle: float) -> Polygon:
    if a == b or not 0 < abs(angle) < 360:
        raise ValueError("端点或圆弧扫角无效")
    theta = math.radians(angle)
    k = 0.5 / math.tan(theta / 2)
    x = (a[0] + b[0]) / 2 - (b[1] - a[1]) * k
    y = (a[1] + b[1]) / 2 + (b[0] - a[0]) * k
    arc = _arc((x, y), math.dist(a, (x, y)), math.atan2(a[1] - y, a[0] - x), theta)
    return (*arc[1:], b)


@dataclass(frozen=True)
class _Path:
    points: Polygon
    kind: Kind = "POLYGON"
    radius: float = 0.0
    arcs_only: bool = False


def _path(path: Sequence[Any]) -> _Path:
    if not isinstance(path, (list, tuple)) or not path:
        raise ValueError("板框路径缺失")
    if path[0] == "R":
        if len(path) not in (5, 6, 7):
            raise ValueError("矩形板框参数无效")
        x, t, w, h, rot, r = map(_num, [*path[1:], *([0] * (7 - len(path)))])
        if rot or min(w, h) <= 0 or not 0 <= r <= min(w, h) / 2:
            raise ValueError("矩形板框尺寸或旋转无效")
        b, y = x + w, t - h
        if not r:
            return _Path(((x, y), (b, y), (b, t), (x, t)), "RECTANGLE")
        centers = ((b - r, t - r), (x + r, t - r), (x + r, y + r), (b - r, y + r))
        pts: list[Point] = []
        for i, center in enumerate(centers):
            arc = _arc(center, r, i * math.pi / 2, math.pi / 2)
            pts.extend(arc)
            if math.dist(center, centers[(i + 1) % 4]) > _EPS:
                dx, dy = ((0, 1), (-1, 0), (0, -1), (1, 0))[i]
                pts.append((center[0] + r * dx, center[1] + r * dy))
        return _Path(tuple(pts), "ROUNDED_RECTANGLE", r)
    if path[0] in ("CIRCLE", "C") and len(path) == 4:
        cx, cy, r = map(_num, path[1:])
        return _Path(_arc((cx, cy), r, 0, math.tau), "CIRCLE")
    i = 1 if path[0] == "M" else 0
    points = [(_num(path[i]), _num(path[i + 1]))]
    i += 2
    arcs = True
    while i < len(path):
        token = path[i]
        if token == "Z" and i == len(path) - 1:
            if points[-1] != points[0]:
                points.append(points[0])
                arcs = False
            break
        if token in ("ARC", "C"):
            angle, x, y = map(_num, path[i + 1 : i + 4])
            points.extend(_sweep(points[-1], (x, y), angle))
            i += 4
        else:
            i += int(token == "L")
            points.append((_num(path[i]), _num(path[i + 1])))
            arcs = False
            i += 2
    if len(points) < 2:
        raise ValueError("缺少板框边")
    return _Path(tuple(points), arcs_only=arcs)


def _join(paths: list[_Path]) -> Iterator[_Path]:
    """每个开放端点必须恰有一个配对，允许乱序和反向记录。"""
    pieces = []
    for path in paths:
        if path.kind != "POLYGON":
            yield path
        else:
            pieces.append(path)
    ends = [p for path in pieces for p in (path.points[0], path.points[-1])]
    pairs = []
    for i, p in enumerate(ends):
        matches = [j for j, q in enumerate(ends) if i != j and math.dist(p, q) <= _JOIN]
        exact = [j for j in matches if ends[j] == p]
        if len(exact or matches) != 1:
            raise ValueError("板框未闭合或端点分叉")
        pairs.append((exact or matches)[0])
    used = set()
    for first in range(0, len(ends), 2):
        if first // 2 in used:
            continue
        k = first
        points: list[Point] = []
        arcs = True
        while True:
            if k // 2 in used or pairs[pairs[k]] != k:
                raise ValueError("板框端点配对冲突")
            used.add(k // 2)
            path = pieces[k // 2]
            arcs &= path.arcs_only
            seq = path.points[::-1] if k % 2 else path.points
            q = ends[pairs[k]]
            points.append(((seq[0][0] + q[0]) / 2, (seq[0][1] + q[1]) / 2))
            points.extend(seq[1:-1])
            k = pairs[k ^ 1]
            if k == first:
                break
        yield _Path(tuple(points), arcs_only=arcs)


def _build(paths: list[_Path]) -> BoardOutlineSpec:
    rings = [(_simple(s.points), s) for s in _join(paths)]
    if not rings:
        raise MissingOutline("缺少真实板框")
    rings.sort(key=lambda entry: -_area(entry[0]))
    outer, source = rings[0]
    holes = tuple(sorted(poly for poly, _ in rings[1:]))
    for (a, _), (b, _) in combinations(rings, 2):
        if any(_intersect(u, v, s, t) for u, v in _edges(a) for s, t in _edges(b)):
            raise ValueError("板框轮廓相交")
        if _inside(b[0], a) != (a is outer):
            raise ValueError("多个外轮廓或孔洞嵌套")
    area = _area(outer) - math.fsum(_area(h) for h in holes)
    if area <= 0:
        raise ValueError("板框有效面积无效")
    xs, ys = zip(*outer, strict=True)
    x, y, r, t = min(xs), min(ys), max(xs), max(ys)
    kind = source.kind
    if source.arcs_only:
        center = ((x + r) / 2, (y + t) / 2)
        if all(abs(math.dist(p, center) - (r - x) / 2) < _EPS for p in outer):
            kind = "CIRCLE"
    elif len(outer) == 4 and set(outer) == {(x, y), (x, t), (r, t), (r, y)}:
        kind = "RECTANGLE"
    return BoardOutlineSpec(kind, (x, y, r, t), source.radius, outer, holes, area)


def _same_geometry(a: BoardOutlineSpec, b: BoardOutlineSpec) -> bool:
    """只容忍圆弧三角运算尾差，拼接容差不应用于比较两套板框。"""
    if a.kind != b.kind or a.corner_radius_mil != b.corner_radius_mil:
        return False
    if len(a.holes_mil) != len(b.holes_mil):
        return False
    if a.kind == "CIRCLE":
        if any(abs(u - v) > _EPS for u, v in zip(a.bounds, b.bounds, strict=True)):
            return False
    elif not _same_ring(a.polygon_mil, b.polygon_mil):
        return False
    return all(_same_ring(u, v) for u, v in zip(a.holes_mil, b.holes_mil, strict=True))


def _same_ring(a: Polygon, b: Polygon) -> bool:
    if len(a) != len(b):
        return False
    start = min(range(len(b)), key=lambda i: math.dist(a[0], b[i]))
    return all(math.dist(p, b[(start + i) % len(b)]) <= _EPS for i, p in enumerate(a))


def extract_outline_records(records: Iterable[tuple[str, Mapping[str, Any]]]) -> BoardOutlineSpec:
    board: list[_Path] = []
    layer: list[_Path] = []
    for kind, d in records:
        if kind == "BOARD":
            if board:
                raise ValueError("BOARD 不唯一")
        elif kind in ("LAYER", "LAYER_PHYS") or (
            d.get("layerId", d.get("layer")) != 11 and d.get("polyType") != "BOARD_OUTLINE"
        ):
            continue
        if kind in ("BOARD", "POLY"):
            path = d["path"]
            target = board if kind == "BOARD" else layer
            if isinstance(path, (list, tuple)) and path and isinstance(path[0], (list, tuple)):
                target.extend(_path(p) for p in path)
            else:
                target.append(_path(path))
        elif kind == "CIRCLE":
            layer.append(
                _path(
                    [
                        "CIRCLE",
                        d.get("centerX", d.get("cx", d.get("x"))),
                        d.get("centerY", d.get("cy", d.get("y"))),
                        d.get("radius", d.get("r")),
                    ]
                )
            )
        elif kind in ("LINE", "ARC"):
            cmd = (
                []
                if kind == "LINE"
                else ["ARC", d.get("angle", d.get("arcAngle", d.get("sweepAngle")))]
            )
            layer.append(_path([d["startX"], d["startY"], *cmd, d["endX"], d["endY"]]))
        else:
            raise ValueError("无法核验板框图元")
    spec = _build(layer or board)
    if board and layer:
        other = _build(board)
        if not _same_geometry(spec, other):
            raise ValueError("BOARD 与板框图元不一致")
    return spec


def extract_verified_outline_polygon(pcb_doc: Any) -> BoardOutlineSpec:
    try:
        return extract_outline_records(
            (row.kind, row.data) for row in pcb_doc.records if not getattr(row, "deleted", False)
        )
    except (KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise ValueError("板框记录无效") from exc


def _distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    x, y = p[0] - a[0], p[1] - a[1]
    t = max(0.0, min(1.0, (x * dx + y * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - t * dx, y - t * dy)


def nearest_outline_edge(
    point: Point, outline_spec: BoardOutlineSpec
) -> tuple[float, Point, Point]:
    """外部插拔只能使用外轮廓，内部孔洞不提供接口出口。"""
    return min((_distance(point, a, b), a, b) for a, b in _edges(outline_spec.polygon_mil))


def edge_direction(a: Point, b: Point) -> str:
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dy) > abs(dx):
        return "right" if dy > 0 else "left"
    return "bottom" if dx > 0 else "top"


def _box_distance(box: Box, a: Point, b: Point) -> float:
    # 分离轴为 X、Y 和线段法线。相交也包括整段落在矩形内部。
    x, y, r, t = box
    corners = ((x, y), (x, t), (r, y), (r, t))
    if (
        min(a[0], b[0]) <= r
        and max(a[0], b[0]) >= x
        and min(a[1], b[1]) <= t
        and max(a[1], b[1]) >= y
    ):
        sides = [_cross(a, b, p) for p in corners]
        if min(sides) <= _EPS and max(sides) >= -_EPS:
            return 0.0
    return min(
        *(math.hypot(max(x - u, u - r, 0), max(y - v, v - t, 0)) for u, v in (a, b)),
        *(_distance(p, a, b) for p in corners),
    )


def nearest_box_edge(
    box: Box, spec: BoardOutlineSpec, *, include_holes: bool = False
) -> tuple[float, Point, Point]:
    rings = (spec.polygon_mil, *spec.holes_mil) if include_holes else (spec.polygon_mil,)
    x, y, r, t = box
    best = (math.inf, (0.0, 0.0), (0.0, 0.0))
    for ring in rings:
        for a, b in _edges(ring):
            limit = best[0]
            if (
                max(a[0], b[0]) < x - limit
                or min(a[0], b[0]) > r + limit
                or max(a[1], b[1]) < y - limit
                or min(a[1], b[1]) > t + limit
            ):
                continue
            best = min(best, (_box_distance(box, a, b), a, b))
    return best


def box_inside_outline(box: Box, outline_spec: BoardOutlineSpec, margin_mil: float = 0.0) -> bool:
    spec = outline_spec
    if not math.isfinite(margin_mil) or margin_mil < 0:
        return False
    if not spec.irregular:
        left, bottom, right, top = spec.bounds
        inner = left + margin_mil, bottom + margin_mil, right - margin_mil, top - margin_mil
        return box_inside_rounded_rect(box, inner, max(0.0, spec.corner_radius_mil - margin_mil))
    x, y, r, t = box
    if not (x <= r and y <= t and all(map(math.isfinite, box))):
        return False
    gap = max(_EPS, margin_mil - 1e-6)
    for ring in (spec.polygon_mil, *spec.holes_mil):
        # 环与闭矩形不相交时，连通性保证四角及整个矩形的奇偶性一致。
        if _inside((x, y), ring) != (ring is spec.polygon_mil):
            return False
        for a, b in _edges(ring):
            if (
                (a[0] < x - gap and b[0] < x - gap)
                or (a[0] > r + gap and b[0] > r + gap)
                or (a[1] < y - gap and b[1] < y - gap)
                or (a[1] > t + gap and b[1] > t + gap)
            ):
                continue
            if _box_distance(box, a, b) < gap:
                return False
    return True


def sample_interior_points(
    outline_spec: BoardOutlineSpec, step_mil: float, margin_mil: float = 0.0
) -> Iterator[Point]:
    if not math.isfinite(step_mil) or step_mil <= 0:
        raise ValueError("采样间距必须为正")
    x, y, r, t = outline_spec.bounds
    nx, ny = math.ceil((r - x) / step_mil), math.ceil((t - y) / step_mil)
    for j in range(ny):
        v = y + (j + 0.5) * (t - y) / ny
        for i in range(nx):
            u = x + (i + 0.5) * (r - x) / nx
            if box_inside_outline((u, v, u, v), outline_spec, margin_mil):
                yield (u, v)


def box_inside_rounded_rect(box: Box, bounds: Box, corner_radius_mil: float) -> bool:
    """两轴最大偏移的组合就是四个顶点中距圆心区域最远的顶点。"""
    a, b, c, d = bounds
    x, y, right, top = box
    if not (a <= x <= right <= c and b <= y <= top <= d):
        return False
    r = corner_radius_mil
    if r == 0:
        return True
    dx = max(a + r - x, right - (c - r), 0.0)
    dy = max(b + r - y, top - (d - r), 0.0)
    return math.hypot(dx, dy) <= r + 1e-6


def unverified_outline() -> dict[str, Any]:
    """保留历史诊断字段，不从器件位置猜测板框。"""
    return dict(
        min_x=0.0,
        min_y=0.0,
        max_x=0.0,
        max_y=0.0,
        width_mil=0.0,
        height_mil=0.0,
        width_mm=0.0,
        height_mm=0.0,
        corner_radius_mil=0.0,
    )


def connector_exit_strip(
    box: Box, spec: BoardOutlineSpec, margin: float
) -> tuple[float, str, Box, bool]:
    """沿最近外边的主轴投影整个插头带宽。遇槽孔、回折板边或再次入板均不可通行。"""
    _, a, b = nearest_box_edge(box, spec)
    edge = edge_direction(a, b)
    axis = 0 if edge in ("left", "right") else 1
    sign = 1 if edge in ("top", "right") else -1
    face = box[axis + 2 if sign > 0 else axis]
    lo, hi = box[1 - axis] - margin, box[3 - axis] + margin
    mid = (lo + hi) / 2
    travel = math.inf
    depth = 0.0
    blocked = not box_inside_outline(box, spec)
    # 在带宽边界处裁剪每条线段。所有投影极值只可能出现在裁剪后的端点。
    for ring in (spec.polygon_mil, *spec.holes_mil):
        for i, p in enumerate(ring):
            q = ring[(i + 1) % len(ring)]
            u, v = p[1 - axis], q[1 - axis]
            if max(u, v) < lo or min(u, v) > hi:
                continue
            start, end = sign * (p[axis] - face), sign * (q[axis] - face)
            if max(start, end) < 0:
                continue
            if abs(u - v) < 1e-10:
                blocked = True
                continue
            slope = (end - start) / (v - u)
            low = start + (max(lo, min(u, v)) - u) * slope
            high = start + (min(hi, max(u, v)) - u) * slope
            if max(low, high) < 0:
                continue
            if (
                ring is not spec.polygon_mil
                or sign * (1 - 2 * axis) * (v - u) <= 0
                or min(low, high) < 0
            ):
                blocked = True
            depth = max(depth, low, high)
            if min(u, v) <= mid <= max(u, v):
                travel = min(travel, start + (mid - u) * slope)
    if not math.isfinite(travel):
        travel, blocked = 0.0, True
    far = face + sign * depth
    lower, upper = min(face, far), max(face, far)
    strip = (lower, lo, upper, hi) if axis == 0 else (lo, lower, hi, upper)
    return travel, edge, strip, blocked
