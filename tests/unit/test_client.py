"""只使用本地回执和内存中的命令记录，不启动编辑器。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from eda_agent.eda_adapter import client
from eda_agent.safe_executor import diagnostics


class Responses:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[str] = []
        self.session: dict[str, object] = dict(
            sessionId="new", renderId=12, headless=True, path="", origin="cli", status="alive"
        )
        self.previous: dict[str, object] = dict(sessionId="other", origin="user")
        self.opened = False
        self.closed = False
        self.failure = ""
        self.validation: dict[str, object] = dict(
            ok=True, summary=dict(error=0, warning=0, info=0), problems=[]
        )

    def reply(self, cmd: list[str]) -> object:
        op = cmd[0]
        if op == "doctor":
            return dict(
                connected=True, versionMatch=self.failure != "bridge", bridgeVersion="4.1.128.dev"
            )
        if op == "mode":
            return dict(mode="ONLINE" if self.failure != "mode" else "unknown")
        if op == "format":
            assert cmd[:3] == ["format", "validate", "--file"]
            assert Path(cmd[3]).read_bytes() == "合成".encode()
            return self.validation
        if cmd == ["session", "list"]:
            result = [self.previous]
            if self.opened:
                result.append(self.session)
            return result
        if op == "open":
            assert cmd == ["open", "--headless", "true"]
            self.opened = True
            return dict(sessionId="new", renderId=12, headless=True, path="")
        if op == "invoke":
            assert cmd[:4] == ["invoke", "--session", "new", "--code-file"]
            script = Path(cmd[4])
            assert " " in str(script) and "版本探测" in script.name
            assert script.resolve().is_relative_to(self.root.resolve() / ".work" / "temp")
            assert script.read_bytes() == client._VERSION_SCRIPT.encode()
            if self.failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 30)
            if self.failure == "changed":
                self.session["origin"] = "user"
            return dict(
                ok=self.failure != "inner",
                version="4.1.127" if self.failure == "old" else "4.1.128",
            )
        assert cmd == ["session", "close", "--session", "new", "--destroy"]
        self.closed = True
        if self.failure != "still_alive":
            self.session["status"] = "closed"
        return dict(ok=True)

    def run(
        self, cmd: list[str], *, capture_output: bool, timeout: int, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        assert Path(cmd[0]) == self.root / "本地 程序.exe"
        assert capture_output and timeout > 0 and not check
        self.calls.append(cmd[1])
        if cmd[1] == "--help":
            out = b"\r\nJLCEDA Pro 4.1.128.dev\r\n"
        elif self.failure == "bad":
            out = b'{"ok":true,"ok":true,"value":{}}'
        elif self.failure == "outer":
            out = b'{"ok":1,"value":{}}'
        else:
            out = json.dumps(dict(ok=True, value=self.reply(cmd[1:]))).encode()
        return subprocess.CompletedProcess(cmd, int(self.failure == "exit"), out)


@pytest.fixture
def responses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Responses:
    obj = Responses(tmp_path)
    monkeypatch.setattr(diagnostics, "_ROOT", tmp_path)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(tmp_path / "本地 程序.exe") if name == "lceda-pro" else None,
    )
    monkeypatch.setattr(subprocess, "run", obj.run)
    return obj


def test_lifecycle(responses: Responses) -> None:
    result = diagnostics.inspect_client()
    assert result == client.Environment("4.1.128.dev", "ONLINE", "4.1.128")
    assert responses.closed
    assert responses.calls == [
        "--help",
        "doctor",
        "mode",
        "session",
        "open",
        "session",
        "invoke",
        "session",
        "session",
        "session",
    ]
    assert not list((responses.root / ".work" / "temp").iterdir())


@pytest.mark.parametrize("failure", ["bad", "exit", "outer", "bridge", "mode"])
def test_reject_before_open(responses: Responses, failure: str) -> None:
    responses.failure = failure
    with pytest.raises(ValueError):
        diagnostics.inspect_client()
    assert not responses.opened


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("origin", "user"),
        ("origin", None),
        ("renderId", 13),
        ("headless", False),
        ("status", "closed"),
        ("path", "项目"),
        ("sessionId", "-unexpected"),
    ],
)
def test_not_owned(responses: Responses, key: str, value: object) -> None:
    responses.session[key] = value
    with pytest.raises(ValueError):
        diagnostics.inspect_client()
    assert "invoke" not in responses.calls and not responses.closed


def test_reused_id(responses: Responses) -> None:
    responses.previous["sessionId"] = "new"
    with pytest.raises(ValueError, match="登记"):
        diagnostics.inspect_client()
    assert not responses.closed


@pytest.mark.parametrize("failure", ["timeout", "inner", "old", "changed", "still_alive"])
def test_revalidate_on_exit(responses: Responses, failure: str) -> None:
    responses.failure = failure
    with pytest.raises(ValueError) as error:
        diagnostics.inspect_client()
    if failure == "timeout":
        assert str(error.value) == "TIMEOUT_UNKNOWN"
    assert responses.calls.count("invoke") == 1
    assert responses.closed is (failure != "changed")
    assert not list((responses.root / ".work" / "temp").iterdir())


@pytest.mark.parametrize("both", [False, True])
def test_ambiguous_installation(
    responses: Responses, monkeypatch: pytest.MonkeyPatch, both: bool
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name if both else None)
    with pytest.raises(ValueError, match="唯一"):
        diagnostics.inspect_client()
    assert not responses.calls


def test_size_before_open(responses: Responses, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_VERSION_SCRIPT", "中" * 350000)
    with pytest.raises(ValueError, match="CODE_TOO_LARGE"):
        diagnostics.inspect_client()
    assert not responses.opened


def test_strict_format(responses: Responses) -> None:
    assert diagnostics.check_format("合成".encode()) == client.Validation(0, 0, 0, ())
    responses.validation.update(
        ok=False,
        summary=dict(error=1, warning=0, info=0),
        problems=[dict(code="MISSING", fileLine=3, message="不传播原始内容")],
    )
    with pytest.raises(ValueError) as err:
        diagnostics.check_format("合成".encode())
    assert err.value.args[1] == client.Validation(1, 0, 0, (("MISSING", 3),))
    assert not responses.opened and not list((responses.root / ".work" / "temp").iterdir())


@pytest.mark.parametrize(
    "bad",
    [
        dict(ok=False),
        dict(ok=1),
        dict(summary={}),
        dict(summary=dict(error=False, warning=0, info=0)),
        dict(problems=[dict(code="conflict", fileLine=1)]),
        dict(problems=None),
    ],
)
def test_inconsistent_receipts(responses: Responses, bad: dict[str, object]) -> None:
    responses.validation.update(bad)
    with pytest.raises(ValueError, match="CLI_RESPONSE_INVALID"):
        diagnostics.check_format("合成".encode())
