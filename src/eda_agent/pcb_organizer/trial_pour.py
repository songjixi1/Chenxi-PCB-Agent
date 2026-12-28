"""双面或指定内层直连试铺。只采用独立几何核查认可的实际接触，不把整张网络预先合并。"""

from __future__ import annotations

import math
from typing import Any

from shapely import STRtree, get_parts, union_all  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

from .kelvin_guard import guard_routes
from .trial_verify import _outline, verify_routes

Row = dict[str, Any]
_MM = 0.0254
# 每象限 12 段，用外切圆和额外 1 μm 留量补偿圆弧离散及坐标舍入。
_SEG = 12
_COS = math.cos(math.pi / (4 * _SEG))


def plane_board(board: Row, spec: Row) -> Row:
    """构造路由器的目标区域。原始输入中不允许有任何未经处理的铜。"""
    if not isinstance(spec, dict) or set(spec) != {"net", "min_width_mil"}:
        raise ValueError("双面试铺须明确给出 net 和 min_width_mil")
    net = spec["net"]
    if (
        not isinstance(net, str)
        or net not in board["nets"]
        or sum(p["net"] == net for p in board["pads"]) < 2
    ):
        raise ValueError("铺铜网必须是原板上已核实的多端网，请核对完整名称")
    width = spec["min_width_mil"]
    if (
        isinstance(width, bool)
        or not isinstance(width, (float, int))
        or not math.isfinite(width)
        or not 0 < width <= 1000
    ):
        raise ValueError("铺铜最小宽度须为正数且不超过 1000 mil")
    if board.get("pours") or len(board["outline"]) != 1:
        raise ValueError("双面试铺仅支持无既有铺铜的单外框")
    zone = {
        "net": net,
        "layers": board["layers"],
        "polys": board["outline"],
        "priority": 0,
        "min_width": width * _MM,
        "clearance": max(board["rules"]["min_clearance"], board["nets"][net]["clearance"]),
        "pad_connection": 2,
    }
    if board.get("outline_holes"):
        zone["holes"] = [board["outline_holes"]]
    return protect_pads(dict(board, pours=[zone]))


def signal_board(board: Row, spec: Row) -> Row:
    """只把非地网交给寻路器。地焊盘和孔仍为障碍，宿主在原始网表上试铺、核验。"""
    protected = plane_board(board, spec)
    net = spec["net"]
    gap = board["nets"][net]["clearance"]
    pads = [
        dict(p, net="", clearance=max(gap, p.get("clearance", 0))) if p["net"] == net else p
        for p in board["pads"]
    ]
    return dict(
        protected,
        pours=[],
        pads=pads,
        nets={name: rule for name, rule in board["nets"].items() if name != net},
    )


def protect_pads(board: Row) -> Row:
    """相同过孔约束可用于逐线基线，避免不同打孔规则造成对比失真。"""
    # 所有贴片焊盘都作过孔禁入区，包括同网焊盘。Trouting 按过孔外径
    # 扩张禁区，避免仅把孔心排除在焊盘外而仍有钻孔切入。允许走线和铺铜。
    smd = [
        ring
        for pad in board["pads"]
        if not pad.get("drill_r")
        for rings in pad["shapes"].values()
        for ring in rings
    ]
    keep = (
        [{"polys": smd, "layers": board["layers"], "tracks": False, "vias": True, "pours": False}]
        if smd
        else []
    )
    return dict(board, keepouts=[*board.get("keepouts", []), *keep])


def _guard(shape: Any, gap: float) -> Any:
    return shape.buffer((gap + 0.001) / _COS, quad_segs=_SEG)


def _mask(board: Row, paths: Row, net: str, layer: str) -> tuple[Any, list[Any], list[Any]]:
    """按最大适用间距避让异网。分开保存同网钻孔和能接触铜面的对象。"""
    nets, rules = board["nets"], board["rules"]
    clearance = max(rules["min_clearance"], nets[net]["clearance"])
    hole_gap = rules["hole_clearance"]
    blocked, drills, contacts = [], [], []
    for guard in board.get("_kelvin_guards", []):
        if guard["layer"] == layer:
            blocked.append(_guard(guard["branch"], clearance))

    def copper(item: Row, geom: Any, radius: float = 0.0) -> None:
        other = item["net"]
        if other == net:
            contacts.append(geom.buffer(radius, quad_segs=_SEG) if radius else geom)
        else:
            gap = max(clearance, nets.get(other, {}).get("clearance", 0), item.get("clearance", 0))
            blocked.append(_guard(geom, gap + radius))

    def bore(item: Row, r: float) -> None:
        point = Polygon(item["drill_shape"]) if item.get("drill_shape") else Point(item["at"])
        if item.get("drill_shape"):
            r = 0
        if item.get("net") == net:
            drills.append(point.buffer(r / _COS, quad_segs=_SEG) if r else point)
        else:
            blocked.append(_guard(point, r + max(hole_gap, item.get("clearance", 0))))

    for region in board.get("keepouts", []):
        if region["pours"] and layer in region["layers"]:
            gap = region.get("clearance", 0)
            for ring in region["polys"]:
                blocked.append(_guard(Polygon(ring), max(clearance, gap) if gap else 0))
    for hole in board.get("holes", []):
        bore(hole, hole["r"])
    for pad in board["pads"]:
        for ring in pad["shapes"].get(layer, []):
            copper(pad, Polygon(ring))
        if pad.get("drill_r"):
            bore(pad, pad["drill_r"])
    for track in paths["tracks"]:
        if track["layer"] == layer:
            copper(track, LineString([track["a"], track["b"]]), track["w"] / 2)
    for via in paths["vias"]:
        copper(via, Point(via["at"]), via["d"] / 2)
        bore(via, via["drill"] / 2)
    outline = _outline(board)
    # 外框、槽边均退让。铜面不是将净空轮廓用任意线段首尾拼接。
    safe = outline.buffer(-(rules["edge_clearance"] + 0.001) / _COS, quad_segs=_SEG)
    return safe.difference(union_all(blocked)), drills, contacts


def _fill_layer(board: Row, paths: Row, spec: Row, layer: str) -> tuple[list[Row], int]:
    allowed, drills, contacts = _mask(board, paths, spec["net"], layer)
    r = spec["min_width_mil"] * _MM / 2
    # 形态学开运算滤掉窄缝。直连焊盘、过孔的钻孔最后单独扣除。
    solid = allowed.buffer(-r / _COS, quad_segs=_SEG).buffer(r, quad_segs=_SEG)
    solid = solid.intersection(allowed).difference(union_all(drills))
    tree = STRtree(contacts)
    fills = []
    removed = 0
    for poly in get_parts(solid):
        if poly.is_empty or poly.area <= 1e-10:
            continue
        if poly.geom_type != "Polygon" or not poly.is_valid:
            raise ValueError("试铺产生不可核实的铜面")
        if not any(
            poly.intersection(contacts[i]).area > 1e-10
            for i in tree.query(poly, predicate="intersects")
        ):
            removed += 1
            continue
        fills.append(
            {
                "net": spec["net"],
                "layer": layer,
                "outer": list(poly.exterior.coords),
                "holes": [list(ring.coords) for ring in poly.interiors],
            }
        )
    return fills, removed


def _reference_gaps(
    paths: Row,
    net: str,
    watched: set[str],
    *,
    four: bool = False,
    segments: list[Row] | None = None,
) -> list[Row]:
    """重点网络的中心线投影。只量正对面没铺到此网的部分，不推断真实回流。"""
    # L3 是分网电源线，L4 没有相邻地参考，底层线段全部计入缺口。
    references = (
        {"Top": "Inner1", "Bottom": None, "Inner2": "Inner1"}
        if four
        else {"Top": "Bottom", "Bottom": "Top"}
    )
    back = {
        layer: union_all(
            [
                Polygon(f["outer"], f["holes"])
                for f in paths["fills"]
                if f["layer"] == references[layer] and f["net"] == net
            ]
        )
        for layer in references
    }
    groups: dict[tuple[str, str], list[Any]] = {}
    for item in paths["tracks"]:
        other = item["net"]
        if other == net or other not in watched:
            continue
        groups.setdefault((other, item["layer"]), []).append(LineString([item["a"], item["b"]]))
    totals: dict[str, list[float]] = {}
    for (other, layer), lines in groups.items():
        line = union_all(lines)
        acc = totals.setdefault(other, [0.0, 0.0])
        gap = line.difference(back[layer])
        acc[0] += gap.length
        if segments is not None:
            for piece in get_parts(gap):
                if piece.geom_type == "LineString" and piece.length > 0:
                    segments.append(dict(net=other, layer=layer, points=list(piece.coords)))
        acc[1] += line.length
    return [
        {"net": name, "outside_mm": round(gap, 3), "projection_mm": round(length, 3)}
        for name, (gap, length) in sorted(totals.items(), key=lambda x: (-x[1][0], x[0]))
    ]


def reference_segments(paths: Row, pour: Row) -> list[Row]:
    """仅在预览时展开已核算的开窗段，避免在每条操作记录中复制几何。"""
    segments: list[Row] = []
    if pour.get("reference_gaps"):
        _reference_gaps(
            paths,
            pour["net"],
            {n["net"] for n in pour["reference_gaps"]},
            four="Inner1" in pour["areas_mm2"],
            segments=segments,
        )
    return segments


def pour_routes(
    board: Row, paths: Row, spec: Row, watched: set[str] | None = None
) -> tuple[Row, Row, Row]:
    """保留外部实际轨迹，重新计算铜面、浮岛和所有焊盘连通分组。"""
    net = spec["net"]
    fills: list[Row] = []
    original = paths
    paths, guards = guard_routes(board, paths, net)
    if guards:
        board = dict(board, _kelvin_guards=guards)
    removed = 0
    for layer in ["Inner1"] if len(board["layers"]) == 4 else board["layers"]:
        parts, count = _fill_layer(board, paths, spec, layer)
        fills.extend(parts)
        removed += count
    actual = dict(paths, fills=fills)
    report = verify_routes(board, actual, protect_smd=True)
    floating = set(report.get("fill_check", {}).get("floating", []))
    if floating:
        removed += len(floating)
        actual["fills"] = [f for i, f in enumerate(fills) if i not in floating]
        report = verify_routes(board, actual, protect_smd=True)
    if guards and original is not paths and report["violations"]:
        raise ValueError("开尔文试铺直达线未通过几何复核，需独立调整取样路径")
    areas = {
        layer: round(
            sum(
                Polygon(f["outer"], f["holes"]).area for f in actual["fills"] if f["layer"] == layer
            ),
            4,
        )
        for layer in board["layers"]
    }
    per = report["per_net"][net]
    summary = {
        **spec,
        "connection": "solid",
        "vias": per["vias"],
        "areas_mm2": areas,
        "board_mm2": round(_outline(board).area, 4),
        "removed_islands": removed,
        "pad_groups": sorted((len(g) for g in per["groups"]), reverse=True),
        "islands": len(actual["fills"]),
    }
    if per["connected"] and not report["violations"] and watched:
        summary["reference_gaps"] = _reference_gaps(
            actual, net, watched, four=len(board["layers"]) == 4
        )
    if guards:
        summary["kelvin_guards"] = [
            {k: g[k] for k in ("net", "source", "target", "layer")} for g in guards
        ]
        summary["kelvin_added"] = len(paths["tracks"]) - len(original["tracks"])
    return actual, report, summary
