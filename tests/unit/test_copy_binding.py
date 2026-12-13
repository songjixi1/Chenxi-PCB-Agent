"""仅记录合成导入与独立证据，无客户端调用。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from eda_agent.safe_executor.approval import Decision, MoveApprovalGate
from eda_agent.safe_executor.binding import Binding, CopyFacts, Inventory, Member, bind_moves
from eda_agent.safe_executor.execution import MoveRun
from eda_agent.safe_executor.guards import Alignment, Scope
from eda_agent.safe_executor.journal import Claim, Journal
from eda_agent.safe_executor.move_digest import MoveScope, MoveStep, move_digest
from eda_agent.safe_executor.move_preflight import LiveState, Move, Placement
from eda_agent.safe_executor.recovery import Event, MoveLog

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ARCHIVE = b"synthetic backup"
KNOWN = frozenset({"source", "history"})
A = Placement(10, 20, "Top", 0)
B = Placement(30, 40, "Bottom", 90)
STEP = MoveStep("op", "key", "part", "fp", Move("a", A, replace(A, x_mil=50)))
PLAN = MoveScope(
    "test",
    "plan",
    "source",
    "board",
    "pcb",
    (("pcb", "1"), ("sch", "2")),
    "left",
    "partition",
    frozenset({"b"}),
    (STEP,),
)


def inventory(project: str, suffix: str) -> Inventory:
    def item(uid: str, part: str, placement: Placement) -> Member:
        return Member(
            uid + suffix,
            "sch" + suffix,
            "instance-" + uid + suffix,
            part + suffix,
            "device" + suffix,
            "fp" + suffix,
            LiveState(placement, uid == "b", False),
        )

    return Inventory(
        project,
        "board" + suffix,
        "pcb" + suffix,
        "HOST_PCB",
        (("pcb" + suffix, "1" if project != "copy" else "7"), ("sch" + suffix, "2")),
        "right" if project == "copy" else "left",
        sha256(ARCHIVE + suffix.encode()).hexdigest(),
        (item("a", "part", A), item("b", "protected", B)),
        frozenset({Scope(project, "pcb" + suffix, "PAD", "pad" + suffix)}),
        True,
    )


SOURCE = inventory("source", "")
COPY = inventory("copy", "-new")


def report(left: Inventory = SOURCE, right: Inventory = COPY) -> CopyFacts:
    def ordered(inv: Inventory) -> list[Scope]:
        return sorted(inv.objects(), key=lambda o: (o.document, o.kind, o.local_id))

    return CopyFacts(
        "diff",
        "COPY_VERIFICATION",
        left.graph_digest,
        right.graph_digest,
        True,
        True,
        False,
        tuple(Alignment(a, b, True) for a, b in zip(ordered(left), ordered(right), strict=True)),
    )


def bind(
    copy: Inventory = COPY,
    facts: CopyFacts | None = None,
    source: Inventory = SOURCE,
    imported: str | None = "copy",
) -> Binding:
    return bind_moves(
        scope=PLAN,
        source=source,
        copy=copy,
        known_projects=KNOWN,
        imported_project=imported,
        facts=facts or report(),
    )


def test_binding_preserves_source_plan() -> None:
    binding = bind()
    assert binding.preservation == "REMAPPED"
    assert binding.plan_hash == move_digest(PLAN) and binding.plan_id == "plan"
    assert binding.copy_versions == COPY.versions
    assert binding.targets[0].operation == "op" and binding.targets[1].operation is None
    assert binding.targets[0].copy.primitive == "part-new"
    assert binding.targets[0].source.primitive == STEP.primitive_id
    preserved = replace(inventory("copy", ""), graph_digest=SOURCE.graph_digest)
    assert bind(preserved, report(right=preserved)).preservation == "VERIFIED_PRESERVED"
    assert (
        binding.digest == bind(facts=replace(report(), alignments=report().alignments[::-1])).digest
    )


@pytest.mark.parametrize(
    "facts",
    [
        replace(report(), purpose="EXECUTION_READBACK"),
        replace(report(), source_graph="stale"),
        replace(report(), copy_graph="stale"),
        replace(report(), design_equivalent=None),
        replace(report(), unexpected_changes=True),
        replace(report(), evidence_complete=False),
        replace(report(), report_id=""),
        replace(report(), alignments=report().alignments[:-1]),
        replace(report(), alignments=report().alignments * 2),
    ],
)
def test_bad_diff(facts: CopyFacts) -> None:
    with pytest.raises(ValueError, match="UNVERIFIED"):
        bind(facts=facts)


@pytest.mark.parametrize(
    "copy",
    [
        replace(COPY, host_kind="CBB_PCB_DEF"),
        replace(COPY, versions=COPY.versions[:1]),
        replace(COPY, complete=False),
        replace(COPY, additional=frozenset()),
        replace(COPY, archive_sha256="bad"),
        replace(COPY, members=COPY.members * 2),
        replace(
            COPY,
            members=(COPY.members[0], replace(COPY.members[1], state=LiveState(A, True, False))),
        ),
        replace(
            COPY,
            members=(COPY.members[0], replace(COPY.members[1], state=LiveState(B, None, False))),
        ),
    ],
)
def test_invalid_inventory(copy: Inventory) -> None:
    with pytest.raises(ValueError):
        bind(copy)


def test_bijection_that_swaps_components() -> None:
    rows = list(report().alignments)
    i, j = [i for i, pair in enumerate(rows) if pair.source.kind == "INSTANCE"]
    rows[i], rows[j] = replace(rows[i], copy=rows[j].copy), replace(rows[j], copy=rows[i].copy)
    with pytest.raises(ValueError, match="引用"):
        bind(facts=replace(report(), alignments=tuple(rows)))


@pytest.mark.parametrize("imported", [None, "", "source", "history", "unrelated"])
def test_missing_or_unrelated_project(imported: str | None) -> None:
    with pytest.raises(ValueError):
        bind(imported=imported)


def reserve(db: Path, plan: MoveScope = PLAN) -> tuple[MoveRun, Claim]:
    journal = Journal(db)
    decision = Decision(
        "approval-" + plan.project,
        "PLAN_EXECUTION",
        "synthetic",
        plan.plan_id,
        move_digest(plan),
        NOW,
        NOW + timedelta(minutes=5),
        False,
        "test-only-" + plan.project,
    )
    service = MoveApprovalGate(journal, lambda _: decision, lambda: NOW)
    claim = service.reserve(scope=plan, receipt_id=plan.project, approval_id=decision.approval_id)
    return MoveRun(journal), claim


def begin(run: MoveRun, claim: Claim, backup: bytes = ARCHIVE) -> None:
    run.begin_import(claim, scope=PLAN, source=SOURCE, known_projects=KNOWN, backup_readback=backup)


def confirm(
    run: MoveRun, claim: Claim, project: str | None = "copy", facts: CopyFacts | None = None
) -> Binding:
    return run.confirm_import(
        claim,
        scope=PLAN,
        source=SOURCE,
        known_projects=KNOWN,
        imported_project=project,
        copy=COPY,
        facts=facts or report(),
    )


def test_restart_and_replay(tmp_path: Path) -> None:
    db = tmp_path / "副本.db"
    run, claim = reserve(db)
    log = MoveLog(run.journal)
    with pytest.raises(ValueError, match="BACKUP"):
        begin(run, claim, b"other")
    assert not log.inspect("source").events
    begin(run, claim)
    with pytest.raises(ValueError):
        log.record(claim, "import", Event.CONFIRMED, evidence=b"unsupported")
    binding = confirm(run, claim)
    restored, dup = reserve(db)
    assert not dup.fresh
    evidence = restored.binding_evidence("source")
    assert evidence == binding.evidence() and json.loads(evidence)["plan_hash"] == move_digest(PLAN)
    assert ARCHIVE not in db.read_bytes()
    for owner in (claim, dup):
        with pytest.raises(ValueError):
            confirm(run, owner)
        with pytest.raises(ValueError):
            log.record(owner, "move:key", Event.INTENT, evidence=b"unsupported")


@pytest.mark.parametrize(
    ("unknown", "status"), [(True, Event.TIMEOUT_UNKNOWN), (False, Event.VERIFY_FAILED)]
)
def test_rejected_import_stays_frozen(tmp_path: Path, unknown: bool, status: Event) -> None:
    db = tmp_path / "reject.db"
    run, claim = reserve(db)
    begin(run, claim)
    with pytest.raises(ValueError):
        confirm(run, claim, None if unknown else "copy", replace(report(), design_equivalent=False))
    reopened = MoveRun(Journal(db))
    assert MoveLog(reopened.journal).inspect("source").recovery_action == status
    with pytest.raises(KeyError):
        reopened.binding_evidence("source")
    with pytest.raises(ValueError):
        confirm(run, claim)


def test_wrong_writer_cannot_take_copy(tmp_path: Path) -> None:
    run, claim = reserve(tmp_path / "ledger.db")
    begin(run, claim)
    with pytest.raises(ValueError, match="身份"):
        confirm(run, replace(claim, writer="fake"))
    assert confirm(run, claim).copy_project == "copy"


def test_contending_imports(tmp_path: Path) -> None:
    db = tmp_path / "并发.db"

    def attempt(project: str) -> bool:
        plan = replace(PLAN, project=project, steps=(replace(STEP, operation_key=project),))
        run, claim = reserve(db, plan)
        source = inventory(project, "")
        known = frozenset({"s1", "s2"})
        run.begin_import(
            claim, scope=plan, source=source, known_projects=known, backup_readback=ARCHIVE
        )
        try:
            run.confirm_import(
                claim,
                scope=plan,
                source=source,
                known_projects=known,
                imported_project="copy",
                copy=COPY,
                facts=report(left=source),
            )
        except ValueError as exc:
            assert str(exc) == "DUPLICATE_SUBMISSION_ACTIVE"
            assert MoveLog(run.journal).inspect(project).recovery_action == Event.VERIFY_FAILED
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(attempt, ("s1", "s2"))) == 1


def test_reopen_pending_import_has_no_new_writer(tmp_path: Path) -> None:
    db = tmp_path / "pending.db"
    run, claim = reserve(db)
    begin(run, claim)
    second, duplicate = reserve(db)
    progress = MoveLog(second.journal).inspect("source")
    assert progress.pending == "import" and progress.recovery_action == Event.TIMEOUT_UNKNOWN
    assert duplicate.writer is None
    with pytest.raises(ValueError):
        confirm(second, duplicate)
    MoveLog(second.journal).freeze("source")
    with pytest.raises(ValueError):
        confirm(run, claim)
    with pytest.raises(KeyError):
        run.binding_evidence("source")


def test_inventory_changed_after_backup(tmp_path: Path) -> None:
    run, claim = reserve(tmp_path / "baseline.db")
    begin(run, claim)
    with pytest.raises(ValueError, match="基线"):
        run.confirm_import(
            claim,
            scope=PLAN,
            source=SOURCE,
            known_projects=KNOWN | {"other"},
            imported_project="copy",
            copy=COPY,
            facts=report(),
        )
    assert MoveLog(run.journal).inspect("source").recovery_action == Event.VERIFY_FAILED
