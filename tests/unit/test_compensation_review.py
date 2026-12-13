"""离线对账和补偿前审计。验证零写入及空白名单，不能把候选移动当成已验证可逆操作。"""

from dataclasses import replace
from pathlib import Path

import pytest

from eda_agent.safe_executor.binding import Inventory
from eda_agent.safe_executor.compensation import review_compensation
from eda_agent.safe_executor.guards import Effect
from eda_agent.safe_executor.journal import Journal
from eda_agent.safe_executor.move_preflight import LiveState
from eda_agent.safe_executor.recovery import Event, MoveLog
from eda_agent.safe_executor.step_log import Steps
from eda_agent.safe_executor.verdict import finish

from .test_controlled_moves import DRIFT, MOVED, SAVED, SESSION, SUCCESS, evidence, save, start
from .test_copy_binding import COPY, STEP

CHECKS = (
    Effect("import", "APPLIED", False),
    Effect("move:key", "APPLIED", False),
    Effect("save", "NOT_APPLIED", False),
)


def reviewable(
    path: Path, *, checks: tuple[Effect, ...] = CHECKS, residual: bool | None = False
) -> Steps:
    steps, _, _ = save(path, replace(SAVED, saved=False))
    log = MoveLog(steps.journal)
    log.freeze("source")
    assert (
        log.reconcile(
            "source", checks, residual_effects=residual, evidence=b"read-only reconciliation"
        )
        == Event.MANUAL_REVIEW
    )
    return replace(steps, journal=Journal(path))


def test_recovered_before_and_after_are_not_a_write_permit(tmp_path: Path) -> None:
    path = tmp_path / "review.db"
    steps = reviewable(path)
    before = path.read_bytes()
    review = review_compensation(steps, "source", current=MOVED)
    assert review.blockers == {"COMPENSATION_NOT_ALLOWED"}
    assert review.binding_digest == steps.binding.digest
    assert review.protected_copy_uids == {"b-new"}
    (change,) = review.history_in_reverse
    assert change.copy_uid == "a-new" and change.operation_id == STEP.operation_id
    assert change.observed_before == STEP.move.before and change.observed_after == STEP.move.after
    assert change.before_proof != change.after_proof
    assert path.read_bytes() == before
    assert MoveLog(steps.journal).inspect("source").recovery_action == Event.MANUAL_REVIEW


def test_historical_coordinates_use_actual_readback(tmp_path: Path) -> None:
    steps, claim = start(tmp_path / "exact.db")
    actual = replace(STEP.move.after, x_mil=50.0001)
    moved = replace(
        MOVED,
        members=(
            replace(MOVED.members[0], state=LiveState(actual, False, False)),
            MOVED.members[1],
        ),
    )
    steps.begin(claim, "move:key", before=COPY, session=SESSION)
    assert (
        steps.confirm(claim, "move:key", after=moved, session=SESSION, result=SUCCESS)
        == Event.CONFIRMED
    )
    log = MoveLog(steps.journal)
    log.freeze("source")
    log.reconcile("source", CHECKS, residual_effects=False, evidence=b"observed")
    result = review_compensation(steps, "source", current=moved)
    assert result.history_in_reverse[0].observed_after == actual
    drift = review_compensation(steps, "source", current=MOVED)
    assert "COMPENSATION_DRIFT_DETECTED" in drift.blockers


@pytest.mark.parametrize(
    "current",
    [
        DRIFT,
        COPY,
        replace(MOVED, graph_digest="different"),
        replace(MOVED, project="other"),
        replace(MOVED, versions=(("pcb-new", "9"), ("sch-new", "2"))),
    ],
)
def test_drift_requires_manual_review(tmp_path: Path, current: Inventory) -> None:
    review = review_compensation(reviewable(tmp_path / "drift.db"), "source", current=current)
    assert {"COMPENSATION_DRIFT_DETECTED", "COMPENSATION_NOT_ALLOWED"} <= review.blockers


@pytest.mark.parametrize(
    "checks",
    [
        CHECKS[:-1],
        (*CHECKS, CHECKS[-1]),
        (CHECKS[0], CHECKS[1], CHECKS[1]),
        (CHECKS[0], replace(CHECKS[1], may_arrive_late=True), CHECKS[2]),
        (CHECKS[0], replace(CHECKS[1], state="NOT_APPLIED"), CHECKS[2]),
        (CHECKS[0], CHECKS[1], replace(CHECKS[2], state="INDETERMINATE")),
    ],
)
def test_missing_late_or_conflicting_effects(tmp_path: Path, checks: tuple[Effect, ...]) -> None:
    steps = reviewable(tmp_path / "partial.db", checks=checks)
    review = review_compensation(steps, "source", current=MOVED)
    assert not review.history_in_reverse and len(review.blockers) > 1
    assert review.protected_copy_uids == {"a-new", "b-new"}


@pytest.mark.parametrize("residual", [True, None])
def test_unconfirmed_residual_survives_restart(tmp_path: Path, residual: bool | None) -> None:
    steps = reviewable(tmp_path / "residual.db", residual=residual)
    review = review_compensation(steps, "source", current=MOVED)
    assert not review.history_in_reverse
    assert any("残留" in x for x in review.blockers)


def test_missing_proof_and_wrong_receipt(tmp_path: Path) -> None:
    steps = reviewable(tmp_path / "incomplete.db")
    with steps.journal._transaction() as db:
        db.execute("DELETE FROM move_proofs WHERE ordinal=2")
    review = review_compensation(steps, "source", current=MOVED)
    assert not review.history_in_reverse and "COMPENSATION_INCOMPLETE" in review.blockers
    with pytest.raises(ValueError):
        review_compensation(steps, "unknown", current=MOVED)


def test_success_and_unreconciled_receipts_never_propose_reversal(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "ok.db")
    assert not review_compensation(steps, "source", current=MOVED).history_in_reverse
    assert finish(steps, "source", reopened=MOVED, evidence=evidence(steps)) == Event.COMPLETED
    assert not review_compensation(steps, "source", current=MOVED).history_in_reverse


def test_late_move_without_observed_after_is_not_reversible(tmp_path: Path) -> None:
    steps, owner = start(tmp_path / "late.db")
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    log = MoveLog(steps.journal)
    log.freeze("source")
    log.reconcile("source", CHECKS, residual_effects=False, evidence=b"late")
    review = review_compensation(steps, "source", current=MOVED)
    assert not review.history_in_reverse and "COMPENSATION_INCOMPLETE" in review.blockers


def test_reverse_order_comes_from_history_not_input_order(tmp_path: Path) -> None:
    from .test_controlled_moves import two_moves

    steps, _, current = two_moves(tmp_path)
    log = MoveLog(steps.journal)
    log.freeze("source")
    items = (*CHECKS, Effect("move:second", "APPLIED", False))
    log.reconcile("source", items, residual_effects=False, evidence=b"ordered")
    result = review_compensation(steps, "source", current=current)
    assert result.blockers == {"COMPENSATION_NOT_ALLOWED"}
    assert [(item.operation_id, item.copy_uid) for item in result.history_in_reverse] == [
        ("op2", "b-new"),
        ("op", "a-new"),
    ]


def test_residual_flag_must_be_explicit_and_typed(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "strict.db", replace(SAVED, saved=False))
    log = MoveLog(steps.journal)
    frozen = log.freeze("source")
    invalid: object = 0
    from typing import cast

    with pytest.raises(ValueError, match="残留副作用"):
        log.reconcile("source", CHECKS, residual_effects=cast(bool, invalid), evidence=b"invalid")
    assert log.inspect("source") == frozen
