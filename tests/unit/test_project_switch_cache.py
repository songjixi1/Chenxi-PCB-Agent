"""双工程同名主板的离线切换与写入边界回归。"""

from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from eda_agent.circuit_composer import circuit_synthesis
from eda_agent.eco_engine import revision_workflow
from eda_agent.eda_adapter import client, online_project, schematic_rewire, schematic_synthesis
from eda_agent.eda_adapter import local_skill as native
from eda_agent.historical_assets import project_parser
from eda_agent.module_engine import context_rules
from eda_agent.pcb_organizer import generic_board
from eda_agent.safe_executor import (
    circuit_info,
    local_audit,
    local_bindings,
    local_design,
    local_live_ops,
    local_skill,
    local_write,
    reuse_context,
)


class WriteReached(Exception):
    pass


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    home = tmp_path / "home"
    env = dict(account_uuid="user", mode="local", roots=[str(tmp_path)])
    live = {}
    for name in ("A", "B"):
        path = tmp_path / name / f"{name}.eprj3"
        path.parent.mkdir()
        local_skill.put(path, dict(name=name, board="Board1"))
        live[path] = dict(
            account_uuid="user",
            project_uuid=online_project.ids(path)[1],
            board_uuid="board-" + name,
            pcb_doc_uuid="pcb-" + name,
        )
    a, b = live

    def snapshot(_: Any, src: Path, env: Any, out: Path) -> SimpleNamespace:
        out.mkdir()
        (out / "board.epro2").write_bytes(src.read_bytes())
        local_skill.put(out / "live.json", live[src])
        return SimpleNamespace(**live[src], poses=[], drc_summary={})

    def inspect(**args: Any) -> dict[str, Any]:
        return local_skill.dispatch(home, "inspect", {"component": "U1", **args}, None)

    snap = Mock(side_effect=snapshot)
    write = Mock(side_effect=WriteReached)
    audit = Mock(return_value={})
    monkeypatch.setattr(client, "start_desktop_client", Mock(return_value=Mock(version="test")))
    monkeypatch.setattr(
        local_skill, "LocalBatchBackend", Mock(return_value=Mock(local_environment=lambda: env))
    )
    monkeypatch.setattr(local_skill, "snapshot", snap)
    monkeypatch.setattr(native, "fabrication", Mock(return_value={}))
    monkeypatch.setattr(context_rules, "build_dynamic_context", Mock(return_value={}))
    monkeypatch.setattr(
        project_parser,
        "parse_layout_board",
        lambda path: dict(components=[], archive_sha256=sha256(path.read_bytes()).hexdigest()),
    )
    # 假归档只存切换标记。同步替换复用入口已导入的解析函数，避免依赖测试收集顺序。
    monkeypatch.setattr(reuse_context, "parse_layout_board", project_parser.parse_layout_board)
    monkeypatch.setattr(generic_board, "layout_geometry", Mock(return_value={}))
    monkeypatch.setattr(local_design, "search", Mock(return_value=({"status": "ok"}, [])))
    monkeypatch.setattr(local_design, "ink_check", Mock(return_value={"clear": True}))
    monkeypatch.setattr(local_audit, "baseline", audit)
    monkeypatch.setattr(local_audit, "return_path_review", Mock(return_value={}))
    monkeypatch.setattr(
        circuit_info, "build_index", lambda *args: dict(source=str(args[-1]), components={})
    )
    monkeypatch.setattr(local_live_ops, "execute_script_with_backup_and_reopen", write)
    monkeypatch.setattr(local_live_ops, "execute_pcb_placement_and_reopen", write)
    monkeypatch.setattr(local_write, "apply", write)
    monkeypatch.setattr(
        circuit_synthesis, "build_subcircuit_blueprint", Mock(return_value={"validated": True})
    )
    monkeypatch.setattr(schematic_synthesis, "write_synthesis_script", Mock(return_value="script"))
    monkeypatch.setattr(schematic_rewire, "plan_schematic_rewire", Mock(return_value={"ok": True}))
    monkeypatch.setattr(
        schematic_rewire, "render_schematic_rewire_script", Mock(return_value="script")
    )
    monkeypatch.setattr(
        revision_workflow,
        "plan_eco_revision",
        Mock(return_value=dict(validated=True, protected_parts=[])),
    )
    monkeypatch.setattr(revision_workflow, "render_native_eco_script", Mock(return_value="script"))
    token = local_skill.run_trace.set(None)
    circuit_info.build_and_save(home, b, {}, {}, {}, scan="cached-b")
    assert circuit_info.cached_query(home, {"component": "U1"}, b)
    yield SimpleNamespace(
        home=home,
        a=a,
        b=b,
        live=live,
        inspect=inspect,
        snap=snap,
        marker=home / "current-project.json",
        write=write,
        env=env,
        audit=audit,
    )
    local_skill.run_trace.reset(token)


@pytest.mark.parametrize("first", [True, False])
def test_binding_bypasses_cache(lab: SimpleNamespace, first: bool) -> None:
    old = None
    if not first:
        lab.inspect(source=str(lab.a))
        old = local_bindings.selected(lab.home)["selection"]
    lab.snap.reset_mock()
    result = lab.inspect(source=str(lab.b), switch_project=not first)
    lab.snap.assert_called_once()
    assert result["target_selected"] and not result.get("cached")
    assert local_bindings.selected(lab.home)["selection"] != old
    assert lab.inspect()["source"] == str(lab.b)


@pytest.mark.parametrize("refresh", [False, True])
def test_view_only(lab: SimpleNamespace, refresh: bool) -> None:
    lab.inspect(source=str(lab.a))
    old = lab.marker.read_bytes()
    result = lab.inspect(source=str(lab.b), refresh=refresh)
    assert bool(result.get("cached")) != refresh
    assert result["target_selected"] is False and result["target_note"]
    assert lab.marker.read_bytes() == old
    assert lab.inspect()["source"] == str(lab.a)


@pytest.mark.parametrize(
    "failure", ["account", "project_uuid", "board_uuid", "pcb_doc_uuid", "audit"]
)
def test_failed_switch(lab: SimpleNamespace, failure: str) -> None:
    lab.inspect(source=str(lab.a))
    old = lab.marker.read_bytes()
    target = lab.b
    if failure == "account":
        lab.env["account_uuid"] = lab.live[target]["account_uuid"] = "other"
    elif failure == "audit":
        lab.audit.side_effect = ValueError("检查失败")
    else:
        target = lab.a
        lab.live[target][failure] = "changed"
    with pytest.raises(ValueError):
        lab.inspect(source=str(target), switch_project=True)
    assert lab.marker.read_bytes() == old


@pytest.mark.parametrize("action", ["apply", "place", "eco", "schematic", "synthesize"])
@pytest.mark.parametrize("stale", [True, False])
def test_write_target(lab: SimpleNamespace, action: str, stale: bool) -> None:
    for src in (lab.a, lab.b):
        scan = lab.inspect(source=str(src), switch_project=True, refresh=True)["scan"]
        draft = lab.home / "runs" / src.stem
        draft.mkdir()
        local_skill.put(draft / "binding.json", local_bindings.selected(lab.home))
        local_skill.put(draft / "design.json", dict(scan=scan))
    draft = lab.home / "runs" / ("A" if stale else "B")
    args = dict(draft=draft.name)
    if action != "apply":
        args = dict(
            scan=local_skill.get(draft / "design.json")["scan"],
            execute=True,
            blueprint={"name": "test"},
            mode="rewire",
        )
    if stale:
        with pytest.raises(ValueError, match="工程|目标"):
            local_skill.dispatch(lab.home, action, args, None)
        lab.write.assert_not_called()
    else:
        with pytest.raises(WriteReached):
            local_skill.dispatch(lab.home, action, args, None)
        lab.write.assert_called_once()


@pytest.mark.parametrize("key", ["archive", "source_archive", "plan", "host_archive"])
def test_foreign_archive(lab: SimpleNamespace, key: str) -> None:
    archive = Path(lab.inspect(source=str(lab.a))["run"]) / "before/board.epro2"
    lab.inspect(source=str(lab.b), switch_project=True, refresh=True)
    args = dict(source=str(lab.b), execute=True, blueprint={"name": "test"})
    args[key] = dict(source_archive=str(archive)) if key == "plan" else str(archive)
    with pytest.raises(ValueError, match="工程|目标"):
        local_skill.dispatch(lab.home, "synthesize", args, None)
    lab.write.assert_not_called()
    local_skill.dispatch(lab.home, "eco", dict(archive=str(archive), execute=False), None)


def test_reselect_same_project_invalidates_old_scan(lab: SimpleNamespace) -> None:
    first = lab.inspect(source=str(lab.a))
    old = local_bindings.selected(lab.home)
    lab.inspect(source=str(lab.a), switch_project=True)
    assert old["selection"] != local_bindings.selected(lab.home)["selection"]
    with pytest.raises(ValueError, match="工程"):
        local_skill.dispatch(lab.home, "place", dict(scan=first["scan"], execute=True), None)
    lab.write.assert_not_called()


@pytest.mark.parametrize("conflict", ["plan", "plan_run", "generated", "replaced", "live"])
def test_mixed_sources(
    lab: SimpleNamespace, conflict: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = lab.inspect(source=str(lab.a))
    b = lab.inspect(source=str(lab.b), switch_project=True)
    args: dict[str, Any] = dict(scan=b["scan"], execute=True, source=str(lab.b))
    foreign = dict(source_archive=str(Path(a["run"]) / "before/board.epro2"))
    before = Path(b["run"]) / "before"
    if conflict == "plan":
        args["plan"] = dict(project_uuid=lab.live[lab.a]["project_uuid"])
    elif conflict == "plan_run":
        local_skill.put(Path(a["run"]) / "eco-plan.json", foreign)
        args["plan_run"] = a["scan"]
    elif conflict == "generated":
        monkeypatch.setattr(
            revision_workflow,
            "plan_eco_revision",
            Mock(return_value=dict(validated=True, protected_parts=[], **foreign)),
        )
    elif conflict == "replaced":
        (before / "board.epro2").write_bytes(lab.a.read_bytes())
    else:
        local_skill.put(before / "live.json", dict(lab.live[lab.b], board_uuid="board-A"))
    with pytest.raises(ValueError, match="工程"):
        local_skill.dispatch(lab.home, "eco", args, None)
    lab.write.assert_not_called()


def test_result_save_failure_keeps_old_binding(
    lab: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab.inspect(source=str(lab.a))
    old = lab.marker.read_bytes()
    save = local_skill.put

    def fail_result(path: Path, value: Any, *, new: bool = False) -> None:
        if path.name == "result.json":
            raise OSError("结果写入失败")
        save(path, value, new=new)

    monkeypatch.setattr(local_skill, "put", fail_result)
    with pytest.raises(OSError, match="结果写入失败"):
        lab.inspect(source=str(lab.b), switch_project=True)
    assert lab.marker.read_bytes() == old


@pytest.mark.parametrize("foreign", [True, False])
def test_standalone_archive_board_identity(
    lab: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, foreign: bool
) -> None:
    from eda_agent.safe_executor import historical_source

    lab.inspect(source=str(lab.b))
    source = lab.a if foreign else lab.b
    archive = lab.home / "standalone.epro2"
    archive.write_bytes(source.read_bytes())

    def board(path: Path) -> SimpleNamespace:
        name = local_skill.get(path)["name"]
        pcb = SimpleNamespace(uuid="pcb-" + name, board="board-" + name)
        return SimpleNamespace(documents=[pcb])

    monkeypatch.setattr(historical_source, "_archive_host", board)
    monkeypatch.setattr(local_bindings, "folder_snapshot", board)
    monkeypatch.setattr(historical_source, "host_pcbs", lambda docs: docs)
    monkeypatch.setattr(historical_source, "_meta", lambda pcb: dict(board=pcb.board))
    args = dict(archive=str(archive), mode="rewire", execute=True)
    if foreign:
        with pytest.raises(ValueError, match="目标工程"):
            local_skill.dispatch(lab.home, "schematic", args, None)
        lab.write.assert_not_called()
    else:
        with pytest.raises(WriteReached):
            local_skill.dispatch(lab.home, "schematic", args, None)
        lab.write.assert_called_once()


def test_explicit_target_requires_switch(lab: SimpleNamespace) -> None:
    lab.inspect(source=str(lab.a))
    old = lab.marker.read_bytes()
    with pytest.raises(ValueError, match="切换工程"):
        local_skill.dispatch(lab.home, "place", dict(source=str(lab.b), execute=True), None)
    assert lab.marker.read_bytes() == old
    lab.write.assert_not_called()
