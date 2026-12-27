"""在双层试铺的上下地铜交叠区缝合孤立的接地组。只追加试布贯穿孔。"""

from __future__ import annotations

import math
from typing import Any

from shapely import STRtree, union_all  # type: ignore[import-untyped]
from shapely.geometry import LineString, MultiPoint, Point, Polygon  # type: ignore[import-untyped]
from shapely.ops import nearest_points  # type: ignore[import-untyped]

from .trial_pour import pour_routes
from .trial_verify import _outline

Row = dict[str, Any]
Result = tuple[Row, Row, Row]


def _avoid(board: Row, paths: Row, radius: float, drill: float) -> STRtree:
    """把钻孔与铜环的净距折算成孔心禁区，包括同网贴片、槽孔、禁过孔区。"""
    rules, nets = board["rules"], board["nets"]
    hole = max(radius + rules["hole_clearance"], drill + rules["hole_to_hole"])
    gap = max(rules["min_clearance"], nets["GND"]["clearance"])
    parts = []

    def guard(shape: Any, r: float) -> None:
        # 外切并留 2 μm 以抵消圆弧近似和几何舍入。
        parts.append(shape.buffer((r + 0.002) / math.cos(math.pi / 32), quad_segs=8))

    def copper(item: Row) -> float:
        other = nets.get(item.get("net"), {})
        return float(
            max(
                radius + max(gap, other.get("clearance", 0), item.get("clearance", 0)),
                drill + rules["hole_clearance"],
            )
        )

    for h in board.get("holes", []):
        guard(Point(h["at"]), h["r"] + max(hole, radius + h.get("clearance", 0)))
    for p in board["pads"]:
        for rings in p["shapes"].values():
            for ring in rings:
                guard(Polygon(ring), radius if p["net"] == "GND" else copper(p))
        if p.get("drill_shape"):
            guard(Polygon(p["drill_shape"]), hole)
        elif p.get("drill_r"):
            guard(Point(p["at"]), hole + p["drill_r"])
    for seg in paths["tracks"]:
        guard(LineString([seg["a"], seg["b"]]), seg["w"] / 2 + copper(seg))
    for via in paths["vias"]:
        guard(Point(via["at"]), max(hole + via["drill"] / 2, copper(via) + via["d"] / 2))
    for zone in board.get("keepouts", []):
        if zone["vias"]:
            for ring in zone["polys"]:
                guard(Polygon(ring), copper(zone) if zone.get("clearance") else radius)
    return STRtree(parts)


def _linked_fills(
    board: Row, paths: Row, groups: list[list[int]]
) -> dict[str, list[tuple[int, Any]]]:
    """只把确实与地焊盘相交的铜面视作该连通组，不用包围框或距离猜测。"""
    pads = board["pads"]
    owners = {i: group for group, indices in enumerate(groups) for i in indices}
    sides: dict[str, list[tuple[int, Any]]] = {"Top": [], "Bottom": []}
    for layer in sides:
        contacts = [
            (owner, Polygon(ring))
            for i, owner in owners.items()
            for ring in pads[i]["shapes"].get(layer, [])
        ]
        index = STRtree([c[1] for c in contacts])
        for f in paths["fills"]:
            if f["layer"] != layer or f["net"] != "GND":
                continue
            shape = Polygon(f["outer"], f["holes"])
            for idx in index.query(shape, predicate="intersects"):
                group, pad = contacts[idx]
                if shape.relate_pattern(pad, "T********"):
                    sides[layer].append((group, shape))
                    break
    return sides


def _candidates(board: Row, paths: Row, groups: list[list[int]], r: float, h: float) -> list[Row]:
    sides = _linked_fills(board, paths, groups)
    if not sides["Top"] or not sides["Bottom"]:
        return []
    mask = _avoid(board, paths, r, h)
    border = _outline(board).buffer(-(r + board["rules"]["edge_clearance"] + 0.002))
    bottom = sides["Bottom"]
    tree = STRtree([p for _, p in bottom])
    points = [MultiPoint([board["pads"][i]["at"] for i in group]) for group in groups]
    edges = []
    for a, upper in sides["Top"]:
        for idx in tree.query(upper, predicate="intersects"):
            b, lower = bottom[idx]
            if a == b:
                continue
            area = upper.intersection(lower).intersection(border)
            if area.is_empty:
                continue
            local = mask.query(area, predicate="intersects")
            blocked = union_all(mask.geometries[local])
            for margin in (r + 0.005, h + 0.02):
                usable = area.buffer(-margin, quad_segs=8).difference(blocked)
                if not usable.is_empty and usable.area > 1e-8:
                    break
            else:
                continue
            # 先照顾小孤岛，离本组接地焊盘较近的位置优先。
            small = a if len(groups[a]) <= len(groups[b]) else b
            p, _ = nearest_points(usable, points[small])
            edges.append((p.distance(points[small]), a, b, usable, small))

    parent = list(range(len(groups)))
    chosen: list[Row] = []

    def root(n: int) -> int:
        while n != parent[n]:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    spacing = max(
        2 * r + board["rules"]["min_clearance"],
        2 * h + board["rules"]["hole_to_hole"],
        r + h + board["rules"]["hole_clearance"],
    )
    for _, a, b, usable, small in sorted(edges, key=lambda e: e[:3]):
        if root(a) == root(b):
            continue
        for via in chosen:
            pt = Point(via["at"])
            if usable.distance(pt) < spacing + 0.002:
                usable = usable.difference(
                    pt.buffer((spacing + 0.002) / math.cos(math.pi / 32), quad_segs=8)
                )
        if usable.is_empty or usable.area < 1e-8:
            continue
        p, _ = nearest_points(usable, points[small])
        chosen.append(dict(at=[p.x, p.y], net="GND", d=2 * r, drill=2 * h))
        parent[root(a)] = root(b)
    return chosen


def stitch_ground(
    board: Row, paths: Row, spec: Row, watched: set[str] | None, report: Row, summary: Row
) -> Result:
    """只在复铺后通过独立核验、未拆散原连通组且减少地网断组时采纳。"""
    base = paths, report, summary
    if (
        board["layers"] != ["Top", "Bottom"]
        or spec["net"] != "GND"
        or report["violations"]
        or not paths.get("fills")
    ):
        return base
    original = report["per_net"]["GND"]["groups"]
    if len(original) < 2:
        return base
    rule = board["nets"]["GND"]
    diameter = max(rule["via_d"], board["rules"].get("min_via_d", 0))
    drill = max(rule["via_drill"], board["rules"].get("min_via_drill", 0))
    if drill >= diameter:
        return base
    vias = _candidates(board, paths, original, diameter / 2, drill / 2)
    if not vias:
        return base
    updated = pour_routes(board, dict(paths, vias=[*paths["vias"], *vias]), spec, watched)
    after = updated[1]
    groups = after["per_net"]["GND"]["groups"]
    if (
        after["violations"]
        or len(groups) >= len(original)
        or set(after["unconnected"]) - set(report["unconnected"])
    ):
        return base
    owner = {i: n for n, g in enumerate(groups) for i in g}
    if any(len({owner[i] for i in group}) != 1 for group in original):
        return base
    return updated
