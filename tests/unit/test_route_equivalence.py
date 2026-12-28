"""真实故障形态的脱敏复现，不依赖任何特定工程。"""

import json
from pathlib import Path
from typing import Any

import pytest

from eda_agent.safe_executor.route_equivalence import compare_routes

Record = tuple[str, str, dict[str, Any]]


def _doc(path: Path, *rows: Record, uid: str = "board") -> Path:
    records = ['{"type":"DOCHEAD"}||' + json.dumps(dict(docType="PCB", uuid=uid, client="test"))]
    records.extend(
        json.dumps(dict(type=kind, id=key, ticket=i)) + "||" + json.dumps(row)
        for i, (kind, key, row) in enumerate(rows, start=1)
    )
    path.write_bytes(("|\n".join(records) + "|\n").encode())
    return path


def _line(key: str, left: float, right: float, **params: Any) -> Record:
    row = dict(netName="S", layerId=1, width=6, startX=left, startY=1, endX=right, endY=1)
    return "LINE", key, {**row, **params}


def test_resegment_is_not_a_residual(tmp_path: Path) -> None:
    a = _doc(tmp_path / "a.txt", _line("old", 10, 0), _line("next", 10, 20))
    b = _doc(tmp_path / "b.txt", _line("new", 0, 18), _line("last", 20, 18))
    c = _doc(tmp_path / "c.txt", _line("merged", 20, 0))
    assert compare_routes(a, b)["passed"]
    assert compare_routes(b, c)["passed"]
    _doc(c, _line("merged", 20, 0), _line("old", 0, 10))
    r = compare_routes(a, c)
    assert not r["passed"] and r["differences"][0]["net"] == "S"


def test_same_union_total_and_count_but_moved_duplicate(tmp_path: Path) -> None:
    base = _line("main", 0, 20)
    a = _doc(tmp_path / "a.txt", base, _line("repeat", 0, 3))
    b = _doc(tmp_path / "b.txt", base, _line("repeat", 14, 17))
    assert not compare_routes(a, b)["passed"]


@pytest.mark.parametrize(
    "patch",
    [
        dict(layerId=2),
        dict(width=6.0001),
        dict(endX=12.00001),
        dict(netName="X"),
        dict(startY=1.01, endY=1.01),
        dict(locked=True),
    ],
)
def test_changed_track(tmp_path: Path, patch: dict[str, Any]) -> None:
    a = _doc(tmp_path / "a.txt", _line("a", 0, 12))
    b = _doc(tmp_path / "b.txt", _line("a", 0, 12, **patch))
    assert not compare_routes(a, b)["passed"]


def test_4_digit_rounding_limited_to_known_peer(tmp_path: Path) -> None:
    a = _doc(tmp_path / "a.epcb2", _line("same", 10.10105, 20.10005, width=7.00005))
    b = _doc(tmp_path / "b.txt", _line("same", 10.101, 20.1001, width=7.0))
    for x, y in [(a, b), (b, a)]:
        r = compare_routes(x, y)
        assert r["passed"] and r["max_view_rounding_mil"] == 0.00005
        assert r["view_rounding_count"] == 3
    _doc(b, _line("same", 10.101, 20.1002, width=7))
    assert not compare_routes(a, b)["passed"]
    _doc(b, _line("other", 10.101, 20.1001, width=7))
    assert not compare_routes(a, b)["passed"]


def test_via_and_teardrop(tmp_path: Path) -> None:
    line = _line("s", 0, 5)
    via: Record = (
        "VIA",
        "v",
        dict(netName="S", centerX=0, centerY=1, holeDiameter=6, viaDiameter=12),
    )
    drop: Record = "TEARDROP", "d", dict(netName="S", layerId=1, refs=["s", "v"], path=[1, 3])
    a = _doc(tmp_path / "a.txt", line, via, drop)
    b = _doc(tmp_path / "b.txt", line, via, drop)
    assert compare_routes(a, b)["passed"]
    for changed in [
        [line, via],
        [line, drop],
        [line, ("VIA", "v", dict(via[2], holeDiameter=7)), drop],
        [line, via, ("TEARDROP", "d", dict(drop[2], refs=["missing", "v"]))],
        [line, via, ("TEARDROP", "d", dict(drop[2], path=[1, 4]))],
    ]:
        _doc(b, *changed)
        assert not compare_routes(a, b)["passed"]


def test_copper_ring_and_solid_width_need_real_fill(tmp_path: Path) -> None:
    ring = [0, 0, "L", 0, 10, 10, 10, 10, 0, 0, 0]
    opposite = [0, 0, "L", 10, 0, 10, 10, 0, 10, 0, 0]
    body = dict(netName="0", layerId=15, width=5, path=[ring], pourType={"pourType": "SOLID"})
    saved: Record = "POUR", "zone", body
    window: Record = "POUR", "zone", dict(body, width=0.2, path=[opposite])
    fill: Record = "POURED", '["POURED","zone"]', dict(pourFill=[{"path": [ring]}])
    a = _doc(tmp_path / "a.epcb2", saved, fill)
    b = _doc(tmp_path / "b.txt", window, fill)
    result = compare_routes(a, b)
    assert result["passed"] and result["view_warnings"][0]["filled_paths_equal"]
    _doc(b, window, ("POURED", fill[1], dict(pourFill=[{"path": [[1, 1]]}])))
    assert not compare_routes(a, b)["passed"]
    _doc(a, saved)
    _doc(b, window)
    assert not compare_routes(a, b)["passed"]


def test_id_must_match_and_invalid_input_is_unchecked(tmp_path: Path) -> None:
    a = _doc(tmp_path / "a.txt", _line("a", 0, 5))
    b = _doc(tmp_path / "b.txt", _line("a", 0, 5), uid="other")
    assert not compare_routes(a, b)["checked"]
    _doc(b, _line("a", 0, 5), _line("a", 0, 5))
    result = compare_routes(a, b)
    assert not result["checked"] and not result["passed"]
