"""仅供执行器调用的本机只读探测和格式检查，命令、脚本及临时路径由适配器限定。"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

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


def _run(exe: Path, *args: str) -> bytes:
    try:
        p = subprocess.run([str(exe), *args], capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError("TIMEOUT_UNKNOWN") from None
    except OSError:
        raise ValueError("CLI_TRANSPORT_ERROR") from None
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


def validate_records(client: Client, root: Path, payload: bytes) -> Validation:
    """调用严格模式。仅返回校验事实，内层失败不可由外层成功覆盖。"""
    with TemporaryDirectory(dir=_scratch(root), prefix="记录 校验-") as temp:
        source = Path(temp) / "工程记录.esch2"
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


def _sessions(client: Client) -> dict[str, dict[str, object]]:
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


def _owned(client: Client, sid: str, render: object) -> None:
    row = _sessions(client).get(sid)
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


def probe_environment(client: Client, root: Path) -> Environment:
    """无工程、无任意脚本入口。只登记本次新开的无界面会话，每次使用及销毁前复核。"""
    doctor = _object(_value(client, "doctor"))
    if (
        doctor.get("connected") is not True
        or doctor.get("versionMatch") is not True
        or doctor.get("bridgeVersion") != client.version
    ):
        raise ValueError("客户端与桥接版本未核实")
    mode = _object(_value(client, "mode", "query")).get("mode")
    if not isinstance(mode, str) or mode not in ("ONLINE", "OFFLINE", "HALF_OFFLINE"):
        raise ValueError("运行模式未核实")
    code_size(_VERSION_SCRIPT)
    with TemporaryDirectory(dir=_scratch(root), prefix="空白 会话-") as temp:
        script = Path(temp) / "版本探测.js"
        script.write_bytes(_VERSION_SCRIPT.encode("utf-8"))
        existing = _sessions(client)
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
        ):
            raise ValueError("空白会话登记失败")
        _owned(client, sid, render)
        try:
            result = _object(_value(client, "invoke", "--session", sid, "--code-file", str(script)))
            version = result.get("version")
            if result.get("ok") is not True or not isinstance(version, str) or not version.strip():
                raise ValueError("CLI_BUSINESS_ERROR")
            if version not in ("4.1.128", client.version):
                raise ValueError("编辑器版本不匹配")
            return Environment(client.version, mode, version)
        finally:
            _owned(client, sid, render)
            _value(client, "session", "close", "--session", sid, "--destroy")
            remaining = _sessions(client).get(sid)
            if remaining is not None and remaining.get("status") != "closed":
                raise ValueError("会话关闭未确认")
