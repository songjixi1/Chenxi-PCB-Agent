"""按绝对 mil 复核单轮廓板框和有序平移。封装包围盒须已包含当前板面及旋转。"""

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from math import isfinite

from .move_preflight import Move, Placement

Point = tuple[int, int]
Box = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class FootprintBounds:
    origin: Placement
    left: float
    bottom: float
    right: float
    top: float
    source: str
    verified: bool


def _ticks(value: float) -> int:
    # 不舍入到板内，也不使用读回容差吞掉越界或重叠。
    if type(value) not in (float, int) or (isinstance(value, float) and not isfinite(value)):
        raise ValueError("几何数值无效")
    scaled = Fraction(str(value)) * 10000
    if scaled.denominator != 1:
        raise ValueError("几何数值超出预检精度")
    return scaled.numerator


def _cross(a: Point, b: Point, p: Point) -> int:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _touch(a: Point, b: Point, c: Point, d: Point) -> bool:
    for i in (0, 1):
        if max(a[i], b[i]) < min(c[i], d[i]) or max(c[i], d[i]) < min(a[i], b[i]):
            return False
    return _cross(a, b, c) * _cross(a, b, d) <= 0 and _cross(c, d, a) * _cross(c, d, b) <= 0


def _edges(points: tuple[Point, ...]) -> tuple[tuple[Point, Point], ...]:
    return tuple(zip(points, points[1:] + points[:1], strict=True))


def _validate_board(points: tuple[Point, ...]) -> None:
    # 限制二次相交检查的规模。异常复杂板框转人工复核。
    n = len(points)
    if not 3 <= n <= 1024 or len(set(points)) != n:
        raise ValueError("板框顶点无效或过多")
    edges = _edges(points)
    for i, (a, b) in enumerate(edges):
        prev = points[i - 1]
        if _touch(prev, prev, a, b) or _touch(b, b, prev, a):
            raise ValueError("板框边重叠")
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            if _touch(a, b, *edges[j]):
                raise ValueError("板框自交")


def _inside(board: tuple[Point, ...], rect: Box, gap: int) -> bool:
    # 先排除边界穿越与接触，再按射线奇偶判定。只测四角会遗漏板框凹口。
    x, y, r, t = rect
    x, y, r, t = x - gap, y - gap, r + gap, t + gap
    sides = _edges(((x, y), (r, y), (r, t), (x, t)))
    inside = False
    for a, b in _edges(board):
        if any(_touch(a, b, c, d) for c, d in sides) or (x <= a[0] <= r and y <= a[1] <= t):
            return False
        if (a[1] > y) != (b[1] > y) and (_cross(a, b, (x, y)) > 0) == (b[1] > a[1]):
            inside = not inside
    return inside


def _conflict(a: Box, b: Box, gap: int) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0] or a[3] + gap < b[1] or b[3] + gap < a[1])


def check_geometry(
    *,
    outline: tuple[tuple[float, float], ...],
    bounds: Mapping[str, FootprintBounds],
    placements: Mapping[str, Placement],
    moves: tuple[Move, ...],
    clearance_mil: float,
    prohibited: tuple[tuple[float, float, float, float], ...] = (),
) -> None:
    """逐项模拟已获计划覆盖的平移，保守要求净距严格大于指定值，两面均检查。"""
    gap = _ticks(clearance_mil)
    if gap < 0 or not placements or bounds.keys() != placements.keys():
        raise ValueError("间距或包围盒覆盖无效")
    board = tuple((_ticks(x), _ticks(y)) for x, y in outline)
    _validate_board(board)
    boxes: dict[str, Box] = {}
    for uid, item in bounds.items():
        if (
            item.verified is not True
            or not item.source.strip()
            or not item.origin.valid()
            or item.origin != placements[uid]
        ):
            raise ValueError("封装几何未核实或原点漂移")
        x, y, r, t = map(_ticks, (item.left, item.bottom, item.right, item.top))
        if x >= r or y >= t:
            raise ValueError("封装包围盒无效")
        boxes[uid] = (x, y, r, t)

    obstacles = []
    for left, bottom, right, top in prohibited:
        obstacle = (_ticks(left), _ticks(bottom), _ticks(right), _ticks(top))
        if obstacle[0] >= obstacle[2] or obstacle[1] >= obstacle[3]:
            raise ValueError("禁止区域无效")
        obstacles.append(obstacle)
    seen: set[str] = set()
    for move in moves:
        if (
            move.uid in seen
            or placements.get(move.uid) != move.before
            or not move.after.valid()
            or (move.before.side, move.before.angle) != (move.after.side, move.after.angle)
        ):
            raise ValueError("封装平移基线不符")
        seen.add(move.uid)
        dx = _ticks(move.after.x_mil) - _ticks(move.before.x_mil)
        dy = _ticks(move.after.y_mil) - _ticks(move.before.y_mil)
        x, y, r, t = boxes[move.uid]
        target = (x + dx, y + dy, r + dx, t + dy)
        if not _inside(board, target, gap):
            raise ValueError("封装越界或板边间距不足")
        if any(_conflict(target, box, gap) for uid, box in boxes.items() if uid != move.uid):
            raise ValueError("封装冲突或间距不足")
        if any(_conflict(target, box, gap) for box in obstacles):
            raise ValueError("禁止区域冲突或间距不足")
        boxes[move.uid] = target
