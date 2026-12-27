"""对实际试布线段按净空做 45° 切角。输入输出都用毫米，原始回执保留不动。"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import hypot
from typing import Any

from networkx.utils import UnionFind  # type: ignore[import-untyped]
from shapely import STRtree  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point  # type: ignore[import-untyped]
from shapely.ops import nearest_points  # type: ignore[import-untyped]

from .trial_verify import _fills, _number, _outline, _Part, _polygon, _xy

Row = dict[str, Any]
XY = tuple[float, float]
End = tuple[int, str]
_EPS = 1e-8
_OPPOSITE = {"a": "b", "b": "a"}


def _direction(t: Row) -> tuple[int, int]:
    x, y = _xy(t["a"])
    u, v = _xy(t["b"])
    dx, dy = u - x, v - y
    if max(abs(dx), abs(dy)) <= _EPS:
        raise ValueError("试布线段退化，不能切角")
    if min(abs(dx), abs(dy)) > _EPS and abs(abs(dx) - abs(dy)) > _EPS:
        return 0, 0
    return (
        0 if abs(dx) <= _EPS else 1 if dx > 0 else -1,
        0 if abs(dy) <= _EPS else 1 if dy > 0 else -1,
    )


def _corners(paths: Row) -> tuple[list[tuple[End, End]], dict[str, int]]:
    ends: dict[tuple[str, str, XY], list[End]] = defaultdict(list)
    anchors = {(v["net"], _xy(v["at"])) for v in paths["vias"]}
    directions = []
    diagonal = other = 0
    for i, t in enumerate(paths["tracks"]):
        dx, dy = _direction(t)
        directions.append((dx, dy))
        diagonal += int(bool(dx and dy))
        other += int(not (dx or dy))
        for end in ("a", "b"):
            ends[t["net"], t["layer"], _xy(t[end])].append((i, end))
    corners = []
    for (net, _, point), joints in ends.items():
        if len(joints) != 2 or (net, point) in anchors:
            continue
        a, b = joints
        x, y = directions[a[0]]
        u, v = directions[b[0]]
        if (x or y) and (u or v) and x * u + y * v == 0:
            corners.append((a, b))
    return corners, dict(diagonal=diagonal, beveled=0, remaining=len(corners), other=other)


def corner_stats(paths: Row) -> dict[str, int]:
    """按实际端点拓扑计数，不把 T 形分支或贯穿换层点当作二端直角。"""
    return _corners(paths)[1]


class _Space:
    """静态索引保留原段，新增斜段分批合入。新旧位置都检查，避免相邻切角对撞。"""

    def __init__(self, board: Row, paths: Row):
        layers = frozenset(board["layers"])
        self.outline = _outline(board)
        rules = board["rules"]
        self.edge = rules["edge_clearance"]
        self.clearances = {
            n: max(rule["clearance"], rules["min_clearance"]) for n, rule in board["nets"].items()
        }
        minimum = max(rules.get("min_track", 0), rules.get("min_connection", 0))
        self.invalid_width: set[int] = set()
        self.touching: dict[int, set[int]] = defaultdict(set)
        self.parts: list[_Part] = []
        self.bounds: list[tuple[float, float, float, float]] = []
        self.reach = 0.0
        chains = UnionFind(range(len(paths["tracks"])))
        joints: dict[tuple[str, str, XY], int] = {}
        for i, t in enumerate(paths["tracks"]):
            if t["layer"] not in layers or t["net"] not in self.clearances:
                raise ValueError("走线层或网络未知，不能切角")
            self.parts.append(self.track(t, str(i)))
            rule = board["nets"][t["net"]]
            tap = t.get("tap")
            if tap and tap not in rule.get("tap_pins", ()):
                self.invalid_width.add(i)
            elif abs(t["w"] - max(minimum, rule["tap_width"] if tap else rule["width"])) > _EPS:
                self.invalid_width.add(i)
            for side in ("a", "b"):
                joint = t["net"], t["layer"], _xy(t[side])
                chains.union(i, joints.setdefault(joint, i))
        self.chain: dict[int, set[int]] = {i: group for group in chains.to_sets() for i in group}
        # 槽孔可能同时带有机械孔的圆形占位。与独立验算相同，以实际孔形替代占位。
        holes = {(_xy(h["at"]), h["r"]): h for h in board.get("holes", [])}
        for p in board["pads"]:
            net = p["net"]
            gap = max(self.clearances.get(net, rules["min_clearance"]), p.get("clearance", 0))
            for layer, rings in p["shapes"].items():
                for ring in rings:
                    self.parts.append(_Part("pad", net, _polygon(ring), 0, gap, frozenset([layer])))
            if p.get("drill_r"):
                same = holes.pop((_xy(p["at"]), p["drill_r"]), {})
                gap = max(rules["hole_clearance"], same.get("clearance", 0))
                shape = _polygon(p["drill_shape"]) if p.get("drill_shape") else Point(p["at"])
                radius = 0 if p.get("drill_shape") else p["drill_r"]
                self.parts.append(_Part("drill", net, shape, radius, gap, layers, True))
        for h in holes.values():
            gap = max(rules["hole_clearance"], h.get("clearance", 0))
            self.parts.append(_Part("hole", "", Point(h["at"]), h["r"], gap, layers, True))
        for v in paths["vias"]:
            shape = Point(v["at"])
            net = v["net"]
            self.parts.append(_Part("via", net, shape, v["d"] / 2, self.clearances[net], layers))
            self.parts.append(
                _Part("drill", net, shape, v["drill"] / 2, rules["hole_clearance"], layers, True)
            )
        for region in board.get("keepouts", []):
            if region["tracks"]:
                gap = region.get("clearance", 0)
                for ring in region["polys"]:
                    self.parts.append(
                        _Part("zone", "", _polygon(ring), 0, gap, frozenset(region["layers"]))
                    )
        self.parts.extend(_fills(paths, self.clearances, tuple(board["layers"])))
        self.index()

    def index(self) -> None:
        self.tree = STRtree([p.shape for p in self.parts])
        self.reach = max(p.radius + p.clearance for p in self.parts)
        self.bounds.clear()

    def add(self, p: _Part, i: int) -> None:
        self.chain[i].add(len(self.parts))
        self.parts.append(p)
        self.bounds.append(p.shape.bounds)
        if len(self.bounds) >= 32:
            self.index()

    def track(self, t: Row, key: str) -> _Part:
        return _Part(
            key,
            t["net"],
            LineString([t["a"], t["b"]]),
            _number(t["w"], positive=True) / 2,
            self.clearances[t["net"]],
            frozenset([t["layer"]]),
        )

    def check(
        self, p: _Part, original: list[Row] | None = None, connected: set[int] | None = None
    ) -> tuple[float, float]:
        # 返回各端到最近保留接点的距离。已有超限的原段不裁短，交给独立验算器报告。
        shape = p.shape
        length = shape.length
        left = right = length
        if (
            (original is not None and int(p.key) in self.invalid_width)
            or not self.outline.covers(shape)
            or self.outline.boundary.distance(shape) < self.edge + p.radius - _EPS
        ):
            return -1.0, -1.0
        reach = self.reach + p.radius + p.clearance
        ids = self.tree.query(shape, predicate="dwithin", distance=reach).tolist()
        if self.bounds:
            x, y, r, t = shape.bounds
            for i, (a, b, c, d) in enumerate(self.bounds, len(self.parts) - len(self.bounds)):
                if not (a > r + reach or b > t + reach or c < x - reach or d < y - reach):
                    ids.append(i)
        for i in ids:
            other = self.parts[i]
            if not other.layers & p.layers:
                continue
            if other.net == p.net:
                if other.hole:
                    continue
                if connected is not None:
                    # 不靠新增斜线碰到原来未连接的同网铜来掩盖断线。
                    if i not in connected and p.gap(other) <= _EPS:
                        return -1.0, -1.0
                    continue
                assert original is not None
                gap = p.gap(other)
                if gap > _EPS:
                    continue
                self.touching[int(p.key)].add(i)
                if other.key == "via" and gap >= -_EPS and not shape.intersects(other.shape):
                    # 仅边缘相切的同网孔，切角后由宿主核对逐网分组，不能把相切当作主干锚点。
                    continue
                if i < len(original):
                    # 普通链上相邻的两个端点随本次切角一起移动。
                    first, second = original[int(p.key)], original[i]
                    if any(first[k] == second[m] for k in ("a", "b") for m in ("a", "b")):
                        continue
                    if i in self.chain[int(p.key)] and not shape.intersects(other.shape):
                        # 短台阶前后的铜边可能相切，本就经中间线段连通。
                        continue
                # 主干上的分支点或孔心原位保留。偏心铜接触最多各让出四成重叠量，
                # 使同网焊盘或相邻短线覆盖着的折点仍能切角，且两边同时裁剪也有余量。
                anchor = nearest_points(shape, other.shape)[0]
                limit = shape.project(anchor)
                reserve = (
                    -0.001
                    if (i < len(original) or other.key == "via") and shape.intersects(other.shape)
                    else -gap * 0.4
                )
                left, right = min(left, limit + reserve), min(right, length - limit + reserve)
                continue
            gap = p.gap(other)
            limit = (
                other.clearance
                if other.hole or (other.key == "zone" and not other.clearance)
                else max(p.clearance, other.clearance)
            )
            if gap <= 0 or gap < limit - _EPS:
                return -1.0, -1.0
        return left, right


def _trim(t: Row, end: str, distance: float) -> list[float]:
    x, y = t[end]
    u, v = t[_OPPOSITE[end]]
    ratio = distance / hypot(u - x, v - y)
    return [x + (u - x) * ratio, y + (v - y) * ratio]


def bevel_paths(board: Row, paths: Row) -> tuple[Row, dict[str, int]]:
    """对二端直角按原线宽切角，按剩余净空递减切角尺寸。宿主仍需核对铺铜与整板连通。"""
    result = deepcopy(paths)
    corners, stats = _corners(paths)
    if not corners:
        return result, stats
    space = _Space(board, paths)
    available: dict[End, float] = {}
    turns = {end for pair in corners for end in pair}
    for i in {idx for idx, _ in turns}:
        line = space.parts[i]
        limit = space.check(line, paths["tracks"])
        for k, n in zip(("a", "b"), limit, strict=True):
            # 同一段两端都有折点时各留一半，保留短直段，避免出现退化线。
            length = line.shape.length
            remain = min(line.radius, length * 0.10)
            bound = (length - remain) / (2 if (i, _OPPOSITE[k]) in turns else 1)
            available[i, k] = min(n, bound)
    count = 0
    tracks = result["tracks"]
    for start, end in corners:
        i, side = start
        j, tail = end
        a, b = tracks[i], tracks[j]
        size = min(available[start], available[end])
        tap = a if a.get("tap") else b
        trunk = b if tap is a else a
        transition = bool(tap.get("tap") and not trunk.get("tap") and tap["w"] < trunk["w"])
        if size < 0.001 or (not transition and (a["w"] != b["w"] or a.get("tap") != b.get("tap"))):
            continue
        connected = space.chain[i] | space.touching[i] | space.touching[j]
        # 先试最大切角，遇障碍递减。已有 45° 斜段相交成直角时补一段水平或竖直线。
        while size >= 0.001:
            u, v = _trim(a, side, size), _trim(b, tail, size)
            # 采样从已接通的宽铜取出。主干保持到焊盘的原始接触，只有细支路切角。
            diagonal = dict(tap if transition else a, a=u, b=v)
            link = space.track(diagonal, "link")
            if space.check(link, connected=connected)[0] >= 0:
                if not transition or a is tap:
                    a[side] = u
                if not transition or b is tap:
                    b[tail] = v
                tracks.append(diagonal)
                space.add(link, i)
                count += 1
                break
            size *= 0.6
    return result, dict(corner_stats(result), beveled=count)
