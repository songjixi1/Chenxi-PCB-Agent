"""移动补偿前的只读核查。只输出历史事实和阻断原因，不生成反向指令或代签审批。"""

import sqlite3
from dataclasses import asdict, dataclass
from typing import Final

from .binding import Inventory
from .move_preflight import Placement
from .recovery import Event, Progress
from .step_log import Steps, _bound, _load, _verify_inventory

# 已在隔离副本完成两轮独立真实往返验证（T4/T5/T6 与 Round 2，含独立重开、GraphDiff、原生 DRC 及源板零改动）并获用户批准晋级。
# 仅限受限 PCB_MOVE_COMPONENT（未锁定、未布线、同板面同角度平移），仍须独立二次审批且禁止递归补偿，禁止从请求读取。
_VERIFIED_REVERSIBLE: Final[frozenset[str]] = frozenset({"PCB_MOVE_COMPONENT"})


@dataclass(frozen=True, slots=True)
class ForwardChange:
    operation_id: str
    copy_uid: str
    observed_before: Placement
    observed_after: Placement
    before_proof: str
    after_proof: str


@dataclass(frozen=True, slots=True)
class CompensationReview:
    origin_receipt: str
    binding_digest: str
    copy_project: str
    current_versions: tuple[tuple[str, str], ...]
    # 仅为审计顺序，不代表可执行操作列表。
    history_in_reverse: tuple[ForwardChange, ...]
    protected_copy_uids: frozenset[str]
    blockers: frozenset[str]


def _observed(snapshot: dict[str, object], uid: str) -> Placement:
    rows = snapshot.get("members")
    if not isinstance(rows, list):
        raise ValueError("缺少成员读回")
    matches = [row for row in rows if isinstance(row, dict) and row.get("uid") == uid]
    if len(matches) != 1:
        raise ValueError("缺少唯一成员读回")
    state = matches[0].get("state")
    if (
        not isinstance(state, dict)
        or state.get("locked") is not False
        or state.get("routed") is not False
    ):
        raise ValueError("非可核实的平移")
    p = state.get("placement")
    if not isinstance(p, dict):
        raise ValueError("缺少位置")
    try:
        position = Placement(p["x_mil"], p["y_mil"], p["side"], p["angle"])
    except KeyError as exc:
        raise ValueError("缺少位置") from exc
    if not position.valid():
        raise ValueError("位置无效")
    return position


def _states(db: sqlite3.Connection, receipt: str, progress: Progress) -> dict[str, Event]:
    row = db.execute(
        "SELECT ordinal,residual,evidence_digest FROM reconciliation WHERE receipt=?", (receipt,)
    ).fetchone()
    if (
        not row
        or row[0] != len(progress.events) - 1
        or progress.recovery_action != Event.MANUAL_REVIEW
    ):
        raise ValueError("没有已对账的异常回执")
    if row[1] != 0 or row[2] != progress.events[-1].evidence_digest:
        raise ValueError("残留副作用未排除或对账证据不一致")
    offset = row[0] - len(progress.effects)
    if offset < 1 or progress.events[offset - 1].event != Event.FROZEN:
        raise ValueError("对账范围不完整")
    states: dict[str, Event] = {}
    for entry in progress.events[offset : row[0]]:
        if entry.event not in (Event.APPLIED, Event.NOT_APPLIED) or entry.evidence_digest != row[2]:
            raise ValueError("存在迟到或未确认结果")
        states[entry.effect] = entry.event
    if set(states) != set(progress.effects):
        raise ValueError("对账范围重复或缺失")
    started = {e.effect for e in progress.events if e.event == Event.INTENT}
    confirmed = {e.effect for e in progress.events if e.event == Event.CONFIRMED}
    applied = {key for key, event in states.items() if event == Event.APPLIED}
    if not confirmed <= applied <= started:
        raise ValueError("对账状态与历史事件冲突")
    return states


def review_compensation(steps: Steps, receipt: str, *, current: Inventory) -> CompensationReview:
    """重查源回执、对账覆盖、实际写前写后证据和当前副本。拒绝未验证的可逆性。"""
    scope, binding = steps.scope, steps.binding
    blockers: set[str] = set()
    history: list[ForwardChange] = []
    if "PCB_MOVE_COMPONENT" not in _VERIFIED_REVERSIBLE:
        blockers.add("COMPENSATION_NOT_ALLOWED")
    with steps.journal._reader() as db:
        progress = _bound(db, receipt, scope, binding)
        try:
            states = _states(db, receipt, progress)
        except ValueError as exc:
            blockers.add(str(exc))
            states = {}
        targets = {t.operation: t.copy.uid for t in binding.targets if t.operation}
        last: dict[str, object] | None = None
        count = 0
        for i, step in enumerate(scope.steps):
            effect = "move:" + step.operation_key
            if states.get(effect) != Event.APPLIED:
                continue
            if i != count:
                blockers.add("存在非连续生效操作")
            count += 1
            ordinal = 2 * (i + 1)
            uid = targets[step.operation_id]
            try:
                if (
                    progress.events[ordinal].event != Event.INTENT
                    or progress.events[ordinal + 1].event != Event.CONFIRMED
                    or progress.events[ordinal].effect != effect
                    or progress.events[ordinal + 1].effect != effect
                ):
                    raise ValueError("缺少独立写前或写后读回")
                before = _load(db, receipt, progress, ordinal)
                after = _load(db, receipt, progress, ordinal + 1)
                left, right = before.get("state"), after.get("state")
                if (
                    before.get("binding") != binding.digest
                    or not isinstance(left, dict)
                    or not isinstance(right, dict)
                    or (last is not None and left != last)
                ):
                    raise ValueError("操作证据不连续")
                change = ForwardChange(
                    step.operation_id,
                    uid,
                    _observed(left, uid),
                    _observed(right, uid),
                    progress.events[ordinal].evidence_digest,
                    progress.events[ordinal + 1].evidence_digest,
                )
                history.append(change)
                last = right
            except (ValueError, IndexError):
                blockers.add("COMPENSATION_INCOMPLETE")
        if not history:
            blockers.add("无已核实的生效移动")
        if last is not None:
            try:
                _verify_inventory(scope, binding, current, count)
                if (
                    last.get("versions") != dict(current.versions)
                    or last.get("graph") != current.graph_digest
                    or last.get("members")
                    != [asdict(m) for m in sorted(current.members, key=lambda m: m.uid)]
                ):
                    blockers.add("COMPENSATION_DRIFT_DETECTED")
            except ValueError:
                blockers.add("COMPENSATION_DRIFT_DETECTED")
    protected = frozenset(t.copy.uid for t in binding.targets) - {h.copy_uid for h in history}
    return CompensationReview(
        receipt,
        binding.digest,
        binding.copy_project,
        tuple(sorted(current.versions)),
        tuple(reversed(history)),
        protected,
        frozenset(blockers),
    )
