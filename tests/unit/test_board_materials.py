"""同一板的材料明细、交付附件、上次报告应能独立阻断错版。"""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from eda_agent import board_audit

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_material_files_share_board_and_bind_previous_report(tmp_path: Path) -> None:
    bom = tmp_path / "出货清单.csv"
    bom.write_text(
        "位号,立创编号\nC1,C14663\nC2,C14445\nJ1,C2691448\nR1 R2,C25804\nU1,C2909890\n",
        "utf-8-sig",
    )
    variants = tmp_path / "封装差异.csv"
    variants.write_text(
        "位号,立创号,当前封装,公库封装,保留依据\nR1,C25804,R0603,R0603-B,焊盘尺寸\n",
        "utf8",
    )
    config = dict(
        materials=dict(bom=bom.name, variants=variants.name),
        required_evidence=["bom", "variants"],
    )
    full = board_audit.audit(SOURCE, config, tmp_path)
    report = board_audit.compact(full)
    m = report["materials"]
    assert report["status"] == "ARCHIVE_ONLY" and m["status"] == "CHECKED"
    assert not report["missing_evidence"] and report["quote_status"] == "NOT_PROVIDED"
    assert m["identity"]["archive_sha256"] == full["identity"]["archive_sha256"]
    assert m["sources"]["bom"]["sha256"] == _hash(bom)
    assert m["sources"]["variants"]["sha256"] == _hash(variants)
    assert "parts" not in m and m["counts"]["catalog_differences"] == 1

    previous = tmp_path / "上次.json"
    previous.write_text(json.dumps(full), "utf8")
    # 仅调整位号分隔写法不改变物料含义，仍需报告上一批证据已非同一文件。
    bom.write_text(bom.read_text("utf-8-sig").replace("R1 R2", "R1、R2"), "utf-8-sig")
    next_report = board_audit.audit(SOURCE, dict(config, previous=previous.name), tmp_path)
    assert next_report["materials"]["status"] == "CHECKED"
    assert next_report["status"] == "STALE"
    assert next_report["delta"]["changed_materials"] == ["bom"]


def test_material_snapshot_must_match_board(tmp_path: Path) -> None:
    identity = dict(archive_sha256="0" * 64, pcb_doc_uuid="pcb", board_id="board")
    with pytest.raises(ValueError, match="快照"):
        board_audit._materials(SOURCE, {}, identity, tmp_path)


def test_old_order_mismatch_and_omitted_part_both_need_review(tmp_path: Path) -> None:
    materials = dict(
        expected=[dict(designator="R1", value="4K7")],
        expected_scope=["R1", "R2"],
    )
    report = board_audit.audit(SOURCE, dict(materials=materials), tmp_path)
    assert report["status"] == "REVIEW"
    assert report["materials"]["issue_counts"] == {"REFERENCE_MISMATCH": 1, "MISSING_REFERENCE": 1}
    assert report["materials"]["expected_sha256"]


def test_missing_required_files_and_wrong_drc_baseline(tmp_path: Path) -> None:
    drc = tmp_path / "drc.json"
    drc.write_text(
        json.dumps(
            dict(
                state="passed",
                violations=[],
                totalCount=0,
                failedItems=0,
                groups=[dict(name="间距", count=0)],
            )
        ),
        "utf8",
    )
    entry = dict(kind="drc", path=drc.name, sha256=_hash(drc), archive_sha256=_hash(SOURCE))
    config = dict(
        required_evidence=["drc", "placement", "gerber", "bom", "calculation", "quote"],
        evidence=[entry],
    )
    first = board_audit.compact(board_audit.audit(SOURCE, config, tmp_path))
    assert first["status"] == "REVIEW" and first["drc"]["clean"]
    assert first["missing_evidence"] == ["bom", "calculation", "gerber", "placement", "quote"]
    entry["archive_sha256"] = "0" * 64
    second = board_audit.audit(SOURCE, config, tmp_path)
    assert second["status"] == "STALE"
    assert second["evidence"][0]["changed"] == ["archive_sha256"]


def test_material_attachment_must_match_the_csv_actually_audited(tmp_path: Path) -> None:
    identity = dict(archive_sha256="a" * 64, gerber_sha256="b" * 64)
    items = []
    for kind in ("placement", "calculation", "quote", "bom"):
        path = tmp_path / kind
        path.write_text(kind, "utf8")
        items.append(dict(kind=kind, path=path.name, sha256=_hash(path), **identity))
    report: dict[str, Any] = dict(
        identity=identity,
        evidence=board_audit._evidence(items, identity, tmp_path),
        materials=dict(sources=dict(bom=dict(sha256="c" * 64))),
    )
    board_audit._delivery(report, ["placement", "calculation", "quote", "bom", "gerber"])
    assert report["quote_status"] == "MATCHED" and not report["missing_evidence"]
    assert report["evidence"][-1]["status"] == "STALE"
    assert report["evidence"][-1]["changed"] == ["input_sha256"]


@pytest.mark.parametrize("required", ["drc", ["drc", "drc"], [" "], [42]])
def test_invalid_required_evidence_rejected(required: Any) -> None:
    with pytest.raises(ValueError, match="required_evidence"):
        board_audit._delivery({}, required)
