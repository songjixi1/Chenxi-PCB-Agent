"""交付索引、同网测量旁路与本地资源重复的回归样例。"""

import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
import shapely as sh  # type: ignore[import-untyped]

from eda_agent import board_audit
from eda_agent.cli import local
from eda_agent.eda_adapter.records import read_documents
from eda_agent.pcb_organizer.copper_audit import _drill, _paint, _read_package, _sense
from eda_agent.safe_executor.historical_source import _merge_document, _split_stream


def test_bound_evidence_detects_outdated_files_or_unchecked_drc(tmp_path: Path) -> None:
    key = {"archive_sha256": "a" * 64, "gerber_sha256": "b" * 64}
    p = tmp_path / "drc.json"
    result = dict(
        state="passed",
        totalCount=0,
        failedItems=0,
        violations=[],
        groups=[dict(name="间距", count=0)],
    )
    p.write_text(json.dumps(result), "utf8")
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    row = dict(kind="drc", path=p.name, sha256=sha, archive_sha256=key["archive_sha256"])
    [x] = board_audit._evidence([row], key, tmp_path)
    assert x["status"] == "MATCHED" and x["summary"]["clean"]
    for k, v in [
        ("failedItems", 1),
        ("totalCount", 1),
        ("groups", []),
        ("state", "unknown"),
        ("violations", [{}]),
    ]:
        assert not board_audit._drc(dict(result, **{k: v}))["clean"]
    [x] = board_audit._evidence([dict(row, kind="thermal")], key, tmp_path)
    assert x["status"] == "UNBOUND"
    p.write_text(json.dumps(dict(result, failedItems=1)), "utf8")
    [x] = board_audit._evidence([row], key, tmp_path)
    assert not x["summary"]["clean"] and x["status"] == "STALE"
    with pytest.raises(ValueError, match="重复"):
        board_audit._evidence([row, row], key, tmp_path)


def test_previous_is_not_silently_reused() -> None:
    r: dict[str, Any] = dict(
        schema=board_audit.SCHEMA,
        identity=dict(archive_sha256="A", gerber_sha256="B"),
        counts=dict(lines=3),
        evidence=[dict(kind="drc", sha256="1")],
    )
    assert not board_audit._delta(r, r)["outdated"]
    delta = board_audit._delta(
        r,
        dict(
            r, counts=dict(lines=4), identity=dict(r["identity"], archive_sha256="C"), evidence=[]
        ),
    )
    assert (
        delta["outdated"]
        and delta["changed_evidence"] == ["drc"]
        and delta["counts"]["lines"] == [3, 4]
    )


def test_audit_does_not_execute_or_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "result.json"
    monkeypatch.setattr(board_audit, "audit", lambda *a: dict(status="REVIEW"))
    args = ["eda-local", "board-audit", "--source", "a.epro2", "--output-file", str(p)]
    for extra, code in [(["--execute"], 2), ([], 1), ([], 2)]:
        monkeypatch.setattr(sys, "argv", args + extra)
        with pytest.raises(SystemExit) as err:
            local.main()
        assert err.value.code == code
        if extra:
            assert not p.exists()
        else:
            assert json.loads(p.read_bytes())["status"] == "REVIEW"


def test_no_missing_or_repeated_inner_layer(tmp_path: Path) -> None:
    p = tmp_path / "x.zip"
    with ZipFile(p, "w") as z:
        for suff in ["GTL", "G1", "GBL"]:
            z.writestr("a." + suff, "test")
    with pytest.raises(ValueError, match="缺失"):
        _read_package(p, [1, 15, 16, 2])
    with pytest.raises(ValueError, match="额外"):
        _read_package(p, [1, 2])
    with ZipFile(p, "a") as z:
        z.writestr("b.G1", "test")
    with pytest.raises(ValueError, match="重复"):
        _read_package(p, [1, 15, 16, 2])


def test_positive_negative_and_slot() -> None:
    im = _paint(
        "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,2*%\n%ADD11C,1*%\nD10*\nX0Y0D03*\n%LPC*%\nD11*\nX0Y0D03*\nM02*\n"
    )
    assert 2.35 < im.area < 2.36 and not im.covers(sh.Point(0, 0))
    drill = "M48\nMETRIC,LZ,0000.00000\nT01C0.40\n%\nG90\nT01\nX1.0Y1.0G85X2.0Y1.0\nM30"
    [slot] = _drill(drill)
    assert slot.bounds == pytest.approx((0.8, 0.8, 2.2, 1.2))
    with pytest.raises(ValueError):
        _drill(drill.replace("G90", "G91"))


def test_kelvin_unintended_connection_is_not_excused_by_net() -> None:
    def pin(label: str, x: float) -> dict[str, Any]:
        return dict(
            net="N",
            layer=1,
            point=sh.Point(x, 0.5),
            rect=True,
            label=label,
            bounds=(x - 0.25, 0, x + 0.25, 1),
        )

    anchors = [pin("R.1", 0.5), pin("S.3", 1.5), pin("G.2", 3)]
    end = dict(net="N", source="R.1", target="S.3")

    def check(width: float) -> dict[str, Any]:
        return _sense(
            [dict(positive=end, negative=end)], anchors, {(1, "N"): [sh.box(0, 0, width, 1)]}
        )[0]

    assert check(2)["status"] == "ISOLATED"
    assert check(4)["status"] == "REVIEW" and check(4)["other_contacts"] == ["G.2"]
    anchors.append(pin("S.3", 1.7))
    assert check(2)["status"] == "UNKNOWN"


def _symbol(version: str, up: bool, y: float) -> bytes:
    header = '{"type":"DOCHEAD","ticket":1}||'
    head = dict(docType="SYMBOL", client="A", uuid="s", version=version)
    record = '{"type":"PIN","ticket":2,"id":"p"}||'
    pin: dict[str, Any] = dict(x=1, y=y, rotation=0)
    if up:
        pin["yAxisDirection"] = "up"
    return (header + json.dumps(head) + "|\n" + record + json.dumps(pin) + "\n").encode()


def test_folder_split_exact_axis_and_numeric_version() -> None:
    a, b, c = (
        _symbol("1700000000123", True, 2),
        _symbol("1700000000234", False, -2),
        _symbol("1700000000234", False, -2.01),
    )
    docs = list(read_documents(_split_stream(a + b + c), exported=True, split_library=True))
    store: dict[str, Any] = {}
    merged: list[str] = []
    for d in docs[:2]:
        _merge_document(store, d, merged)
    assert merged == ["SYMBOL s"]
    with pytest.raises(ValueError, match="冲突"):
        _merge_document(store, docs[2], merged)
    with pytest.raises(ValueError):
        list(
            read_documents(
                _split_stream(a + b'{"type":"PIN","ticket":3,"id":"x"}||{}\n'),
                exported=True,
                split_library=True,
            )
        )
