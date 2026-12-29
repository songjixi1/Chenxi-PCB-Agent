"""独立核对保留件、图板参数、改值物料和新增件的指定订货号。"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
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
    "val": "PCB 参数",
    "schematic_values": "原理图参数",
}
_MATERIAL = ("Manufacturer", "Manufacturer Part", "Supplier Part", "Supplier Footprint")
MATERIAL_KEYS = {
    "mpn": "Manufacturer Part",
    "supplier_part": "Supplier Part",
    "manufacturer": "Manufacturer",
}
_SCALE = {"": 0, "R": 0, "k": 3, "K": 3, "M": 6, "G": 9, "m": -3, "u": -6, "n": -9, "p": -12}


def _quantity(value: str) -> tuple[str, Decimal] | None:
    text = value.replace("µ", "u").replace("μ", "u")
    embedded = re.fullmatch(r"(\d+)([RkKMGmunp])(\d+)(Ω|F|H)?", text)
    if embedded:
        whole, prefix, fraction, unit = embedded.groups()
        number = f"{whole}.{fraction}"
    else:
        match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)\s*([RkKMGmunp]?)(Ω|F|H)?", text)
        if not match:
            return None
        number, prefix, unit = match.groups()
    return unit or "Ω", Decimal(number).scaleb(_SCALE[prefix])


def equivalent_value(left: str, right: str) -> bool:
    left, right = left.strip(), right.strip()
    if left == right:
        return True
    parsed = _quantity(left)
    return parsed is not None and parsed == _quantity(right)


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
    if expected is None or (
        isinstance(expected, dict)
        and any("val" not in part or "schematic_values" not in part for part in expected.values())
    ):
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


def _material_reason(edit: Row, old: Row, actual: Row) -> str:
    if equivalent_value(edit["before"], edit["after"]):
        if old != actual:
            return "等值标注的物料属性发生变化"
        for field, key in MATERIAL_KEYS.items():
            if edit.get(field) and {s.casefold() for s in actual.get(key, [])} != {
                edit[field].casefold()
            }:
                return f"等值标注的 {key} 与指定目标不符"
        return ""
    for key in ("Manufacturer Part", "Supplier Part"):
        previous = {s.casefold() for s in old.get(key, [])}
        observed = {s.casefold() for s in actual.get(key, [])}
        if previous & observed:
            return "仍保留改前型号或订货号"
        if not observed and previous:
            return f"缺少物料属性 {key}"
    if not actual.get("Manufacturer Part") and not actual.get("Supplier Part"):
        return "缺少型号和订货号"
    if not (edit.get("mpn") or edit.get("supplier_part")):
        return "未指定新型号或订货号"
    for field, key in MATERIAL_KEYS.items():
        observed = {s.casefold() for s in actual.get(key, [])}
        if edit.get(field) and observed != {edit[field].casefold()}:
            return f"{key} 缺失或与目标不符"
        if len(observed) > 1:
            return f"多个来源的 {key} 冲突"
    return ""


def check_value_edits(
    edits: list[Row], expected: Row, current: Row, *, planning: bool = False
) -> Row:
    """规划核查改前条件，验收核查改后实值。物料只依据归档证据与显式目标判定。"""
    records: list[Row] = []
    warnings: list[Row] = []
    graph_diffs: list[Row] = []
    for edit in edits:
        ref = edit["designator"]
        part = current.get(ref, {})
        pcb = part.get("val") or ""
        sch = part.get("schematic_values") or []
        target = edit["before" if planning else "after"]
        consistent = bool(sch and pcb) and all(equivalent_value(v, pcb) for v in sch)
        electrical = (
            bool(pcb and sch)
            and equivalent_value(pcb, target)
            and all(equivalent_value(v, target) for v in sch)
        )
        if not consistent:
            graph_diffs.append(
                dict(designator=ref, issue="图板参数不一致或缺失", schematic=sch, pcb=pcb)
            )
        old = expected.get(ref, {}).get("part_identity", {})
        actual = part.get("part_identity", {})
        reason = _material_reason(edit, old, actual)
        if reason:
            warnings.append(
                dict(
                    designator=ref,
                    before=edit["before"],
                    after=edit["after"],
                    original_material=old,
                    actual_material=actual,
                    target_material={k: edit[k] for k in MATERIAL_KEYS if edit.get(k)},
                    reason=f"{ref} 物料尚待确认：{reason}",
                )
            )
        records.append(
            dict(
                edit,
                electrical_passed=electrical,
                schematic_pcb_consistent=consistent,
                pcb_value=pcb,
                schematic_values=sch,
                equivalent=equivalent_value(edit["before"], edit["after"]),
                material_reason=reason,
                material_status="pending" if reason else "matched",
                material_confirmed=not reason,
                material_confirmation_required=bool(reason),
            )
        )
    return dict(
        value_edits=records,
        electrical_passed=all(r["electrical_passed"] for r in records),
        schematic_pcb_consistent=not graph_diffs,
        graph_board_value_diffs=graph_diffs,
        material_status="pending" if warnings else "matched",
        material_confirmed=not warnings,
        material_confirmation_required=bool(warnings),
        material_warnings=warnings,
        pending_material_confirmations=warnings,
    )


def check_components(plan: Row, board: Row) -> Row:
    expected = _baseline(plan)
    current = {p["des"]: _snapshot(p) for p in board["components"]}
    edits = plan.get("value_edits") or []
    edited = {e["designator"] for e in edits}
    checks = check_value_edits(edits, expected or {}, current)
    if expected is None:
        checks.update(material_confirmed=False, material_status="unknown")
        return dict(
            **checks,
            components_checked=False,
            untouched_passed=False,
            component_diffs=[
                dict(issue="MISSING_BASELINE", message="缺少可信的保留件基线，无法核对位姿和物料")
            ],
        )
    parts = board["components"]
    counts = Counter(p["des"] for p in parts)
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
                if ref in edited:
                    if key in ("val", "schematic_values"):
                        continue
                    if key == "part_identity":
                        # 允许显式换料，封装仍受保护。
                        key_fp = "Supplier Footprint"
                        if actual[key].get(key_fp) == stored[key].get(key_fp):
                            continue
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
    untouched = not any(
        d["designator"] in expected and d["designator"] not in edited for d in diffs
    )
    return dict(
        **checks,
        untouched_passed=untouched,
        components_checked=True,
        kept_checked=len(expected),
        specified_supplier_count=sum(bool(v) for v in added.values()),
        component_diffs=diffs,
    )
