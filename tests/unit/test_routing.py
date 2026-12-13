"""仅投影单一宿主的层与图元，不依赖共享样本。"""

import pytest

from eda_agent.eda_adapter.pcb import HostPcb
from eda_agent.eda_adapter.records import Atom, Document
from eda_agent.eda_adapter.routing import board_outline, inspect_routing


def row(line: int, kind: str, uid: str = "", **data: object) -> Atom:
    return Atom(line, kind, uid or str(line), {}, data)


TOP = row(2, "LAYER", '["LAYER",1]', layerId=1, layerType="TOP")
BOTTOM = row(3, "LAYER", '["LAYER",2]', layerType="BOTTOM")


def host(*extra: Atom) -> HostPcb:
    return HostPcb(
        "board", Document(row(1, "DOCHEAD"), "host", "PCB", "1", (TOP, BOTTOM, *extra)), (), ()
    )


def test_tracks_vias_and_lines() -> None:
    evidence = inspect_routing(
        host(
            row(4, "LINE", layerId=1, locked=True, netName=""),
            row(5, "ARC", layerId=2),
            row(6, "VIA"),
            row(7, "LINE", layerId=11),
            row(8, "ARC", layerId=3),
            row(9, "LINE", layerId=15),
            row(10, "ARC", layerId=46),
            row(11, "LAYER", '["LAYER",11]', layerType="OUTLINE"),
            row(12, "LAYER", '["LAYER",3]', layerType="TOP_SILK"),
            row(13, "LAYER", '["LAYER",15]', layerType="SIGNAL", show=False),
            row(14, "LAYER", '["LAYER",46]', layerType="PLANE"),
        )
    )
    assert [r.line for r in evidence.tracks] == [4, 5, 9, 10]
    assert [r.line for r in evidence.vias] == [6]
    assert not evidence.findings


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        (row(4, "LINE", layerId=True), "TRACK_LAYER_UNKNOWN"),
        (row(4, "ARC", layerId=11), "TRACK_LAYER_UNKNOWN"),
        (row(4, "LINE"), "TRACK_LAYER_UNKNOWN"),
        (row(4, "LAYER", '["LAYER",11]', layerType="TOP"), "LAYER_UNRESOLVED"),
        (row(4, "LAYER", '["LAYER",15]', layerType="TOP_SILK"), "LAYER_UNRESOLVED"),
        (row(4, "LAYER", '["LAYER",true]', layerType="TOP"), "LAYER_KEY_INVALID"),
        (row(4, "LAYER", '["LAYER",3]', layerId=4, layerType="TOP_SILK"), "LAYER_KEY_INVALID"),
        (row(4, "LAYER", "bad"), "LAYER_KEY_INVALID"),
        (row(4, "POUR"), "ROUTING_NOT_ASSESSED"),
        (row(4, "TEARDROP"), "ROUTING_NOT_ASSESSED"),
        (row(4, "FUTURE"), "ROUTING_NOT_ASSESSED"),
    ],
)
def test_unknown_records(extra: Atom, code: str) -> None:
    (finding,) = inspect_routing(host(extra)).findings
    assert (finding.code, finding.lines) == (code, (4,))


def test_duplicate_layer_even_with_distinct_serialization() -> None:
    result = inspect_routing(
        host(
            row(4, "LAYER", '["LAYER", 1]', layerType="TOP"),
            row(5, "LINE", layerId=1),
            row(6, "LAYER", '["LAYER",12]', layerType="MULTI"),
            row(7, "ARC", layerId=12),
        )
    )
    assert not result.tracks
    assert {f.code: f.lines for f in result.findings} == {
        "LAYER_AMBIGUOUS": (2, 4),
        "OUTER_LAYERS_INCOMPLETE": (1,),
        "TRACK_LAYER_UNKNOWN": (5,),
        "TRACK_LAYER_UNSUPPORTED": (7,),
    }


@pytest.mark.parametrize(
    "path",
    [
        None,
        [],
        [[0, 0, "L", 10, 0, 10, 10], [1, 1, "L", 2, 1, 2, 2]],
        [["R", 0, 0, 100, 100, 0, 0]],
        [[0, 0, "ARC", 90, 2, 2, 0, 1]],
        [[0, 0, "L", 10, 0, 0, 10, "L"]],
        [[0, 0, "L", 10, 0, "L", True, 10]],
        [[0, 0, "L", 10, 0, "L", "L", 1, 10]],
    ],
)
def test_unsupported_board(path: object) -> None:
    with pytest.raises(ValueError, match="板框"):
        board_outline(host(row(4, "BOARD", "BOARD", path=path)))


def test_explicit_close() -> None:
    path = [[0, 0, "L", 10, 0, "L", 0, 10, 0, 0]]
    assert board_outline(host(row(4, "BOARD", "BOARD", path=path))) == ((0, 0), (10, 0), (0, 10))
