"""通过合成的逐步读回来验证状态流转，不接触真实工程。"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from eda_agent.safe_executor.binding import Inventory
from eda_agent.safe_executor.guards import Effect
from eda_agent.safe_executor.journal import Claim, Journal
from eda_agent.safe_executor.move_preflight import LiveState
from eda_agent.safe_executor.readback import Observation, OnlineEvidence, Readback
from eda_agent.safe_executor.recovery import Event, MoveLog
from eda_agent.safe_executor.step_log import Result, Steps
from eda_agent.safe_executor.verdict import FinalEvidence, expectations, finish

from .test_copy_binding import (
    ARCHIVE,
    COPY,
    KNOWN,
    PLAN,
    SOURCE,
    STEP,
    begin,
    confirm,
    report,
    reserve,
)

SESSION = "synthetic-write-session"
MOVED = replace(
    COPY,
    versions=(("pcb-new", "8"), ("sch-new", "2")),
    graph_digest="moved",
    members=(
        replace(COPY.members[0], state=LiveState(STEP.move.after, False, False)),
        COPY.members[1],
    ),
)
DRIFT = replace(
    MOVED,
    members=(
        MOVED.members[0],
        replace(MOVED.members[1], state=replace(MOVED.members[1].state, locked=False)),
    ),
)
SUCCESS = Result(True, True)
SAVED = Result(True, True, True, True)
ONLINE = OnlineEvidence(True, True, True, True, True, True)
FACTS = Readback("EXECUTION_READBACK", True, True, True, True, False, False)


def start(path: Path) -> tuple[Steps, Claim]:
    run, owner = reserve(path)
    begin(run, owner)
    return Steps(run.journal, PLAN, confirm(run, owner)), owner


def save(path: Path, result: Result = SAVED) -> tuple[Steps, Claim, Event]:
    steps, owner = start(path)
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    assert (
        steps.confirm(owner, "move:key", after=MOVED, session=SESSION, result=SUCCESS)
        == Event.CONFIRMED
    )
    steps.begin(owner, "save", before=MOVED, session=SESSION, barrier_ready=True)
    return steps, owner, steps.confirm(owner, "save", after=MOVED, session=SESSION, result=result)


def evidence(steps: Steps) -> FinalEvidence:
    return FinalEvidence(
        "final",
        "copy",
        "right",
        "moved",
        "source",
        "left",
        "reopen",
        ONLINE,
        FACTS,
        tuple(Observation(key, True, True) for key in expectations(steps.binding)),
    )


def test_happy_path_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "确认.db"
    steps, claim, event = save(db)
    assert event == Event.CONFIRMED
    again = replace(steps, journal=Journal(db))
    log = MoveLog(again.journal)
    assert log.inspect("source").recovery_action == Event.VERIFY_READBACK
    proof = evidence(again)
    assert len(proof.checks) == 12
    assert finish(again, "source", reopened=MOVED, evidence=proof) == Event.COMPLETED
    assert log.freeze("source").recovery_action == Event.COMPLETED
    with pytest.raises(ValueError):
        finish(steps, "source", reopened=MOVED, evidence=proof)
    with pytest.raises(ValueError):
        steps.begin(claim, "save", before=MOVED, session=SESSION, barrier_ready=True)
    assert not reserve(db)[1].fresh
    assert SESSION.encode() not in db.read_bytes()


@pytest.mark.parametrize(
    "before",
    [
        replace(COPY, versions=(("pcb-new", "9"), ("sch-new", "2"))),
        replace(COPY, graph_digest="stale"),
        replace(COPY, host_kind="CBB_PCB_DEF"),
        replace(COPY, project="source"),
        replace(COPY, additional=frozenset()),
        DRIFT,
    ],
)
def test_prewrite_drift_freezes_without_intent(tmp_path: Path, before: Inventory) -> None:
    steps, owner = start(tmp_path / "before.db")
    with pytest.raises(ValueError):
        steps.begin(owner, "move:key", before=before, session=SESSION)
    with pytest.raises(ValueError):
        steps.begin(owner, "move:key", before=COPY, session=SESSION)
    progress = MoveLog(steps.journal).inspect("source")
    assert len(progress.events) == 3 and progress.events[-1].event == Event.VERIFY_FAILED
    assert not progress.pending


@pytest.mark.parametrize(
    ("result", "observed", "expected"),
    [
        (Result(False, True), MOVED, Event.TIMEOUT_UNKNOWN),
        (SUCCESS, None, Event.TIMEOUT_UNKNOWN),
        (Result(True, False), MOVED, Event.PARTIAL_FAILURE),
        (SUCCESS, COPY, Event.VERIFY_FAILED),
        (SUCCESS, DRIFT, Event.VERIFY_FAILED),
        (
            SUCCESS,
            replace(MOVED, versions=(("pcb-new", "8"), ("sch-new", "3"))),
            Event.VERIFY_FAILED,
        ),
    ],
)
def test_no_save_after_abnormal_step(
    tmp_path: Path, result: Result, observed: Inventory | None, expected: Event
) -> None:
    steps, owner = start(tmp_path / "move.db")
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    assert (
        steps.confirm(owner, "move:key", after=observed, session=SESSION, result=result) == expected
    )
    with pytest.raises(ValueError):
        steps.begin(owner, "save", before=MOVED, session=SESSION, barrier_ready=True)
    assert [e.effect for e in MoveLog(steps.journal).inspect("source").events] == [
        "import",
        "import",
        "move:key",
        "move:key",
    ]


@pytest.mark.parametrize(
    ("x", "expected"), [(50.0001, Event.CONFIRMED), (50.0001001, Event.VERIFY_FAILED)]
)
def test_exact_tolerance(tmp_path: Path, x: float, expected: Event) -> None:
    steps, owner = start(tmp_path / "tolerance.db")
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    actual = replace(STEP.move.after, x_mil=x)
    after = replace(
        MOVED,
        members=(
            replace(MOVED.members[0], state=LiveState(actual, False, False)),
            MOVED.members[1],
        ),
    )
    assert (
        steps.confirm(owner, "move:key", after=after, session=SESSION, result=SUCCESS) == expected
    )


def test_state_changed_between_steps(tmp_path: Path) -> None:
    steps, owner = start(tmp_path / "changed.db")
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    assert (
        steps.confirm(owner, "move:key", after=MOVED, session=SESSION, result=SUCCESS)
        == Event.CONFIRMED
    )
    with pytest.raises(ValueError, match="上一步"):
        steps.begin(
            owner, "save", before=replace(MOVED, graph_digest="unexpected"), session=SESSION
        )
    assert MoveLog(steps.journal).inspect("source").frozen


@pytest.mark.parametrize(
    ("saved", "event"),
    [
        (replace(SAVED, consistent=None), Event.TIMEOUT_UNKNOWN),
        (replace(SAVED, consistent=False), Event.TIMEOUT_UNKNOWN),
        (replace(SAVED, saved=None), Event.TIMEOUT_UNKNOWN),
        (replace(SAVED, saved=False), Event.PARTIAL_FAILURE),
    ],
)
def test_barrier_or_save_failure(tmp_path: Path, saved: Result, event: Event) -> None:
    steps, owner, status = save(tmp_path / "save.db", saved)
    assert status == event
    with pytest.raises(ValueError):
        finish(steps, owner.receipt_id, reopened=MOVED, evidence=evidence(steps))


@pytest.mark.parametrize("residual", [True, None, False])
def test_late_save_requires_reconciliation_and_fresh_readback(
    tmp_path: Path, residual: bool | None
) -> None:
    steps, owner, event = save(tmp_path / "late.db", replace(SAVED, saved=None))
    assert event == Event.TIMEOUT_UNKNOWN
    log = MoveLog(steps.journal)
    frozen = log.freeze(owner.receipt_id)
    decision = log.reconcile(
        "source",
        [Effect(key, "APPLIED", False) for key in frozen.effects],
        residual_effects=residual,
        evidence=b"independent results",
    )
    if residual is False:
        assert decision == Event.VERIFY_READBACK
        assert finish(steps, "source", reopened=MOVED, evidence=evidence(steps)) == Event.COMPLETED
    else:
        assert decision == Event.MANUAL_REVIEW
        with pytest.raises(ValueError):
            finish(steps, "source", reopened=MOVED, evidence=evidence(steps))


@pytest.mark.parametrize(
    "bad",
    [
        lambda item: replace(item, reopened_session=SESSION),
        lambda item: replace(item, online=replace(ONLINE, exported_in_new_session=False)),
        lambda item: replace(item, report_id="diff"),
        lambda item: replace(item, copy_project="history"),
        lambda item: replace(item, original_project="copy"),
        lambda item: replace(item, original_graph="drift"),
        lambda item: replace(item, before_graph="stale"),
        lambda item: replace(item, after_graph="other"),
        lambda item: replace(item, facts=replace(FACTS, unexpected_changes=True)),
        lambda item: replace(item, facts=replace(FACTS, new_violations=True)),
        lambda item: replace(item, facts=replace(FACTS, mapping_complete=False)),
        lambda item: replace(item, facts=replace(FACTS, purpose="COPY_VERIFICATION")),
    ],
)
def test_reject_final_readback(
    tmp_path: Path, bad: Callable[[FinalEvidence], FinalEvidence]
) -> None:
    steps, _, _ = save(tmp_path / "reject.db")
    invalid = bad(evidence(steps))
    assert finish(steps, "source", reopened=MOVED, evidence=invalid) == Event.VERIFY_FAILED
    assert MoveLog(steps.journal).freeze("source").recovery_action == Event.VERIFY_FAILED
    with pytest.raises(ValueError):
        finish(steps, "source", reopened=MOVED, evidence=evidence(steps))


def test_protection_coverage_derived_from_binding(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "preserved.db")
    proof = evidence(steps)
    omitted = tuple(row for row in proof.checks if row.key.operation != "protect")
    assert len(omitted) < len(proof.checks)
    assert (
        finish(steps, "source", reopened=MOVED, evidence=replace(proof, checks=omitted))
        == Event.VERIFY_FAILED
    )


def test_diff_agreement_cannot_overrule_actual_drift(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "drift.db")
    assert finish(steps, "source", reopened=DRIFT, evidence=evidence(steps)) == Event.VERIFY_FAILED


def test_concurrent_verdict_and_replay(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "verdict.db")

    def attempt(_: int) -> bool:
        try:
            return (
                finish(steps, "source", reopened=MOVED, evidence=evidence(steps)) == Event.COMPLETED
            )
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(attempt, range(8))) == 1


@pytest.mark.parametrize("ready", [None, False])
def test_missing_barrier_means_no_save_intent(tmp_path: Path, ready: bool | None) -> None:
    steps, owner = start(tmp_path / "barrier.db")
    steps.begin(owner, "move:key", before=COPY, session=SESSION)
    steps.confirm(owner, "move:key", after=MOVED, session=SESSION, result=SUCCESS)
    with pytest.raises(ValueError, match="BARRIER_TIMEOUT"):
        steps.begin(owner, "save", before=MOVED, session=SESSION, barrier_ready=ready)
    progress = MoveLog(steps.journal).inspect("source")
    assert progress.recovery_action == Event.TIMEOUT_UNKNOWN
    assert not any(e.effect == "save" and e.event == Event.INTENT for e in progress.events)
    with pytest.raises(ValueError):
        steps.begin(owner, "save", before=MOVED, session=SESSION, barrier_ready=True)


def test_missing_intermediate_proof(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "missing.db")
    with steps.journal._transaction() as db:
        db.execute("DELETE FROM move_proofs WHERE ordinal=3")
    with pytest.raises(ValueError, match="证据缺失"):
        finish(steps, "source", reopened=MOVED, evidence=evidence(steps))


def test_unknown_after_readback_needs_reconciliation(tmp_path: Path) -> None:
    steps, _, _ = save(tmp_path / "unknown.db")
    proof = replace(evidence(steps), facts=replace(FACTS, outcome_known=False))
    assert finish(steps, "source", reopened=MOVED, evidence=proof) == Event.TIMEOUT_UNKNOWN
    with pytest.raises(ValueError):
        finish(steps, "source", reopened=MOVED, evidence=evidence(steps))
    log = MoveLog(steps.journal)
    effects = log.freeze("source").effects
    assert (
        log.reconcile(
            "source",
            [Effect(key, "APPLIED", False) for key in effects],
            residual_effects=False,
            evidence=b"checked",
        )
        == Event.VERIFY_READBACK
    )
    assert finish(steps, "source", reopened=MOVED, evidence=proof) == Event.MANUAL_REVIEW


def two_moves(tmp_path: Path) -> tuple[Steps, Claim, Inventory]:
    from eda_agent.safe_executor.move_preflight import Move

    def unlock(board: Inventory) -> Inventory:
        member = board.members[1]
        return replace(
            board,
            members=(board.members[0], replace(member, state=replace(member.state, locked=False))),
        )

    source, copy, first = map(unlock, (SOURCE, COPY, MOVED))
    before = source.members[1].state.placement
    after = replace(before, y_mil=80)
    second = replace(
        STEP,
        operation_id="op2",
        operation_key="second",
        primitive_id="protected",
        move=Move("b", before, after),
    )
    plan = replace(PLAN, steps=(STEP, second), protected=frozenset())
    run, owner = reserve(tmp_path / "pair.db", plan)
    run.begin_import(
        owner, scope=plan, source=source, known_projects=KNOWN, backup_readback=ARCHIVE
    )
    binding = run.confirm_import(
        owner,
        scope=plan,
        source=source,
        known_projects=KNOWN,
        imported_project="copy",
        copy=copy,
        facts=report(source, copy),
    )
    steps = Steps(run.journal, plan, binding)
    with pytest.raises(ValueError):
        steps.begin(owner, "move:second", before=copy, session=SESSION)
    steps.begin(owner, "move:key", before=copy, session=SESSION)
    assert (
        steps.confirm(owner, "move:key", after=first, session=SESSION, result=SUCCESS)
        == Event.CONFIRMED
    )
    steps.begin(owner, "move:second", before=first, session=SESSION)
    final = replace(
        first,
        members=(first.members[0], replace(first.members[1], state=LiveState(after, False, False))),
        graph_digest="both",
    )
    assert (
        steps.confirm(owner, "move:second", after=final, session=SESSION, result=SUCCESS)
        == Event.CONFIRMED
    )
    return steps, owner, final


def test_two_approved_moves_need_fresh_intermediate_state(tmp_path: Path) -> None:
    steps, owner, final = two_moves(tmp_path)
    steps.begin(owner, "save", before=final, session=SESSION, barrier_ready=True)
    assert (
        steps.confirm(owner, "save", after=final, session=SESSION, result=SAVED) == Event.CONFIRMED
    )
    proof = replace(evidence(steps), after_graph="both")
    assert finish(steps, "source", reopened=final, evidence=proof) == Event.COMPLETED
