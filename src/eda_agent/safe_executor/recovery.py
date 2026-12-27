"""案例 A 的持久进度记录。无适配器调用，恢复入口只核实副作用，绝不重放。"""

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest

from .guards import Effect, after_reconciliation
from .journal import Claim, Journal


class Event(StrEnum):
    INTENT = "INTENT"
    CONFIRMED = "CONFIRMED"
    TIMEOUT_UNKNOWN = "TIMEOUT_UNKNOWN"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    VERIFY_FAILED = "VERIFY_FAILED"
    FROZEN = "FROZEN"
    APPLIED = "APPLIED"
    NOT_APPLIED = "NOT_APPLIED"
    INDETERMINATE = "INDETERMINATE"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    FAILED_SAFE = "FAILED_SAFE"
    VERIFY_READBACK = "VERIFY_READBACK"
    COMPLETED = "COMPLETED"


@dataclass(frozen=True, slots=True)
class Entry:
    effect: str
    event: Event
    evidence_digest: str
    recorded_at: str


@dataclass(frozen=True, slots=True)
class Progress:
    effects: tuple[str, ...]
    events: tuple[Entry, ...]

    @property
    def frozen(self) -> bool:
        return any(e.event not in (Event.INTENT, Event.CONFIRMED) for e in self.events)

    @property
    def pending(self) -> str | None:
        if self.events and self.events[-1].event == Event.INTENT:
            return self.events[-1].effect
        return None

    @property
    def recovery_action(self) -> Event:
        """中断时最后一条若只是发送意图，必须按结果未知处理。"""
        if self.pending is not None:
            return Event.TIMEOUT_UNKNOWN
        if self.frozen:
            return self.events[-1].event
        if len(self.events) == 2 * len(self.effects):
            return Event.VERIFY_READBACK
        return Event.FROZEN


def _read(db: sqlite3.Connection, receipt: str) -> Progress:
    row = db.execute(
        """SELECT r.operations FROM requests r
                      JOIN move_runs m ON r.receipt=m.receipt WHERE r.receipt=?""",
        (receipt,),
    ).fetchone()
    if row is None:
        raise KeyError("未找到具有移动进度记录的回执")
    keys = json.loads(row[0])
    effects = ("import", *(f"move:{key}" for key in keys), "save")
    rows = db.execute(
        """SELECT ordinal,effect,event,evidence_digest,recorded_at FROM move_events
                       WHERE receipt=? ORDER BY ordinal""",
        (receipt,),
    )
    entries = []
    for expected, (ordinal, effect, event, digest, recorded_at) in enumerate(rows):
        if ordinal != expected:
            raise ValueError("进度记录不连续")
        entries.append(Entry(effect, Event(event), digest, recorded_at))
    if entries and entries[0].effect == "bind_existing":
        effects = ("bind_existing", *effects[1:])
    return Progress(effects, tuple(entries))


def _append(
    db: sqlite3.Connection, receipt: str, ordinal: int, effect: str, event: Event, evidence: bytes
) -> None:
    if not evidence:
        raise ValueError("缺少证据")
    db.execute(
        """INSERT INTO move_events
                (receipt,ordinal,effect,event,evidence_digest,recorded_at) VALUES(?,?,?,?,?,?)""",
        (
            receipt,
            ordinal,
            effect,
            event.value,
            sha256(evidence).hexdigest(),
            datetime.now(UTC).isoformat(),
        ),
    )


def _writer(db: sqlite3.Connection, claim: Claim) -> None:
    if not claim.fresh or not claim.writer:
        raise ValueError("禁止重复提交")
    receipt = claim.receipt_id
    row = db.execute("SELECT writer_hash FROM move_runs WHERE receipt=?", (receipt,)).fetchone()
    if row is None or not compare_digest(row[0], sha256(claim.writer.encode()).hexdigest()):
        raise ValueError("进度登记身份不符")


def _record(
    db: sqlite3.Connection, claim: Claim, effect: str, event: Event, evidence: bytes
) -> None:
    _writer(db, claim)
    receipt = claim.receipt_id
    progress = _read(db, receipt)
    index = len(progress.events)
    if progress.frozen or index >= 2 * len(progress.effects):
        raise ValueError("当前回执禁止继续写入")
    if effect != progress.effects[index // 2]:
        raise ValueError("副作用顺序或范围不符")
    if progress.pending is None:
        if event is not Event.INTENT:
            raise ValueError("尚未登记发送意图")
    elif event not in (
        Event.CONFIRMED,
        Event.TIMEOUT_UNKNOWN,
        Event.PARTIAL_FAILURE,
        Event.VERIFY_FAILED,
    ):
        raise ValueError("上一步结果未确认")
    _append(db, receipt, index, effect, event, evidence)


class MoveLog:
    """一批移动以建副本开始、保存结束。确认记录须基于实际独立读回，不能用外层成功替代。"""

    def __init__(self, journal: Journal) -> None:
        self._journal = journal

    def inspect(self, receipt: str) -> Progress:
        with self._journal._reader() as db:
            return _read(db, receipt)

    def record(self, claim: Claim, effect: str, event: Event, *, evidence: bytes) -> None:
        """发送意图先落盘。未确认、顺序不符或已冻结时拒绝登记下一步。"""
        with self._journal._transaction() as db:
            controlled = db.execute(
                "SELECT 1 FROM move_control WHERE receipt=?", (claim.receipt_id,)
            ).fetchone()
            if controlled and event in (Event.CONFIRMED, Event.INTENT):
                raise ValueError("已审批移动必须通过副本绑定与逐步核验")
            _record(db, claim, effect, event, evidence)

    def freeze(self, receipt: str) -> Progress:
        """原子冻结进度。返回后开始对账，迟到的旧进程也不能继续登记。"""
        with self._journal._transaction() as db:
            progress = _read(db, receipt)
            if (
                progress.events
                and progress.events[-1].event == Event.VERIFY_FAILED
                and not progress.events[-1].effect
            ):
                return progress
            if progress.events and progress.events[-1].event in (
                Event.COMPLETED,
                Event.FROZEN,
                Event.MANUAL_REVIEW,
                Event.FAILED_SAFE,
                Event.VERIFY_READBACK,
            ):
                return progress
            ordinal = len(progress.events)
            if progress.pending is not None:
                _append(
                    db, receipt, ordinal, progress.pending, Event.TIMEOUT_UNKNOWN, b"interrupted"
                )
                ordinal += 1
            _append(db, receipt, ordinal, "", Event.FROZEN, b"reconciliation")
            return _read(db, receipt)

    def reconcile(
        self,
        receipt: str,
        observations: Iterable[Effect],
        *,
        residual_effects: bool | None,
        evidence: bytes,
    ) -> Event:
        """只记录外部只读核验所得的事实。记录与既有证据冲突时转人工，绝不宣告完成。"""
        checks = tuple(observations)
        with self._journal._transaction() as db:
            progress = _read(db, receipt)
            if not progress.events or progress.events[-1].event is not Event.FROZEN:
                raise ValueError("须先冻结回执或对账已结束")
            required = frozenset(progress.effects)
            if any(c.key not in required for c in checks):
                raise ValueError("对账范围与请求不符")
            verdict = Event(
                after_reconciliation(required, checks, residual_effects=residual_effects)
            )
            started = {e.effect for e in progress.events if e.event == Event.INTENT}
            confirmed = {e.effect for e in progress.events if e.event == Event.CONFIRMED}
            if (verdict == Event.VERIFY_READBACK and started != required) or (
                verdict == Event.FAILED_SAFE and confirmed
            ):
                verdict = Event.MANUAL_REVIEW
            if any(
                e.event in (Event.PARTIAL_FAILURE, Event.VERIFY_FAILED) for e in progress.events
            ):
                verdict = Event.MANUAL_REVIEW
            if verdict == Event.FAILED_SAFE:
                db.execute("DELETE FROM targets WHERE receipt=?", (receipt,))
            ordinal = len(progress.events)
            for item in checks:
                if item.state not in ("APPLIED", "NOT_APPLIED", "INDETERMINATE"):
                    raise ValueError("未知对账状态")
                state = (
                    Event.INDETERMINATE if item.may_arrive_late is not False else Event(item.state)
                )
                _append(db, receipt, ordinal, item.key, state, evidence)
                ordinal += 1
            _append(db, receipt, ordinal, "", verdict, evidence)
            if residual_effects is not None and type(residual_effects) is not bool:
                raise ValueError("残留副作用证据无效")
            db.execute(
                "INSERT INTO reconciliation VALUES (?,?,?,?)",
                (receipt, ordinal, residual_effects, sha256(evidence).hexdigest()),
            )
            return verdict
