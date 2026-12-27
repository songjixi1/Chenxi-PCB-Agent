"""真实多边形多层 A* 寻路、协商拥堵（Negotiated Congestion）与布局-出线联合试算器。

重要安全边界：
- 本模块仅用于内存中的可布线性分析、多网络通道竞争诊断与器件候选位姿选优；
- 严禁将任何试算走线、过孔或铺铜写入真实嘉立创工程，严禁调用官方自动布线。

开源算法复用与版权声明：
- 真实几何多层网格 A* 寻路、过孔换层、布局-出线联合螺旋搜索 (`place_and_escape_search`)
  与多网布线顺序排列对比 (`compare_route_orders`) 移植改编自
  `v0id-byte/lceda-pcb-automation` (`lib/router.py`, `tools/place_route.py`, `tools/route_order.py`)
  [MIT License, Copyright (c) 2026 Soren Qin]。
- 多网络联合协商拥堵迭代 (`negotiated_congestion_trial`, 动态罚分 `pres *= pres_mult` 与
  历史拥堵累积 `hist += hist_add`) 移植改编自
  `TommyHolt/trouting` (`trouting/router.py`)
  [MIT License, Copyright (c) 2026 Tommy Holt]。
"""

from __future__ import annotations

import heapq
import itertools
import math
from typing import Any

import numpy as np
from shapely import intersects_xy  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon, box  # type: ignore[import-untyped]
from shapely.ops import unary_union  # type: ignore[import-untyped]

from . import generic_board as geo
from .channel_geometry import _limits
from .reserved_zones import resolve_reserved_zone

Row = dict[str, Any]
MIL_MM = 0.0254


def _outline_polygon(board: Row) -> Polygon:
    outline = board.get("outline") or {}
    pts = outline.get("polygon_mil")
    if pts and len(pts) >= 3:
        return Polygon(pts, holes=outline.get("holes_mil") or []).buffer(0)
    return Polygon(
        [
            (float(outline.get("min_x", 0.0)), float(outline.get("min_y", 0.0))),
            (float(outline.get("max_x", 1000.0)), float(outline.get("min_y", 0.0))),
            (float(outline.get("max_x", 1000.0)), float(outline.get("max_y", 1000.0))),
            (float(outline.get("min_x", 0.0)), float(outline.get("max_y", 1000.0))),
        ]
    )


def _pad_polygon(comp: Row, pad: Row, pose: tuple[float, float, float]) -> Polygon:
    """用 Shapely 构造真实焊盘多边形（含旋转、圆/椭圆/矩形焊盘）。"""
    cx, cy, cang = pose
    box = geo.pad_world_bbox(pad, cx, cy, cang)
    x0, y0, x1, y1 = box
    shape_kind = str(pad.get("shape") or "").upper()
    if shape_kind in ("ELLIPSE", "CIRCLE", "ROUND"):
        rx = max(1.0, (x1 - x0) / 2.0)
        ry = max(1.0, (y1 - y0) / 2.0)
        if abs(rx - ry) < 0.5:
            return Point((x0 + x1) / 2.0, (y0 + y1) / 2.0).buffer(rx, quad_segs=8)
    return Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


def _pad_layers(comp: Row, pad: Row) -> tuple[int, ...]:
    if (
        pad.get("through_hole")
        or pad.get("hole_mil")
        or str(pad.get("layer") or "") in ("12", "ALL", "MULTI")
    ):
        return (0, 1)
    if pad.get("copper_layers") or pad.get("layer_id") or pad.get("hole_w") or pad.get("hole_h"):
        return tuple({"Top": 0, "Bottom": 1}[s] for s in geo.copper_layers(comp, pad))
    side = str(comp.get("side") or "top").lower()
    return (1,) if side in ("bottom", "bot", "2") else (0,)


def _comp_body_polygon(comp: Row, pose: tuple[float, float, float]) -> Polygon:
    cx, cy, cang = pose
    lb = comp.get("bbox") or comp.get("body_bbox") or comp.get("local_bbox")
    if not lb or len(lb) != 4:
        w = float(comp.get("w") or 40.0)
        h = float(comp.get("h") or 40.0)
        lb = (-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
    x0, y0, x1, y1 = geo.world_bbox(lb, cx, cy, cang)
    return Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


class RealBoardTrialRouter:
    """基于 Shapely + NumPy 的双层真实焊盘几何 A* 内存试算器。"""

    def __init__(
        self,
        board: Row,
        poses: dict[str, tuple[float, float, float]] | None = None,
        *,
        res_mil: float = 5.0,
        edge_mil: float = 12.0,
        via_od_mil: float = 24.0,
        reserved_zones: list[Row] | None = None,
    ) -> None:
        board = geo.layout_geometry(board)
        self.board = board
        self.res = float(res_mil)
        self.edge = float(edge_mil)
        self.via_od = float(via_od_mil)
        self.poses: dict[str, tuple[float, float, float]] = {
            str(c["des"]): (float(c["x"]), float(c["y"]), float(c["ang"]))
            for c in (board.get("components") or [])
            if c.get("des")
        }
        if poses:
            self.poses.update(
                {str(k): (float(v[0]), float(v[1]), float(v[2])) for k, v in poses.items()}
            )

        spec, exclusions = _limits(board)
        self.outline = _outline_polygon(board)
        if spec.kind == "ROUNDED_RECTANGLE":
            x, y, r, t = spec.bounds
            radius = spec.corner_radius_mil
            self.outline = box(x + radius, y + radius, r - radius, t - radius).buffer(radius)
        b = self.outline.bounds
        self.x0 = math.floor(b[0] / self.res) * self.res
        self.y0 = math.floor(b[1] / self.res) * self.res
        self.nx = max(4, int(math.ceil((b[2] - self.x0) / self.res)) + 1)
        self.ny = max(4, int(math.ceil((b[3] - self.y0) / self.res)) + 1)

        # 收集所有焊盘真实多边形
        self.pads: list[Row] = []
        self.pad_by_key: dict[tuple[str, str], Row] = {}
        self.ambiguous_keys: set[tuple[str, str]] = set()
        self.keepout_polys: list[tuple[Polygon, tuple[int, ...]]] = [
            (box(*bounds), (0, 1)) for bounds in exclusions
        ]
        self.comps: dict[str, Row] = {
            str(c["des"]): c for c in (board.get("components") or []) if c.get("des")
        }
        for des, comp in self.comps.items():
            pose = self.poses[des]
            for hole in comp.get("holes") or []:
                # 独立孔无同网豁免。按孔外包框在两层避让。
                drill = geo.hole_world_bbox(hole, *pose)
                if drill[0] >= drill[2] or drill[1] >= drill[3]:
                    raise ValueError(f"{des} 缺少可核实的独立钻孔尺寸")
                self.keepout_polys.append((box(*drill), (0, 1)))
            for p in comp.get("pads") or []:
                pnum = str(p["num"]) if p.get("num") is not None else ""
                poly = _pad_polygon(comp, p, pose)
                layers = _pad_layers(comp, p)
                cx_p, cy_p = poly.centroid.x, poly.centroid.y
                rec = dict(
                    key=(des, pnum),
                    des=des,
                    pin=pnum,
                    net=str(p.get("net") or "").strip(),
                    layers=layers,
                    poly=poly,
                    x=cx_p,
                    y=cy_p,
                )
                self.pads.append(rec)
                if not pnum or (des, pnum) in self.pad_by_key:
                    self.ambiguous_keys.add((des, pnum))
                self.pad_by_key[(des, pnum)] = rec

        # 仅在试算时避让指定区域，不把装配预留区转成永久禁铜。
        for z in reserved_zones or []:
            if z.get("purpose") in ("height_limit", "assembly_zone"):
                continue
            if "box_mil" in z:
                bounds = z["box_mil"]
            elif "width_mm" in z or "width_mil" in z:
                bounds = resolve_reserved_zone(board, z)["box_mil"]
            else:
                bounds = [
                    float(z[k]) / MIL_MM for k in ("x_min_mm", "y_min_mm", "x_max_mm", "y_max_mm")
                ]
            layers = {"top": (0,), "bottom": (1,), "both": (0, 1)}[
                str(z.get("side") or "Both").lower()
            ]
            self.keepout_polys.append((box(*bounds), layers))

    def _to_grid(self, x: float, y: float) -> tuple[int, int]:
        gx = max(0, min(self.nx - 1, int(round((x - self.x0) / self.res))))
        gy = max(0, min(self.ny - 1, int(round((y - self.y0) / self.res))))
        return gx, gy

    def _to_world(self, gx: int, gy: int) -> tuple[float, float]:
        return (round(self.x0 + gx * self.res, 3), round(self.y0 + gy * self.res, 3))

    def _stamp_poly(
        self, mask: np.ndarray, poly: Polygon, inflate: float, value: bool = True
    ) -> None:
        buf = poly.buffer(inflate, quad_segs=4) if inflate > 0 else poly
        if buf.is_empty:
            return
        minx, miny, maxx, maxy = buf.bounds
        ix0 = max(0, int(math.floor((minx - self.x0) / self.res)))
        ix1 = min(self.nx - 1, int(math.ceil((maxx - self.x0) / self.res)))
        iy0 = max(0, int(math.floor((miny - self.y0) / self.res)))
        iy1 = min(self.ny - 1, int(math.ceil((maxy - self.y0) / self.res)))
        if ix0 > ix1 or iy0 > iy1:
            return
        # 包围盒只限定采样范围。把整根折线的包围盒填满会封死相邻出口。
        x = self.x0 + np.arange(ix0, ix1 + 1)[:, None] * self.res
        y = self.y0 + np.arange(iy0, iy1 + 1)[None, :] * self.res
        mask[ix0 : ix1 + 1, iy0 : iy1 + 1][intersects_xy(buf, x, y)] = value

    def _build_masks(
        self,
        net: str,
        width_mil: float,
        clearance_mil: float,
        extra_tracks: list[tuple[int, LineString, float, str]] | None = None,
        extra_vias: list[tuple[Point, float, str]] | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """构建双层 (2, nx, ny) 走线阻挡掩码与 (nx, ny) 过孔阻挡掩码。"""
        trk_block = np.zeros((2, self.nx, self.ny), dtype=bool)
        via_block = np.zeros((self.nx, self.ny), dtype=bool)

        # 板边内缩限制
        margin_cells = max(1, int(math.ceil((self.edge + width_mil / 2.0) / self.res)))
        trk_block[:, :margin_cells, :] = True
        trk_block[:, -margin_cells:, :] = True
        trk_block[:, :, :margin_cells] = True
        trk_block[:, :, -margin_cells:] = True
        via_margin = max(1, int(math.ceil((self.edge + self.via_od / 2.0) / self.res)))
        via_block[:via_margin, :] = True
        via_block[-via_margin:, :] = True
        via_block[:, :via_margin] = True
        via_block[:, -via_margin:] = True

        trk_inf = width_mil / 2.0 + clearance_mil
        via_inf = self.via_od / 2.0 + clearance_mil

        # 对角步中点到格点至多半格对角线。给禁区转角补足该投影和圆弧离散误差，
        # 避免网格两端均在禁区外，中间线段却切入开孔或板边禁区。
        region_margin = math.hypot(trk_inf, self.res / math.sqrt(2)) / math.cos(math.pi / 16)
        for poly, layers in self.keepout_polys:
            for lay in layers:
                self._stamp_poly(trk_block[lay], poly, region_margin)
            self._stamp_poly(via_block, poly, via_inf)
        for p in self.pads:
            if p["net"] == net and net != "":
                continue
            for lay in p["layers"]:
                self._stamp_poly(trk_block[lay], p["poly"], trk_inf, True)
            self._stamp_poly(via_block, p["poly"], via_inf, True)

        for lay, line, w, tnet in extra_tracks or []:
            if tnet == net:
                continue
            self._stamp_poly(trk_block[lay], line, w / 2.0 + width_mil / 2.0 + clearance_mil, True)
            self._stamp_poly(via_block, line, w / 2.0 + self.via_od / 2.0 + clearance_mil, True)

        for pt, vd, vnet in extra_vias or []:
            if vnet == net:
                continue
            self._stamp_poly(trk_block[0], pt, vd / 2.0 + width_mil / 2.0 + clearance_mil, True)
            self._stamp_poly(trk_block[1], pt, vd / 2.0 + width_mil / 2.0 + clearance_mil, True)
            self._stamp_poly(via_block, pt, vd / 2.0 + self.via_od / 2.0 + clearance_mil, True)

        return trk_block, via_block

    def route_pair(
        self,
        start_key: tuple[str, str],
        end_key: tuple[str, str],
        *,
        width_mil: float = 10.0,
        clearance_mil: float = 6.0,
        allow_vias: bool = True,
        via_cost: float = 28.0,
        turn_cost: float = 1.5,
        extra_tracks: list[tuple[int, LineString, float, str]] | None = None,
        extra_vias: list[tuple[Point, float, str]] | None = None,
        congestion_cost: np.ndarray | None = None,
        max_expansions: int = 35000,
    ) -> Row:
        """在真实焊盘多边形掩码上执行双层 8 方向带过孔 A* 内存试算。"""
        pa = self.pad_by_key.get(start_key)
        pb = self.pad_by_key.get(end_key)
        if start_key in self.ambiguous_keys or end_key in self.ambiguous_keys:
            return dict(routed=False, reason="GEOMETRY_MISSING", detail="脚号无法唯一定位焊盘")
        if not pa or not pb:
            return dict(routed=False, reason="缺少起止焊盘")
        if not pa["net"] or pa["net"] != pb["net"] or start_key == end_key:
            return dict(routed=False, reason="终点与起点必须为同一非空网络的不同焊盘")
        if (
            not math.isfinite(width_mil)
            or width_mil <= 0
            or not math.isfinite(clearance_mil)
            or clearance_mil < 0
        ):
            raise ValueError("试算线宽应为正数，净距应为非负数")
        net = pa["net"]
        trk_block, via_block = self._build_masks(
            net, width_mil, clearance_mil, extra_tracks=extra_tracks, extra_vias=extra_vias
        )

        # 同网铜在构造掩码时已放行。禁止为端点或扇出强行擦除异网、板边和禁区。
        sx, sy = self._to_grid(pa["x"], pa["y"])
        ex, ey = self._to_grid(pb["x"], pb["y"])

        # 搜索窗限制（加速且避免绕飞全板）
        pad_w = max(24, int(round(350.0 / self.res)))
        min_x = max(0, min(sx, ex) - pad_w)
        max_x = min(self.nx - 1, max(sx, ex) + pad_w)
        min_y = max(0, min(sy, ey) - pad_w)
        max_y = min(self.ny - 1, max(sy, ey) + pad_w)

        def octile(ax: int, ay: int, bx: int, by: int) -> float:
            dx, dy = abs(ax - bx), abs(ay - by)
            return max(dx, dy) + 0.41421356 * min(dx, dy)

        dirs = (
            (1, 0, 1.0),
            (-1, 0, 1.0),
            (0, 1, 1.0),
            (0, -1, 1.0),
            (1, 1, 1.41421356),
            (1, -1, 1.41421356),
            (-1, 1, 1.41421356),
            (-1, -1, 1.41421356),
        )

        # 状态: (layer, gx, gy)
        pq: list[tuple[float, float, int, int, int, int]] = []
        best_g: dict[tuple[int, int, int], float] = {}
        parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
        for lay in pa["layers"]:
            if trk_block[lay, sx, sy]:
                continue
            st = (lay, sx, sy)
            best_g[st] = 0.0
            parent[st] = None
            heapq.heappush(pq, (octile(sx, sy, ex, ey), 0.0, lay, sx, sy, -1))

        end_layers = set(pb["layers"])
        found: tuple[int, int, int] | None = None
        expanded = 0

        while pq and expanded < max_expansions:
            _f, gcost, lay, gx, gy, d_prev = heapq.heappop(pq)
            st = (lay, gx, gy)
            if gcost > best_g.get(st, math.inf) + 1e-6:
                continue
            if gx == ex and gy == ey and lay in end_layers:
                found = st
                break
            expanded += 1
            for d_idx, (dx, dy, step_cost) in enumerate(dirs):
                nx, ny = gx + dx, gy + dy
                if nx < min_x or nx > max_x or ny < min_y or ny > max_y:
                    continue
                if trk_block[lay, nx, ny]:
                    continue
                # 对角步防穿角
                if (
                    dx != 0
                    and dy != 0
                    and trk_block[lay, gx + dx, gy]
                    and trk_block[lay, gx, gy + dy]
                ):
                    continue
                extra_c = (
                    float(congestion_cost[lay, nx, ny]) if congestion_cost is not None else 0.0
                )
                t_pen = turn_cost if (d_prev != -1 and d_prev != d_idx) else 0.0
                ng = gcost + step_cost + t_pen + extra_c
                nst = (lay, nx, ny)
                if ng < best_g.get(nst, math.inf) - 1e-6:
                    best_g[nst] = ng
                    parent[nst] = st
                    heapq.heappush(pq, (ng + octile(nx, ny, ex, ey), ng, lay, nx, ny, d_idx))
            if allow_vias and not via_block[gx, gy]:
                other_lay = 1 - lay
                if not trk_block[other_lay, gx, gy]:
                    ng = gcost + via_cost
                    nst = (other_lay, gx, gy)
                    if ng < best_g.get(nst, math.inf) - 1e-6:
                        best_g[nst] = ng
                        parent[nst] = st
                        heapq.heappush(pq, (ng + octile(gx, gy, ex, ey), ng, other_lay, gx, gy, -1))

        if found is None:
            return dict(
                routed=False,
                net=net,
                start=f"{start_key[0]}.{start_key[1]}",
                end=f"{end_key[0]}.{end_key[1]}",
                expanded=expanded,
                reason="BUDGET_EXCEEDED"
                if expanded >= max_expansions
                else "WINDOW_OR_OBSTACLE_BLOCKED",
            )

        # 回溯并按层切分折线 + 统计过孔
        chain: list[tuple[int, int, int]] = []
        cur: tuple[int, int, int] | None = found
        while cur is not None:
            chain.append(cur)
            cur = parent.get(cur)
        chain.reverse()

        segments: list[tuple[int, LineString, float, str]] = []
        vias: list[tuple[Point, float, str]] = []
        total_len_mil = 0.0
        run_pts: list[tuple[float, float]] = [self._to_world(chain[0][1], chain[0][2])]
        run_lay = chain[0][0]
        for prev_st, cur_st in zip(chain, chain[1:], strict=False):
            if cur_st[0] != prev_st[0]:
                if len(run_pts) >= 2:
                    ls = LineString(run_pts)
                    total_len_mil += ls.length
                    segments.append((run_lay, ls, width_mil, net))
                vx, vy = self._to_world(cur_st[1], cur_st[2])
                vias.append((Point(vx, vy), self.via_od, net))
                run_lay = cur_st[0]
                run_pts = [(vx, vy)]
            else:
                run_pts.append(self._to_world(cur_st[1], cur_st[2]))
        if len(run_pts) >= 2:
            ls = LineString(run_pts)
            total_len_mil += ls.length
            segments.append((run_lay, ls, width_mil, net))

        # 再以连续几何复核网格路径，避免离散步长越过窄障碍，或四舍五入到焊盘外。
        failure = dict(routed=False, net=net, start=".".join(start_key), end=".".join(end_key))
        for endpoint, x, y in ((pa, sx, sy), (pb, ex, ey)):
            if not endpoint["poly"].covers(Point(*self._to_world(x, y))):
                return dict(failure, reason="NO_ACCESS_SAMPLE", blocker=endpoint["des"])
        for layer, trace, radius in self._copper(segments, vias):
            if (
                not self.outline.covers(trace)
                or trace.distance(self.outline.boundary) < self.edge + radius - 1e-6
            ):
                return dict(failure, reason="EDGE_CLEARANCE")
            for region, layers in self.keepout_polys:
                if layer in layers and trace.distance(region) < clearance_mil + radius - 1e-6:
                    return dict(failure, reason="RESERVED_REGION")
            for obstacle in self.pads:
                if layer in obstacle["layers"] and obstacle["net"] != net:
                    if trace.distance(obstacle["poly"]) < clearance_mil + radius - 1e-6:
                        return dict(failure, reason="PAD_CLEARANCE", blocker=obstacle["key"])
            for lay, shape, r in self._copper(extra_tracks or [], extra_vias or [], exclude=net):
                if layer == lay and trace.distance(shape) < clearance_mil + radius + r - 1e-6:
                    return dict(failure, reason="TRACK_CLEARANCE")

        straight_mil = max(1.0, math.hypot(pa["x"] - pb["x"], pa["y"] - pb["y"]))
        return dict(
            routed=True,
            net=net,
            start=f"{start_key[0]}.{start_key[1]}",
            end=f"{end_key[0]}.{end_key[1]}",
            length_mm=round(total_len_mil * MIL_MM, 3),
            straight_mm=round(straight_mil * MIL_MM, 3),
            detour_ratio=round(total_len_mil / straight_mil, 3),
            via_count=len(vias),
            expanded=expanded,
            cells=chain,
            segments=segments,
            vias=vias,
        )

    @staticmethod
    def _copper(
        segments: list[tuple[int, LineString, float, str]],
        vias: list[tuple[Point, float, str]],
        *,
        exclude: str | None = None,
    ) -> list[tuple[int, Any, float]]:
        return [
            (layer, line, width / 2) for layer, line, width, net in segments if net != exclude
        ] + [(layer, pt, dia / 2) for pt, dia, net in vias if net != exclude for layer in (0, 1)]

    def _ordered(self, pairs: list[Row], order: list[int]) -> list[Row]:
        """保留早先路径的真实线宽，新旧净距取较大者，返回顺序始终对齐输入。"""
        routes: list[Row] = [{} for _ in pairs]
        for idx in order:
            req = pairs[idx]
            gap = float(req.get("clearance_mil", 6.0))
            tracks: list[tuple[int, LineString, float, str]] = []
            vias: list[tuple[Point, float, str]] = []
            for prev, spec in zip(routes, pairs, strict=True):
                extra = 2 * max(0.0, float(spec.get("clearance_mil", 6.0)) - gap)
                tracks.extend(
                    (lay, line, w + extra, n) for lay, line, w, n in prev.get("segments", [])
                )
                vias.extend((pt, w + extra, n) for pt, w, n in prev.get("vias", []))
            routes[idx] = self.route_pair(
                tuple(req["start"]),
                tuple(req["end"]),
                width_mil=float(req.get("width_mil", 10.0)),
                clearance_mil=gap,
                allow_vias=bool(req.get("allow_vias", True)),
                extra_tracks=tracks,
                extra_vias=vias,
            )
        return routes

    def _joint_clear(self, routes: list[Row | None], pairs: list[Row]) -> bool:
        if not all(r and r.get("routed") for r in routes):
            return False
        occupied: list[tuple[int, Any, float, str, float]] = []
        for route, spec in zip(routes, pairs, strict=True):
            assert route is not None
            gap = float(spec.get("clearance_mil", 6.0))
            for layer, trace, radius in self._copper(route["segments"], route["vias"]):
                for lay, other, r, net, other_gap in occupied:
                    if (
                        layer == lay
                        and net != route["net"]
                        and trace.distance(other) < radius + r + max(gap, other_gap) - 1e-6
                    ):
                        return False
                occupied.append((layer, trace, radius, route["net"], gap))
        return True

    def negotiated_congestion_trial(
        self,
        pairs: list[Row],
        *,
        max_rounds: int = 8,
        pres0: float = 0.6,
        pres_mult: float = 1.6,
        hist_add: float = 0.4,
    ) -> Row:
        """移植 trouting Negotiated Congestion 协商拥堵算法做多网联合通道竞争试算（纯内存）。

        pairs 每项：{start: (des, pin), end: (des, pin), width_mil?: 10, clearance_mil?: 6}
        返回各网是否联合无冲突布通、迭代轮数、过孔/总长与拥堵冲突热点坐标。
        """
        if not pairs:
            return dict(status="EMPTY", converged=False, total_pairs=0, routed_pairs=0)
        for req in pairs:
            if req.get("net") and req["net"] != self.pad_by_key.get(tuple(req["start"]), {}).get(
                "net"
            ):
                raise ValueError("试算声明网络与实际焊盘不符")
        order_trials: list[Row] = []
        complete: list[list[Row]] = []
        indices = list(range(len(pairs)))
        for name, order in (("正序", indices), ("逆序", indices[::-1])):
            attempt = self._ordered(pairs, order)
            bad = [r for r in attempt if not r["routed"]]
            order_trials.append(dict(order=name, placed=len(pairs) - len(bad), failed=bad))
            if not bad:
                complete.append(attempt)

        hist = np.zeros((2, self.nx, self.ny), dtype=np.float32)
        occ = np.zeros((2, self.nx, self.ny), dtype=np.int16)
        routes: list[Row | None] = [None] * len(pairs)
        cell_sets: list[set[tuple[int, int, int]]] = [set() for _ in pairs]
        pres = pres0
        converged = False
        rounds_run = 0

        if complete:
            selected = min(complete, key=lambda rs: sum(r["length_mm"] for r in rs))
            routes = list(selected)
            converged = self._joint_clear(routes, pairs)
        for r_idx in range(1, (0 if converged else max_rounds) + 1):
            rounds_run = r_idx
            for i, req in enumerate(pairs):
                # 仅首轮或当前仍处于冲突中的网络重新寻路
                prev_rt = routes[i]
                if r_idx > 1 and prev_rt is not None and prev_rt.get("routed"):
                    if not any(occ[lay, gx, gy] > 1 for lay, gx, gy in cell_sets[i]):
                        continue
                # 先撤出本网旧占用
                for lay, gx, gy in cell_sets[i]:
                    occ[lay, gx, gy] = max(0, occ[lay, gx, gy] - 1)
                cost_grid = hist + pres * np.maximum(0, occ).astype(np.float32)
                res = self.route_pair(
                    tuple(req["start"]),
                    tuple(req["end"]),
                    width_mil=float(req.get("width_mil", 10.0)),
                    clearance_mil=float(req.get("clearance_mil", 6.0)),
                    allow_vias=bool(req.get("allow_vias", True)),
                    congestion_cost=cost_grid,
                )
                routes[i] = res
                cset: set[tuple[int, int, int]] = set()
                if res.get("routed"):
                    routed_cells = res.get("cells") or []
                    for lay, gx, gy in routed_cells:
                        cset.add((lay, gx, gy))
                        # 膨胀 1 格近似线间距竞争区
                        for dx in (-1, 0, 1):
                            for dy in (-1, 0, 1):
                                nx, ny = gx + dx, gy + dy
                                if 0 <= nx < self.nx and 0 <= ny < self.ny:
                                    cset.add((lay, nx, ny))
                    for lay, gx, gy in cset:
                        occ[lay, gx, gy] += 1
                cell_sets[i] = cset

            # 检查重叠冲突并累积历史拥堵罚分
            conflict_mask = occ > 1
            if self._joint_clear(routes, pairs):
                converged = True
                break
            hist[conflict_mask] += hist_add
            pres = min(500.0, pres * pres_mult)

        # 提取残余冲突热点（反推 AI 调整器件位置）
        hotspots: list[Row] = []
        if not converged:
            ys = np.argwhere(occ > 1)
            for lay, gx, gy in ys[:15]:
                wx, wy = self._to_world(int(gx), int(gy))
                hotspots.append(
                    dict(layer=int(lay), x_mm=round(wx * MIL_MM, 2), y_mm=round(wy * MIL_MM, 2))
                )

        summary_routes = [
            {k: v for k, v in (rt or {}).items() if k not in ("cells", "segments", "vias")}
            for rt in routes
        ]
        routed_count = sum(1 for rt in routes if rt and rt.get("routed"))
        return dict(
            status="JOINT_CLEAR"
            if converged
            else ("CONGESTED" if routed_count == len(pairs) else "PARTIAL"),
            converged=converged,
            rounds=rounds_run,
            total_pairs=len(pairs),
            routed_pairs=routed_count,
            total_length_mm=round(
                sum(float(rt.get("length_mm", 0.0)) for rt in routes if rt and rt.get("routed")), 3
            ),
            total_vias=sum(int(rt.get("via_count", 0)) for rt in routes if rt and rt.get("routed")),
            congestion_hotspots=hotspots,
            order_trials=order_trials,
            order_sensitive=None
            if any(
                f.get("reason") in ("NO_ACCESS_SAMPLE", "BUDGET_EXCEEDED", "GEOMETRY_MISSING")
                for o in order_trials
                for f in o["failed"]
            )
            else order_trials[0]["failed"] != order_trials[1]["failed"],
            method="顺序占用与线间距复核" if complete else "协商拥堵与线间距复核",
            routes=summary_routes,
            note="试算，未布线（Negotiated Congestion 内存多网联合评估）",
        )

    def compare_route_orders(self, pairs: list[Row], *, max_perms: int = 24) -> Row:
        """移植 lceda-pcb-automation `route_order.py`：在纯内存中比较不同顺序串行布线结果。"""
        n = len(pairs)
        if n == 0:
            return dict(status="EMPTY", best_order=[])
        perms = list(itertools.islice(itertools.permutations(range(n)), max_perms))
        best: Row | None = None
        for perm in perms:
            trial = self._ordered(pairs, list(perm))
            routed = sum(1 for r in trial if r["routed"])
            tot_len = sum(float(r.get("length_mm", 0.0)) for r in trial)
            tot_vias = sum(int(r.get("via_count", 0)) for r in trial)
            score = (-routed, tot_len + 1.5 * tot_vias)
            if best is None or score < best["_score"]:
                best = dict(
                    _score=score,
                    order=[list(pairs[i]["start"]) + list(pairs[i]["end"]) for i in perm],
                    routed=routed,
                    total=n,
                    total_length_mm=round(tot_len, 3),
                    total_vias=tot_vias,
                )
        assert best is not None
        best.pop("_score", None)
        best["status"] = "ALL_ROUTED" if best["routed"] == n else "PARTIAL"
        best["note"] = "试算，未布线（多顺序排列内存试算）"
        return best


def place_and_escape_search(
    board: Row,
    current_poses: dict[str, tuple[float, float, float]],
    target_des: str,
    anchor_pad_key: tuple[str, str],
    *,
    radius_mm: float = 10.0,
    step_mm: float = 0.8,
    rotations: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0),
    min_clearance_mil: float = 14.0,
    board_margin_mil: float = 12.0,
    reserved_zones: list[Row] | None = None,
    verify_escape: bool = True,
    top_k: int = 5,
) -> list[Row]:
    """移植 lceda-pcb-automation `place_route.py`：以目标焊盘为圆心由近到远搜索无碰撞且可出线的合法位姿。

    完全通用，不依赖特定型号或坐标。返回 Top-K 最紧凑且通过真实焊盘出线试算的候选位姿。
    """
    comps = {str(c["des"]): c for c in (board.get("components") or []) if c.get("des")}
    if target_des not in comps or anchor_pad_key[0] not in comps:
        return []
    target_comp = comps[target_des]
    anchor_comp = comps[anchor_pad_key[0]]
    anchor_pad = next(
        (p for p in (anchor_comp.get("pads") or []) if str(p.get("num")) == str(anchor_pad_key[1])),
        None,
    )
    if not anchor_pad:
        return []
    ax, ay, aang = current_poses[anchor_pad_key[0]]
    abox = geo.pad_world_bbox(anchor_pad, ax, ay, aang)
    acx, acy = (abox[0] + abox[2]) / 2.0, (abox[1] + abox[3]) / 2.0
    target_net = str(anchor_pad.get("net") or "").strip()

    # 匹配目标器件上属于同一网络的焊盘
    matching_pads = [
        p for p in (target_comp.get("pads") or []) if str(p.get("net") or "").strip() == target_net
    ]
    if not matching_pads:
        matching_pads = list(target_comp.get("pads") or [])[:1]

    outline = _outline_polygon(board).buffer(-board_margin_mil)
    other_bodies = [
        _comp_body_polygon(c, current_poses[d]).buffer(min_clearance_mil / 2.0)
        for d, c in comps.items()
        if d != target_des
    ]
    for z in reserved_zones or []:
        if {"x_min_mm", "y_min_mm", "x_max_mm", "y_max_mm"} <= set(z.keys()):
            other_bodies.append(
                Polygon(
                    [
                        (float(z["x_min_mm"]) / MIL_MM, float(z["y_min_mm"]) / MIL_MM),
                        (float(z["x_max_mm"]) / MIL_MM, float(z["y_min_mm"]) / MIL_MM),
                        (float(z["x_max_mm"]) / MIL_MM, float(z["y_max_mm"]) / MIL_MM),
                        (float(z["x_min_mm"]) / MIL_MM, float(z["y_max_mm"]) / MIL_MM),
                    ]
                )
            )
    blocked_union = unary_union(other_bodies) if other_bodies else None

    step_mil = step_mm / MIL_MM
    r_mil = radius_mm / MIL_MM
    n_steps = int(math.ceil(r_mil / step_mil))
    offsets: list[tuple[float, float]] = []
    for ix in range(-n_steps, n_steps + 1):
        for iy in range(-n_steps, n_steps + 1):
            dx, dy = ix * step_mil, iy * step_mil
            if dx * dx + dy * dy <= r_mil * r_mil:
                offsets.append((dx, dy))
    offsets.sort(key=lambda o: o[0] * o[0] + o[1] * o[1])

    geometric_cands: list[Row] = []
    for dx, dy in offsets:
        cx, cy = acx + dx, acy + dy
        for rot in rotations:
            body = _comp_body_polygon(target_comp, (cx, cy, rot))
            if not outline.contains(body):
                continue
            if blocked_union is not None and body.buffer(min_clearance_mil / 2.0).intersects(
                blocked_union
            ):
                continue
            # 计算目标焊盘到锚点焊盘的真实中心距与边沿距
            best_pad_mm = math.inf
            best_pad_num = str(matching_pads[0].get("num"))
            for mp in matching_pads:
                mbox = geo.pad_world_bbox(mp, cx, cy, rot)
                mcx, mcy = (mbox[0] + mbox[2]) / 2.0, (mbox[1] + mbox[3]) / 2.0
                dmm = math.dist((acx, acy), (mcx, mcy)) * MIL_MM
                if dmm < best_pad_mm:
                    best_pad_mm = dmm
                    best_pad_num = str(mp.get("num"))
            # 如果还有 GND 脚，附加到同一锚点芯片 GND 脚的距离以优先选择回路最小朝向
            gnd_bonus_mm = 0.0
            for tp in target_comp.get("pads") or []:
                tnet = str(tp.get("net") or "").strip().upper()
                if tnet in ("GND", "AGND", "DGND", "PGND", "VSS"):
                    tbox = geo.pad_world_bbox(tp, cx, cy, rot)
                    tcx, tcy = (tbox[0] + tbox[2]) / 2.0, (tbox[1] + tbox[3]) / 2.0
                    agnds = [
                        p
                        for p in (anchor_comp.get("pads") or [])
                        if str(p.get("net") or "").strip().upper() == tnet
                    ]
                    if agnds:
                        gd = min(
                            math.dist(
                                (tcx, tcy),
                                (
                                    (
                                        geo.pad_world_bbox(gp, ax, ay, aang)[0]
                                        + geo.pad_world_bbox(gp, ax, ay, aang)[2]
                                    )
                                    / 2.0,
                                    (
                                        geo.pad_world_bbox(gp, ax, ay, aang)[1]
                                        + geo.pad_world_bbox(gp, ax, ay, aang)[3]
                                    )
                                    / 2.0,
                                ),
                            )
                            * MIL_MM
                            for gp in agnds
                        )
                        gnd_bonus_mm = gd * 0.4
            geometric_cands.append(
                dict(
                    x_mil=round(cx, 2),
                    y_mil=round(cy, 2),
                    angle_deg=float(rot),
                    x_mm=round(cx * MIL_MM, 3),
                    y_mm=round(cy * MIL_MM, 3),
                    pad_center_mm=round(best_pad_mm, 3),
                    score_mm=round(best_pad_mm + gnd_bonus_mm, 3),
                    matched_pad=f"{target_des}.{best_pad_num}",
                )
            )
            if len(geometric_cands) >= top_k * 6:
                break
        if len(geometric_cands) >= top_k * 6:
            break

    geometric_cands.sort(key=lambda c: c["score_mm"])
    if not verify_escape or not geometric_cands:
        return geometric_cands[:top_k]

    verified: list[Row] = []
    for cand in geometric_cands[: max(top_k, 4)]:
        trial_poses = dict(current_poses)
        trial_poses[target_des] = (cand["x_mil"], cand["y_mil"], cand["angle_deg"])
        router = RealBoardTrialRouter(
            board, trial_poses, res_mil=8.0, reserved_zones=reserved_zones
        )
        mp_pin = cand["matched_pad"].split(".", 1)[1]
        rt = router.route_pair(
            anchor_pad_key,
            (target_des, mp_pin),
            width_mil=10.0,
            clearance_mil=6.0,
            allow_vias=False,
            max_expansions=4000,
        )
        cand_out = dict(
            cand,
            same_layer_escape=bool(rt.get("routed")),
            escape_length_mm=rt.get("length_mm"),
        )
        if rt.get("routed"):
            verified.append(cand_out)
        if len(verified) >= top_k:
            break
    return verified if verified else geometric_cands[:top_k]
