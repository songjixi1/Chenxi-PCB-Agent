"""运行时建议不扩大任务，不掩盖原始回执。仅走本地帮助和离线返回值。"""

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eda_agent import local_api
from eda_agent.cli import local
from eda_agent.cli.local_help import GUIDES
from eda_agent.safe_executor import local_text_maps as hints


def test_help_prefers_native_without_starting_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "no-home"
    monkeypatch.setenv("EDA_AGENT_HOME", str(home))
    monkeypatch.setattr(sys, "argv", ["eda-local", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        local.main()
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "原生 CLI" in help_text and "无需初始化历史库" in help_text
    assert all(f"{key:<12} {guide[0]}" in help_text for key, guide in GUIDES.items())
    assert "replace_device" in GUIDES["eco"][2] and "授权" in GUIDES["eco"][2]
    assert "仅查" in GUIDES["doctor"][2]
    assert not home.exists()


def test_scan_does_not_start_a_design_workflow() -> None:
    for cached in (False, True):
        guide = hints.build_llm_guidance("inspect", dict(scan="run-01", cached=cached))
        assert "run-01" in guide["summary"] and ("缓存" in guide["summary"]) == cached
        assert len(guide["next_steps"]) == 1
        assert not any(word in str(guide) for word in ("index", "init", "schematic", "explore"))
    other = hints.build_llm_guidance("inspect", dict(scan="a1", target_selected=False))
    assert "未切换" in str(other)


@pytest.mark.parametrize("action", ["eco", "schematic", "synthesize", "place"])
def test_previews_do_not_propose_writing(action: str) -> None:
    preview = hints.build_llm_guidance(action, {"ok": True, "validated": True})
    assert "未执行" in preview["summary"] and "execute" not in str(preview)
    assert not preview.get("next_steps")


def test_missing_data_and_net_conflicts_get_one_targeted_step() -> None:
    blocked = dict(ok=False, blockers=["写前图板冲突，存在计划外改网风险"])
    guide = hints.build_llm_guidance("eco", blocked)
    assert "unplanned_pin_diffs" in guide["fix_hint"]["next_step"]
    assert "remove_components" not in str(guide)
    lookup = hints.build_llm_guidance("manual", dict(status="SEARCH_NEEDED"))
    assert "原厂" in lookup["next_steps"][0]
    index = hints.build_llm_guidance("index", dict(status="NO_MATCH", candidates=[]))
    assert "独立设计" in str(index) and "init" not in str(index)
    reuse = hints.build_llm_guidance("reuse", dict(ok=False, missing_material_bindings=["U1"]))
    assert "material_bindings" in str(reuse) and "原生库" in str(reuse)


def test_fix_hint_neither_repeats_private_paths_nor_guesses_materials() -> None:
    private = r"C:\private\customer\board.json"
    for action in ("eco", "synthesize", "reuse", "schematic"):
        hint = hints.build_error_fix_hint(action, "读取失败 " + private, {"source": private})
        assert private not in str(hint)
        assert "输入文件编码" not in str(hint) and "supplier_part" not in str(hint)
    page = hints.build_error_fix_hint("schematic", "缺少目标页")
    assert page["example_json"]["inspect_only"] is True


def test_material_pending_and_unknown_write_are_not_success() -> None:
    receipt = dict(status="VERIFIED_PENDING_MATERIAL", ok=True, run="r-123")
    pending = hints.build_llm_guidance("eco", receipt)
    assert "物料待确认" in pending["summary"] and "material_warnings" in str(pending)
    frozen = hints.build_llm_guidance("eco", dict(receipt, reconcile=True))
    assert "停" in frozen["summary"] and "只读对账" in str(frozen)
    assert "r-123" in str(frozen) and "物料待确认" not in str(frozen)
    unknown = hints.build_llm_guidance("place", dict(status="TIMEOUT_UNKNOWN"))
    assert "勿重发" in unknown["summary"] and "None" not in str(unknown)


def test_reopen_does_not_claim_unperformed_or_failed_drc() -> None:
    live = dict(ok=True, business_verified=True, status="VERIFIED")
    for drc, message in [
        (dict(classification="NOT_REQUESTED", passed=None), "未请求 PCB DRC"),
        (dict(classification="UNROUTED_ONLY", passed=False), "DRC 未通过"),
    ]:
        receipt = dict(ok=True, live_execution=dict(live, drc=drc))
        original = deepcopy(receipt)
        guide = hints.build_llm_guidance("synthesize", receipt)
        assert receipt == original
        assert message in guide["summary"] and "同步 PCB 并" not in str(guide)


def test_guidance_error_preserves_successful_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []

    def execute(*args: Any) -> dict[str, Any]:
        calls.append(args)
        return dict(ok=True, run="run-1", value=42)

    def broken(*args: Any) -> dict[str, Any]:
        raise KeyError("私有字段")

    monkeypatch.setenv("EDA_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(local_api, "execute_local", execute)
    monkeypatch.setattr(hints, "build_llm_guidance", broken)
    monkeypatch.setattr(sys, "argv", ["eda-local", "inspect"])
    local.main()
    response = json.loads(capsys.readouterr().out)
    assert len(calls) == 1 and response["ok"] and response["value"] == 42
    assert response["run"] == "run-1" and "私有字段" not in str(response)
