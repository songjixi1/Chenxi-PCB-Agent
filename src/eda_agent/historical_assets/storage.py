"""本地轻量级资产库存储：原子写 JSON、可读路径与安全标识。"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def ensure_safe_name(value: str) -> str:
    """资产/计划标识只允许安全字符，防止库内路径穿越。"""
    if not value or not _SAFE_NAME.match(value) or value in (".", ".."):
        raise ValueError(f"非法的库内文件名：{value!r}")
    return value


def read_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def atomic_write_json(path: Path, payload: Any) -> None:
    """先写同目录临时文件再原子替换，避免半截 JSON 破坏资产库。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def utc_iso() -> str:
    return datetime.now(UTC).isoformat()


def library_layout(library_dir: Path) -> dict[str, Path]:
    """返回库内约定路径，便于 CLI、测试与报告统一。"""
    return {
        "root": library_dir,
        "projects": library_dir / "projects.json",
        "scan_cache": library_dir / "scan_cache.json",
        "manifest": library_dir / "asset_manifest.json",
        "assets": library_dir / "assets",
        "asset_history": library_dir / "asset_history",
        "mining_reports": library_dir / "mining_reports",
        "plans": library_dir / "plans",
        "extractions": library_dir / "extractions",
        "llm_audit": library_dir / "llm_audit.jsonl",
    }
