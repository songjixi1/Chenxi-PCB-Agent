"""F3 回归：只改临时副本，预演和执行必须在生成脚本前拒绝计划外改网。"""

import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.eco_engine import revision_workflow as eco
from eda_agent.eda_adapter import client
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.safe_executor import local_live_ops, local_skill, native_equivalence

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"


def _fixture(
    folder: Path, *, drift: bool = False, invalid_line: bool = False, hole: bool = False
) -> Path:
    path = folder / "board.epro2"
    with ZipFile(SOURCE) as original, ZipFile(path, "w") as changed:
        for name in original.namelist():
            data = original.read(name)
            if name.endswith(".epru"):
                lines = data.decode().splitlines(keepends=True)
                if drift:
                    # 桌面温湿度演示板 R1.1，PCB 单独从 3V3 脱离，原理图仍在电源轨上。
                    i = next(
                        i
                        for i, row in enumerate(lines)
                        if "abd7c3601f67953c" in row and '"padNet":"3V3"' in row
                    )
                    lines[i] = lines[i].replace('"padNet":"3V3"', '"padNet":"$3N43"')
                if invalid_line:
                    i = next(i for i, row in enumerate(lines) if '"type":"PAD_NET"' in row)
                    lines.insert(
                        i,
                        '{"type":"LINE","ticket":1,"id":"bad-line"}||{"layerId":1,'
                        '"netName":"3V3","startX":10,"startY":2,"endX":10,"endY":2,"width":8}|\n',
                    )
                if hole:
                    i = next(i for i, row in enumerate(lines) if '"type":"PAD"' in row)
                    lines.insert(
                        i,
                        '{"type":"PAD","ticket":1,"id":"mount"}||{"layerId":12,"num":"",'
                        '"plated":false,"hole":{"holeType":"ROUND","diameter":30},'
                        '"defaultPad":{"padType":"ELLIPSE","width":30,"height":30}}|\n',
                    )
                data = "".join(lines).encode()
            changed.writestr(name, data)
    return path


@pytest.mark.parametrize("execute", [False, True])
def test_eco_blocks_unplanned_nets_before_script(
    tmp_path: Path, execute: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("写前冲突不应启动客户端或生成脚本")

    monkeypatch.setattr(eco, "render_native_eco_script", forbidden)
    monkeypatch.setattr(client, "start_desktop_client", forbidden)
    source = _fixture(tmp_path, drift=True, invalid_line=True)
    data = dict(archive=str(source), execute=execute, remove_components=["R2"])
    result = local_skill.dispatch(tmp_path, "eco", data, None)
    assert not result["validated"] and not result["ok"] and not result["schematic_pcb_consistent"]
    assert "script_file" not in result and "live_execution" not in result
    assert not (tmp_path / "runs" / result["run"] / "eco_apply.js").exists()
    check = result["preflight"]
    assert not check["passed"] and not check["routes"]["passed"]
    assert [d["pin"] for d in check["unplanned_pin_diffs"]] == ["R1.1"]
    assert len(check["graph_board"]["diffs"]) > 1
    assert "R1.1 $3N43 → 3V3" in str(result["blockers"])
    assert "bad-line" in str(result["blockers"])


def test_eco_value_change_cannot_authorize_rewiring(tmp_path: Path) -> None:
    source = _fixture(tmp_path, drift=True)
    value = eco.plan_eco_revision(source, dict(value_edits=[dict(designator="R1", after="4k7")]))
    assert not value["validated"] and value["preflight"]["routes"]["passed"]
    with pytest.raises(ValueError, match="R1.1"):
        eco.render_native_eco_script(value)
    deletion = eco.plan_eco_revision(source, dict(remove_components=["R1"]))
    assert deletion["validated"] and deletion["warnings"]
    assert not deletion["preflight"]["graph_board"]["passed"]
    assert deletion["preflight"]["passed"] and not deletion["preflight"]["unplanned_pin_diffs"]


def test_invalid_line_alone_blocks_eco(tmp_path: Path) -> None:
    source = _fixture(tmp_path, invalid_line=True)
    result = eco.plan_eco_revision(source, dict(remove_components=["R2"]))
    assert result["preflight"]["graph_board"]["passed"]
    assert not result["validated"] and "bad-line" in str(result["blockers"])


def test_mechanical_only_hole_retains_geometry_but_is_not_a_pin(tmp_path: Path) -> None:
    source = _fixture(tmp_path, hole=True)
    board = parse_layout_board(source)
    pad = next(p for c in board["components"] for p in c["pads"] if p["id"] == "mount")
    assert pad["mechanical_only"] and pad["hole_w"] == 30
    assert eco.verify_graph_board(source, board)["passed"]
    pad["net"] = "3V3"
    assert not eco.verify_graph_board(source, board)["passed"]


def test_native_netlist_guard_before_write(tmp_path: Path) -> None:
    def table(net: str) -> dict[str, Any]:
        return dict(
            components={
                ref: dict(props=dict(Designator=ref), pinInfoMap={"1": dict(net=value)})
                for ref, value in (("R1", net), ("R2", "3V3"))
            }
        )

    source = _fixture(tmp_path)
    live = dict(schematic_netlist=table("3V3"), pcb_netlist=table("$3N43"))
    (tmp_path / "live.json").write_text(json.dumps(live), encoding="utf8")
    plan = eco.plan_eco_revision(source, dict(remove_components=["R2"]))
    assert plan["validated"]
    with pytest.raises(ValueError, match=r"R1\.1 \$3N43 → 3V3"):
        local_live_ops._check_eco_baseline(tmp_path, plan, source)
    deletion = eco.plan_eco_revision(source, dict(remove_components=["R1"]))
    assert local_live_ops._check_eco_baseline(tmp_path, deletion, source)["native"]["passed"]
    assert not native_equivalence.verify_native(live)["passed"]
