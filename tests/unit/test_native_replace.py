"""在桌面温湿度示例上离线核验 ECO 显式原生换料，不启动 EDA。"""

import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.eco_engine.replacement import verify_replacement
from eda_agent.eco_engine.revision_workflow import plan_eco_revision, render_native_eco_script
from eda_agent.historical_assets.project_parser import parse_layout_board
from tests.unit.test_eco_value_material_consistency import NEW, _archive

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"


def _edit(**changes: object) -> dict[str, Any]:
    return {
        "designator": "R1",
        "before": "10k",
        "after": "4.7kΩ",
        "mpn": "0603WAF4701T5E",
        "supplier_part": "C23162",
        "replace_device": True,
        **changes,
    }


def _plan(*edits: dict[str, Any], **options: object) -> dict[str, Any]:
    return plan_eco_revision(SOURCE, {"value_edits": list(edits), "sync_pcb": True, **options})


def _blocked(plan: dict[str, Any]) -> None:
    assert plan["validated"] is False and plan["blockers"]
    with pytest.raises(ValueError):
        render_native_eco_script(plan, sync_pcb=True)


def test_explicit_replacement_compiles_only_for_synchronized_eco() -> None:
    plan = _plan(_edit())
    assert plan["validated"], plan["blockers"]
    assert plan["value_edits"][0]["replace_device"] is True
    js = render_native_eco_script(plan, sync_pcb=True)
    assert "sch_SourcePrimitiveComponent.replace(" in js
    payload = json.loads(js.splitlines()[0].removeprefix("const args = ").removesuffix(";"))
    assert payload["syncPcb"] is True
    assert payload["footprintSource"] == plan["replacement"]["footprint_source"]
    assert payload["footprintSource"].startswith("50b4943912284dab97752312e589e9e2|")
    assert len(payload["valueEdits"]) == 1
    edit = payload["valueEdits"][0]
    assert edit["replace_device"] is True
    assert edit["designator"] == "R1" and edit["after"] == "4.7kΩ"
    assert edit["mpn"] == "0603WAF4701T5E" and edit["supplier_part"] == "C23162"
    with pytest.raises(ValueError):
        render_native_eco_script(plan, sync_pcb=False)


@pytest.mark.parametrize("key", ["mpn", "supplier_part"])
def test_replacement_requires_both_identifiers(key: str) -> None:
    edit = _edit()
    del edit[key]
    _blocked(_plan(edit))


@pytest.mark.parametrize("value", ["true", "false", 1, 0])
def test_replacement_switch_must_be_a_boolean(value: object) -> None:
    _blocked(_plan(_edit(replace_device=value)))


def test_replacement_rejects_equivalent_value() -> None:
    _blocked(_plan(_edit(after="10000Ω")))
    _blocked(_plan(_edit(), sync_pcb=False))


def test_replacement_rejects_non_passive_part() -> None:
    _blocked(_plan(_edit(designator="J1", before="HOST_I2C")))


def test_replacement_cannot_share_an_eco_with_other_edits() -> None:
    _blocked(_plan(_edit(), dict(designator="R2", before="10k", after="2k")))
    _blocked(_plan(_edit(), remove_components=["R2"]))


def test_plain_value_edit_is_not_implicitly_a_replacement() -> None:
    edit = _edit()
    del edit["replace_device"]
    plan = _plan(edit)
    assert plan["validated"]
    assert not plan["value_edits"][0].get("replace_device")
    assert "sch_SourcePrimitiveComponent.replace(" not in render_native_eco_script(plan)


def test_old_device_with_new_value_labels_is_not_a_replacement(tmp_path: Path) -> None:
    guard = _plan(_edit())["replacement"]
    source = _archive(tmp_path, sch="4.7kΩ", pcb="4.7kΩ")
    proof = verify_replacement(source, parse_layout_board(source), _edit(), guard)
    assert proof["actual"]["device_uuid"] == guard["device_before"]
    assert proof["actual"]["supplier_part"] == "C25804"
    assert not proof["passed"]


def test_new_device_still_requires_identical_pads(tmp_path: Path) -> None:
    guard = _plan(_edit())["replacement"]
    source = _archive(tmp_path, sch="4.7kΩ", pcb="4.7kΩ", material=NEW)
    board = parse_layout_board(source)
    proof = verify_replacement(source, board, _edit(), guard)
    assert proof["passed"], proof
    resistor = next(c for c in board["components"] if c["des"] == "R1")
    resistor["pads"][0]["x"] += 1
    assert not verify_replacement(source, board, _edit(), guard)["passed"]


def test_device_without_schematic_value_is_not_verified(tmp_path: Path) -> None:
    guard = _plan(_edit())["replacement"]
    source = _archive(tmp_path, sch="", pcb="4.7kΩ", material=NEW)
    proof = verify_replacement(source, parse_layout_board(source), _edit(), guard)
    assert not proof["actual"]["schematic_values"]
    assert not proof["passed"]


def test_identical_pads_from_another_footprint_library_are_rejected(tmp_path: Path) -> None:
    guard = _plan(_edit())["replacement"]
    source = _archive(tmp_path, sch="4.7kΩ", pcb="4.7kΩ", material=NEW)
    assert verify_replacement(source, parse_layout_board(source), _edit(), guard)["passed"]
    # 只替换封装 META.source 中的库标识，保留封装 UUID、焊盘几何与采购明细。
    changed = tmp_path / "other-library.epro2"
    old = guard["footprint_source"].encode()
    new = old.split(b"|")[0] + b"|" + b"b2" * 16
    with ZipFile(source) as original, ZipFile(changed, "w") as target:
        for name in original.namelist():
            data = original.read(name)
            if name.endswith(".epru"):
                assert data.count(old) == 1
                data = data.replace(old, new)
            target.writestr(name, data)
    proof = verify_replacement(changed, parse_layout_board(changed), _edit(), guard)
    assert not proof["actual"]["issues"]
    assert not proof["passed"]
