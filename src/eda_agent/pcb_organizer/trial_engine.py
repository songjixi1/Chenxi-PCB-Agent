"""只向受信本地引擎传几何和规则，绝不传递工程路径、账号和编辑器会话。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

Row = dict[str, Any]
SCHEMA = "eda-route-trial/1"
GRID_NAME = "晨曦 Grid"
GRID_VERSION = "3"
TROUTING_REV = "e795e70a21d8164bd77679ad5f28bc73c6b7dcf8"
_CORE = ("__init__.py", "board.py", "router.py", "rules.py", "core.py", "core.c", "gpu.h", "gpu.cl")
_CORE_SHA = "d67daa72ca955238222d216a62a8d7396448220819755aa3fef9fae089cf8db8"


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def save_json(path: Path, data: Any) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(compact(data) + "\n")


def _prepare(profile: Row, work: Path) -> tuple[list[str], Row]:
    engine = profile.get("engine")
    if engine == "grid":
        entry = Path(__file__).with_name("grid_router.py").resolve(strict=True)
        return [sys.executable, "-I", "-B", str(entry)], {
            "name": GRID_NAME,
            "version": GRID_VERSION,
            "core_sha256": hashlib.sha256(entry.read_bytes()).hexdigest(),
        }
    if engine == "trouting":
        root = Path(profile["root"]).resolve(strict=True)
        target = work / "trouting"
        target.mkdir()
        sha = hashlib.sha256()
        for file in _CORE:
            data = (root / "trouting" / file).read_bytes()
            sha.update(data.replace(b"\r\n", b"\n"))
            (target / file).write_bytes(data)
        if sha.hexdigest() != _CORE_SHA:
            raise ValueError(f"Trouting 内核不匹配，请使用 {TROUTING_REV}")
        shutil.copyfile(root / "LICENSE", work / "LICENSE")
        entry = Path(__file__).with_name("trouting_worker.py").resolve()
        python = str(Path(profile["python"]).resolve(strict=True))
        return [python, "-E", "-P", "-B", str(entry)], {
            "name": "Trouting",
            "version": TROUTING_REV,
            "core_sha256": _CORE_SHA,
            "adapter_sha256": hashlib.sha256(entry.read_bytes()).hexdigest(),
        }
    if engine == "process":
        args = profile.get("argv")
        if (
            not isinstance(args, list)
            or not args
            or not all(isinstance(x, str) for x in args)
            or not Path(args[0]).is_absolute()
            or not Path(args[0]).is_file()
            or Path(args[0]).suffix.lower() in {".bat", ".cmd"}
            or not profile.get("version")
            or not profile.get("name")
        ):
            raise ValueError("外部引擎必须显式配置已有程序的绝对路径、参数数组、名称和版本")
        return args, {
            "name": profile["name"],
            "version": profile["version"],
            "argv_sha256": digest(args),
        }
    raise ValueError("引擎配置仅支持 grid、trouting 或 process")


def run_engine(
    profile: Row,
    board: Row,
    budget: Row,
    out: Path,
    reuse: Path | None = None,
    *,
    on_batch: Callable[[Row], None] | None = None,
) -> Row:
    """调用独立进程。请求与结果只用约定的相对文件名交换，日志不回传模型。"""
    if profile.get("engine") == "grid" and board.get("pours"):
        raise ValueError("晨曦 Grid 请使用默认 GND 试铺。自定义铺铜网需支持该功能的外部布线器")
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="run-", dir=out.resolve()) as tmp:
        work = Path(tmp)
        args, engine = _prepare(profile, work)
        key = digest([SCHEMA, engine, budget, board])
        request = {"schema": SCHEMA, "id": key, "budget": budget, "board": board}
        save_json(out / "request.json", request)
        if reuse is not None:
            data = _read_result(reuse / "result.json", key)
            if (
                data["engine"] != engine
                or data["meta"]["timeout"]
                or digest(json.loads((reuse / "request.json").read_text("utf-8")))
                != digest(request)
            ):
                raise ValueError("不能沿用超时或不同条件的试布")
            data["replayed"] = True
            save_json(out / "result.json", data)
            return data
        shutil.copyfile(out / "request.json", work / "request.json")
        # 不把宿主密钥、代理、云端和工程环境变量传给外部进程。
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "PATH",
                "PATHEXT",
                "APPDATA",
                "LOCALAPPDATA",
                "USERPROFILE",
                "HOME",
                "PROGRAMFILES",
                "SYSTEMDRIVE",
            }
        }
        env.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        started = time.perf_counter()
        with (out / "engine.log").open("xb") as log:
            try:
                with subprocess.Popen(
                    args,
                    cwd=work,
                    env=env,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                ) as proc:
                    try:
                        # 只解析内置进程的批次记录，不执行外部日志中的任何指令。
                        if on_batch and profile["engine"] == "grid":
                            with (out / "engine.log").open("rb") as stream:
                                while True:
                                    line = stream.readline()
                                    if line.startswith(b'{"attempt":') and line.endswith(b"\n"):
                                        on_batch(json.loads(line))
                                    if line:
                                        continue
                                    if proc.poll() is not None:
                                        break
                                    if time.perf_counter() - started > budget["seconds"] + 30:
                                        raise subprocess.TimeoutExpired(
                                            args, budget["seconds"] + 30
                                        )
                                    time.sleep(0.06)
                        code = proc.wait(timeout=budget["seconds"] + 30)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            except subprocess.TimeoutExpired as exc:
                raise ValueError("外部试布超时，未完成的结果不能比较，详见 engine.log") from exc
        if code:
            raise ValueError(f"外部试布退出码 {code}，详见 {out / 'engine.log'}")
        data = _read_result(work / "result.json", key)
        data["replayed"] = False
        data["engine"] = engine
        data["elapsed_s"] = round(time.perf_counter() - started, 3)
        save_json(out / "result.json", data)
        return data


def _read_result(result: Path, key: str) -> Row:
    if not result.is_file() or result.is_symlink() or result.stat().st_size > 64 * 1024**2:
        raise ValueError("试布结果缺失、超限或不是普通文件")
    data = json.loads(result.read_text("utf-8-sig"))
    if (
        not isinstance(data, dict)
        or data.get("schema") != SCHEMA
        or data.get("id") != key
        or not isinstance(data.get("paths"), dict)
        or not isinstance(data.get("meta"), dict)
        or not isinstance(data["meta"].get("timeout"), bool)
        or not isinstance(data["meta"].get("stalled", False), bool)
        or any(k in data["paths"] for k in ("fills", "pours", "zones", "copper_shapes"))
        or not all(isinstance(data["paths"].get(t), list) for t in ("tracks", "vias"))
    ):
        raise ValueError("外部结果与请求标识、格式或完成状态不符")
    return data
