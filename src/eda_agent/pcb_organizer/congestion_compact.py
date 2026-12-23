"""基于焊盘的网格通量估计、通道预算及矩形自由板框压缩。仅比较位姿，不生成走线。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations, product

from eda_agent.module_engine.net_classifier import _GROUND_PATTERNS, _POWER_PATTERNS, _match_any

from . import generic_board as geo
from .board_outline import box_inside_outline, from_outline
from .constraint_graph import component_box, pad_span_mil
from .power_paths import (
    MIL_MM,
    Box,
    Path,
    Point,
    Pose,
    Row,
    infer_power_path_candidates,
    layout_passages,
)

Groups = Mapping[str, Sequence[str]]
Cell = tuple[int, int]


def _poses(board: Row) -> dict[str, Pose]:
    return {p["des"]: (p["x"], p["y"], p["ang"]) for p in board["components"]}


def _envelope(boxes: Sequence[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _union_area(boxes: list[Box]) -> float:
    """扫描矩形并集，避免锁定件本体覆盖焊盘时重复扣减容量。"""
    xs = sorted({x for b in boxes for x in (b[0], b[2])})
    area = 0.0
    for x, r in zip(xs, xs[1:], strict=False):
        end = -math.inf
        for y, t in sorted((b[1], b[3]) for b in boxes if b[0] < r and b[2] > x):
            area += (r - x) * max(0.0, t - max(y, end))
            end = max(end, t)
    return area


def _rail(net: str, excluded: Collection[str] | None) -> bool:
    return (
        net in excluded
        if excluded is not None
        else _match_any(_POWER_PATTERNS + _GROUND_PATTERNS, net)
    )


def estimate_routing_congestion(
    board: Row,
    poses: Mapping[str, Pose] | None = None,
    *,
    power_nets: Collection[str] | None = None,
    cell_mil: float | None = None,
    max_congestion_ratio: float = 1.0,
    pitch_mil: float = 10.0,
    fixed_designators: Collection[str] = (),
) -> Row:
    """双布线层近似。HPWL 折合为穿越格数后平分至包围格，每脚另加半次逃逸。
    网格原点取板框左下角，散乱态保留框外引脚。power_nets 指定排除的全局平面网络。
    """
    if poses is None:
        poses = _poses(board)
    o = board["outline"]
    x0, y0 = o["min_x"], o["min_y"]
    if cell_mil is None:
        cell_mil = min(200.0, max(100.0, max(o["max_x"] - x0, o["max_y"] - y0) / 32))
    size = cell_mil
    if not all(math.isfinite(v) and v > 0 for v in (size, pitch_mil, max_congestion_ratio)):
        raise ValueError("网格、布线节距和拥堵阈值必须为正数")

    def cell(x: float, y: float) -> Cell:
        return math.floor((x - x0) / size), math.floor((y - y0) / size)

    spec = from_outline(o)
    mask: dict[Cell, bool] = {}

    def valid(k: Cell) -> bool:
        if not spec.irregular:
            return True
        if k not in mask:
            u, v = x0 + (k[0] + 0.5) * size, y0 + (k[1] + 0.5) * size
            mask[k] = box_inside_outline((u, v, u, v), spec)
        return mask[k]

    def cover(b: Box) -> list[Cell]:
        i, j = cell(b[0], b[1])
        m, n = cell(b[2], b[3])
        if spec.irregular:
            i, j = max(i, 0), max(j, 0)
            m, n = (
                min(m, math.ceil((o["max_x"] - x0) / size) - 1),
                min(n, math.ceil((o["max_y"] - y0) / size) - 1),
            )
        return [k for k in product(range(i, m + 1), range(j, n + 1)) if valid(k)]

    obstacles: dict[tuple[Cell, str], list[Box]] = defaultdict(list)

    def block(b: Box, side: str) -> None:
        for i, j in cover(b):
            x, y = x0 + i * size, y0 + j * size
            clipped = max(x, b[0]), max(y, b[1]), min(x + size, b[2]), min(y + size, b[3])
            if clipped[2] > clipped[0] and clipped[3] > clipped[1]:
                obstacles[(i, j), side].append(clipped)

    nets: dict[str, list[Point]] = defaultdict(list)
    for part in board["components"]:
        d = part["des"]
        if d not in poses:
            continue
        at = poses[d]
        if part.get("locked") or d in fixed_designators:
            block(geo.world_bbox(part.get("body_bbox") or part["bbox"], *at), part["side"])
        for pad in part["pads"]:
            a, b, r, t = geo.pad_world_bbox(pad, *at)
            for side in geo.copper_layers(part, pad):
                block((a, b, r, t), side)
            net = pad.get("net")
            if net and not _rail(net, power_nets):
                nets[net].append(((a + r) / 2, (b + t) / 2))
        for hole in [*part["pads"], *part.get("holes", [])]:
            if hole.get("hole_w") or hole.get("hole_h"):
                for side in ("Top", "Bottom"):
                    block(geo.hole_world_bbox(hole, *at), side)
    demand: dict[Cell, float] = defaultdict(float)
    for _, points in sorted(nets.items()):
        if len(points) < 2:
            continue
        xs, ys = zip(*points, strict=True)
        box = min(xs), min(ys), max(xs), max(ys)
        cells = cover(box)
        if not cells:
            continue
        share = (box[2] - box[0] + box[3] - box[1]) / size / len(cells)
        for k in cells:
            demand[k] += share
        for point in points:
            if valid(cell(*point)):
                demand[cell(*point)] += 0.5
    grid = []
    for k, value in sorted(demand.items()):
        blocked = sum(_union_area(obstacles.get((k, side), [])) for side in ("Top", "Bottom"))
        capacity = max(0.01, (2 * size**2 - blocked) / (size * pitch_mil))
        grid.append(
            dict(
                gx=k[0], gy=k[1], demand=value, capacity=capacity, congestion_ratio=value / capacity
            )
        )
    hot = [r for r in grid if r["congestion_ratio"] > max_congestion_ratio]
    return dict(
        cell_mil=size,
        peak_congestion=max((r["congestion_ratio"] for r in grid), default=0.0),
        hotspot_cells=hot,
        hotspot_count=len(hot),
        cells=grid,
    )


def compute_routing_channel_margins(
    board: Row, modules: Groups, *, power_nets: Collection[str] | None = None
) -> dict[str, float]:
    """跨组引脚每脚预算一条 10 mil 通道，封装周长折算引脚密度补偿。"""
    parts = {p["des"]: p for p in board["components"]}
    owners: dict[str, set[str]] = defaultdict(set)
    for key, ds in modules.items():
        for d in ds:
            for pad in parts[d]["pads"]:
                if pad.get("net") and not _rail(pad["net"], power_nets):
                    owners[pad["net"]].add(key)
    margins = {}
    for key, ds in modules.items():
        crossing = sum(
            len(owners.get(pad.get("net", ""), ())) > 1 for d in ds for pad in parts[d]["pads"]
        )
        density = 0.0
        for d in ds:
            p = parts[d]
            x, y, r, t = p["bbox"]
            density = max(density, len(p["pads"]) / max(1.0, 2 * (r - x + t - y)))
        margins[key] = min(240.0, max(60.0, math.ceil(10 * crossing + 3000 * density)))
    return margins


def candidate_cost(
    board: Row,
    poses: dict[str, Pose],
    paths: tuple[Path, ...],
    power: Collection[str],
    limit: float,
) -> float:
    """局部短名单只比较已落位的同层路径与网格压力。"""
    rows = layout_passages(board, poses, paths)
    peak = estimate_routing_congestion(board, poses, power_nets=power, cell_mil=150.0)[
        "peak_congestion"
    ]
    return float(
        sum(200 * len(row.obstacles) + 150 * len(row.conflicts) + 3 * row.span_mm for row in rows)
        + 60 * peak
        + 500 * max(0.0, peak - limit)
    )


def _outline(b: Box, margin: float) -> Row:
    x, y, r, t = b
    w, h = r - x + 2 * margin, t - y + 2 * margin
    return dict(
        min_x=x - margin,
        min_y=y - margin,
        max_x=r + margin,
        max_y=t + margin,
        width_mil=w,
        height_mil=h,
        width_mm=w * MIL_MM,
        height_mm=h * MIL_MM,
    )


def _area(o: Row) -> float:
    return float((o["max_x"] - o["min_x"]) * (o["max_y"] - o["min_y"]) * MIL_MM**2)


def _bypass_limits(
    parts: dict[str, Row], poses: dict[str, Pose], owner: dict[str, str]
) -> list[tuple[str, str, str, float]]:
    """分组压缩时同组就近距离不变。跨组或单件收缩时保护原先最近的双轨核心。"""
    nets = {d: {p["net"] for p in part["pads"] if p.get("net")} for d, part in parts.items()}
    limits: list[tuple[str, str, str, float]] = []
    for d, part in parts.items():
        if not geo._is_two_pin_capacitor({**part, "des": ""}) and part.get("kind") != "capacitor":
            continue
        if len(nets[d]) != 2:
            continue
        peers = [k for k, p in parts.items() if len(p["pads"]) > 2 and nets[d] <= nets[k]]
        if not peers:
            continue
        core = min(
            (sum(pad_span_mil(parts, poses, d, k, n) for n in sorted(nets[d])), k) for k in peers
        )[1]
        if owner[d] != owner[core]:
            limits.extend(
                (d, core, n, pad_span_mil(parts, poses, d, core, n)) for n in sorted(nets[d])
            )
    return limits


def compact_layout_outline(
    board: Row,
    poses: Mapping[str, Pose] | None = None,
    *,
    modules: Groups | None = None,
    fixed_designators: Collection[str] = (),
    board_margin_mil: float = 25.0,
    min_clearance_mil: float = 20.0,
    max_congestion_ratio: float = 1.0,
    reserve_routing_channels: bool = True,
    power_nets: Collection[str] | None = None,
    arrange_silkscreen: bool = True,
) -> Row:
    """保持组内相对位姿（含去耦），搜索向重心收缩的双轴比例。固定件所在组整体锁定。
    每次推荐前按新板框重排丝印并复核物理门禁。没有合格方案时不返回伪造的推荐框。
    """
    if not all(math.isfinite(x) and x >= 0 for x in (min_clearance_mil, board_margin_mil)):
        raise ValueError("板边余量与净距无效")
    if from_outline(board["outline"]).irregular:
        return dict(
            feasible=False,
            recommended_outline=None,
            reason="保留异形板框",
            compaction_skipped_reason="NON_RECTANGULAR_OUTLINE",
        )
    start = dict(_poses(board) if poses is None else poses)
    parts = {p["des"]: p for p in board["components"]}
    if modules is None:
        modules = {d: [d] for d in parts}
    owner = {d: k for k, ds in modules.items() for d in ds}
    if (
        not parts
        or not all(modules.values())
        or owner.keys() != parts.keys()
        or start.keys() != parts.keys()
        or sum(map(len, modules.values())) != len(parts)
        or len(parts) != len(board["components"])
    ):
        raise ValueError("模块和位姿需唯一覆盖全部器件")
    locked = {d for d, p in parts.items() if p.get("locked")} | set(fixed_designators)
    if not locked <= parts.keys() or any(
        (start[d][0], start[d][1], geo.norm_angle(start[d][2]))
        != (parts[d]["x"], parts[d]["y"], geo.norm_angle(parts[d]["ang"]))
        for d in locked
    ):
        raise ValueError("固定件未知或已移动")
    frozen = {owner[d] for d in locked}
    margins = (
        compute_routing_channel_margins(board, modules, power_nets=power_nets)
        if reserve_routing_channels
        else dict.fromkeys(modules, 0.0)
    )

    def required(a: str, b: str) -> float:
        # 同组内对多脚器件保留逃逸空间，普通外围件按最小净距。
        if owner[a] == owner[b] and max(len(parts[a]["pads"]), len(parts[b]["pads"])) < 8:
            return min_clearance_mil
        return max(min_clearance_mil, margins[owner[a]], margins[owner[b]])

    pairs = [
        (a, b, required(a, b))
        for a, b in combinations(parts, 2)
        if parts[a]["side"] == parts[b]["side"]
    ]
    paths = (
        tuple(path for ds in modules.values() for path in infer_power_path_candidates(board, ds))
        if any(len(ds) > 1 for ds in modules.values())
        else infer_power_path_candidates(board)
    )
    cross_gap = geo.pad_clearance(board, min_clearance_mil)
    cross_pairs = [
        (a, b) for a, b in combinations(parts, 2) if parts[a]["side"] != parts[b]["side"]
    ]
    baseline = layout_passages(board, start, paths)
    limits = _bypass_limits(parts, start, owner)

    def congestion(at: dict[str, Pose], outline: Row, cell: float | None = None) -> Row:
        return estimate_routing_congestion(
            {**board, "outline": outline},
            at,
            power_nets=power_nets,
            max_congestion_ratio=max_congestion_ratio,
            fixed_designators=locked,
            cell_mil=cell,
        )

    original = board["outline"]
    radius = original.get("corner_radius_mil", 0.0)
    before = congestion(start, original)
    boxes = {d: component_box(parts[d], pose) for d, pose in start.items()}
    group_boxes = {k: _envelope([boxes[d] for d in ds]) for k, ds in modules.items()}

    def center(box: Box) -> Point:
        return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2

    cx, cy = center(_envelope(list(boxes.values())))
    vectors = {k: (cx - center(b)[0], cy - center(b)[1]) for k, b in group_boxes.items()}
    trials = []
    for ix, iy in product(range(0, 21), repeat=2):
        # 同组只平移，避免逐件取整破坏焊盘距离。
        offsets = {
            k: (0.0, 0.0)
            if k in frozen
            else (geo.plan_mil(dx * ix / 20), geo.plan_mil(dy * iy / 20))
            for k, (dx, dy) in vectors.items()
        }
        moved = {}
        for d, (x, y, r, t) in boxes.items():
            dx, dy = offsets[owner[d]]
            moved[d] = (x + dx, y + dy, r + dx, t + dy)
        if any(geo.box_gap(moved[a], moved[b]) < gap for a, b, gap in pairs):
            continue
        outline = _outline(_envelope(list(moved.values())), board_margin_mil)
        if any(
            outline["min_" + axis] < original["min_" + axis] - 1e-7
            or outline["max_" + axis] > original["max_" + axis] + 1e-7
            for axis in ("x", "y")
        ):
            continue
        if radius:
            outline["corner_radius_mil"] = radius
            if min(outline["width_mil"], outline["height_mil"]) < 2 * radius:
                continue
            if not all(
                geo.inside_outline(box, outline, board_margin_mil) for box in moved.values()
            ):
                continue
        trials.append((_area(outline), offsets, outline))
    old_area = _area(original)
    for _, offsets, _ in sorted(trials, key=lambda row: row[0]):
        trial = {
            d: start[d]
            if owner[d] in frozen
            else geo.plan_pose((x + offsets[owner[d]][0], y + offsets[owner[d]][1], ang))
            for d, (x, y, ang) in start.items()
        }
        # 预筛用平移量，最终约束和推荐框必须用实际落格后的绝对位姿。
        moved = {d: component_box(parts[d], pose) for d, pose in trial.items()}
        if any(geo.box_gap(moved[a], moved[b]) < gap for a, b, gap in pairs):
            continue
        outline = _outline(_envelope(list(moved.values())), board_margin_mil)
        if any(
            outline["min_" + axis] < original["min_" + axis] - 1e-7
            or outline["max_" + axis] > original["max_" + axis] + 1e-7
            for axis in ("x", "y")
        ):
            continue
        if radius:
            outline["corner_radius_mil"] = radius
            if min(outline["width_mil"], outline["height_mil"]) < 2 * radius:
                continue
        area = _area(outline)
        if cross_pairs:
            features = {d: geo.physical_features(parts[d], at) for d, at in trial.items()}
            if any(
                geo.cross_side_blocked(features[a], features[b], cross_gap) for a, b in cross_pairs
            ):
                continue
        if any(pad_span_mil(parts, trial, d, k, n) > old + 1e-7 for d, k, n, old in limits):
            continue
        layout = {
            **board,
            "outline": outline,
            "components": [
                dict(parts[d], x=x, y=y, ang=ang) for d, (x, y, ang) in sorted(trial.items())
            ],
        }
        if not geo.check_connector_edge_placement(layout, trial, metadata_only=True)["passed"]:
            continue
        after = congestion(trial, outline, before["cell_mil"])
        if after["hotspot_count"]:
            continue
        passages = layout_passages(board, trial, paths)
        if any(
            set(q.obstacles) - set(p.obstacles) or set(q.conflicts) - set(p.conflicts)
            for p, q in zip(baseline, passages, strict=True)
        ):
            continue
        silk = (
            geo.organize_silkscreen(
                {**board, "outline": outline}, trial, board_margin_mil=max(14.0, board_margin_mil)
            )
            if arrange_silkscreen
            else {}
        )
        audit = geo.audit_physical_layout(
            layout,
            board_margin_mil=board_margin_mil,
            metadata_only=True,
            min_clearance_mil=min_clearance_mil,
            silk_poses=silk.get("silk_poses")
            if silk
            else geo._project_coupled_silkscreen(board, trial),
        )
        if not audit["hard_passed"]:
            continue
        return dict(
            feasible=True,
            poses=trial,
            silk=silk,
            congestion=after,
            recommended_outline=outline,
            before_area_mm2=old_area,
            before_occupied_area_mm2=_area(
                _outline(_envelope(list(boxes.values())), board_margin_mil)
            ),
            after_area_mm2=area,
            area_reduction_ratio=1 - area / old_area,
            before_peak_congestion=before["peak_congestion"],
            after_peak_congestion=after["peak_congestion"],
            channel_margins_mil=margins,
        )
    return dict(
        feasible=False,
        recommended_outline=None,
        before_area_mm2=old_area,
        before_peak_congestion=before["peak_congestion"],
        reason="未找到同时满足板框、通道、功率路径、拥堵阈值及物理复核的压缩方案",
    )
