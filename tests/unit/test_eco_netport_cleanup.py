"""用 Node 离线执行两种原生脚本的孤立网标清理段。"""

import json
import subprocess

import pytest

from eda_agent.eco_engine.revision_workflow import render_native_eco_script
from eda_agent.eda_adapter.schematic_rewire import render_schematic_rewire_script

MISMATCH = "PRIMITIVE_TYPE_MISMATCH"


@pytest.mark.parametrize("script", ["eco", "rewire"])
@pytest.mark.parametrize(
    ("flag_error", "remove_error", "fallback", "expected_error"),
    [
        (MISMATCH, None, True, None),
        (None, None, False, None),
        ("NOT_FOUND", None, False, "NOT_FOUND"),
        (MISMATCH, "LOCKED", True, "LOCKED"),
    ],
)
def test_netport_cleanup(
    script: str,
    flag_error: str | None,
    remove_error: str | None,
    fallback: bool,
    expected_error: str | None,
) -> None:
    if script == "eco":
        js = render_native_eco_script({"validated": True})
        start, end = "for (const row of args.cleanup)", "const removed = []"
    else:
        js = render_schematic_rewire_script(
            dict(
                page_uuid="p",
                page_name="Page",
                placements={},
                rewire_pins={},
                collateral_rewire={},
                remove_wire_ids=[],
                remove_flag_ids=["SCL"],
                explicit_wires=[],
            )
        )
        start, end = "let removedFlags = 0", "await eda.sch_SourceDocument.waitForPersistReady"
    cleanup = js[js.index(start) : js.index(end, js.index(start))]
    harness = (
        """
const projectId = "project", schematicName = "Main", pageName = "Page";
const allPages = [{uuid: "p", name: pageName}];
const args = {cleanup: [{page: "p", wires: [], flags: ["SCL"]}], removeFlagIds: ["SCL"]};
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
const calls = [];
const mock = (name, code) => async target => {
    calls.push([name, target]);
    return code ? {ok: false, error: {code, message: "detail"}} : {ok: true};
};
const eda = {sch_SourcePrimitiveComponent: {
    removeNetFlag: mock("flag", process.argv[1]),
    remove: mock("remove", process.argv[2])
}};
(async () => {
"""
        + cleanup
        + """
})().then(() => console.log(JSON.stringify({calls})),
          e => console.log(JSON.stringify({calls, error: e.message})));
"""
    )
    result = subprocess.run(
        ["node", "-e", harness, flag_error or "", remove_error or ""],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    actual = json.loads(result.stdout)
    target = dict(projectId="project", schematicName="Main", pageName="Page", primitiveId="SCL")
    calls = [["flag", target]]
    if fallback:
        calls.append(["remove", {**target, "withWires": False}])
    assert actual["calls"] == calls
    if expected_error:
        assert all(s in actual["error"] for s in ("SCL", expected_error, "detail"))
    else:
        assert "error" not in actual
