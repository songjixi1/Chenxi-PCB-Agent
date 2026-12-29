"""局部布局只动选中位号，固定板面文字按层和引脚预筛，边距提示可量化。"""

from collections.abc import Sequence
from copy import deepcopy
from typing import Any

import pytest

from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.initial_layout import audit_initial_layout
from eda_agent.safe_executor.write_verification import evaluate_layout_acceptance
from tests.fixtures.reuse_synthetic import _synthetic_board, board, part


def _text(**attrs: Any) -> dict[str, Any]:
    return {
        "id": "tag",
        "text": "AUX",
        "x": 500,
        "y": 500,
        "font_size": 20,
        "stroke_width": 2,
        "origin": "CENTER_MIDDLE",
        "layer": 3,
        **attrs,
    }


def _audit(
    *parts: dict[str, Any], texts: Sequence[dict[str, Any]] = (), **outline: Any
) -> dict[str, Any]:
    obj = board(*parts)
    obj.update(outline_verified=True, board_strings=texts)
    obj["outline"].update(outline)
    for p in obj["components"]:
        p["fp_verified"] = True
    return audit_initial_layout(obj, board_margin_mil=12, min_clearance_mil=15, advisory=True)


def test_fixed_designator_stays_in_preview_but_never_in_the_move_list() -> None:
    obj = _synthetic_board()
    at = {p["des"]: (p["x"], p["y"], p["ang"]) for p in obj["components"]}
    before = deepcopy(obj)
    fixed = {"C1"}
    result = geo.organize_silkscreen(obj, at, fixed_labels=fixed, allow_font_shrink=True)
    assert obj == before
    assert result["silk_poses"]["C1"] == geo._project_coupled_silkscreen(obj, at)["C1"]
    assert [x["designator"] for x in result["silk_moves"]] == ["U1"]
    assert not geo.organize_silkscreen(obj, at, fixed_labels=set(at))["silk_moves"]


def test_candidate_obstacles_only_include_requested_visible_labels_and_board_strings() -> None:
    obj = _synthetic_board()
    obj["board_strings"] = [_text()]
    assert [b["ref"] for b in geo.fixed_text_boxes(obj)] == ["#0"]
    c1 = next(p for p in obj["components"] if p["des"] == "C1")
    c1["silkscreen"].update(layer=4, x=220, y=430, angle=0, origin="LEFT_BOTTOM")
    (label,) = [b for b in geo.fixed_text_boxes(obj, labels={"C1"}) if b["ref"] != "#0"]
    assert label["ref"] == "C1" and label["side"] == "Bottom"
    assert label["box"][2:] == pytest.approx((220, 430 + 45 * 1.12 + 6))
    c1["silkscreen"]["visible"] = False
    assert [b["ref"] for b in geo.fixed_text_boxes(obj, labels={"C1"})] == ["#0"]


def test_existing_occlusion_does_not_hide_a_new_part_under_the_same_label() -> None:
    host = part("FIX", 100, 500, size=40)
    host.update(
        pid="a",
        silkscreen=dict(
            attr_id="v",
            visible=True,
            text="LONG_TAG",
            local_dx=400,
            local_dy=0,
            local_angle_offset=0,
            angle=0,
            x=500,
            y=500,
            layer=3,
            font_size=30,
            stroke_width=5,
            origin="CENTER",
        ),
    )
    old = part("OLD", 450, 500, ["A"], size=20)
    before = _audit(host, old, part("NEW", 900, 500, ["B"], size=20))
    after = _audit(host, old, part("NEW", 550, 500, ["B"], size=20))
    ticket = evaluate_layout_acceptance(before, after, moved_refs={"NEW"})
    assert not ticket["can_commit"]
    assert len(ticket["preexisting_defects"]) == 2
    assert {hit.get("pad") or hit["occluded_by"] for hit in ticket["commit_blockers"]} == {
        "NEW.0",
        "NEW",
    }


def test_identical_fixed_text_at_different_positions_is_not_the_same_old_collision() -> None:
    def collision(x: float) -> dict[str, Any]:
        p = part("SHIFT", x, 700, size=40)
        p.update(
            pid="m",
            silkscreen=dict(
                attr_id="v",
                visible=True,
                text="X",
                local_dx=0,
                local_dy=-200,
                local_angle_offset=0,
                angle=0,
                x=x,
                y=500,
                layer=3,
                font_size=24,
                stroke_width=4,
                origin="CENTER",
            ),
        )
        return _audit(p, texts=[_text(id="one"), _text(id="two", x=700)])

    ticket = evaluate_layout_acceptance(
        collision(500), collision(700), moved_refs={"SHIFT"}, allow_hard_warnings=True
    )
    assert not ticket["can_commit"]
    assert ticket["commit_blockers"][0]["string_id"] == "two"


def test_new_trial_against_same_fixed_string_requires_new_pin_evidence() -> None:
    def at(x: float, num: str) -> dict[str, Any]:
        p = part("X8", x, 500, ["CTRL"])
        p["pads"][0]["num"] = num
        return _audit(p, texts=[_text(text=""), _text()])

    before, shifted, worse, changed = at(523, "3"), at(524, "3"), at(521, "3"), at(523, "4")
    assert before["hard_passed"]  # 字框估算只提示风险，不能伪造制版失败。
    (hit,) = geo.fixed_text_risk_delta(before, changed)["new"]
    assert (hit["ref"], hit["text"], hit["designator"], hit["pad"]) == ("#1", "AUX", "X8", "4")
    assert (hit["net"], hit["side"], hit["layer"]) == ("CTRL", "Top", 3)
    assert hit["gap_mil"] < 0 and hit["verified"] is False
    assert "向右" in hit["suggestion"] and "Gerber" in hit["suggestion"]
    assert geo.fixed_text_risk_delta(before, shifted)["preexisting"]
    assert (
        geo.fixed_text_risk_delta(before, worse)["worsened"][0]["before_gap_mil"] == hit["gap_mil"]
    )
    assert not geo.fixed_text_risk_delta(before, at(550, "3"))["new"]


@pytest.mark.parametrize("angle", [0, 35, 90, 180, 270])
def test_reverse_side_text_reflects_about_anchor_after_rotation(angle: float) -> None:
    top, back = geo.fixed_text_boxes(
        dict(
            board_strings=[
                _text(origin="LEFT_BOTTOM", angle=angle),
                _text(origin="LEFT_BOTTOM", angle=angle, layer=4),
                _text(layer=2),
                _text(visible=False),
            ]
        )
    )
    left, bottom, right, high = top["box"]
    assert back["box"] == pytest.approx((1000 - right, bottom, 1000 - left, high))
    assert back["side"] == "Bottom"
    x, y = geo._anchor_from_center(800, 900, "AUX", angle, 20, 2, "LEFT_BOTTOM", 4)
    a, b, c, d = geo.silkscreen_world_bbox("AUX", x, y, angle, 20, 2, "LEFT_BOTTOM", 4)
    assert ((a + c) / 2, (b + d) / 2) == pytest.approx((800, 900), abs=1e-4)


def test_bottom_pad_flip_through_hole_and_separate_slot() -> None:
    p = part("S", 500, 550, ["B"])
    p["pads"][0]["y"] = 50
    bottom = geo.apply_component_pose(p, 500, 550, 0, 2)
    assert not _audit(bottom, texts=[_text()])["fixed_text_risks"]
    (hit,) = _audit(bottom, texts=[_text(layer=4)])["fixed_text_risks"]
    assert hit["layer"] == 4 and hit["feature"] == "pad"
    bottom["pads"][0].update(through_hole=True, hole_w=4, hole_h=4)
    hits = _audit(bottom, texts=[_text()])["fixed_text_risks"]
    assert {x["feature"] for x in hits} == {"pad", "hole"}
    p["holes"] = [dict(id="slot", x=0, y=-50, hole_w=4, hole_h=30, hole_angle=45)]
    (slot,) = _audit(p, texts=[_text(layer=4)])["fixed_text_risks"]
    assert slot["feature"] == "hole" and slot["pad"] == "slot"


def test_rotated_text_and_oriented_oval_use_more_than_axis_aligned_bounds() -> None:
    p = part("Z", 476, 524, ["S"], pad_size=4)
    label = _text(angle=45)
    box = geo.fixed_text_boxes(dict(board_strings=[label]))[0]["box"]
    assert geo.box_gap(box, geo.pad_world_bbox(p["pads"][0], 476, 524, 0)) < 0
    assert not _audit(p, texts=[label])["fixed_text_risks"]
    p["pads"][0].update(shape="OVAL", pad_angle=135, w=50, h=4)
    assert _audit(p, texts=[label])["fixed_text_risks"]
    p["pads"][0].update(pad_angle=45)
    assert not _audit(p, texts=[label])["fixed_text_risks"]


@pytest.mark.parametrize("gap,reason", [(-0.49, "outside"), (9.51, "margin"), (12, None)])
def test_too_little_board_margin_is_different_from_leaving_board(gap: float, reason: str) -> None:
    result = _audit(part("M", 1970 - gap, 500))
    if reason is None:
        assert result["hard_passed"] and not result["oob_details"]
        return
    (detail,) = result["oob_details"]
    assert result["oob_components"] == ["M"] and result["oob_count"] == 1
    assert detail["designator"] == "M" and detail["reason"] == reason
    assert (detail["edge"], detail["gap_mil"], detail["required_mil"]) == ("right", gap, 12)
    assert detail["shortfall_mil"] == pytest.approx(12 - gap)
    assert result["hard_failure_reasons"] == [detail["suggestion"]]
    assert ("超出板框" in detail["suggestion"]) == (gap < 0)
    assert "向左" in detail["suggestion"]


def test_envelope_only_and_curved_corner_explain_the_actual_boundary() -> None:
    p = part("T", 1950, 500, size=90)
    p["body_bbox"] = [-5, -5, 5, 5]
    (detail,) = _audit(p)["oob_details"]
    assert (detail["scope"], detail["reason"], detail["gap_mil"]) == ("package", "margin", 5)
    (item,) = _audit(part("T", 70, 70), corner_radius_mil=120)["oob_details"]
    assert item["reason"] == "margin" and item["edge"] == "corner"
    assert item["gap_mil"] == pytest.approx(120 - 80 * 2**0.5)


def test_internal_cutout_intersection_never_fabricates_zero_penetration() -> None:
    outline: dict[str, Any] = dict(
        polygon_mil=[(0, 0), (2000, 0), (2000, 1500), (0, 1500)],
        holes_mil=[[(400, 400), (400, 600), (600, 600), (600, 400)]],
    )
    (over,) = _audit(part("J", 408, 500), **outline)["oob_details"]
    assert over["reason"] == "outside" and over["gap_mil"] is None
    (near,) = _audit(part("J", 365, 500), **outline)["oob_details"]
    assert (near["reason"], near["gap_mil"]) == ("margin", 5)
