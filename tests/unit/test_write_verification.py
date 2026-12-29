"""写入状态机、重开检查、冻结与凭证恢复的离线回放。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.batch_local import LocalBatchBackend
from eda_agent.safe_executor import local_write, route_equivalence
from eda_agent.safe_executor import write_verification as verify
from eda_agent.safe_executor.local_skill import get, put

Row = dict[str, Any]


def _drc(*errors: Row) -> Row:
    return dict(
        drc_summary=dict(
            passed=not errors, complete=True, total_items=len(errors), source="checkDetailed"
        ),
        drc_details=dict(
            state="failed" if errors else "passed",
            totalCount=len(errors),
            failedItems=0,
            violations=list(errors),
            groups=[dict(name="Connection Error", count=int(bool(errors)))],
        ),
    )


def test_drc_distinguishes_missing_unchecked_incomplete_and_failure() -> None:
    skipped = verify.evaluate_drc({}, None, required=False)
    assert skipped["classification"] == "NOT_REQUESTED" and skipped["passed"] is None
    assert verify.evaluate_drc(_drc(), None, required=True)["passed"]
    assert verify.evaluate_drc({}, None, required=True)["classification"] == "MISSING"
    contradictory = _drc()
    contradictory["drc_summary"]["total_items"] = 1
    partial = _drc()
    partial["drc_details"]["failedItems"] = 1
    missing_groups = _drc()
    del missing_groups["drc_details"]["groups"]
    for case in [contradictory, partial, missing_groups]:
        check = verify.evaluate_drc(case, None, required=True)
        assert not check["accepted"] and check["classification"] == "INCOMPLETE"
    failure = verify.evaluate_drc(_drc(dict(errorType="Short Circuit")), None, required=True)
    assert failure["checked"] and not failure["accepted"]


def test_only_fully_explained_blank_board_gets_stage_acceptance() -> None:
    board = dict(
        routing_summary={"LINE": 0, "VIA": 0},
        components=[
            dict(des=f"R{i}", pid=str(i), pads=[dict(id="a", num="1", net="SIG")]) for i in range(2)
        ],
    )
    source = _drc(*(dict(errorType="No Connection", obj1=f"{i}a") for i in range(2)))
    result = verify.evaluate_drc(source, board, required=True)
    assert result["accepted"] and result["classification"] == "UNROUTED_ONLY"
    assert not result["passed"]
    assert not verify.evaluate_drc(source, None, required=True)["accepted"]
    assert not verify.evaluate_drc(source, dict(board, routing_summary={"LINE": 1}), required=True)[
        "accepted"
    ]


def _prepare(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    run: Path | None = None,
    action: str = "pcb_place",
) -> tuple[Path, Path, Path, Row]:
    run = run or home / "runs" / "native"
    target = home / "board" / "board.eprj3"
    target.parent.mkdir()
    put(target, dict(owner_uuid="u", version=1))
    uid = projects.ids(target)[1]
    (run / "before").mkdir(parents=True)
    (run / "reopened").mkdir()
    lock = home / "locks" / (uid + ".json")
    marker = dict(project=uid, action=action, source=str(target))
    baseline: Row = dict(
        project_uuid=uid,
        account_uuid="u",
        pcb_doc_uuid="board",
        board_uuid="b",
        poses=[],
        page_uuids=["page"],
        schematic_uuid="sch",
        silk_poses=[],
        pcb_netlist={},
        schematic_netlist={},
        drc_summary=None,
        drc_details=None,
    )
    (run / "before/board.epro2").write_bytes(b"baseline")
    put(run / "before/live.json", baseline)
    with local_write.exclusive(home, target, run):
        disk = projects.folder_files(target.parent)
        local_write.backup(home, target, run, disk)
        put(run / "native-write.json", dict(marker, account="u", drc_required=True))
        (run / "writing").touch()
        put(target, dict(owner_uuid="u", version=2))
        put(run / "post.json", projects.folder_files(target.parent))
        (run / "reopened/board.epro2").write_bytes(b"after")
        put(run / "reopened/live.json", dict(baseline, **_drc()))
        pending = dict(marker, ok=False, status="PENDING_VERIFICATION")
        put(run / "pending-verification.json", pending)
    assert lock.exists() and not (run / "verified.json").exists()
    proof = dict(passed=True, hard_passed=True)
    result = dict(run=run.name, ok=True, live_execution=pending, reopened_verification=proof)
    monkeypatch.setattr(
        verify, "compare_routes", lambda *_: dict(checked=True, passed=True, pcb_doc_uuid="board")
    )
    return run, target, lock, result


@pytest.mark.parametrize(
    "fault", ["正常", "布局", "复用", "走线", "缺DRC", "短路", "后续编辑", "锁变更"]
)
def test_lock_until_full_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    run, target, lock, result = _prepare(tmp_path, monkeypatch)
    live = run / "reopened/live.json"
    if fault == "走线":
        monkeypatch.setattr(verify, "compare_routes", lambda *_: dict(checked=True, passed=False))
    elif fault == "布局":
        result["reopened_verification"]["hard_passed"] = False
    elif fault == "复用":
        result["ok"] = False
    elif fault == "缺DRC":
        put(live, dict(get(live), drc_details=None))
    elif fault == "短路":
        put(live, dict(get(live), **_drc(dict(errorType="Short Circuit"))))
    elif fault in ("后续编辑", "锁变更"):
        put(target if fault == "后续编辑" else lock, dict(version=3))
        with pytest.raises(ValueError):
            verify.finish_live_write(tmp_path, run, result)
        assert not (run / "verified.json").exists() and lock.exists()
        return
    verify.finish_live_write(tmp_path, run, result, board={})
    passed = fault == "正常"
    assert result["ok"] is passed and result["live_execution"]["ok"] is passed
    assert (run / "verified.json").exists() is passed
    assert lock.exists() != passed
    if not passed:
        assert result["reconcile"] and (run / "verification-failed.json").exists()
        assert not result["reopened_verification"]["passed"]


@pytest.mark.parametrize("drift", ["无", "对账前", "对账后", "恢复时残线"])
def test_native_reconcile_and_guarded_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    previous, target, lock, result = _prepare(tmp_path, monkeypatch)
    result["ok"] = False
    verify.finish_live_write(tmp_path, previous, result)
    env = dict(roots=[str(tmp_path)], account_uuid="u")
    backend = cast(LocalBatchBackend, SimpleNamespace(ensure_closed=lambda _: None))
    monkeypatch.setattr(local_write, "check_local_root", lambda *_: None)
    monkeypatch.setattr(local_write, "_copy_signature", lambda b: b)
    monkeypatch.setattr(
        route_equivalence,
        "compare_routes",
        lambda *_: dict(passed=drift != "恢复时残线"),
    )

    def read(_backend: Any, path: Path, _env: Row, out: Path) -> Any:
        out.mkdir()
        folder = "before" if get(path)["version"] == 1 else "reopened"
        raw = (previous / folder / "board.epro2").read_bytes()
        put(out / "live.json", dict(get(previous / folder / "live.json"), **_drc()))
        (out / "board.epro2").write_bytes(raw)
        return SimpleNamespace(project_uuid=projects.ids(path)[1], archive_bytes=raw)

    monkeypatch.setattr(local_write, "snapshot", read)
    report = tmp_path / "runs" / "report"
    report.mkdir()
    if drift == "对账前":
        put(target, dict(owner_uuid="u", version=3))
    data = dict(receipt=previous.name, reconciliation=report.name)
    preview = local_write.reconcile(tmp_path, report, data, backend, env)
    put(report / "result.json", dict(action="reconcile", **preview))
    assert preview["frozen"] and lock.exists()
    if drift == "对账前":
        assert "restore" not in preview and preview["restore_blockers"]
        return
    restore = tmp_path / "runs" / "restore"
    restore.mkdir()
    with pytest.raises(ValueError, match="确认"):
        local_write.restore(tmp_path, restore, data, None, backend, env)
    assert get(target)["version"] == 2 and lock.exists()
    if drift == "对账后":
        put(target, dict(owner_uuid="u", version=3))
    if drift != "无":
        with pytest.raises(ValueError, match="变化|差异"):
            local_write.restore(tmp_path, restore, data, preview["restore"], backend, env)
        assert lock.exists() and not (restore / "verified.json").exists()
        if drift == "对账后":
            assert get(target)["version"] == 3
        return
    restored = local_write.restore(tmp_path, restore, data, preview["restore"], backend, env)
    assert restored["restored"] and restored["comparison"]["routes"]
    assert not restored["drc_compared"] and restored["reopened_drc"]["passed"]
    assert get(target)["version"] == 1 and not lock.exists()
    assert (restore / "verified.json").is_file()
