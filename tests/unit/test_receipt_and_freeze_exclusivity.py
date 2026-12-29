"""回执排他创建与冻结恢复的离线回归。"""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest

from eda_agent import board_audit, local_api
from eda_agent.cli import agent_cli, local
from eda_agent.eda_adapter.online_project import ids
from eda_agent.pcb_organizer import trial_run
from eda_agent.safe_executor import local_skill
from eda_agent.safe_executor.local_skill import get, put
from eda_agent.safe_executor.local_text_maps import build_error_fix_hint
from eda_agent.safe_executor.local_write import exclusive
from eda_agent.workbench import handoff


@pytest.mark.parametrize("brief", [False, True])
def test_local_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], brief: bool
) -> None:
    target = tmp_path / "receipt.json"
    args = ["eda-local", "inspect", "--output-file", str(target)]
    monkeypatch.setattr(sys, "argv", args + (["--brief"] if brief else []))
    monkeypatch.setenv("EDA_AGENT_HOME", str(tmp_path))
    result = {"ok": True, "details": "完整证据", "llm_guidance": {}}
    reserved = []

    def execute(*args: object) -> object:
        reserved.append(target.is_file())
        return result

    monkeypatch.setattr(local_api, "execute_local", execute)
    local.main()
    assert reserved == [True]
    assert get(target) == result
    stdout = json.loads(capsys.readouterr().out)
    if brief:
        assert stdout["full_result"] == str(target.resolve())
    else:
        assert stdout == result


def test_existing_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "receipt.json"
    target.write_bytes(b"\xfforiginal\r\n")
    execute = Mock(return_value={"ok": True})
    monkeypatch.setattr(local_api, "execute_local", execute)
    monkeypatch.setattr(sys, "argv", ["eda-local", "inspect", "--output-file", str(target)])
    with pytest.raises(SystemExit) as exc:
        local.main()
    assert exc.value.code != 0
    execute.assert_not_called()
    assert target.read_bytes() == b"\xfforiginal\r\n"


def test_other_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = tmp_path / "audit.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["eda-local", "board-audit", "--source", "a.epro2", "--output-file", str(report)],
    )
    monkeypatch.setattr(
        board_audit, "audit", lambda *a: {"status": "PASS", "held": report.is_file()}
    )
    local.main()
    assert get(report)["held"]
    response = tmp_path / "agent.json"
    monkeypatch.setattr(agent_cli.Tools, "run", lambda self: [response.is_file()])
    agent_cli._invoke(agent_cli.Tools, None, response)
    assert get(response) == [True]


def test_handoff_reserves_before_receive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "handoff.json"
    args = ["handoff", "--full", "--output-file", str(target)]
    for key in (*handoff._FIELDS, "stamp", "actor"):
        args.extend(["--" + key.replace("_", "-"), "1"])
    monkeypatch.setattr(sys, "argv", args)
    receive = Mock(side_effect=lambda *a: {"held": target.is_file()})
    monkeypatch.setattr(handoff, "receive", receive)
    handoff.main()
    assert get(target)["held"]
    with pytest.raises(SystemExit):
        handoff.main()
    receive.assert_called_once()


def test_trial_reserves_before_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "offline.epro2"
    source.touch()
    output = tmp_path / "result.json"
    request = {"archive": str(source)}

    def read(path: Path) -> None:
        assert output.is_file()
        raise RuntimeError("模拟中断")

    reader = Mock(side_effect=read)
    monkeypatch.setattr(trial_run, "read_trial_board", reader)
    with pytest.raises(RuntimeError, match="模拟中断"):
        trial_run.run_trials(request, {}, output)
    with pytest.raises(ValueError):
        trial_run.run_trials(request, {}, output)
    reader.assert_called_once_with(source.resolve())


@pytest.mark.parametrize("posix", [False, True])
def test_new_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix: bool) -> None:
    path = tmp_path / "lock.json"
    if posix:
        # 只替换模块引用，避免改变 Windows 上 pathlib 的路径类型。
        proxy = Mock(wraps=os)
        proxy.name = "posix"
        monkeypatch.setattr(local_skill, "os", proxy)
    put(path, {"run": "first"}, new=True)
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        put(path, {"run": "other"}, new=True)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]
    if posix:
        assert proxy.link.call_count == 2


def test_partial_json_never_published(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        put(tmp_path / "lock.json", [1, float("nan")], new=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("use_lock", [False, True])
def test_race(tmp_path: Path, use_lock: bool) -> None:
    index = tmp_path / "board" / "test.eprj3"
    path = tmp_path / "locks" / (ids(index)[1] + ".json") if use_lock else tmp_path / "put.json"
    barrier = Barrier(2, timeout=10)

    def compete(name: str) -> str | None:
        run = tmp_path / name
        run.mkdir()
        barrier.wait()
        try:
            if use_lock:
                with exclusive(tmp_path, index, run):
                    (run / "writing").touch()
                    barrier.wait()
            else:
                put(path, {"run": name, "source": str(index)}, new=True)
        except FileExistsError:
            if use_lock:
                barrier.wait()
            return None
        return name

    with ThreadPoolExecutor(2) as pool:
        winners = [name for name in pool.map(compete, ["a", "b"]) if name]
    assert len(winners) == 1
    assert get(path) == {"run": winners[0], "source": str(index)}
    assert not list(tmp_path.rglob("*.tmp"))


def test_cli_frozen_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    index = tmp_path / "board/test.eprj3"
    lock = tmp_path / "locks" / (ids(index)[1] + ".json")
    lock.parent.mkdir()
    put(lock, dict(run="first", source=str(index)))

    def blocked(*args: object) -> None:
        run = tmp_path / "other"
        run.mkdir()
        local_skill.run_trace.set(run / "cli.jsonl")
        with exclusive(tmp_path, index, run):
            pytest.fail("冻结时不应再次写入")

    monkeypatch.setattr(local_skill, "dispatch", blocked)
    monkeypatch.setenv("EDA_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["eda-local", "eco", "--execute"])
    with pytest.raises(SystemExit):
        local.main()
    response = json.loads(capsys.readouterr().err)
    assert "工程锁" in response["error"] and "只读对账" in response["fix_hint"]["next_step"]
    assert "输入文件" not in str(response) and get(lock)["run"] == "first"
    raw = build_error_fix_hint("eco", r"[WinError 183] C:\home\locks\abc.json")
    assert "工程锁" in raw["reason"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_freeze_recovery(tmp_path: Path, interrupted: bool) -> None:
    index = tmp_path / "board" / "test.eprj3"
    lock = tmp_path / "locks" / (ids(index)[1] + ".json")
    guard = lock.with_suffix(".recovering")
    first, other, retry = [tmp_path / name for name in ("first", "other", "retry")]
    for run in (first, other, retry):
        run.mkdir()
    with pytest.raises(RuntimeError), exclusive(tmp_path, index, first):
        (first / "writing").touch()
        raise RuntimeError
    frozen = lock.read_bytes()
    with pytest.raises(FileExistsError) as conflict, exclusive(tmp_path, index, other):
        pytest.fail("冻结时不应再次写入")
    hint = build_error_fix_hint("eco", str(conflict.value))
    assert "工程锁" in hint["reason"] and "只读对账" in hint["next_step"]
    assert "输入文件" not in str(hint) and lock.read_bytes() == frozen
    put(other / "verified.json", {}, new=True)
    with pytest.raises(ValueError), exclusive(tmp_path, index, other, recovery=other):
        pytest.fail("无关任务不应进入恢复")
    assert lock.read_bytes() == frozen and not guard.exists()
    with pytest.raises(RuntimeError), exclusive(tmp_path, index, retry, recovery=first):
        assert guard.exists()
        if interrupted:
            (retry / "writing").touch()
        raise RuntimeError
    if interrupted:
        assert lock.read_bytes() == frozen and get(guard)["run"] == retry.name
        return
    assert lock.read_bytes() == frozen and not guard.exists()
    with exclusive(tmp_path, index, retry, recovery=first):
        (retry / "writing").touch()
        put(retry / "verified.json", {"ok": True}, new=True)
        assert lock.exists() and guard.exists()
    assert not lock.exists() and not guard.exists()
