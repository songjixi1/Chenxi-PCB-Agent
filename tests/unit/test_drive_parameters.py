"""低侧差分采样的纯离线回归。仿真节点标识独立于任何工程位号。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from eda_agent import drive_parameters
from eda_agent.drive_parameters import audit_parameters
from eda_agent.drive_parameters.circuit import Circuit
from eda_agent.eda_adapter.records import Atom, Document

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
CHANNEL = dict(amp="OP:X", buffer="OP:Y", shunt="Rsh.2")
WINDOW = dict(CHANNEL, adc="CPU.9", window=["CMP:1", "CMP:2"])
CORNERS = dict(
    supply_v=[3.116, 3.284], amp_offset_v=0.0008, comparator_offset_v=0.003, open_loop_gain=100000
)
BASE = dict(basis="静态计算夹具，非实测", supply_v=3.2, channels=[CHANNEL])


def _symbol(ref: str, labels: list[str]) -> Document:
    head = Atom(1, "DOCHEAD", "head", {}, {})
    attrs = tuple(
        Atom(i, "ATTR", f"{key}{i}", {}, dict(parentId=str(i), key=key, value=value))
        for i, label in enumerate(labels, 1)
        for key, value in (("Pin Number", str(i)), ("Pin Name", label))
    )
    return Document(head, ref, "SYMBOL", "1", attrs)


@pytest.fixture
def circuit(monkeypatch: pytest.MonkeyPatch) -> Circuit:
    c = Circuit.__new__(Circuit)
    c.identity = dict(archive_sha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest())
    c.parts = {}
    c.devices = {}
    c.nets = {}
    c.symbols = {
        "OP": _symbol("OP", ["+INX", "-INX", "OUTX", "+INY", "-INY", "OUTY", "V+", "V-"]),
        "CMP": _symbol("CMP", ["IN1+", "IN1-", "OUT1", "IN2+", "IN2-", "OUT2", "V+", "GND"]),
    }
    c.pins = {}
    c.by_net = defaultdict(set)

    def part(ref: str, nets: str, value: str = "", tolerance: str = "±0.1%") -> None:
        c.parts[ref] = dict(
            assembly="fitted", issues=[], mpn="model", device_uuid=ref, pcb_value=value
        )
        c.devices[ref] = dict(Symbol=ref, Tolerance=tolerance)
        c.nets[ref] = {str(num): net for num, net in enumerate(nets.split(), 1)}
        for num, net in c.nets[ref].items():
            pin = f"{ref}.{num}"
            c.pins[pin] = dict(net=net, conflict=False)
            c.by_net[net].add(pin)

    part("OP", "P M O D REF REF V G")
    part("CMP", "HI ADC FAULT ADC LO FAULT V G")
    part("CPU", "n1 n2 n3 n4 n5 n6 n7 n8 ADC")
    part("Rsh", "RET HOT", "7.5mΩ", "±1%")
    part("Rp", "P HOT", "1.5kΩ")
    part("Rn", "M RET", "1.5kΩ")
    part("Rf", "M O", "20kΩ")
    part("Rr", "P REF", "20kΩ")
    part("Rt", "V D", "20kΩ")
    part("Rb", "D G", "20kΩ")
    part("Ra", "V HI", "1kΩ")
    part("Rx", "HI Z", "432Ω")
    part("Ry", "LO Z", "432Ω")
    part("Rd", "G LO", "1kΩ")
    part("Rout", "O ADC", "22Ω")
    monkeypatch.setattr(drive_parameters, "Circuit", lambda path: c)
    return c


def test_minimal_does_not_claim_window_or_tolerances(circuit: Circuit) -> None:
    result = audit_parameters(SOURCE, BASE)
    assert result["ok"] and result["status"] == "CHECKED"
    (ch,) = result["details"]
    assert ch["nominal"] == pytest.approx(
        dict(mid_v=1.6, bias_v=1.6, gain=20 / 1.5, slope_v_per_a=0.1)
    )
    assert "corners" not in ch and ch["endpoints"]["OP.1"] == "P"
    assert ch["resistors"]["shunt"]["ohm"] == 0.0075
    circuit.parts["Rf"]["pcb_value"] = "10kΩ"
    moved = audit_parameters(SOURCE, BASE)["details"][0]["nominal"]
    assert moved["gain"] == pytest.approx((1 + 10 / 1.5) * 20 / 21.5)
    assert moved["bias_v"] == pytest.approx((1 + 10 / 1.5) * 1.5 / 21.5 * 1.6)


def test_per_supply_endpoints_reproduce_static_reference(circuit: Circuit) -> None:
    cfg = dict(BASE, channels=[WINDOW], peak_a=4, corners=CORNERS)
    report = audit_parameters(SOURCE, cfg)
    assert report["ok"], report["issues"]
    (ch,) = report["details"]
    n = ch["nominal"]
    assert n["input_min_v"] == pytest.approx((1.6 * 1.5 - 0.03 * 20) / 21.5)
    assert n["output_max_v"] == pytest.approx(2)
    assert n["high_trip_a"] == pytest.approx(4.826816, abs=1e-6)
    assert n["low_trip_a"] == pytest.approx(-n["high_trip_a"])
    assert [c["combinations"] for c in ch["corners"]] == [16384] * 3
    assert ch["ranges"]["high_trip_a"] == pytest.approx([4.410601, 5.263025], abs=1e-6)
    assert ch["ranges"]["low_trip_a"] == pytest.approx([-5.240709, -4.421878], abs=1e-6)
    assert ch["ranges"]["low_margin_v"][0] == pytest.approx(0.042530289)
    assert ch["corners"][1]["ranges"]["bias_v"] == pytest.approx([1.579979, 1.619613], abs=1e-6)
    assert ch["ranges"]["slope_v_per_a"] == pytest.approx([0.098788064, 0.101187672])
    json.dumps(report, allow_nan=False)


def test_independent_checks_and_explicit_limits(circuit: Circuit) -> None:
    cfg = dict(BASE, channels=[dict(WINDOW, adc="CPU.8"), WINDOW], corners=CORNERS)
    out = audit_parameters(SOURCE, cfg)
    assert [c["status"] for c in out["details"]] == ["REVIEW", "CHECKED"]
    assert out["issues"][0]["issue"] == "CONNECTION_MISMATCH"
    limited = audit_parameters(SOURCE, dict(BASE, limits={"slope_v_per_a": [0.149, 0.151]}))
    assert limited["issues"][0]["issue"] == "LIMIT_EXCEEDED"
    exact = audit_parameters(SOURCE, dict(BASE, limits={"bias_v": [1.6, 1.6]}))
    assert exact["ok"]
    stress = audit_parameters(SOURCE, dict(BASE, corners=CORNERS, limits={"bias_v": [1.59, 1.61]}))
    assert stress["issues"][0]["issue"] == "LIMIT_EXCEEDED"


@pytest.mark.parametrize(
    ("change", "issue"),
    [
        ({"shunt": "Rsh.1"}, "CONNECTION_MISMATCH"),
        ({"shunt": "missing.2"}, "MISSING_COMPONENT"),
        ({"amp": "OP:Z"}, "PIN_ROLE_UNRESOLVED"),
        ({"window": ["CMP:2", "CMP:1"]}, "CONNECTION_MISMATCH"),
        ({"window": ["CMP:2"]}, "INVALID_INPUT"),
    ],
)
def test_unknown_or_swapped_endpoints(circuit: Circuit, change: dict[str, Any], issue: str) -> None:
    out = audit_parameters(SOURCE, dict(BASE, channels=[dict(WINDOW, **change)]))
    assert not out["ok"] and out["issues"][0]["issue"] == issue
    assert "nominal" not in out["details"][0]


@pytest.mark.parametrize(
    ("value", "issue"),
    [
        ("7.5", "UNIT_AMBIGUOUS"),
        ("7.5m", "UNIT_AMBIGUOUS"),
        ("10µF", "UNIT_AMBIGUOUS"),
        ("", "MISSING_VALUE"),
        ("0Ω", "INVALID_RANGE"),
    ],
)
def test_bad_units_and_missing_value(circuit: Circuit, value: str, issue: str) -> None:
    circuit.parts["Rsh"]["pcb_value"] = value
    out = audit_parameters(SOURCE, BASE)
    assert out["issues"][0]["issue"] == issue


def test_nominal_can_survive_missing_tolerance_but_corners_cannot(circuit: Circuit) -> None:
    circuit.devices["Rt"].pop("Tolerance")
    assert audit_parameters(SOURCE, BASE)["ok"]
    out = audit_parameters(SOURCE, dict(BASE, corners=CORNERS))
    assert out["issues"][0]["issue"] == "MISSING_TOLERANCE"
    assert "nominal" in out["details"][0] and "ranges" not in out["details"][0]


@pytest.mark.parametrize("key", list(CORNERS))
def test_missing_corner_keeps_nominal_and_withholds_ranges(circuit: Circuit, key: str) -> None:
    corners = {k: v for k, v in CORNERS.items() if k != key}
    cfg = dict(BASE, channels=[WINDOW], corners=corners, limits={"bias_v": [1.59, 1.61]})
    report = audit_parameters(SOURCE, cfg)
    assert not report["ok"] and report["status"] == "REVIEW"
    assert report["issues"][0]["issue"] == "MISSING_INPUT"
    assert key in report["issues"][0]["detail"]
    (channel,) = report["details"]
    assert channel["status"] == "REVIEW" and "ranges" not in channel and "corners" not in channel
    assert channel["nominal"]["bias_v"] == pytest.approx(1.6)


@pytest.mark.parametrize("corners", [None, {}, {"supply_v": [3.1]}, {"supply_v": [3.1, None]}])
def test_empty_corner_request_is_not_nominal_only(circuit: Circuit, corners: Any) -> None:
    report = audit_parameters(SOURCE, dict(BASE, corners=corners))
    assert not report["ok"] and report["issues"][0]["issue"] == "MISSING_INPUT"
    assert "nominal" in report["details"][0]


@pytest.mark.parametrize(
    "limits",
    [
        None,
        {},
        {"gain": []},
        {"gain": [1]},
        {"gain": [1, None]},
        {"gain": [True, 14]},
        {"gain": [0, float("inf")]},
        {"gain": [0, float("nan")]},
        {"gain": ["0", "15"]},
        {"gain": [15, 10]},
        {"unknown": [0, 100]},
        {"high_trip_a": [0, 10]},
    ],
)
def test_invalid_or_unmeasured_limit_never_passes(circuit: Circuit, limits: Any) -> None:
    report = audit_parameters(SOURCE, dict(BASE, limits=limits))
    assert not report["ok"] and report["status"] == "REVIEW"
    assert report["issues"][0]["issue"] in {"INVALID_INPUT", "INVALID_LIMIT"}
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        dict(BASE, channels=[]),
        dict(BASE, supply_v=True),
        dict(BASE, supply_v="3.2V"),
        dict(BASE, supply_v=float("nan")),
        dict(BASE, execute=True),
    ],
)
def test_empty_invalid_or_write_request_never_passes(bad: dict[str, Any]) -> None:
    out = audit_parameters(SOURCE, bad)
    assert not out["ok"] and out["status"] == "REVIEW" and out["issues"]
    json.dumps(out, allow_nan=False)


def test_actual_archive_refuses_wrong_digest_and_missing_components() -> None:
    prior = SOURCE.read_bytes()
    wrong = audit_parameters(SOURCE, dict(BASE, archive_sha256="0" * 64))
    assert wrong["issues"][0]["issue"] == "BASELINE_CHANGED"
    report = audit_parameters(SOURCE, BASE)
    assert report["issues"][0]["issue"] == "MISSING_COMPONENT"
    assert report["identity"]["archive_sha256"] == hashlib.sha256(prior).hexdigest()
    assert SOURCE.read_bytes() == prior
