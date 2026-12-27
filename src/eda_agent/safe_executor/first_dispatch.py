"""首移专用执行器。审批由宿主认证后查询，未接入时只能只读。"""

import json
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.eda_adapter.client import detect
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.eda_adapter.translation import _Canvas, _copy_canvas

from .archive_inventory import _collect
from .binding import Binding, Inventory, Target
from .calibration import _folder, _load, _read_fixture, digest, reconcile_copy
from .copy_audit import audit_existing, reread
from .diagnostics import _ROOT
from .drc_readback import compare_drc
from .first_move import Review, Trial, projected_design_with_attrs, review_trial
from .guards import Alignment, Effect
from .inspection import Inspection, evidence_directory, save_inspection
from .journal import Claim, Journal, Reservation, VerifiedApproval
from .move_digest import MoveScope, MoveStep, move_digest
from .move_preflight import LiveState, Move, Placement
from .move_readback import _archive, _expected, compare_reopen
from .pcb_evidence import pcb_evidence
from .readonly import same_baseline
from .recovery import Event, MoveLog, _append, _read, _writer
from .saved_board import _inventory, save_comparison, verify_saved_board
from .step_log import Result, Steps, _proof


def _open(review: Review) -> AbstractContextManager[_Canvas]:
    b = review.binding
    step = review.scope.steps[0]
    return _copy_canvas(
        detect(),
        _ROOT,
        project=b.copy_project,
        source=review.scope.project,
        name=review.copy.graph.project.project_name,
        account=review.account,
        board=b.copy_board,
        pcb=b.copy_host,
        primitive=step.primitive_id,
        from_x=int(step.move.before.x_mil),
        to_x=int(step.move.after.x_mil),
    )


def _diff_records(before_raw: bytes, after_raw: bytes) -> list[str]:
    left = inspect_export(before_raw, max_bytes=64 << 20)
    right = inspect_export(after_raw, max_bytes=64 << 20)
    lmap = {
        (d.uuid, r.kind, r.local_id, r.deleted): r.content_hash
        for d in left.documents
        for r in (*d.records, *d.tombstones)
    }
    rmap = {
        (d.uuid, r.kind, r.local_id, r.deleted): r.content_hash
        for d in right.documents
        for r in (*d.records, *d.tombstones)
    }
    changed = [
        f"{doc}:{kind}:{lid}:del={dl}"
        for (doc, kind, lid, dl) in sorted(lmap.keys() | rmap.keys())
        if lmap.get((doc, kind, lid, dl)) != rmap.get((doc, kind, lid, dl))
    ]
    return changed[:12]


def _observe(
    review: Review, canvas: _Canvas, moved: bool, *, saved: bool = False
) -> tuple[Inventory, list[list[Any]]]:
    raw, observed = canvas.observe()
    snap = inspect_export(raw, max_bytes=64 << 20)
    b = review.binding
    versions = {d.uuid: d.version or "" for d in snap.documents}
    step = review.scope.steps[0]
    expected_attrs = projected_design_with_attrs(review.copy, step.primitive_id, step.move)
    allowed_digests = (
        (review.target["expected"], expected_attrs)
        if saved
        else (review.target["before"], review.target["expected"], expected_attrs)
        if moved
        else (review.target["before"],)
    )
    if (
        snap.design_digest not in allowed_digests
        or versions.keys() != dict(b.copy_versions).keys()
        or any(versions.get(k) != v for k, v in b.copy_versions if k != b.copy_host or not moved)
    ):
        ver_diff = {
            k: (dict(b.copy_versions).get(k), versions.get(k))
            for k in sorted(versions.keys() | dict(b.copy_versions).keys())
            if dict(b.copy_versions).get(k) != versions.get(k)
        }
        rec_diff = _diff_records(review.copy.evidence.archive, raw)
        raise ValueError(
            f"临写前或读回归档与预期不一致: actual={snap.design_digest}, "
            f"allowed={allowed_digests}, ver_diff={ver_diff}, rec_diff={rec_diff}"
        )
    states = {}
    expected = []
    effective = {}
    for t in sorted(b.targets, key=lambda t: t.copy.uid):
        member = t.copy
        place = (
            review.scope.steps[0].move.after if moved and t.operation else member.state.placement
        )
        designator = review.copy.graph.components[member.uid].designator
        expected.append(
            [
                member.uid,
                member.primitive,
                designator,
                place.x_mil,
                place.y_mil,
                1,
                place.angle,
                False,
            ]
        )
        effective[member.uid] = member.footprint
    if (
        not isinstance(observed, list)
        or observed != expected
        or any(type(v) not in (int, float) for row in observed for v in row[3:7])
        or any(row[7] is not False for row in observed)
    ):
        raise ValueError("画布实读与预期不一致")
    for uid, _, _, x, y, _, angle, locked in observed:
        states[uid] = LiveState(Placement(x, y, "Top", angle), locked, False)
    inventory, _ = _collect(
        snap,
        project=b.copy_project,
        board=b.copy_board,
        primary=b.copy_host,
        version=versions[b.copy_host],
        current=states,
        effective=effective,
    )
    return inventory, observed


def probe(trial: Trial) -> dict[str, Any]:
    review = review_trial(trial)
    with _open(review) as canvas:
        before, poses = _observe(review, canvas, False)
        return dict(
            session=canvas.session[0],
            poses=poses,
            design=before.graph_digest,
            versions=dict(before.versions),
            approval_digest=review.approval_digest,
        )


def _check_approval(
    record: c.ApprovalRecord | None, review: Review, actor: str, approval_id: str
) -> VerifiedApproval:
    if not record or not actor.strip() or not approval_id.strip():
        raise ValueError("缺少可信人工审批")
    r = c.ApprovalRecord.model_validate(record.model_dump(), strict=True)
    if (
        r.schema_version != c.SCHEMA_VERSION
        or r.approver != actor
        or r.approval_id != approval_id
        or r.purpose != c.ApprovalPurpose.PLAN_EXECUTION
        or r.plan_id != review.scope.plan_id
        or r.plan_hash != review.target["public_hash"]
        or r.source_project_uuid != review.scope.project
        or r.partition_digest != review.scope.partition_digest
        or r.consumed
        or not r.one_time_nonce.strip()
        or r.personal_lib_authorization is not None
        or r.port_confirmations_digest is not None
        or digest(r.target_scope) != review.approval_digest
    ):
        raise ValueError("审批身份、计划或副本作用域不符")
    if (
        r.approved_at.utcoffset() is None
        or r.expires_at.utcoffset() is None
        or r.expires_at - r.approved_at > timedelta(minutes=15)
        or not r.approved_at <= datetime.now(UTC) < r.expires_at
    ):
        raise ValueError("审批时间无效")
    return VerifiedApproval(r.approval_id, r.one_time_nonce, track_moves=True, require_binding=True)


def _attach(journal: Journal, claim: Claim, r: Review, record: c.ApprovalRecord) -> Steps:
    """登记已核实的既有副本，不能将此事件记成再次导入。"""
    with journal._transaction() as db:
        _writer(db, claim)
        if _read(db, claim.receipt_id).events:
            raise ValueError("绑定已存在")
        receipt = claim.receipt_id
        body = json.dumps(
            dict(
                approval_id=record.approval_id,
                actor=record.approver,
                approved=record.approved_at.isoformat(),
                expires=record.expires_at.isoformat(),
                target=r.target,
                digest=r.approval_digest,
            ),
            sort_keys=True,
        ).encode()
        db.execute(
            "UPDATE move_control SET copy_project=?,binding=? WHERE receipt=?",
            (r.binding.copy_project, r.binding.evidence(), receipt),
        )
        for index, (event, payload) in enumerate(
            ((Event.INTENT, body), (Event.CONFIRMED, r.binding.evidence()))
        ):
            _append(db, receipt, index, "bind_existing", event, payload)
            _proof(db, receipt, index, payload)
    return Steps(journal, r.scope, r.binding)


def _live(data: Inspection) -> Inspection:
    p = data.graph.project
    return _read_fixture(
        dict(project=p.project_uuid, board=p.board_uuid, pcb=p.primary_pcb_doc_uuid)
    )


def _live_retry(data: Inspection) -> Inspection:
    for attempt in range(3):
        try:
            return _live(data)
        except ValueError as exc:
            if attempt >= 2 or not (
                len(exc.args) >= 2
                and exc.args[0] == "只读采集失败"
                and exc.args[1] in ("打开", "工程就绪")
            ):
                raise
            time.sleep(1.0)
    raise AssertionError("unreachable")


def _refresh(trial: Trial, r: Review) -> None:
    catalog = reconcile_copy(trial.token)
    base = _load(_folder(trial.token) / "baseline.json")
    base["projects"] = sorted([*base["projects"], r.scope.project, r.binding.copy_project])
    if catalog["baseline"] != base or [item["uuid"] for item in catalog["items"]] != [
        r.binding.copy_project
    ]:
        raise ValueError("账户、系统库或工程清单漂移")
    source, copy = _live_retry(r.source), _live_retry(r.copy)
    audit = audit_existing(source, copy)
    if (
        not same_baseline(r.source, source)
        or not same_baseline(r.copy, copy)
        or audit.blockers
        or audit.record.id_preservation != c.IdPreservation.VERIFIED_PRESERVED
        or len(audit.record.scoped_id_mappings) != 194
    ):
        raise ValueError("审批基线过期，必须重新规划")


def _observe_saved(review: Review, canvas: _Canvas) -> tuple[Inventory, list[list[Any]]]:
    """保存命令返回后仅做纯只读等待落盘同步，绝不重发保存。"""
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return _observe(review, canvas, True, saved=True)
        except ValueError as exc:
            last_exc = exc
            if attempt + 1 >= 3:
                raise
            time.sleep(1.0)
    assert last_exc is not None
    raise last_exc


def _same_observation(
    left: tuple[Inventory, list[list[Any]]], right: tuple[Inventory, list[list[Any]]]
) -> bool:
    """比较两次独立读回的完整设计与画布状态，排除重复打包 ZIP 容器时间导致的 archive_sha256 噪声。"""
    return (
        replace(left[0], archive_sha256="") == replace(right[0], archive_sha256="")
        and left[1] == right[1]
    )


def _run(steps: Steps, claim: Claim, r: Review, canvas: _Canvas, expires: int) -> None:
    session = canvas.session[0]
    effect = "move:" + r.scope.steps[0].operation_key
    state, poses = _observe(r, canvas, False)
    for saving in (False, True):
        key = "save" if saving else effect
        barrier = None
        if saving:
            # 保存前连续两次独立读回设计摘要、全量版本、对象全集与画布位姿一致。
            barrier = False
            try:
                barrier = _same_observation(_observe(r, canvas, True, saved=False), (state, poses))
            except Exception:
                # 交给步骤日志持久化屏障失败，禁止发送保存。
                barrier = False
        steps.begin(claim, key, before=state, session=session, barrier_ready=barrier)
        try:
            canvas._send(save=saving, poses=poses, expires=expires)
            state, poses = (
                _observe_saved(r, canvas) if saving else _observe(r, canvas, True, saved=False)
            )
        except Exception:
            steps.confirm(claim, key, after=None, session=session, result=Result(False, False))
            raise
        if (
            steps.confirm(
                claim,
                key,
                after=state,
                session=session,
                result=Result(True, True, consistent=barrier, saved=True if saving else None),
            )
            != Event.CONFIRMED
        ):
            raise ValueError("读回未确认，禁止继续")


class FirstMoveExecutor:
    """只受理宿主已认证的校准首移。无通用操作入口，无自动重试。"""

    def __init__(self, *, actor: str, lookup: Callable[[str], c.ApprovalRecord | None]):
        self._lookup = lookup
        self._actor = actor
        self._journal = Journal((_ROOT / ".work" / "evidence" / "first-move.sqlite3").absolute())

    def execute(self, trial: Trial, approval_id: str) -> tuple[Event, Path]:
        r = review_trial(trial)
        record = self._lookup(approval_id)
        _check_approval(record, r, self._actor, approval_id)
        if record is None:
            raise ValueError("未获审批")
        record = record.model_copy(deep=True)
        _refresh(trial, r)
        receipt = "first-" + r.approval_digest

        def check() -> VerifiedApproval:
            live = self._lookup(approval_id)
            if live != record:
                raise ValueError("审批变化")
            return _check_approval(live, r, self._actor, approval_id)

        request = Reservation(
            receipt,
            move_digest(r.scope),
            frozenset({r.scope.project, r.binding.copy_project}),
            (r.scope.steps[0].operation_key,),
        )
        claim = self._journal.claim(request, check_approval=check)
        if not claim.fresh:
            raise ValueError("审批已占用，禁止重放")
        try:
            steps = _attach(self._journal, claim, r, record)
            with _open(r) as canvas:
                check()
                _run(steps, claim, r, canvas, int(record.expires_at.timestamp() * 1000))
        except BaseException:
            MoveLog(self._journal).freeze(receipt)
            raise
        for attempt in range(3):
            try:
                return verify_saved_board(steps, receipt, before_directory=trial.copy_dir)
            except ValueError as exc:
                if attempt >= 2 or not (
                    len(exc.args) >= 2
                    and exc.args[0] == "只读采集失败"
                    and exc.args[1] in ("打开", "工程就绪")
                ):
                    raise
                time.sleep(1.0)
        raise AssertionError("unreachable")

    def reconcile(self, trial: Trial) -> tuple[Event, Path]:
        """新会话只读核对。不能单凭一次快照排除迟到结果，保留占用待人工裁定。"""
        r = review_trial(trial)
        receipt = "first-" + r.approval_digest
        log = MoveLog(self._journal)
        progress = log.freeze(receipt)
        if progress.recovery_action != Event.FROZEN or progress.effects[0] != "bind_existing":
            raise ValueError("非待对账回执")
        current = _live(r.copy)
        source = _live(r.source)
        location = save_inspection(current)
        original = save_inspection(source)
        review = compare_reopen(r.copy, current, scope=r.scope, binding=r.binding)
        report = save_comparison(review)
        facts = dict(
            copy=location.name,
            source=original.name,
            unchanged=same_baseline(r.source, source),
            design=current.design_digest,
            expected=r.target["expected"],
            before=r.target["before"],
            blockers=review.blockers,
            late_possible=True,
        )
        evidence = json.dumps(facts, ensure_ascii=False, sort_keys=True).encode()
        (report / "reconcile.json").write_bytes(evidence)
        checks = [
            Effect(
                key,
                "APPLIED" if key == "bind_existing" else "INDETERMINATE",
                key != "bind_existing",
            )
            for key in progress.effects
        ]
        return log.reconcile(receipt, checks, residual_effects=None, evidence=evidence), report

    def compensate_t6(
        self,
        *,
        token: str,
        before_copy_dir: Path,
        before_source_dir: Path,
        plan: c.CompensationPlan,
        target_scope: dict[str, Any],
        approval_id: str,
    ) -> tuple[str, Path]:
        """T6 独立逆向补偿：须独立 COMPENSATION 审批，禁止复用首移审批或递归补偿，成功记 COMPENSATED。"""
        from fractions import Fraction
        from hashlib import sha256

        from eda_agent.graph_diff import diff

        # 1. 核验首移原回执已 COMPLETED，禁止递归补偿。
        origin_progress = MoveLog(self._journal).inspect(plan.origin_receipt_id)
        if not origin_progress.events or origin_progress.events[-1].event != Event.COMPLETED:
            raise ValueError("原首移回执未处于 COMPLETED 状态，禁止进入 T6 补偿")
        if plan.plan_hash != c.canonical_digest(plan) or len(plan.reverse_operations) != 1:
            raise ValueError("逆向补偿计划哈希或操作数不符")
        op = plan.reverse_operations[0]
        if (
            op.op_type != c.OperationType.PCB_MOVE_COMPONENT
            or not isinstance(op.payload, c.PcbMoveComponentPayload)
            or op.payload.component_unique_id != "cal" + token + "0"
            or (
                op.payload.target_x_mil,
                op.payload.target_y_mil,
                op.payload.target_side.value,
                op.payload.target_angle_deg,
            )
            != (400.0, 500.0, "Top", 0.0)
            or plan.protected_targets != ["cal" + token + "1"]
        ):
            raise ValueError("超出 T6 单件逆向白名单")

        # 2. 读取写前基线与账号，构建逆向内部作用域与绑定。
        before_copy = reread(before_copy_dir)
        before_source = reread(before_source_dir)
        init = _load(_folder(token) / "plan.json")
        account = str(init["account"])
        t6_digest = digest(target_scope)
        move = Move(
            "cal" + token + "0",
            Placement(800.0, 500.0, "Top", 0.0),
            Placement(400.0, 500.0, "Top", 0.0),
        )
        step = MoveStep(
            op.op_id,
            op.idempotency_key,
            str(op.target_identity["primitive_id"]),
            str(op.target_identity["footprint_uuid"]),
            move,
        )
        expected_restored = projected_design_with_attrs(before_copy, step.primitive_id, move)
        if (
            target_scope.get("purpose") != "CALIBRATION_T6_COMPENSATION"
            or target_scope.get("public_hash") != plan.plan_hash
            or target_scope.get("copy") != before_copy.graph.project.project_uuid
            or target_scope.get("source") != before_source.graph.project.project_uuid
            or target_scope.get("before") != before_copy.design_digest
            or target_scope.get("expected") != expected_restored
            or target_scope.get("versions") != before_copy.versions
        ):
            raise ValueError("T6 逆向作用域与实时基线不符")

        scope = MoveScope(
            c.SCHEMA_VERSION,
            plan.compensation_plan_id,
            before_source.graph.project.project_uuid,
            before_copy.graph.project.board_uuid or "",
            before_copy.graph.project.primary_pcb_doc_uuid or "",
            tuple(sorted(before_source.versions.items())),
            before_source.design_digest,
            "compensation-from-" + plan.origin_receipt_id,
            frozenset(plan.protected_targets),
            (step,),
        )
        inv = _inventory(before_copy)
        binding = Binding(
            plan.compensation_plan_id,
            move_digest(scope),
            before_source.graph.provenance.archive_sha256 or "",
            inv.project,
            inv.board,
            inv.host,
            tuple(sorted(inv.versions)),
            inv.graph_digest,
            inv.archive_sha256,
            "t6-compensation-baseline-" + before_copy_dir.name,
            "VERIFIED_PRESERVED",
            tuple(
                Target(m, m, step.operation_id if m.uid == step.move.uid else None)
                for m in sorted(inv.members, key=lambda item: item.uid)
            ),
            tuple(
                Alignment(k, k, True)
                for k in sorted(inv.objects(), key=lambda o: (o.document, o.kind, o.local_id))
            ),
        )
        review = Review(before_source, before_copy, scope, binding, account, target_scope, {})

        # 3. 强校验独立 COMPENSATION 人工审批，且禁止复用首移库中的审批 ID / nonce / 操作键。
        def check_comp_approval() -> VerifiedApproval:
            rec = self._lookup(approval_id)
            if not rec or not self._actor.strip() or not approval_id.strip():
                raise ValueError("缺少可信 T6 逆向人工审批")
            r = c.ApprovalRecord.model_validate(rec.model_dump(), strict=True)
            if (
                r.schema_version != c.SCHEMA_VERSION
                or r.approver != self._actor
                or r.approval_id != approval_id
                or r.purpose != c.ApprovalPurpose.COMPENSATION
                or r.plan_id != plan.compensation_plan_id
                or r.plan_hash != plan.plan_hash
                or r.source_project_uuid != before_source.graph.project.project_uuid
                or r.consumed
                or not r.one_time_nonce.strip()
                or r.personal_lib_authorization is not None
                or digest(r.target_scope) != t6_digest
            ):
                raise ValueError("T6 逆向审批用途、身份或作用域不符")
            if (
                r.approved_at.utcoffset() is None
                or r.expires_at.utcoffset() is None
                or r.expires_at - r.approved_at > timedelta(minutes=15)
                or not r.approved_at <= datetime.now(UTC) < r.expires_at
            ):
                raise ValueError("T6 逆向审批时间无效或已过期")
            nonce_hash = sha256(r.one_time_nonce.encode("utf-8")).hexdigest()
            with self._journal._reader() as odb:
                reused = odb.execute(
                    "SELECT 1 FROM requests WHERE nonce_hash=? UNION "
                    "SELECT 1 FROM approval_refs WHERE approval_id=? UNION "
                    "SELECT 1 FROM operations WHERE id=?",
                    (nonce_hash, r.approval_id, step.operation_key),
                ).fetchone()
            if reused is not None:
                raise ValueError("禁止复用首移审批或操作键")
            return VerifiedApproval(
                r.approval_id, r.one_time_nonce, track_moves=True, require_binding=True
            )

        record = self._lookup(approval_id)
        check_comp_approval()
        if record is None:
            raise ValueError("未获 T6 逆向审批")
        record = record.model_copy(deep=True)

        # 4. 写前实时只读核验副本与源板零漂移且 DRC 为 0。
        live_copy = _live_retry(before_copy)
        live_source = _live_retry(before_source)
        if (
            not same_baseline(before_copy, live_copy)
            or not same_baseline(before_source, live_source)
            or pcb_evidence(live_copy.graph, live_copy.evidence.supplement["pcb_check"]).violations
            or pcb_evidence(
                live_source.graph, live_source.evidence.supplement["pcb_check"]
            ).violations
        ):
            raise ValueError("T6 写前实时基线或原生 DRC 漂移，已停止")

        # 5. 独立补偿持久化账本原子占坑并执行一次逆向移动与保存（严禁自动重试写操作）。
        comp_journal = Journal(
            (_ROOT / ".work" / "evidence" / "first-move-t6-comp.sqlite3").absolute()
        )
        receipt = "comp-" + t6_digest
        request = Reservation(
            receipt,
            move_digest(scope),
            frozenset({scope.project, binding.copy_project}),
            (step.operation_key,),
        )
        claim = comp_journal.claim(request, check_approval=check_comp_approval)
        if not claim.fresh:
            raise ValueError("T6 逆向审批已占用，禁止重放")
        try:
            steps = _attach(comp_journal, claim, review, record)
            with _open(review) as canvas:
                check_comp_approval()
                _run(steps, claim, review, canvas, int(record.expires_at.timestamp() * 1000))
        except BaseException:
            MoveLog(comp_journal).freeze(receipt)
            raise

        # 6. T6.4/T6.5 独立新会话重开副本与源板，执行 GraphDiff、原生 DRC 与全项复核。
        after_copy = _live_retry(before_copy)
        after_source = _live_retry(before_source)
        after_copy_dir = save_inspection(after_copy)
        after_source_dir = save_inspection(after_source)

        expected = [_expected(before_copy.graph, step.move.uid, step.move.after)]
        report = diff(
            before_copy.graph,
            after_copy.graph,
            c.DiffPurpose.EXECUTION_READBACK,
            expected,
        )
        drc = compare_drc(before_copy, after_copy)
        report = report.model_copy(update={"erc_drc_comparison": drc})

        # 核验全部 T6.5 验收条件
        host = binding.copy_host
        blockers: list[str] = []
        if after_copy.evidence.session == before_copy.evidence.session:
            blockers.append("非独立新会话重开")
        if after_copy.design_digest != expected_restored:
            blockers.append("逆向后设计摘要未精确恢复至原始基线")
        if {k: v for k, v in before_copy.versions.items() if k != host} != {
            k: v for k, v in after_copy.versions.items() if k != host
        }:
            blockers.append("非目标文档版本发生漂移")
        if _archive(before_copy, {step.primitive_id}) != _archive(after_copy, {step.primitive_id}):
            blockers.append("归档存在许可坐标之外的内容变化")
        if report.unexpected_changes:
            blockers.append("存在非预期变化")
        if report.incomparable_items or report.missing_data_items or report.routing_primitive_diffs:
            blockers.append("存在不可比项、缺证或布线差异")
        if drc.new_violations or drc.resolved_violations or drc.unknown_violations:
            blockers.append("原生 DRC 存在新增或未知违规")
        checks = report.expected_vs_actual or []
        if len(checks) != 4 or any(not v.comparable or v.matches is not True for v in checks):
            blockers.append("逆向预期检查未全匹配")
        c1_after = after_copy.graph.pcb_placements.get("cal" + token + "0")
        c2_after = after_copy.graph.pcb_placements.get("cal" + token + "1")
        c2_before = before_copy.graph.pcb_placements["cal" + token + "1"]
        if (
            not c1_after
            or abs(Fraction(str(c1_after.x_mil)) - Fraction(400)) > Fraction(1, 10000)
            or abs(Fraction(str(c1_after.y_mil)) - Fraction(500)) > Fraction(1, 10000)
            or c1_after.angle_deg != 0.0
            or c1_after.side != c.BoardSide.TOP
        ):
            blockers.append("校准目标坐标、角度或板面未恢复至 (400,500,Top,0°)")
        if c2_after != c2_before:
            blockers.append("保护器件发生漂移")
        source_unchanged = same_baseline(before_source, after_source)
        if not source_unchanged:
            blockers.append("源板基线发生变化")

        out_dir = evidence_directory()
        (out_dir / "diff.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        verdict_status = "VERIFY_FAILED" if blockers else "COMPENSATED"
        verdict_data = {
            "status": verdict_status,
            "origin_receipt_id": plan.origin_receipt_id,
            "compensation_receipt_id": receipt,
            "compensation_plan_id": plan.compensation_plan_id,
            "compensation_plan_hash": plan.plan_hash,
            "approval_id": approval_id,
            "approval_digest": t6_digest,
            "before_copy_capture": before_copy_dir.name,
            "after_copy_capture": after_copy_dir.name,
            "before_source_capture": before_source_dir.name,
            "after_source_capture": after_source_dir.name,
            "source_unchanged": source_unchanged,
            "before_design_digest": before_copy.design_digest,
            "after_design_digest": after_copy.design_digest,
            "expected_restored_digest": expected_restored,
            "exact_original_restored": after_copy.design_digest == expected_restored,
            "pcb_version_before": before_copy.versions[host],
            "pcb_version_after": after_copy.versions[host],
            "c1_after": {
                "x_mil": c1_after.x_mil if c1_after else None,
                "y_mil": c1_after.y_mil if c1_after else None,
                "angle_deg": c1_after.angle_deg if c1_after else None,
                "side": c1_after.side.value if c1_after else None,
            },
            "c2_unchanged": c2_after == c2_before,
            "unexpected_changes": len(report.unexpected_changes),
            "incomparable_items": len(report.incomparable_items),
            "missing_data_items": len(report.missing_data_items),
            "new_drc_violations": len(drc.new_violations),
            "blockers": blockers,
        }
        (out_dir / "t6-verdict.json").write_text(
            json.dumps(verdict_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # 在独立补偿库落盘终态证据（仅无阻断时释放 targets，绝不记为 COMPLETED 而由 t6-verdict 记 COMPENSATED）。
        with comp_journal._transaction() as db:
            progress = _read(db, receipt)
            ordinal = len(progress.events)
            payload_bytes = json.dumps(verdict_data, ensure_ascii=False, sort_keys=True).encode()
            final_ev = Event.VERIFY_FAILED if blockers else Event.COMPLETED
            _append(db, receipt, ordinal, "compensate", final_ev, payload_bytes)
            _proof(db, receipt, ordinal, payload_bytes)
            if not blockers:
                db.execute("DELETE FROM targets WHERE receipt=?", (receipt,))
        return verdict_status, out_dir
