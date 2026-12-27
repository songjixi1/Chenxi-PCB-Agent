"""只从已登记且保存已确认的移动记录进入重开复核。结果未知由恢复流程处理。"""

import json
from dataclasses import asdict
from pathlib import Path

import contracts as c
from eda_agent.eda_adapter.schematic import inspect_export

from .archive_inventory import _collect
from .binding import Inventory
from .copy_audit import reread
from .inspection import Inspection, evidence_directory, read_project, save_inspection
from .move_preflight import LiveState, Placement
from .move_readback import Comparison, _targets, compare_reopen
from .readback import OnlineEvidence, Readback
from .recovery import Event
from .step_log import Result, Steps, _bound, _load
from .verdict import FinalEvidence, finish


def save_comparison(review: Comparison) -> Path:
    directory = evidence_directory()
    report = review.report
    (directory / "diff.json").write_text(report.model_dump_json(indent=2), encoding="utf8")
    data = {
        "用途": report.purpose,
        "左图": report.left_graph_digest,
        "右图": report.right_graph_digest,
        "阻断项": review.blockers,
        "逐项检查": [asdict(item) for item in review.observations],
    }
    (directory / "observations.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
    )
    return directory


def _inventory(data: Inspection) -> Inventory:
    graph = data.graph
    project = graph.project
    host = project.primary_pcb_doc_uuid or ""
    live = {
        uid: LiveState(
            Placement(
                p.x_mil, p.y_mil, "Top" if p.side == c.BoardSide.TOP else "Bottom", p.angle_deg
            ),
            p.locked,
            p.routed,
        )
        for uid, p in graph.pcb_placements.items()
    }
    inventory, _ = _collect(
        inspect_export(data.evidence.archive, max_bytes=64 << 20),
        project=project.project_uuid,
        board=project.board_uuid or "",
        primary=host,
        version=data.versions[host],
        current=live,
        effective={
            uid: x.footprint_uuid
            for uid, x in graph.components.items()
            if x.library_verified and x.footprint_uuid
        }
        if "pcb_check" in data.evidence.supplement
        else None,
    )
    return inventory


def _confirmed_save(steps: Steps, receipt: str) -> Result:
    with steps.journal._reader() as db:
        progress = _bound(db, receipt, steps.scope, steps.binding)
        if (
            progress.recovery_action != Event.VERIFY_READBACK
            or progress.frozen
            or progress.events[-1].event != Event.CONFIRMED
            or progress.events[-1].effect != "save"
        ):
            raise ValueError("未取得保存确认，禁止跳过只读对账")
        last = len(progress.events) - 1
        intent = _load(db, receipt, progress, last - 1)
        outcome = _load(db, receipt, progress, last)
        result = outcome.get("result")
        if (
            intent.get("barrier_ready") is not True
            or not isinstance(result, dict)
            or any(
                result.get(k) is not True
                for k in ("transport_ok", "business_ok", "consistent", "saved")
            )
        ):
            raise ValueError("保存或屏障回执缺失")
        return Result(**result)


def verify_saved_board(steps: Steps, receipt: str, *, before_directory: Path) -> tuple[Event, Path]:
    """从执行日志取保存证据，从自有独立会话取新事实。没有传入成功标志的接口。"""
    saved = _confirmed_save(steps, receipt)
    scope, binding = steps.scope, steps.binding
    before = reread(before_directory)
    _targets(before, scope, binding)
    if before.graph.project.run_mode != c.RunMode.ONLINE:
        raise ValueError("本入口仅复核在线保存")
    after = read_project(
        binding.copy_project,
        c.GraphLoadOptions(
            expected_board_uuid=binding.copy_board,
            expected_primary_pcb_doc_uuid=binding.copy_host,
            include_routing_primitives=True,
        ),
        check_pcb=True,
    )
    after_dir = save_inspection(after)
    review = compare_reopen(before, after, scope=scope, binding=binding)
    directory = save_comparison(review)
    original = read_project(
        scope.project,
        c.GraphLoadOptions(
            expected_board_uuid=scope.board,
            expected_primary_pcb_doc_uuid=scope.host_pcb,
            include_routing_primitives=True,
        ),
    )
    original_dir = save_inspection(original)
    report = review.report
    drc = report.erc_drc_comparison
    unchanged = (
        original.design_digest == scope.graph_digest
        and original.versions == dict(scope.document_versions)
        and original.graph.project.project_uuid == scope.project
        and original.graph.project.run_mode == c.RunMode.ONLINE
    )
    checks = report.expected_vs_actual or []
    # 仅进入上方已确认保存且完成独立重开的分支。作用域、屏障和保存会话仍由 finish 复验。
    online = OnlineEvidence(
        transport_ok=saved.transport_ok,
        business_ok=saved.business_ok,
        documents_consistent=saved.consistent is True,
        saved=saved.saved is True,
        exported_in_new_session=bool(
            after.evidence.final_archive and after.evidence.session != before.evidence.session
        ),
        targeted_readback=bool(checks) and all(v.comparable and v.matches is True for v in checks),
    )
    facts = Readback(
        "EXECUTION_READBACK",
        identity_verified=bool(report.identity_alignment)
        and all(v.verified for v in report.identity_alignment),
        mapping_complete=not report.incomparable_items and not report.missing_data_items,
        outcome_known=saved.saved is True and bool(after.evidence.final_archive),
        evidence_complete=not review.blockers and unchanged,
        unexpected_changes=bool(report.unexpected_changes or report.routing_primitive_diffs),
        new_violations=bool(
            report.new_issues or drc is None or drc.new_violations or drc.unknown_violations
        ),
    )
    evidence = FinalEvidence(
        report.diff_id,
        binding.copy_project,
        before.design_digest,
        after.design_digest,
        original.graph.project.project_uuid,
        original.design_digest,
        after.evidence.session,
        online,
        facts,
        review.observations,
    )
    (directory / "captures.json").write_text(
        json.dumps(
            {
                "回执": receipt,
                "副本写前": before_directory.resolve().name,
                "副本重开": after_dir.name,
                "原工程复读": original_dir.name,
                "原工程基线一致": unchanged,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf8",
    )
    return finish(steps, receipt, reopened=_inventory(after), evidence=evidence), directory
