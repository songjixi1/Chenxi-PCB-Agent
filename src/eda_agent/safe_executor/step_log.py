"""已绑定副本的逐步状态记录。只校验实读证据，不调用 EDA 或生成脚本。"""

import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from hashlib import sha256

from .binding import Binding, Inventory
from .execution import _controlled
from .journal import Claim, Journal
from .move_digest import MoveScope
from .recovery import Event, Progress, _append, _read, _record, _writer


@dataclass(frozen=True, slots=True)
class Result:
    transport_ok: bool
    business_ok: bool
    # 保存前一致性屏障与保存回执单独核实，不能用外层成功代替。
    consistent: bool | None = None
    saved: bool | None = None


def _bound(db: sqlite3.Connection, receipt: str, scope: MoveScope, binding: Binding) -> Progress:
    _controlled(db, receipt, scope)
    row = db.execute(
        """SELECT binding,copy_project FROM move_control WHERE receipt=?""", (receipt,)
    ).fetchone()
    progress = _read(db, receipt)
    if (
        not row
        or row != (binding.evidence(), binding.copy_project)
        or len(progress.events) < 2
        or progress.events[1].event != Event.CONFIRMED
        or progress.events[1].evidence_digest != binding.digest
    ):
        raise ValueError("副本绑定与已登记证据不符")
    return progress


def _pack(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _proof(db: sqlite3.Connection, receipt: str, ordinal: int, data: bytes) -> None:
    db.execute("INSERT INTO move_proofs VALUES (?,?,?)", (receipt, ordinal, data))


def _load(
    db: sqlite3.Connection, receipt: str, progress: Progress, ordinal: int
) -> dict[str, object]:
    row = db.execute(
        "SELECT payload FROM move_proofs WHERE receipt=? AND ordinal=?", (receipt, ordinal)
    ).fetchone()
    if not row or sha256(row[0]).hexdigest() != progress.events[ordinal].evidence_digest:
        raise ValueError("步骤证据缺失或不符")
    data = json.loads(row[0])
    if not isinstance(data, dict):
        raise ValueError("步骤证据格式不符")
    return data


def _verify_inventory(
    scope: MoveScope, binding: Binding, current: Inventory, completed: int
) -> None:
    if (current.project, current.board, current.host) != (
        binding.copy_project,
        binding.copy_board,
        binding.copy_host,
    ) or current.objects() != frozenset(a.copy for a in binding.mappings):
        raise ValueError("副本身份或对象全集漂移")
    versions = dict(current.versions)
    if any(versions.get(d) != v for d, v in binding.copy_versions if d != binding.copy_host):
        raise ValueError("非目标文档版本漂移")
    moved = {step.operation_id: step.move.after for step in scope.steps[:completed]}
    members = {m.uid: m for m in current.members}
    for target in binding.targets:
        expected = target.copy
        item = members.get(expected.uid)
        if item is None or replace(item, state=expected.state) != expected:
            raise ValueError("副本引用漂移")
        if target.operation not in moved:
            if item.state != expected.state:
                raise ValueError("非目标对象或写前状态漂移")
            continue
        end = moved[target.operation]
        actual = item.state.placement
        if (
            item.state != replace(expected.state, placement=actual)
            or (actual.side, actual.angle) != (end.side, end.angle)
            or any(
                abs(Fraction(str(a)) - Fraction(str(b))) > Fraction(1, 10000)
                for a, b in ((actual.x_mil, end.x_mil), (actual.y_mil, end.y_mil))
            )
        ):
            raise ValueError("目标读回漂移")


def _snapshot(current: Inventory, session: str) -> dict[str, object]:
    if not session.strip():
        raise ValueError("缺少会话证据")
    return {
        "session": sha256(session.encode()).hexdigest(),
        "versions": dict(current.versions),
        "graph": current.graph_digest,
        "members": [asdict(m) for m in sorted(current.members, key=lambda m: m.uid)],
    }


@dataclass(frozen=True, slots=True)
class Steps:
    journal: Journal
    scope: MoveScope
    binding: Binding

    def begin(
        self,
        claim: Claim,
        effect: str,
        *,
        before: Inventory,
        session: str,
        barrier_ready: bool | None = None,
    ) -> None:
        """临写前逐次读取副本。只在记录提交成功后才可进入该步，重启无续写凭据。"""
        receipt = claim.receipt_id
        with self.journal._transaction() as db:
            _writer(db, claim)
            progress = _bound(db, receipt, self.scope, self.binding)
            ordinal = len(progress.events)
            if (
                progress.pending
                or progress.frozen
                or ordinal // 2 >= len(progress.effects)
                or progress.effects[ordinal // 2] != effect
            ):
                raise ValueError("移动步骤顺序或状态不符")
            try:
                _verify_inventory(self.scope, self.binding, before, ordinal // 2 - 1)
                snapshot = _snapshot(before, session)
                if ordinal == 2:
                    if (
                        dict(self.binding.copy_versions) != dict(before.versions)
                        or self.binding.copy_graph != before.graph_digest
                    ):
                        raise ValueError("副本版本或设计摘要漂移")
                else:
                    previous = _load(db, receipt, progress, ordinal - 1)
                    if previous["state"] != snapshot:
                        raise ValueError("与上一步读回不一致")
            except ValueError as exc:
                error = str(exc)
                _append(db, receipt, ordinal, effect, Event.VERIFY_FAILED, error.encode())
            else:
                if effect == "save" and barrier_ready is not True:
                    _append(db, receipt, ordinal, effect, Event.TIMEOUT_UNKNOWN, b"BARRIER_TIMEOUT")
                    error = "BARRIER_TIMEOUT"
                else:
                    data = _pack(
                        {
                            "state": snapshot,
                            "binding": self.binding.digest,
                            "effect": effect,
                            "barrier_ready": barrier_ready,
                        }
                    )
                    _record(db, claim, effect, Event.INTENT, data)
                    _proof(db, receipt, ordinal, data)
                    return
        raise ValueError(error)

    def confirm(
        self, claim: Claim, effect: str, *, after: Inventory | None, session: str, result: Result
    ) -> Event:
        """确认必须有独立读回，未知结果停止调度。保存时还要求屏障和保存均确认。"""
        receipt = claim.receipt_id
        with self.journal._transaction() as db:
            progress = _bound(db, receipt, self.scope, self.binding)
            if progress.pending != effect:
                raise ValueError("非当前待确认步骤")
            ordinal = len(progress.events)
            previous = _load(db, receipt, progress, ordinal - 1)
            payload: dict[str, object] = {"effect": effect, "result": asdict(result)}
            if (
                result.transport_ok is not True
                or after is None
                or (effect == "save" and (result.consistent is not True or result.saved is None))
            ):
                event = Event.TIMEOUT_UNKNOWN
            elif result.business_ok is not True or (effect == "save" and result.saved is not True):
                event = Event.PARTIAL_FAILURE
            else:
                try:
                    _verify_inventory(self.scope, self.binding, after, ordinal // 2)
                    snapshot = _snapshot(after, session)
                    prior = previous["state"]
                    if not isinstance(prior, dict) or prior["session"] != snapshot["session"]:
                        raise ValueError("写入会话变化")
                    if effect == "save" and (
                        (
                            prior["graph"] != snapshot["graph"]
                            and prior["graph"] != self.binding.copy_graph
                        )
                        or prior["members"] != snapshot["members"]
                    ):
                        raise ValueError("保存时设计变化")
                    payload["state"] = snapshot
                    event = Event.CONFIRMED
                except ValueError as exc:
                    payload["error"] = str(exc)
                    event = Event.VERIFY_FAILED
            data = _pack(payload)
            _record(db, claim, effect, event, data)
            _proof(db, receipt, ordinal, data)
            return event
