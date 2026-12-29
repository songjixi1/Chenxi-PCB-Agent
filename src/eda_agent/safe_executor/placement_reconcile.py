"""只补完已保存的布局在第一次重开超时时中断的验收，不重放原生命令。"""

from __future__ import annotations

import shutil
from hashlib import sha256
from pathlib import Path
from subprocess import TimeoutExpired

from eda_agent.eda_adapter.batch_local import LocalBatchBackend
from eda_agent.eda_adapter.batch_move import LiveBoardSnapshot
from eda_agent.historical_assets.project_parser import parse_layout_board

from . import layout_netlists
from .layout_pose_evidence import save_pose_evidence
from .local_skill import Row, get, put
from .local_write import exclusive, require_disk
from .stage1_ledger import digest
from .write_verification import _business_ok, evaluate_drc


class _Mismatch(ValueError):
    """证据已明确冲突，禁止通过重复对账覆盖失败。"""


def is_reopen_timeout(exc: Exception) -> bool:
    """识别适配器和原生脚本的超时信号，不把文件路径或其他异常当成超时。"""
    if isinstance(exc, (TimeoutError, TimeoutExpired)):
        return True
    if not isinstance(exc, (ValueError, RuntimeError)):
        return False
    return any(
        isinstance(arg, str)
        and arg.removeprefix("Error: ").strip()
        in {
            "TIMEOUT_UNKNOWN",
            "本地工程数据就绪超时",
            "板名就绪超时",
            "工程树就绪超时",
            "PCB 等待加载超时",
            "原理图 等待加载超时",
        }
        for arg in exc.args
    )


def _load_plan(previous: Path, target: Path, disk: Row, intent: Row) -> Row:
    plan: Row = get(previous / "placement-plan.json")
    timeout = get(previous / "reopen-timeout.json")
    request = get(previous / "request.json")
    failure = get(previous / "error.json")
    plan_hash = digest(plan)
    if (
        intent.get("drc_required") is not True
        or intent.get("placement_sha256") != plan_hash
        or timeout != dict(stage="reopen", placement_sha256=plan_hash, post_sha256=digest(disk))
        or get(previous / "post.json") != disk
        or digest(request) != plan["request_sha256"]
        or request["action"] != "place"
        or request["arguments"].get("execute") is not True
        or plan["data"].get("execute") is not True
        or plan["out"]["source"] != str(target)
        or plan["out"]["run"] != previous.name
        or plan["out"]["can_commit"] is not True
        or not plan.get("before_audit")
        or not plan.get("planned_audit")
        or plan["changed_labels"] != plan["out"]["changed_labels"]
        or failure.get("status") != "TIMEOUT_UNKNOWN"
        or failure.get("phase") != "post-save"
        or failure.get("action") != "place"
        or failure.get("run") != previous.name
        or failure.get("reconcile") is not True
        or failure.get("ok") is not False
        or any(
            (previous / f).exists()
            for f in (
                "verification-failed.json",
                "verified.json",
                "pending-verification.json",
                "restore-consumed.json",
            )
        )
    ):
        raise ValueError("原写入范围、保存点或重开超时记录不匹配")
    if sha256((previous / "before/board.epro2").read_bytes()).hexdigest() != plan["before_sha256"]:
        raise ValueError("原布局基线归档已变化")
    args = plan["js_args"]
    reply = get(previous / "invoke-reply.json")
    expected = {
        m["designator"]: [m["x_mil"], m["y_mil"], m["angle_deg"], m["layer_id"]]
        for m in args["moves"]
    }
    if (
        not expected
        or expected != plan["target_meta"]
        or len(expected) != len(args["moves"])
        or set(plan["out"]["moved_refs"]) != expected.keys()
        or reply.get("ok") is not True
        or reply.get("rollback")
        or reply.get("committed") is False
        or reply.get("movedCount") != len(expected)
        or reply.get("silkMovedCount") != len(args["silk_moves"])
        or [v["designator"] for v in reply["moved"]] != [m["designator"] for m in args["moves"]]
    ):
        raise ValueError("保存回包与原定器件或丝印范围不符")
    return plan


def _check_scope(run: Path, plan: Row, live: LiveBoardSnapshot) -> None:
    """复用既有画布 / 归档双读位姿与网表核验，排除非目标微漂移和物料变化。"""
    base = get(run / "before/live.json")
    actual = get(run / "actual/live.json")
    if any(
        not base.get(k) or base[k] != actual.get(k)
        for k in (
            "project_uuid",
            "account_uuid",
            "board_uuid",
            "pcb_doc_uuid",
            "schematic_uuid",
            "page_uuids",
        )
    ):
        raise ValueError("重开工程、账号、主板或图页身份不一致")
    parts = {p["designator"]: p for p in base["poses"]}
    moves = []
    if len(parts) != len(base["poses"]):
        raise ValueError("写前位号不唯一")
    for ref, (x, y, angle, layer) in plan["target_meta"].items():
        part = parts[ref]
        if part["locked"]:
            raise ValueError(f"原定范围包含锁定器件 {ref}")
        moves.append(
            dict(
                unique_id=part["unique_id"],
                primitive_id=part["primitive_id"],
                designator=ref,
                before_x_mil=part["x_mil"],
                before_y_mil=part["y_mil"],
                before_angle_deg=part["angle_deg"],
                target_x_mil=x,
                target_y_mil=y,
                target_angle_deg=angle,
                target_layer_id=layer,
            )
        )
    silk = plan["js_args"]["silk_moves"]
    labels = {(s["attr_id"], s["parent_pid"], s["designator"]) for s in base["silk_poses"]}
    if len({s["attr_id"] for s in silk}) != len(silk) or any(
        (s["attr_id"], s["parent_pid"], s["designator"]) not in labels for s in silk
    ):
        raise ValueError("原定位号丝印身份与基线不符")
    limit = dict(position_mil=2.0, angle_deg=0.1)
    base["preexisting_components"] = base["poses"]
    base["pose_limits"] = dict(
        components={m["unique_id"]: limit for m in moves},
        silkscreen={s["attr_id"]: limit for s in silk},
    )
    doc = dict(baseline=base, moves=moves, silk_moves=silk, plan_hash=digest(plan))
    poses = save_pose_evidence(run / "poses.json", doc, live)
    nets = layout_netlists.review(
        doc,
        [base["schematic_netlist"], base["pcb_netlist"]],
        [live.schematic_netlist, live.pcb_netlist],
    )
    put(run / "netlists.json", nets)
    if poses["archive_issue"]:
        raise ValueError("独立重开归档不能核对位姿，详见 poses.json")
    if poses["issue_count"] or not nets["passed"]:
        raise _Mismatch(
            "重开器件、丝印、图板网表或物料与原布局不符，详见 poses.json 和 netlists.json"
        )


def _check_readback(
    run: Path, previous: Path, target: Path, plan: Row, live: LiveBoardSnapshot
) -> Row:
    from .local_live_ops import verify_reopened_placement

    for source, dest in ((previous / "before", run / "before"), (run / "actual", run / "reopened")):
        dest.mkdir()
        for name in ("board.epro2", "live.json"):
            shutil.copyfile(source / name, dest / name)
    _check_scope(run, plan, live)
    reopened = run / "reopened/board.epro2"
    meta = get(run / "reopened/live.json")
    board = (
        parse_layout_board(reopened)
        if (meta.get("drc_details") or {}).get("state") == "failed"
        else None
    )
    drc = evaluate_drc(meta, board, required=True)
    put(run / "reopened-drc.json", drc)
    if not drc["checked"]:
        raise ValueError("独立重开 DRC 证据不完整")
    if not drc["accepted"]:
        raise _Mismatch("独立重开 DRC 未通过，详见 reopened-drc.json")
    receipt = dict(
        project=live.project_uuid,
        action="pcb_place",
        source=str(target),
        before_archive=str(previous / "before/board.epro2"),
        reopened_archive=str(reopened),
        reconciliation=run.name,
        write_retried=False,
    )
    checked = verify_reopened_placement(run, target, plan, receipt)
    put(run / "placement-verification.json", checked)
    proof = checked["reopened_verification"]
    if (
        not checked.get("before_audit")
        or not _business_ok("pcb_place", checked, True)
        or proof["native"]["passed"] is not True
        or plan["data"].get("verify_gerber_silk")
        and proof.get("gerber_silk_clear") is not True
        or plan["history_proofs"]
        and checked["history_reuse"]["passed"] is not True
    ):
        raise _Mismatch(
            "重开布局、脚网、历史复用或制造层验收未通过，详见 placement-verification.json"
        )
    return dict(
        receipt,
        ok=True,
        status="VERIFIED",
        routes_verified=True,
        business_verified=True,
        drc={k: drc[k] for k in ("checked", "passed", "classification", "accepted", "root_cause")},
    )


def settle_timeout(
    owner: Path,
    run: Path,
    previous: Path,
    entry: Row,
    disk: Row,
    live: LiveBoardSnapshot,
    backend: LocalBatchBackend,
    result: Row,
) -> None:
    """只在原生对账已核实备份、保存点、身份和锁后，复验原布局并结清原操作。"""
    intent = get(previous / "native-write.json")
    if not result["frozen"] or intent.get("action") != "pcb_place":
        return
    result.update(write_retried=False, reconciled_after_timeout=False)
    if result["restore_blockers"]:
        result["settlement_blockers"] = result["restore_blockers"]
        return
    if (previous / "verification-failed.json").exists():
        result["settlement_blockers"] = ["已记录业务验收失败，请核对原差异，不能通过重复对账解冻"]
        return
    if not (previous / "reopen-timeout.json").is_file():
        result["settlement_blockers"] = ["缺少首次独立重开超时凭据，原冻结记录不自动结清"]
        return
    target = Path(entry["source"])
    lock = owner / "locks" / (live.project_uuid + ".json")
    try:
        changed = {name for name, value in disk.items() if entry["files"][name] != value}
        boards = {name for name in changed if Path(name).suffix.lower() == ".epcb2"}
        if len(boards) != 1 or changed - boards - {target.name}:
            raise ValueError("未发现唯一的 PCB 保存变更，或存在范围外文件变化")
        if result["routes_match_baseline"] is not True or result["routes_match_disk"] is not True:
            raise ValueError("走线、过孔或铜区与基线不一致")
        with exclusive(owner, target, run, recovery=previous):
            require_disk(target, disk)
            plan = _load_plan(previous, target, disk, intent)
            try:
                receipt = _check_readback(run, previous, target, plan, live)
            except _Mismatch as exc:
                put(
                    previous / "verification-failed.json",
                    dict(
                        ok=False,
                        status="RECONCILE_REQUIRED",
                        reconciliation=run.name,
                        error=str(exc),
                    ),
                    new=True,
                )
                raise
            backend.ensure_closed(target)
            require_disk(target, disk)
            if get(lock) != dict(run=previous.name, source=str(target)):
                raise ValueError("复验期间原冻结锁发生变化")
            put(previous / "verified.json", receipt, new=True)
            put(run / "verified.json", receipt, new=True)
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        TypeError,
        AttributeError,
        OverflowError,
    ) as exc:
        result["settlement_blockers"] = [str(exc)]
        # 不具备解冻条件时仍可沿用原来的显式恢复流程。现场改变则撤回旧恢复预览。
        try:
            require_disk(target, disk)
            if get(lock) != dict(run=previous.name, source=str(target)):
                raise ValueError("原冻结锁变化")
        except (OSError, ValueError) as drift:
            result.pop("restore", None)
            result.pop("restore_expires", None)
            result["restore_blockers"] = [str(drift)]
        return
    result.update(
        status="VERIFIED", frozen=False, reconciled_after_timeout=True, drc=receipt["drc"]
    )
