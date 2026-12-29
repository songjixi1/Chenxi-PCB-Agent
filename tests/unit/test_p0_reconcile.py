"""保存后断在第一次重开。对账允许只读取现场，不得重发原布局。"""

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from eda_agent.eda_adapter import client
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.batch_move import (
    LiveBoardSnapshot,
    LiveComponentPose,
    LiveSilkscreenPose,
)
from eda_agent.safe_executor import layout_pose_evidence, local_live_ops, local_write
from eda_agent.safe_executor import write_verification as verify
from eda_agent.safe_executor.local_skill import get, put
from eda_agent.safe_executor.stage1_ledger import digest
from tests.unit.test_write_verification import _drc, _prepare

Row = dict[str, Any]


def _scene(tmp: Path, patch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Row, Row]:
    old, target, lock, _ = _prepare(tmp, patch)
    # 共享夹具默认已到待核验阶段，本例在首次独立重开即中断。
    (old / "pending-verification.json").unlink()
    entry = get(old / "backup.json")
    backup = Path(entry["backup"])
    (backup / "board.epcb2").write_bytes(b"before")
    (target.parent / "board.epcb2").write_bytes(b"after")
    put(old / "backup.json", dict(entry, files=projects.folder_files(backup)))
    put(old / "post.json", projects.folder_files(target.parent))
    before = get(old / "before/live.json")
    poses = [
        dict(
            unique_id=ref,
            primitive_id=ref,
            designator=ref,
            layer=1,
            x_mil=i * 100.0,
            y_mil=100.0,
            angle_deg=0.0,
            locked=False,
        )
        for i, ref in enumerate(("R1", "R2"), start=1)
    ]
    silks = [
        dict(
            attr_id=ref + "-txt",
            parent_pid=ref,
            designator=ref,
            layer=3,
            visible=True,
            x_mil=i * 100.0,
            y_mil=140.0,
            angle_deg=0.0,
        )
        for i, ref in enumerate(("R1", "R2"), start=1)
    ]
    nets = dict(
        components={
            ref: dict(props={"Designator": ref, "Device": "a"}, pinInfoMap={"1": dict(net="SIG")})
            for ref in ("R1", "R2")
        }
    )
    before.update(
        poses=poses,
        silk_poses=silks,
        schematic_netlist=nets,
        pcb_netlist=nets,
        friendly_name="测试",
        **_drc(),
    )
    put(old / "before/live.json", before)
    put(old / "before-disk.json", get(old / "backup.json")["files"])
    actual = get(old / "before/live.json")
    actual["poses"][0]["x_mil"] = 115.0
    actual["silk_poses"][0]["x_mil"] = 115.0
    move = dict(designator="R1", x_mil=115.0, y_mil=100.0, angle_deg=0.0, layer_id=1)
    request = dict(
        action="place", arguments=dict(execute=True, auto_silk=False, source=str(target))
    )
    put(old / "request.json", request)
    clean = dict(hard_passed=True)
    plan: Row = dict(
        data=request["arguments"],
        target_meta={"R1": [115.0, 100.0, 0.0, 1]},
        changed_labels=[],
        history_proofs=[],
        before_audit=clean,
        planned_audit=clean,
        reused_before=False,
        js_args=dict(moves=[move], silk_moves=[]),
        request_sha256=digest(request),
        before_sha256=sha256(b"baseline").hexdigest(),
        out=dict(
            action="place",
            run=old.name,
            source=str(target),
            can_commit=True,
            moved_refs=["R1"],
            changed_labels=[],
            allow_hard_warnings=False,
            before_audit=clean,
            planned_audit=dict(clean, can_commit=True, top_conflicts=[]),
        ),
    )
    put(old / "placement-plan.json", plan)
    put(
        old / "native-write.json",
        dict(get(old / "native-write.json"), placement_sha256=digest(plan)),
    )
    put(old / "invoke-reply.json", dict(ok=True, movedCount=1, silkMovedCount=0, moved=[move]))
    put(
        old / "reopen-timeout.json",
        dict(
            stage="reopen",
            post_sha256=digest(get(old / "post.json")),
            placement_sha256=digest(plan),
        ),
    )
    put(
        old / "error.json",
        dict(
            phase="post-save",
            action="place",
            run=old.name,
            reconcile=True,
            status="TIMEOUT_UNKNOWN",
            ok=False,
            error="工程数据就绪超时",
        ),
    )
    patch.setattr(local_write, "check_local_root", lambda *_: None)
    patch.setattr(local_live_ops, "execute_script_with_backup_and_reopen", pytest.fail)
    verified = dict(
        plan["out"],
        ok=True,
        executed=True,
        reopened_audit=clean,
        reopened_verification=dict(
            passed=True,
            can_commit=True,
            netlist_preserved=True,
            pose_errors=[],
            non_target_drift=[],
            native=dict(passed=True),
        ),
    )
    patch.setattr(local_live_ops, "verify_reopened_placement", Mock(return_value=verified))
    patch.setattr(
        layout_pose_evidence,
        "_archive_poses",
        Mock(return_value=deepcopy((actual["poses"], actual["silk_poses"]))),
    )

    def snapshot(_backend: Any, path: Path, _env: Row, out: Path) -> LiveBoardSnapshot:
        assert path == target and out.name == "actual"
        out.mkdir()
        put(out / "live.json", actual)
        (out / "board.epro2").write_bytes(b"after")
        fields: Row = dict(
            actual,
            archive_bytes=b"after",
            poses=tuple(LiveComponentPose(**x) for x in actual["poses"]),
            silk_poses=tuple(LiveSilkscreenPose(**x) for x in actual["silk_poses"]),
        )
        return LiveBoardSnapshot(**fields)

    patch.setattr(local_write, "snapshot", snapshot)
    return old, target, lock, actual, verified


def _read(old: Path, name: str = "report") -> Row:
    run = old.parent / name
    run.mkdir()
    env = dict(roots=[str(old.parents[1])], account_uuid="u")
    return local_write.reconcile(old.parents[1], run, dict(receipt=old.name), Mock(), env)


def test_saved_place_verified_only_by_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, target, lock, _, _ = _scene(tmp_path, monkeypatch)
    files = projects.folder_files(target.parent)
    report = _read(old)
    assert report["unchanged_after_save"] and report["routes_match_baseline"]
    assert not report["frozen"] and not lock.exists(), report.get("settlement_blockers")
    assert report["reconciled_after_timeout"] and not report["write_retried"]
    assert report["status"] == get(old / "verified.json")["status"] == "VERIFIED"
    assert get(old / "error.json")["status"] == "TIMEOUT_UNKNOWN"
    assert projects.folder_files(target.parent) == files
    assert not _read(old, "second")["frozen"]


@pytest.mark.parametrize(
    "issue",
    [
        "旧冻结",
        "无超时凭据",
        "错误阶段",
        "未保存",
        "业务拒绝",
        "之前失败",
        "选错操作",
        "原请求变化",
        "计划变化",
        "基线变化",
        "保存点变化",
        "后续编辑",
        "冻结锁变化",
        "恢复进行中",
        "读回板卡变化",
        "非目标漂移",
        "目标偏移",
        "角度",
        "翻面",
        "丝印",
        "换料",
        "意外改网",
        "走线差异",
        "盘与现场矛盾",
        "DRC 不完整",
        "原生未核实",
        "业务冲突",
        "复核中变更",
        "复核中换锁",
    ],
)
def test_unconfirmed_or_conflicting_place_remains_frozen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issue: str,
) -> None:
    old, target, lock, actual, verified = _scene(tmp_path, monkeypatch)

    def update(key: str, **kwargs: Any) -> None:
        f = old / (key + ".json")
        put(f, dict(get(f), **kwargs))

    if issue == "旧冻结":
        (old / "placement-plan.json").unlink()
        (old / "reopen-timeout.json").unlink()
    elif issue == "无超时凭据":
        (old / "reopen-timeout.json").unlink()
        update("error", error="发生普通异常")
    elif issue == "错误阶段":
        update("error", phase="writing")
    elif issue == "未保存":
        before = Path(get(old / "backup.json")["backup"])
        for file in before.iterdir():
            (target.parent / file.name).write_bytes(file.read_bytes())
        post = projects.folder_files(target.parent)
        put(old / "post.json", post)
        update("reopen-timeout", post_sha256=digest(post))
    elif issue == "业务拒绝":
        update("invoke-reply", ok=False)
    elif issue == "之前失败":
        put(old / "verification-failed.json", dict(status="RECONCILE_REQUIRED"))
    elif issue == "选错操作":
        update("native-write", action="synthesize")
    elif issue == "原请求变化":
        update("request", arguments=dict(execute=True, source="其他工程"))
    elif issue == "计划变化":
        update("placement-plan", target_meta=dict(R1=[100, 100, 0, 1]))
    elif issue == "基线变化":
        (old / "before/board.epro2").write_bytes(b"unrelated")
    elif issue == "保存点变化":
        update("reopen-timeout", post_sha256="unrelated")
    elif issue == "后续编辑":
        put(target, dict(version=3))
    elif issue == "冻结锁变化":
        put(lock, dict(run="other"))
    elif issue == "恢复进行中":
        put(lock.with_suffix(".recovering"), dict(run="other"))
    elif issue == "读回板卡变化":
        actual["board_uuid"] = "other"
    elif issue == "非目标漂移":
        actual["poses"][1]["x_mil"] += 0.01
    elif issue == "目标偏移":
        actual["poses"][0].update(x_mil=116.5, y_mil=101.5)
    elif issue == "角度":
        actual["poses"][0]["angle_deg"] = 5
    elif issue == "翻面":
        actual["poses"][0]["layer"] = 2
    elif issue == "丝印":
        actual["silk_poses"][1]["x_mil"] += 0.01
    elif issue == "换料":
        actual["pcb_netlist"]["components"]["R1"]["props"]["Device"] = "other"
    elif issue == "意外改网":
        for item in ("pcb_netlist", "schematic_netlist"):
            actual[item]["components"]["R2"]["pinInfoMap"]["1"]["net"] = "GND"
    elif issue in ("走线差异", "盘与现场矛盾"):

        def routes(source: Path, _actual: Path) -> Row:
            matches = (source == target) == (issue == "走线差异")
            return dict(checked=True, passed=matches, pcb_doc_uuid="board")

        monkeypatch.setattr(verify, "compare_routes", routes)
    elif issue == "DRC 不完整":
        actual["drc_details"] = None
    elif issue == "原生未核实":
        verified["reopened_verification"]["native"]["passed"] = False
    elif issue == "业务冲突":
        verified["ok"] = False
    elif issue in ("复核中变更", "复核中换锁"):

        def replace(*_: Any) -> Row:
            put(target if issue == "复核中变更" else lock, dict(run="other"))
            return verified

        monkeypatch.setattr(local_live_ops, "verify_reopened_placement", replace)
    else:
        pytest.fail("尚未注入指定的冲突")
    result = _read(old)
    assert result["frozen"] and lock.is_file()
    assert not (old / "verified.json").exists()
    assert not result.get("reconciled_after_timeout")
    assert lock.with_suffix(".recovering").exists() == (issue == "恢复进行中")
    if issue in ("复核中变更", "复核中换锁", "盘与现场矛盾"):
        assert "restore" not in result and result["restore_blockers"]
    if issue in ("走线差异", "DRC 不完整", "之前失败", "旧冻结"):
        assert result["restore"] and not result["restore_blockers"]
    if issue == "业务冲突":
        verified["ok"] = True
        assert _read(old, "second")["frozen"]
        assert get(old / "verification-failed.json")["reconciliation"] == "report"


def test_identity_changes_do_not_match_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _, lock, actual, _ = _scene(tmp_path, monkeypatch)
    actual["project_uuid"] = "other"
    with pytest.raises(ValueError, match="工程或账号不符"):
        _read(old)
    assert lock.is_file() and not (old / "verified.json").exists()


def test_replaced_lock_survives_during_receipt_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eda_agent.safe_executor import placement_reconcile

    old, _, lock, _, _ = _scene(tmp_path, monkeypatch)

    def publish(path: Path, data: Row, **kw: Any) -> None:
        put(path, data, **kw)
        if path.parent.name == "report" and path.name == "verified.json":
            put(lock, dict(run="other"))

    monkeypatch.setattr(placement_reconcile, "put", publish)
    report = _read(old)
    assert report["frozen"] and not report["reconciled_after_timeout"]
    assert get(lock) == dict(run="other")
    assert "restore" not in report
    assert not lock.with_suffix(".recovering").exists()


def test_timeout_recognition_excludes_io_and_user_text() -> None:
    from eda_agent.safe_executor.placement_reconcile import is_reopen_timeout

    assert is_reopen_timeout(TimeoutError())
    assert is_reopen_timeout(ValueError("本地接收失败", "Error: 本地工程数据就绪超时"))
    assert is_reopen_timeout(ValueError("TIMEOUT_UNKNOWN"))
    assert not is_reopen_timeout(ValueError("重开期间磁盘变化"))
    assert not is_reopen_timeout(FileNotFoundError("C:/timeout/超时.eprj3"))
    assert not is_reopen_timeout(RuntimeError("C:/工程树就绪超时/project.eprj3"))


@pytest.mark.parametrize("case", ["首次重开超时", "写入超时", "读取失败", "其他操作", "未登记计划"])
def test_only_first_reopen_timeout_after_acknowledged_save_can_be_settled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    target = tmp_path / "board/board.eprj3"
    target.parent.mkdir()
    put(target, dict(owner_uuid="u"))
    run = tmp_path / "runs/test"
    run.mkdir(parents=True)
    backup = tmp_path / "original.epro2"
    backup.write_bytes(b"before")
    script = run / "place.js"
    script.write_text("return { ok: true };", encoding="utf8")
    monkeypatch.setattr(client, "start_desktop_client", Mock())
    backend = Mock()
    backend.local_environment.return_value = dict(account_uuid="u")
    monkeypatch.setattr(local_live_ops, "LocalBatchBackend", Mock(return_value=backend))
    monkeypatch.setattr(projects, "_own_project", lambda *_: nullcontext(("first", 1)))
    monkeypatch.setattr(local_live_ops, "_preflight_session", Mock())
    invoke = Mock(return_value=dict(ok=True))
    if case == "写入超时":
        invoke.side_effect = ValueError("TIMEOUT_UNKNOWN")
    monkeypatch.setattr(local_live_ops, "_value", invoke)
    read = Mock(
        side_effect=ValueError(
            "本地接收失败",
            "Error: 损坏" if case == "读取失败" else "Error: 本地工程数据就绪超时",
        )
    )
    monkeypatch.setattr(local_live_ops, "snapshot", read)
    with pytest.raises(ValueError, match="本地接收失败|TIMEOUT_UNKNOWN"):
        local_live_ops.execute_script_with_backup_and_reopen(
            tmp_path,
            run,
            target,
            script,
            action_label="synthesize" if case == "其他操作" else "pcb_place",
            placement_sha256=None if case == "未登记计划" else "proof",
            reusable_before_archive=backup,
            reusable_before_disk=projects.folder_files(target.parent),
        )
    assert invoke.call_count == 1 and read.call_count == int(case != "写入超时")
    assert (run / "post.json").exists() == (case != "写入超时")
    marker = run / "reopen-timeout.json"
    assert marker.exists() == (case == "首次重开超时")
    if marker.exists():
        assert get(marker) == dict(
            stage="reopen",
            placement_sha256="proof",
            post_sha256=digest(get(run / "post.json")),
        )
    assert (tmp_path / "locks" / (projects.ids(target)[1] + ".json")).is_file()
