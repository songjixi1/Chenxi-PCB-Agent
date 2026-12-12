"""离线验证中断、迟到结果及进程间互斥。所有记录和审批均为合成数据。"""

import multiprocessing
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from eda_agent.safe_executor.guards import Effect
from eda_agent.safe_executor.journal import Claim, Journal, Reservation, VerifiedApproval
from eda_agent.safe_executor.recovery import Event, MoveLog

REQUEST = Reservation("r", "plan", frozenset({"project"}), ("first", "second"))
ORDER = ("import", "move:first", "move:second", "save")
PROOF = b"synthetic-test-evidence"


@pytest.fixture
def database() -> Iterator[Path]:
    scratch = Path(__file__).resolve().parents[2] / ".work" / "temp"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as tmp:
        yield Path(tmp) / "进度.sqlite3"


def start(path: Path) -> tuple[MoveLog, Claim]:
    journal = Journal(path)
    claim = journal.claim(
        REQUEST, check_approval=lambda: VerifiedApproval("a", "nonce", track_moves=True)
    )
    return MoveLog(journal), claim


def confirm(log: MoveLog, claim: Claim, key: str) -> None:
    log.record(claim, key, Event.INTENT, evidence=PROOF)
    log.record(claim, key, Event.CONFIRMED, evidence=PROOF)


def interrupt(path: Path) -> None:
    log, claim = start(path)
    confirm(log, claim, "import")
    log.record(claim, "move:first", Event.INTENT, evidence=PROOF)
    # 真实退出该测试子进程，不走正常清理、回调或异常处理。
    os._exit(23)


def test_real_process_exit_between_intent_and_result(database: Path) -> None:
    process = multiprocessing.get_context("spawn").Process(target=interrupt, args=(database,))
    process.start()
    process.join(timeout=20)
    if process.is_alive():
        process.terminate()
        process.join()
        pytest.fail("合成子进程未按时退出")
    assert process.exitcode == 23
    log, duplicate = start(database)
    assert not duplicate.fresh and duplicate.writer is None
    progress = log.inspect("r")
    assert progress.effects == ORDER and progress.pending == "move:first"
    assert progress.recovery_action is Event.TIMEOUT_UNKNOWN
    with pytest.raises(ValueError):
        log.record(duplicate, "move:first", Event.INTENT, evidence=PROOF)
    frozen = log.freeze("r")
    assert frozen.frozen
    assert [e.event for e in frozen.events[-2:]] == [Event.TIMEOUT_UNKNOWN, Event.FROZEN]
    assert log.freeze("r") == frozen
    assert (
        log.reconcile(
            "r", [Effect("move:first", "NOT_APPLIED", True)], residual_effects=None, evidence=PROOF
        )
        == Event.MANUAL_REVIEW
    )
    after = MoveLog(Journal(database)).inspect("r")
    assert after.events[-2].event is Event.INDETERMINATE
    assert after.recovery_action is Event.MANUAL_REVIEW


def test_freeze_excludes_late_owner_and_cannot_be_reversed(database: Path) -> None:
    log, claim = start(database)
    log.record(claim, "import", Event.INTENT, evidence=PROOF)
    recovery = MoveLog(Journal(database))
    before = recovery.freeze("r")
    for event in (Event.CONFIRMED, Event.INTENT):
        with pytest.raises(ValueError):
            log.record(claim, "import", event, evidence=PROOF)
    assert log.inspect("r") == before
    nothing = [Effect(key, "NOT_APPLIED", False) for key in ORDER]
    assert (
        recovery.reconcile("r", nothing, residual_effects=False, evidence=PROOF)
        == Event.FAILED_SAFE
    )
    with pytest.raises(ValueError):
        recovery.reconcile("r", nothing, residual_effects=False, evidence=PROOF)
    assert recovery.freeze("r").recovery_action is Event.FAILED_SAFE


@pytest.mark.parametrize(
    "failure", [Event.TIMEOUT_UNKNOWN, Event.VERIFY_FAILED, Event.PARTIAL_FAILURE]
)
def test_failure_preserved_and_contradiction_blocks_safe_failure(
    database: Path, failure: Event
) -> None:
    log, claim = start(database)
    confirm(log, claim, "import")
    log.record(claim, "move:first", Event.INTENT, evidence=PROOF)
    log.record(claim, "move:first", failure, evidence=PROOF)
    with pytest.raises(ValueError):
        log.record(claim, "move:second", Event.INTENT, evidence=PROOF)
    assert log.inspect("r").recovery_action is failure
    log.freeze("r")
    nothing = [Effect(k, "NOT_APPLIED", False) for k in ORDER]
    assert (
        log.reconcile("r", nothing, residual_effects=False, evidence=PROOF) == Event.MANUAL_REVIEW
    )
    assert log.inspect("r").events[3].event is failure


def test_partial_or_impossible_observations(database: Path) -> None:
    log, claim = start(database)
    confirm(log, claim, "import")
    log.freeze("r")
    impossible = [Effect(k, "APPLIED", False) for k in ORDER]
    assert (
        log.reconcile("r", impossible, residual_effects=False, evidence=PROOF)
        == Event.MANUAL_REVIEW
    )


def test_late_save_requires_full_readback(database: Path) -> None:
    log, claim = start(database)
    for key in ORDER[:-1]:
        confirm(log, claim, key)
    log.record(claim, "save", Event.INTENT, evidence=PROOF)
    log.record(claim, "save", Event.TIMEOUT_UNKNOWN, evidence=PROOF)
    log.freeze("r")
    applied = [Effect(k, "APPLIED", False) for k in ORDER]
    assert (
        log.reconcile("r", applied, residual_effects=False, evidence=PROOF) == Event.VERIFY_READBACK
    )
    assert log.inspect("r").recovery_action is Event.VERIFY_READBACK
    assert PROOF not in database.read_bytes()
    assert claim.writer and claim.writer.encode() not in database.read_bytes()
    assert claim.writer not in repr(claim)


def test_no_skipping_reordering_or_empty_evidence(database: Path) -> None:
    log, claim = start(database)
    with pytest.raises(ValueError):
        log.record(replace(claim, writer="other"), "import", Event.INTENT, evidence=PROOF)
    with pytest.raises(ValueError):
        log.record(claim, "import", Event.INTENT, evidence=b"")
    with pytest.raises(ValueError):
        log.record(claim, "import", Event.CONFIRMED, evidence=PROOF)
    with pytest.raises(ValueError):
        log.record(claim, "move:first", Event.INTENT, evidence=PROOF)
    assert not log.inspect("r").events
    for key in ORDER:
        confirm(log, claim, key)
    with pytest.raises(ValueError):
        confirm(log, claim, "save")
    assert log.inspect("r").recovery_action is Event.VERIFY_READBACK


def test_rollback_bad_observation(database: Path) -> None:
    log, _ = start(database)
    with pytest.raises(KeyError):
        log.inspect("missing")
    with pytest.raises(ValueError):
        log.reconcile("r", [], residual_effects=None, evidence=PROOF)
    before = log.freeze("r")
    with pytest.raises(ValueError):
        log.reconcile(
            "r", [Effect("unknown", "APPLIED", False)], residual_effects=None, evidence=PROOF
        )
    with pytest.raises(ValueError):
        log.reconcile(
            "r", [Effect("import", "APPLIED", False)], residual_effects=None, evidence=b""
        )
    assert log.inspect("r") == before


def test_competing_intent_claims(database: Path) -> None:
    log, claim = start(database)

    def attempt(_: int) -> bool:
        try:
            log.record(claim, "import", Event.INTENT, evidence=PROOF)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(16))) == 1
    assert len(log.inspect("r").events) == 1
