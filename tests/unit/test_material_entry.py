"""读档审查的 CLI 边界，以及 ECO 与历史布局采用的物料判定。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from contracts import ComponentEntity
from eda_agent.eco_planner.change_record import _bom_diff
from eda_agent.pcb_organizer.history_match import _material

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples/desktop-climate/before.epro2"


def _run(out: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = dict(
        os.environ,
        PYTHONUTF8="1",
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT))),
        EDA_AGENT_HOME=str(out.parent / "home"),
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "eda_agent.cli.local",
            "material-audit",
            "--source",
            str(EXAMPLE),
            "--brief",
            "--output-file",
            str(out),
            *args,
        ],
        cwd=out.parent,
        env=env,
        capture_output=True,
        timeout=30,
    )


@pytest.mark.parametrize("delimiter", [",", "\t"])
def test_audit_brief_resolves_csv_relative_to_request(tmp_path: Path, delimiter: str) -> None:
    folder = tmp_path / "审核 资料"
    folder.mkdir()
    bom = folder / "采购.csv"
    bom.write_text(
        "位号,立创编号,数量\nC1,C14663,1\nC2,C14445,1\nJ1,C2691448,1\nR1 R2,C25804,2\nU1,C2909890,1\n".replace(
            ",", delimiter
        ),
        encoding="utf-8-sig",
    )
    req = folder / "配置.json"
    req.write_text(json.dumps({"bom": bom.name}, ensure_ascii=False), encoding="utf-8-sig")
    out = tmp_path / "报告.json"
    run = _run(out, "--input-file", str(req.relative_to(tmp_path)))
    assert run.returncode == 0, run.stderr.decode()
    brief, full = json.loads(run.stdout), json.loads(out.read_bytes())
    assert brief["status"] == full["status"] == "CHECKED"
    assert brief["counts"] == full["counts"]
    assert brief["comparison_counts"] == {"bom": 0}
    assert "parts" not in brief and full["parts"]["R1"]["supplier_part"] == "C25804"
    assert full["sources"]["bom"]["sha256"] == hashlib.sha256(bom.read_bytes()).hexdigest()
    assert not (tmp_path / "home").exists()


def test_audit_review_retains_complete_evidence(tmp_path: Path) -> None:
    out = tmp_path / "review.json"
    config = {"expected": [{"designator": "R1", "value": "4K7"}]}
    run = _run(out, "--json", json.dumps(config))
    assert run.returncode == 1, run.stderr.decode()
    brief, full = json.loads(run.stdout), json.loads(out.read_bytes())
    assert brief["status"] == full["status"] == "REVIEW"
    assert brief["issue_counts"] == {"REFERENCE_MISMATCH": 1}
    assert full["comparison"]["expected"][0]["actual"] == "10k"


@pytest.mark.parametrize(
    "args",
    [
        ("--execute",),
        ("--switch-project",),
        ("--switch-library",),
        ("--json", '{"execute":true}'),
        ("--json", '{"bom":"missing.csv"}'),
    ],
)
def test_audit_rejects_invalid_requests_without_creating_receipt(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    out = tmp_path / "rejected.json"
    run = _run(out, *args)
    assert run.returncode == 2 and run.stderr and not run.stdout
    assert not out.exists() and not (tmp_path / "home").exists()


def test_audit_does_not_replace_existing_report(tmp_path: Path) -> None:
    out = tmp_path / "previous.json"
    original = b'{"previous":true}\n'
    out.write_bytes(original)
    run = _run(out)
    assert run.returncode == 2 and not run.stdout
    assert out.read_bytes() == original


def _resistor(code: str, value: str = "4K7") -> ComponentEntity:
    return ComponentEntity(
        unique_id="r1",
        designator="R1",
        value=value,
        footprint_uuid="fp",
        attributes={"Manufacturer Part": "model", "Supplier": "LCSC", "Supplier Part": code},
    )


def test_bom_diff_tracks_supplier_part_only_change() -> None:
    result = _bom_diff({"r1": _resistor("C123")}, {"r1": _resistor("C456")})
    assert not result["added"] and not result["removed"] and result["quantity_delta"] == 0
    (change,) = result["changed"]
    assert change["before"]["supplier_part"] == "C123"
    assert change["after"]["supplier_part"] == "C456"
    assert {g["supplier_part"]: g["quantity_delta"] for g in result["materials"]} == {
        "C123": -1,
        "C456": 1,
    }


def test_bom_diff_does_not_count_equivalent_notation_as_a_change() -> None:
    result = _bom_diff({"r1": _resistor("C123")}, {"r1": _resistor("C123", "4.7kΩ")})
    assert not result["changed"] and not result["materials"]


@pytest.mark.parametrize(
    ("value", "target", "mpn", "matches"),
    [
        ("4K7", "4.7kΩ", "model", True),
        ("100nF", "0.1µF", "model", True),
        ("4K7", "4.7kΩ", "other", False),
        ("1MΩ", "1mΩ", "model", False),
        ("1µF", "1µH", "model", False),
        ("10k ±1%", "10k ±5%", "model", False),
    ],
)
def test_history_material_checks_value_and_model(
    value: str, target: str, mpn: str, matches: bool
) -> None:
    assert _material({"value": value, "mpn": "model"}, {"val": target, "mpn": mpn}) is matches
