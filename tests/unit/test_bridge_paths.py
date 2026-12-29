"""两路分立桥、同号热盘、双极取样和同网试铺保护。"""

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

from eda_agent.pcb_organizer import trial_run
from eda_agent.pcb_organizer.trial_pour import pour_routes
from eda_agent.workbench.route_rules import plan_rules
from eda_agent.workbench.sense_taps import _shunt

Row = dict[str, Any]
EMPTY: Row = dict(tracks=[], vias=[])
ZONE: Row = dict(net="PG", min_width_mil=8)


def _ring(x: float, y: float, a: float, b: float) -> list[list[float]]:
    return [[x, y], [a, y], [a, b], [x, b]]


def _board() -> Row:
    rule = dict(width=0.25, clearance=0.2, via_d=0.6, via_drill=0.3)
    return dict(
        layers=["Top", "Bottom"],
        outline=[_ring(0, 0, 20, 20)],
        rules=dict(min_clearance=0.2, hole_clearance=0.28, hole_to_hole=0.4, edge_clearance=0.25),
        nets=dict(PG=rule, V=dict(rule, clearance=0.3)),
        pads=[],
        holes=[],
        pours=[],
    )


def _bridges() -> tuple[Row, Row]:
    names = {}
    parts: list[Row] = []
    terminals = []

    def part(ref: str, nodes: str, labels: str = "", value: str = "") -> None:
        pads = [dict(pin=str(i), net=n) for i, n in enumerate(nodes.split(), 1)]
        for i, label in enumerate(labels.split(), 1):
            names[f"{ref}.{i}"] = label
        parts.append(dict(ref=ref, pads=pads, value=value))

    for side in ("a", "b"):
        part(side + "U", f"rail {side}gate {side}p", "D G S")
        parts[-1]["pads"].append(dict(pin="1", net="rail", id="热盘"))
        part(side + "L", f"{side}p {side}ctl {side}i", "D G S")
        part(side + "S", f"ref {side}i", value="7.5mΩ 2W 1%")
        part(side + "neg", f"ref {side}minus", value="1.5kΩ")
        part(side + "pos", f"{side}i {side}plus", value="1.5kΩ")
        part(side + "fb", f"{side}out {side}minus", value="20kΩ")
        part(side + "series", f"{side}read {side}out", value="22Ω")
        part(side + "filter", f"ref {side}read", value="1nF")
        terminals.append(dict(id="pad" + side, net=side + "p"))
    part("op", "aplus aminus aout bplus bminus bout", "IN1+ IN1- OUT1 +INB -INB OUTB")
    return dict(components=parts, standalone_pads=terminals), dict(
        domains=[dict(net="rail", ground="ref")],
        pin_names=names,
    )


@pytest.mark.parametrize("value", ["7.5mΩ 2W 1%", "0R05 1/4W ±1%", "3mΩ 1% 250mW"])
def test_shunt_with_ratings(value: str) -> None:
    assert _shunt(value)


@pytest.mark.parametrize("value", ["7.5MΩ 1%", "0Ω 3W", "0.25Ω 5Ω", "0.2Ω DNP", "22uF 5%"])
def test_other_values(value: str) -> None:
    assert not _shunt(value)


def test_discrete_bridges_and_independent_filters() -> None:
    pcb, power = _bridges()
    original = deepcopy(pcb)
    plan = plan_rules(pcb, power, {"nets": {"ai": {"current_a": 5}}})
    assert not plan["bridge_warnings"] and not plan["sense_taps"]
    assert pcb == original
    assert [leg["standalone_pads"] for leg in plan["bridge_legs"]] == [["pada"], ["padb"]]
    widths = {r["net"]: r for r in plan["widths"]}
    for side, pair in zip(("a", "b"), plan["kelvin_pairs"], strict=True):
        assert pair["filter_net"] == side + "read"
        assert pair["positive"] == dict(source=side + "S.2", target=side + "pos.1", net=side + "i")
        assert pair["negative"] == dict(source=side + "S.1", target=side + "neg.1", net="ref")
        assert widths[side + "read"]["role"] == "敏感反馈"
        for key in ("i", "p"):
            assert widths[side + key]["role"] == "功率路径"
            assert widths[side + key]["width_mil"] >= 20
    assert widths["ai"]["width_mil"] > widths["bi"]["width_mil"]


def test_mismatched_hot_pad_or_feedback_never_certifies_a_pair() -> None:
    pcb, power = _bridges()
    pcb["components"][0]["pads"][-1]["net"] = "wrong"
    plan = plan_rules(pcb, power, {})
    assert [leg["phase_net"] for leg in plan["bridge_legs"]] == ["bp"]
    pcb, power = _bridges()
    power["pin_names"]["op.3"] = "OUT3"
    plan = plan_rules(pcb, power, {})
    assert [pair["phase_net"] for pair in plan["kelvin_pairs"]] == ["bp"]
    assert "ap" in plan["bridge_warnings"][0]
    assert plan["blocked_pour_nets"] == ["ai", "ref"]
    with pytest.raises(ValueError, match="暂停"):
        pour_routes(dict(_board(), blocked_pour_nets=["PG"]), EMPTY, ZONE)


def test_parallel_shunts_cannot_silently_release_the_return_net() -> None:
    pcb, power = _bridges()
    pcb["components"].append(dict(pcb["components"][2], ref="parallel"))
    plan = plan_rules(pcb, power, {})
    assert "并联" in plan["bridge_warnings"][0]
    assert plan["blocked_pour_nets"] == ["ai", "ref"]


def _kelvin_board() -> Row:
    board = _board()
    board["kelvin_pairs"] = []
    for i, y in enumerate((3, 8)):
        for x, ref in ((3, "source"), (9, "receiver")):
            board["pads"].append(
                dict(
                    ref=ref + str(i),
                    num="1",
                    net="PG",
                    at=[x, y],
                    shapes=dict(Top=[_ring(x - 0.55, y - 0.55, x + 0.55, y + 0.55)]),
                )
            )
        board["kelvin_pairs"].append(
            dict(
                positive=dict(net="V", source=f"source{i}.2", target=f"positive{i}.1"),
                negative=dict(net="PG", source=f"source{i}.1", target=f"receiver{i}.1"),
            )
        )
    return board


def test_same_net_guard_follows_every_bend_and_keeps_shunt_connected() -> None:
    board = _kelvin_board()
    vertices = [(3, 3), (4, 4), (8, 4), (9, 3)]
    tracks = [
        dict(net="PG", layer="Top", a=a, b=b, w=0.25)
        for a, b in zip(vertices[:-1], vertices[1:], strict=True)
    ]
    result, report, summary = pour_routes(board, dict(EMPTY, tracks=tracks), ZONE)
    assert not report["violations"] and report["per_net"]["PG"]["connected"]
    assert len(summary["kelvin_guards"]) == 2 and summary["kelvin_added"] == 1
    assert len(result["tracks"]) == 4 and len(tracks) == 3
    for fill in result["fills"]:
        if fill["layer"] == "Top":
            solid = Polygon(fill["outer"], fill["holes"])
            for y in (3, 8):
                assert solid.distance(Point(9, y)) >= 0.75
            assert solid.distance(LineString(vertices[1:3])) > 0.32
            assert solid.distance(Point(7, 8)) > 0.32


@pytest.mark.parametrize(
    "issue", ["via", "pad", "missing", "wrong_net", "cross", "layer", "partial", "conflict"]
)
def test_blind_pour_cannot_bypass_missing_or_shared_path(issue: str) -> None:
    b = _kelvin_board()
    paths = deepcopy(EMPTY)
    if issue == "via":
        paths["vias"].append(dict(net="PG", at=[6, 3], d=0.6, drill=0.3))
    if issue == "pad":
        b["pads"].append(
            dict(ref="branch", num="2", net="PG", shapes=dict(Top=[_ring(5, 2, 6, 4)]))
        )
    if issue == "missing":
        b["pads"].pop()
    if issue == "wrong_net":
        b["pads"][0]["net"] = "V"
    if issue == "cross":
        for i in range(2):
            b["kelvin_pairs"][i]["negative"]["target"] = f"receiver{1 - i}.1"
    if issue == "layer":
        b["pads"][0]["shapes"] = {"Bottom": b["pads"][0]["shapes"]["Top"]}
    if issue in ("partial", "conflict"):
        other = issue == "conflict"
        paths["tracks"].append(
            dict(
                net="V" if other else "PG",
                a=[6, 2] if other else [9, 3],
                b=[6, 4],
                layer="Top",
                w=0.25,
            )
        )
    with pytest.raises(ValueError, match="开尔文"):
        pour_routes(b, paths, ZONE)


def test_trial_from_bound_graph_includes_checked_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = _kelvin_board()
    plan = dict(
        bridge_legs=[],
        kelvin_pairs=board.pop("kelvin_pairs"),
        bridge_warnings=[],
        blocked_pour_nets=[],
    )
    monkeypatch.setattr(
        trial_run, "read_trial_board", lambda _: dict(archive_sha256="sha", pcb_doc_uuid="pcb")
    )
    monkeypatch.setattr(trial_run, "comparison_id", lambda *_: "same")
    monkeypatch.setattr(trial_run, "build_board", lambda *_: deepcopy(board))
    monkeypatch.setattr(
        trial_run,
        "audit_pose",
        lambda *_: dict(
            hard_failure_reasons=[],
            silkscreen_defects=0,
            parallel_decoupling_check={"violation_count": 0},
        ),
    )
    stub = """
from pathlib import Path
import json
req=json.loads(Path('request.json').read_text('utf-8'))
out=dict(schema=req['schema'],id=req['id'],meta=dict(timeout=False),paths=dict(tracks=[],vias=[]))
Path('result.json').write_text(json.dumps(out),'utf-8')
"""
    router = dict(
        engine="process",
        version="test",
        name="离线几何夹具",
        argv=[sys.executable, "-I", "-c", stub],
        supports_pours=True,
    )
    payload = dict(archive=__file__, pour=ZONE)
    dest = tmp_path / "check.json"
    with pytest.raises(ValueError, match="暂停"):
        trial_run.run_trials(
            payload, router, dest, bridge_plan=dict(plan, blocked_pour_nets=["PG"])
        )
    dest = tmp_path / "check-pass.json"
    trial_run.run_trials(payload, router, dest, expected_source=("sha", "pcb"), bridge_plan=plan)
    result = json.loads(dest.read_text("utf-8"))["cases"][0]
    assert result["pour"]["kelvin_added"] == 2
    assert len(result["pour"]["kelvin_guards"]) == 2
    preview = json.loads((dest.with_suffix(".trial") / "0" / "preview.json").read_text("utf-8"))
    assert len(preview["paths"]["tracks"]) == 2 and result["report"]["violations"] == 0
