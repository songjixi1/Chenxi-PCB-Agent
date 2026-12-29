"""历史布局从一次派生到试排、微调与写前基线复核。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eda_agent.cli.brief import brief
from eda_agent.eda_adapter.online_project import folder_files
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.local_api import execute_local
from eda_agent.pcb_organizer.generic_board import box_gap, layout_geometry, world_bbox
from eda_agent.safe_executor.local_skill import get, parse_switches, put
from eda_agent.safe_executor.place_context import continue_preview, keep_preview, suggest
from eda_agent.safe_executor.reuse_context import inherit_layout
from eda_agent.safe_executor.reuse_flow import merge_poses
from tests.unit.test_p0_reuse_layout import _derived


def _scene(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    data, _ = _derived(tmp_path, dict(prefix="M"))
    board = layout_geometry(parse_layout_board(tmp_path / "source.epro2"))
    board.update(
        outline=dict(
            min_x=0.0, max_x=700.0, min_y=0.0, max_y=500.0, width_mil=700.0, height_mil=500.0
        ),
        outline_verified=True,
    )
    board["components"] = [dict(p, des="M_" + p["des"]) for p in board["components"]]
    return dict(data, auto_fit=True), board


def _try(
    home: Path, data: dict[str, Any], b: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    raw, proofs = merge_poses(home, data, {c["des"]: c for c in b["components"]})
    targets, report, _ = suggest(home, data, b, raw, proofs, parse_switches(data))
    return targets, report, proofs


def test_keep_intact_and_honor_rotation(tmp_path: Path) -> None:
    d, b = _scene(tmp_path)
    old = deepcopy(b)
    targets, report, proofs = _try(tmp_path, dict(d, group_rotation_deg=90), b)
    assert report["preserved"] == [sorted(targets)] and report["intact_found"]
    x, y, a, z = targets["M_X1"]
    assert targets["M_X4"] == (x - 50, y + 300, 90, 1) and (a, z) == (90, 1)
    assert b == old and proofs[0]["target_poses"] == targets


def test_manual_members_and_no_implicit_board_moves(tmp_path: Path) -> None:
    d, b = _scene(tmp_path)
    data: dict[str, Any] = dict(
        d, channels=[dict(members=["M_X1", "M_X2"])], poses={"M_X3": [450, 250, 0, 1]}
    )
    targets, report, _ = _try(tmp_path, data, b)
    assert set(targets) == {"M_X1", "M_X2", "M_X3"} and report["explicit"] == ["M_X3"]
    assert targets["M_X3"] == (450, 250, 0, 1)
    assert report["preserved"] == [["M_X1", "M_X2"]]
    data["channels"][0].update(source_anchor="X1", pcb_anchor_x_mil=250, pcb_anchor_y_mil=320)
    manual, r, _ = _try(tmp_path, data, b)
    assert r["status"] == "EXPLICIT" and manual["M_X1"][:2] == [250, 320]


def test_avoid_explicit_zones_and_old_text(tmp_path: Path) -> None:
    d, b = _scene(tmp_path)
    b["board_strings"] = [
        dict(text="ABC", x=190, y=120, layer=3, font_size=30, origin="LEFT_BOTTOM")
    ]
    zone: dict[str, Any] = dict(side="Both", width_mm=3, box_mil=[0, 0, 340, 500])
    targets, _, _ = _try(tmp_path, dict(d, reserved_zones=[zone]), b)
    for c in b["components"]:
        box = world_bbox(c["bbox"], *targets[c["des"]][:3])
        assert box_gap(box, zone["box_mil"]) >= 14.999
    zone["box_mil"] = [0, 0, 700, 500]
    with pytest.raises(ValueError, match="未找到候选"):
        _try(tmp_path, dict(d, reserved_zones=[zone]), b)


def test_only_verified_additions_and_requested_module(tmp_path: Path) -> None:
    d, b = _scene(tmp_path)
    b["components"].extend(
        [
            dict(b["components"][0], des=k, x=630, y=260 + i * 100)
            for i, k in enumerate(["J7", "OLD1", "OLD2"])
        ]
    )
    prior = tmp_path / "runs" / "added"
    prior.mkdir()
    put(
        prior / "request.json",
        dict(
            action="synthesize",
            arguments=dict(reuse_run=d["reuse_run"], components=[dict(designator="J7")]),
        ),
    )
    result: dict[str, Any] = dict(
        ok=True,
        verification=dict(pcb_sync_passed=True),
        blueprint=dict(expected_pin_nets={"J7": {}, "OLD1": {}}),
    )
    put(prior / "result.json", result)
    request = inherit_layout(
        tmp_path, dict(reopened_run="added", auto_fit=True, poses={"M_X4": [600, 80, 0]})
    )
    targets, report, _ = _try(tmp_path, request, b)
    assert report["additions"] == ["J7"] and set(targets) == {"J7", "M_X1", "M_X2", "M_X3", "M_X4"}
    assert not inherit_layout(
        tmp_path, dict(reopened_run="added", poses={"M_X4": [600, 80, 0]})
    ).get("reuse_run")
    result["verification"]["pcb_sync_passed"] = False
    put(prior / "result.json", result)
    assert "J7" not in _try(tmp_path, request, b)[0]


def _draft(tmp_path: Path, **extras: object) -> tuple[Path, Path, Path]:
    target = tmp_path / "board" / "board.eprj3"
    target.parent.mkdir()
    put(target, {"name": "board"})
    home = tmp_path / "state"
    preview = home / "runs" / "draft"
    (preview / "before").mkdir(parents=True)
    (preview / "before/board.epro2").write_bytes(b"baseline")
    data = dict(
        auto_fit=True,
        execute=False,
        verify_gerber_silk=True,
        all_labels=False,
        reuse_run="first",
        **extras,
    )
    out = dict(source=str(target), action="place", run="draft", executed=False, can_commit=True)
    keep_preview(
        preview,
        data,
        folder_files(target.parent),
        out,
        {"X1": (60.0, 100.0, 270.0, 2), "X2": (20.0, 70.0, 0.0, 1)},
    )
    put(preview / "result.json", out)
    return home, preview, target


def test_resume_preserves_all_other_coords_and_no_authorization(tmp_path: Path) -> None:
    h, _, target = _draft(tmp_path)
    q = continue_preview(h, dict(place_run="draft", poses={"X1": {"x_mil": 48}}))
    assert q["poses"] == {"X1": (48.0, 100.0, 270.0, 2), "X2": [20.0, 70.0, 0.0, 1]}
    assert not q.get("execute") and q["verify_gerber_silk"] and not q["auto_fit"]
    assert q["source"] == str(target) and q["reuse_run"] == "first"
    assert "poses" not in continue_preview(h, dict(place_run="draft", group_rotation_deg=90))
    assert continue_preview(h, dict(place_run="draft", execute=True))["execute"]


@pytest.mark.parametrize(
    "case", ["other", "record", "archive", "disk", "selection", "executed", "scope"]
)
def test_resume_only_preview_same_identity_and_version(tmp_path: Path, case: str) -> None:
    h, p, target = _draft(tmp_path, scope="s" if case == "scope" else None)
    request = dict(place_run="draft", execute=True)
    if case == "other":
        request["source"] = str(p / "result.json")
    elif case == "record":
        put(p / "layout-input.json", dict(get(p / "layout-input.json"), poses={}))
    elif case == "disk":
        target.write_text("changed", encoding="utf8")
    elif case == "selection":
        request["reuse_run"] = "another"
    elif case == "executed":
        put(p / "result.json", dict(get(p / "result.json"), executed=True))
    elif case == "archive":
        (p / "before/board.epro2").write_bytes(b"changed")
    with pytest.raises(ValueError):
        continue_preview(h, request)


def test_ordinary_preview_and_resume_without_opening_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eda_agent.eda_adapter import client
    from eda_agent.historical_assets import project_parser

    _, b = _scene(tmp_path)
    h, prev, target = _draft(tmp_path)
    put(prev / "layout-input.json", get(prev / "layout-input.json"))
    scan = h / "runs" / "read"
    (scan / "before").mkdir(parents=True)
    (scan / "before/board.epro2").write_bytes(b"offline")
    put(scan / "disk.json", folder_files(target.parent))
    monkeypatch.setattr(project_parser, "parse_layout_board", lambda *_: deepcopy(b))
    monkeypatch.setattr(client, "start_desktop_client", lambda: pytest.fail("不得重开"))
    out = execute_local(
        h, "place", dict(source=str(target), scan="read", poses={"M_X3": [330, 244, 90]}), None
    )
    assert out["ok"] and out["placement"]["poses"]["M_X3"][:2] == (330, 244)
    use = brief("place", out, Path("first.json"))
    assert use["resume"]["place_run"] == out["run"]
    new = execute_local(
        h, "place", dict(place_run=out["run"], poses={"M_X3": dict(y_mil=265)}), None
    )
    assert new["ok"] and not new["executed"] and new["target_count"] == 1
    assert new["placement"]["poses"]["M_X3"] == (330.0, 265.0, 90, 1)


@pytest.mark.parametrize("parent", [{"reuse_run": "one"}, {"reuse_runs": ["one", "two"]}])
def test_cli_keeps_additions_separate_from_a_standalone_blueprint(parent: dict[str, Any]) -> None:
    from eda_agent.cli.local import _normalize_request_aliases

    extra = dict(
        components=[{"designator": "J8", "pins": {"1": "BUS"}}],
        host_pin_links=[dict(designator="U1", pin="2", net="BUS")],
    )
    original = dict(**extra, **parent)
    assert _normalize_request_aliases("synthesize", original) == original
    independent = _normalize_request_aliases("synthesize", extra)
    assert independent["blueprint"]["components"] == extra["components"]
    assert independent["blueprint"]["host_pin_links"] == extra["host_pin_links"]


def test_page_selector_rejects_new_title_prior_to_native_write(tmp_path: Path) -> None:
    from eda_agent.safe_executor.reuse_context import _check_page

    target = tmp_path / "proj.eprj3"
    put(target, dict(profile=dict(sheets={"p1": dict(title="电源页")})))
    for key in [{}, dict(page_name="电源页"), dict(page_uuid="p1")]:
        _check_page(target, key)
    for bad in [dict(page_name="复用的新标题"), dict(page_uuid="p2", page_name="电源页")]:
        with pytest.raises(ValueError, match="电源页"):
            _check_page(target, bad)
