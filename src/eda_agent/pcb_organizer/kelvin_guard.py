"""按同层走线实铜保护开尔文支路。仅用于本地试铺，不改原板。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from shapely import get_parts, union_all  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

Row = dict[str, Any]


def _shape(pad: Row, layer: str) -> Any:
    return union_all([Polygon(ring) for ring in pad["shapes"].get(layer, [])])


def _terminal(index: dict[str, list[Row]], ref: str, net: str) -> Row:
    pads = index.get(ref, [])
    if len(pads) != 1 or pads[0]["net"] != net or len(pads[0]["shapes"]) != 1:
        raise ValueError(f"开尔文取样端 {ref} 不是唯一的 {net} 单层焊盘，无法验证试铺")
    return pads[0]


def _branch(board: Row, paths: Row, tap: Row, index: dict[str, list[Row]], added: list[Row]) -> Row:
    """从取样端回溯，去掉分流器焊盘后不得再接触另一条功率路径。"""
    net = tap["net"]
    start = _terminal(index, tap["source"], net)
    end = _terminal(index, tap["target"], net)
    label = f"{tap['source']} → {tap['target']}"
    layer = next(iter(start["shapes"]))
    if layer not in end["shapes"] or start is end:
        raise ValueError(f"开尔文取样 {label} 需两个不同的同层端点")
    source = _shape(start, layer)
    target = _shape(end, layer)
    pieces = [
        LineString([t["a"], t["b"]]).buffer(t["w"] / 2, quad_segs=12)
        for t in paths["tracks"]
        if t["net"] == net and t["layer"] == layer
    ]
    if source.intersects(target):
        raise ValueError(f"开尔文取样 {label} 两端铜盘有重叠")
    if not any(target.intersects(p) for p in pieces):
        # 试铺器通常不布地线。只补同层直达候选，由独立核验器检查异网、开槽与板边。
        rule = board["nets"][net]
        width = max(
            rule["width"],
            board["rules"].get("min_track", 0),
            board["rules"].get("min_connection", 0),
        )
        line = LineString([start["at"], end["at"]])
        if not line.length or (len(board["layers"]) == 4 and line.length > 2.0):
            raise ValueError(f"开尔文取样 {label} 缺少可用的独立取样路径")
        trial = line.buffer(width / 2, quad_segs=12)
        if any(trial.difference(source).intersects(p.difference(source)) for p in pieces):
            raise ValueError(f"开尔文取样 {label} 直达线会并入其他同网走线")
        added.append(dict(net=net, layer=layer, a=start["at"], b=end["at"], w=width))
        pieces.append(trial)
    # 先切去源盘再追踪，防止任意地网连通被误作独立取样。
    copper = union_all([target, *pieces]).difference(source)
    branches = [part for part in get_parts(copper) if part.intersection(target).area > 0]
    if (
        len(branches) != 1
        or branches[0].intersection(source.boundary).length <= 1e-8
        or not any(
            p.intersection(source).area > 1e-10 and p.intersection(branches[0]).area > 1e-10
            for p in pieces
        )
    ):
        raise ValueError(f"开尔文取样 {label} 未独立直达分流器端子，不能用地铜代接")
    branch = branches[0]
    for other in board["pads"]:
        if other["net"] == net and other is not start and other is not end:
            if branch.intersects(_shape(other, layer)):
                raise ValueError(f"开尔文取样 {label} 被其他同网焊盘分流")
    for via in paths["vias"]:
        if via["net"] == net and branch.distance(Point(via["at"])) <= via["d"] / 2:
            raise ValueError(f"开尔文取样 {label} 经过同网过孔，独立路径待核")
    return dict(**tap, layer=layer, branch=branch)


def guard_routes(board: Row, paths: Row, net: str) -> tuple[Row, list[Row]]:
    """同一地网可含多路取样。每一支都必须独立找到，不能只保留最后一支。"""
    if net in board.get("blocked_pour_nets", []):
        raise ValueError(f"{net} 的开尔文取样尚未核清，暂停该网试铺")
    pairs = board.get("kelvin_pairs") or []
    if not pairs:
        return paths, []
    index: dict[str, list[Row]] = defaultdict(list)
    for pad in board["pads"]:
        index[f"{pad['ref']}.{pad['num']}"].append(pad)
    guards: list[Row] = []
    added: list[Row] = []
    for pair in pairs:
        for polarity in ("positive", "negative"):
            tap = pair[polarity]
            if tap["net"] != net:
                continue
            guard = _branch(board, paths, tap, index, added)
            if any(
                other["layer"] == guard["layer"] and other["branch"].intersects(guard["branch"])
                for other in guards
            ):
                raise ValueError(f"{net} 上的开尔文取样支路相交，禁止同网并铜")
            guards.append(guard)
    return (dict(paths, tracks=[*paths["tracks"], *added]) if added else paths), guards
