"""历史端口证据、分次补料、宿主接网和重开提示的离线闭环。"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from eda_agent.local_api import execute_local
from eda_agent.safe_executor.local_skill import get, put
from eda_agent.safe_executor.reuse_context import compose_for_host, port_report, revision
from eda_agent.safe_executor.reuse_search import check_sources
from tests.fixtures.historical import TestPart as Part
from tests.fixtures.historical import TestPin as Pin
from tests.fixtures.historical import build_epro2

Row = dict[str, Any]


def _board(path: Path, nets: dict[str, tuple[str, ...]], *, missing: bool = False) -> str:
    parts = [
        Part(
            ref,
            ref,
            "100nF",
            "" if missing else "X-2",
            tuple(Pin(str(i), f"P{i}", net) for i, net in enumerate(names, 1)),
            placement=(500 * j, 300, 0, "Top"),
        )
        for j, (ref, names) in enumerate(nets.items(), 1)
    ]
    path.write_bytes(build_epro2(parts, with_schematic_wires=True))
    return str(path.resolve())


def _request(root: Path, *, missing: bool = False) -> Row:
    source = _board(
        root / "src.epro2",
        {"U1": ("BUS", "GND", "IN"), "U2": ("BUS", "GND"), "J1": ("BUS",)},
        missing=missing,
    )
    return dict(
        candidate=dict(
            source_project=source,
            source_type="EXPLICIT_ARCHIVE",
            members=["U1", "U2"],
            source_sha256=sha256(Path(source).read_bytes()).hexdigest(),
            title="控制电路",
            suitability="UNKNOWN",
        ),
        shared_nets=["GND"],
        channels=[dict(prefix="A", port_map={"IN": "EN", "BUS": "PWR"})],
    )


def _host(root: Path) -> str:
    return _board(root / "host.epro2", {"H1": ("PWR", "GND", ""), "H2": ("PWR", "GND")})


@pytest.mark.parametrize("missing", [False, True])
def test_source_check_lists_real_boundaries_without_requiring_internal_supply(
    tmp_path: Path, missing: bool
) -> None:
    source = _request(tmp_path, missing=missing)["candidate"]
    check_sources(tmp_path / "home", [source], 1)
    check = source["source_check"]
    assert check["status"] == ("NEEDS_MATERIALS" if missing else "CHECK_PORTS")
    assert check["blockers"] == [] and len(check["port_notes"]) == 1
    assert check["external_ports"] == ["BUS"] and check["internal_net_count"] == 1
    bus, control = check["endpoints"]
    assert (
        bus["kind"] == "EXTERNAL" and bus["pins"] == ["U1.1", "U2.1"] and bus["outside"] == ["J1.1"]
    )
    assert control["kind"] == "SINGLE_PIN" and control["pins"] == ["U1.3"]


def test_source_notes_do_not_hide_other_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eda_agent.workbench import module_extract

    preview = module_extract.preview

    def altered(*args: Any) -> Row:
        checked = preview(*args)
        checked["ports"]["BUS"]["graph_board_verified"] = False
        checked["result"]["blueprint"]["wiring_issues"].append("接线冲突")
        return checked

    monkeypatch.setattr(module_extract, "preview", altered)
    source = _request(tmp_path)["candidate"]
    check_sources(tmp_path / "home", [source], 1)
    check = source["source_check"]
    assert check["status"] == "BLOCKED" and "接线冲突" in check["blockers"]
    assert any("BUS" in item for item in check["blockers"])


def test_revision_preserves_materials_and_host_but_never_repeats_side_effects(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    host = _host(tmp_path)
    req = dict(_request(tmp_path, missing=True), host_archive=host)
    first = execute_local(home, "reuse", req, None)
    assert not first["ok"] and len(first["missing_material_bindings"]) == 2
    previous = home / "runs" / first["run"] / "request.json"
    request = get(previous)
    request["arguments"].update(
        execute=True, save_reuse_constraints=True, scope="old", _scope_disk={"x": "y"}
    )
    put(previous, request)
    second = execute_local(
        home,
        "reuse",
        dict(reuse_run=first["run"], material_bindings={"U1": dict(mpn="X-01")}),
        None,
    )
    assert [p["source_designator"] for p in second["missing_material_bindings"]] == ["U2"]
    meta = get(home / "runs" / second["run"] / "derivation.json")
    assert not {"execute", "save_reuse_constraints", "scope", "_scope_disk"}.intersection(meta)
    third = execute_local(
        home,
        "reuse",
        dict(reuse_run=second["run"], material_bindings={"U2": dict(mpn="X-02")}),
        None,
    )
    assert third["ok"] and third["based_on"] == second["run"]
    assert {ref: item["mpn"] for ref, item in third["applied_materials"].items()} == {
        "U1": "X-01",
        "U2": "X-02",
    }
    assert third["host_context"]["host_archive"] == host
    extra = dict(designator="H3", mpn="J-01", pins={"1": "EN"}, x_10mil=1250)
    result = execute_local(
        home, "synthesize", dict(reuse_run=third["run"], components=[extra]), None
    )
    assert result["ok"] and result["can_commit"] and result["ports"]["unconnected"] == []
    assert result["blueprint"]["expected_pin_nets"]["H3"] == {"1": "EN"}
    assert result["blueprint"]["expected_pin_nets"]["H1"]["3"] == ""
    assert third["ports"]["unconnected"] == ["EN"]
    with pytest.raises(ValueError, match="更换来源"):
        revision(home, dict(reuse_run=third["run"], candidate={}))
    _board(Path(host), {"H1": ("UNRELATED",)})
    for action in ("reuse", "synthesize"):
        changed = execute_local(home, action, dict(reuse_run=third["run"]), None)
        assert not changed["ok"] and "宿主归档已变化" in changed["error"]


def test_late_host_reuses_only_explicit_mappings_and_checks_both_views(tmp_path: Path) -> None:
    home = tmp_path / "home"
    req = _request(tmp_path)
    original = execute_local(home, "reuse", req, None)
    assert original["ok"]
    control, bus = original["ports"]["endpoints"]
    assert bus["status"] == "NO_EXTERNAL" and bus["pins"] == ["A_U1.1", "A_U2.1"]
    assert control["status"] == "SINGLE_PIN" and control["pin"] == "A_U1.3"
    host = _host(tmp_path)
    link = dict(designator="H1", pin="3", net="EN")
    follow = dict(reuse_run=original["run"], host_archive=host, host_pin_links=[link])
    result = execute_local(home, "synthesize", follow, None)
    assert result["ok"] and result["blueprint"]["allowed_host_nets"] == ["GND", "PWR"]
    assert result["ports"]["status"] == "CONNECTED" and result["ports"]["count"] == 2
    assert result["ports"]["endpoints"][0]["outside"] == ["H1.3"]
    bad = execute_local(
        home, "synthesize", dict(follow, host_pin_links=[dict(link, pin="2")]), None
    )
    assert not bad["ok"] and bad["blueprint"]["net_conflicts"]
    spec = compose_for_host(home, follow)[0]["blueprint"]
    bp = result["blueprint"]
    pcb = {
        (ref, pin): net
        for ref, pins in bp["expected_pin_nets"].items()
        for pin, net in pins.items()
    }
    schematic = {key: dict(touched=True, nets=[net]) for key, net in pcb.items()}
    assert (
        port_report(spec, bp, host_checked=True, schematic=schematic, pcb=pcb)["status"]
        == "CONNECTED"
    )
    pcb["H2", "1"] = "OTHER"
    schematic["H1", "3"]["touched"] = False
    pcb["J9", "4"] = "EN"
    report = port_report(spec, bp, host_checked=True, schematic=schematic, pcb=pcb)
    assert report["stage"] == "REOPENED" and report["unconnected"] == ["EN", "PWR"]
    control, bus = report["endpoints"]
    assert control["missing"] == ["H1.3"] and control["unexpected"] == ["J9.4"]
    assert bus["outside"] == ["H1.1"] and bus["missing"] == ["H2.1"] and bus["status"] == "MISMATCH"
    implicit = execute_local(home, "reuse", dict(req, shared_nets=[]), None)
    collision = _board(tmp_path / "other.epro2", {"H1": ("A_GND",)})
    rejected = execute_local(
        home, "synthesize", dict(reuse_run=implicit["run"], host_archive=collision), None
    )
    assert not rejected["ok"] and rejected["blueprint"]["net_conflicts"]


def test_legacy_scan_inheritance_and_rejecting_unrelated_source(tmp_path: Path) -> None:
    home = tmp_path / "home"
    key = "20261229-000001-abcdef00"
    folder = home / "runs" / key / "before"
    folder.mkdir(parents=True)
    (folder / "board.epro2").write_bytes(Path(_host(tmp_path)).read_bytes())
    req: Row = dict(_request(tmp_path), scan=key)
    first = execute_local(home, "reuse", req, None)
    assert first["ok"] and first["host_context"]["scan"] == key
    legacy = home / "runs" / first["run"] / "result.json"
    first.pop("host_context")
    put(legacy, first)
    result = execute_local(home, "synthesize", dict(reuse_run=first["run"]), None)
    assert result["ok"] and result["host_context"]["scan"] == key
    other = _board(tmp_path / "other.epro2", {"X1": ("OTHER",)})
    req.update(host_archive=other, channels=[dict(prefix="B", port_map={"IN": "B_EN"})])
    req.pop("scan")
    second = execute_local(home, "reuse", req, None)
    conflict = execute_local(
        home, "synthesize", dict(reuse_runs=[first["run"], second["run"]]), None
    )
    assert not conflict["ok"] and "宿主基线不同" in conflict["error"]
    _board(Path(req["candidate"]["source_project"]), {"R1": ("CHANGED",)})
    stale = execute_local(home, "reuse", dict(reuse_run=first["run"]), None)
    assert not stale["ok"] and "历史来源已变化" in stale["error"]


def test_same_board_archive_without_disk_proof_checks_actual_pin_assignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eda_agent.safe_executor import local_bindings

    home = tmp_path / "home"
    target = Path(_host(tmp_path))
    previous = tmp_path / "previous.epro2"
    previous.write_bytes(target.read_bytes())
    plan = execute_local(home, "reuse", dict(_request(tmp_path), host_archive=str(previous)), None)
    # 两份夹具代表同一工程的两个时点，本例只测试身份核对之后的接网变化。
    monkeypatch.setattr(local_bindings, "resolve_source", lambda *_: target)
    monkeypatch.setattr(local_bindings, "_verify_write_inputs", lambda *_: None)
    req = dict(reuse_run=plan["run"], source=str(target))
    assert compose_for_host(home, req)[3]["kind"] == "ARCHIVE"
    _board(target, {"H1": ("GND", "PWR", ""), "H2": ("PWR", "GND")})
    with pytest.raises(ValueError, match="逐脚网络已不同"):
        compose_for_host(home, req)
