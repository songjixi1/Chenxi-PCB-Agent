"""按已登记范围独立裁定案例 A 读回。图差异只提供客观事实，不能自行指定终态。"""

from dataclasses import asdict, dataclass
from hashlib import sha256

from .binding import Binding, Inventory
from .readback import CheckKey, Observation, OnlineEvidence, Readback, readback_blockers
from .recovery import Event, _append
from .step_log import Steps, _bound, _load, _pack, _proof, _verify_inventory


@dataclass(frozen=True, slots=True)
class FinalEvidence:
    report_id: str
    copy_project: str
    before_graph: str
    after_graph: str
    original_project: str
    original_graph: str
    reopened_session: str
    online: OnlineEvidence
    facts: Readback
    checks: tuple[Observation, ...]


def expectations(binding: Binding) -> frozenset[CheckKey]:
    """移动与保护范围均从已核验的绑定派生，不能由实测通过项反推。"""
    required = {
        CheckKey("board", binding.copy_host, "HOST_PCB", binding.copy_board, field)
        for field in ("networks", "routing", "outline", "coverage")
    }
    for target in binding.targets:
        for field in ("placement", "identity", "pads", "locked"):
            required.add(
                CheckKey(
                    target.operation or "protect",
                    binding.copy_host,
                    "COMPONENT",
                    target.copy.primitive,
                    field,
                )
            )
    return frozenset(required)


def finish(steps: Steps, receipt: str, *, reopened: Inventory, evidence: FinalEvidence) -> Event:
    """允许重启后复验，终态只写一次。证据不足不解除占用，结果未知先冻结对账。"""
    scope, binding = steps.scope, steps.binding
    with steps.journal._transaction() as db:
        progress = _bound(db, receipt, scope, binding)
        if progress.recovery_action != Event.VERIFY_READBACK:
            raise ValueError("尚未完成执行与对账，或回执已终止")
        ordinal = len(progress.events)
        last_intent = 2 * (len(progress.effects) - 1)
        if (
            progress.events[last_intent].effect != "save"
            or progress.events[last_intent].event != Event.INTENT
        ):
            raise ValueError("缺少保存意图")
        for index, effect in enumerate(progress.effects):
            intent, outcome = progress.events[2 * index : 2 * index + 2]
            if (
                intent.event != Event.INTENT
                or intent.effect != effect
                or outcome.effect != effect
                or (
                    outcome.event != Event.CONFIRMED
                    and not (
                        effect == "save"
                        and outcome.event == Event.TIMEOUT_UNKNOWN
                        and progress.frozen
                    )
                )
            ):
                raise ValueError("执行顺序或回执缺失")
            if index:
                sent = _load(db, receipt, progress, 2 * index)
                if sent.get("effect") != effect or sent.get("binding") != binding.digest:
                    raise ValueError("发送记录与副本不符")
                if outcome.event == Event.CONFIRMED:
                    _load(db, receipt, progress, 2 * index + 1)
        save = _load(db, receipt, progress, last_intent)
        if save.get("barrier_ready") is not True:
            raise ValueError("缺少保存前一致性证据")
        prior = save["state"]
        if not isinstance(prior, dict):
            raise ValueError("缺少保存前读回")
        expected_saved_graph = prior["graph"]
        if progress.events[last_intent + 1].event == Event.CONFIRMED:
            confirmed_save = _load(db, receipt, progress, last_intent + 1).get("state")
            if isinstance(confirmed_save, dict) and "graph" in confirmed_save:
                expected_saved_graph = confirmed_save["graph"]
        errors = set(
            readback_blockers(
                required=expectations(binding),
                actual=evidence.checks,
                facts=evidence.facts,
                online=evidence.online,
            )
        )
        if (
            not evidence.report_id.strip()
            or evidence.report_id == binding.report_id
            or evidence.copy_project != binding.copy_project
            or evidence.before_graph != binding.copy_graph
            or evidence.after_graph != reopened.graph_digest
            or evidence.after_graph != expected_saved_graph
            or evidence.original_project != scope.project
            or evidence.original_graph != scope.graph_digest
        ):
            errors.add("差异报告或工程基线不一致")
        if (
            not evidence.reopened_session.strip()
            or sha256(evidence.reopened_session.encode()).hexdigest() == prior["session"]
        ):
            errors.add("缺少独立重开会话")
        try:
            _verify_inventory(scope, binding, reopened, len(scope.steps))
        except ValueError as exc:
            errors.add(str(exc))
        if evidence.facts.outcome_known is not True:
            event = Event.MANUAL_REVIEW if progress.frozen else Event.TIMEOUT_UNKNOWN
        elif errors:
            event = Event.VERIFY_FAILED
        else:
            event = Event.COMPLETED
        record = asdict(evidence)
        record["reopened_session"] = sha256(evidence.reopened_session.encode()).hexdigest()
        data = _pack(
            {
                "errors": sorted(errors),
                "report": record,
                "binding": binding.digest,
                "archive": reopened.archive_sha256,
            }
        )
        _append(db, receipt, ordinal, "", event, data)
        _proof(db, receipt, ordinal, data)
        if event == Event.COMPLETED:
            # 仅释放活跃目标，保留副本归属、审批引用、幂等键及完整审计记录。
            db.execute("DELETE FROM targets WHERE receipt=?", (receipt,))
        return event
