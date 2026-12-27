# SPDX-License-Identifier: 0BSD
# 此许可仅适用于本文件中的独立试布器。宿主、依赖和其他布线器各自保留原许可。
#
# Permission to use, copy, modify, and/or distribute this software for any
# purpose with or without fee is hereby granted.
#
# THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
# WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
# MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
# ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
# WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
# ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
# OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

"""晨曦 Grid。可独立修改的双层与四层正交试布示例，依赖 Python 3.11+、NumPy 和 Shapely 2.1+。

在工作目录中读取 request.json，写出 result.json。几何和规则均用 mm。
先约束板边和障碍，再用加权 A* 逐支接入同网树。优先重试失败网，不保证最短或全通。
"""

from __future__ import annotations

import heapq
import json
import math
import time
from collections import defaultdict
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray
from shapely import intersects_xy, union_all  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

Row = dict[str, Any]
Node = tuple[int, int, int]
Mask = NDArray[np.bool_]
LAYERS = ("Top", "Bottom")
# 调整以下代价只影响寻路顺序，不改变板级规则。
VIA_COST_MM = 2.4
TURN_COST_MM = 0.25
MAX_NODES = 180_000


class Grid:
    def __init__(self, board: Row, budget: Row):
        self.four = board["layers"] == ["Top", "Inner1", "Inner2", "Bottom"]
        self.layers = LAYERS + (("Inner1", "Inner2") if self.four else ())
        if sorted(board["layers"]) != sorted(self.layers) or any(
            board.get(k) for k in ("tracks", "vias", "copper_shapes", "pours", "zones")
        ):
            raise ValueError("仅支持无既有铜的双层或四层裸板，铺铜由宿主计算")
        self.power = set(board.get("power_nets", []))
        if self.four and ("GND" not in board["nets"] or "GND" in self.power or not self.power):
            raise ValueError("四层需要明确 GND 参考和独立电源网")
        self.end = time.monotonic() + budget["seconds"]
        self.pitch = budget["grid_mil"] * 0.0254
        if self.pitch <= 0:
            raise ValueError("网格间距应为正数")
        self.board = board
        self.rules = board["rules"]
        self.outline = union_all([Polygon(r) for r in board["outline"]])
        for ring in board.get("outline_holes", []):
            self.outline = self.outline.difference(Polygon(ring))
        left, bottom, right, top = self.outline.bounds
        nx = math.floor((right - left) / self.pitch) + 1
        ny = math.floor((top - bottom) / self.pitch) + 1
        if nx * ny > 4_000_000:
            raise ValueError("网格超出预算")
        self.x = left + np.arange(nx) * self.pitch
        self.y = bottom + np.arange(ny) * self.pitch
        self.shape = (ny, nx)
        self.pads: list[tuple[Row, int, Any]] = []
        for pad in board["pads"]:
            for layer, rings in pad["shapes"].items():
                self.pads.append(
                    (pad, self.layers.index(layer), union_all([Polygon(r) for r in rings]))
                )
        self.keepouts: list[tuple[Row, Any]] = []
        self.borders: dict[float, Mask] = {}
        self.stamps: dict[tuple[Any, float], tuple[slice, slice, Mask]] = {}
        self.stamp_bytes = 0
        self.reservations: list[tuple[str, int, slice, slice]] = []
        for pad, side, shape in self.pads:
            if pad.get("drill_r") or not pad.get("net") or side >= 2:
                continue
            a, b, c, d = shape.bounds
            w, h = c - a, d - b
            if max(w, h) < 1.4 * min(w, h) or min(w, h) > 0.65:
                continue
            # 细脚两端是有限的扇出通道。对其他网络设软代价，仍按优先级逐网执行。
            dx, dy = (1.1, 0.16) if w > h else (0.16, 1.1)
            xs = slice(*self.x.searchsorted([a - dx, c + dx]))
            ys = slice(*self.y.searchsorted([b - dy, d + dy]))
            self.reservations.append((pad["net"], side, ys, xs))
        self.cost = np.zeros((2, *self.shape), dtype=bool)
        self.in_use: set[str] = set()
        for region in board.get("keepouts", []):
            if (
                any(type(region.get(k)) is not bool for k in ("tracks", "vias", "pours"))
                or not region.get("layers")
                or not set(region["layers"]) <= set(self.layers)
                or not region.get("polys")
            ):
                raise ValueError("禁入区缺少层、轮廓或禁入对象")
            for ring in region["polys"]:
                shape = Polygon(ring)
                if not shape.is_valid or shape.is_empty:
                    raise ValueError("禁入区形状无效")
                self.keepouts.append((region, shape))

    def check_time(self) -> None:
        if time.monotonic() >= self.end:
            raise TimeoutError

    def xy(self, node: Node) -> list[float]:
        return [float(self.x[node[0]]), float(self.y[node[1]])]

    def guard(self, radius: float, *, line: bool = False) -> float:
        # 圆弧缓冲按外切多边形修正。相邻节点跨越细障碍时，考虑半格长的最坏投影。
        reach = math.hypot(radius, self.pitch / 2) if line else radius
        return (reach + 1e-6) / math.cos(math.pi / 32)

    def block(self, mask: Mask, geometry: Any, margin: float) -> None:
        self.check_time()
        # 重试和同线宽的网络复用相同障碍的局部掩码，绝不复用整板已走线状态。
        key = (geometry, margin)
        if key in self.stamps:
            ys, xs, stamp = self.stamps[key]
            mask[ys, xs] |= stamp
            return
        shape = geometry.buffer(margin, quad_segs=8)
        a, b, c, d = shape.bounds
        i, j = self.x.searchsorted([a, c])
        y0, y1 = self.y.searchsorted([b, d])
        ys, xs = slice(y0, y1 + 1), slice(i, j + 1)
        stamp = intersects_xy(shape, self.x[xs], self.y[ys, None])
        mask[ys, xs] |= stamp
        if len(self.stamps) < 40000 and self.stamp_bytes + stamp.nbytes <= 32_000_000:
            self.stamps[key] = (ys, xs, stamp)
            self.stamp_bytes += stamp.nbytes

    def obstacles(self, net: str, paths: Row) -> tuple[Mask, Mask]:
        rule = self.board["nets"][net]
        r, via, drill = rule["width"] / 2, rule["via_d"] / 2, rule["via_drill"] / 2
        edge = self.rules["edge_clearance"]
        hole_gap, drill_gap = self.rules["hole_clearance"], self.rules["hole_to_hole"]

        def border(distance: float) -> Mask:
            if distance in self.borders:
                return self.borders[distance]
            inner = self.outline.buffer(-distance, quad_segs=8)
            result = ~np.asarray(intersects_xy(inner, self.x, self.y[:, None]), dtype=bool)
            if len(self.borders) < 10:
                self.borders[distance] = result
            return result

        blocked = np.stack([border(self.guard(edge + r, line=True))] * len(self.layers))
        no_via = border(self.guard(edge + via)).copy()

        def copper(shape: Any, owner: str, layer: int, radius: float, gap: float = 0) -> None:
            other = self.board["nets"].get(owner, {})
            gap = max(
                gap, other.get("clearance", 0), rule["clearance"], self.rules["min_clearance"]
            )
            self.block(blocked[layer], shape, self.guard(radius + gap + r, line=True))
            self.block(no_via, shape, self.guard(radius + max(via + gap, drill + hole_gap)))

        def hole(
            at: list[float], radius: float, own: bool, gap: float = 0, slot: Any = None
        ) -> None:
            shape = Polygon(slot) if slot else Point(at)
            if slot:
                radius = 0
            gap = max(gap, hole_gap)
            margin = drill + drill_gap
            if not own:
                margin = max(margin, via + gap)
                for side in blocked:
                    self.block(side, shape, self.guard(radius + gap + r, line=True))
            self.block(no_via, shape, self.guard(radius + margin))

        for pad, side, shape in self.pads:
            if pad["net"] != net:
                copper(shape, pad["net"], side, 0, pad.get("clearance", 0))
            else:
                # 同网也禁止过孔接触焊盘，包括未显式开启盘中孔保护的请求。
                self.block(no_via, shape, self.guard(via))
        for p in self.board["pads"]:
            if p.get("drill_r"):
                hole(p["at"], p["drill_r"], p["net"] == net, slot=p.get("drill_shape"))
        for h in self.board.get("holes", []):
            hole(h["at"], h["r"], False, h.get("clearance", 0))
        for region, shape in self.keepouts:
            gap = region.get("clearance", 0)
            if gap:
                gap = max(gap, rule["clearance"], self.rules["min_clearance"])
            if region["tracks"]:
                for layer in region["layers"]:
                    self.block(
                        blocked[self.layers.index(layer)], shape, self.guard(r + gap, line=True)
                    )
            if region["vias"]:
                self.block(
                    no_via, shape, self.guard(max(via + gap, drill + hole_gap if gap else 0))
                )
        for track in paths["tracks"]:
            if track["net"] == net:
                continue
            segment = LineString([track["a"], track["b"]])
            copper(segment, track["net"], self.layers.index(track["layer"]), track["w"] / 2)
        for v in paths["vias"]:
            if v["net"] == net:
                hole(v["at"], v["drill"] / 2, True)
                continue
            for side in range(len(self.layers)):
                copper(Point(v["at"]), v["net"], side, v["d"] / 2)
            hole(v["at"], v["drill"] / 2, False)
        return blocked, no_via

    def terminal(self, pad: Row, blocked: Mask) -> list[Node]:
        # 优先从焊盘中心出线。细脚中心被挡时检查两端铜形，保留真实接触面积。
        result = []
        for p, layer, shape in self.pads:
            if p is not pad:
                continue
            x = round((pad["at"][0] - self.x[0]) / self.pitch)
            y = round((pad["at"][1] - self.y[0]) / self.pitch)
            if (
                0 <= x < len(self.x)
                and 0 <= y < len(self.y)
                and not blocked[layer, y, x]
                and intersects_xy(shape, self.x[x], self.y[y])
            ):
                result.append((x, y, layer))
            elif not pad.get("drill_r"):
                xa, ya, xb, yb = shape.bounds
                margin = self.board["nets"][pad["net"]]["width"] / 2
                xs = np.where((self.x >= xa - margin) & (self.x <= xb + margin))[0]
                ys = np.where((self.y >= ya - margin) & (self.y <= yb + margin))[0]
                choices = []
                for j in ys.tolist():
                    for i in xs.tolist():
                        if blocked[layer, j, i]:
                            continue
                        pt = Point(self.x[i], self.y[j])
                        depth = margin - pt.distance(shape)
                        # 端帽与焊盘要有明确铜搭接。纯相切和极窄尖角不作为端点。
                        if depth < min(margin * 0.4, 0.065):
                            continue
                        choices.append(((i - x) ** 2 + (j - y) ** 2, i, j, layer))
                if choices:
                    _, u, v, z = min(choices)
                    result.append((u, v, z))
        # 两面必须有镀孔才能当作同一端点使用。
        return result if pad.get("drill_r") else result[:1]

    def find(
        self,
        starts: list[Node],
        tree: set[Node],
        target: Node,
        blocked: Mask,
        no_via: Mask,
    ) -> list[Node]:
        """从新焊盘搜索，碰到已走过的同网支路即可结束。"""
        queue = [(0.0, 0.0, n) for n in starts]
        heapq.heapify(queue)
        costs = dict.fromkeys(starts, 0.0)
        previous: dict[Node, Node] = {}
        tx, ty, _ = target
        height, width = self.shape
        # 反向先探一小圈，目标焊盘已被围死时避免搜遍整板。
        if len(tree) <= 4:
            wave = list(tree)
            seen = set(wave)
            for i, j, z in wave:
                if len(wave) > 200 or (i, j, z) in starts or z < 2 and not no_via[j, i]:
                    break
                for u, v in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
                    if (
                        0 <= u < width
                        and 0 <= v < height
                        and (u, v, z) not in seen
                        and not blocked[z, v, u]
                    ):
                        seen.add((u, v, z))
                        wave.append((u, v, z))
            else:
                return []
        # 单一电源层可能绕行大半个板框，不能按外层双面搜索的局部上限截断。
        # 搜索仍受整案时限及总节点上限约束。
        ceiling = min(width * height + 1, 500_000) if starts[0][2] >= 2 else MAX_NODES
        while queue and len(costs) < ceiling:
            _, g, node = heapq.heappop(queue)
            if g != costs[node]:
                continue
            if node in tree:
                path = [node]
                while path[-1] in previous:
                    path.append(previous[path[-1]])
                return path
            self.check_time()
            x, y, layer = node
            prev = previous.get(node, node)
            for dx, dy, switch in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1)):
                if layer >= 2 and switch:
                    continue
                a, b, side = x + dx, y + dy, layer ^ switch
                if not (0 <= a < width and 0 <= b < height) or blocked[side, b, a]:
                    continue
                if switch and no_via[y, x]:
                    continue
                step = VIA_COST_MM / self.pitch if switch else 1.0
                if side < 2 and self.cost[side, b, a]:
                    step += 2.8 if not switch else 1.8 / self.pitch
                if (dx and prev[1] != y) or (dy and prev[0] != x):
                    step += TURN_COST_MM / self.pitch
                nxt = (a, b, side)
                if g + step < costs.get(nxt, math.inf):
                    costs[nxt] = g + step
                    previous[nxt] = node
                    distance = abs(tx - a) + abs(ty - b)
                    heapq.heappush(queue, (g + step + 1.2 * distance, g + step, nxt))
        return []

    def add_branch(self, path: list[Node], net: str, paths: Row, no_via: Mask) -> bool:
        rule = self.board["nets"][net]
        centers = [self.xy(a) for a, b in pairwise(path) if a[2] != b[2]]
        gap = self.rules["hole_to_hole"] + rule["via_drill"]
        for i, center in enumerate(centers):
            if any(math.dist(center, other) < gap for other in centers[:i]):
                # 两次连续换层可能彼此撞孔。封住冲突点，重新搜索这一支。
                self.block(no_via, Point(center), self.pitch / 2)
                return False
        for center in centers:
            self.block(no_via, Point(center), self.guard(gap))
            paths["vias"].append(dict(at=center, d=rule["via_d"], drill=rule["via_drill"], net=net))
        # 合并连续同向的小格，换层处分开，结果保留每段线的真实线宽和网络。
        start = path[0]
        for i, (a, b) in enumerate(pairwise(path), 1):
            if a[2] == b[2]:
                if i + 1 < len(path):
                    c = path[i + 1]
                    if c[2] == b[2] and (a[0] == c[0] or a[1] == c[1]):
                        continue
                paths["tracks"].append(
                    dict(
                        a=self.xy(start),
                        b=self.xy(b),
                        layer=self.layers[a[2]],
                        w=rule["width"],
                        net=net,
                    )
                )
            start = b
        return True

    def escape(
        self, net: str, pins: list[Node], paths: Row, blocked: Mask, no_via: Mask
    ) -> list[Node]:
        """通孔直接使用相应内层，贴片只在表层短引出到避开焊盘的贯穿孔。"""
        target = self.layers.index("Inner1" if net == "GND" else "Inner2")
        if len(pins) != 1:
            return [n for n in pins if n[2] == target]
        x, y, z = pins[0]
        if z >= 2:
            return []
        # 同网短引出可共用已建贯穿孔，优先尝试同侧直达，避免邻近去耦互相抢孔。
        reuse = set()
        for via in paths["vias"]:
            if via["net"] != net:
                continue
            vx, vy = via["at"]
            u, v = round((vx - self.x[0]) / self.pitch), round((vy - self.y[0]) / self.pitch)
            if (abs(u - x) + abs(v - y)) * self.pitch <= 2.0:
                reuse.add((u, v))
        for u, v in sorted(reuse, key=lambda p: (abs(x - p[0]) + abs(y - p[1]), p)):
            for m, n in ((x, v), (u, y)):
                if (
                    blocked[z, min(y, n) : max(y, n) + 1, min(x, m) : max(x, m) + 1].any()
                    or blocked[z, min(n, v) : max(n, v) + 1, min(m, u) : max(m, u) + 1].any()
                ):
                    continue
                path = list(dict.fromkeys([pins[0], (m, n, z), (u, v, z)]))
                if self.add_branch(path, net, paths, no_via):
                    return [(u, v, target)]
        # 限制在 2 mm 内，四个正交方向等距扩展。没有合法出口就保留断组。
        directions = [(1, 0), (-1, 0), (0, 1), (0, -1)]
        for distance in range(1, int(2.0 / self.pitch) + 1):
            for dx, dy in directions.copy():
                a, b = x + dx * distance, y + dy * distance
                if not (0 <= a < len(self.x) and 0 <= b < len(self.y)) or blocked[z, b, a]:
                    directions.remove((dx, dy))
                    continue
                if no_via[b, a] or blocked[target, b, a]:
                    continue
                out = (a, b, target)
                if self.add_branch([pins[0], (a, b, z), out], net, paths, no_via):
                    return [out]
        # 直线无可用地孔或电源孔时，在相同的引出总长限制内尝试折线。
        walk = [(x, y)]
        previous: dict[tuple[int, int], tuple[int, int]] = {}
        steps = {(x, y): 0}
        for i, j in walk:
            if steps[i, j] + 1 > int(2.0 / self.pitch):
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                a, b = i + dx, j + dy
                if (
                    (a, b) in steps
                    or not (0 <= a < len(self.x) and 0 <= b < len(self.y))
                    or blocked[z, b, a]
                ):
                    continue
                previous[a, b] = (i, j)
                steps[a, b] = steps[i, j] + 1
                walk.append((a, b))
                if no_via[b, a] or blocked[target, b, a]:
                    continue
                out = a, b, target
                branch = [out, (a, b, z)]
                while (a, b) in previous:
                    a, b = previous[a, b]
                    branch.append((a, b, z))
                if self.add_branch(branch[::-1], net, paths, no_via):
                    return [out]
        return []

    def route_net(self, net: str, pads: list[Row], paths: Row) -> int:
        self.in_use.discard(net)
        self.cost.fill(False)
        for owner, side, ys, xs in self.reservations:
            if owner in self.in_use:
                self.cost[side, ys, xs] = True
        rule = self.board["nets"][net]
        if not rule.get("tap_pins"):
            return self._tree(net, pads, paths)
        branch = {
            f"{p['ref']}.{p['num']}": p
            for p in pads
            if f"{p['ref']}.{p['num']}" in rule["tap_pins"]
        }
        trunk = [p for p in pads if p not in branch.values()]
        if len(trunk) < 2 or set(branch) != set(rule["tap_pins"]):
            raise ValueError("采样端点或功率路径不完整")
        missed = self._tree(net, trunk, paths)
        if missed:
            # 细支路绝不能代替未接通的功率段。
            return missed + len(branch)
        self.board["nets"][net] = dict(rule, width=rule["tap_width"])
        try:
            for pin, pad in branch.items():
                start = len(paths["tracks"])
                source = min(trunk, key=lambda p: math.dist(p["at"], pad["at"]))
                missed += self._tree(net, [source, pad], paths)
                for track in paths["tracks"][start:]:
                    track["tap"] = pin
        finally:
            self.board["nets"][net] = rule
        return missed

    def _tree(self, net: str, pads: list[Row], paths: Row) -> int:
        blocked, no_via = self.obstacles(net, paths)
        terminals = [self.terminal(p, blocked) for p in pads]
        if self.four and (net in self.power or net == "GND"):
            terminals = [self.escape(net, pins, paths, blocked, no_via) for pins in terminals]
            if net == "GND":
                # 只提供接入点。铜面和地网分组由宿主独立构造验证。
                return sum(not v for v in terminals)
        elif self.four:
            terminals = [[p for p in pins if p[2] < 2] for pins in terminals]
        pending = {i for i, pins in enumerate(terminals) if pins}
        if not pending:
            return len(pads)
        anchor = min(pending)
        pending.remove(anchor)
        tree = set(terminals[anchor])
        connected = 1
        nearest: dict[int, tuple[float, int, int]] = {}
        while pending:
            self.check_time()
            # 每轮只补算新接入端点到剩余端点的距离。
            for idx in pending:
                candidate = (math.dist(pads[idx]["at"], pads[anchor]["at"]), idx, anchor)
                nearest[idx] = min(nearest.get(idx, candidate), candidate)
            _, i, j = min(nearest.values())
            del nearest[i]
            pending.remove(i)
            for _ in range(3):
                path = self.find(terminals[i], tree, terminals[j][0], blocked, no_via)
                if not path:
                    break
                if self.add_branch(path, net, paths, no_via):
                    anchor = i
                    connected += 1
                    tree.update(terminals[i])
                    tree.update(path)
                    break
        return len(pads) - connected


def _shared_leads(tracks: list[Row], rails: set[str]) -> list[Row]:
    """同孔引出可能重走一段铜。按端点分段去重，让支路交汇点成为可辨认的 T 形结点。"""
    lines: dict[tuple[Any, ...], list[tuple[float, float, Row]]] = defaultdict(list)
    result = []
    for track in tracks:
        if track["layer"] not in LAYERS or track["net"] not in rails:
            result.append(track)
            continue
        a, b = track["a"], track["b"]
        axis = 0 if a[1] == b[1] else 1
        key = track["net"], track["layer"], track["w"], axis, a[1 - axis]
        lines[key].append((min(a[axis], b[axis]), max(a[axis], b[axis]), track))
    for (_, _, _, axis, _), spans in lines.items():
        if len(spans) == 1:
            result.append(spans[0][2])
            continue
        points = sorted({edge for lo, hi, _ in spans for edge in (lo, hi)})
        for u, v in pairwise(points):
            for lo, hi, t in spans:
                if lo <= u and v <= hi:
                    start, end = t["a"].copy(), t["b"].copy()
                    start[axis], end[axis] = u, v
                    result.append(dict(t, a=start, b=end))
                    break
    return result


def route(
    board: Row,
    budget: Row,
    on_batch: Callable[[Row], None] | None = None,
) -> Row:
    grid = Grid(board, budget)
    groups: dict[str, list[Row]] = defaultdict(list)
    for pad in board["pads"]:
        if pad["net"]:
            groups[pad["net"]].append(pad)
    ranks = {n: i for i, row in enumerate(board.get("priority_groups", [])) for n in row}

    def level(n: str) -> int:
        if grid.four and n == "GND":
            return -1
        return ranks.get(n, len(ranks))

    order = sorted(
        (n for n in groups if len(groups[n]) > 1), key=lambda n: (level(n), len(groups[n]), n)
    )
    sequence: list[list[str]] = []
    history: list[Row] = []
    seen: set[tuple[str, ...]] = set()
    best: Row = {"tracks": [], "vias": []}
    best_score = (math.inf, math.inf)
    timeout = False
    stale = 0
    previous_order: list[str] = []
    previous_missed: dict[str, int] = {}
    prior: Row = {}
    for attempt in range(budget["rounds"]):
        if tuple(order) in seen or stale >= budget["patience"]:
            break
        seen.add(tuple(order))
        paths: Row = {"tracks": [], "vias": []}
        grid.in_use = set(order)
        reuse = 0
        for old, new in zip(previous_order, order, strict=False):
            if old != new:
                break
            reuse += 1
        if reuse:
            # 同一调用内，先后次序和未布网络集合完全相同的前缀可复用。
            prefix = set(order[:reuse])
            paths = {
                k: [obj for obj in prior[k] if obj["net"] in prefix] for k in ("tracks", "vias")
            }
            grid.in_use.difference_update(prefix)
        missed = {n: len(groups[n]) for n in order}
        executed: list[list[str]] = []
        completed = 0
        try:
            for net in order:
                if not executed or level(net) != level(executed[-1][0]):
                    executed.append([])
                executed[-1].append(net)
                missed[net] = (
                    previous_missed[net]
                    if completed < reuse
                    else grid.route_net(net, groups[net], paths)
                )
                completed += 1
                if on_batch and (completed == len(order) or level(order[completed]) != level(net)):
                    on_batch(
                        dict(
                            attempt=attempt + 1,
                            completed=completed,
                            total=len(order),
                            batch=len(executed),
                            nets=executed[-1],
                        )
                    )
        except TimeoutError:
            timeout = True
        failed = [n for n in order if missed[n]]
        score = len(failed), sum(missed.values())
        history.append({"open_nets": score[0], "open_pads": score[1], "sequence": executed})
        if score < best_score:
            best, best_score, stale = paths, score, 0
            sequence = executed
        else:
            stale += 1
        if timeout or not failed:
            break
        # 重试只在同一优先级内提前未通网，不能让低优先级网络抢占关键通道。
        previous_order, previous_missed, prior = order, missed, paths
        order = sorted(failed + [n for n in order if not missed[n]], key=level)
    if grid.four:
        best["tracks"] = _shared_leads(best["tracks"], grid.power | {"GND"})
    return {
        "paths": best,
        "meta": {
            "timeout": timeout,
            "stalled": not timeout and bool(best_score[0]),
            "history": history,
            "sequence": sequence,
        },
    }


def main() -> None:
    request = json.loads(Path("request.json").read_text("utf-8"))
    if request["schema"] != "eda-route-trial/1":
        raise ValueError("试布输入版本不匹配")
    result = route(
        request["board"], request["budget"], lambda row: print(json.dumps(row), flush=True)
    )
    result.update(schema=request["schema"], id=request["id"])
    Path("result.json").write_text(json.dumps(result, allow_nan=False), "utf-8")


if __name__ == "__main__":
    main()
