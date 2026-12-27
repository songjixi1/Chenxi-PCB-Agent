"""独立核对改版前后的非目标器件和新增件的指定订货号。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from eda_agent.historical_assets.project_parser import parse_layout_board

Row = dict[str, Any]

_FIELDS = {
    "uid": "器件身份",
    "fp_uuid": "封装",
    "x": "横坐标",
    "y": "纵坐标",
    "ang": "角度",
    "side": "板面",
    "locked": "锁定状态",
    "part_identity": "物料属性",
}
_MATERIAL = ("Manufacturer", "Manufacturer Part", "Supplier Part", "Supplier Footprint")


def _snapshot(part: Row) -> Row:
    fields = {key: part.get(key) for key in _FIELDS}
    material = part.get("part_identity") or {}
    # 不依赖资料链接或实例、图页、库中属性的返回次序。保留不同来源间的矛盾。
    fields["part_identity"] = {
        key: sorted({str(s).strip() for s in material[key] if str(s).strip()})
        for key in _MATERIAL
        if material.get(key)
    }
    if fields["ang"] is not None:
        fields["ang"] = float(fields["ang"]) % 360
    return fields


def protected_parts(board: Row, keep: list[str]) -> Row:
    """每件仅留一份改前事实，不给每个引脚重复附上物料和位姿。"""
    refs = set(keep)
    return {c["des"]: _snapshot(c) for c in board["components"] if c["des"] in refs}


def _baseline(plan: Row) -> Row | None:
    expected = plan.get("protected_parts")
    if expected is None:
        # 兼容旧回执，只接受与原计划摘要相符的改前归档。
        source = Path(plan.get("source_archive") or "")
        if not source.is_file():
            return None
        board = parse_layout_board(source)
        if board["archive_sha256"] != plan.get("archive_sha256"):
            return None
        expected = protected_parts(board, plan["keep_components"])
    if not isinstance(expected, dict) or set(expected) != set(plan["keep_components"]):
        return None
    return expected


def check_components(plan: Row, board: Row) -> Row:
    expected = _baseline(plan)
    if expected is None:
        return dict(
            components_checked=False,
            component_diffs=[
                dict(issue="MISSING_BASELINE", message="缺少可信的保留件基线，无法核对位姿和物料")
            ],
        )
    parts = board["components"]
    counts = Counter(p["des"] for p in parts)
    current = {p["des"]: _snapshot(p) for p in parts}
    added = {
        row["designator"]: str(row.get("supplier_part") or "").strip()
        for row in (plan.get("add_blueprint") or {}).get("components") or []
    }
    diffs: list[Row] = []
    for ref in sorted(set(current) | set(expected) | set(added)):
        wanted = int(ref in expected or ref in added)
        if counts[ref] != wanted:
            diffs.append(
                dict(
                    designator=ref,
                    issue="COMPONENT_COUNT_MISMATCH",
                    expected=wanted,
                    actual=counts[ref],
                )
            )
            continue
        actual = current[ref]
        if ref in expected:
            stored = expected[ref]
            for key, label in _FIELDS.items():
                if key not in stored or actual[key] != stored[key]:
                    diffs.append(
                        dict(
                            designator=ref,
                            field=key,
                            issue="KEPT_COMPONENT_CHANGED",
                            message=f"{ref} 的{label}变化",
                            expected=stored.get(key),
                            actual=actual[key],
                        )
                    )
        elif added[ref]:
            observed = actual["part_identity"].get("Supplier Part", [])
            if {s.casefold() for s in observed} != {added[ref].casefold()}:
                diffs.append(
                    dict(
                        designator=ref,
                        field="Supplier Part",
                        issue="SUPPLIER_PART_MISMATCH",
                        message=f"{ref} 的订货号缺失、冲突或与计划不符",
                        expected=added[ref],
                        actual=observed,
                    )
                )
    return dict(
        components_checked=True,
        kept_checked=len(expected),
        specified_supplier_count=sum(bool(v) for v in added.values()),
        component_diffs=diffs,
    )
