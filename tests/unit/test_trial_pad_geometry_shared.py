"""局部候选出线与完整试布共用焊盘铜形。全部使用内存板。"""

from copy import deepcopy
from math import dist
from typing import Any

import pytest
from shapely.affinity import scale  # type: ignore[import-untyped]
from shapely.geometry import Point, Polygon, box  # type: ignore[import-untyped]

from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.real_routing_trial import (
    RealBoardTrialRouter,
    _pad_polygon,
    place_and_escape_search,
)
from eda_agent.pcb_organizer.trial_board import _copper, _feature

Row = dict[str, Any]
MM = 0.0254


def _part(ref: str, cx: float, cy: float, net: str, **pad: Any) -> Row:
    fields = dict(num="1", id="e1", net=net, shape="RECT", layer_id=1, x=0, y=0, w=12, h=12)
    fields.update(pad)
    return dict(des=ref, x=cx, y=cy, ang=0, side="Top", bbox=[-6, -6, 6, 6], pads=[fields])


def _board(*parts: Row) -> Row:
    return dict(components=list(parts), outline=dict(min_x=0, min_y=0, max_x=500, max_y=500))


@pytest.mark.parametrize("shape", ["RECT", "ROUND", "CIRCLE", "ELLIPSE", "OVAL"])
@pytest.mark.parametrize("bottom", [False, True])
def test_same_pad_world_outline_across_mil_and_mm(shape: str, bottom: bool) -> None:
    width = 20 if shape in ("ROUND", "CIRCLE") else 100
    part = _part(
        "U1",
        240,
        250,
        "N",
        x=11,
        y=21,
        shape=shape,
        pad_angle=30,
        copper_w=width,
        copper_h=20,
        w=96.60,
        h=67.32,
    )
    part.update(ang=15, side="Bottom" if bottom else "Top", local_mirror_pending=bottom)
    board = _board(part)
    original = deepcopy(board)
    physical = geo.layout_geometry(board)["components"][0]
    result: Row = dict(pads=[], holes=[], layers=["Top", "Bottom"])
    _feature(result, physical, physical["pads"][0], (240, 250, 15), mechanical=False)
    expected = result["pads"][0]
    actual = RealBoardTrialRouter(board).pad_by_key["U1", "1"]
    assert actual["layers"] == ((1,) if bottom else (0,))
    assert expected["at"] == pytest.approx([actual["x"] * MM, actual["y"] * MM])
    side = physical["side"]
    local_mm = scale(actual["poly"], MM, MM, origin=(0, 0))
    assert local_mm.hausdorff_distance(Polygon(expected["shapes"][side][0])) < 1e-9
    if shape == "RECT":
        assert actual["poly"].area == pytest.approx(2000)
    assert board == original


def test_does_not_fill_free_corner_or_open_true_obstacle() -> None:
    a, b = _part("A", 215, 285, "S"), _part("B", 100, 285, "S")
    blocker = _part("U", 250, 250, "X", w=100, h=20, copper_w=100, copper_h=20)
    blocker["ang"] = 45
    board = _board(a, b, blocker)
    router = RealBoardTrialRouter(board)
    polygon = router.pad_by_key["U", "1"]["poly"]
    assert polygon.envelope.area == pytest.approx(7200)
    assert not polygon.covers(Point(215, 285))
    assert router.route_pair(("A", "1"), ("B", "1"), allow_vias=False)["routed"]
    a.update(x=285)
    assert not RealBoardTrialRouter(board).route_pair(("A", "1"), ("B", "1"), allow_vias=False)[
        "routed"
    ]


@pytest.mark.parametrize(
    "flags",
    [
        {"through_hole": True, "hole_w": 18, "hole_h": 10, "layer_id": 12},
        {"special_copper": True},
        {"shape": "POLYGON"},
        {"trial_slot": (0, 0, 30)},
    ],
)
def test_uncertain_and_drilled_shapes_keep_conservative_envelope(flags: Row) -> None:
    part = _part("A", 250, 250, "N", w=100, h=20, copper_w=100, copper_h=20, **flags)
    pad = part["pads"][0]
    bounds = geo.pad_world_bbox(pad, 250, 250, 45)
    assert _pad_polygon(part, pad, (250, 250, 45)).equals(box(*bounds))
    if pad["shape"] == "POLYGON":
        with pytest.raises(ValueError, match="不支持"):
            _copper(pad, 45, [0, 0])
    if flags.get("through_hole"):
        assert RealBoardTrialRouter(_board(part)).pads[0]["layers"] == (0, 1)


def test_independent_holes_keep_both_layers_blocked() -> None:
    part = _part("U", 250, 250, "N")
    part["holes"] = [dict(x=40, y=0, hole_w=20, hole_h=16)]
    track, via = RealBoardTrialRouter(_board(part), res_mil=5)._build_masks("N", 6, 6)
    assert track[:, 58, 50].all() and via[58, 50]


def test_candidate_score_uses_same_bottom_side_projection_as_router() -> None:
    anchor = _part("U", 250, 250, "N", y=40)
    target = _part("C", 200, 200, "N", y=15)
    for p in (anchor, target):
        p.update(side="Bottom", local_mirror_pending=True)
    board = _board(anchor, target)
    poses: dict[str, tuple[float, float, float]] = {"U": (250, 250, 0), "C": (200, 200, 0)}
    original = deepcopy(board)
    candidates = place_and_escape_search(
        board, poses, "C", ("U", "1"), radius_mm=2, rotations=(0,), verify_escape=False
    )
    assert candidates and board == original
    for c in candidates:
        placement = dict(poses, C=(c["x_mil"], c["y_mil"], c["angle_deg"]))
        pads = RealBoardTrialRouter(board, placement).pad_by_key
        xy = [(pads[d, "1"]["x"], pads[d, "1"]["y"]) for d in ("U", "C")]
        assert c["pad_center_mm"] == pytest.approx(dist(*xy) * MM, abs=0.001)
    target["pads"][0]["net"] = "other"
    assert not place_and_escape_search(board, poses, "C", ("U", "1"), verify_escape=False)
