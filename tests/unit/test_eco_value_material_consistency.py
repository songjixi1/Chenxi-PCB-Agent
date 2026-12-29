"""从桌面温湿度板派生离线反例，原归档只读。"""

from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.cli.brief import brief
from eda_agent.eco_engine.component_checks import check_components
from eda_agent.eco_engine.revision_workflow import (
    plan_eco_revision,
    render_native_eco_script,
    verify_eco_archive,
)
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.local_api import execute_local
from eda_agent.safe_executor import local_bindings, local_live_ops, local_skill, native_equivalence
from eda_agent.safe_executor.local_skill import get, put
from eda_agent.safe_executor.local_text_maps import build_llm_guidance
from eda_agent.safe_executor.local_write import exclusive
from tests.unit.test_write_verification import _prepare

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
MPN = "0603WAF1002T5E"
ORDER = "C25804"
NEW = dict(mpn="0603WAF4701T5E", supplier_part="C23162", manufacturer="UNI-ROYAL(厚声)")


def _archive(
    tmp_path: Path,
    sch: str = "4.7k",
    pcb: str = "4.7k",
    *,
    material: dict[str, str] | None = None,
    drift: bool = False,
) -> Path:
    path = tmp_path / "after.epro2"
    with ZipFile(SOURCE) as original, ZipFile(path, "w") as changed:
        for name in original.namelist():
            data = original.read(name)
            if name.endswith(".epru"):
                text = data.decode()
                if material is not None:
                    # R1 和 R2 共用器件库，仅让 R1 的图板实例改用独立的器件记录。
                    old, new = "af5b2db17d6ea620", "ee11223344556677"
                    start = text.rindex('{"type":"DOCHEAD"', 0, text.index(old))
                    end = text.index('{"type":"DOCHEAD"', start + 1)
                    device = text[start:end].replace(old, new).replace(MPN, material.get("mpn", ""))
                    device = device.replace(ORDER, material.get("supplier_part", "")).replace(
                        "10kΩ", "4.7kΩ"
                    )
                    text = text[:end] + device + text[end:]
                lines = []
                for line in text.splitlines(keepends=True):
                    if "477d324bea6124fd" in line or "abd7c3601f67953c" in line:
                        if material is not None:
                            line = line.replace(old, new)
                            if '"partId"' not in line:
                                line = line.replace(MPN, material.get("mpn", ""))
                        line = line.replace('"value":"10k"', f'"value":"{sch}"')
                        line = line.replace('"Value":"10k"', f'"Value":"{pcb}"')
                    if drift and "6d1a99d367b6ad1f" in line:
                        line = line.replace('"value":"10k"', '"value":"11k"')
                    lines.append(line)
                data = "".join(lines).encode()
            changed.writestr(name, data)
    return path


def _plan(after: str = "4.7k", **kwargs: str) -> dict[str, Any]:
    return plan_eco_revision(
        SOURCE, dict(value_edits=[dict(designator="R1", after=after, **kwargs)])
    )


@pytest.mark.parametrize(
    "fault", ["无", "不同步", "错值", "漂移", "原生图板", "图纸", "DRC", "走线", "超时"]
)
def test_eco_write_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    target = tmp_path / "board/board.eprj3"
    monkeypatch.setattr(local_bindings, "resolve_source", lambda *_: target)
    monkeypatch.setattr(
        native_equivalence, "after_reopen", lambda _: dict(passed=fault != "原生图板")
    )
    monkeypatch.setattr(
        local_skill,
        "_verify_drawings",
        lambda out, _: out.update(reopened_drawings=dict(verified=fault != "图纸")),
    )

    def simulate(home: Path, run: Path, *args: Any, **kwargs: Any) -> dict[str, Any]:
        _, _, _, result = _prepare(home, monkeypatch, run=run, action="eco")
        if fault == "超时":
            raise TimeoutError("模拟保存超时")
        intent = run / "native-write.json"
        put(intent, dict(get(intent), drc_required=kwargs["include_reopen_drc"]))
        if fault == "DRC":
            live = run / "reopened/live.json"
            put(live, dict(get(live), drc_details=None))
        if fault == "走线":
            monkeypatch.setattr(
                "eda_agent.safe_executor.write_verification.compare_routes",
                lambda *_: dict(passed=False),
            )
        value = "22k" if fault == "错值" else "4.7k"
        archive = _archive(
            home, value, "10k" if fault == "不同步" else value, drift=fault == "漂移"
        )
        receipt = dict(result["live_execution"], reopened_archive=str(archive))
        put(run / "pending-verification.json", receipt)
        return receipt

    monkeypatch.setattr(local_live_ops, "execute_script_with_backup_and_reopen", simulate)
    result = execute_local(
        tmp_path,
        "eco",
        dict(
            archive=str(SOURCE),
            execute=True,
            sync_pcb=fault != "不同步",
            value_edits=[dict(designator="R1", after="4.7k")],
        ),
        None,
    )
    run = tmp_path / "runs" / result["run"]
    locks = list((tmp_path / "locks").glob("*.json"))
    if fault != "无":
        assert result["reconcile"] and result["status"] == "RECONCILE_REQUIRED", result.get("error")
        assert len(locks) == 1 and not (run / "verified.json").exists()
        return
    assert not locks and not result.get("reconcile")
    assert get(run / "verified.json") == result["live_execution"]
    assert result["live_execution"]["status"] == "VERIFIED_PENDING_MATERIAL"
    assert result["live_execution"]["business_verified"] is False
    assert brief("eco", result, run / "result.json")["status"] == "VERIFIED_PENDING_MATERIAL"
    proof = result["reopened_verification"]
    assert proof["passed"] is False and proof["verdict"] == "ECO_VERIFIED_PENDING_MATERIAL"
    assert proof["material_confirmation_required"] is True and proof["material_confirmed"] is False
    assert "物料" in build_llm_guidance("eco", result)["summary"]
    with exclusive(tmp_path, target, tmp_path / "next"):
        assert list((tmp_path / "locks").glob("*.json"))


def test_old_material_cannot_pass(tmp_path: Path) -> None:
    plan = _plan()
    path = _archive(tmp_path)
    part = next(p for p in parse_layout_board(path)["components"] if p["des"] == "R1")
    assert part["val"] == "4.7k" and part["mpn"] == MPN
    assert part["part_identity"]["Supplier Part"] == [ORDER]
    result = verify_eco_archive(plan, path)
    assert not result["passed"], (result["verdict"], result.get("material_warnings"))
    assert result["verdict"] == "ECO_VERIFIED_PENDING_MATERIAL"
    assert plan["validated"] and render_native_eco_script(plan)
    for report in (plan, result):
        assert report["material_confirmation_required"] and not report["material_confirmed"]
        (warning,) = report["material_warnings"]
        assert warning["designator"] == "R1" and warning["before"] == "10k"
        assert warning["after"] == "4.7k" and "物料尚待确认" in warning["reason"]
        assert MPN in str(warning) and ORDER in str(warning)
    assert result["electrical_passed"] and result["schematic_pcb_consistent"]
    assert result["untouched_passed"] and not result["component_diffs"]


@pytest.mark.parametrize("value", ["10kΩ", "10K", "10000Ω"])
def test_equivalent_labels(tmp_path: Path, value: str) -> None:
    plan = _plan(value, before="10000Ω")
    result = verify_eco_archive(plan, _archive(tmp_path, value, "10K"))
    assert plan["validated"] and result["passed"] and result["material_confirmed"]
    assert not result["material_warnings"]


def test_explicit_replacement(tmp_path: Path) -> None:
    plan = _plan(**NEW)
    path = _archive(tmp_path, "4k7", "4.7kΩ", material=NEW)
    script = render_native_eco_script(plan)
    assert NEW["mpn"] in script and NEW["supplier_part"] in script
    checks = check_components(plan, parse_layout_board(path))
    assert checks["schematic_pcb_consistent"] and checks["material_confirmed"]
    assert not checks["component_diffs"]
    result = verify_eco_archive(plan, path)
    assert result["verdict"] == "ECO_VERIFIED" and result["passed"]
    assert result["material_confirmed"] and not result["component_diffs"]
    assert not verify_eco_archive(_plan(**dict(NEW, supplier_part="C999")), path)["passed"]


@pytest.mark.parametrize("material", [{}, dict(NEW, supplier_part=ORDER), dict(NEW, mpn=MPN)])
def test_missing_or_stale_identifier(tmp_path: Path, material: dict[str, str]) -> None:
    result = verify_eco_archive(_plan(**NEW), _archive(tmp_path, material=material))
    assert not result["passed"] and result["material_confirmation_required"]
    assert result["material_warnings"] and not result["component_diffs"]


@pytest.mark.parametrize(("sch", "pcb"), [("10k", "4.7k"), ("4.7k", "10k")])
def test_partial_change(tmp_path: Path, sch: str, pcb: str) -> None:
    result = verify_eco_archive(_plan(), _archive(tmp_path, sch, pcb))
    assert not result["passed"] and result["verdict"] == "GRAPH_BOARD_MISMATCH"
    assert not result["schematic_pcb_consistent"]
    assert result["graph_board"]["diffs"][0]["designator"] == "R1"


def test_untouched_schematic_value(tmp_path: Path) -> None:
    result = verify_eco_archive(_plan(), _archive(tmp_path, drift=True))
    assert not result["untouched_passed"] and not result["passed"]
    assert result["component_diffs"][0]["designator"] == "R2"


def test_same_wrong_value_on_both_sides(tmp_path: Path) -> None:
    result = verify_eco_archive(_plan(), _archive(tmp_path, "22k", "22k"))
    assert result["schematic_pcb_consistent"] and not result["electrical_passed"]
    assert not result["passed"] and result["verdict"] == "ECO_VALUE_MISMATCH"


def test_capacitance_units() -> None:
    plan = plan_eco_revision(SOURCE, dict(value_edits=[dict(designator="C1", after="0.1uF")]))
    result = verify_eco_archive(plan, SOURCE)
    assert result["passed"] and result["value_edits"][0]["equivalent"]
    assert not result["material_confirmation_required"]


def test_offline_eco_receipt_keeps_material_warning(tmp_path: Path) -> None:
    plan = execute_local(
        tmp_path,
        "eco",
        dict(archive=str(SOURCE), execute=False, value_edits=[dict(designator="R1", value="4k7")]),
        None,
    )
    assert plan["validated"] and plan["material_confirmation_required"]
    result = execute_local(
        tmp_path,
        "eco",
        dict(plan_run=plan["run"], verify_after_archive=str(_archive(tmp_path)), execute=False),
        None,
    )
    summary = brief("eco", result, tmp_path / "check.json")
    assert not summary["passed"] and summary["material_warnings"][0]["designator"] == "R1"
    assert summary["electrical_passed"] and summary["schematic_pcb_consistent"]


def test_no_identifiers_on_either_side(tmp_path: Path) -> None:
    before = _archive(tmp_path, "10k", "10k", material={}).rename(tmp_path / "before.epro2")
    plan = plan_eco_revision(before, dict(value_edits=[dict(designator="R1", after="4k7")]))
    result = verify_eco_archive(plan, _archive(tmp_path, material={}))
    (warning,) = result["material_warnings"]
    assert not result["passed"] and "缺少" in warning["reason"]
    assert "Manufacturer Part" not in warning["actual_material"]
    assert "Supplier Part" not in warning["actual_material"]


def test_blank_material_fields_do_not_clear_properties_or_block_draft() -> None:
    plan = _plan(mpn="", supplier_part=" ", manufacturer="")
    assert plan["validated"] and plan["material_confirmation_required"]
    assert not set(NEW).intersection(plan["value_edits"][0])
