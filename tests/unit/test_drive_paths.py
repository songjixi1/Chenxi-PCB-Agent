"""端点与实铜独立验收。只在临时目录向无布线温湿度样例增加明确的测试铜形。"""

import hashlib
import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.drive_paths import audit_paths

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
LINK = dict(source="R1.1", target="R2.1")
A, B = (864.66, 252), (864.66, 535)
P, Q = (864.66, 330), (864.66, 460)
Point = tuple[float, float]
Record = tuple[str, dict[str, Any]]


def _line(a: Point, b: Point, layer: int = 1, net: str = "3V3") -> Record:
    return "LINE", dict(
        layerId=layer, netName=net, width=6, startX=a[0], startY=a[1], endX=b[0], endY=b[1]
    )


def _via(p: Point) -> Record:
    return "VIA", dict(
        viaType="NORMAL", netName="3V3", centerX=p[0], centerY=p[1], viaDiameter=18, holeDiameter=9
    )


def _archive(tmp: Path, *records: Record) -> Path:
    archive = tmp / "实铜副本.epro2"
    payload = ""
    for i, (kind, data) in enumerate(records):
        header = dict(type=kind, id=f"test{i}", ticket=300000 + i)
        payload += json.dumps(header) + "||" + json.dumps(data) + "|\n"
    with ZipFile(SOURCE) as src, ZipFile(archive, "w") as out:
        for name in src.namelist():
            raw = src.read(name)
            if name.endswith(".epru"):
                start = raw.index(b'{"type":"PAD_NET"')
                raw = raw[:start] + payload.encode() + raw[start:]
            out.writestr(name, raw)
    return archive


def _codes(audit: dict[str, Any]) -> set[str]:
    assert not audit["ok"] and audit["status"] == "REVIEW"
    return {r["issue"] for r in audit["issues"]}


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"links": []},
        {"source": "R1.1"},
        dict(LINK, target="R1.1"),
        dict(LINK, max_vias=False),
        dict(LINK, max_detour=float("nan")),
        dict(LINK, kind="protection", polarity="unknown"),
        dict(LINK, max_length=4),
        dict(LINK, kind="driver"),
    ],
)
def test_missing_or_invalid_links_are_unverified(bad: dict[str, Any]) -> None:
    assert "PATH_UNVERIFIED" in _codes(audit_paths(SOURCE, bad))


def test_names_alone_do_not_prove_connectivity() -> None:
    assert "COPPER_PATH_NOT_PROVEN" in _codes(audit_paths(SOURCE, LINK))
    assert "ENDPOINT_MISSING" in _codes(audit_paths(SOURCE, dict(LINK, target="R8.1")))
    assert "NET_MISMATCH" in _codes(audit_paths(SOURCE, dict(LINK, target="R2.2")))
    assert "NET_MISMATCH" in _codes(audit_paths(SOURCE, dict(LINK, net="GND")))


def test_direct_tap_and_same_net_shared_branch(tmp_path: Path) -> None:
    link = dict(LINK, kind="sense", polarity="negative")
    arch = _archive(tmp_path, _line(A, P), _line(P, B))
    before = hashlib.sha256(arch.read_bytes()).hexdigest()
    result = audit_paths(arch, link)
    assert result["ok"], result
    assert (
        result["identity"]["archive_sha256"]
        == before
        == hashlib.sha256(arch.read_bytes()).hexdigest()
    )
    tap = result["details"][0]
    assert tap["branch"]["isolated"] and tap["length_mm"] == pytest.approx(283 * 0.0254)
    assert tap["detour"] == pytest.approx(1) and tap["via_count"] == 0
    assert tap["connected_without_fill"]
    arch = _archive(
        tmp_path,
        _line(A, P),
        _line(P, B),
        _line(P, (986.67, 330)),
        _line((986.67, 330), (986.67, 379.25)),
    )
    shared = audit_paths(arch, link)
    assert _codes(shared) == {"SHARED_SENSE_BRANCH"}
    assert shared["details"][0]["branch"]["other_contacts"] == ["U1.3"]


def test_copper_sharing_reaches_beyond_trace_endpoints(tmp_path: Path) -> None:
    # 线网图中没有分支，实心铜片仍让取样支路直达同网的另一个引脚。
    fill = (
        "FILL",
        dict(
            layerId=1,
            netName="3V3",
            path=[860, 320, "L", 990, 320, 990, 380, 982, 380, 982, 330, 860, 330, 860, 320],
        ),
    )
    arch = _archive(tmp_path, _line(A, B), fill)
    result = audit_paths(arch, dict(LINK, kind="sense"))
    assert _codes(result) == {"SHARED_SENSE_BRANCH"}
    assert result["details"][0]["branch"]["other_contacts"] == ["U1.3"]


def test_copper_plane_does_not_prove_length(tmp_path: Path) -> None:
    fill = (
        "FILL",
        dict(
            layerId=1, netName="3V3", path=[860, 250, "L", 870, 250, 870, 540, 860, 540, 860, 250]
        ),
    )
    arch = _archive(tmp_path, fill)
    result = audit_paths(arch, dict(LINK, kind="return"))
    assert result["ok"], result
    link = result["details"][0]
    assert link["evidence"] == "COPPER_CHAIN" and not link["connected_without_fill"]
    assert "length_mm" in link["unmeasured"] and "length_mm" not in link
    assert "LENGTH_MM_UNVERIFIED" in _codes(audit_paths(arch, dict(LINK, max_length_mm=20)))


def test_crossed_layers_require_real_vias_and_are_measured(tmp_path: Path) -> None:
    parts = [_line(A, P), _line(P, Q, 2), _line(Q, B)]
    arch = _archive(tmp_path, *parts)
    assert "COPPER_PATH_NOT_PROVEN" in _codes(audit_paths(arch, LINK))
    arch = _archive(tmp_path, *parts, _via(P), _via(Q))
    result = audit_paths(arch, dict(LINK, kind="protection", polarity="active_low"))
    assert result["ok"], result
    assert result["details"][0]["via_count"] == 2
    assert result["details"][0]["layers"] == [1, 2]
    assert "VIA_COUNT_EXCEEDED" in _codes(audit_paths(arch, dict(LINK, max_vias=1)))
    assert "SENSE_UNVERIFIED" in _codes(audit_paths(arch, dict(LINK, kind="sense")))


def test_detour_reports_measurement_without_inventing_limits(tmp_path: Path) -> None:
    a, b = (730, 340), (730, 445)
    arch = _archive(tmp_path, _line(A, a), _line(a, b), _line(b, B))
    result = audit_paths(arch, LINK)
    assert result["ok"] and result["details"][0]["detour"] > 1.2
    assert _codes(audit_paths(arch, dict(LINK, max_detour=1.2, max_length_mm=8))) == {
        "DETOUR_EXCEEDED",
        "LENGTH_MM_EXCEEDED",
    }


def test_shared_tracks_are_observations_for_ordinary_links(tmp_path: Path) -> None:
    arch = _archive(
        tmp_path,
        _line(A, P),
        _line(P, B),
        _line(P, (986.67, 330)),
        _line((986.67, 330), (986.67, 379.25)),
    )
    result = audit_paths(arch, dict(links=[LINK, dict(LINK, target="U1.3")]))
    assert result["ok"]
    assert result["details"][0]["shared_traces"][0]["ids"] == ["test0"]


def test_foreign_copper_overlap_needs_review_even_with_same_net_path(tmp_path: Path) -> None:
    arch = _archive(tmp_path, _line(A, B), _line((830, 350), (900, 350), net="GND"))
    result = audit_paths(arch, LINK)
    assert "FOREIGN_COPPER_CONTACT" in _codes(result)
    assert set(result["issues"][0]["objects"]) == {"test0", "test1"}
    assert result["details"][0]["connected"]
    other_layer = _archive(tmp_path, _line(A, B), _line((830, 350), (900, 350), 2, "GND"))
    assert audit_paths(other_layer, LINK)["ok"]
