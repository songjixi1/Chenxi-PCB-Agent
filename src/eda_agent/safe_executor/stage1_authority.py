"""本地 Skill 使用的工程校验与布局支持。"""

import json
from typing import Any


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf8")


def _unique(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(fields)
    if len(fields) != len(result):
        raise ValueError("文档含重复字段")
    return result


def _parse(raw: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    except (UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError("审批或计划 JSON 非法") from exc
    if not isinstance(doc, dict):
        raise ValueError("需要 JSON 对象")
    return doc
