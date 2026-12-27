"""历史工况筛查只用合成记录，避免将历史供电、型号与额定上限混用。"""

from __future__ import annotations

import pytest

from eda_agent.safe_executor.reuse_conditions import evaluate_conditions


@pytest.mark.parametrize("invalid", [True, False, -1, 0, None, "12V", float("nan"), float("inf")])
def test_invalid_target_cannot_establish_compatibility(invalid: object) -> None:
    status, _, gaps = evaluate_conditions(
        "", ["5V"], {"voltage_max_v": invalid}, has_topology_proof=True
    )
    assert status == "INSUFFICIENT_EVIDENCE"
    assert any("有限正数" in gap for gap in gaps)


@pytest.mark.parametrize("target", [{"unknown": 2}, {"require_recalculation": False}])
def test_no_comparable_condition_is_not_a_match(target: dict[str, object]) -> None:
    status, _, gaps = evaluate_conditions("", ["1A"], target, has_topology_proof=True)
    assert status == "INSUFFICIENT_EVIDENCE"
    assert gaps


@pytest.mark.parametrize(
    "records",
    [
        [],
        ["DRV_5V", "VCC_3V3", "CH5V", "网名 5V"],
        ["12V 电源，负载能力待核对"],
        ["输入 5V，输出 24V"],
        ["输入 5V", "输出 24V"],
        ["5V / 24V"],
        ["24V", "5V"],
        ["3.3-5V", "-5V", "0V", "1e-3V", "≥5V"],
    ],
)
def test_ambiguous_or_unrelated_voltages_are_not_limits(records: list[str]) -> None:
    status, reasons, gaps = evaluate_conditions(
        "DRV_5V 5V 3V3 GND", records, {"voltage_max_v": 18}, has_topology_proof=True
    )
    assert status == "INSUFFICIENT_EVIDENCE"
    assert not reasons
    assert any("18 V" in gap for gap in gaps)


def test_multiple_currents_do_not_define_a_peak() -> None:
    status, reasons, gaps = evaluate_conditions(
        "", ["0.5A", "3A"], {"current_peak_a": 2}, has_topology_proof=True
    )
    assert status == "INSUFFICIENT_EVIDENCE"
    assert not reasons
    assert any("多个" in gap for gap in gaps)


def test_model_prefix_is_not_a_maximum_current() -> None:
    status, reasons, gaps = evaluate_conditions(
        "", ["MAX123A"], {"current_peak_a": 150}, has_topology_proof=True
    )
    assert status == "INSUFFICIENT_EVIDENCE"
    assert not reasons
    assert gaps


@pytest.mark.parametrize("topology", [True, False])
@pytest.mark.parametrize("records", [["5V", "1A"], ["5 V 1 A"], ["max 5V / 峰值电流：1A"]])
def test_known_conflicts_take_priority(records: list[str], topology: bool) -> None:
    status, reasons, _ = evaluate_conditions(
        "高压 36V 10A",
        records,
        {"voltage_max_v": 12.6, "current_peak_a": 1.5},
        has_topology_proof=topology,
    )
    assert status == "INCOMPATIBLE"
    assert len([s for s in reasons if "超出" in s]) == 2


def test_invalid_current_does_not_hide_voltage_conflict() -> None:
    status, reasons, gaps = evaluate_conditions(
        "", ["电压上限 5v"], {"voltage_max_v": 6, "current_peak_a": True}, has_topology_proof=True
    )
    assert status == "INCOMPATIBLE"
    assert any("5 V" in reason for reason in reasons)
    assert any("电流" in gap for gap in gaps)


@pytest.mark.parametrize(
    ("topology", "recalculate", "expected"),
    [
        (True, False, "INSUFFICIENT_EVIDENCE"),
        (True, True, "PARTIAL_ADJUST"),
        (False, False, "REFERENCE_ONLY"),
    ],
)
def test_text_does_not_prove_ratings(topology: bool, recalculate: bool, expected: str) -> None:
    status, reasons, gaps = evaluate_conditions(
        "",
        ["12V 2A", "12.0v"],
        {"voltage_max_v": 12, "current_peak_a": 1.5, "require_recalculation": recalculate},
        has_topology_proof=topology,
    )
    assert status == expected
    if topology:
        assert any("原厂手册" in gap for gap in gaps)
    else:
        assert any("逐脚拓扑" in reason for reason in reasons)


def test_no_target_preserves_search_grades() -> None:
    assert evaluate_conditions("", [], None, has_topology_proof=True)[0] == "PARTIAL_ADJUST"
    assert evaluate_conditions("", [], {}, has_topology_proof=False)[0] == "REFERENCE_ONLY"
