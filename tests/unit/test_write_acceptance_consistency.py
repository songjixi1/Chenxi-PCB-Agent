"""离线布局回放，保留实际几何审计、丝印整理及最终锁验收。"""

from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from eda_agent.eda_adapter import client, online_project
from eda_agent.historical_assets import project_parser
from eda_agent.pcb_organizer import electrical_layout_audit, initial_layout, layout_preview
from eda_agent.safe_executor import local_audit, local_live_ops, native_equivalence
from eda_agent.safe_executor.local_skill import put
from eda_agent.safe_executor.write_verification import evaluate_layout_acceptance
from tests.unit.test_write_verification import _prepare

Row = dict[str, Any]


def _part(ref: str, x: float) -> Row:
    return dict(
        des=ref,
        pid=ref,
        x=x,
        y=400,
        ang=0,
        layer=1,
        side="Top",
        fp_verified=True,
        bbox=[-20, -20, 20, 20],
        body_bbox=[-20, -20, 20, 20],
        pads=[dict(num="1", x=0, y=0, w=15, h=15, layer=1, net="SIG", pad_angle=0)],
    )


def _place(
    home: Path,
    patch: pytest.MonkeyPatch,
    *,
    x: float,
    execute: bool = True,
    auto: bool = False,
    allow: bool = False,
    history: bool = False,
    fault: str = "",
) -> tuple[Row, Mock, Path]:
    run, target, lock, result = _prepare(home, patch)
    archive = home / "offline.epro2"
    archive.write_bytes(b"baseline")
    parts = [_part("R1", 200), _part("R2", 600), _part("R3", 610 if history else 800)]
    parts[0]["silkscreen"] = dict(
        visible=True,
        attr_id="label",
        text="R1",
        local_dx=100,
        local_dy=0,
        local_angle_offset=0,
        angle=0,
        x=300,
        y=400,
        layer=3,
        font_size=30,
        stroke_width=4,
        origin="CENTER",
    )
    if fault == "inverted":
        parts[0]["silkscreen"].update(angle=180, local_angle_offset=180)
    before: Row = dict(
        components=parts,
        outline_verified=True,
        outline=dict(min_x=0, min_y=0, max_x=1000, max_y=1000),
    )
    planned: Row = {}
    audit = initial_layout.audit_initial_layout

    def inspect(board: Row, **kwargs: Any) -> Row:
        if board["components"][0]["x"] == x and not planned:
            planned.update(deepcopy(board))
        return audit(board, **kwargs)

    def read(path: Path) -> Row:
        if path.parent.name == "before":
            return before
        after = deepcopy(planned)
        if fault == "net":
            after["components"][0]["pads"][0]["net"] = "GND"
        if fault == "drift":
            after["components"][2]["x"] += 5
        if fault == "gap":
            after["components"][2]["x"] -= 0.25
        if fault == "silk":
            after["components"][0]["silkscreen"]["local_dx"] = 600 - x
        return after

    receipt = dict(result["live_execution"], reopened_archive=str(run / "reopened/board.epro2"))
    put(run / "pending-verification.json", receipt)
    write = Mock(return_value=receipt)
    patch.setattr(client, "start_desktop_client", pytest.fail)
    patch.setattr(local_live_ops, "execute_script_with_backup_and_reopen", write)
    patch.setattr(project_parser, "parse_layout_board", read)
    patch.setattr(initial_layout, "audit_initial_layout", inspect)
    patch.setattr(layout_preview, "render_layout_preview_svg", Mock())
    patch.setattr(electrical_layout_audit, "audit_electrical_layout", Mock(return_value={}))
    patch.setattr(local_audit, "return_path_review", Mock(return_value={}))
    patch.setattr(native_equivalence, "after_reopen", Mock(return_value={"passed": True}))
    out = local_live_ops.execute_pcb_placement_and_reopen(
        home,
        run,
        target,
        dict(poses={"R1": dict(x=x)}, execute=execute, auto_silk=auto, allow_hard_warnings=allow),
        reusable_before_archive=archive,
        reusable_before_disk=online_project.folder_files(target.parent),
    )
    return out, write, lock


@pytest.mark.parametrize("execute", [False, True])
def test_silk_blocks_before_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: bool
) -> None:
    out, write, _ = _place(tmp_path, monkeypatch, x=500, execute=execute)
    assert out["planned_audit"]["silkscreen_defects"] == 2
    write.assert_not_called()
    assert out["ok"] is (not execute) and not out["can_commit"]
    assert len(out["new_defects"]) == len(out["commit_blockers"]) == 2


@pytest.mark.parametrize("history", [False, True])
def test_unlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: bool) -> None:
    out, write, lock = _place(
        tmp_path, monkeypatch, x=400 if history else 500, history=history, auto=not history
    )
    write.assert_called_once()
    assert out["ok"] and out["can_commit"] and not lock.exists()
    proof = out["reopened_verification"]
    assert proof["passed"] and proof["hard_passed"] is (not history)
    assert bool(proof["preexisting_defects"]) is history
    if history:
        assert out["preexisting_defects"] == out["accepted_warnings"]
    else:
        assert out["silk_plan"]["move_count"] and not out["planned_audit"]["silkscreen_defects"]


@pytest.mark.parametrize("fault", ["net", "drift", "gap", "silk"])
def test_reopen_freezes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    out, write, lock = _place(tmp_path, monkeypatch, x=400, history=True, allow=True, fault=fault)
    write.assert_called_once()
    assert not out["ok"] and out["reconcile"] and lock.exists()
    proof = out["reopened_verification"]
    if fault == "gap":
        assert proof["worsened_defects"] and proof["blocking_defects"]
    if fault == "silk":
        assert proof["new_defects"] and proof["blocking_defects"]


@pytest.mark.parametrize("x", [0, 600])
@pytest.mark.parametrize("allow", [False, True])
def test_hard_geometry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, x: int, allow: bool
) -> None:
    out, write, _ = _place(tmp_path, monkeypatch, x=x, allow=allow, history=True)
    write.assert_not_called()
    assert not out["ok"] and not out["can_commit"] and out["blocking_defects"]
    if x:
        assert out["planned_audit"]["pad_overlap_count"] > 1
        assert out["worsened_defects"]
    else:
        assert out["planned_audit"]["oob_count"] == 1


@pytest.mark.parametrize("allow", [False, True])
def test_explicit_warning_is_limited_to_retained_silk(allow: bool) -> None:
    audit: Row = dict(
        hard_passed=False,
        silkscreen_defects=1,
        silkscreen_audit=dict(inverted_items=[dict(designator="R1", angle=180)]),
    )
    result = evaluate_layout_acceptance(
        audit,
        audit,
        moved_refs={"R1"},
        allow_hard_warnings=allow,
    )
    assert result["can_commit"] is allow
    assert bool(result["accepted_warnings"]) is allow
    for changed in (
        dict(audit, silkscreen_defects=2),
        dict(audit, verification_errors=["未核实板框"]),
        dict(audit, silkscreen_audit=dict(oob_items=["R2"])),
    ):
        assert not evaluate_layout_acceptance(
            audit,
            changed,
            moved_refs={"R1"},
            allow_hard_warnings=allow,
        )["can_commit"]


def test_reopened_must_keep_planned_fix() -> None:
    audit: Row = dict(hard_passed=False, oob_count=1, oob_components=["R2"])
    assert evaluate_layout_acceptance(
        audit,
        audit,
        moved_refs={"R1"},
        changed_labels={"R2"},
    )["can_commit"]
    result = evaluate_layout_acceptance(
        audit,
        audit,
        moved_refs={"R1"},
        planned_audit=dict(hard_passed=True),
    )
    assert not result["can_commit"]
    assert result["blocking_defects"][0]["stage"] == "planned_to_reopened"


def test_authorized_silk_unlocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, write, lock = _place(tmp_path, monkeypatch, x=400, allow=True, fault="inverted")
    write.assert_called_once()
    assert out["can_commit"] and out["ok"] and not lock.exists()
    assert out["accepted_warnings"] == out["reopened_verification"]["accepted_warnings"]
    assert out["accepted_warnings"][0]["kind"] == "silk.inverted_items"
