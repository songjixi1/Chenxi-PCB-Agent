"""案例 A 的受控记录入口。只消费独立核验结果，不打开工程或调度写操作。"""

import json
import sqlite3
from dataclasses import asdict, dataclass
from hashlib import sha256

from .binding import Binding, CopyFacts, Inventory, bind_moves
from .journal import Claim, Journal
from .move_digest import MoveScope, move_digest
from .recovery import Event, _read, _record


def _baseline(scope: MoveScope, source: Inventory, known: frozenset[str]) -> bytes:
    if (
        source.project not in known
        or not all(p.strip() for p in known)
        or (source.project, source.board, source.host, source.graph_digest)
        != (scope.project, scope.board, scope.host_pcb, scope.graph_digest)
    ):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    if dict(scope.document_versions) != dict(source.versions):
        raise ValueError("DOCUMENT_VERSION_CONFLICT")
    members = {m.uid: m for m in source.members}
    if members.keys() != scope.protected | {s.move.uid for s in scope.steps}:
        raise ValueError("计划范围与基线不符")
    for step in scope.steps:
        member = members[step.move.uid]
        if (
            member.state.placement != step.move.before
            or member.state.locked is not False
            or member.state.routed is not False
            or member.primitive != step.primitive_id
            or member.footprint != step.footprint_id
        ):
            raise ValueError("计划目标与基线不符")
    objects = source.objects()
    data = {
        "plan": move_digest(scope),
        "known": sorted(known),
        "backup": source.archive_sha256,
        "members": [asdict(members[key]) for key in sorted(members)],
        "objects": sorted((o.document, o.kind, o.local_id) for o in objects),
    }
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _controlled(db: sqlite3.Connection, receipt: str, scope: MoveScope) -> None:
    row = db.execute(
        """SELECT r.digest FROM requests r JOIN move_control m
        ON r.receipt=m.receipt WHERE r.receipt=?""",
        (receipt,),
    ).fetchone()
    if row is None or row[0] != move_digest(scope):
        raise ValueError("APPROVAL_HASH_MISMATCH")


@dataclass(frozen=True, slots=True)
class MoveRun:
    journal: Journal

    def begin_import(
        self,
        claim: Claim,
        *,
        scope: MoveScope,
        source: Inventory,
        known_projects: frozenset[str],
        backup_readback: bytes,
    ) -> None:
        """先核对已落盘备份的读回内容，再登记不可重放的导入意图。"""
        if not backup_readback or sha256(backup_readback).hexdigest() != source.archive_sha256:
            raise ValueError("BACKUP_FAILED")
        evidence = _baseline(scope, source, known_projects)
        with self.journal._transaction() as db:
            _controlled(db, claim.receipt_id, scope)
            _record(db, claim, "import", Event.INTENT, evidence)

    def confirm_import(
        self,
        claim: Claim,
        *,
        scope: MoveScope,
        source: Inventory,
        known_projects: frozenset[str],
        imported_project: str | None,
        copy: Inventory | None,
        facts: CopyFacts | None,
    ) -> Binding:
        """先登记新副本占用。未知或核验失败也落盘冻结，不因异常回滚已有副作用的记录。"""
        receipt = claim.receipt_id
        with self.journal._transaction() as db:
            _controlled(db, receipt, scope)
            progress = _read(db, receipt)
            if progress.pending != "import":
                raise ValueError("未等待导入回执")
            try:
                if not imported_project or not imported_project.strip():
                    raise ValueError("WORKING_COPY_CREATE_UNKNOWN")
                if (
                    sha256(_baseline(scope, source, known_projects)).hexdigest()
                    != progress.events[0].evidence_digest
                ):
                    raise ValueError("导入基线不一致")
                if imported_project in known_projects:
                    raise ValueError("PROJECT_IDENTITY_MISMATCH")
                try:
                    db.execute("INSERT INTO targets VALUES (?,?)", (imported_project, receipt))
                    db.execute(
                        "UPDATE move_control SET copy_project=? WHERE receipt=?",
                        (imported_project, receipt),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("DUPLICATE_SUBMISSION_ACTIVE") from exc
                if copy is None or facts is None:
                    raise ValueError("WORKING_COPY_UNVERIFIED")
                binding = bind_moves(
                    scope=scope,
                    source=source,
                    copy=copy,
                    facts=facts,
                    known_projects=known_projects,
                    imported_project=imported_project,
                )
            except ValueError as exc:
                failure = str(exc)
                event = (
                    Event.TIMEOUT_UNKNOWN
                    if failure == "WORKING_COPY_CREATE_UNKNOWN"
                    else Event.VERIFY_FAILED
                )
                _record(db, claim, "import", event, failure.encode())
            else:
                evidence = binding.evidence()
                db.execute("UPDATE move_control SET binding=? WHERE receipt=?", (evidence, receipt))
                _record(db, claim, "import", Event.CONFIRMED, evidence)
                return binding
        raise ValueError(failure)

    def binding_evidence(self, receipt: str) -> bytes:
        """重启后只读取已核验的副本绑定，并与导入事件交叉校验。"""
        with self.journal._reader() as db:
            row = db.execute(
                "SELECT binding FROM move_control WHERE receipt=?", (receipt,)
            ).fetchone()
            if row is None or not isinstance(row[0], bytes):
                raise KeyError("无已核验的副本绑定")
            data: bytes = row[0]
            events = _read(db, receipt).events
            if (
                len(events) < 2
                or events[1].event != Event.CONFIRMED
                or events[1].effect != "import"
                or events[1].evidence_digest != sha256(data).hexdigest()
            ):
                raise ValueError("副本绑定与事件记录不一致")
            return data
