"""编辑请求必须来自当前工作台，拒绝时保留原草稿。"""

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import httpx
import pytest

from eda_agent.workbench import server, store
from tests.fixtures.historical import TestPart as Part
from tests.fixtures.historical import TestPin as Pin
from tests.fixtures.historical import build_epro2


@contextmanager
def _serve(home: Path, scope: str) -> Iterator[httpx.Client]:
    with server.create_server(home, scope, port=0) as service:
        t = Thread(target=service.serve_forever, args=(0.02,), daemon=True)
        t.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{service.server_port}", trust_env=False
            ) as http:
                yield http
        finally:
            service.shutdown()
            t.join()


@pytest.mark.parametrize(
    ("header", "value", "status"),
    [
        ("X-Workbench", None, 403),
        ("X-Workbench", "history", 403),
        ("Origin", None, 403),
        ("Origin", "", 403),
        ("Origin", "http://evil.example", 403),
        ("Origin", "http://127.0.0.1:1", 403),
        ("Sec-Fetch-Site", "cross-site", 403),
        ("Sec-Fetch-Site", "same-site", 403),
        ("Sec-Fetch-Site", "none", 403),
        ("Sec-Fetch-Site", "same-origin", 200),
        ("Sec-Fetch-Site", None, 200),
    ],
)
def test_edit_guard(tmp_path: Path, header: str, value: str | None, status: int) -> None:
    source = tmp_path / "草稿.epro2"
    pins = (Pin("1", "A", "TEST"), Pin("2", "B", "GND"))
    source.write_bytes(build_epro2([Part("c", "U1", "测试", "T", pins)]))
    scope = store.start(tmp_path, source)
    with _serve(tmp_path, scope) as http:
        before = http.get("/api/state").json()
        part = before["views"][0]["components"][0]
        headers = {
            "Origin": str(http.base_url).rstrip("/"),
            "X-Workbench": "edit",
            "Sec-Fetch-Site": "same-origin",
        }
        if value is None:
            del headers[header]
        else:
            headers[header] = value
        change = dict(id=part["id"], x=part["x"] + 10, y=part["y"] + 5)
        response = http.post(
            "/api/edit",
            headers=headers,
            json=dict(scope=scope, base_revision=before["revision"], changes=[change]),
        )
        after = http.get("/api/state").json()
        assert response.status_code == status
        if status == 403:
            assert response.json()["ok"] is False and response.json()["error"]
            assert after == before
        else:
            assert response.json()["ok"] is True
            assert after["revision"] == before["revision"] + 1
            saved = after["views"][0]["components"][0]
            assert (saved["x"], saved["y"]) == (change["x"], change["y"])


def test_frontend_edit_headers() -> None:
    script = Path(server.__file__).parent / "static" / "workbench.js"
    source = script.read_text(encoding="utf-8")
    request = source[source.index("async function request(") : source.index("function adopt(")]
    subprocess.run(
        ["node", "-"],
        input=request
        + """
const assert = require("node:assert/strict");
const state = null;
function validateGeometry() {}
let calls = 0;
async function fetch(url, options) {
  calls++;
  assert.equal(url, "/api/edit");
  assert.equal(options.method, "POST");
  assert.equal(options.headers["X-Workbench"], "edit");
  return {ok: true, json: async () => ({ok: true})};
}
request({base_revision: 1})
  .then(() => assert.equal(calls, 1))
  .catch(error => { console.error(error); process.exitCode = 1; });
""",
        encoding="utf-8",
        check=True,
    )
