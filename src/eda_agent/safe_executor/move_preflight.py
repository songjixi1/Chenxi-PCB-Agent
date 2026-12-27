"""案例 A 的只读移动预检。仅校验已解析的原点、状态和范围，不制定布局。"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Literal


@dataclass(frozen=True)
class Placement:
    x_mil: float
    y_mil: float
    side: Literal["Top", "Bottom"]
    angle: float

    def valid(self) -> bool:
        return self.side in ("Top", "Bottom") and all(
            type(value) in (int, float) and isfinite(value)
            for value in (self.x_mil, self.y_mil, self.angle)
        )


@dataclass(frozen=True)
class LiveState:
    placement: Placement
    locked: bool | None
    routed: bool | None


@dataclass(frozen=True)
class Move:
    uid: str
    before: Placement
    after: Placement


def check_moves(
    *,
    entities: frozenset[str],
    current: Mapping[str, LiveState],
    planned: Iterable[Move],
    operation_moves: Iterable[Move],
    untouched: Iterable[str],
    board_bounds_verified: bool,
    clearance_verified: bool,
) -> None:
    """比较计划与操作展开，按已核实的物理身份检查全集。几何结论须来自独立核验。"""
    if not entities or any(not uid.strip() for uid in entities) or current.keys() != entities:
        raise ValueError("实体覆盖不完整")
    if board_bounds_verified is not True or clearance_verified is not True:
        raise ValueError("板框或封装间距未核实")
    by_uid: dict[str, Move] = {}
    for move in planned:
        if move.uid in by_uid or move.uid not in entities:
            raise ValueError("计划目标重复或未知")
        by_uid[move.uid] = move
    protected = tuple(untouched)
    if (
        not by_uid
        or len(set(protected)) != len(protected)
        or set(protected) != entities - by_uid.keys()
    ):
        raise ValueError("移动集与保护集不守恒")
    seen: set[str] = set()
    for op in operation_moves:
        if op.uid in seen or by_uid.get(op.uid) != op:
            raise ValueError("移动操作与计划不符")
        seen.add(op.uid)
        state = current[op.uid]
        if state.locked is not False or state.routed is not False:
            raise ValueError("锁定或布线状态不允许移动")
        if not all(
            p.valid()
            for p in (
                state.placement,
                op.before,
                op.after,
                by_uid[op.uid].before,
                by_uid[op.uid].after,
            )
        ):
            raise ValueError("坐标、板面或角度无效")
        if state.placement != op.before:
            raise ValueError("实时写前状态漂移")
        if (op.before.side, op.before.angle) != (op.after.side, op.after.angle):
            raise ValueError("移动不得改变板面或角度")
    if seen != by_uid.keys():
        raise ValueError("缺少移动操作")
