"""批注方向和处理证据只用临时合成板与模拟重开回执验证。"""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from eda_agent.cli.draft_summary import draft_brief
from eda_agent.workbench import store
from eda_agent.workbench.actions import command
from eda_agent.workbench.geometry import read_views
from tests.fixtures.historical import TestPart, TestPin, build_epro2
from tests.unit.test_workbench_hidden_part_guard import DOM, STATIC


def _four_wheel_parts() -> list[TestPart]:
    return [
        TestPart(
            "u_mcu",
            "U_MCU",
            "MCU_CTRL",
            "MCU",
            (
                TestPin("1", "VDD", "3V3"),
                TestPin("2", "GND", "GND"),
                TestPin("3", "PWM1", "CH1_IN"),
                TestPin("4", "PWM2", "CH2_IN"),
                TestPin("5", "UART_TX", "CH3_IN"),
                TestPin("6", "UART_RX", "CH4_IN"),
            ),
            placement=(1000, 1200, 0, "Top"),
        ),
        TestPart(
            "u_drv1",
            "U_DRV1",
            "HBRIDGE",
            "DRV",
            (TestPin("1", "VM", "VM"), TestPin("2", "GND", "GND"), TestPin("3", "IN", "CH1_IN")),
            placement=(600, 1800, 0, "Top"),
        ),
        TestPart(
            "u_drv2",
            "U_DRV2",
            "HBRIDGE",
            "DRV",
            (TestPin("1", "VM", "VM"), TestPin("2", "GND", "GND"), TestPin("3", "IN", "CH2_IN")),
            placement=(1400, 1800, 0, "Top"),
        ),
        TestPart(
            "u_drv3",
            "U_DRV3",
            "HBRIDGE",
            "DRV",
            (TestPin("1", "VM", "VM"), TestPin("2", "GND", "GND"), TestPin("3", "IN", "CH3_IN")),
            placement=(600, 600, 0, "Top"),
        ),
        TestPart(
            "u_drv4",
            "U_DRV4",
            "HBRIDGE",
            "DRV",
            (TestPin("1", "VM", "VM"), TestPin("2", "GND", "GND"), TestPin("3", "IN", "CH4_IN")),
            placement=(1400, 600, 0, "Top"),
        ),
        TestPart(
            "r8_uid",
            "R8",
            "1k",
            "RES",
            (TestPin("1", "1", "$3N43"), TestPin("2", "2", "GND")),
            placement=(1800, 1200, 0, "Top"),
        ),
        TestPart(
            "led2_uid",
            "LED2",
            "LED",
            "LED",
            (TestPin("1", "1", "3V3"), TestPin("2", "2", "$3N43")),
            placement=(1900, 1200, 0, "Top"),
        ),
    ]


Row = dict[str, Any]


@pytest.fixture
def board(tmp_path: Path, request: pytest.FixtureRequest) -> Row:
    home = tmp_path / "home"
    source = tmp_path / "测试板.epro2"
    source.write_bytes(build_epro2(_four_wheel_parts()))
    scope = store.start(home, source)
    with store.transaction(home) as con:
        project = store.resolve(con, dict(scope=scope))
        rev, _ = store.latest(con, scope)
        part = project["views"][0]["components"][0]
        note = store.edit(
            con,
            project,
            dict(
                scope=scope,
                base_revision=rev,
                selection=dict(view="pcb", ids=[part["id"]]),
                note="向右移动2mm",
                **getattr(request, "param", {}),
            ),
            manual=True,
        )["notes"][0]
    return dict(home=home, scope=scope, source=source, part=part, note=note, base=rev)


def resume(board: Row) -> Row:
    return command(board["home"], "continue", dict(scope=board["scope"]))


def update(board: Row, status: str, reason: str, **args: Any) -> Row:
    return command(
        board["home"],
        "collaborate",
        dict(
            scope=board["scope"],
            base_revision=resume(board)["revision"],
            updates=[dict(id=board["note"]["id"], status=status, reason=reason)],
            **args,
        ),
    )


@pytest.mark.parametrize(
    "board", [dict(perspective="front", mirrored=False, surface_filter="Top")], indirect=True
)
def test_perspective(board: Row) -> None:
    first = resume(board)["revision"]
    with store.transaction(board["home"]) as con:
        project = store.resolve(con, board)
        store.edit(
            con,
            project,
            dict(
                scope=board["scope"],
                base_revision=first,
                note="向右移动2mm",
                perspective="back",
                mirrored=True,
                surface_filter="Bottom",
            ),
            manual=True,
        )
    ctx = resume(board)
    assert ctx["todo"] == ctx["notes"] == draft_brief(ctx)["notes"]
    front, back = ctx["notes"]
    for n, side, layer, sign, base in [
        (front, "front", "Top", "+X", board["base"]),
        (back, "back", "Bottom", "-X", first),
    ]:
        assert n["perspective"] == side and n["mirrored"] is (side == "back")
        assert n["surface_filter"] == layer and n["target_refs"] == [board["part"]["ref"]]
        assert n["base_revision"] == base
        assert sign in n["coord_convention"] and "+Y" in n["coord_convention"]


@pytest.mark.parametrize("status", ["已处理", "草稿已修改", "已写回核实"])
def test_reject_false_completion(board: Row, status: str) -> None:
    p = board["part"]
    for changes in ([], [dict(id=p["id"], x=p["x"])]):
        with pytest.raises(ValueError):
            update(board, status, "已向右移动100mil", changes=changes)
    assert resume(board)["todo"][0]["status"] == "待处理"


@pytest.mark.parametrize("reason", ["已旋转90度", "已翻面", "已锁定", "已改变位置"])
def test_legacy_claim_without_change(board: Row, reason: str) -> None:
    with pytest.raises(ValueError, match="变更"):
        update(board, "已处理", reason)


def test_canvas_note_payload() -> None:
    scripts = [(STATIC / name).read_text("utf8") for name in ("editor.js", "workbench.js")]
    scenario = """
writeLabel=progress=activity=showModels=()=>{};
screenIssues=()=>[];
const board={id:"pcb",unit:"mil",bbox:[0,0,1500,500],
  components:[{id:"U1",ref:"U1",x:960,y:100,angle:0,side:"Top",pads:[]}]};
adopt({views:[board],zones:[],notes:[],revision:1,versions:[1],
       selection:{view:"pcb",ids:["U1"]}});
const sent=[];
save=async body=>{sent.push(body);return false};
(async()=>{
  $("width").defaultValue=$("height").defaultValue="";
  $("content").value="向右移动2mm";
  $("surface").value="Top";
  await saveNote();
  $("mirrorBoard").click();
  await saveNote();
  assert.deepEqual(sent.map(b=>[b.perspective,b.mirrored,b.surface_filter]),
                   [["front",false,"Top"],["back",true,"Top"]]);
  assert.ok(sent[0].coord_convention.includes("+X"));
  assert.ok(sent[1].coord_convention.includes("-X"));
  assert.ok(noteDiff({ref:"U1",before:{x:960},after:{x:1060},dx_mil:100})
            .includes("x 960 → 1060 (+100 mil)"));
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run(
        ["node", "-"],
        input="\n".join([DOM, *scripts, scenario]),
        encoding="utf8",
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_schematic(board: Row) -> None:
    with store.transaction(board["home"]) as con:
        project = store.resolve(con, board)
        view = project["views"][1]
        rev, _ = store.latest(con, board["scope"])
        result = store.edit(
            con,
            project,
            dict(
                scope=board["scope"],
                base_revision=rev,
                note="检查原图",
                selection=dict(view=view["id"], rect=[1, 2, 3, 4]),
            ),
            manual=True,
        )
    n = result["notes"][-1]
    assert n["perspective"] == "schematic" and n["mirrored"] is False
    assert n["surface_filter"] == "All" and "原理图" in n["coord_convention"]


def test_answer_and_conflict(board: Row) -> None:
    update(board, "处理中", "")
    with pytest.raises(ValueError):
        update(board, "冲突", " ")
    update(board, "冲突", "接口固定")
    assert resume(board)["todo"][0]["reason"] == "接口固定"
    update(board, "已答复", "接口固定，不能移动")
    ctx = resume(board)
    assert not ctx["todo"]
    n = ctx["notes"][0]
    assert n["status"] == "已答复" and n["has_changes"] is False and not n["diff"]


def test_zone(board: Row) -> None:
    zone = dict(view="pcb", rect=[1, 2, 3, 4], text="净空")
    n = update(board, "草稿已修改", "增加净空", zone=zone)["notes"][0]
    assert n["has_changes"] and n["diff"][0]["after"] == zone
    with pytest.raises(ValueError):
        update(board, "草稿已修改", "重复净空", zone=zone)


@pytest.mark.parametrize("matches", [True, False])
def test_diff_and_readback(board: Row, monkeypatch: pytest.MonkeyPatch, matches: bool) -> None:
    p = board["part"]
    result = update(board, "已处理", "已移动", changes=[dict(id=p["id"], x=p["x"] + 100)])
    ctx = resume(board)
    assert not ctx["todo"]
    n = draft_brief(ctx)["notes"][0]
    assert n["status"] == "草稿已修改" and n["has_changes"] is True
    assert n["applied_revision"] == result["revision"]
    d = n["diff"][0]
    assert d["ref"] == p["ref"] and d["before"]["x"] == p["x"]
    assert d["after"]["x"] == p["x"] + 100 and d["dx_mil"] == 100
    assert d["dy_mil"] == d["d_ang"] == 0 and not d["side_changed"]
    source = board["source"]
    current = read_views(source)
    if matches:
        part = store.components(current)[p["id"]]
        part["x"] = part["base"]["x"] = d["after"]["x"]
    folder = board["home"] / "模拟回执"
    (folder / "reopened").mkdir(parents=True)
    for name, data in {
        "verified": dict(ok=True, source=str(source)),
        "post": {},
        "result": dict(ok=True),
        "reopened/live": dict(pcb_doc_uuid=current["pcb_id"], board_uuid=current["board_id"]),
    }.items():
        (folder / f"{name}.json").write_text(store.dump(data), encoding="utf8")
    monkeypatch.setattr("eda_agent.safe_executor.local_design.record", lambda *_: folder)
    monkeypatch.setattr("eda_agent.eda_adapter.online_project.folder_files", lambda *_: {})
    monkeypatch.setattr(
        "eda_agent.safe_executor.native_equivalence.verify_native",
        lambda *_: dict(passed=True, diffs=[]),
    )
    monkeypatch.setattr(store, "read_views", lambda *_: current)
    store.attach_readback(board["home"], board["scope"], "模拟")
    assert resume(board)["notes"][0]["status"] == ("已写回核实" if matches else "草稿已修改")


def test_legacy(board: Row) -> None:
    with store.transaction(board["home"]) as con:
        rev, draft = store.latest(con, board["scope"])
        draft["notes"] = [
            {
                k: board["note"][k]
                for k in ("id", "view", "ids", "rect", "text", "reason", "revision", "status")
            }
        ]
        con.execute("UPDATE drafts SET draft=? WHERE id=?", (store.dump(draft), rev))
    assert resume(board)["todo"][0].get("perspective") is None
    n = update(board, "已处理", "已核对固定件")["notes"][0]
    assert n["has_changes"] is False and n["kind"] == "answer"
