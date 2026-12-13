"""合成审批事实仅用于离线单测，不生成可供客户端使用的审批凭证。"""

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from eda_agent.safe_executor.approval import Decision, MoveApprovalGate
from eda_agent.safe_executor.journal import Claim, Journal
from eda_agent.safe_executor.move_digest import MoveScope, MoveStep, move_digest
from eda_agent.safe_executor.move_preflight import Move, Placement
from eda_agent.safe_executor.recovery import Event, MoveLog

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(minutes=5)
FIRST = MoveStep(
    "op1",
    "key1",
    "p1",
    "f1",
    Move("A", Placement(0, 25, "Top", -90), Placement(10, 25, "Top", -90)),
)
SECOND = MoveStep(
    "op2",
    "key2",
    "p2",
    "f2",
    Move("B", Placement(0, 75, "Bottom", 0), Placement(10, 75, "Bottom", 0)),
)
SCOPE = MoveScope(
    "0.3.0-draft",
    "plan",
    "project",
    "board",
    "pcb",
    (("pcb", "1"), ("sch", "2")),
    "graph",
    "partition",
    frozenset({"C", "D"}),
    (FIRST, SECOND),
)
RECORD = Decision(
    "approval",
    "PLAN_EXECUTION",
    "synthetic",
    "plan",
    move_digest(SCOPE),
    START,
    END,
    False,
    "synthetic-test-only-nonce",
)


@pytest.fixture
def database() -> Iterator[Path]:
    scratch = Path(__file__).resolve().parents[2] / ".work" / "temp"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as directory:
        yield Path(directory) / "occupancy.sqlite3"


def gate(db: Path, decision: Decision | None = RECORD, now: datetime = START) -> MoveApprovalGate:
    return MoveApprovalGate(Journal(db), lambda _: decision, lambda: now)


def reserve(
    service: MoveApprovalGate,
    scope: MoveScope = SCOPE,
    *,
    receipt_id: str = "r",
    approval_id: str = "approval",
) -> Claim:
    return service.reserve(scope=scope, receipt_id=receipt_id, approval_id=approval_id)


def change_first(step: MoveStep) -> MoveScope:
    return replace(SCOPE, steps=(step, SECOND))


def change_target(x: float) -> MoveScope:
    target = replace(FIRST.move.after, x_mil=x)
    return change_first(replace(FIRST, move=replace(FIRST.move, after=target)))


def test_equivalent_input_order_and_units() -> None:
    equivalent = replace(
        change_target(10.0),
        document_versions=(("sch", "2"), ("pcb", "1")),
        protected=frozenset(["D", "C"]),
    )
    assert move_digest(equivalent) == RECORD.approved_digest
    negative_zero = replace(FIRST.move.before, x_mil=-0.0)
    assert (
        move_digest(change_first(replace(FIRST, move=replace(FIRST.move, before=negative_zero))))
        == RECORD.approved_digest
    )


@pytest.mark.parametrize(
    "scope",
    [
        replace(SCOPE, schema_version="other"),
        replace(SCOPE, project="other"),
        replace(SCOPE, board="other"),
        replace(SCOPE, host_pcb="other", document_versions=(("other", "1"),)),
        replace(SCOPE, document_versions=(("pcb", "1"), ("sch", "3"))),
        replace(SCOPE, partition_digest="new"),
        replace(SCOPE, graph_digest="new"),
        replace(SCOPE, protected=frozenset({"C", "E"})),
        replace(SCOPE, steps=(SECOND, FIRST)),
        change_first(replace(FIRST, footprint_id="foreign")),
        change_first(replace(FIRST, primitive_id="other")),
        change_first(replace(FIRST, operation_key="other")),
        change_first(
            replace(FIRST, move=replace(FIRST.move, before=replace(FIRST.move.before, x_mil=2)))
        ),
        change_target(10.000001),
    ],
)
def test_changed_scope_does_not_consume_approval(database: Path, scope: MoveScope) -> None:
    service = gate(database)
    with pytest.raises(ValueError, match="APPROVAL_HASH_MISMATCH"):
        reserve(service, scope)
    with pytest.raises(KeyError):
        service.journal.lookup("r")
    assert reserve(service).fresh


@pytest.mark.parametrize(
    "scope",
    [
        replace(SCOPE, steps=()),
        replace(SCOPE, steps=(FIRST, FIRST)),
        replace(SCOPE, document_versions=(("pcb", "1"), ("pcb", "2"))),
        replace(SCOPE, document_versions=(("sch", "1"),)),
        replace(SCOPE, protected=frozenset({"A"})),
        replace(SCOPE, board=" "),
        change_target(float("nan")),
        change_target(float("inf")),
    ],
)
def test_invalid_plan_rejected_before_hash(scope: MoveScope) -> None:
    with pytest.raises(ValueError, match="PRECONDITION_FAILED"):
        move_digest(scope)


@pytest.mark.parametrize(
    "record",
    [
        None,
        replace(RECORD, approver=" "),
        replace(RECORD, approval_id="forged"),
        replace(RECORD, purpose="COMPENSATION"),
        replace(RECORD, purpose="PERSONAL_LIB_WRITE"),
        replace(RECORD, plan_id="other"),
        replace(RECORD, nonce=""),
        replace(RECORD, approved_at=START + timedelta(seconds=1)),
        replace(RECORD, expires_at=START),
        replace(RECORD, approved_at=START.replace(tzinfo=None)),
    ],
)
def test_invalid_authority(database: Path, record: Decision | None) -> None:
    with pytest.raises(ValueError, match="APPROVAL_MISSING_OR_INVALID"):
        reserve(gate(database, record))
    assert reserve(gate(database)).fresh


def test_no_default_authority(database: Path) -> None:
    with pytest.raises(ValueError, match="APPROVAL_MISSING_OR_INVALID"):
        reserve(MoveApprovalGate(Journal(database)))


def test_expiry_boundaries(database: Path) -> None:
    with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
        reserve(gate(database, replace(RECORD, consumed=True)))
    with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
        reserve(gate(database, now=END.astimezone(timezone(timedelta(hours=8)))))
    assert reserve(gate(database, now=END - timedelta(microseconds=1))).fresh


def test_expiry_checked_under_lock(database: Path) -> None:
    def clock() -> datetime:
        with closing(sqlite3.connect(database, timeout=0)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        return END

    with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
        reserve(replace(gate(database), clock=clock))
    assert reserve(gate(database)).fresh


def test_restart_nonce_or_approval_reuse(database: Path) -> None:
    assert reserve(gate(database)) == Claim("r", True)
    assert reserve(gate(database), receipt_id="repeat") == Claim("r", False)
    for changed in (replace(RECORD, nonce="new"), replace(RECORD, approval_id="new")):
        with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
            reserve(gate(database, changed), receipt_id="reuse", approval_id=changed.approval_id)
    assert RECORD.nonce.encode() not in database.read_bytes()
    assert RECORD.nonce not in repr(RECORD)


def test_approval_source_unavailable(database: Path) -> None:
    def unavailable(_: str) -> Decision:
        raise TimeoutError("可信来源暂不可读")

    service = replace(gate(database), trusted_lookup=unavailable)
    with pytest.raises(TimeoutError):
        reserve(service)
    with pytest.raises(KeyError):
        service.journal.lookup("r")
    assert reserve(gate(database)).fresh


def test_legacy_requests_are_readable_but_not_reissued(database: Path) -> None:
    assert reserve(gate(database)).fresh
    # 模拟旧版本的合成数据库，原表只有请求、目标和操作键。
    with closing(sqlite3.connect(database)) as db:
        db.execute("DROP TABLE approval_refs")
    service = gate(database)
    assert service.journal.lookup("r").plan_hash == RECORD.approved_digest
    with pytest.raises(ValueError, match="APPROVAL_EXPIRED_OR_CONSUMED"):
        reserve(service, receipt_id="new")
    unrelated = replace(RECORD, approval_id="new", nonce="different")
    with pytest.raises(ValueError, match="DUPLICATE_SUBMISSION_ACTIVE"):
        reserve(gate(database, unrelated), receipt_id="new", approval_id="new")
    with pytest.raises(KeyError):
        service.journal.lookup("new")


def test_approved_operation_order_is_used_for_recovery(database: Path) -> None:
    service = gate(database)
    owner = reserve(service)
    log = MoveLog(service.journal)
    assert log.inspect(owner.receipt_id).effects == ("import", "move:key1", "move:key2", "save")
    with pytest.raises(ValueError, match="副本绑定"):
        log.record(owner, "import", Event.INTENT, evidence=b"synthetic-import")
    assert not log.inspect(owner.receipt_id).events
    duplicate = reserve(gate(database), receipt_id="other")
    assert not duplicate.fresh and duplicate.writer is None
    assert MoveLog(Journal(database)).freeze(duplicate.receipt_id).frozen
    with pytest.raises(ValueError):
        log.record(owner, "import", Event.CONFIRMED, evidence=b"late")


def test_concurrent_distinct_receipt_numbers(database: Path) -> None:
    service = gate(database)
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda i: reserve(service, receipt_id=f"r-{i}"), range(16)))
    assert sum(c.fresh for c in claims) == 1
    assert len({c.receipt_id for c in claims}) == 1
    assert service.journal.lookup(claims[0].receipt_id).operation_keys == ("key1", "key2")
