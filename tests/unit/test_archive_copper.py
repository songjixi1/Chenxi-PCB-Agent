"""多层归档只读回放。所有测试均以内存图元构造，不接触工作工程。"""

import json
from pathlib import Path
from typing import Any

import networkx as nx  # type: ignore[import-untyped]
import pytest
import shapely as sh  # type: ignore[import-untyped]

from eda_agent.eda_adapter.board_copper import board_copper, logical_pins
from eda_agent.eda_adapter.records import Atom, Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.pcb_organizer.archive_copper import copper_shapes
from eda_agent.pcb_organizer.copper_links import link_copper
from eda_agent.pcb_organizer.trial_source import copper_profile, stack_issue
from eda_agent.safe_executor.return_review import _leg
from eda_agent.workbench.archive_copper import archive_copper
from eda_agent.workbench.power_review import power_review
from eda_agent.workbench.stackup import stackup


def _row(kind: str, local: str, **data: object) -> Atom:
    return Atom(1, kind, local, {}, data)


def _board(*items: Atom) -> Document:
    layers = []
    for i, n in enumerate((1, 18, 16, 17, 15, 2, 71)):
        d = (
            {}
            if n == 71
            else dict(layerId=n, use=True, layerType={1: "TOP", 2: "BOTTOM"}.get(n, "SIGNAL"))
        )
        layers.append(_row("LAYER", json.dumps(["LAYER", n]), **d))
        if n != 71:
            layers.append(_row("LAYER_PHYS", json.dumps(["LAYER_PHYS", n]), zIndex=10 * i))
    return Document(_row("DOCHEAD", "doc"), "pcb", "PCB", "v1", (*items, *layers))


def _stack(board: Document) -> dict[str, Any]:
    return stackup(Path("离线.epro2"), SchematicSnapshot("fixture", (board,), (), ()))


def _track(name: str, x: float, end: float, y: float, code: int) -> Atom:
    return _row(
        "LINE", name, netName=name, startX=x, startY=y, endX=end, endY=y, layerId=code, width=4
    )


def _pour(key: str, layer: int, net: str, rect: list[float]) -> list[Atom]:
    return [
        _row("POUR", key, layerId=layer, netName=net),
        _row(
            "POURED",
            json.dumps(["POURED", key]),
            pourFill=[dict(fill=True, strokeWidth=0, path=[["R", *rect]])],
        ),
    ]


def test_header_layers_and_counts() -> None:
    doc = _board(
        *_pour("g", 18, "RET", [0, 4, 10, 4]),
        _track("A", 0, 40, 0, 17),
        _track("B", 0, 40, 30, 1),
        _row(
            "PAD",
            "phase",
            netName="M",
            layerId=1,
            centerX=2,
            centerY=3,
            defaultPad=dict(width=2, height=4, padType="RECT"),
        ),
    )
    stack = _stack(doc)
    assert stack["codes"] == [1, 18, 16, 17, 15, 2]
    assert stack["count"] == 6
    assert "6 层" in stack_issue(
        copper_profile((a.kind, dict(a.data, _record_id=a.local_id)) for a in doc.records)
    )
    counts, summary, pads = board_copper(doc)
    assert counts["pours"] == summary["poured"] == 1
    assert counts["lines"] == 2 and summary["outer_lines"] == 1
    assert summary["by_layer"]["17"]["lines"] == 1
    assert pads[0]["id"] == "phase" and pads[0]["net"] == "M"
    (area,) = copper_shapes(doc, set(stack["codes"]))["areas"]
    assert area["code"] == 18 and area["net"] == "RET"
    assert area["shape"].bounds == (0.0, 0.0, 100.0, 40.0)


@pytest.mark.parametrize("kind", ["LAYER", "LAYER_PHYS"])
def test_header_conflicts_block_stack(kind: str) -> None:
    board = _board(_row(kind, json.dumps([kind, 71]), layerId=72))
    stack = _stack(board)
    assert stack["count"] == 0 and "冲突" in stack["detail"]


def test_same_pin_keeps_two_physical_pads_but_conflict_is_never_power() -> None:
    pads = [
        dict(id=str(i), num="1", x=i * 10, y=0, w=5, h=5, shape="RECT", net="OUT") for i in range(2)
    ]
    parts = [dict(pid="u", des="X", pads=pads, x=0, y=0, ang=0, side="Top", layer=1)]
    sch = dict(id="sch", components=[dict(ref="X", pads=[dict(pin="1", net="OUT", name="VDD")])])
    logic = logical_pins(parts)
    assert len(logic["X.1"]["pads"]) == 2 and logic["X.1"]["net"] == "OUT"
    review = power_review(dict(components=parts), Path("离线"), [sch])
    assert review["pin_names"]["X.1"] == "VDD"
    assert len(review["multi_pads"]["X.1"]) == 2
    assert review["domains"][0]["members"][0]["pins"] == ["1"]
    pads[1]["net"] = "OTHER"
    assert logical_pins(parts)["X.1"]["conflict"]
    review = power_review(dict(components=parts), Path("离线"), [sch])
    assert not review["domains"] and "X.1" not in review["pin_names"]


def test_real_segments_missing_reference_via_and_crossing() -> None:
    doc = _board(
        *_pour("g", 18, "ZERO", [0, 5, 6, 5]),
        *_pour("b", 18, "OTHER", [7, 5, 6, 5]),
        *_pour("h", 15, "ZERO", [0, 5, 13, 5]),
        _track("TEST", 0, 50, 20, 1),
        _track("TEST", 50, 120, 20, 1),
        _track("DATA", 10, 110, 32, 1),
        _track("TEST", 10, 80, 20, 2),
        _row(
            "VIA",
            "v",
            netName="TEST",
            centerX=10,
            centerY=20,
            viaType="NORMAL",
            viaDiameter=11,
            holeDiameter=5,
        ),
    )
    part = dict(
        des="X",
        pads=[dict(net=net, num=num) for num, net in enumerate(("ZERO", "OTHER", "TEST", "DATA"))],
    )
    board = dict(pcb_doc_uuid="pcb", components=[part])
    power = dict(pin_names={"X.0": "VSS", "X.1": "GND", "X.2": "+INA", "X.3": "SW"})
    result = archive_copper(doc, board, _stack(doc), power)
    risk = result["risks"]
    p = next(a for a in risk if a["kind"] == "parallel")
    assert p["length_mm"] == 2.54 and p["priority"] == 2 and p["gap_mm"] == 0.2032
    assert p["axis"] == [1, 0]
    assert all(len(a["segment"]) == 2 for a in risk if a["kind"] == "reference")
    assert all(a["radius_mm"] == 1.5 for a in risk if a["kind"] == "via")
    assert any(a["kind"] == "reference" and a["crossed"] == ["OTHER"] for a in risk)
    assert any(a["kind"] == "via" and a["distance_mm"] is None for a in risk)
    assert result["probe_pins"]["TEST"] == ["X.2 +INA"]
    assert len(result["risk_groups"]) <= len(risk)
    assert len(result["tracks"]) == 4


def test_fill_without_owner_or_with_mismatched_layer_is_not_copper() -> None:
    a, b = _pour("g", 18, "ZERO", [0, 5, 6, 5])
    assert not copper_shapes(_board(b), {18})["areas"]
    child = dict(fill=True, layerId=1, path=[["R", 0, 0, 1, 1]])
    data = copper_shapes(_board(a, _row("POURED", b.local_id, pourFill=[child])), {18, 1})
    assert not data["areas"] and data["issues"]


def test_conductive_path_needs_overlapping_copper_and_valid_same_net_via() -> None:
    a, b = [
        dict(net="X", key=("q", str(n)), pin=f"Q.{n}", xy=(x, 0), radius=3, layers=["Top"])
        for n, x in enumerate((0, 90))
    ]
    shapes: dict[str, Any] = dict(
        areas=[dict(net="X", code=18, shape=sh.box(-5, -5, 100, 5))],
        tracks=[],
        vias=[
            dict(net="X", at=(0, 0), d=8, drill=2, excluded=[]),
            dict(net="X", at=(90, 0), d=8, drill=2, excluded=[]),
        ],
    )

    def test() -> dict[str, Any]:
        graphs = {"X": nx.Graph()}
        link_copper(shapes, [a, b], {"Top": 1, "Inner1": 18}, graphs)
        return _leg(a, b, [], graphs)

    assert test()["trace_status"] == "COPPER_CHAIN"
    shapes["vias"][0]["excluded"] = [18]
    assert test()["trace_status"] == "ENDPOINTS_ONLY"
    shapes["vias"][0].update(excluded=[], net="Y")
    assert test()["trace_status"] == "ENDPOINTS_ONLY"
    shapes["vias"][0]["net"] = "X"
    shapes["areas"] = [dict(net="X", code=18, shape=sh.box(x, -5, x + 20, 5)) for x in (-5, 80)]
    assert test()["trace_status"] == "ENDPOINTS_ONLY"
