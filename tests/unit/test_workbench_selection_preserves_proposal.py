"""查看器件只改变模型接续所需的选区，设计编辑才使候选过期。"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest

from eda_agent.local_api import execute_local
from eda_agent.workbench import store
from tests.fixtures.historical import TestPart as Part
from tests.fixtures.historical import TestPin as Pin
from tests.fixtures.historical import build_epro2

if TYPE_CHECKING:
    # 复用旧测试的本地服务，只声明此处使用的上下文接口。
    def _serve(home: Path, scope: str) -> AbstractContextManager[httpx.Client]: ...
else:
    from tests.unit.test_workbench_edit_request_guard import _serve

Candidate = tuple[httpx.Client, Callable[..., httpx.Response], str, str]


@pytest.fixture
def candidate(tmp_path: Path) -> Iterator[Candidate]:
    source = tmp_path / "选区.epro2"
    pins = (Pin("1", "A", "TEST"), Pin("2", "B", "GND"))
    source.write_bytes(build_epro2([Part("c", "U1", "测试", "T", pins)]))
    scope = store.start(tmp_path, source)
    with _serve(tmp_path, scope) as http:
        initial = http.get("/api/state").json()
        assert initial["revision"] == 1
        part = initial["views"][0]["components"][0]
        assert part["ref"] == "U1"
        uid = part["id"]
        request = dict(
            scope=scope, base_revision=1, propose=True, text="调整 U1", changes=[dict(id=uid, x=45)]
        )
        proposal = execute_local(tmp_path, "collaborate", request, None)["proposal"]
        assert proposal["base_revision"] == 1

        def post(base: int = 1, **body: object) -> httpx.Response:
            return http.post(
                "/api/edit",
                headers={"Origin": str(http.base_url).rstrip("/"), "X-Workbench": "edit"},
                json=dict(scope=scope, base_revision=base, **body),
            )

        yield http, post, uid, proposal["id"]


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_selection_keeps_candidate_and_context(
    candidate: Candidate, tmp_path: Path, decision: str
) -> None:
    http, post, uid, pid = candidate
    before = http.get("/api/state").json()
    sheet = before["views"][1]
    symbol = sheet["components"][0]["id"]
    for view, ids in [("pcb", [uid]), (sheet["id"], [symbol]), ("pcb", [])]:
        tag = http.get("/api/state").headers["etag"]
        selected = post(selection=dict(view=view, ids=ids)).json()
        assert (selected["revision"], selected["proposal"]) == (1, before["proposal"])
        assert selected["versions"] == [1]
        fresh = http.get("/api/state", headers={"If-None-Match": tag})
        assert fresh.status_code == 200 and fresh.headers["etag"] != tag
        assert (
            fresh.json()["selection"]
            == selected["selection"]
            == dict(view=view, ids=ids, rect=None)
        )
        assert fresh.json()["proposal"]["id"] == pid
        ctx = execute_local(tmp_path, "continue", dict(scope=before["scope"], actor="接续"), None)
        assert ctx["selection"] == selected["selection"]
        assert ctx["selected_refs"] == {key: "U1" for key in ids}
        assert ctx["base_revision"] == 1 and ctx["proposal"]["id"] == pid
    result = post(**{decision: pid}).json()
    assert result["proposal"] is None
    assert result["revision"] == (2 if decision == "accept" else 1)
    assert result["views"][0]["components"][0]["x"] == (45 if decision == "accept" else 0)


@pytest.mark.parametrize("action", ["move", "lock", "zone", "note"])
def test_design_edit_invalidates_candidate_and_preserves_conflicts(
    candidate: Candidate, action: str
) -> None:
    _, post, uid, pid = candidate
    bodies: dict[str, dict[str, object]] = {
        "move": dict(changes=[dict(id=uid, x=12)]),
        "lock": dict(changes=[dict(id=uid, locked=True)]),
        "zone": dict(zone=dict(view="pcb", rect=[1, 2, 3, 4])),
        "note": dict(note="保留位置"),
    }
    result = post(selection=dict(view="pcb", ids=[uid]), **bodies[action]).json()
    assert result["revision"] == 2 and result["proposal"] is None
    assert post(2, accept=pid).status_code == 400
    stale = post(changes=[dict(id=uid, x=99)])
    assert stale.status_code == 409 and stale.json()["conflict"] is True


def test_selection_preserves_restore_targets(candidate: Candidate) -> None:
    http, post, uid, pid = candidate
    assert post(accept=pid).json()["revision"] == 2
    assert post(2, selection=dict(view="pcb", ids=[uid], rect=[1, 2, 3, 4])).json()["versions"] == [
        2,
        1,
    ]
    undone = post(2, restore=1).json()
    assert undone["revision"] == 3 and undone["views"][0]["components"][0]["x"] == 0
    post(3, selection=dict(view="pcb", ids=[])).raise_for_status()
    assert post(3, restore=2).json()["revision"] == 4
    assert http.get("/api/state").json()["views"][0]["components"][0]["x"] == 45
