"""双面位姿预检仅用离线归档和非对称夹具。"""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eda_agent.eda_adapter import client
from eda_agent.eda_adapter import online_project as projects
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer import initial_layout, layout_preview, mechanical_3d
from eda_agent.safe_executor import local_live_ops, mechanical_check


def test_live_preflight_u1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
    target = tmp_path / "dummy"
    target.touch()
    monkeypatch.setattr(projects, "folder_files", lambda _: {})
    monkeypatch.setattr(client, "start_desktop_client", lambda: pytest.fail("禁止启动"))
    seen: dict[str, dict[str, Any]] = {}
    render = layout_preview.render_layout_preview_svg

    def capture(board: dict[str, Any], poses: dict[str, Any], path: Path) -> Any:
        seen[path.name] = board
        return render(board, poses, path)

    class StopPreflight(Exception):
        pass

    def audit(board: dict[str, Any], **kwargs: Any) -> Any:
        seen["audit"] = board
        raise StopPreflight

    monkeypatch.setattr(layout_preview, "render_layout_preview_svg", capture)
    monkeypatch.setattr(initial_layout, "audit_initial_layout", audit)
    with pytest.raises(StopPreflight):
        local_live_ops.execute_pcb_placement_and_reopen(
            tmp_path,
            tmp_path,
            target,
            dict(poses={"U1": dict(side="Bottom", ang=180)}, auto_silk=False),
            reusable_before_archive=archive,
            reusable_before_disk={},
        )

    def u1(board: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = next(c for c in board["components"] if c["des"] == "U1")
        return result

    original = u1(seen["before.svg"])
    planned = u1(seen["audit"])
    pad = planned["pads"][0]
    assert original["pads"][0]["y"] == 15.75
    assert (planned["side"], planned["ang"]) == ("Bottom", 180)
    assert (pad["y"], tuple(pad["copper_layers"])) == (-15.75, ("Bottom",))
    assert pad["layer"] == 2
    assert seen["planned.svg"] is seen["audit"]
    assert "#38bdf8" in (tmp_path / "planned.svg").read_text("utf8")
    # 模拟重开时从库坐标读取底面实例，核对预检与回读的物理特征。
    raw: dict[str, Any] = dict(
        u1(parse_layout_board(archive)), side="Bottom", layer=2, local_mirror_pending=True
    )
    for item in raw["pads"]:
        item.pop("copper_layers")
    reopened = geo.layout_geometry(dict(components=[raw]))["components"][0]
    pose = (planned["x"], planned["y"], 180)
    assert geo.physical_features(planned, pose) == geo.physical_features(reopened, pose)


@pytest.fixture
def part() -> dict[str, Any]:
    return dict(
        des="J1",
        uid="j",
        side="Top",
        layer=1,
        x=500,
        y=500,
        ang=0,
        local_mirror_pending=False,
        bbox=[-8, -6, 60, 32],
        body_bbox=[-5, -4, 8, 6],
        pad_bbox=[16, 8, 24, 12],
        courtyard=[[-8, -6], [60, 32], [0, 32]],
        pads=[
            dict(
                num="1",
                x=20,
                y=10,
                w=8,
                h=4,
                layer=1,
                layer_id=1,
                copper_layers=("Top",),
                pad_angle=0,
                net="A",
            )
        ],
        holes=[dict(x=50, y=25, hole_w=4, hole_h=8, pad_angle=30)],
    )


@pytest.mark.parametrize("layer", [1, 2])
@pytest.mark.parametrize("ang", [0, 90, 180, 270])
def test_pose_matrix(part: dict[str, Any], layer: int, ang: int) -> None:
    before = deepcopy(part)
    pose = (500, 500, ang)
    p = geo.apply_component_pose(part, *pose, layer)
    assert part == before and geo.apply_component_pose(p, *pose, layer) == p
    assert geo.apply_component_pose(p, 500, 500, 0, 1) == before
    sign = 1 if layer == 1 else -1

    def world(x: float, y: float) -> tuple[float, float]:
        y *= sign
        dx, dy = [(x, y), (-y, x), (-x, -y), (y, -x)][ang // 90]
        return 500 + dx, 500 + dy

    body, pad, hole = geo.physical_features(p, pose)
    assert p["courtyard"][1] == [60, sign * 32]
    assert p["pads"][0]["layer"] == layer
    assert pad.layers == body.layers == (("Top" if layer == 1 else "Bottom"),)
    assert hole.angle == ang + sign * 30
    left, bottom, right, top = pad.box
    assert (right - left, top - bottom) == pytest.approx((4, 8) if ang % 180 else (8, 4))
    corners = [world(x, y) for x in (-8, 60) for y in (-6, 32)]
    xs, ys = zip(*corners, strict=True)
    assert geo.world_bbox(p["bbox"], *pose) == pytest.approx((min(xs), min(ys), max(xs), max(ys)))
    for feature, point in [(pad, (20, 10)), (hole, (50, 25)), (body, (1.5, 1))]:
        a, b, c, d = feature.box
        assert ((a + c) / 2, (b + d) / 2) == pytest.approx(world(*point))
    connector = layout_preview._infer_connector_orientation(p, [(0, 31)])
    assert connector["entry_side_at_0deg"] == ("+y" if layer == 1 else "-y")
    other: dict[str, Any] = dict(
        part,
        des="U2",
        holes=[],
        bbox=[-2, -2, 2, 2],
        body_bbox=[-2, -2, 2, 2],
        pads=[dict(x=0, y=0, w=4, h=4, net="B", layer_id=1)],
    )
    board = dict(components=[p, other], outline=dict(min_x=0, min_y=0, max_x=1000, max_y=1000))
    other["x"], other["y"] = world(20, 10)
    assert bool(geo.audit_physical_layout(board)["pad_overlap_count"]) == (layer == 1)
    other["x"], other["y"] = world(50, 25)
    report = geo.audit_physical_layout(board)
    assert report["pad_overlap_count"]
    assert bool(report["cross_side_th_violations"]) == (layer == 2)


@pytest.mark.parametrize(
    "fields", [dict(layer=11), dict(layer="Multi"), dict(layer_id=12), dict(is_through_hole=True)]
)
def test_multilayer(part: dict[str, Any], fields: dict[str, Any]) -> None:
    part["pads"] = [dict(x=10, y=20, **fields)]
    p = geo.apply_component_pose(part, 500, 500, 180, 2)
    pad = p["pads"][0]
    assert pad["y"] == -20 and fields.items() <= pad.items()
    assert geo.copper_layers(p, pad) == ("Top", "Bottom")


def test_mechanical_candidate(part: dict[str, Any]) -> None:
    plan = dict(draft_poses={"J1": [500, 500, 180]}, continuation=dict(target_layers={"j": 2}))
    candidate = mechanical_check._apply_candidate(dict(components=[part]), plan)["components"][0]
    assert candidate["pads"][0]["y"] == -10
    assert mechanical_3d._footprint(candidate) == pytest.approx(
        [v * 0.0254 for v in (440, 494, 508, 532)]
    )


def test_slot_reverse_copper_and_world_cache(part: dict[str, Any]) -> None:
    part.update(connector_direction=(0, 1), entry_side_at_0deg="+y")
    part["pads"].extend(
        [
            dict(
                lx=6,
                ly=3,
                wx=506,
                wy=503,
                world_angle=35,
                layer_id=2,
                pad_angle=35,
                polygon=[[3, 1], [5, 2], [7, 8]],
            ),
            dict(x=1, y=2, slot_x=6, slot_y=7, hole_angle=90, hole_w=4, hole_h=8, layer_id=12),
        ]
    )
    projected = geo.apply_component_pose(part, 100, 200, 90, 2)
    assert projected["connector_direction"] == (0, -1)
    assert projected["entry_side_at_0deg"] == "-y"
    _, reverse, slot = projected["pads"]
    assert reverse["layer"] == 1 and reverse["copper_layers"] == ("Top",)
    assert reverse["polygon"] == [[3, -1], [5, -2], [7, -8]]
    assert (reverse["wx"], reverse["wy"], reverse["world_angle"]) == pytest.approx((103, 206, 55))
    assert geo.hole_world_bbox(slot, 100, 200, 90) == pytest.approx((105, 202, 109, 210))
    assert geo.apply_component_pose(projected, 100, 200, 90, 2) == projected


def test_pending_bottom_to_top(part: dict[str, Any]) -> None:
    raw: dict[str, Any] = dict(part, side="Bottom", layer=2, local_mirror_pending=True)
    raw["pads"][0].update(layer=2, copper_layers=("Bottom",))
    projected = geo.layout_geometry(dict(components=[raw]))["components"][0]
    assert geo.apply_component_pose(raw, 500, 500, 0, 2) == projected
    for source in (raw, projected):
        top = geo.apply_component_pose(source, 500, 500, 0, 1)
        assert top["pads"][0]["y"] == 10 and top["pads"][0]["layer"] == 1
        assert top["holes"][0]["y"] == 25
        assert geo.apply_component_pose(top, 500, 500, 0, 2) == projected


def test_offline_reopened_geometry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    from eda_agent.eda_adapter.schematic import inspect_export
    from eda_agent.safe_executor import local_audit, native_equivalence, write_verification
    from tests.fixtures.historical import TestPart, TestPin, atom, build_epro2

    def _make_archive(path: Path, side: str) -> Path:
        comp = TestPart(
            "u",
            "U1",
            "resistor",
            "resistor",
            (TestPin("1", "SDA", "SDA"), TestPin("2", "GND", "GND")),
            placement=(500, 500, 0, side),
        )
        stream = bytearray()
        for doc in inspect_export(build_epro2([comp]), max_bytes=64 << 20).documents:
            stream.extend(atom("DOCHEAD", None, dict(doc.head.data)))
            layers: dict[str, int] = {}
            for r in doc.records:
                data: dict[str, Any] = dict(r.data)
                if doc.kind == "PCB":
                    if r.kind == "COMPONENT":
                        data["locked"] = False
                        layers[r.local_id] = int(data["layerId"])
                    if data.get("key") == "Designator":
                        parent = str(data["parentId"])
                        data.update(layerId=layers[parent] + 2, valueVisible=False)
                        data["y"] = float(data["y"]) + 90
                stream.extend(atom(r.kind, r.local_id, data))
            if doc.kind == "PCB":
                stream.extend(
                    atom("POLY", "outline", dict(layerId=11, path=["R", 0, 1600, 2000, 1600]))
                )
        buf = BytesIO()
        with ZipFile(buf, "w", ZIP_DEFLATED) as out:
            out.writestr("fake.epru", stream)
            out.writestr(
                "project2.json",
                json.dumps(dict(title="fake", cbb_project=False, editorVersion="4.1.128")),
            )
        path.write_bytes(buf.getvalue())
        return path

    before = _make_archive(tmp_path / "Top.epro2", "Top")
    after = _make_archive(tmp_path / "Bottom.epro2", "Bottom")
    monkeypatch.setattr(projects, "folder_files", lambda _: {})
    monkeypatch.setattr(client, "start_desktop_client", lambda: pytest.fail("禁止启动"))
    monkeypatch.setattr(
        local_live_ops,
        "execute_script_with_backup_and_reopen",
        lambda *args, **kwargs: dict(reopened_archive=str(after)),
    )
    monkeypatch.setattr(local_live_ops, "get", lambda _: {})
    monkeypatch.setattr(local_audit, "return_path_review", lambda *args: {})
    monkeypatch.setattr(native_equivalence, "after_reopen", lambda _: dict(passed=True))
    monkeypatch.setattr(write_verification, "evaluate_drc", lambda *a, **k: dict(accepted=True))
    monkeypatch.setattr(write_verification, "finish_live_write", lambda *a, **k: None)
    result = local_live_ops.execute_pcb_placement_and_reopen(
        tmp_path,
        tmp_path,
        tmp_path,
        dict(poses={"U1": dict(side="Bottom")}, auto_silk=False, execute=True),
        reusable_before_archive=before,
        reusable_before_disk={},
    )
    assert result["reopened_verification"]["passed"]
    assert (tmp_path / "planned.svg").read_bytes() == (tmp_path / "actual.svg").read_bytes()
