"""一句复用后的布局接续，离线归档覆盖原位号、映射、板面和独立实读。"""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.local_api import execute_local
from eda_agent.pcb_organizer.generic_board import apply_component_pose
from eda_agent.safe_executor.reuse_compare import footprint_review
from eda_agent.safe_executor.reuse_flow import merge_poses, verify_modules
from tests.fixtures.historical import TestPart as Part
from tests.fixtures.historical import TestPin as Pin
from tests.fixtures.historical import build_epro2
from tests.fixtures.reuse_synthetic import _contact


def _derived(tmp_path: Path, *channels: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    path = tmp_path / "source.epro2"
    pins = (Pin("1", "A", "VDD"), Pin("2", "B", "RET"))
    source = [
        Part(ref.lower(), ref, ref, ref + "-M", pins, placement=(x, y, angle, "Top"))
        for ref, x, y, angle in [
            ("X1", 100, 100, 0),
            ("X2", 150, 120, 90),
            ("X3", 300, 150, 180),
            ("X4", 400, 150, 0),
        ]
    ]
    if not path.exists():
        path.write_bytes(build_epro2(source, with_schematic_wires=True))
    result = execute_local(
        tmp_path,
        "reuse",
        dict(
            source=str(path),
            members=[p.designator for p in source],
            source_anchor="X1",
            shared_nets=["VDD", "RET"],
            channels=list(channels),
        ),
        None,
    )
    assert result["ok"], result
    parts = {p["des"]: p for p in parse_layout_board(path)["components"]}
    targets = {
        new: dict(deepcopy(parts[old]), des=new)
        for ch in result["layout_evidence"]["channels"]
        for old, new in ch["source_to_target"].items()
    }
    return {"reuse_run": result["run"]}, targets


def _group(prefix: str = "M") -> dict[str, Any]:
    return dict(prefix=prefix, pcb_anchor_x_mil=400, pcb_anchor_y_mil=600, group_rotation_deg=90)


def test_place_moves_anchor_without_rederiving_or_overwriting_evidence(tmp_path: Path) -> None:
    data, parts = _derived(tmp_path, _group())
    stored = tmp_path / "runs" / data["reuse_run"] / "result.json"
    before = stored.read_bytes()
    edit = dict(
        **data,
        source_anchor="X2",
        pcb_anchor_x_mil=850,
        pcb_anchor_y_mil=500,
        group_rotation_deg=180,
        poses={"M_X4": dict(x_mm=2.54, y_mm=12.7, side="Bottom")},
    )
    poses, proofs = merge_poses(tmp_path, edit, parts)
    assert poses == {
        "M_X1": [900, 520, 180, 1],
        "M_X2": [850, 500, 270, 1],
        "M_X3": [700, 470, 0, 1],
        "M_X4": [100, 500, 0, 2],
    }
    assert proofs[0]["overridden_targets"] == ["M_X4"]
    assert proofs[0]["inherited_targets"] == ["M_X1", "M_X2", "M_X3"]
    assert edit["poses"]["M_X4"]["side"] == "Bottom"
    assert merge_poses(tmp_path, data, parts)[0]["M_X1"] == [400, 600, 90, 1]
    assert stored.read_bytes() == before
    # 模拟超时后从磁盘读回的待验计划。制版检查失败不能改变本组的实际位姿结论。
    plans = json.loads(json.dumps(proofs, allow_nan=False))
    board = dict(components=[apply_component_pose(parts[d], *v) for d, v in poses.items()])
    result = verify_modules(tmp_path, board, plans, False)
    assert result["pose_passed"] and result["footprint_passed"] and not result["passed"]
    assert plans[0]["pose_passed"]
    assert verify_modules(tmp_path, board, plans, True)["passed"]
    changes: list[dict[str, float]] = [
        dict(x=905),
        dict(ang=0),
        dict(layer=2),
        dict(x=float("nan")),
    ]
    for change in changes:
        measured = deepcopy(board)
        next(p for p in measured["components"] if p["des"] == "M_X1").update(change)
        failed = verify_modules(tmp_path, measured, plans, True)
        assert not failed["pose_passed"] and not failed["passed"]


def test_preview_two_clusters_from_one_record_and_mix_explicit_positions(tmp_path: Path) -> None:
    data, parts = _derived(tmp_path, {"prefix": "M"})
    with pytest.raises(ValueError, match="pcb_anchor_x_mil"):
        merge_poses(tmp_path, data, parts)
    groups = [
        dict(members=["M_X1", "M_X2"], pcb_anchor_x_mil=180, pcb_anchor_y_mil=450),
        dict(
            members=["M_X3"],
            source_anchor="X3",
            pcb_anchor_x_mil=780,
            pcb_anchor_y_mil=680,
            group_rotation_deg=-90,
        ),
    ]
    edits = {"M_X4": [700, 890, 0], "H3": [490, 20, 90]}
    poses, proofs = merge_poses(tmp_path, dict(**data, channels=groups, poses=edits), parts)
    assert poses == {
        "M_X1": [180, 450, 0, 1],
        "M_X2": [230, 470, 90, 1],
        "M_X3": [780, 680, 90, 1],
        "M_X4": [700, 890, 0, 1],
        "H3": edits["H3"],
    }
    assert [p["inherited_targets"] for p in proofs] == [["M_X1", "M_X2"], ["M_X3"]]
    assert proofs[0]["overridden_targets"] == ["M_X4"]
    local, _ = merge_poses(tmp_path, dict(**data, **groups[0]), parts)
    assert set(local) == {"M_X1", "M_X2"}
    explicit = {d: [0, 5, 0, 1] for d in parts}
    all_local, reports = merge_poses(tmp_path, dict(**data, poses=explicit), parts)
    assert all_local == explicit and reports[0]["inherited_targets"] == []


def test_choose_only_one_channel_and_preserve_identity_checks(tmp_path: Path) -> None:
    data, parts = _derived(tmp_path, _group(), _group("R"))
    default, _ = merge_poses(tmp_path, data, parts)
    assert len(default) == 8
    with pytest.raises(ValueError, match="唯一指定"):
        merge_poses(tmp_path, dict(**data, group_rotation_deg=180), parts)
    one = dict(**data, channels=[dict(prefix="R", group_rotation_deg=0)])
    poses, _ = merge_poses(tmp_path, one, parts)
    assert len(poses) == 4 and poses["R_X2"] == [450, 620, 90, 1]
    assert all(d.startswith("R_") for d in poses)
    another, _ = _derived(tmp_path, _group())
    with pytest.raises(ValueError, match="重复指定"):
        merge_poses(tmp_path, {"reuse_runs": [data["reuse_run"], another["reuse_run"]]}, parts)


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"pcb_anchor_x_mil": 5}, "pcb_anchor_y_mil"),
        ({"group_rotation_deg": float("nan")}, "group_rotation_deg"),
        ({"group_rotation_deg": True}, "group_rotation_deg"),
        ({"source_anchor": "missing"}, "source_anchor"),
        ({"members": ["Q"]}, "目标位号"),
        ({"members": []}, "目标位号"),
        ({"members": ["M_X2", "M_X2"]}, "目标位号"),
        ({"channels": [dict(members=["M_X1"]), dict(members=["M_X1"])]}, "重复选择"),
        ({"channels": [dict(port_map={"A": "X"})]}, "channels"),
        ({"channels": [], "members": ["M_X1"]}, "不能同时指定"),
        ({"poses": {"M_X2": [10, 50, 0, 6]}}, "板面"),
        ({"poses": {"M_X2": [float("nan"), 50, 90]}}, "有限数"),
    ],
)
def test_invalid_edits_do_not_silently_move_a_group(
    tmp_path: Path, patch: dict[str, Any], reason: str
) -> None:
    data, parts = _derived(tmp_path, _group())
    with pytest.raises(ValueError, match=reason):
        merge_poses(tmp_path, dict(**data, **patch), parts)


def test_override_does_not_bypass_mapping_checks(tmp_path: Path) -> None:
    data, parts = _derived(tmp_path, _group())
    override = dict(**data, members=["M_X2"], poses={"M_X1": [500, 550, 0]})
    for change, reason in [
        (dict(mpn="Different"), "物料"),
        (dict(pin_nets={"1": "RET", "2": "VDD"}), "引脚网络"),
        (dict(pads=[]), "封装"),
    ]:
        broken = deepcopy(parts)
        broken["M_X1"].update(change)
        with pytest.raises(ValueError, match=reason):
            merge_poses(tmp_path, override, broken)
    parts["M_X2"]["layer"] = 2
    with pytest.raises(ValueError, match="不自动翻面"):
        merge_poses(tmp_path, override, parts)
    del parts["M_X2"]
    with pytest.raises(ValueError, match="当前 PCB 缺少"):
        merge_poses(tmp_path, override, parts)


def test_explicit_flip_compares_asymmetric_pads_on_the_same_plane() -> None:
    source = dict(des="X", layer=1, side="Top", pads=[dict(_contact("1", 0), y=10, pad_angle=40)])
    target = apply_component_pose(source, 30, 40, 90, 2)
    assert target["pads"][0]["y"] == -10
    assert not footprint_review(dict(components=[source]), {"Y": target}, {"X": "Y"})["blockers"]
    assert target["pads"][0]["y"] == -10
    target["pads"][0]["y"] = -8
    assert footprint_review(dict(components=[source]), {"Y": target}, {"X": "Y"})["blockers"]
