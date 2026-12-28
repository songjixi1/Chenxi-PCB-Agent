"""原生写入的最终验收。原生命令返回和独立重开均不得单独解除工程锁。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from eda_agent.eda_adapter import online_project as projects
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.historical_assets.quality_gate import analyze_native_drc

from .batch_local_executor import _check_drc_evidence
from .local_skill import get, put
from .local_write import require_disk
from .route_equivalence import compare_routes
from .stage1_ledger import digest, expected_unrouted

Row = dict[str, Any]


def evaluate_drc(live: Row, board: Row | None, *, required: bool) -> Row:
    """区分 DRC 通过、未做、证据不足、失败及严格解释的纯未布线阶段。"""
    if not required:
        return dict(
            classification="NOT_REQUESTED",
            checked=False,
            passed=None,
            accepted=True,
            root_cause="本次仅处理原理图，未请求 PCB DRC",
        )
    summary = live.get("drc_summary") or {}
    details = live.get("drc_details")
    report = analyze_native_drc(
        details,
        board=board,
        routing_summary=(board or {}).get("routing_summary"),
        previous_summary=summary,
    )
    try:
        if report["complete"]:
            evidence: Any = SimpleNamespace(drc_summary=summary, drc_details=details)
            _check_drc_evidence(evidence, report)
            if (
                len(report["violations"]) != report["total_count"]
                or type(report["failed_items"]) is not int
            ):
                raise ValueError("原生 DRC 明细缺项或失败计数无效")
    except ValueError as exc:
        report.update(
            classification="INCOMPLETE",
            complete=False,
            passed=False,
            root_cause=str(exc),
        )
    report["checked"] = report["complete"]
    report["accepted"] = report["passed"] is True or expected_unrouted(report)
    return report


def _business_ok(action: str, result: Row, sync: bool) -> bool:
    if result.get("ok") is not True:
        return False
    evidence = result.get("reopened_verification") or {}
    if action == "pcb_place":
        return evidence.get("passed") is True and evidence.get("hard_passed") is True
    if (result.get("reopened_drawings") or {}).get("verified") is not True:
        return False
    if action == "eco":
        return evidence.get("passed") is True
    if action in ("schematic", "schematic_rewire"):
        nets = result.get("reopened_netlist_equivalence") or {}
        title = result.get("title_block_preservation") or {}
        return nets.get("equivalent") is True and (
            action == "schematic_rewire" or title.get("preserved") is True
        )
    if action == "synthesize":
        wiring = result.get("verification") or {}
        return wiring.get("schematic_wiring_passed") is True and (
            not sync or wiring.get("pcb_sync_passed") is True
        )
    return False


def finish_live_write(home: Path, run: Path, result: Row, *, board: Row | None = None) -> None:
    """仅由各动作在业务校验完成后调用。失败保留原锁、备份、磁盘指纹和差异证据。"""
    receipt = result["live_execution"]
    pending = get(run / "pending-verification.json")
    intent = get(run / "native-write.json")
    target = Path(intent["source"])
    project = projects.ids(target)[1]
    lock = home / "locks" / (project + ".json")
    live = get(run / "reopened/live.json")
    if (
        get(lock) != dict(run=run.name, source=str(target))
        or not (run / "writing").is_file()
        or (run / "verified.json").exists()
        or pending != receipt
        or receipt.get("status") != "PENDING_VERIFICATION"
        or receipt["source"] != str(target)
        or receipt["action"] != intent["action"]
        or receipt["project"] != project
        or live.get("project_uuid") != project
        or intent.get("project") != project
        or not intent.get("account")
        or live.get("account_uuid") != intent["account"]
    ):
        raise ValueError("工程锁、账号或重开记录与本次操作不符，须只读对账")
    post = get(run / "post.json")
    require_disk(target, post)
    required = intent["drc_required"]
    if required and board is None and (live.get("drc_details") or {}).get("state") == "failed":
        board = parse_layout_board(run / "reopened/board.epro2")
    report = evaluate_drc(live, board, required=required)
    put(run / "reopened-drc.json", report)
    drc = {k: report[k] for k in ("checked", "passed", "classification", "accepted", "root_cause")}
    original = run / "before/board.epro2"
    reopened = run / "reopened/board.epro2"
    # 上述原生动作都不包含改线。按基线检查非目标漂移，再核对盘与独立重开的一致性。
    routes = dict(
        before_to_reopened=compare_routes(original, reopened),
        disk_to_reopened=compare_routes(target, reopened),
    )
    put(run / "route-equivalence.json", routes)
    routes_ok = all(
        r.get("passed") is True and r.get("pcb_doc_uuid") == live.get("pcb_doc_uuid")
        for r in routes.values()
    )
    action_ok = _business_ok(intent["action"], result, required)
    accepted = action_ok and drc["accepted"] and routes_ok
    receipt.update(
        ok=accepted,
        business_verified=action_ok,
        drc=drc,
        routes_verified=routes_ok,
        status="VERIFIED" if accepted else "RECONCILE_REQUIRED",
    )
    result.update(ok=accepted, drc=drc, routes_verified=routes_ok)
    if intent["action"] == "pcb_place":
        result["reopened_verification"].update(passed=accepted, routes_verified=routes_ok, drc=drc)
    if not accepted:
        failures = []
        if not drc["accepted"]:
            failures.append(drc["root_cause"])
        if not routes_ok:
            failures.append("走线、过孔、泪滴或铜区记录不等效或缺失")
        if not action_ok:
            failures.append("业务核验未通过")
        result.update(
            phase="post-save",
            reconcile=True,
            status="RECONCILE_REQUIRED",
            error="；".join(failures) + "。已冻结该工程写入，请先按原回执只读对账。",
        )
        put(run / "verification-failed.json", receipt, new=True)
        return
    require_disk(target, post)
    if get(lock) != dict(run=run.name, source=str(target)):
        raise ValueError("核验期间工程锁变化，停止写入并只读对账")
    put(run / "verified.json", receipt, new=True)
    lock.unlink()


def reconcile_native(
    home: Path,
    owner: Path,
    run: Path,
    previous: Path,
    entry: Row,
    disk: Row,
    env: Row,
    result: Row,
) -> None:
    """仅为同一账号、目标和已知保存点生成有时限的恢复预览。永不在此解锁。"""
    intent = get(previous / "native-write.json")
    target = Path(entry["source"])
    uid = projects.ids(target)[1]
    live = get(run / "actual/live.json")
    if (
        intent.get("project") != uid
        or result.get("project") != uid
        or live.get("project_uuid") != uid
        or intent.get("source") != str(target)
        or not intent.get("account")
        or intent["account"] != env["account_uuid"]
        or live.get("account_uuid") != intent["account"]
    ):
        raise ValueError("对账与原生写入工程或账号不符，禁止生成恢复确认")
    before = entry["files"]
    prior = previous / "before"
    actual = run / "actual/board.epro2"
    baseline = get(prior / "live.json") if (prior / "live.json").is_file() else {}
    routes = compare_routes(prior / "board.epro2", actual)
    disk_routes = compare_routes(target, actual)
    put(run / "route-equivalence.json", dict(before_to_actual=routes, disk_to_actual=disk_routes))
    result.update(
        routes_match_baseline=routes["passed"],
        routes_match_disk=disk_routes["passed"],
        route_differences=routes.get("differences", [])[:5],
        drc_summary=live.get("drc_summary"),
    )
    lock = owner / "locks" / (uid + ".json")
    backup = home / "backups" / previous.name / target.stem
    verified = (previous / "verified.json").is_file()
    extensions = {".eprj3", ".epcb2"}
    if intent["action"] in ("schematic", "schematic_rewire", "synthesize", "eco"):
        extensions.add(".esch2")
    blockers = []
    if not result["unchanged_after_save"]:
        blockers.append("没有已确认的保存点，或保存后另有修改")
    if not (previous / "writing").exists() or (previous / "restore-consumed.json").exists():
        blockers.append("没有已开始的写入，或恢复凭据已消耗")
    if (
        not routes["checked"]
        or not disk_routes["passed"]
        or baseline.get("project_uuid") != uid
        or baseline.get("account_uuid") != intent["account"]
        or baseline.get("pcb_doc_uuid") != live.get("pcb_doc_uuid")
        or routes.get("pcb_doc_uuid") != live.get("pcb_doc_uuid")
    ):
        blockers.append("工程基线未核实，或本次读回与磁盘不同")
    if before.keys() != disk.keys() or any(
        disk[k] != h and Path(k).suffix.lower() not in extensions for k, h in before.items()
    ):
        blockers.append("目录结构或非目标文件变化")
    if (
        str(backup) != entry["backup"]
        or not backup.is_dir()
        or projects.folder_files(backup) != before
    ):
        blockers.append("原备份缺失或校验失败")
    if verified:
        if lock.exists() or get(previous / "verified.json").get("status") != "VERIFIED":
            blockers.append("存在其他写入，或原验收未完成")
    elif (
        not lock.is_file()
        or get(lock) != dict(run=previous.name, source=str(target))
        or not (
            (previous / "verification-failed.json").is_file()
            or (previous / "error.json").is_file()
            and get(previous / "error.json").get("phase") == "post-save"
        )
    ):
        blockers.append("原冻结锁不匹配，或原写入仍在执行")
    require_disk(target, disk)
    result["restore_blockers"] = blockers
    if not blockers:
        expires = int(time.time()) + 3600
        result["restore_expires"] = expires
        result["restore"] = digest(
            [previous.name, str(target), before, disk, expires, env["account_uuid"]]
        )
