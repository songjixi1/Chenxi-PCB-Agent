"""本机可信布线器。命令行管理配置，工作台只显示摘要并按标识选取。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from .trial_engine import GRID_NAME, GRID_VERSION, TROUTING_REV, _prepare, compact, save_json

Row = dict[str, Any]
_ENV = "EDA_TRIAL_ROUTER_CONFIG"
_DB = "router-profiles.sqlite3"
_RESERVED = {"configured", "grid"}


def _check_id(router_id: str) -> None:
    if not isinstance(router_id, str) or not re.fullmatch(r"[\w][\w.-]{0,63}", router_id):
        raise ValueError(
            "布线器标识限 1 至 64 个文字、数字、下划线、点或短横线，首字符不能为点或短横线"
        )


def _check_profile(profile: Row) -> None:
    if not isinstance(profile, dict):
        raise ValueError("布线器配置须为 JSON 对象")
    engine = profile.get("engine")
    if engine == "grid":
        return
    if engine == "trouting":
        for key in ("python", "root"):
            path = profile.get(key)
            if not isinstance(path, str) or not path.strip():
                raise ValueError("Trouting 配置需要 python 和 root")
        if not Path(profile["python"]).is_file() or not Path(profile["root"]).is_dir():
            raise ValueError("请核对 Trouting 源码目录和 Python 路径")
        return
    if engine != "process":
        raise ValueError("请选择 grid、trouting 或 process 布线器")
    for field in ("name", "version"):
        value = profile.get(field)
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 96
            or not value.isprintable()
            or any(c in value for c in "/\\<>")
        ):
            raise ValueError("外部布线器的名称和版本须为简短文字，不能包含路径")
    if not isinstance(profile.get("supports_pours", False), bool):
        raise ValueError("supports_pours 须为布尔值")
    # process 分支只核对固定参数并构造命令，不启动程序，也不会创建文件。
    _prepare(profile, Path())


def _profiles(home: Path) -> tuple[str, dict[str, Row]]:
    path = home / _DB
    profiles: dict[str, Row] = {"grid": {"engine": "grid"}}
    config = os.environ.get(_ENV)
    default = "configured" if config else "grid"
    if config:
        profiles["configured"] = {}
        try:
            raw = Path(config).read_bytes()
            try:
                data = json.loads(raw)
            except UnicodeDecodeError:
                data = json.loads(raw.decode("gb18030"))
            if isinstance(data, dict):
                profiles["configured"] = data
        except (ValueError, OSError):
            pass
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
                for key, value in con.execute("SELECT id, config FROM routers ORDER BY id"):
                    if key == "":
                        default = value
                    else:
                        _check_id(key)
                        if key in _RESERVED:
                            raise ValueError("个人配置占用了系统布线器标识")
                        profiles[key] = json.loads(value)
        except sqlite3.Error as exc:
            raise ValueError("无法读取本机布线器登记表，请检查个人目录") from exc
    if default == "configured":
        profiles.setdefault("configured", {})
    return default, profiles


def list_routers(home: Path) -> list[Row]:
    """列表不含可执行路径或参数，失联的外部程序不会影响其他选择。"""
    default, profiles = _profiles(home.resolve())
    result = []
    for key, profile in profiles.items():
        try:
            _check_profile(profile)
        except (OSError, ValueError):
            result.append(
                dict(
                    id=key,
                    name="配置不可用",
                    engine="unavailable",
                    default=key == default,
                    version="",
                    supports_pours=False,
                )
            )
            continue
        engine = profile["engine"]
        if engine == "grid":
            name, version = GRID_NAME, GRID_VERSION
        elif engine == "trouting":
            name, version = "Trouting", TROUTING_REV
        else:
            name, version = profile["name"], profile["version"]
        result.append(
            dict(
                id=key,
                engine=engine,
                name=name,
                version=version,
                default=key == default,
                supports_pours=engine == "trouting"
                or (engine == "process" and profile.get("supports_pours") is True),
            )
        )
    return result


def resolve_router(home: Path, router_id: str = "") -> Row:
    """从本机配置读取真实参数。未知标识或默认配置失联时不改用其他程序。"""
    default, profiles = _profiles(home.resolve())
    key = default if router_id == "" else router_id
    _check_id(key)
    if key == "configured" and not profiles.get(key):
        raise ValueError(f"无法读取 {_ENV} 指定的布线器，请检查配置或另选布线器")
    if key not in profiles:
        raise ValueError("未登记该布线器，请刷新列表或运行 routers")
    profile = profiles[key]
    _check_profile(profile)
    return profile


def manage_router(home: Path, router_id: str, action: str, profile: Row | None = None) -> None:
    """只在明确的本机命令中修改独立登记表，移除登记不删除任何程序。"""
    _check_id(router_id)
    if action not in {"add", "replace", "remove", "default"}:
        raise ValueError("未知布线器操作")
    if action != "default" and router_id.casefold() in _RESERVED:
        raise ValueError("grid 与 configured 为保留标识，请给自定义版本另取标识")
    if action in {"add", "replace"}:
        if not profile:
            raise ValueError("请提供受信任的布线器配置")
        _check_profile(profile)
        if profile["engine"] == "trouting":
            profile = dict(profile)
            for field in ("python", "root"):
                profile[field] = str(Path(profile[field]).absolute())
    if action == "default":
        resolve_router(home, router_id)
    home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / _DB)) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS routers (id TEXT PRIMARY KEY, config TEXT NOT NULL)"
        )
        con.execute("BEGIN IMMEDIATE")
        exists = con.execute("SELECT 1 FROM routers WHERE id=?", (router_id,)).fetchone()
        if action == "add" and exists:
            raise ValueError("标识已存在。明确替换时使用 --replace")
        if action != "add" and router_id not in _RESERVED and not exists:
            raise ValueError("未登记该布线器")
        if action == "remove":
            con.execute("DELETE FROM routers WHERE id=?", (router_id,))
            con.execute("UPDATE routers SET config='grid' WHERE id='' AND config=?", (router_id,))
        elif action == "default":
            con.execute("INSERT OR REPLACE INTO routers VALUES ('', ?)", (router_id,))
        else:
            con.execute(
                "INSERT OR REPLACE INTO routers VALUES (?, ?)", (router_id, compact(profile))
            )


def export_grid(directory: Path) -> None:
    """导出到新目录或空目录。保留内置版本，不自动注册可编辑副本。"""
    directory.mkdir(exist_ok=True, parents=True)
    if any(directory.iterdir()):
        raise ValueError("导出目录不为空，请另选新目录")
    source = Path(__file__).with_name("grid_router.py").read_bytes()
    script = directory.resolve() / "grid_router.py"
    with script.open("xb") as stream:
        stream.write(source)
    save_json(
        directory / "router.json",
        {
            "engine": "process",
            "name": f"{GRID_NAME} 自定义",
            "version": f"{GRID_VERSION}.local",
            "argv": [sys.executable, "-I", "-B", str(script)],
            "supports_pours": False,
        },
    )
