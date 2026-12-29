"""首轮摘要必须保留完整回执中的工程裁决和未验范围。"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from eda_agent.cli.brief import brief
from eda_agent.eda_adapter import _live_scope, client, online_project
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.safe_executor import local_skill, mechanical_check
from eda_agent.safe_executor.circuit_info import query_index
from eda_agent.safe_executor.fact_check import build_facts
from eda_agent.safe_executor.local_live_ops import execute_pcb_placement_and_reopen
from tests.unit.test_write_acceptance_consistency import _place

Row = dict[str, Any]
ARCHIVE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
RISK = dict(
    designator="J1",
    edge="left",
    travel_mm=2.5,
    corridor_clear=False,
    blockers=[dict(designator="U1")],
)


def _bytes(data: Row) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def _compare(action: str, full: Row) -> Row:
    original = _bytes(full)
    short = brief(action, full, Path("result.json"))
    encoded = _bytes(short)
    print(action, len(original), len(encoded))
    assert original == _bytes(full)
    assert "show" in short["expand"]
    assert len(encoded) < len(original) * 0.6
    assert all(
        key not in encoded
        for key in (b'"pads"', b'"nets":{', b'"attributes"', b'"hpwl_by_net_mil"')
    )
    return short


@pytest.mark.parametrize("action", ["place", "review"])
def test_climate_conflicts(action: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "start_desktop_client", pytest.fail)
    board = parse_layout_board(ARCHIVE)
    parts = {p["des"]: p for p in board["components"]}
    center = dict(x=parts["U1"]["x"], y=parts["U1"]["y"])
    if action == "place":
        target = tmp_path / "offline.eprj3"
        target.touch()
        full = execute_pcb_placement_and_reopen(
            tmp_path,
            tmp_path / "run",
            target,
            dict(
                poses={"R1": center},
                execute=False,
                auto_silk=False,
                min_clearance_mil=0,
                board_margin_mil=0,
            ),
            reusable_before_archive=ARCHIVE,
            reusable_before_disk=online_project.folder_files(tmp_path),
        )
        geo = full["planned_audit"]
        short = _compare(action, full)
        assert short["can_commit"] is full["can_commit"] is False
        assert short["commit_blockers"]["total"] == len(full["commit_blockers"])
        assert geo["commit_blockers"] == full["commit_blockers"]
        check = short["planned_audit"]
        assert check["can_commit"] is geo["can_commit"] is False
        assert check["top_conflicts"] == geo["top_conflicts"]
        assert geo["unverified"] == check["unverified"]
        access = geo["mechanical_3d"]["connector_access"]
        assert check["mechanical_3d"]["connector_access"] == access
        assert access[0]["designator"] == "J1" and access[0]["edge"] == "top"
    else:
        parts["R1"].update(center)
        full = dict(facts=build_facts(board))
        geo = full["facts"]["geometry"]
        check = _compare(action, full)["audit"]
    assert check["hard_passed"] is geo["hard_passed"] is False
    assert check["hard_failure_reasons"]
    assert [
        check[k]
        for k in (
            "oob_count",
            "body_overlap_count",
            "pad_overlap_count",
            "pad_body_overlap_count",
            "envelope_overlap_count",
            "silkscreen_defects",
        )
    ] == [0, 1, 4, 7, 2, 1]
    assert check["connector_edge_check"]["checked_connectors"][0]["designator"] == "J1"
    assert len(check["top_conflicts"]) == 3
    assert {item["kind"] for item in check["top_conflicts"]} == {
        "body_overlaps",
        "pad_overlaps",
        "pad_body_overlaps",
    }
    for item in check["top_conflicts"]:
        assert {item["a"], item["b"]} == {"R1", "U1"}
        assert item["gap_mil"] == min(hit["gap_mil"] for hit in geo[item["kind"]])
    assert all(word in str(check["unverified"]) for word in ("3D", "DRC", "插拔", "丝印"))


@pytest.mark.parametrize("key", ["mounting", "mounting_holes"])
def test_mounting(key: str) -> None:
    holes = [dict(designator="H1")]
    index = dict(source="offline", board={}, modules={}, mounting=holes)
    assert query_index(index, {"expand": [key]})[key] == holes


@pytest.mark.parametrize(
    "stage", ["planned_audit", "reopened_verification", "mechanical_3d", "mechanical", "audit"]
)
def test_connector_risk(stage: str) -> None:
    clear = [dict(designator=f"J{i}", edge="top", corridor_clear=True) for i in range(2, 30)]
    mech: Row = dict(collisions_3d=[], connector_access=[*clear, RISK])
    if stage == "mechanical":
        full = mech
        action = stage
    elif stage == "mechanical_3d":
        full = {stage: mech}
        action = "review"
    else:
        full = {stage: dict(passed=True, mechanical_3d=mech)}
        action = "inspect" if stage == "audit" else "place"
    short = _compare(action, full)
    if stage not in ("mechanical", "mechanical_3d"):
        short = short[stage]
        assert short["passed"] is True
    evidence = short if stage == "mechanical" else short["mechanical_3d"]
    assert evidence["collisions_3d"] == []
    assert evidence["connector_access"][0] == RISK
    assert "插拔" in str(short["unverified"])


def test_review_and_mechanical_access_paths() -> None:
    mech = dict(collisions_3d=[], connector_access=[RISK])
    path = Path("result.json")
    review = brief("review", dict(facts=dict(mechanical=mech)), path)
    assert review["audit"]["mechanical_3d"] == mech
    legacy = dict(collisions=[], evidence="NATIVE_OBJ_MESH", missing=[], connector_access=[RISK])
    result = brief("mechanical", legacy, path)
    assert result["collisions"] == [] and result["connector_access"] == [RISK]
    for key in ("planned_audit", "reopened_verification"):
        short = brief("place", {key: mech}, path)
        assert short[key]["connector_access"] == [RISK]


@pytest.mark.parametrize("history", [False, True])
def test_reopened_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: bool) -> None:
    full, _, _ = _place(
        tmp_path, monkeypatch, x=400 if history else 500, auto=not history, history=history
    )
    proof = full["reopened_verification"]
    short = brief("place", full, Path("result.json"))["reopened_verification"]
    for key in (
        "passed",
        "can_commit",
        "hard_passed",
        "commit_blockers",
        "envelope_overlap_count",
        "top_conflicts",
        "unverified",
    ):
        assert short[key] == proof[key]
    assert proof["envelope_overlap_count"] == full["reopened_audit"]["envelope_overlap_count"]
    assert short["hard_passed"] is (not history)
    assert short["can_commit"] is short["passed"] is True
    assert "3D" in str(proof["unverified"])


def test_reopened_connector_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(local_skill._SWITCH_DEFAULTS, "check_3d", True)
    monkeypatch.setattr(_live_scope, "capture_obj", Mock(return_value=b"offline"))
    report = dict(evidence_mode="NATIVE_OBJ_MESH", collisions_3d=[], connector_access=[RISK])
    monkeypatch.setattr(mechanical_check, "check_3d", Mock(return_value=report))
    full, _, _ = _place(tmp_path, monkeypatch, x=500, auto=True)
    proof = full["reopened_verification"]
    assert proof["mechanical_3d"] == report
    summary = brief("place", full, Path("result.json"))["reopened_verification"]
    assert summary["mechanical_3d"] == report
    assert "插拔" in str(summary["unverified"])
