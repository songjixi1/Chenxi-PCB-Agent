from dataclasses import replace

import pytest

from eda_agent.safe_executor.move_preflight import LiveState, Move, Placement, check_moves

START = Placement(10.0, 20.0, "Bottom", -90.0)
END = replace(START, x_mil=15.0, y_mil=17.5)
MOVE = Move("A", START, END)
ACTIVE = LiveState(START, False, False)
FIXED = LiveState(Placement(500.0, 100.0, "Top", 0), True, True)


def check(
    *,
    live: LiveState = ACTIVE,
    moves: tuple[Move, ...] = (MOVE,),
    ops: tuple[Move, ...] = (MOVE,),
    protected: tuple[str, ...] = ("B",),
    bounds: bool = True,
    clearance: bool = True,
) -> None:
    check_moves(
        entities=frozenset({"A", "B"}),
        current={"A": live, "B": FIXED},
        planned=moves,
        operation_moves=ops,
        untouched=protected,
        board_bounds_verified=bounds,
        clearance_verified=clearance,
    )


def test_unlocked_unrouted_move_with_fixed_neighbor() -> None:
    check()


@pytest.mark.parametrize(
    "live",
    [
        replace(ACTIVE, locked=True),
        replace(ACTIVE, locked=None),
        replace(ACTIVE, routed=True),
        replace(ACTIVE, routed=None),
        replace(ACTIVE, placement=END),
    ],
)
def test_live_preconditions(live: LiveState) -> None:
    with pytest.raises(ValueError):
        check(live=live)


@pytest.mark.parametrize("protected", [(), ("A",), ("B", "B"), ("X",), ("A", "B")])
def test_wrong_protection(protected: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        check(protected=protected)


@pytest.mark.parametrize(
    "end",
    [
        replace(END, side="Top"),
        replace(END, angle=90),
        replace(END, x_mil=float("nan")),
        replace(END, y_mil=float("inf")),
    ],
)
def test_invalid_target(end: Placement) -> None:
    invalid = (replace(MOVE, after=end),)
    with pytest.raises(ValueError):
        check(moves=invalid, ops=invalid)


def test_geometry_unverified() -> None:
    with pytest.raises(ValueError):
        check(bounds=False)
    with pytest.raises(ValueError):
        check(clearance=False)


@pytest.mark.parametrize(
    "ops", [(), (MOVE, MOVE), (replace(MOVE, uid="B"),), (replace(MOVE, after=START),)]
)
def test_missing_duplicate_or_substituted_op(ops: tuple[Move, ...]) -> None:
    with pytest.raises(ValueError):
        check(ops=ops)


def test_missing_identity_and_duplicate_plan() -> None:
    with pytest.raises(ValueError):
        check(moves=(MOVE, MOVE))
    with pytest.raises(ValueError):
        check_moves(
            entities=frozenset({"A", "B"}),
            current={"A": ACTIVE},
            planned=[MOVE],
            operation_moves=[MOVE],
            untouched=["B"],
            board_bounds_verified=True,
            clearance_verified=True,
        )
