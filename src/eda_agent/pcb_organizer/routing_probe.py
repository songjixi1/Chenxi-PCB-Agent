"""只读局部通道探针：多接入点、同层 0/45/90° 搜索。不生成走线对象。"""

from __future__ import annotations

import heapq
import math
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

from . import generic_board as geo
from .channel_geometry import geometry_context, segment_blockers, segment_min_margin
from .power_paths import MIL_MM

Row = dict[str, Any]
Point = tuple[float, float]
Key = tuple[str, str]


class _Reserved(NamedTuple):
    key: Key
    net: str
    layers: tuple[str, ...]
    box: tuple[float, float, float, float]
    capsule: tuple[Point, Point, float]


def _reserved_context(context: Row, reserved: list[Row] | None, *, current_gap_mil: float) -> Row:
    """用包围盒粗筛，再按圆头线段净距判定占用，不写板、不落铜。

    若占用线自身间距比当前试算线大，额外预扩差额，使两条线中心距至少为两线
    半宽之和加较大间距；当前试算的段净距检查只再加自己的半宽和间距。
    """
    if not reserved:
        return context
    pads = dict(context["pads"])
    features = list(context["features"])
    for index, item in enumerate(reserved):
        path = item.get("path") or []
        layer = str(item.get("layer") or "Top")
        net = str(item.get("net") or "")
        width_mm = float(item.get("width_mm") or 0.4)
        width_mil = float(item.get("width_mil") or width_mm / MIL_MM)
        reserved_gap_mil = float(item.get("gap_mm") or 0.0) / MIL_MM
        half = width_mil / 2 + max(0.0, reserved_gap_mil - current_gap_mil)
        for segment, (a, b) in enumerate(zip(path, path[1:], strict=False)):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            if math.dist((ax, ay), (bx, by)) <= _EPS:
                continue
            box = (min(ax, bx) - half, min(ay, by) - half, max(ax, bx) + half, max(ay, by) + half)
            key: Key = ("reserved", f"{index}:{segment}:{net}")
            feature = _Reserved(key, net, (layer,), box, ((ax, ay), (bx, by), half))
            pads[key] = feature
            features.append(feature)
    return {**context, "pads": pads, "features": features}


_LAYERS = ("Top", "Bottom")
_EPS = 1e-8
_DIRS = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))
PROBE_OPTIONS = frozenset(
    {
        "width_mm",
        "gap_mm",
        "layers",
        "window_margin_mil",
        "cell_mil",
        "budget",
        "turn_penalty",
        "hole_gap_mm",
        "edge_margin_mm",
        "keepout_margin_mm",
        "time_budget_s",
        "rule_source",
    }
)


def _octile(a: Point, b: Point, cell: float = 1.0) -> float:
    dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
    return (max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)) * cell


def _dir(dx: float, dy: float) -> int:
    # 屏幕/板坐标 y 正方向不同于图像坐标，但只做方向等价，不依赖方向名称。
    return int(round(math.atan2(dy, dx) / (math.pi / 4))) % 8


def _access(feature: Any) -> list[Row]:
    """在焊盘局部轮廓上采样再旋转，不能将包围盒的空角当成铜。"""
    w, h, shape, angle = feature.copper
    if shape not in ("RECT", "RECTANGLE", "OVAL", "ELLIPSE", "CIRCLE", "ROUND"):
        return []
    cx, cy = feature.center
    result = []
    for horizontal, sign in ((True, -1), (True, 1), (False, -1), (False, 1)):
        depth, span = (w / 2, h / 2) if horizontal else (h / 2, w / 2)
        for fraction in (-0.5, 0.0, 0.5):
            offset = span * fraction
            edge = depth
            if shape == "OVAL":
                radius = min(depth, span)
                arc = max(0.0, abs(offset) - (span - radius))
                edge = depth - radius + math.sqrt(max(0.0, radius**2 - arc**2))
            elif shape in ("ELLIPSE", "CIRCLE", "ROUND"):
                edge = depth * math.sqrt(1 - fraction**2)
            x, y = (edge * sign, offset) if horizontal else (offset, edge * sign)
            dx, dy = geo.rot_pt(x, y, angle)
            side = (
                ("left" if dx < 0 else "right")
                if abs(dx) > abs(dy)
                else ("bottom" if dy < 0 else "top")
            )
            result.append(
                dict(
                    point=(cx + dx, cy + dy),
                    side=side,
                    outward=_dir(dx, dy),
                    basis=f"{shape.lower()}_contour",
                )
            )
    return result


def _two_paths(a: Point, b: Point) -> list[list[Point]]:
    """返回 octile 最短的两种 45°/轴向折线路径；不把任意角直线当作 45° 可走。"""
    x0, y0 = a
    x1, y1 = b
    dx, dy = x1 - x0, y1 - y0
    sx = 0 if dx == 0 else (1 if dx > 0 else -1)
    sy = 0 if dy == 0 else (1 if dy > 0 else -1)
    ax, ay = abs(dx), abs(dy)
    if ax == 0 and ay == 0:
        return [[a]]
    if ax >= ay:
        first = (x0 + sx * ay, y1)
        second = (x1 - sx * ay, y0)
        paths = [[a, first, b], [a, (x1, y0), b]]
        if sy == 0:
            paths = [[a, (x1, y0), b]]
        elif ay == 0:
            paths = [[a, (x1, y0), b]]
        else:
            paths = [[a, first, b], [a, second, b]]
    else:
        paths = [[a, (x1, y0 + sy * ax), b], [a, (x0, y1 - sy * ax), b]]
    # 去重并去掉重合中间点。
    cleaned: list[list[Point]] = []
    for path in paths:
        compact: list[Point] = []
        for point in path:
            if (
                not compact
                or abs(point[0] - compact[-1][0]) > _EPS
                or abs(point[1] - compact[-1][1]) > _EPS
            ):
                compact.append(point)
        if compact not in cleaned:
            cleaned.append(compact)
    return cleaned


def _box_gap_between(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def _path_length(path: list[Point]) -> float:
    return sum(math.dist(a, b) for a, b in zip(path, path[1:], strict=False))


def _turns(path: list[Point]) -> int:
    dirs = [
        _dir(b[0] - a[0], b[1] - a[1])
        for a, b in zip(path, path[1:], strict=False)
        if math.dist(a, b) > _EPS
    ]
    return sum(a != b for a, b in zip(dirs, dirs[1:], strict=False))


def _compress(path: list[Point]) -> list[Point]:
    """合并共线中间点，保留入口出口和真实转角。"""
    if len(path) < 3:
        return path
    result: list[Point] = [path[0]]
    for point in path[1:]:
        if len(result) >= 2:
            a, b = result[-2], result[-1]
            cross = (b[0] - a[0]) * (point[1] - b[1]) - (b[1] - a[1]) * (point[0] - b[0])
            if abs(cross) <= _EPS:
                result[-1] = point
                continue
        result.append(point)
    return result


def _min_margin(
    context: Row, path: list[Point], *, net: str, layer: str, width_mil: float, gap_mil: float
) -> float | None:
    values = []
    for a, b in zip(path, path[1:], strict=False):
        margin = segment_min_margin(
            context, a, b, net=net, layer=layer, width_mil=width_mil, gap_mil=gap_mil
        )
        if margin is not None:
            values.append(margin)
    return min(values) if values else None


def _blockers(
    context: Row,
    path: list[Point],
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float,
    edge_margin_mil: float,
    keepout_margin_mil: float,
) -> list[Key]:
    blocked: set[Key] = set()
    for a, b in zip(path, path[1:], strict=False):
        blocked.update(
            segment_blockers(
                context,
                a,
                b,
                net=net,
                layer=layer,
                width_mil=width_mil,
                gap_mil=gap_mil,
                hole_gap_mil=hole_gap_mil,
                edge_margin_mil=edge_margin_mil,
                keepout_margin_mil=keepout_margin_mil,
            )
        )
    return sorted(blocked)


def _direct(
    context: Row,
    starts: list[Row],
    goals: list[Row],
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float,
    edge_margin_mil: float,
    keepout_margin_mil: float,
) -> Row:
    best: Row | None = None
    blocked: set[Key] = set()
    for start in starts:
        for goal in goals:
            for path in _two_paths(start["point"], goal["point"]):
                blockers = _blockers(
                    context,
                    path,
                    net=net,
                    layer=layer,
                    width_mil=width_mil,
                    gap_mil=gap_mil,
                    hole_gap_mil=hole_gap_mil,
                    edge_margin_mil=edge_margin_mil,
                    keepout_margin_mil=keepout_margin_mil,
                )
                if blockers:
                    blocked.update(blockers)
                    continue
                length = _path_length(path)
                candidate = dict(
                    status="DIRECT_CLEAR",
                    path=[list(point) for point in path],
                    length_mil=length,
                    turns=_turns(path),
                    min_margin_mil=_min_margin(
                        context, path, net=net, layer=layer, width_mil=width_mil, gap_mil=gap_mil
                    ),
                    blockers=[],
                    access=[start["side"], goal["side"]],
                    access_basis=[start["basis"], goal["basis"]],
                )
                if best is None or length < best["length_mil"]:
                    best = candidate
    if best is not None:
        return best
    return dict(status="WINDOW_NOT_FOUND", blockers=[list(key) for key in sorted(blocked)])


def _astar(
    context: Row,
    starts: list[Row],
    goals: list[Row],
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float,
    edge_margin_mil: float,
    keepout_margin_mil: float,
    origin: Point,
    cell: float,
    columns: int,
    rows: int,
    budget: int,
    time_budget_s: float,
    turn_penalty: float,
) -> Row:
    deadline = time.perf_counter() + time_budget_s
    from functools import lru_cache

    @lru_cache(maxsize=100000)
    def allowed(a: Point, b: Point) -> bool:
        return not segment_blockers(
            context,
            a,
            b,
            net=net,
            layer=layer,
            width_mil=width_mil,
            gap_mil=gap_mil,
            hole_gap_mil=hole_gap_mil,
            edge_margin_mil=edge_margin_mil,
            keepout_margin_mil=keepout_margin_mil,
        )

    goal_points = [goal["point"] for goal in goals]
    goal_nodes = [("a", 1, index) for index in range(len(goals))]
    start_nodes = [("a", 0, index) for index in range(len(starts))]
    nodes: dict[tuple[Any, ...], Point] = {
        ("a", 0, i): start["point"] for i, start in enumerate(starts)
    }
    nodes.update({("a", 1, i): goal["point"] for i, goal in enumerate(goals)})

    def point(node: tuple[Any, ...]) -> Point:
        if node in nodes:
            x, y = nodes[node]
            return float(x), float(y)
        _, i, j = node
        return origin[0] + i * cell, origin[1] + j * cell

    def heuristic(node: tuple[Any, ...]) -> float:
        p = point(node)
        return min(_octile(p, goal) for goal in goal_points) if goal_points else math.inf

    def add_neighbors(
        node: tuple[Any, ...], current: Point
    ) -> list[tuple[tuple[Any, ...], Point, int]]:
        result = []
        if node[0] == "g":
            _, i, j = node
            for di, dj in _DIRS:
                ni, nj = i + di, j + dj
                if 0 <= ni < columns and 0 <= nj < rows:
                    nxt = ("g", ni, nj)
                    result.append(
                        (nxt, (origin[0] + ni * cell, origin[1] + nj * cell), _dir(di, dj))
                    )
            for idx, goal in enumerate(goals):
                if math.dist(current, goal["point"]) <= cell * math.sqrt(2) + _EPS:
                    result.append(
                        (
                            ("a", 1, idx),
                            goal["point"],
                            _dir(goal["point"][0] - current[0], goal["point"][1] - current[1]),
                        )
                    )
        elif node[0] == "a" and node[1] == 0:
            for idx in range(len(goals)):
                if math.dist(current, goals[idx]["point"]) <= cell * math.sqrt(2) + _EPS:
                    result.append(
                        (
                            ("a", 1, idx),
                            goals[idx]["point"],
                            _dir(
                                goals[idx]["point"][0] - current[0],
                                goals[idx]["point"][1] - current[1],
                            ),
                        )
                    )
            x, y = current
            fi = round((x - origin[0]) / cell)
            fj = round((y - origin[1]) / cell)
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    ni, nj = fi + di, fj + dj
                    if 0 <= ni < columns and 0 <= nj < rows:
                        next_point = (origin[0] + ni * cell, origin[1] + nj * cell)
                        result.append(
                            (
                                ("g", ni, nj),
                                next_point,
                                _dir(next_point[0] - current[0], next_point[1] - current[1]),
                            )
                        )
        return result

    # state = (node, incoming direction)
    start_dirs = {("a", 0, i): start["outward"] for i, start in enumerate(starts)}
    heap: list[tuple[float, float, tuple[Any, ...], int | None]] = []
    distances: dict[tuple[Any, ...], float] = {}
    came: dict[tuple[Any, ...], tuple[Any, ...] | None] = {}
    bends: dict[tuple[Any, ...], list[Point]] = {}
    for node in start_nodes:
        state = (node, start_dirs[node])
        distances[state] = 0.0
        came[state] = None
        heapq.heappush(heap, (heuristic(node), 0.0, node, state[1]))
    expanded = 0
    while heap:
        _, cost, node, incoming = heapq.heappop(heap)
        state = (node, incoming)
        if cost > distances.get(state, math.inf) + _EPS:
            continue
        expanded += 1
        if expanded > budget:
            return dict(
                status="BUDGET_EXCEEDED", expanded=expanded, budget=budget, budget_kind="nodes"
            )
        if expanded % 128 == 0 and time.perf_counter() > deadline:
            return dict(
                status="BUDGET_EXCEEDED",
                expanded=expanded,
                budget=budget,
                budget_kind="time",
                budget_seconds=time_budget_s,
            )
        if node in goal_nodes:
            path_states = []
            cursor: tuple[Any, ...] | None = state
            while cursor is not None:
                path_states.append(cursor)
                cursor = came.get(cursor)
            path_states.reverse()
            points = []
            for visit in path_states:
                points.extend(bends.get(visit, []))
                points.append(point(visit[0]))
            path: list[Point] = []
            for p in points:
                if not path or math.dist(p, path[-1]) > _EPS:
                    path.append(p)
            path = _compress(path)
            for first, last in zip(path, path[1:], strict=False):
                dx, dy = abs(first[0] - last[0]), abs(first[1] - last[1])
                if min(dx, dy, abs(dx - dy)) > _EPS or not allowed(first, last):
                    return dict(status="GEOMETRY_MISSING", reason="压缩后路径复核异常")
            return dict(
                status="FOUND",
                path=[list(p) for p in path],
                length_mil=_path_length(path),
                search_cost=cost,
                turns=_turns(path),
                expanded=expanded,
            )
        for nxt, nxt_point, _turn in add_neighbors(node, point(node)):
            if nxt[0] == "a" and nxt[1] == 0:
                continue
            step = math.dist(point(node), nxt_point)
            if step <= _EPS:
                if not (nxt[0] == "a" and nxt[1] == 1):
                    continue
                step = 0.0
            here = point(node)
            alternatives = (
                _two_paths(here, nxt_point)
                if node[0] == "a" or nxt[0] == "a"
                else [[here, nxt_point]]
            )
            for leg in alternatives:
                next_dir = incoming
                new_cost = cost
                for first, last in zip(leg, leg[1:], strict=False):
                    heading = _dir(last[0] - first[0], last[1] - first[1])
                    new_cost += math.dist(first, last) + (
                        turn_penalty if next_dir is not None and next_dir != heading else 0.0
                    )
                    next_dir = heading
                # 无转角代价时，同一点只需保留最短前缀。
                next_state = (nxt, next_dir if turn_penalty else 0)
                if new_cost + _EPS >= distances.get(next_state, math.inf):
                    continue
                if not all(allowed(first, last) for first, last in zip(leg, leg[1:], strict=False)):
                    continue
                distances[next_state] = new_cost
                came[next_state] = state
                bends[next_state] = leg[1:-1]
                heapq.heappush(heap, (new_cost + heuristic(nxt), new_cost, nxt, next_state[1]))
    return dict(status="WINDOW_NOT_FOUND", expanded=expanded, budget=budget)


def _probe_layer(
    context: Row,
    starts: list[Row],
    goals: list[Row],
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float,
    edge_margin_mil: float,
    keepout_margin_mil: float,
    window_margin_mil: float,
    cell_mil: float | None,
    budget: int,
    time_budget_s: float,
    turn_penalty: float,
) -> Row:
    direct = _direct(
        context,
        starts,
        goals,
        net=net,
        layer=layer,
        width_mil=width_mil,
        gap_mil=gap_mil,
        hole_gap_mil=hole_gap_mil,
        edge_margin_mil=edge_margin_mil,
        keepout_margin_mil=keepout_margin_mil,
    )
    if direct["status"] == "DIRECT_CLEAR":
        direct["layer"] = layer
        return direct
    radius = width_mil / 2 + gap_mil
    cell = cell_mil or max(2.0, min(10.0, radius / 2))
    xs = [start["point"][0] for start in starts] + [goal["point"][0] for goal in goals]
    ys = [start["point"][1] for start in starts] + [goal["point"][1] for goal in goals]
    if not xs or not ys:
        return dict(status="GEOMETRY_MISSING", reason="探针没有可用局部特征")
    min_x, max_x, min_y, max_y = min(xs), max(xs), min(ys), max(ys)
    attempts: list[Row] = []
    deadline = time.perf_counter() + time_budget_s
    for factor in (1.0, 2.0):
        if attempts and attempts[-1]["status"] in ("FOUND", "DIRECT_CLEAR"):
            break
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            attempts.append(dict(status="BUDGET_EXCEEDED", budget_kind="time"))
            break
        margin = window_margin_mil * factor
        left, right = min_x - margin, max_x + margin
        bottom, top = min_y - margin, max_y + margin
        origin = (math.floor(left / cell) * cell, math.floor(bottom / cell) * cell)
        columns = max(1, int(math.ceil((right - origin[0]) / cell)) + 1)
        rows = max(1, int(math.ceil((top - origin[1]) / cell)) + 1)
        result = _astar(
            context,
            starts,
            goals,
            net=net,
            layer=layer,
            width_mil=width_mil,
            gap_mil=gap_mil,
            hole_gap_mil=hole_gap_mil,
            edge_margin_mil=edge_margin_mil,
            keepout_margin_mil=keepout_margin_mil,
            origin=origin,
            cell=cell,
            columns=columns,
            rows=rows,
            budget=budget,
            time_budget_s=remaining,
            turn_penalty=turn_penalty,
        )
        result.update(
            layer=layer,
            window_mil=[round(left, 4), round(bottom, 4), round(right, 4), round(top, 4)],
            grid={
                "origin_mil": [round(origin[0], 4), round(origin[1], 4)],
                "cell_mil": round(cell, 4),
                "columns": columns,
                "rows": rows,
            },
        )
        if result["status"] == "FOUND":
            result["min_margin_mil"] = _min_margin(
                context,
                [tuple(p) for p in result["path"]],
                net=net,
                layer=layer,
                width_mil=width_mil,
                gap_mil=gap_mil,
            )
        attempts.append(result)
        if result["status"] == "BUDGET_EXCEEDED":
            break
    best = next((row for row in attempts if row["status"] == "FOUND"), attempts[-1])
    best["attempts"] = [
        dict(status=row["status"], window_mil=row.get("window_mil"), expanded=row.get("expanded"))
        for row in attempts
    ]
    if best["status"] == "FOUND":
        best["direct_blockers"] = direct.get("blockers", [])
    if best["status"] == "WINDOW_NOT_FOUND":
        best["blockers"] = direct.get("blockers", [])
    return best


def probe(
    board: Row,
    poses: Mapping[str, Any],
    start: Key,
    end: Key,
    *,
    net: str,
    width_mm: float = 0.4,
    gap_mm: float = 0.15,
    layers: tuple[str, ...] | None = None,
    window_margin_mil: float = 120.0,
    cell_mil: float | None = None,
    budget: int = 20000,
    time_budget_s: float = 5.0,
    turn_penalty: float = 0.0,
    hole_gap_mm: float | None = None,
    edge_margin_mm: float | None = None,
    keepout_margin_mm: float | None = None,
    reserved: list[Row] | None = None,
    rule_source: str = "legacy_default_or_plan",
) -> Row:
    """单个焊盘对的只读同层探针。所有状态均为试算，不代表多网同时可通。"""
    started = time.perf_counter()
    base = {
        "net": net,
        "start": list(start),
        "end": list(end),
        "width_mm": width_mm,
        "gap_mm": gap_mm,
        "rule_source": rule_source,
        "single_net": True,
        "simultaneous": False,
        "approximation": "contour_access_with_conservative_obstacles",
        "budget": budget,
        "time_budget_s": time_budget_s,
        "window_margin_mil": window_margin_mil,
        "cell_mil": cell_mil,
        "turn_penalty_mil": turn_penalty,
        "hole_gap_mm": hole_gap_mm,
        "edge_margin_mm": edge_margin_mm,
        "keepout_margin_mm": keepout_margin_mm,
        "reserved_count": len(reserved or []),
        "reserved_basis": "round_segment_clearance" if reserved else None,
        "note": "局部单网试算；不生成走线、过孔或铜皮，单网成功不等于多网同时可通。",
    }
    try:
        if (
            not all(math.isfinite(t) and t >= 0 for t in (gap_mm, turn_penalty, window_margin_mil))
            or any(
                not math.isfinite(t) or t < 0
                for t in (hole_gap_mm, edge_margin_mm, keepout_margin_mm)
                if t is not None
            )
            or not all(math.isfinite(t) and t > 0 for t in (width_mm, budget, time_budget_s))
            or cell_mil is not None
            and (not math.isfinite(cell_mil) or cell_mil <= 0)
        ):
            raise ValueError("试探参数无效")
        context = geometry_context(board, poses)
        if hole_gap_mm is None:
            context.update(terminal_rings={start, end}, terminal_net=net)
            base["ring_rule"] = "同网镀孔端点按铜接环试算，线边不侵入钻孔；未签核制造规则"
        pads = context["pads"]
        start_feature, end_feature = pads.get(start), pads.get(end)
        if (
            not start_feature
            or not end_feature
            or not net
            or start_feature.net != net
            or end_feature.net != net
        ):
            return {
                **base,
                "status": "GEOMETRY_MISSING",
                "reason": "端点缺失、网络不符或非同一网络",
            }
        common = [
            layer
            for layer in _LAYERS
            if layer in start_feature.layers
            and layer in end_feature.layers
            and (layers is None or layer in layers)
        ]
        base["common_layers"] = common
        if not common:
            return {**base, "status": "NEEDS_LAYER_CHANGE", "reason": "共同允许层为空，未验证过孔"}
        width_mil = width_mm / MIL_MM
        gap_mil = gap_mm / MIL_MM
        hole_gap_mil = (gap_mm if hole_gap_mm is None else hole_gap_mm) / MIL_MM
        edge_margin_mil = (
            width_mm / 2 + gap_mm if edge_margin_mm is None else edge_margin_mm
        ) / MIL_MM
        keepout_margin_mil = (
            width_mm / 2 + gap_mm if keepout_margin_mm is None else keepout_margin_mm
        ) / MIL_MM
        context = _reserved_context(context, reserved, current_gap_mil=gap_mil)
        starts, goals = _access(start_feature), _access(end_feature)
        if not starts or not goals:
            return {**base, "status": "GEOMETRY_MISSING", "reason": "缺少可核实的端点铜轮廓"}
        by_layer = {}
        for layer in common:

            def accessible(points: list[Row], side: str) -> list[Row]:
                return [
                    x
                    for x in points
                    if not segment_blockers(
                        context,
                        x["point"],
                        x["point"],
                        net=net,
                        layer=side,
                        width_mil=width_mil,
                        gap_mil=gap_mil,
                        hole_gap_mil=hole_gap_mil,
                        edge_margin_mil=edge_margin_mil,
                        keepout_margin_mil=keepout_margin_mil,
                    )
                ]

            src, dst = accessible(starts, layer), accessible(goals, layer)
            counts = dict(start=len(src), end=len(dst), sampled=[len(starts), len(goals)])
            if not src or not dst:
                by_layer[layer] = dict(
                    status="NO_ACCESS_SAMPLE",
                    access=counts,
                    expanded=0,
                    reason="端点未找到合法接入样本，未启动搜索；不代表不可布通",
                )
                continue
            by_layer[layer] = _probe_layer(
                context,
                src,
                dst,
                net=net,
                layer=layer,
                width_mil=width_mil,
                gap_mil=gap_mil,
                hole_gap_mil=hole_gap_mil,
                edge_margin_mil=edge_margin_mil,
                keepout_margin_mil=keepout_margin_mil,
                window_margin_mil=window_margin_mil,
                cell_mil=cell_mil,
                budget=budget,
                time_budget_s=time_budget_s,
                turn_penalty=turn_penalty,
            )
            by_layer[layer]["access_counts"] = counts
        priority = {"DIRECT_CLEAR": 4, "FOUND": 3, "WINDOW_NOT_FOUND": 2, "BUDGET_EXCEEDED": 1}
        best_layer = max(common, key=lambda layer: priority.get(str(by_layer[layer]["status"]), 0))
        best = by_layer[best_layer]
        center_distance = math.dist(start_feature.center, end_feature.center) * MIL_MM
        unobstructed = min(_octile(s["point"], g["point"]) for s in starts for g in goals)
        length_mil = best.get("length_mil")
        return {
            **base,
            "status": best["status"],
            "best_layer": best_layer,
            "layers": by_layer,
            **{
                key: best[key]
                for key in (
                    "path",
                    "length_mil",
                    "search_cost",
                    "turns",
                    "min_margin_mil",
                    "blockers",
                    "direct_blockers",
                    "expanded",
                    "budget_kind",
                    "budget_seconds",
                    "window_mil",
                    "grid",
                    "attempts",
                    "access",
                    "access_basis",
                )
                if key in best
            },
            "center_distance_mm": center_distance,
            "edge_clearance_mm": _box_gap_between(start_feature.box, end_feature.box) * MIL_MM,
            "unobstructed_octile_mil": unobstructed,
            "detour_ratio": (
                float(length_mil) / unobstructed
                if unobstructed > _EPS and isinstance(length_mil, (int, float))
                else None
            ),
            "elapsed_seconds": round(time.perf_counter() - started, 4),
            "reason": best.get("reason", ""),
        }
    except Exception as exc:  # 分析失败不阻断其他独立检查
        return {
            **base,
            "status": "GEOMETRY_MISSING",
            "reason": str(exc),
            "elapsed_seconds": round(time.perf_counter() - started, 4),
        }


def probe_group(
    board: Row,
    poses: Mapping[str, Any],
    requests: list[Row],
    *,
    orders: list[str] | None = None,
    order_limit: int | None = None,
    **options: Any,
) -> Row:
    """对一组独立连接做带临时占用的顺序试算，比较输入顺序是否敏感。

    先逐条单独试算，再按每种顺序把已找到的路径作为临时占用（不同线宽按中心距
    重算）继续试算。临时占用只在本次调用内存在，结束即释放；这不是实际布线，
    也不是多网同时通过的证明，只用于暴露通道竞争和输入顺序风险。
    """
    started = time.perf_counter()
    settings = {key: value for key, value in options.items() if key in PROBE_OPTIONS}
    width_mm = float(settings.get("width_mm", 0.4))
    gap_mm = float(settings.get("gap_mm", 0.15))
    items: list[Row] = []
    for index, request in enumerate(requests):
        start, end = request.get("start"), request.get("end")
        if not isinstance(start, (list, tuple)) or not isinstance(end, (list, tuple)):
            continue
        net = str(request.get("net") or "")
        key = str(request.get("key") or f"{net}:{index}")
        items.append(
            {
                "key": key,
                "net": net,
                "start": [str(start[0]), str(start[1])],
                "end": [str(end[0]), str(end[1])],
                "width_mm": float(request.get("width_mm", width_mm)),
                "gap_mm": float(request.get("gap_mm", gap_mm)),
            }
        )
    if order_limit is not None:
        items = items[: max(0, int(order_limit))]
    single: list[Row] = []
    for item in items:
        per = {**settings, "width_mm": item["width_mm"], "gap_mm": item["gap_mm"]}
        result = probe(
            board, poses, tuple(item["start"]), tuple(item["end"]), net=item["net"], **per
        )
        single.append(
            {
                "key": item["key"],
                "net": item["net"],
                "width_mm": item["width_mm"],
                "gap_mm": item["gap_mm"],
                "status": result.get("status"),
                "best_layer": result.get("best_layer"),
                "length_mil": result.get("length_mil"),
                "turns": result.get("turns"),
                "detour_ratio": result.get("detour_ratio"),
                "min_margin_mil": result.get("min_margin_mil"),
                "blockers": result.get("blockers", []),
                "direct_blockers": result.get("direct_blockers", []),
                "budget_kind": result.get("budget_kind"),
                "elapsed_seconds": result.get("elapsed_seconds"),
                "path": result.get("path"),
            }
        )
    if (
        not items
        or len({x["key"] for x in items}) != len(items)
        or len(items) != len(requests[:order_limit])
    ):
        raise ValueError("成组试探缺少连接或键重复")
    by_key = {item["key"]: item for item in items}
    solo = {item["key"]: item for item in single}
    selections: list[tuple[str, list[Row]]] = []
    for name in orders or ["forward", "reverse"]:
        if name == "forward":
            selections.append((name, items))
        elif name == "reverse":
            selections.append((name, list(reversed(items))))
        elif isinstance(name, str):
            selections.append((name, [by_key[key] for key in name.split(",") if key in by_key]))
    if any(
        len(seq) != len(items) or {i["key"] for i in seq} != set(by_key) for _, seq in selections
    ):
        raise ValueError("试探顺序必须完整且不重复")
    order_rows: list[Row] = []
    for name, sequence in selections:
        reserved: list[Row] = []
        placed = 0
        failed = 0
        steps = []
        for item in sequence:
            per = {**settings, "width_mm": item["width_mm"], "gap_mm": item["gap_mm"]}
            result = (
                solo[item["key"]]
                if not reserved
                else probe(
                    board,
                    poses,
                    tuple(item["start"]),
                    tuple(item["end"]),
                    net=item["net"],
                    reserved=reserved,
                    **per,
                )
            )
            ok = result.get("status") in ("DIRECT_CLEAR", "FOUND")
            steps.append(
                {
                    "key": item["key"],
                    "net": item["net"],
                    "width_mm": item["width_mm"],
                    "gap_mm": item["gap_mm"],
                    "status": result.get("status"),
                    "best_layer": result.get("best_layer"),
                    "length_mil": result.get("length_mil"),
                    "turns": result.get("turns"),
                    "min_margin_mil": result.get("min_margin_mil"),
                    "blockers": result.get("blockers", []),
                    "budget_kind": result.get("budget_kind"),
                    "path": result.get("path"),
                    "placed": ok,
                }
            )
            if ok:
                placed += 1
                reserved.append(
                    {
                        "net": item["net"],
                        "layer": result.get("best_layer"),
                        "width_mm": item["width_mm"],
                        "gap_mm": item["gap_mm"],
                        "path": result.get("path") or [],
                    }
                )
            else:
                failed += 1
        order_rows.append({"order": name, "placed": placed, "failed": failed, "steps": steps})
    placed_counts = [row["placed"] for row in order_rows]
    failed_sets = [
        sorted(step["key"] for step in row["steps"] if not step["placed"]) for row in order_rows
    ]
    order_sensitive = len(set(placed_counts)) > 1 or any(
        failed != failed_sets[0] for failed in failed_sets[1:]
    )
    uncertain = any(
        step["status"]
        in ("BUDGET_EXCEEDED", "GEOMETRY_MISSING", "NO_ACCESS_SAMPLE", "NEEDS_LAYER_CHANGE")
        for row in order_rows
        for step in row["steps"]
    )
    all_placed = bool(order_rows) and all(row["failed"] == 0 for row in order_rows)
    some_placed = any(row["placed"] for row in order_rows)
    return {
        "status": "GROUP_UNKNOWN"
        if uncertain
        else "GROUP_FOUND"
        if all_placed
        else ("GROUP_PARTIAL" if some_placed else "GROUP_FAILED"),
        "simultaneous": False,
        "reserved_sequential": True,
        "reserved_basis": "round_segment_clearance",
        "width_mm": width_mm,
        "gap_mm": gap_mm,
        "budget": settings.get("budget", 20000),
        "time_budget_s": settings.get("time_budget_s", 5.0),
        "order_sensitive": None if uncertain else order_sensitive,
        "single": single,
        "single_all_found": bool(single)
        and all(row["status"] in ("DIRECT_CLEAR", "FOUND") for row in single),
        "single_success_count": sum(row["status"] in ("DIRECT_CLEAR", "FOUND") for row in single),
        "orders": order_rows,
        "request_count": len(items),
        "note": "临时占用只在本次调用内存在，结束即释放；顺序试验不是实际布线、不是多网同时可通证明。",
        "elapsed_seconds": round(time.perf_counter() - started, 4),
    }
