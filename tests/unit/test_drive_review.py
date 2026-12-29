"""独立测量允许只给原生导出。未申请的项目不能侵入其它操作。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from eda_agent import board_audit, drive_review

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "examples/desktop-climate/before.epro2"
GOOD = dict(compatibility=dict(reference="R1", candidate="R2"))
MISMATCH = dict(paths=dict(source="R1.1", target="R2.2"))


def _run(where: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "eda_agent.cli.local",
            "drive-review",
            "--source",
            str(SAMPLE),
            *args,
        ],
        cwd=where,
        env=dict(
            os.environ,
            EDA_AGENT_HOME=str(where / "unbound"),
            PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(ROOT)]),
        ),
        capture_output=True,
        timeout=45,
    )


def test_native_archive_without_scan_home_or_receipt(tmp_path: Path) -> None:
    r = _run(tmp_path, "--json", json.dumps(GOOD), "--brief")
    assert r.returncode == 0 and json.loads(r.stdout)["status"] == "CHECKED"
    assert not list(tmp_path.iterdir())


def test_unknown_does_not_discard_measured_results(tmp_path: Path) -> None:
    config = {**GOOD, "parameters": {"supply_v": 3.2}}
    result = drive_review.review(SAMPLE, config, tmp_path)
    brief = drive_review.compact(result)
    assert brief["status"] == "REVIEW" and brief["ok"] is False
    assert brief["sections"]["compatibility"]["status"] == "CHECKED"
    assert brief["sections"]["parameters"]["issue_counts"]["MISSING_INPUT"]
    assert "paths" not in brief["sections"]


def test_mixed_evidence_and_missing_candidate(tmp_path: Path) -> None:
    request = {
        **MISMATCH,
        "compatibility": dict(reference="R1", candidate="Q1", candidate_archive="missing.epro2"),
    }
    result = drive_review.review(SAMPLE, request, tmp_path)
    brief = drive_review.compact(result)
    assert brief["sections"]["compatibility"]["status"] == "UNAVAILABLE"
    assert brief["sections"]["paths"]["issue_counts"] == dict(NET_MISMATCH=1)


def test_relative_candidate_and_report_exclusivity(tmp_path: Path) -> None:
    case = tmp_path / "候选"
    case.mkdir()
    shutil.copyfile(SAMPLE, case / "copy.epro2")
    request = dict(
        compatibility=dict(reference="R1", candidate="R2", candidate_archive="copy.epro2")
    )
    request_file = case / "input.json"
    request_file.write_text(json.dumps(request), encoding="utf-8-sig")
    output = tmp_path / "evidence.json"
    args = ("--input-file", str(request_file), "--output-file", str(output), "--brief")
    r = _run(tmp_path, *args)
    assert r.returncode == 0, r.stderr
    report = output.read_bytes()
    assert (
        json.loads(report)["sections"]["compatibility"]["details"]["candidate"]["designator"]
        == "R2"
    )
    assert _run(tmp_path, *args).returncode == 2
    assert output.read_bytes() == report


def test_diagnostic_result_is_not_a_write_gate(tmp_path: Path) -> None:
    response = _run(tmp_path, "--json", json.dumps(MISMATCH))
    assert response.returncode == 0
    data = json.loads(response.stdout)
    assert data["status"] == "REVIEW" and not data["ok"]
    explicit = board_audit.audit(SAMPLE, {"drive": MISMATCH}, tmp_path)
    assert explicit["status"] == "REVIEW"
    assert (
        board_audit.compact(explicit)["drive"]["sections"]["paths"]["issue_counts"]["NET_MISMATCH"]
        == 1
    )


@pytest.mark.parametrize("flag", ["--execute", "--switch-project", "--switch-library", "--install"])
def test_diagnostics_have_no_write_flags(tmp_path: Path, flag: str) -> None:
    assert _run(tmp_path, flag, "--json", json.dumps(GOOD)).returncode == 2
    assert not list(tmp_path.iterdir())


def test_inapplicable_and_empty_requests(tmp_path: Path) -> None:
    request: dict[str, Any]
    for request in (
        {},
        {"execute": True},
        {"compatibility": {}},
        {"compatibility": {"reference": "R1", "candidate": "missing"}},
    ):
        assert _run(tmp_path, "--json", json.dumps(request)).returncode == 2


def test_default_audit_does_not_call_drive_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("未请求专项核对")

    monkeypatch.setattr(drive_review, "review", forbidden)
    result = board_audit.audit(SAMPLE, {}, tmp_path)
    assert "drive" not in result and "drive" not in board_audit.compact(result)


def test_archive_changed_between_measures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ongoing.epro2"
    shutil.copyfile(SAMPLE, path)

    def mutate(*args: Any) -> dict[str, Any]:
        path.write_bytes(b"changed")
        return dict(ok=True, status="CHECKED")

    monkeypatch.setattr(drive_review, "_measure", mutate)
    with pytest.raises(ValueError, match="变化"):
        drive_review.review(path, GOOD, tmp_path)


def test_joint_review_only_reads_requested_host_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同次测量只解析一次主板，不跨请求沿用，也不能误用候选归档。"""
    from eda_agent.safe_executor import historical_source as hs

    candidate = tmp_path / "candidate.epro2"
    shutil.copyfile(SAMPLE, candidate)
    load = hs._archive_host
    reads: list[Path] = []

    def track(path: Path) -> hs.SchematicSnapshot:
        reads.append(path)
        return load(path)

    monkeypatch.setattr(hs, "_archive_host", track)
    request = {
        **MISMATCH,
        "compatibility": dict(reference="R1", candidate="R2", candidate_archive=candidate.name),
    }
    direct = drive_review.review(SAMPLE, request, tmp_path)
    assert reads == [SAMPLE, candidate]
    assert direct["sections"]["compatibility"]["status"] == "CHECKED"
    assert direct["sections"]["paths"]["status"] == "REVIEW"
    joint = board_audit.audit(SAMPLE, {"drive": request, "materials": {}}, tmp_path)
    assert joint["drive"] == direct
    assert reads.count(candidate) == 2
    # 两次请求各读一次，交付中的工作台几何再独立复核一次。
    assert reads == [SAMPLE, candidate, SAMPLE, SAMPLE, candidate]

    # 新请求不允许复用前一份文件的解析结果。
    candidate.write_bytes(b"broken")
    changed = drive_review.review(SAMPLE, request, tmp_path)
    assert changed["sections"]["compatibility"]["status"] == "UNAVAILABLE"
    assert changed["sections"]["paths"] == direct["sections"]["paths"]


def test_circuit_accepts_original_path_argument() -> None:
    from eda_agent.drive_parameters.circuit import Circuit

    direct = Circuit(SAMPLE)
    keyword = Circuit(path=SAMPLE)
    assert direct.parts and direct.parts == keyword.parts
    assert direct.identity == keyword.identity
