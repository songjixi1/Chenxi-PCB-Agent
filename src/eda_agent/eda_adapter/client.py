"""仅供执行器调用的本机只读探测和格式检查，命令、脚本及临时路径由适配器限定。"""

import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from .offline import _finite, _unique, code_size


@dataclass(frozen=True, slots=True)
class Client:
    executable: Path
    version: str


@dataclass(frozen=True, slots=True)
class Environment:
    version: str
    mode: str
    editor_version: str


@dataclass(frozen=True, slots=True)
class Validation:
    errors: int
    warnings: int
    info: int
    # 仅保留诊断代码和行号，不向外传播路径、源记录或原始回执。
    issues: tuple[tuple[str, int | None], ...]


trace: ContextVar[Path | None] = ContextVar("cli_trace", default=None)

# 同一动作内复用稳定的环境与受控会话信息。调用方在目标变化、真实写入、
# 异常和最终复核时显式失效；缓存不跨越动作进程边界，也不替代目标文件核对。
_CACHE_TTL = 120.0
_cache: dict[str, object] = {}


def reset_cache() -> None:
    """进程内动作开始时调用，避免沿用上一次调用或测试夹具的探测结果。"""
    _cache.clear()


def invalidate_environment() -> None:
    _cache.pop("mode", None)


def invalidate_sessions() -> None:
    _cache.pop("sessions", None)


def _fresh_sessions(client: Client) -> dict[str, dict[str, object]]:
    invalidate_sessions()
    return _sessions(client)


def _remember_session(
    client: Client, sid: str, row: dict[str, object], *, remove: bool = False
) -> None:
    """用本进程打开/关闭回执更新会话缓存，避免每次状态变化都重读完整列表。"""
    cached = _cache.get("sessions")
    if not isinstance(cached, tuple) or cached[0] != _cache_key(client):
        return
    values = dict(cached[2])
    if remove:
        values.pop(sid, None)
    else:
        values[sid] = row
    _cache["sessions"] = (_cache_key(client), time.monotonic(), values)


def _cache_key(client: Client) -> tuple[str, str]:
    return str(client.executable), client.version


def _cached(name: str, client: Client, loader: Callable[[], Any]) -> Any:
    row = _cache.get(name)
    now = time.monotonic()
    if isinstance(row, tuple) and row[0] == _cache_key(client) and now - row[1] < _CACHE_TTL:
        return row[2]
    value = loader()
    _cache[name] = (_cache_key(client), now, value)
    return value


def _run(exe: Path, *args: str) -> bytes:
    try:
        p = subprocess.run(
            [str(exe), *args],
            capture_output=True,
            timeout=120 if args[0] == "invoke" else 30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("TIMEOUT_UNKNOWN") from None
    except OSError:
        raise ValueError("CLI_TRANSPORT_ERROR") from None
    log = trace.get()
    if log:
        row: dict[str, object] = dict(time=time.time(), exe=str(exe), args=args, code=p.returncode)
        try:
            result = json.loads(p.stdout)
            row.update(ok=result["ok"], duration=result.get("durationMs"))
            if args[0] in ("doctor", "open", "mode"):
                row["result"] = result.get("value")
            if args[0] == "invoke":
                value = result.get("value", {})
                if isinstance(value, dict) and "ascii" in value:
                    value = json.loads(value["ascii"])
                if isinstance(value, dict):
                    row["result"] = {
                        k: value[k]
                        for k in (
                            "ok",
                            "stage",
                            "appliedCount",
                            "silkAppliedCount",
                            "persisted",
                            "projectUuid",
                            "pendingDocs",
                        )
                        if k in value
                    }
        except (ValueError, KeyError, TypeError):
            row["bytes"] = len(p.stdout)
        with log.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    if p.returncode != 0:
        raise ValueError("CLI_TRANSPORT_ERROR")
    return p.stdout


def detect() -> Client:
    """只自动选择唯一发行版，并核对帮助标题。"""
    choices = [
        (path, title)
        for name, title in (("lceda-pro", "JLCEDA Pro"), ("easyeda-pro", "EasyEDA Pro"))
        if (path := shutil.which(name))
    ]
    if len(choices) != 1:
        raise ValueError("未检测到唯一的专业版客户端")
    path, title = choices[0]
    exe = Path(path)
    if not exe.is_absolute() or exe.suffix.lower() in (".bat", ".cmd"):
        raise ValueError("客户端路径无效")
    help_text = _run(exe, "--help").decode("utf-8-sig").strip()
    header = help_text.splitlines()[0] if help_text else ""
    match = re.fullmatch(re.escape(title) + r" (4\.1\.128(?:\.[a-zA-Z0-9]+)?)", header)
    if match is None:
        raise ValueError("发行版或客户端版本未核实")
    return Client(exe, match[1])


def _value(client: Client, *args: str) -> object:
    payload = _run(client.executable, *args)
    try:
        result = json.loads(
            payload.decode("utf-8-sig"),
            object_pairs_hook=_unique,
            parse_float=_finite,
            parse_constant=_finite,
        )
    except (ValueError, RecursionError):
        raise ValueError("CLI_RESPONSE_INVALID") from None
    if not isinstance(result, dict) or result.get("ok") is not True or "value" not in result:
        raise ValueError("CLI_TRANSPORT_ERROR")
    return result["value"]


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("CLI_RESPONSE_INVALID")
    return value


def _scratch(root: Path) -> Path:
    root = root.resolve(strict=True)
    temp = root / ".work" / "temp"
    if not temp.resolve().is_relative_to(root):
        raise ValueError("临时目录越界")
    temp.mkdir(parents=True, exist_ok=True)
    return temp


def validate_records(
    client: Client, root: Path, payload: bytes, *, suffix: str = ".esch2"
) -> Validation:
    """调用严格模式。仅返回校验事实，内层失败不可由外层成功覆盖。"""
    with TemporaryDirectory(dir=_scratch(root), prefix="记录 校验-") as temp:
        if suffix not in (".esch2", ".epcb2"):
            raise ValueError("受控记录格式无效")
        source = Path(temp) / ("工程记录" + suffix)
        source.write_bytes(payload)
        result = _object(_value(client, "format", "validate", "--file", str(source)))
    counts = _object(result.get("summary"))

    def count(key: str) -> int:
        n = counts.get(key)
        if type(n) is not int or n < 0:
            raise ValueError("CLI_RESPONSE_INVALID")
        return n

    errors, warnings, info = count("error"), count("warning"), count("info")
    problems = result.get("problems")
    if result.get("ok") is not (errors == 0) or not isinstance(problems, list):
        raise ValueError("CLI_RESPONSE_INVALID")
    issues = []
    for item in problems:
        issue = _object(item)
        code = issue.get("code")
        line = issue.get("fileLine")
        if (
            not isinstance(code, str)
            or not code.strip()
            or (line is not None and (type(line) is not int or line < 1))
        ):
            raise ValueError("CLI_RESPONSE_INVALID")
        issues.append((code, line))
    if len(issues) > errors + warnings + info:
        raise ValueError("CLI_RESPONSE_INVALID")
    return Validation(errors, warnings, info, tuple(issues))


def _session_id(item: dict[str, object]) -> str:
    raw = item.get("sessionId")
    if (not isinstance(raw, str) and type(raw) is not int) or not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", str(raw)
    ):
        raise ValueError("会话身份无效")
    return str(raw)


def _sessions(client: Client, *, fresh: bool = False) -> dict[str, dict[str, object]]:
    if fresh:
        invalidate_sessions()

    def load() -> dict[str, dict[str, object]]:
        items = _value(client, "session", "list")
        if not isinstance(items, list):
            raise ValueError("CLI_RESPONSE_INVALID")
        result = {}
        for item in items:
            row = _object(item)
            key = _session_id(row)
            if key in result:
                raise ValueError("会话身份重复")
            result[key] = row
        return result

    return cast("dict[str, dict[str, object]]", _cached("sessions", client, load))


def _owned(client: Client, sid: str, render: object, *, fresh: bool = False) -> None:
    rows = _fresh_sessions(client) if fresh else _sessions(client)
    row = rows.get(sid)
    if (
        not row
        or row.get("origin") != "cli"
        or row.get("headless") is not True
        or "path" not in row
        or row.get("path") not in (None, "")
        or row.get("status") != "alive"
        or type(row.get("renderId")) is not int
        or row["renderId"] != render
    ):
        raise ValueError("空白会话归属未核实")


_VERSION_SCRIPT = """const version = await eda.sys_Environment.getEditorCurrentVersion()
return {ok: typeof version === 'string' && version.length > 0, version}
"""


def start_desktop_client() -> Client:
    """仅在明确断开时启动已核实的本机客户端，不传工程路径或修改设置。"""
    import os
    import time

    client = detect()
    try:
        _mode(client, fresh=True)
        return client
    except BridgeDisconnected:
        if os.name != "nt":
            raise
        os.startfile(str(client.executable))
    end = time.monotonic() + 40
    while time.monotonic() < end:
        time.sleep(1)
        try:
            _mode(client, fresh=True)
            return client
        except BridgeDisconnected:
            continue
    raise ValueError("专业版启动后仍未连接")


def start_desktop() -> str:
    """兼容旧调用：返回已验证的运行模式。"""
    return _mode(start_desktop_client(), fresh=True)


class BridgeDisconnected(ValueError):
    """仅 doctor 明确报告未连接时允许上层尝试一次冷启动。"""


def _mode(client: Client, *, fresh: bool = False) -> str:
    if fresh:
        invalidate_environment()

    def load() -> str:
        doctor = _object(_value(client, "doctor"))
        if doctor.get("connected") is False:
            raise BridgeDisconnected("立创客户端未连接，请启动专业版后重试。")
        if doctor.get("connected") is not True:
            raise ValueError("无法确认立创客户端连接状态，请检查客户端后重试。")
        bridge = doctor.get("bridgeVersion")
        if not isinstance(bridge, str) or not bridge.strip():
            raise ValueError("已连接立创，但未读到桥接版本。请等待客户端就绪后重试。")
        if bridge != client.version:
            raise ValueError(
                f"立创 CLI 版本 {client.version} 与运行中的桥接版本 {bridge[:64]} 不一致，请检查安装版本。"
            )
        if doctor.get("versionMatch") is not True:
            raise ValueError("已连接立创，但客户端未确认版本匹配。请检查客户端后重试。")
        mode = _object(_value(client, "mode", "query")).get("mode")
        if not isinstance(mode, str) or mode not in ("ONLINE", "OFFLINE", "HALF_OFFLINE"):
            raise ValueError("运行模式未核实")
        return mode

    return cast("str", _cached("mode", client, load))


@contextmanager
def _blank_session(client: Client) -> Iterator[tuple[str, int]]:
    """只接管本次新开的无界面 CLI 会话，销毁前重新核对渲染进程。"""
    existing = _fresh_sessions(client)
    opened = _object(_value(client, "open", "--headless", "true"))
    sid = _session_id(opened)
    render = opened.get("renderId")
    if (
        sid in existing
        or type(render) is not int
        or "path" not in opened
        or opened.get("headless") is not True
        or opened.get("path") not in (None, "")
        or opened.get("origin", "cli") != "cli"
        or ("status" in opened and opened.get("status") != "alive")
        or any(row.get("renderId") == render for row in existing.values())
    ):
        raise ValueError("空白会话登记失败")
    _remember_session(
        client,
        sid,
        {**opened, "sessionId": sid, "origin": "cli", "status": "alive"},
    )
    _owned(client, sid, render, fresh=True)
    try:
        yield sid, render
    finally:
        _owned(client, sid, render, fresh=True)
        closed = _value(client, "session", "close", "--session", sid, "--destroy")
        if isinstance(closed, dict) and closed.get("status") == "closed":
            _remember_session(client, sid, closed, remove=True)
        else:
            remaining = _fresh_sessions(client).get(sid)
            if remaining is not None and remaining.get("status") != "closed":
                raise ValueError("会话关闭未确认")
            _remember_session(client, sid, {"status": "closed"}, remove=True)


def probe_environment(client: Client, root: Path) -> Environment:
    """无工程、无任意脚本入口。只登记本次新开的无界面会话，每次使用及销毁前复核。"""
    mode = _mode(client)
    code_size(_VERSION_SCRIPT)
    with TemporaryDirectory(dir=_scratch(root), prefix="空白 会话-") as temp:
        script = Path(temp) / "版本探测.js"
        script.write_bytes(_VERSION_SCRIPT.encode("utf-8"))
        with _blank_session(client) as (sid, _):
            result = _object(_value(client, "invoke", "--session", sid, "--code-file", str(script)))
            version = result.get("version")
            if result.get("ok") is not True or not isinstance(version, str) or not version.strip():
                raise ValueError("CLI_BUSINESS_ERROR")
            if version not in ("4.1.128", client.version):
                raise ValueError("编辑器版本不匹配")
            return Environment(client.version, mode, version)
