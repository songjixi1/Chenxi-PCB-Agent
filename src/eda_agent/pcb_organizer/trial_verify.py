"""在毫米坐标上独立复核双层、四层空板的试布结果，不采信寻路器自报的连通率。"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain, pairwise
from math import dist, isfinite
from typing import Any

import networkx as nx  # type: ignore[import-untyped]
import numpy as np
import shapely  # type: ignore[import-untyped]
from shapely import STRtree, union_all
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

Row = dict[str, Any]
XY = tuple[float, float]
_TWO = ("Top", "Bottom")
_FOUR = ("Top", "Inner1", "Inner2", "Bottom")
_EPS = 1e-8


def _number(value: Any, *, positive: bool = False) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
        or (positive and value <= 0)
    ):
        raise ValueError("试布尺寸或坐标不是有效的有限数值")
    return float(value)


def _gap(value: Any) -> float:
    n = _number(value)
    if n < 0:
        raise ValueError("试布间距不能为负")
    return n


def _xy(pair: Any) -> XY:
    x, y = pair
    return _number(x), _number(y)


def _polygon(ring: Any) -> Polygon:
    polygon = Polygon([_xy(point) for point in ring])
    if not polygon.is_valid or polygon.is_empty or not isfinite(polygon.area):
        raise ValueError("试布轮廓为空、自交或面积无效")
    return polygon


def _outline(board: Row) -> Any:
    # Trouting 的 outline 是多个外轮廓，开槽单独放在 outline_holes。
    shape = union_all([_polygon(r) for r in board["outline"]])
    for ring in board.get("outline_holes", []):
        shape = shape.difference(_polygon(ring))
    if shape.is_empty or not shape.is_valid:
        raise ValueError("试布缺少有效板框")
    return shape


@dataclass(frozen=True)
class _Part:
    key: str
    net: str
    shape: Any
    radius: float
    clearance: float
    layers: frozenset[str]
    hole: bool = False

    def gap(self, other: _Part) -> float:
        # 线段和圆用中心几何减去半径，避免缓冲多边形引入圆弧近似误差。
        return float(self.shape.distance(other.shape)) - self.radius - other.radius


def _neighbors(
    parts: list[_Part], minimum: float, layers: tuple[str, ...]
) -> Iterator[tuple[_Part, _Part]]:
    """相邻异网物件给出最近铜距的上界。索引查询同时覆盖规则距离和这个上界。"""
    reach = max([minimum, *(p.clearance for p in parts)])
    bounds = (
        a.gap(b)
        for layer in layers
        for a, b in pairwise(p for p in parts if not p.hole and layer in p.layers)
        if a.net != b.net
    )
    reach = max(reach, min(bounds, default=0.0)) + _EPS
    if not parts:
        return
    tree = STRtree([part.shape for part in parts])
    max_radius = max(part.radius for part in parts)
    for i, a in enumerate(parts):
        distance = a.radius + max_radius + reach
        for j in tree.query(a.shape, predicate="dwithin", distance=distance):
            if i < j and a.layers & parts[j].layers:
                yield a, parts[j]


def _groups(graph: Any, terminals: dict[str, int], pads: list[Row]) -> dict[str, list[list[int]]]:
    groups: dict[str, list[list[int]]] = defaultdict(list)
    for component in nx.connected_components(graph):
        ids = sorted({terminals[key] for key in component if key in terminals})
        if ids:
            groups[pads[ids[0]]["net"]].append(ids)
    return groups


def _fills(paths: Row, clearances: dict[str, float], layers: tuple[str, ...]) -> list[_Part]:
    rows = paths.get("fills", [])
    if not isinstance(rows, list):
        raise ValueError("试布覆铜必须为逐层多边形列表")
    fills = []
    for i, row in enumerate(rows):
        net, layer = row["net"], row["layer"]
        holes = row.get("holes", [])
        if net not in clearances or layer not in layers or not isinstance(holes, list):
            raise ValueError(f"覆铜 {i} 网络、层或内环未知")
        shape = Polygon(_polygon(row["outer"]).exterior, [_polygon(h).exterior for h in holes])
        if not shape.is_valid or shape.is_empty or shape.area <= 0 or not isfinite(shape.area):
            raise ValueError(f"覆铜 {i} 的内外环相交或面积无效")
        fills.append(_Part(f"f{i}", net, shape, 0, clearances[net], frozenset([layer])))
    return fills


def _fill_pairs(
    parts: list[_Part], fills: list[_Part], minimum: float | None
) -> Iterator[tuple[_Part, _Part, float]]:
    if not fills:
        return
    # 小铜岛只看可能接触、违规或刷新异网最小铜距的邻居。后算大铜面，少量建索引。
    ordered = sorted(fills, key=lambda f: shapely.get_num_coordinates(f.shape))
    all_parts = parts + ordered
    index = STRtree([p.shape for p in all_parts])
    reach = (
        max(p.radius for p in all_parts)
        + max(minimum or 0, max(p.clearance for p in all_parts))
        + _EPS
    )
    # 对大铜面按外环和各个内环的边建索引，不能把内环之间的跳跃当作边。
    # 在铜内或横穿铜的对象间距为零，不能只量至最近轮廓的距离。
    for i, fill in enumerate(ordered, len(parts)):
        x0, y0, x1, y1 = fill.shape.bounds
        nearby = (
            range(i)
            if minimum is None
            else index.query(shapely.box(x0 - reach, y0 - reach, x1 + reach, y1 + reach))
        )
        candidates = [all_parts[j] for j in nearby if j < i and all_parts[j].layers & fill.layers]
        if not candidates:
            continue
        polygon = fill.shape
        shapely.prepare(polygon)
        objects = np.asarray([p.shape for p in candidates], dtype=object)
        touching = shapely.intersects(polygon, objects)
        distances = np.zeros(len(candidates))
        outside = np.flatnonzero(~touching)
        if outside.size:
            coords, rings = shapely.get_coordinates(shapely.get_rings(polygon), return_index=True)
            segments = np.stack([coords[:-1], coords[1:]], axis=1)[rings[:-1] == rings[1:]]
            edges = STRtree(shapely.linestrings(segments))
            pairs, gaps = edges.query_nearest(
                objects[outside], all_matches=False, return_distance=True
            )
            distances[outside[pairs[0]]] = gaps
        for other, distance in zip(candidates, distances, strict=True):
            yield fill, other, float(distance) - other.radius


def _contacts(a: _Part, b: _Part, gap: float, drills: dict[str, _Part]) -> bool:
    # 纯相切不作为可靠连接。外接圆过孔和有钻孔的焊盘必须接触铜环，不能只覆盖孔心。
    if a.radius or b.radius:
        if gap >= -_EPS:
            return False
    elif not a.shape.relate_pattern(b.shape, "T********"):
        return False
    for barrel, copper in ((a, b), (b, a)):
        hole = drills.get(barrel.key.rsplit("/", 2)[0])
        if hole and hole.shape.geom_type == "Polygon":
            feature = copper.shape.buffer(copper.radius) if copper.radius else copper.shape
            if hole.shape.covers(feature):
                return False
        if hole and copper.radius < hole.radius:
            x0, y0, x1, y1 = copper.shape.bounds
            if (
                max(x1 - x0, y1 - y0) <= 2 * hole.radius
                and hole.shape.hausdorff_distance(copper.shape) + copper.radius
                <= hole.radius + _EPS
            ):
                return False
    return True


def _fill_check(
    fills: list[_Part], graph: Any, terminals: dict[str, int], layers: tuple[str, ...]
) -> Row:
    attached: set[str] = set()
    for group in nx.connected_components(graph):
        if not group.isdisjoint(terminals):
            attached.update(group)
    return {
        "count": len(fills),
        "floating": [i for i, fill in enumerate(fills) if fill.key not in attached],
        "area_mm2": {
            layer: round(union_all([f.shape for f in fills if layer in f.layers]).area, 6)
            for layer in layers
        },
    }


def _isolated(groups: list[list[int]], pads: list[Row]) -> list[Row]:
    """每个孤岛给出一个端点和最近异组焊盘。距离是直线中心距，不表示可走线长度。"""
    clues = []
    for group in groups:
        gap, i, j = min(
            (dist(pads[a]["at"], pads[b]["at"]), a, b)
            for a in group
            for other in groups
            if other is not group
            for b in other
        )
        p = pads[i]
        clues.append(
            {
                "index": i,
                "pin": f"{p['ref']}.{p['num']}",
                "at": list(p["at"]),
                "nearest_index": j,
                "nearest_at": list(pads[j]["at"]),
                "distance_mm": round(gap, 6),
                "group_size": len(group),
            }
        )
    return sorted(clues, key=lambda c: (-c["distance_mm"], c["index"]))


def verify_routes(board: Row, paths: Row, *, protect_smd: bool = False) -> Row:
    """独立检查裸板和试布路径。开启贴片保护时同网过孔的铜环也须与贴片焊盘分离。"""
    try:
        return _verify(board, paths, protect_smd=protect_smd)
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError(f"试布核查输入不完整或格式错误：{exc}") from exc


def _through(item: Row, layers: tuple[str, ...]) -> bool:
    """协议省略层时表示贯穿。显式的局部层对、盲埋孔不能当作贯穿孔。"""
    return (
        tuple(item.get("layers", layers)) == layers
        and ("layer" not in item or (layers == _TWO and item["layer"] in layers))
        and not any(item.get(k) for k in ("blind", "buried"))
        and not any(k in item for k in ("start_layer", "end_layer", "from_layer", "to_layer"))
        and all(
            str(item[k]).upper() in ("THROUGH", "NORMAL")
            for k in ("type", "viaType", "via_type")
            if k in item
        )
    )


def _verify(board: Row, paths: Row, *, protect_smd: bool = False) -> Row:
    layers = tuple(board["layers"])
    if layers not in (_TWO, _FOUR):
        raise ValueError("试布层序须为 Top、Bottom 双层或 Top、Inner1、Inner2、Bottom 四层")
    stack = frozenset(layers)
    if any(board.get(k) for k in ("tracks", "vias", "copper_shapes", "pours", "zones")):
        raise ValueError("试布核查不接受未纳入计算的原有铜或禁布区")
    outline = _outline(board)
    rules, nets, pads = board["rules"], board["nets"], board["pads"]
    copper_gap = _gap(rules["min_clearance"])
    hole_gap = _gap(rules["hole_clearance"])
    hole_pair = _gap(rules["hole_to_hole"])
    edge_gap = _gap(rules["edge_clearance"])
    min_track = max(_gap(rules.get("min_track", 0)), _gap(rules.get("min_connection", 0)))
    min_via = _gap(rules.get("min_via_d", 0))
    min_drill = _gap(rules.get("min_via_drill", 0))
    clearances: dict[str, float] = {}
    for net, rule in nets.items():
        if not isinstance(net, str) or not net.strip():
            raise ValueError("试布网络名称无效")
        clearances[net] = max(copper_gap, _gap(rule["clearance"]))
        for field in ("width", "via_d", "via_drill"):
            _number(rule[field], positive=True)
        if rule["via_d"] <= rule["via_drill"]:
            raise ValueError("过孔规则未保留铜环")

    parts: list[_Part] = []
    graph = nx.Graph()
    terminals: dict[str, int] = {}
    counts: Counter[str] = Counter()
    lengths: Counter[str] = Counter()
    via_counts: Counter[str] = Counter()
    issues: list[Row] = []
    affected: set[str] = set()

    def flag(kind: str, actual: float, limit: float, *items: _Part) -> None:
        issues.append(
            {
                "kind": kind,
                "objects": [item.key for item in items],
                "actual_mm": round(actual, 8),
                "limit_mm": round(limit, 8),
            }
        )
        affected.update(item.net for item in items if item.net in nets)

    # 转换器会把同一无网钻孔同时列入焊盘和机械孔。只在两个来源之间去重，
    # 不合并路径中碰巧同坐标的过孔，保留孔间冲突。
    holes: dict[tuple[XY, float], _Part] = {}
    for i, hole in enumerate(board.get("holes", [])):
        if not _through(hole, layers):
            raise ValueError(f"钻孔 {i} 必须贯穿全部铜层")
        at = _xy(hole["at"])
        radius = _number(hole["r"], positive=True)
        gap = max(hole_gap, _gap(hole.get("clearance", 0)))
        holes[at, radius] = _Part(f"h{i}", "", Point(at), radius, gap, stack, hole=True)

    for i, pad in enumerate(pads):
        net = pad["net"]
        if net == "":
            net = f"无网焊盘#{i}"
            while net in nets:
                net += "_"
        elif net not in nets:
            raise ValueError(f"焊盘 {i} 网络未声明")
        else:
            counts[net] += 1
        at = _xy(pad["at"])
        center = Point(at)
        shapes = pad["shapes"]
        if not shapes or not set(shapes) <= stack:
            raise ValueError(f"焊盘 {i} 缺少有效铜层")
        if layers == _FOUR:
            if "drill_r" in pad:
                if set(shapes) != stack or not _through(pad, layers):
                    raise ValueError(f"焊盘 {i} 贯穿孔缺少完整四层铜形或层序不符")
            elif len(shapes) != 1 or not set(shapes) <= set(_TWO):
                raise ValueError(f"贴片焊盘 {i} 仅允许单个外层")
        gap = max(clearances.get(net, copper_gap), _gap(pad.get("clearance", 0)))
        key = f"p{i}:{pad['ref']}.{pad['num']}"
        plated: list[str] = []
        for layer, rings in shapes.items():
            if not rings:
                raise ValueError(f"焊盘 {i} 缺少铜形")
            for k, ring in enumerate(rings):
                shape = _polygon(ring)
                label = f"{key}/{layer}/{k}"
                parts.append(_Part(label, net, shape, 0, gap, frozenset([layer])))
                if net in nets:
                    terminals[label] = i
                    graph.add_node(label)
                if shape.covers(center):
                    plated.append(label)
        if "drill_r" in pad:
            # 已投影的槽孔用独立孔形计算，旧格式保留外接圆的保守间距。
            radius = _number(pad["drill_r"], positive=True)
            same = holes.pop((at, radius), None)
            bore = center
            if "drill_shape" in pad:
                bore = _polygon(pad["drill_shape"])
                if not bore.covers(center):
                    raise ValueError(f"槽孔 {i} 与焊盘中心不符")
                radius = 0
            parts.append(
                _Part(
                    key, net, bore, radius, same.clearance if same else hole_gap, stack, hole=True
                )
            )
            if pad.get("plated", True) is True:
                graph.add_edges_from(pairwise(plated))
    parts.extend(holes.values())

    for i, t in enumerate(paths["tracks"]):
        net, layer = t["net"], t["layer"]
        if net not in nets or layer not in stack:
            raise ValueError(f"走线 {i} 网络或层未知")
        width = _number(t["w"], positive=True)
        line = LineString([_xy(t["a"]), _xy(t["b"])])
        if not line.is_valid or not isfinite(line.length):
            raise ValueError(f"走线 {i} 退化或长度无效")
        track = _Part(f"t{i}", net, line, width / 2, clearances[net], frozenset([layer]))
        parts.append(track)
        lengths[net] += line.length
        expected_width = max(min_track, nets[net]["width"])
        if "tap" in t:
            if t["tap"] not in nets[net].get("tap_pins", []):
                raise ValueError("未识别的采样端点")
            expected_width = max(min_track, nets[net]["tap_width"])
        if abs(width - expected_width) > _EPS:
            flag("线宽", width, expected_width, track)

    for i, v in enumerate(paths["vias"]):
        net = v["net"]
        if net not in nets or not _through(v, layers) or v.get("plated", True) is not True:
            raise ValueError(f"过孔 {i} 网络未知或非贯穿镀孔，不支持盲埋孔")
        center = Point(_xy(v["at"]))
        d = _number(v["d"], positive=True)
        drill = _number(v["drill"], positive=True)
        via = _Part(f"v{i}", net, center, d / 2, clearances[net], stack)
        parts.append(_Part(via.key, net, center, drill / 2, hole_gap, stack, hole=True))
        via_counts[net] += 1
        expected_d = max(min_via, nets[net]["via_d"])
        expected_drill = max(min_drill, nets[net]["via_drill"])
        if abs(d - expected_d) > _EPS:
            flag("过孔外径", d, expected_d, via)
        if abs(drill - expected_drill) > _EPS:
            flag("过孔钻径", drill, expected_drill, via)
        if d <= drill:
            flag("过孔无铜环", d, drill, via)
        else:
            parts.append(via)

    fills = _fills(paths, clearances, layers)
    strict_contacts = bool(fills) or layers == _FOUR or any("drill_shape" in p for p in pads)
    drills = {p.key: p for p in parts if p.hole} if strict_contacts else {}
    for i, region in enumerate(board.get("keepouts", [])):
        if (
            any(type(region.get(k)) is not bool for k in ("tracks", "vias", "pours"))
            or not region.get("polys")
            or not region.get("layers")
            or not set(region["layers"]) <= stack
        ):
            raise ValueError("禁布区层序、类型或多边形缺失")
        shapes = union_all([_polygon(ring) for ring in region["polys"]])
        gap = _gap(region.get("clearance", 0))
        barrier = _Part(f"k{i}", "", shapes, 0, gap, frozenset(region["layers"]))
        for part in chain(parts, fills):
            if not part.layers & barrier.layers:
                continue
            purpose = {"v": "vias", "t": "tracks", "f": "pours"}.get(part.key[0])
            # 单纯的禁布/禁铺规则不禁止焊盘。实有铜点则同时验证焊盘与孔。
            if not (region[purpose] if purpose else gap):
                continue
            limit = max(part.clearance, gap) if gap else 0
            actual = barrier.gap(part)
            if actual <= 0 or actual < limit - _EPS:
                flag("保留铜或禁布区", actual, limit, part, barrier)
    for p in chain(parts, fills):
        distance = outline.boundary.distance(p.shape) - p.radius
        if not outline.covers(p.shape):
            distance = -abs(distance)
            flag("越界", distance, edge_gap, p)
        elif distance < edge_gap - _EPS:
            flag("孔至板边" if p.hole else "铜至板边", distance, edge_gap, p)

    minimum: float | None = None

    def pairs() -> Iterator[tuple[_Part, _Part, float]]:
        for a, b in _neighbors(parts, hole_pair, layers):
            yield a, b, a.gap(b)
        yield from _fill_pairs(parts, fills, minimum)

    smd_contacts: dict[tuple[int, str], tuple[float, _Part, _Part]] = {}
    for a, b, gap in pairs():
        # _neighbors 按输入顺序给出焊盘和过孔。同一物理焊盘可有多片铜形，
        # 每个焊盘与过孔只报一条，优先报告钻孔，再取同类中侵入最深的部位。
        if protect_smd and gap <= _EPS and a.net == b.net and b.key.startswith("v"):
            pad_id = terminals.get(a.key)
            if pad_id is not None and "drill_r" not in pads[pad_id]:
                pair_key = (pad_id, b.key)
                prior = smd_contacts.get(pair_key)
                if prior is None or (b.hole, -gap) > (prior[2].hole, -prior[0]):
                    smd_contacts[pair_key] = (gap, a, b)
        if a.hole and b.hole:
            kind, limit = "孔间", hole_pair
        elif a.hole or b.hole:
            if a.net == b.net:
                continue
            kind, limit = "异网孔铜", a.clearance if a.hole else b.clearance
        elif a.net == b.net:
            if gap <= _EPS and (not strict_contacts or _contacts(a, b, gap, drills)):
                graph.add_edge(a.key, b.key)
            continue
        else:
            minimum = min(gap, minimum) if minimum is not None else gap
            kind, limit = "异网铜间", max(a.clearance, b.clearance)
        if gap < limit - _EPS or gap <= 0:
            flag(kind, gap, limit, a, b)

    for gap, pad_part, via_part in smd_contacts.values():
        kind = "同网过孔钻孔侵入贴片焊盘" if via_part.hole else "同网过孔铜环接触贴片焊盘"
        flag(kind, gap, 0, pad_part, via_part)

    by_net = _groups(graph, terminals, pads)
    per_net: dict[str, Row] = {}
    unconnected = []
    for net, count in sorted(counts.items()):
        groups = by_net[net]
        connected = len(groups) == 1
        if count > 1 and not connected:
            unconnected.append(net)
        per_net[net] = {
            "length_mm": round(lengths[net], 6),
            "vias": via_counts[net],
            "connected": connected,
            "groups": groups,
            "pad_count": count,
            "isolated": [] if connected else _isolated(groups, pads),
        }
    total = sum(n > 1 for n in counts.values())
    return {
        **({"fill_check": _fill_check(fills, graph, terminals, layers)} if fills else {}),
        "total_nets": total,
        "connected_nets": total - len(unconnected),
        "unconnected": unconnected,
        "per_net": per_net,
        "length_mm": round(sum(lengths.values()), 6),
        "vias": sum(via_counts.values()),
        "issues": issues,
        "violations": len(issues),
        "violation_nets": sorted(affected),
        "min_clearance_mm": None if minimum is None else round(minimum, 8),
    }
