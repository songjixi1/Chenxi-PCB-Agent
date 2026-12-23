"""本地 Skill 使用的工程校验与布局支持。"""

from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path
from typing import Any

from .stage1_authority import _canonical

ROOT = Path(__file__).resolve().parents[3]

DB = ROOT / ".work" / "execution" / "journal.sqlite3"


def digest(value: object) -> str:
    return sha256(_canonical(value)).hexdigest()


def project(value: str, *, local: bool = False) -> str:
    if (
        local
        and isinstance(value, str)
        and re.fullmatch("[a-f0-9]{64}", value)
        and value.strip("0")
    ):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[a-fA-F0-9]{16}|[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})",
        value,
    ):
        raise ValueError("工程 UUID 缺失或不规范")
    return value.lower().replace("-", "")


def check_tickets(before: dict[str, Any], after: dict[str, Any]) -> None:
    """首次票号属于编辑器元数据，保存重开只允许移除已有记录的票号。"""
    first, second = before.get("first_tickets"), after.get("first_tickets")
    if (
        not isinstance(first, dict)
        or not isinstance(second, dict)
        or any(
            type(value) is not int or value < 0
            for data in (first, second)
            for value in data.values()
        )
        or any(first.get(key) != value for key, value in second.items())
    ):
        raise ValueError("首次票号缺证、增加或改变")


def expected_unrouted(drc: dict[str, Any]) -> bool:
    """未布线仅允许完整、已解释的 No Connection，不能省略或改写 DRC 结论。"""
    rows = drc.get("violations")
    return (
        drc.get("classification") == "UNROUTED_ONLY"
        and drc.get("complete") is True
        and drc.get("passed") is False
        and drc.get("expected_unrouted_no_connection") is True
        and isinstance(rows, list)
        and type(drc.get("total_count")) is int
        and drc["total_count"] == len(rows) > 0
        and all(isinstance(row, dict) and row.get("error_type") == "No Connection" for row in rows)
    )
