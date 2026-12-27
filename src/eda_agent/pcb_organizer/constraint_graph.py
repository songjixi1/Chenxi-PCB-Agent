"""模块局部约束与离线位姿适配。长度均为 mil，焊盘跨度按同网中心最短欧氏距离计。"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from itertools import combinations, product
from pathlib import Path

import contracts as c
from eda_agent.historical_assets.extraction import load_standalone_module
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.module_engine.net_classifier import _GROUND_PATTERNS, _POWER_PATTERNS, _match_any

from . import generic_board as geo
from .power_paths import Box, Point, Pose, Row, is_series_element


@dataclass(frozen=True)
class LocalPose:
    dx: float
    dy: float
    d_angle: float
    side_relation: str


@dataclass(frozen=True)
class ConstraintEdge:
    kind: str
    a: str
    b: str
    net: str = ""
    baseline_span_mil: float = 0.0
    max_span_mil: float = 0.0
    relation: LocalPose | None = None


@dataclass(frozen=True)
class ModuleConstraintGraph:
    anchor: str
    parts: dict[str, Row]
    local_poses: dict[str, LocalPose]
    edges: tuple[ConstraintEdge, ...]
    input_digest: str


def component_box(part: Row, pose: Pose) -> Box:
    boxes = [
        geo.world_bbox(part[k], *pose) for k in ("bbox", "body_bbox", "pad_bbox") if part.get(k)
    ]
    boxes.extend(geo.pad_world_bbox(p, *pose) for p in part["pads"])
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _points(part: Row, pose: Pose, net: str) -> list[Point]:
    points = []
    for pad in part["pads"]:
        if pad.get("net") == net:
            dx, dy = geo.rot_pt(pad["x"], pad["y"], pose[2])
            points.append((pose[0] + dx, pose[1] + dy))
    return points


def pad_span_mil(parts: dict[str, Row], poses: dict[str, Pose], a: str, b: str, net: str) -> float:
    return min(
        math.dist(x, y)
        for x, y in product(_points(parts[a], poses[a], net), _points(parts[b], poses[b], net))
    )


def _source(source: Path | str | Row, pcb: Row | None) -> tuple[Row, Row]:
    if isinstance(source, dict):
        if "pcb_layout" not in source:
            return source, {}
        card = source
    else:
        path = Path(source).resolve(strict=True)
        if path.is_file() and path.name != "module_card.json":
            return parse_layout_board(path), {}
        folder = path if path.is_dir() else path.parent
        # 历史布局层的只读几何入口未显式重导出，母版不适用宿主板解析器。
        from eda_agent.historical_assets.initial_layout import read_historical_board  # type: ignore[attr-defined]

        card = load_standalone_module(folder.parents[2], folder.parent.name, int(folder.name))
        pcb = read_historical_board(folder / "master.cbb.epro2")
        for p in pcb["components"]:
            if p["side"] == "Bottom":
                geo._orient_bottom(p)
    if pcb is None:
        raise ValueError("描述卡需配套 PCB 封装与焊盘几何")
    # 描述卡中的相对位姿为历史依据，不依赖宿主原点。
    if (
        card.get("master_cbb_sha256")
        and pcb.get("archive_sha256")
        and card["master_cbb_sha256"] != pcb["archive_sha256"]
    ):
        raise ValueError("母版几何与描述卡哈希不符")
    local = {r["uid"]: r for r in card["pcb_layout"]["members"]}
    rows = []
    for part in pcb["components"]:
        if part.get("uid") in local:
            r = local[part["uid"]]
            if part["des"] != r["designator"] or part["side"] != r["side"]:
                raise ValueError("母版位号或板面不符")
            rows.append(dict(part, x=r["dx_mil"], y=r["dy_mil"], ang=r["angle_deg"]))
    if len(rows) != len(local) or len({r["uid"] for r in rows}) != len(local):
        raise ValueError("母版焊盘几何不完整")
    return {"components": rows}, card


def extract_module_ccg(
    source: Path | str | Row, members: Collection[str] | None = None, *, pcb: Row | None = None
) -> ModuleConstraintGraph:
    """接受标准母版目录、描述卡加几何，或宿主路径/板字典及位号或 UID 集合。"""
    board, card = _source(source, pcb)
    rows = board["components"]
    selected = [
        p for p in rows if members is None or p["des"] in members or p.get("uid") in members
    ]
    parts = {p["des"]: deepcopy(p) for p in sorted(selected, key=lambda p: p["des"])}
    if (
        not parts
        or len(parts) != len(selected)
        or members is not None
        and (
            len(parts) != len(members)
            or set(members) - parts.keys() - {p.get("uid") for p in selected}
        )
    ):
        raise ValueError("模块成员为空、重复或身份不明")
    external = {v["net"] for p in rows if p["des"] not in parts for v in p["pads"] if v.get("net")}
    pins: dict[str, set[str]] = defaultdict(set)
    poses = {}
    for d, p in parts.items():
        poses[d] = (float(p["x"]), float(p["y"]), float(p["ang"]))
        if (
            not all(math.isfinite(v) for v in poses[d])
            or p.get("fp_verified") is False
            or p["side"] not in ("Top", "Bottom")
            or not p.get("bbox")
        ):
            raise ValueError(f"{d} 封装或板面未核实")
        for rect in (p.get("bbox"), p.get("body_bbox"), p.get("pad_bbox")):
            if rect and (
                len(rect) != 4
                or not all(map(math.isfinite, rect))
                or rect[0] >= rect[2]
                or rect[1] >= rect[3]
            ):
                raise ValueError(f"{d} 封装外框无效")
        for pad in p["pads"]:
            if not all(math.isfinite(pad[k]) for k in ("x", "y")) or any(
                not math.isfinite(pad[k]) or pad[k] <= 0 for k in ("w", "h") if k in pad
            ):
                raise ValueError(f"{d} 焊盘几何无效")
            if pad.get("net"):
                pins[pad["net"]].add(d)
    rails = {n for n in pins if _match_any(_GROUND_PATTERNS + _POWER_PATTERNS, n)}
    rails.update(r["name"] for r in card.get("ports", []) if r["net_class"] in ("POWER", "GROUND"))
    rails.update(board.get("power_nets", ()))
    private = (
        set(
            card["private_nets"]
            if "private_nets" in card
            else board.get("private_nets", pins.keys() - rails)
        )
        - external
    )

    def rank(d: str) -> tuple[int, int, str]:
        return -len(parts[d]["pads"]), -sum(len(ds) - 1 for ds in pins.values() if d in ds), d

    anchor = min(parts, key=rank)
    x, y, angle = poses[anchor]
    local = {}
    edges = []
    for d, (px, py, ang) in poses.items():
        rel = LocalPose(
            px - x,
            py - y,
            (ang - angle) % 360,
            "SAME" if parts[d]["side"] == parts[anchor]["side"] else "OPPOSITE",
        )
        local[d] = rel
        if d != anchor:
            edges.append(ConstraintEdge("ORIENTATION_AND_SIDE", anchor, d, relation=rel))
    caps = {
        d: frozenset(v["net"] for v in p["pads"])
        for d, p in parts.items()
        if geo._is_two_pin_capacitor({**p, "des": ""})
        or (p.get("kind") == "capacitor" and len(p["pads"]) == 2)
    }
    parallel = Counter(caps.values())
    for net, ds in sorted(pins.items()):
        for a, b in combinations(sorted(ds), 2):
            cap = b if a == anchor else a
            pair = caps.get(cap, frozenset())
            if (
                anchor in (a, b)
                and len(pair) == 2
                and all(anchor in pins[n] for n in pair)
                and (pair <= rails or parallel[pair] > 1)
            ):
                kind = "DECOUPLING_ADJACENCY"
            elif net in private and (
                len(ds) >= 3
                or any(d in caps or is_series_element(parts[d]) for d in (a, b))
                or sum(v.get("net") == net for d in ds for v in parts[d]["pads"]) > len(ds)
            ):
                kind = "CRITICAL_LOOP"
            else:
                continue
            span = pad_span_mil(parts, poses, a, b, net)
            edges.append(ConstraintEdge(kind, a, b, net, span, max(span * 1.25, span + 40.0)))
    raw = json.dumps([parts, [asdict(e) for e in edges]], sort_keys=True, allow_nan=False)
    return ModuleConstraintGraph(
        anchor, parts, local, tuple(edges), hashlib.sha256(raw.encode()).hexdigest()
    )


def _conflicts(
    g: ModuleConstraintGraph,
    poses: dict[str, Pose],
    bounds: Box,
    obstacles: Sequence[Box],
    gap: float,
    *,
    strict_gap: bool = False,
) -> list[str]:
    boxes = {d: component_box(g.parts[d], pose) for d, pose in poses.items()}
    gap_tol = 0.0 if strict_gap else 1e-8
    errors = []
    for d, b in boxes.items():
        excess = max(bounds[0] - b[0], bounds[1] - b[1], b[2] - bounds[2], b[3] - bounds[3])
        if excess > 1e-8:
            errors.append(f"{d} 越界 {excess:.6f} mil")
        for i, obs in enumerate(obstacles):
            if (value := geo.box_gap(b, obs)) < gap - gap_tol:
                errors.append(f"{d} 与障碍 {i} 净距 {value:.6f} < {gap:g} mil")
    for a, peer in combinations(boxes, 2):
        if (
            g.parts[a]["side"] == g.parts[peer]["side"]
            and (value := geo.box_gap(boxes[a], boxes[peer])) < gap - gap_tol
        ):
            errors.append(f"{a}/{peer} 碰撞或净距 {value:.6f} < {gap:g} mil")
    for e in g.edges:
        if e.a not in poses or e.b not in poses:
            continue
        if e.relation:
            same = g.parts[e.a]["side"] == g.parts[e.b]["side"]
            if same != (e.relation.side_relation == "SAME"):
                errors.append(f"{e.b} 板面关系改变")
        else:
            span = pad_span_mil(g.parts, poses, e.a, e.b, e.net)
            if span > e.max_span_mil + 1e-8:
                errors.append(f"{e.kind} {e.a}/{e.b} {e.net} {span:.6f} > {e.max_span_mil:.6f} mil")
    return errors


def _fit(
    g: ModuleConstraintGraph,
    start: dict[str, Pose],
    bounds: Box,
    obstacles: Sequence[Box],
    gap: float,
    fix_anchor: bool,
    plan_grid: bool,
) -> dict[str, Pose] | None:
    """按与核心的距离上限优先回溯。候选包括历史原点、边界、障碍相切线和中间空档。"""
    boxes = {d: component_box(g.parts[d], p) for d, p in start.items()}

    def area(b: Box) -> float:
        return (b[2] - b[0]) * (b[3] - b[1])

    if any(
        sum(area(b) for d, b in boxes.items() if g.parts[d]["side"] == side) > area(bounds) + 1e-7
        for side in ("Top", "Bottom")
    ):
        return None

    def priority(d: str) -> tuple[bool, float, float, str]:
        limit = min(
            (
                e.max_span_mil
                for e in g.edges
                if not e.relation and d in (e.a, e.b) and g.anchor in (e.a, e.b)
            ),
            default=math.inf,
        )
        return d != g.anchor, limit, -area(boxes[d]), d

    order = sorted(start, key=priority)
    trial: dict[str, Pose] = {}
    remaining = 6000
    allowance = 0

    def visit(i: int) -> bool:
        nonlocal remaining, allowance
        if i == len(order):
            return True
        d = order[i]
        x, y, ang = start[d]
        local = component_box(g.parts[d], (0.0, 0.0, ang))
        walls = [
            *obstacles,
            *(
                component_box(g.parts[k], p)
                for k, p in trial.items()
                if g.parts[k]["side"] == g.parts[d]["side"]
            ),
        ]

        def sites(axis: int) -> list[float]:
            origin = start[d][axis]
            if fix_anchor and d == g.anchor:
                return [origin]
            lo, hi = bounds[axis] - local[axis], bounds[axis + 2] - local[axis + 2]
            if lo > hi + 1e-8:
                return []
            grid = {lo, hi, min(hi, max(origin, lo))}
            tangent_low: list[float] = []
            tangent_high: list[float] = []
            if i == 0:
                for other in boxes.values():
                    extent = other[axis + 2] - other[axis] + gap
                    grid.update((lo + extent, hi - extent))
            for b in walls:
                left_t = b[axis] - gap - local[axis + 2]
                right_t = b[axis + 2] + gap - local[axis]
                grid.update((left_t, right_t))
                tangent_low.append(left_t)
                tangent_high.append(right_t)
            values = sorted(v for v in grid if lo <= v <= hi)
            choices = values + [(u + v) / 2 for u, v in zip(values, values[1:], strict=False)]
            if plan_grid:
                # 中点与边界取就近格点；障碍相切点额外向外留一格，避免 1e-13 浮点尾差导致严格 >= gap 失败。
                snapped: set[float] = set()
                for v in choices:
                    q = geo.plan_mil(v)
                    if lo <= q <= hi:
                        snapped.add(q)
                    else:
                        alt = geo.plan_mil(v + (0.0001 if q < v else -0.0001))
                        if lo <= alt <= hi:
                            snapped.add(alt)
                for v in tangent_low:
                    q = geo.plan_mil(v)
                    for cand in (
                        q if q <= v else geo.plan_mil(q - 0.0001),
                        geo.plan_mil(v - 0.0001),
                    ):
                        if lo <= cand <= hi:
                            snapped.add(cand)
                for v in tangent_high:
                    q = geo.plan_mil(v)
                    for cand in (
                        q if q >= v else geo.plan_mil(q + 0.0001),
                        geo.plan_mil(v + 0.0001),
                    ):
                        if lo <= cand <= hi:
                            snapped.add(cand)
                return sorted(snapped)
            return choices

        points = sorted(product(sites(0), sites(1)), key=lambda p: (math.dist(p, (x, y)), p))
        gap_tol = 0.0 if plan_grid else 1e-8
        for px, py in points:
            if i == 0 and remaining > 0:
                allowance = 0 if fix_anchor else remaining - 240
            if remaining <= 0:
                break
            box = component_box(g.parts[d], (px, py, ang))
            if any(geo.box_gap(box, b) < gap - gap_tol for b in walls):
                continue
            remaining -= 1
            trial[d] = px, py, ang
            if not _conflicts(g, trial, bounds, obstacles, gap, strict_gap=plan_grid) and visit(
                i + 1
            ):
                return True
            del trial[d]
            if i and remaining <= allowance:
                break
        return False

    return trial if visit(0) else None


def _interval(
    g: ModuleConstraintGraph,
    poses: dict[str, Pose],
    d: str,
    axis: int,
    bounds: Box,
    obstacles: Sequence[Box],
    gap: float,
) -> Point:
    """保持角度与另一轴不变时包含零的连续偏移区间。圆约束取所有同网焊盘对的并集。"""
    b = component_box(g.parts[d], poses[d])
    j = 1 - axis
    lo, hi = bounds[axis] - b[axis], bounds[axis + 2] - b[axis + 2]
    walls = [
        *obstacles,
        *(
            component_box(g.parts[k], p)
            for k, p in poses.items()
            if k != d and g.parts[k]["side"] == g.parts[d]["side"]
        ),
    ]
    for wall in walls:
        delta = max(b[j] - wall[j + 2], wall[j] - b[j + 2])
        if delta >= gap:
            continue
        reach = math.sqrt(max(0.0, gap**2 - max(delta, 0.0) ** 2))
        if wall[axis] >= b[axis + 2] - 1e-8:
            hi = min(hi, wall[axis] - b[axis + 2] - reach)
        else:
            lo = max(lo, wall[axis + 2] - b[axis] + reach)
    for e in g.edges:
        if e.relation or d not in (e.a, e.b):
            continue
        other = e.b if e.a == d else e.a
        intervals = []
        for a, z in product(
            _points(g.parts[d], poses[d], e.net), _points(g.parts[other], poses[other], e.net)
        ):
            q = e.max_span_mil**2 - (a[j] - z[j]) ** 2
            if q >= -1e-7:
                mid = z[axis] - a[axis]
                radius = math.sqrt(max(0.0, q))
                intervals.append((mid - radius, mid + radius))
        merged: list[Point] = []
        for left, r in sorted(intervals):
            if merged and left <= merged[-1][1] + 1e-8:
                merged[-1] = (merged[-1][0], max(merged[-1][1], r))
            else:
                merged.append((left, r))
        for left, right in merged:
            if left <= 1e-8 and right >= -1e-8:
                lo, hi = max(lo, left), min(hi, right)
                break
    return min(lo, 0.0), max(hi, 0.0)


@dataclass(frozen=True)
class PlacementResult:
    feasible: bool
    poses: dict[str, Pose]
    conflicts: tuple[str, ...] = ()
    suggestion_accepted: bool | None = None
    allowed_offsets_mil: dict[str, Point] | None = None


def adapt_module_placement(
    graph: ModuleConstraintGraph,
    bounds: Box,
    *,
    mode: str = "RIGID",
    anchor_xy: Point | None = None,
    rotation: int = 0,
    obstacles: Sequence[Box] = (),
    min_clearance_mil: float = 0.0,
    suggestion: c.AISuggestion | None = None,
    plan_grid: bool = False,
) -> PlacementResult:
    """默认使旋转后的包围框居中。显式锚点固定。建议以图摘要绑定，
    MODULE_LABEL 载荷为 designator 及可选 dx_mil、dy_mil、rotation_deg（增量）。
    拒绝仅回退本次建议，feasible 描述返回的基础布局。
    """
    g = graph
    gap = min_clearance_mil
    if mode not in ("RIGID", "ELASTIC") or not math.isfinite(gap) or gap < 0 or rotation % 90:
        raise ValueError("模式、净距或旋转无效")
    for box in [bounds, *obstacles]:
        if (
            len(box) != 4
            or not all(map(math.isfinite, box))
            or box[2] <= box[0]
            or box[3] <= box[1]
        ):
            raise ValueError("目标区域或障碍框无效")
    reference = g.parts[g.anchor]["ang"]
    poses: dict[str, Pose] = {}
    for d, local in g.local_poses.items():
        x, y = local.dx, local.dy
        for _ in range(int(rotation % 360 // 90)):
            x, y = -y, x
        poses[d] = x, y, (reference + local.d_angle + rotation) % 360
    if anchor_xy is None:
        boxes = [component_box(g.parts[d], p) for d, p in poses.items()]
        anchor_xy = _center_offset(bounds, boxes)
        fixed = False
    else:
        if len(anchor_xy) != 2 or not all(map(math.isfinite, anchor_xy)):
            raise ValueError("锚点无效")
        fixed = True
    poses = {d: (p[0] + anchor_xy[0], p[1] + anchor_xy[1], p[2]) for d, p in poses.items()}
    if plan_grid:
        poses = {d: geo.plan_pose(p) for d, p in poses.items()}
    errors = _conflicts(g, poses, bounds, obstacles, gap, strict_gap=plan_grid)
    if errors and mode == "ELASTIC":
        fitted = _fit(g, poses, bounds, obstacles, gap, fixed, plan_grid)
        if fitted is None:
            return PlacementResult(False, {}, (*errors, "有限搜索未找到满足全部硬约束的位置"))
        poses = fitted
        errors = _conflicts(g, poses, bounds, obstacles, gap, strict_gap=plan_grid)
    if errors:
        return PlacementResult(False, {}, tuple(errors))
    if suggestion is None:
        return PlacementResult(True, poses)
    data = suggestion.payload
    d = data.get("designator", "")
    values = [data.get(k, 0) for k in ("dx_mil", "dy_mil", "rotation_deg")]
    if (
        mode != "ELASTIC"
        or suggestion.input_digest != g.input_digest
        or not suggestion.schema_valid
        or suggestion.accepted
        or suggestion.kind != c.AISuggestionKind.MODULE_LABEL
        or not isinstance(d, str)
        or d == g.anchor
        or d not in poses
        or len(data) < 2
        or data.keys() - {"designator", "dx_mil", "dy_mil", "rotation_deg"}
        or any(
            type(v) not in (float, int) or abs(v) > 1e100 or not math.isfinite(v) for v in values
        )
        or values[2] % 90
    ):
        return PlacementResult(
            True, poses, ("建议作用域、外围位号或位姿增量无效，禁止换面",), False
        )
    x, y, angle = poses[d]
    trial = {**poses, d: (x + values[0], y + values[1], (angle + values[2]) % 360)}
    if plan_grid:
        trial[d] = geo.plan_pose(trial[d])
    errors = _conflicts(g, trial, bounds, obstacles, gap, strict_gap=plan_grid)
    if errors:
        allowed = {
            k: _interval(g, poses, d, i, bounds, obstacles, gap)
            for i, k in enumerate(("dx_mil", "dy_mil"))
        }
        return PlacementResult(True, poses, tuple(errors), False, allowed)
    return PlacementResult(True, trial, (), True)


def _center_offset(bounds: Box, boxes: list[Box]) -> Point:
    return (
        (bounds[0] + bounds[2] - min(b[0] for b in boxes) - max(b[2] for b in boxes)) / 2,
        (bounds[1] + bounds[3] - min(b[1] for b in boxes) - max(b[3] for b in boxes)) / 2,
    )
