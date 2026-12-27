"""规范化摘要与计划哈希计算工具（固定口径，供全模块与 SafeExecutor 共同复用）。"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from typing import Any

from pydantic import BaseModel

# 几何数值格式化精度：0.0001 mil（四位小数，消除浮点尾数与 -0.0 差异）。
GEOMETRY_QUANTUM = Decimal("0.0001")

# 默认不参与规范哈希计算的运行时/自引用/展示字段。
DEFAULT_HASH_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {
        "plan_hash",
        "graph_digest",
        "partition_digest",
        "captured_at",
        "verified_at",
        "started_at",
        "finished_at",
        "approved_at",
        "display_path",
        "report_html_path",
    }
)

# 明确属于集合语义（与顺序无关）的字段名；operations 等执行序列严禁列入此集合。
DEFAULT_UNORDERED_LIST_FIELDS: frozenset[str] = frozenset(
    {
        "untouched_component_ids",
        "protected_targets",
        "shared_component_ids",
        "unassigned_component_ids",
        "extracted_component_ids",
        "local_routing_whitelist_nets",
        "preserved_constraints",
        "protected_shared_resources",
        "anchor_component_ids",
        "member_component_ids",
        "internal_nets",
        "boundary_nets",
        "candidate_module_ids",
        "connected_internal_pins",
        "connected_external_components",
        "all_physical_component_ids",
    }
)


def _format_float(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError(f"规范化哈希拒绝非有限浮点数: {value!r}")
    quantized = Decimal(str(value)).quantize(GEOMETRY_QUANTUM)
    if quantized == 0:
        quantized = Decimal("0.0000")
    return format(quantized, "f")


def _normalize(
    value: Any,
    *,
    field_name: str | None,
    exclude_fields: frozenset[str],
    unordered_fields: frozenset[str],
) -> Any:
    if isinstance(value, BaseModel):
        raw = value.model_dump(mode="python")
        return _normalize(
            raw,
            field_name=field_name,
            exclude_fields=exclude_fields,
            unordered_fields=unordered_fields,
        )
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return _format_float(value)
    if isinstance(value, Decimal):
        return format(value.quantize(GEOMETRY_QUANTUM), "f")
    if isinstance(value, Mapping):
        normalized_dict: dict[str, Any] = {}
        for key in sorted(value.keys(), key=str):
            str_key = str(key)
            if str_key in exclude_fields:
                continue
            normalized_dict[str_key] = _normalize(
                value[key],
                field_name=str_key,
                exclude_fields=exclude_fields,
                unordered_fields=unordered_fields,
            )
        return normalized_dict
    if isinstance(value, (set, frozenset)):
        items = [
            _normalize(
                item,
                field_name=None,
                exclude_fields=exclude_fields,
                unordered_fields=unordered_fields,
            )
            for item in value
        ]
        return sorted(items, key=_sort_key)
    if isinstance(value, (list, tuple)):
        items = [
            _normalize(
                item,
                field_name=None,
                exclude_fields=exclude_fields,
                unordered_fields=unordered_fields,
            )
            for item in value
        ]
        if field_name in unordered_fields:
            return sorted(items, key=_sort_key)
        return items
    raise TypeError(f"规范化哈希不支持的数据类型: {type(value).__name__}")


def _sort_key(item: Any) -> str:
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_json(
    data: BaseModel | Mapping[str, Any],
    *,
    exclude_fields: frozenset[str] = DEFAULT_HASH_EXCLUDED_FIELDS,
    unordered_fields: frozenset[str] = DEFAULT_UNORDERED_LIST_FIELDS,
) -> str:
    """将契约对象转换为确定性规范 JSON 字符串（操作序列严格保序）。"""
    normalized = _normalize(
        data,
        field_name=None,
        exclude_fields=exclude_fields,
        unordered_fields=unordered_fields,
    )
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_digest(
    data: BaseModel | Mapping[str, Any],
    *,
    exclude_fields: frozenset[str] = DEFAULT_HASH_EXCLUDED_FIELDS,
    unordered_fields: frozenset[str] = DEFAULT_UNORDERED_LIST_FIELDS,
) -> str:
    """计算规范化 SHA-256 十六进制摘要（小写 64 位）。"""
    encoded = canonical_json(
        data,
        exclude_fields=exclude_fields,
        unordered_fields=unordered_fields,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()
