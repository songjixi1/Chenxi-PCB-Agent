"""换料证据仅留在复用记录。原生品名的停产标记提示继续找料，不替模型裁决。"""

from pathlib import Path

import pytest

from eda_agent.cli.brief import brief
from eda_agent.local_api import execute_local
from eda_agent.safe_executor.catalog_notes import checked_proposals, material_warnings
from eda_agent.safe_executor.local_skill import get
from tests.unit.test_history_shortcuts import _reuse_request


def test_native_evidence_in_saved_proposals_is_optional() -> None:
    parts = [dict(source_designator="C1", value="100nF", package="0805")]
    basic = dict(mpn="CAP-0805", supplier_part="C123", value="100nF", package="0805")
    extra = dict(
        basic,
        part_name="100nF ±10% 50V",
        manufacturer="测试厂商",
        evidence="嘉立创 CLI 查 C123，核对厂商规格书第 2 页",
        note="同值同封装，耐压满足",
    )
    for spec in (basic, extra):
        assert checked_proposals(parts, {"C1": spec}) == {"C1": spec}
    with pytest.raises(ValueError, match="字段无效"):
        checked_proposals(parts, {"C1": dict(extra, evidence=["未核对的条目"])})


def test_reuse_keeps_eol_warning_and_evidence_without_blocking(tmp_path: Path) -> None:
    home, source = tmp_path / "home", tmp_path / "history.epro2"
    request = _reuse_request(source)
    original = source.read_bytes()
    replacement = dict(
        part_name="停产 10nF ±5% 50V",
        manufacturer="测试厂商",
        mpn="CAP-0402-50V",
        supplier_part="C123",
        evidence="嘉立创 CLI 查 C123",
        note="指定使用旧库存",
    )
    request["material_bindings"] = {
        "C1": dict(supplier_part="C456", note="原料停产，已更换"),
        "C2": replacement,
        "C99": dict(part_name="停产 未采用的候选项"),
    }
    result = execute_local(home, "reuse", request, None)
    assert result["ok"] and source.read_bytes() == original
    saved = get(home / "runs" / result["run"] / "library-reuse-plan.json")
    summary = brief("reuse", result, home / "reply.json")
    for view in (result, saved, summary):
        trace = view["applied_materials"]["C2"]
        assert trace["previous"]["supplier_part"] == "C90001"
        assert all(trace[key] == value for key, value in replacement.items())
        (warning,) = view["material_warnings"]
        assert warning["source_designator"] == "C2" and warning["targets"] == ["A_C2", "B_C2"]
        assert "停产" in warning["warning"] and "CLI" in warning["warning"]
        for key in ("manufacturer", "mpn", "supplier_part", "part_name"):
            assert warning[key] == replacement[key]
    revision = dict(reuse_run=result["run"], material_bindings={"C2": dict(supplier_part="C789")})
    clean = execute_local(home, "reuse", revision, None)
    assert clean["ok"] and "material_warnings" not in clean
    assert clean["applied_materials"]["C1_1"]["supplier_part"] == "C456"
    new_part = clean["applied_materials"]["C2"]
    assert new_part["supplier_part"] == "C789" and not new_part["mpn"]
    assert not new_part.keys() & {"part_name", "manufacturer", "evidence", "note"}


@pytest.mark.parametrize(
    "name",
    [
        "停产 200mΩ ±1% 1W",
        "EOL",
        "[eol] 停产",
        "end-of-life",
        "Resistor (OBSOLETE)",
        "Discontinued",
    ],
)
def test_native_lifecycle_marker_reports_once(name: str) -> None:
    (warning,) = material_warnings({"U11": {"LCSC Part Name": name}})
    assert warning["part_name"] == name and warning["source_designator"] == "U11"


@pytest.mark.parametrize(
    "name",
    ["", "未停产", "非停产", "NEOL-123", "EOL2", "not discontinued", "Non-EOL", None, ["停产"]],
)
def test_no_lifecycle_conclusions_from_other_fields(name: object) -> None:
    item = dict(part_name=name, note="原料停产", evidence="EOL", manufacturer="EOL", mpn="EOL")
    assert not material_warnings({"C1": item})
