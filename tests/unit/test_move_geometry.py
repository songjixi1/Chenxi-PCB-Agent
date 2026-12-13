"""位置均为独立合成的绝对 mil。"""

from dataclasses import replace

import pytest

from eda_agent.safe_executor.geometry import FootprintBounds, check_geometry
from eda_agent.safe_executor.move_preflight import Move, Placement

BOARD = ((0, 0), (100, 0), (100, 80), (0, 80))
A = Placement(10, 10, "Top", 0)
B = Placement(60, 10, "Bottom", 90)
FIRST = FootprintBounds(A, 8, 8, 18, 18, "合成读回", True)
SECOND = FootprintBounds(B, 58, 8, 68, 18, "合成读回", True)
TO_B = Move("a", A, replace(A, x_mil=60))
AWAY = Move("b", B, replace(B, y_mil=50))


def verify(
    *moves: Move,
    board: tuple[tuple[float, float], ...] = BOARD,
    first: FootprintBounds = FIRST,
    gap: float = 0,
) -> None:
    check_geometry(
        outline=board,
        bounds={"a": first, "b": SECOND},
        placements={"a": A, "b": B},
        moves=moves,
        clearance_mil=gap,
    )


def test_operation_order_and_protected() -> None:
    verify(AWAY, TO_B, gap=1)
    verify(AWAY, TO_B, board=BOARD[::-1])
    for ops in [(TO_B,), (TO_B, AWAY)]:
        with pytest.raises(ValueError, match="冲突"):
            verify(*ops)


@pytest.mark.parametrize("x", [92, 93, 2, 1, 91.0001, -1])
def test_offset_origin_and_board_margin(x: float) -> None:
    with pytest.raises(ValueError, match="板边"):
        verify(Move("a", A, replace(A, x_mil=x)), gap=1)


def test_decimal_clearance() -> None:
    verify(Move("a", A, replace(A, x_mil=49.9998)), gap=0.0001)
    with pytest.raises(ValueError, match="冲突"):
        verify(Move("a", A, replace(A, x_mil=49.9999)), gap=0.0001)
    with pytest.raises(ValueError, match="精度"):
        verify(AWAY, gap=0.00001)


def test_concavity_inside_box_and_diagonal() -> None:
    notch = (*BOARD[:3], (62, 80), (62, 55), (61, 55), (61, 80), (0, 80))
    with pytest.raises(ValueError, match="板边"):
        verify(AWAY, board=notch)
    with pytest.raises(ValueError, match="板边"):
        verify(AWAY, board=((0, 0), (100, 0), (0, 100)))
    verify(AWAY, board=((0, 0), (200, 0), (0, 200)))


@pytest.mark.parametrize(
    "board",
    [
        (),
        ((0, 0), (1, 1), (2, 2)),
        (BOARD[0], BOARD[2], BOARD[1], BOARD[3]),
        (*BOARD, BOARD[1]),
        ((0, 0), (50, 0), (20, 0), (20, 50), (0, 50)),
        ((0, 0), (True, 1), (1, 0)),
        ((0, 0), (float("inf"), 1), (1, 0)),
    ],
)
def test_bad_outline(board: tuple[tuple[float, float], ...]) -> None:
    with pytest.raises(ValueError):
        verify(AWAY, board=board)


@pytest.mark.parametrize(
    "first",
    [
        replace(FIRST, verified=False),
        replace(FIRST, source=" "),
        replace(FIRST, left=20),
        replace(FIRST, top=float("nan")),
        replace(FIRST, origin=B),
    ],
)
def test_unverified_protected_box(first: FootprintBounds) -> None:
    with pytest.raises(ValueError):
        verify(AWAY, first=first)


def test_missing_coverage_and_invalid_moves() -> None:
    with pytest.raises(ValueError, match="覆盖"):
        check_geometry(outline=BOARD, bounds={}, placements={"a": A}, moves=(), clearance_mil=0)
    for moves in [(AWAY, AWAY), (Move("a", A, B),), (Move("unknown", B, B),)]:
        with pytest.raises(ValueError, match="基线"):
            verify(*moves)
    with pytest.raises(ValueError, match="间距"):
        verify(AWAY, gap=-1)
