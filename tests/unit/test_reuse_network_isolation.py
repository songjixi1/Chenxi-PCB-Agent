"""跨工程派生、直接蓝图与重开验收的离线网络隔离回归。"""

from pathlib import Path
from typing import Any

import pytest

from eda_agent.circuit_composer.circuit_synthesis import (
    build_subcircuit_blueprint,
    verify_synthesized_readback,
)
from eda_agent.local_api import execute_local
from tests.fixtures.historical import TestPart as Part
from tests.fixtures.historical import TestPin as Pin
from tests.fixtures.historical import build_epro2

BUS = ("3V3", "GND", "SCL", "SDA")


def _archive(path: Path, prefix: str, nets: tuple[str, ...]) -> str:
    pins = tuple(Pin(str(i), n, n) for i, n in enumerate(nets, 1))
    parts = [
        Part(str(i), f"{prefix}{i}", "端子", "IC1", pins, placement=(600 * i, 300, 90, "Top"))
        for i in (1, 2)
    ]
    path.write_bytes(build_epro2(parts, with_schematic_wires=True))
    return str(path)


def _plan(
    home: Path, host: tuple[str, ...] = BUS, source: tuple[str, ...] = BUS, **options: Any
) -> dict[str, Any]:
    request = dict(
        source=_archive(home / "source.epro2", "P", source),
        host_archive=_archive(home / "host.epro2", "H", host),
        channels=[dict(keep_identity=True)],
    )
    return execute_local(home, "reuse", {**request, **options}, None)


@pytest.mark.parametrize("options", [{}, {"shared_nets": []}, {"shared_nets": ["GND"]}])
def test_identity_never_grants_host_access(tmp_path: Path, options: dict[str, Any]) -> None:
    result = _plan(tmp_path, **options)
    assert result["synthesize_blueprint"]["allowed_host_nets"] == options.get("shared_nets", [])
    assert not result["ok"] and not result["blueprint"]["validated"]
    assert result["blueprint"]["net_conflicts"]
    assert result["channels"][0]["port_map"] == {}


@pytest.mark.parametrize("shared", [[], ["GND"]])
def test_only_explicit_sharing(tmp_path: Path, shared: list[str]) -> None:
    result = _plan(tmp_path, channels=[dict(prefix="A")], shared_nets=shared)
    assert result["ok"], result
    assert result["synthesize_blueprint"]["allowed_host_nets"] == shared
    assert result["channels"][0]["net_map"] == {n: n if n in shared else "A_" + n for n in BUS}


def test_independent_controls(tmp_path: Path) -> None:
    controls = ("FB", "PWM", "EN")
    result = _plan(tmp_path, controls, controls, channels=[dict(prefix=k) for k in "AB"])
    assert result["ok"], result
    for channel in result["channels"]:
        assert channel["net_map"] == {n: channel["prefix"] + "_" + n for n in controls}
    assert not _plan(tmp_path, ("fb", "pwm", "en"), controls)["ok"]


def test_combining_separate_runs_requires_both_ports(tmp_path: Path) -> None:
    runs = []
    for i, prefix in enumerate(("P", "Q")):
        source = _archive(tmp_path / f"{prefix}.epro2", prefix, ("FB", "PWM", "EN"))
        result = execute_local(
            tmp_path,
            "reuse",
            dict(
                source=source,
                shared_nets=["PWM"] if i else [],
                channels=[dict(keep_identity=True, origin_x=200 + 1000 * i)],
            ),
            None,
        )
        assert result["ok"], result
        runs.append(result["run"])
    combined = execute_local(tmp_path, "synthesize", dict(reuse_runs=runs, execute=False), None)
    assert not combined["ok"] and "script_file" not in combined
    assert len(combined["blueprint"]["net_conflicts"]) == 3


def test_identity_and_explicit_ports(tmp_path: Path) -> None:
    result = _plan(tmp_path, ("OTHER",), shared_nets=[])
    assert result["ok"], result
    spec = result["synthesize_blueprint"]
    assert not spec["allowed_host_nets"]
    assert {p["designator"] for p in spec["components"]} == {"P1", "P2"}
    assert {w["net"] for w in spec["preserved_wires"]} == set(BUS)
    result = _plan(
        tmp_path,
        ("gnd", "CLOCK", "OTHER"),
        shared_nets=["GND"],
        channels=[dict(keep_identity=True, port_map={"SCL": "clock"})],
    )
    assert result["ok"], result
    assert result["synthesize_blueprint"]["allowed_host_nets"] == ["CLOCK", "gnd"]
    assert result["channels"][0]["net_map"] == dict(
        zip(BUS, ("3V3", "gnd", "CLOCK", "SDA"), strict=True)
    )
    result = _plan(tmp_path, ("SCL", "OTHER"), allowed_host_nets=["scl"])
    assert result["ok"] and result["synthesize_blueprint"]["allowed_host_nets"] == ["SCL"]


def test_preview_names_do_not_authorize_future_hosts(tmp_path: Path) -> None:
    source = _archive(tmp_path / "preview.epro2", "P", BUS)
    result = execute_local(
        tmp_path, "reuse", dict(source=source, channels=[dict(prefix="A")]), None
    )
    assert result["ok"], result
    spec = result["synthesize_blueprint"]
    assert result["ok"] and not spec["allowed_host_nets"]
    assert result["shared_net_review"]["shared_nets"] == []
    assert not build_subcircuit_blueprint(spec, host_nets={"GND": ["H1.2"]})["validated"]


def test_incompatible_supply(tmp_path: Path) -> None:
    rails = ("VCC", "GND")
    limits = dict(return_net="GND", min_v=5, max_v=5, evidence="来源额定值")
    result = _plan(
        tmp_path,
        rails,
        rails,
        shared_nets=list(rails),
        reuse_constraints=dict(rails={"VCC": limits}),
        target_rails={"VCC": dict(limits, min_v=12, max_v=12)},
    )
    assert not result["ok"] and "目标电压" in str(result)


def test_direct_blueprint_and_readback() -> None:
    spec = dict(
        components=[dict(designator="U1", mpn="IC", pins={"1": "gnd", "2": "LOCAL"})],
        external_ports=["gnd", "LOCAL"],
    )
    host = {"H1": dict(pin_nets={"1": "GND", "2": "PWM", "3": ""})}
    assert not build_subcircuit_blueprint(spec, host_components=host)["validated"]
    link = dict(designator="H1", pin="1", net="GND")
    assert not build_subcircuit_blueprint(dict(spec, host_pin_links=[link]), host_components=host)[
        "validated"
    ]
    spec["allowed_host_nets"] = ["GND"]
    bp = build_subcircuit_blueprint(spec, host_components=host)
    assert bp["validated"]
    wire = dict(net="pwm", line=[0, 0, 20, 0])
    assert not build_subcircuit_blueprint(dict(spec, preserved_wires=[wire]), host_components=host)[
        "validated"
    ]
    pins = {("H1", "1"): "GND", ("H1", "2"): "PWM", ("U1", "1"): "GND", ("U1", "2"): "LOCAL"}
    sch = {k: dict(touched=True, nets=[v]) for k, v in pins.items()}
    pins["H1", "3"] = ""
    sch["H1", "3"] = dict(touched=False, nets=[])

    def verify() -> dict[str, Any]:
        return verify_synthesized_readback(
            bp["expected_pin_nets"], actual_schematic_pins=sch, actual_pcb_pins=pins
        )

    assert verify()["schematic_wiring_passed"] and verify()["pcb_sync_passed"]
    pins["H1", "3"] = "OTHER"
    assert not verify()["pcb_sync_passed"]
    pins["H1", "3"] = ""
    pins["H2", "3"] = "local"
    sch["H2", "3"] = dict(touched=True, nets=["local"])
    assert verify()["unexpected_merges"] and not verify()["pcb_sync_passed"]
    del sch["H2", "3"], pins["H2", "3"]
    sch["U1", "2"]["nets"] = ["LOCAL", "PWM"]
    assert not verify()["schematic_wiring_passed"]
    sch["U1", "2"]["nets"] = ["LOCAL"]
    sch["H1", "2"]["nets"] = ["LOCAL"]
    pins["H1", "2"] = "LOCAL"
    assert not verify()["schematic_wiring_passed"] and not verify()["pcb_sync_passed"]


def test_reused_port_renamed_but_old_wire_survives() -> None:
    part = dict(
        designator="U1", mpn="IC", reuse_run="prior", shared_ports=["in1"], pins={"2": "CTRL"}
    )
    wire = dict(net="IN1", line=[100, 80, 110, 80])
    spec = dict(components=[part], external_ports=["CTRL"], preserved_wires=[wire])
    result = build_subcircuit_blueprint(spec)
    assert not result["ok"] and not result["validated"]
    assert "IN1" in result["net_conflicts"][0] and "port_map" in result["net_conflicts"][0]

    # 接口与导线统一改名、去掉历史引线或显式接入同名宿主均可。
    renamed = dict(spec, preserved_wires=[dict(wire, net="ctrl")])
    assert build_subcircuit_blueprint(renamed)["validated"]
    assert build_subcircuit_blueprint(dict(spec, preserved_wires=[]))["validated"]
    assert build_subcircuit_blueprint(
        dict(spec, allowed_host_nets=["IN1"]), host_nets={"IN1": ["H1.1"]}
    )["validated"]
    original = dict(part, pins={"2": "in1"})
    assert build_subcircuit_blueprint(dict(spec, components=[original], external_ports=["in1"]))[
        "validated"
    ]
