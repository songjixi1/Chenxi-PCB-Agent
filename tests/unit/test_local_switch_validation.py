"""本机执行开关回归。仅使用临时夹具，所有原生写入均在入口拦截。"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from eda_agent import local_api
from eda_agent.circuit_composer import circuit_synthesis
from eda_agent.cli import local
from eda_agent.eco_engine import revision_workflow
from eda_agent.eda_adapter import client, online_project, schematic_rewire, schematic_synthesis
from eda_agent.historical_assets import project_parser
from eda_agent.pcb_organizer import (
    electrical_layout_audit,
    generic_board,
    initial_layout,
    layout_preview,
)
from eda_agent.safe_executor import (
    local_audit,
    local_bindings,
    local_library,
    local_live_ops,
    local_skill,
)
from eda_agent.workbench import actions

INVALID: tuple[object, ...] = (
    "false",
    "true",
    "0",
    "",
    0,
    1,
    0.0,
    1.0,
    None,
    [],
    {},
    [1],
    {"a": 1},
)
MISSING = object()


class WriteReached(Exception):
    """到达模拟写入入口后立即停止。"""


@pytest.fixture
def write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Mock]:
    blocked = Mock(side_effect=AssertionError("离线测试禁止启动客户端"))
    monkeypatch.setattr(client, "start_desktop_client", blocked)
    monkeypatch.setattr(local_bindings, "resolve_source", Mock(return_value=tmp_path))
    writer = Mock(side_effect=WriteReached)
    monkeypatch.setattr(local_live_ops, "execute_script_with_backup_and_reopen", writer)
    token = local_skill.run_trace.set(None)
    yield writer
    local_skill.run_trace.reset(token)
    blocked.assert_not_called()


def _place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, conflicts: int = 0, **options: Any
) -> dict[str, Any]:
    archive = tmp_path / "fixture.epro2"
    archive.touch()
    board = {"components": [dict(des="R1", x=0, y=0, ang=0)]}
    if "reuse_run" in options:
        board["components"].append(dict(des="R2", x=140, y=0, ang=0))
    monkeypatch.setattr(online_project, "folder_files", Mock(return_value={}))
    monkeypatch.setattr(project_parser, "parse_layout_board", Mock(return_value=board))
    monkeypatch.setattr(generic_board, "layout_geometry", lambda b: b)
    monkeypatch.setattr(layout_preview, "render_layout_preview_svg", Mock())

    def audit(candidate: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        oob = ["R1"] if conflicts and candidate["components"][0]["x"] else []
        return dict(hard_passed=not oob, oob_count=len(oob), oob_components=oob)

    monkeypatch.setattr(initial_layout, "audit_initial_layout", audit)
    monkeypatch.setattr(
        electrical_layout_audit,
        "audit_electrical_layout",
        Mock(return_value={"electrical_passed": True}),
    )
    monkeypatch.setattr(local_audit, "return_path_review", Mock(return_value={}))
    return local_live_ops.execute_pcb_placement_and_reopen(
        tmp_path,
        tmp_path / "run",
        tmp_path,
        {"poses": {"R1": [10, 10, 0]}, "auto_silk": False, **options},
        reusable_before_archive=archive,
        reusable_before_disk={},
    )


@pytest.mark.parametrize("key", ["execute", "allow_hard_warnings"])
@pytest.mark.parametrize("value", INVALID)
def test_place_rejects_invalid_switches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Mock, key: str, value: object
) -> None:
    with pytest.raises(ValueError, match=rf"{key}.*布尔"):
        _place(
            tmp_path,
            monkeypatch,
            conflicts=int(key == "allow_hard_warnings"),
            **{"execute": True, key: value},
        )
    write.assert_not_called()


@pytest.mark.parametrize("key", ["execute", "allow_hard_warnings"])
@pytest.mark.parametrize("value", [True, False, MISSING])
def test_place_preview_and_hard_conflict_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Mock, key: str, value: object
) -> None:
    conflict = key == "allow_hard_warnings"
    options: dict[str, object] = {"execute": True} if conflict else {}
    if value is not MISSING:
        options[key] = value
    if value is True and not conflict:
        with pytest.raises(WriteReached):
            _place(tmp_path, monkeypatch, conflicts=int(conflict), **options)
        write.assert_called_once()
        assert write.call_args.kwargs["action_label"] == "pcb_place"
    else:
        result = _place(tmp_path, monkeypatch, conflicts=int(conflict), **options)
        write.assert_not_called()
        assert result["executed"] is False
        assert result["ok"] is (not conflict)
        if conflict:
            assert "硬几何冲突" in result["error"]


@pytest.fixture
def render(monkeypatch: pytest.MonkeyPatch) -> Mock:
    script = Mock(return_value="模拟脚本")
    monkeypatch.setattr(
        circuit_synthesis, "build_subcircuit_blueprint", Mock(return_value={"validated": True})
    )
    monkeypatch.setattr(schematic_synthesis, "write_synthesis_script", script)
    monkeypatch.setattr(schematic_rewire, "plan_schematic_rewire", Mock(return_value={"ok": True}))
    monkeypatch.setattr(schematic_rewire, "render_schematic_rewire_script", script)
    monkeypatch.setattr(
        revision_workflow,
        "plan_eco_revision",
        Mock(return_value={"validated": True, "protected_parts": []}),
    )
    monkeypatch.setattr(revision_workflow, "render_native_eco_script", script)
    return script


def _dispatch(tmp_path: Path, action: str, **options: Any) -> dict[str, Any]:
    requests: dict[str, dict[str, Any]] = {
        "synthesize": {"blueprint": {"name": "测试"}},
        "schematic": {"archive": str(tmp_path), "mode": "rewire"},
        "eco": {"archive": str(tmp_path)},
    }
    return local_skill.dispatch(tmp_path, action, {**requests[action], **options}, None)


@pytest.mark.parametrize("action", ["synthesize", "schematic", "eco"])
@pytest.mark.parametrize("key", ["execute", "sync_pcb"])
@pytest.mark.parametrize("value", INVALID)
def test_dispatch_rejects_invalid_switches(
    tmp_path: Path, write: Mock, render: Mock, action: str, key: str, value: object
) -> None:
    with pytest.raises(ValueError, match=rf"{key}.*布尔"):
        _dispatch(tmp_path, action, **{"execute": True, key: value})
    write.assert_not_called()
    render.assert_not_called()
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("action", ["synthesize", "schematic", "eco"])
@pytest.mark.parametrize("execute", [True, False, MISSING])
@pytest.mark.parametrize("sync", [True, False, MISSING])
def test_dispatch_preview_and_sync(
    tmp_path: Path, write: Mock, render: Mock, action: str, execute: object, sync: object
) -> None:
    options = {k: v for k, v in (("execute", execute), ("sync_pcb", sync)) if v is not MISSING}
    if execute is True:
        with pytest.raises(WriteReached):
            _dispatch(tmp_path, action, **options)
        write.assert_called_once()
        assert write.call_args.kwargs["include_reopen_drc"] is (
            action != "schematic" and sync is not False
        )
    else:
        result = _dispatch(tmp_path, action, **options)
        assert "script_file" in result and "live_execution" not in result
        write.assert_not_called()
    render.assert_called_once()
    if action != "schematic":
        assert render.call_args.kwargs["sync_pcb"] is (sync is not False)


@pytest.mark.parametrize("key", ["execute", "sync_pcb", "allow_hard_warnings"])
@pytest.mark.parametrize("value", INVALID)
def test_api_rejects_before_workbench_or_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: object
) -> None:
    begin = Mock(return_value={"ok": False})
    execute = Mock(return_value={"ok": True})
    monkeypatch.setattr(actions, "begin", begin)
    monkeypatch.setattr(actions, "command", execute)
    monkeypatch.setattr(local_api, "_execute", execute)
    for action, extra in (("place", {"scope": "s"}), ("place", {}), ("workbench", {})):
        with pytest.raises(ValueError, match=rf"{key}.*布尔"):
            local_api.execute_local(tmp_path, action, {key: value, **extra}, None)
    begin.assert_not_called()
    execute.assert_not_called()


@pytest.mark.parametrize(
    "key",
    """
    auto_silk allow_silk_font_shrink strict_electrical check_3d verify_gerber_silk
    include_sheet_frame place_net_flags arrange_internal inspect_only save_card
    switch_project switch_library select_library auto_create install list_libraries
    from_draft auto_schematic_layout require_complete refresh complete_onboarding
    save_material_proposals use_material_proposals save_reuse_constraints routing routing_select
""".split(),
)
def test_other_switches_cannot_reach_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    begin = Mock(return_value={"ok": False})
    monkeypatch.setattr(actions, "begin", begin)
    with pytest.raises(ValueError, match=rf"{key}.*布尔"):
        local_api.execute_local(tmp_path, "place", {"scope": "s", key: "false"}, None)
    begin.assert_not_called()


@pytest.mark.parametrize(
    "options,key",
    [
        ({"routing_probe": {"enabled": 0}}, "enabled"),
        ({"routing_capacity": {"enabled": None}}, "enabled"),
        ({"routing_capacity": {"probe_order": "false"}}, "probe_order"),
        ({"channels": [{"keep_identity": 1}]}, "keep_identity"),
    ],
)
def test_nested_switches_rejected_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], key: str
) -> None:
    execute = Mock()
    monkeypatch.setattr(local_api, "_execute", execute)
    with pytest.raises(ValueError, match=rf"{key}.*布尔"):
        local_api.execute_local(
            tmp_path, "reuse" if "channels" in options else "review", options, None
        )
    execute.assert_not_called()


@pytest.mark.parametrize("key", ["auto_schematic_layout", "require_complete", "save_card"])
def test_direct_reuse_validates_before_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    select = Mock(return_value={})
    monkeypatch.setattr(local_library, "_indexed_reuse", select)
    with pytest.raises(ValueError, match=rf"{key}.*布尔"):
        local_library.derive_reuse_plan(tmp_path, tmp_path, {key: 0})
    select.assert_not_called()


@pytest.fixture
def cli_execute(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setattr(local_bindings, "installed_home", Mock(return_value=tmp_path))
    execute = Mock(return_value={"ok": True})
    monkeypatch.setattr(local_api, "execute_local", execute)
    return execute


@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--execute"]])
def test_cli_rejects_invalid_json_before_override(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_execute: Mock,
    flags: list[str],
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["eda-local", "place", "--json", '{"execute":"false"}', *flags]
    )
    with pytest.raises(SystemExit) as exc:
        local.main()
    assert exc.value.code == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "execute" in error and "布尔" in error
    cli_execute.assert_not_called()


def test_cli_conflicting_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cli_execute: Mock
) -> None:
    monkeypatch.setattr(sys, "argv", ["eda-local", "place", "--execute", "--dry-run"])
    with pytest.raises(SystemExit) as exc:
        local.main()
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--execute" in error and "--dry-run" in error
    cli_execute.assert_not_called()


@pytest.mark.parametrize("flag,expected", [("--dry-run", False), ("--execute", True)])
def test_cli_overrides_valid_execute(
    monkeypatch: pytest.MonkeyPatch, cli_execute: Mock, flag: str, expected: bool
) -> None:
    data = json.dumps({"execute": not expected})
    monkeypatch.setattr(sys, "argv", ["eda-local", "place", "--json", data, flag])
    local.main()
    cli_execute.assert_called_once()
    assert cli_execute.call_args.args[2]["execute"] is expected


def test_cli_dry_run_previews_input_file_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write: Mock,
    render: Mock,
) -> None:
    request = tmp_path / "request.json"
    request.write_text(
        '{"execute":true,"sync_pcb":false,"blueprint":{"name":"测试"}}', encoding="utf-8"
    )
    monkeypatch.setattr(local_bindings, "installed_home", Mock(return_value=tmp_path))
    monkeypatch.setattr(
        sys, "argv", ["eda-local", "synthesize", "--input-file", str(request), "--dry-run"]
    )
    local.main()
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and "script_file" in result and "live_execution" not in result
    render.assert_called_once()
    assert render.call_args.kwargs["sync_pcb"] is False
    write.assert_not_called()


def test_reuse_only_writes_silkscreen_of_its_own_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eda_agent.safe_executor import reuse_flow

    monkeypatch.setattr(reuse_flow, "merge_poses", lambda *args: ({"R1": [10, 10, 0]}, []))
    organizer = Mock(return_value={"silk_moves": [{"designator": "R1"}, {"designator": "R2"}]})
    monkeypatch.setattr(generic_board, "organize_silkscreen", organizer)
    result = _place(tmp_path, monkeypatch, auto_silk=True, reuse_run="origin")
    assert organizer.call_args.kwargs["fixed_labels"] == {"R2"}
    assert result["silk_plan"]["move_count"] == 1
    assert result["executed"] is False
