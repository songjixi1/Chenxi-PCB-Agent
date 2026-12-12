from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from eda_agent.safe_executor.journal import Claim, Journal, Reservation, VerifiedApproval

REQUEST = Reservation(
    "receipt-1", "hash-a", frozenset({"project-a", "library-b"}), ("step-1", "step-2")
)
NONCE = "synthetic-never-store-this-value"


def approval_a() -> VerifiedApproval:
    return VerifiedApproval("approval-a", NONCE)


def approval_b() -> VerifiedApproval:
    return VerifiedApproval("approval-b", "nonce-b")


def scratch() -> Path:
    directory = Path(__file__).resolve().parents[2] / ".work" / "temp"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def test_restart_and_parallel_duplicate() -> None:
    with TemporaryDirectory(dir=scratch(), prefix="离线 恢复-") as directory:
        path = Path(directory) / "单元测试.sqlite3"
        journal = Journal(path)

        def attempt(_: int) -> Claim:
            return journal.claim(REQUEST, check_approval=approval_a)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(16)))
        assert sum(result.fresh for result in results) == 1
        assert {result.receipt_id for result in results} == {REQUEST.receipt_id}
        restarted = Journal(path)
        assert restarted.lookup(REQUEST.receipt_id) == REQUEST
        assert not restarted.claim(REQUEST, check_approval=approval_a).fresh
        assert restarted.claim(
            replace(REQUEST, receipt_id="retry"), check_approval=approval_a
        ) == Claim("receipt-1", False)
        assert NONCE.encode() not in path.read_bytes()


def test_atomic_conflict_rolls_back_all_keys() -> None:
    with TemporaryDirectory(dir=scratch()) as directory:
        journal = Journal(Path(directory) / "journal.sqlite3")
        journal.claim(REQUEST, check_approval=approval_a)
        next_request = Reservation(
            "receipt-2", "hash-b", frozenset({"other"}), ("step-3", "step-2")
        )
        for collision in [
            next_request,
            replace(next_request, targets=frozenset({"library-b"}), operation_keys=("step-3",)),
        ]:
            with pytest.raises(ValueError, match="DUPLICATE_SUBMISSION_ACTIVE"):
                journal.claim(collision, check_approval=approval_b)
            with pytest.raises(KeyError):
                journal.lookup("receipt-2")
        with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
            journal.claim(next_request, check_approval=approval_a)
        with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
            journal.claim(
                replace(REQUEST, operation_keys=("step-2", "step-1")), check_approval=approval_a
            )
        with pytest.raises(ValueError):
            journal.claim(replace(next_request, operation_keys=()), check_approval=approval_b)
        assert journal.claim(
            replace(next_request, operation_keys=("step-3",)), check_approval=approval_b
        ).fresh
