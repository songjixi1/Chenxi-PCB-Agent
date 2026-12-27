"""仅同步阶段的独立重开、台账核验和只读续接。回执本身不授予写权限。"""

from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.cbb_live import ReceiverBoardSnapshot

from . import stage1_ledger as ledger
from .cbb_executor import CbbExecutionBackend, CbbInstantiationPlan, verify_reopened_cbb_snapshot
from .cbb_scope import cbb_expected, verify_lab_sources
from .human_signer import read_approval_file
from .layout_pose_evidence import _archive_poses
from .pose_checks import Mismatch, compare
from .stage1_authority import _canonical, _parse
from .stage1_execution import Run, _parameters_digest, archive_file
from .stage1_ledger import SYNC_DONE, digest

Row = dict[str, Any]


def compare_sync(stage: str, component: str, expected: Row, actual: Row) -> Row:
    """仅消除四位小数落盘同格的亚微 mil 误差，身份、角度及接网仍逐项精确核对。"""
    issue = compare(stage, component, expected, actual)
    if issue.get("field") in ("x_mil", "y_mil") and all(
        round(actual[k], 4) == round(expected[k], 4) for k in ("x_mil", "y_mil")
    ):
        return compare(stage, component, expected, actual, dict(position_mil=1e-6, angle_deg=1e-9))
    return issue


def _checkpoint_issue(stage: str, component: str, expected: Row, actual: Row) -> Row:
    """保留严格比较结果，并标注首读时可以等待重开复验的同格尾差。"""
    issue = compare(stage, component, expected, actual)
    if issue and not compare_sync(stage, component, expected, actual):
        issue["same_rounded_cell"] = True
    return issue


def _observed(snapshot: ReceiverBoardSnapshot, *, provisional: frozenset[str] = frozenset()) -> Row:
    """首读仅对已确认新增、未锁定件记录存盘尾差，独立重开必须严格命中归档。"""
    parts, labels = _archive_poses(snapshot.archive_bytes or b"", asdict(snapshot.receiver))
    live = {p.unique_id: p for p in snapshot.components}
    if len(live) != len(parts) or set(live) != {p["unique_id"] for p in parts}:
        raise ValueError("主板画布与同步归档身份覆盖不符")
    observed = {uid: asdict(c) for uid, c in live.items()}
    residuals = {}
    for p in parts:
        c = live[p["unique_id"]]
        if issue := _checkpoint_issue(
            "同步归档与画布", c.designator, p, dict(asdict(c), layer=c.layer_id)
        ):
            if (
                not issue.get("same_rounded_cell")
                or c.unique_id not in provisional
                or c.locked
                or any(round(p[k], 4) != p[k] for k in ("x_mil", "y_mil"))
            ):
                raise Mismatch(issue)
            # 保留画布原值，后续仍以存盘值逐件比对独立重开，禁止放宽重开门槛。
            residuals[c.unique_id] = dict(x_mil=c.x_mil, y_mil=c.y_mil)
            observed[c.unique_id].update(x_mil=p["x_mil"], y_mil=p["y_mil"])
    return dict(
        components=observed,
        **({"initial_canvas": residuals} if residuals else {}),
        labels=sorted(labels, key=lambda a: a["attr_id"]),
        netlists_sha256=digest([snapshot.schematic_netlist, snapshot.pcb_netlist]),
    )


def _netlist_issue(initial: Any, reopened: Any, side: str) -> Row:
    """按身份定位首处差异，缺失、空值与类型变化分别保留。"""
    path: list[str] = []
    left, right = initial, reopened
    component = "主板"
    while isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            if key not in left or key not in right or digest(left[key]) != digest(right[key]):
                if path == ["components"]:
                    component = key
                path.append(key)
                left, right = left.get(key, "〈缺失〉"), right.get(key, "〈缺失〉")
                break
        else:
            break

    def compact(value: Any) -> Any:
        if isinstance(value, (dict, list)) or len(str(value)) > 256:
            return {"sha256": digest(value)}
        return value

    return dict(
        stage="同步后独立重开",
        component=component,
        field=".".join([side, *path]),
        expected=compact(left),
        actual=compact(right),
    )


def _unchanged(first: Row, last: Row) -> None:
    for field in ("netlists_sha256", "labels"):
        if digest(first[field]) != digest(last[field]):
            raise Mismatch(
                dict(
                    stage="同步后独立重开",
                    component="主板",
                    field=field,
                    expected=first[field] if field == "netlists_sha256" else digest(first[field]),
                    actual=last[field] if field == "netlists_sha256" else digest(last[field]),
                )
            )
    parts = first["components"]
    if not parts or parts.keys() != last["components"].keys():
        raise ValueError("同步至重开间主板器件发生变化")
    for uid, row in parts.items():
        if issue := _checkpoint_issue(
            "同步后独立重开", row["designator"], row, last["components"][uid]
        ):
            raise Mismatch(issue)


def _files(folder: Path, host: bool, *, include_netlists: bool = False) -> dict[str, str]:
    names = ["after_sync_receiver.epro2", "after_sync_components.json", "reopened_receiver.epro2"]
    if include_netlists:
        names.extend(["after_sync_netlists.json", "reopened_netlists.json"])
    if host:
        names.extend(["host_before.epro2", "host_drc.json"])
    hashes = {}
    for name in names:
        path = folder / name
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"检查点证据缺失或重定向 {name}")
        hashes[name] = sha256(path.read_bytes()).hexdigest()
    return hashes


def finish_sync(
    run: Run,
    backend: CbbExecutionBackend,
    synced: ReceiverBoardSnapshot,
    host: Row | None,
    folder: Path,
) -> Row:
    archive_file(
        folder / "after_sync_netlists.json",
        _canonical([synced.schematic_netlist, synced.pcb_netlist]),
    )
    first = _observed(
        synced,
        provisional=frozenset(
            uid for group in (synced.added_uids_by_instance or {}).values() for uid in group
        )
        - {p.unique_id for p in run.plan.preexisting_components},
    )
    reopened = backend.reopen_and_verify_snapshot(receiver=synced.receiver, include_archive=True)
    if reopened is synced or not reopened.archive_bytes or reopened.receiver != synced.receiver:
        raise ValueError("缺少独立重开快照或接收范围变化")
    path = folder / "reopened_receiver.epro2"
    archive_file(path, reopened.archive_bytes)
    archive_file(
        folder / "reopened_netlists.json",
        _canonical([reopened.schematic_netlist, reopened.pcb_netlist]),
    )
    last = _observed(reopened)
    if first["netlists_sha256"] != last["netlists_sha256"]:
        for side, left, right in (
            ("原理图", synced.schematic_netlist, reopened.schematic_netlist),
            ("PCB", synced.pcb_netlist, reopened.pcb_netlist),
        ):
            if digest(left) != digest(right):
                raise Mismatch(_netlist_issue(left, right, side))
    _unchanged(first, last)
    proof = run.observe(reopened, final=True)
    check = verify_reopened_cbb_snapshot(
        run.plan,
        reopened,
        added_uids_by_instance=synced.added_uids_by_instance,
        sync_components=first["components"],
    )
    if check["verdict"] != ledger.DONE:
        raise ValueError("同步重开全量核验未通过 " + check["verdict"])
    if host is not None:
        check["host_increment"] = host
    check.update(verdict=SYNC_DONE, endpoints=proof, sync=first, reopened=last)
    receipt = dict(
        schema="cbb_sync_checkpoint_v1",
        stage="sync",
        verdict=SYNC_DONE,
        plan_id=run.plan.plan_id,
        plan_digest=run.plan.digest(),
        source_plan_digest=run.manifest["source_plan_digest"],
        approval=run.evidence,
        receiver=asdict(synced.receiver),
        sync_archive_sha256=run.previous["archive_sha256"],
        reopened_archive_sha256=proof["archive_sha256"],
        archive_file=str(path),
        checkpoint_file=str(folder / "cbb_sync_checkpoint.json"),
        files=_files(folder, host is not None, include_netlists=True),
        verification=check,
        layout_verified=False,
        production_reuse_allowed=False,
    )
    live = _parse((folder / "after_sync_components.json").read_bytes())
    if live["archive_sha256"] != run.previous["archive_sha256"] or digest(
        live["components"]
    ) != digest([asdict(p) for p in synced.components]):
        raise ValueError("同步现场逐件证据落盘后变化")
    run.finish(receipt, Path(receipt["checkpoint_file"]))
    return receipt


def validate_sync(doc: Row, receipt: Row, before: Row) -> None:
    """台账提交和恢复时都检查阶段、计划、成员、重开实读和同步出处。"""
    plan = CbbInstantiationPlan.from_dict(doc["sync_plan"])
    check = receipt["verification"]
    after = check["endpoints"]
    _unchanged(check["sync"], check["reopened"])
    files = receipt["files"]
    if "after_sync_netlists.json" in files or "reopened_netlists.json" in files:
        if (
            files.get("after_sync_netlists.json") != check["sync"]["netlists_sha256"]
            or files.get("reopened_netlists.json") != check["reopened"]["netlists_sha256"]
        ):
            raise ValueError("同步或重开双网表证据与台账不一致")
    if (
        receipt["schema"] != "cbb_sync_checkpoint_v1"
        or receipt["stage"] != "sync"
        or receipt["layout_verified"] is not False
        or receipt["production_reuse_allowed"] is not False
        or receipt["sync_archive_sha256"] != before["archive_sha256"]
        or receipt["files"]["after_sync_receiver.epro2"] != before["archive_sha256"]
        or receipt["files"]["reopened_receiver.epro2"] != after["archive_sha256"]
        or (
            plan.preexisting_components
            and receipt["files"]["host_before.epro2"]
            != check["host_increment"]["endpoints"]["archive_sha256"]
        )
        or digest(check["sync"]) != before["observation_sha256"]
        or digest(check["reopened"]) != after["observation_sha256"]
        or _parameters_digest(plan) != doc["parameters_sha256"]
        or plan.digest() != doc["plan_hash"]
        or receipt["source_plan_digest"] != doc["source_plan_digest"]
        or replace(plan, sync_only=False).digest() != doc["source_plan_digest"]
        or plan.standalone is not True
        or not plan.sync_only
        or check["uid_mapping_status"] != "COMPLETE"
        or check["expected_member_count"] != check["pose_hits"]
        or not check["pose_hits"]
        or check["unmatched_expected_count"] != 0
        or check["reopened_component_count"] != after["component_count"]
        or set(check["reopened"]["components"]) != {r["unique_id"] for r in after["uid_mapping"]}
        or any(
            check[f]
            for f in (
                "host_issues",
                "uid_mapping_issues",
                "pose_misses",
                "pin_evidence_issues",
                "named_pin_diffs",
                "unexpected_pin_connections",
                "auto_private_net_issues",
                "cross_instance_leaks",
            )
        )
    ):
        raise ValueError("同步检查点与审批或重开证据不符")


def load_checkpoint(path: Path, source: Path) -> tuple[CbbInstantiationPlan, Row]:
    """仅从可信动作链恢复。禁止把用户提供的摘要或端点对账提升为检查点。"""
    path, source = path.absolute(), source.absolute()
    if (
        not path.is_relative_to(ledger.ROOT)
        or path.resolve() != path
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        raise ValueError("检查点越界或重定向")
    raw = read_approval_file(path)
    receipt = _parse(raw)
    if receipt.get("verdict") != SYNC_DONE or receipt.get("stage") != "sync":
        raise ValueError("需要独立重开通过的同步检查点")
    try:
        result = ledger.ExecutionJournal(readonly=True).inspect(receipt["approval"]["receipt_id"])
    except (TypeError, KeyError, OSError) as exc:
        raise ValueError("同步回执缺少完整审批或台账") from exc
    if result["frozen"] or result["state"] != SYNC_DONE:
        raise ValueError("同步检查点冻结、台账缺证或阶段错误")
    history = result["history"]
    if (
        raw != _canonical(history[SYNC_DONE]["receipt"])
        or path != Path(receipt["checkpoint_file"])
        or source != Path(receipt["archive_file"])
        or source.resolve() != source
        or not source.is_file()
        or source.stat().st_nlink != 1
        or source != path.with_name("reopened_receiver.epro2")
        or receipt["files"]
        != _files(
            path.parent,
            "host_increment" in receipt["verification"],
            include_netlists="after_sync_netlists.json" in receipt["files"],
        )
    ):
        raise ValueError("同步检查点、来源或归档漂移")
    doc = history["reserved"]
    plan = CbbInstantiationPlan.from_dict(doc["sync_plan"])
    verify_lab_sources(plan, signing=True)
    if digest(cbb_expected(plan)) != digest(doc["after"]):
        raise ValueError("检查点宿主或派生端点变化")
    return plan, receipt
