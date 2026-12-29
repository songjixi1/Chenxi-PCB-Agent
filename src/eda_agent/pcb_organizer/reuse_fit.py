"""只在模型要求局部试排时估算候选，不改变原板、板面和模型给定的单件位姿。"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Any

import numpy as np
from numpy.typing import NDArray

from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.electrical_layout_audit import audit_electrical_layout
from eda_agent.pcb_organizer.initial_layout import _connector
from eda_agent.pcb_organizer.reserved_zones import resolve_reserved_zone

Row = dict[str, Any]
Arr = NDArray[np.float64]
Pose = tuple[float, float, float, int]
Move = dict[str, Pose]
Box = tuple[float, float, float, float]


def _sides(part: Row) -> int:
    return (
        3
        if any(p.get("through_hole") or p.get("hole_w") for p in part.get("pads", []))
        else int(part["layer"])
    )


def _shape(part: Row, pose: Pose) -> Box:
    return geo.world_bbox(part["bbox"], *pose[:3])


@dataclass
class Sites:
    """同一刚性小组的已筛选平移向量。"""

    relative: Move
    boxes: dict[str, Box]
    x: Arr
    y: Arr
    cost: Arr

    def moved(self, idx: int) -> Move:
        return {
            d: (round(float(self.x[idx]) + x, 3), round(float(self.y[idx]) + y, 3), a, z)
            for d, (x, y, a, z) in self.relative.items()
        }


def _sites(
    board: Row,
    parts: dict[str, Row],
    group: Move,
    obstacles: list[tuple[Box, int, float]],
    gap: float,
    margin: float,
    rotate: bool,
) -> list[Sites]:
    """将固定障碍反向扩展到整组锚点空间，再筛掉轮廓外的矩形。"""
    outline = board["outline"]
    x0, y0, x1, y1 = (outline[k] for k in ("min_x", "min_y", "max_x", "max_y"))
    ref = next(iter(group))
    ax, ay = group[ref][:2]
    result: list[Sites] = []
    step = max(6.0, max(x1 - x0, y1 - y0) / 160)
    for angle in (0, 90, 180, 270) if rotate else (0,):
        rel: Move = {}
        boxes: dict[str, Box] = {}
        for d, (gx, gy, a, layer) in group.items():
            pos = (*geo.rot_pt(gx - ax, gy - ay, angle), (a + angle) % 360, layer)
            rel[d] = pos
            boxes[d] = _shape(parts[d], pos)
        if any(
            geo.box_gap(boxes[d], boxes[k]) < gap - 1e-6
            for d in boxes
            for k in boxes
            if d < k and _sides(parts[d]) & _sides(parts[k])
        ):
            return []
        low = x0 + margin - min(t[0] for t in boxes.values())
        high = x1 - margin - max(t[2] for t in boxes.values())
        down = y0 + margin - min(t[1] for t in boxes.values())
        up = y1 - margin - max(t[3] for t in boxes.values())
        if low > high or down > up:
            continue
        xs = np.linspace(low, high, math.ceil((high - low) / step) + 1)
        ys = np.linspace(down, up, math.ceil((up - down) / step) + 1)
        valid = np.ones((ys.size, xs.size), dtype=bool)
        for d, (xmin, b, r, t) in boxes.items():
            sides = _sides(parts[d])
            for (u, v, i, j), mask, dist in obstacles:
                if mask & sides:
                    left, right = xs.searchsorted([u - r - dist, i - xmin + dist])
                    bottom, top = ys.searchsorted([v - t - dist, j - b + dist])
                    valid[bottom:top, left:right] = False
        yy, xx = np.nonzero(valid)
        if not xx.size:
            continue
        x, y = xs[xx], ys[yy]
        cost = np.zeros_like(x)
        for d, (xmin, b, r, t) in boxes.items():
            if _connector(parts[d]):
                distances = np.array([x + xmin - x0, y + b - y0, x1 - x - r, y1 - y - t])
                # 偏置较大的本体仅提示更可能的插接方向，不能据此声称机械验证。
                dx, dy = rel[d][:2]
                delta = np.array([dx - xmin, dy - b, r - dx, t - dy])
                edge = np.argmin(distances, axis=0)
                cost += np.minimum(500, 3 * np.min(distances, axis=0))
                cost += 0.35 * (np.max(delta, axis=None) - delta[edge])
        result.append(Sites(rel, boxes, x, y, cost))
    return result


def _links(parts: dict[str, Row]) -> dict[str, list[tuple[str, float]]]:
    nets: dict[str, set[str]] = defaultdict(set)
    for d, part in parts.items():
        for net in (part.get("pin_nets") or {}).values():
            if net:
                nets[net.casefold()].add(d)
    links: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for nodes in nets.values():
        if len(nodes) <= 1 or len(nodes) > 48:
            continue
        for d in sorted(nodes):
            for e in sorted(nodes - {d}):
                links[d].append((e, 1 / (len(nodes) - 1)))
    return links


def _extend(
    parts: dict[str, Row],
    sites: Sites,
    placed: Move,
    links: dict[str, list[tuple[str, float]]],
    gap: float,
    exits: list[Row],
) -> list[tuple[float, Move]]:
    x, y = sites.x, sites.y
    scores = sites.cost.copy()
    for d, (xmin, b, r, t) in sites.boxes.items():
        for e, pos in placed.items():
            if not (_sides(parts[d]) & _sides(parts[e])):
                continue
            u, v, i, j = _shape(parts[e], pos)
            scores[
                (x + r > u - gap) & (x + xmin < i + gap) & (y + t > v - gap) & (y + b < j + gap)
            ] = np.inf
        dx, dy = sites.relative[d][:2]
        for e, weight in links[d]:
            if e in placed:
                scores += weight * np.hypot(x + dx - placed[e][0], y + dy - placed[e][1])
    for item in exits:
        ic, port = item["driver"], item["connector"]
        if ic not in sites.relative or port not in placed:
            continue
        px, py, a, _ = sites.relative[ic]
        pads = [p for p in parts[ic]["pads"] if p.get("net") in item["power_nets"]]
        if not pads:
            continue
        vx, vy = geo.rot_pt(
            sum(p["x"] for p in pads) / len(pads), sum(p["y"] for p in pads) / len(pads), a
        )
        ex, ey = placed[port][0] - x - px, placed[port][1] - y - py
        length = np.hypot(ex, ey)
        direction = (vx * ex + vy * ey) / np.maximum(0.001, length * math.hypot(vx, vy))
        scores += 5 * length + 900 * (1 - direction)
    if placed and not any(_connector(parts[d]) for d in sites.relative):
        for item in exits:
            if item["driver"] in placed and item["connector"] in placed:
                hx, hy = placed[item["driver"]][:2]
                scores += np.hypot(x - hx, y - hy)
    # 在不同区域中保留候选，避免所有试排都挤在同一个角落。
    options: list[tuple[float, Move]] = []
    for _ in range(5):
        k = int(np.argmin(scores, axis=None))
        if not np.isfinite(scores[k]):
            break
        options.append((float(scores[k]), sites.moved(k)))
        scores[(np.abs(x - x[k]) < 135) & (np.abs(y - y[k]) < 135)] = np.inf
    return options


def _area(part: Row) -> float:
    xmin, b, r, t = part["bbox"]
    return float((r - xmin) * (t - b))


def _variants(groups: list[Move], parts: dict[str, Row], fixed_groups: bool) -> list[list[Move]]:
    """优先整组，然后尝试分离接口或大件、保留核心邻近关系。"""
    choices: list[list[Move]] = []
    for mode in range(8):
        variant: list[Move] = []
        for group in groups:
            selected = list(group)
            if mode and not fixed_groups:
                selected = [d for d in group if not _connector(parts[d])]
                if len(selected) > 1:
                    core = max(selected, key=lambda d: (len(parts[d]["pads"]), _area(parts[d])))

                    def distance(
                        d: str, center: Pose = group[core], current: Move = group
                    ) -> float:
                        return math.dist(center[:2], current[d][:2])

                    if mode == 2 and len(selected) > 2:
                        selected.remove(
                            max((d for d in selected if d != core), key=lambda d: _area(parts[d]))
                        )
                    elif mode in (3, 4):
                        selected = sorted(selected, key=distance)[:2]
                    elif mode in (5, 6) and len(selected) > 2:
                        # 最近的搭档挤不下时，试相邻的另一对，不必一次拆散所有器件。
                        nearest = sorted(selected, key=distance)
                        selected = [core, nearest[mode - 3]] if len(nearest) > mode - 3 else []
                    elif mode == 7:
                        selected = []
            if selected:
                variant.append({d: group[d] for d in selected})
            rest = {d for d in group if d not in selected}
            if mode == 3 and not fixed_groups:
                singles = sorted(d for d in rest if not _connector(parts[d]))
                if len(singles) >= 2:

                    def apart(ab: tuple[str, str], m: Move = group) -> float:
                        return math.dist(m[ab[0]][:2], m[ab[1]][:2])

                    pair = min(combinations(singles, 2), key=apart)
                    variant.append({d: group[d] for d in pair})
                    rest.difference_update(pair)
            variant.extend({d: group[d]} for d in sorted(rest))
        if variant not in choices:
            choices.append(variant)
    return choices


def fit_positions(
    board: Row,
    groups: list[Move],
    *,
    margin: float,
    gap: float,
    fixed_groups: bool = False,
    zones: list[Row] | None = None,
    hold_rotation: set[str] | None = None,
) -> list[Row]:
    """固定所有不在请求内的对象。结果是可修改的候选，调用方仍须走原有预演。"""
    moving = {d for group in groups for d in group}
    parts = {str(p["des"]): p for p in board["components"]}
    if not moving or any(parts[d].get("locked") for d in moving):
        return []
    # 留出量仅用于候选搜索时的网格舍入，正式预检仍采用请求的原值。
    stationary = parts.keys() - moving
    if not all(math.isfinite(value) and value >= 0 for value in (gap, margin)):
        raise ValueError("候选间距和板边距须为非负有限值")
    obstacles: list[tuple[Box, int, float]] = [
        (
            _shape(parts[d], (parts[d]["x"], parts[d]["y"], parts[d]["ang"], parts[d]["layer"])),
            _sides(parts[d]),
            gap,
        )
        for d in sorted(stationary)
    ]
    obstacles.extend(
        (x["box"], 1 if x["side"] == "Top" else 2, 6.0)
        for x in geo.fixed_text_boxes(board, labels=stationary)
    )
    for zone in zones or []:
        resolved = (
            zone if "box_mil" in zone and "width_mm" in zone else resolve_reserved_zone(board, zone)
        )
        xmin, b, r, t = resolved["box_mil"]
        obstacles.append(
            ((xmin, b, r, t), {"Top": 1, "Bottom": 2, "Both": 3}[resolved["side"]], gap)
        )
    links = _links(parts)
    exits = audit_electrical_layout(board)["power_exit_checks"]
    ports = {e["connector"] for e in exits}
    drivers = {e["driver"] for e in exits}
    width = max(4, min(32, 256 // len(moving)))
    cache: dict[tuple[str, ...], list[Sites]] = {}
    out: list[Row] = []
    for variant in _variants(groups, parts, fixed_groups):
        order = sorted(
            variant,
            key=lambda m: (
                not bool(ports & m.keys()),
                not bool(drivers & m.keys()),
                any(_connector(parts[d]) for d in m),
                -sum(_area(parts[d]) for d in m),
                tuple(m),
            ),
        )
        state: list[tuple[float, Move]] = [(0.0, {})]
        for cluster in order:
            key = tuple(cluster)
            if key not in cache:
                cache[key] = _sites(
                    board,
                    parts,
                    cluster,
                    obstacles,
                    gap,
                    margin + 1,
                    not bool((hold_rotation or set()).intersection(cluster)),
                )
            pool = []
            for base, placed in state:
                for sites in cache[key]:
                    for score, added in _extend(parts, sites, placed, links, gap + 1, exits):
                        if all(
                            geo.inside_outline(_shape(parts[d], v), board["outline"], margin)
                            for d, v in added.items()
                        ):
                            pool.append((score + base, {**placed, **added}))
            # 避免少数挤在一起的同分解过早占满候选。
            state = []
            regions: set[tuple[tuple[int, int], ...]] = set()
            for value, partial in sorted(pool, key=lambda f: f[0]):
                region = tuple((round(t[0] / 90), round(t[1] / 90)) for t in partial.values())
                if len(state) < 10 or region not in regions:
                    state.append((value, partial))
                    regions.add(region)
                    if len(state) == width:
                        break
            if not state:
                break
        if not state:
            continue
        kept = [sorted(m) for m in variant if len(m) > 1]
        # 完整的相对布局优先于拆散。整组有合法位置时仍保留更好的电气候选，供原预检筛选。
        for score, placed in state:
            e = audit_electrical_layout(board, {d: p[:3] for d, p in placed.items()})
            stats = e["summary"]
            span = max(
                (z["max_span_mm"] for z in e["power_exit_checks"] if z["driver"] in moving),
                default=0,
            )
            out.append(
                dict(
                    poses=placed,
                    preserved=kept,
                    score=round(score, 2),
                    exit_mm=span,
                    critical=stats["critical_count"],
                    warning=stats["warning_count"],
                )
            )
    return sorted(
        out,
        key=lambda o: (
            o["critical"],
            int(o["exit_mm"] / 12),
            o["warning"],
            -sum(len(g) ** 2 for g in o["preserved"]),
            o["score"],
        ),
    )
