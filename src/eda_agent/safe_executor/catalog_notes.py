"""个人目录中的按库、按来源记录。只改变检索可见性和补料建议，保留原始图板。"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import local_bindings
from .local_skill import get, put

Row = dict[str, Any]


def material_warnings(applied_materials: Row) -> list[Row]:
    """只提示所选原生品名里的停产标记，不能据此推断其他器件在产或有货。"""
    warnings: list[Row] = []
    for ref, item in applied_materials.items():
        name = item.get("part_name") or item.get("LCSC Part Name")
        if not isinstance(name, str):
            continue
        for match in re.finditer(
            r"停产|(?<![a-z0-9])(?:EOL|end[ -]of[ -]life|discontinued|obsolete)(?![a-z0-9])",
            name,
            re.IGNORECASE,
        ):
            if re.search(r"(?:[非未无不]|\bnot|\bnon)[ -]*$", name[: match.start()], re.IGNORECASE):
                continue
            warnings.append(
                dict(
                    source_designator=ref,
                    targets=item.get("targets", []),
                    part_name=name,
                    manufacturer=item.get("manufacturer", ""),
                    mpn=item.get("mpn", ""),
                    supplier_part=item.get("supplier_part", ""),
                    warning=f"原生品名含“{match.group()}”，建议用嘉立创 CLI 继续选料，若沿用请在 note 说明理由。",
                )
            )
            break
    return warnings


def _ratings(value: Any, original: str, ref: str) -> Row:
    text = {"role", "evidence", "footprint_variant"}
    numeric = {"voltage_rating_v", "power_rating_w", "tolerance_pct"}
    if (
        not isinstance(value, dict)
        or not {"role", "evidence"} <= value.keys()
        or value.keys() - text - numeric
    ):
        raise ValueError("物料约束须注明用途 role 和证据 evidence")
    for key, item in value.items():
        if key in text:
            if (
                not isinstance(item, str)
                or not item.strip()
                or not item.isprintable()
                or len(item) > 512
            ):
                raise ValueError(f"物料约束 {key} 无效")
        elif (
            type(item) not in (float, int)
            or not math.isfinite(item)
            or item <= 0
            or (key == "tolerance_pct" and item > 100)
        ):
            raise ValueError(f"物料额定值或精度 {key} 无效")
    # 只核对原值中独立列出的额定值，不把器件型号、工作电压或端口名当成限值。
    fields = {
        "%": "tolerance_pct",
        "W": "power_rating_w",
        "mW": "power_rating_w",
        "V": "voltage_rating_v",
    }
    for amount, unit in re.findall(
        r"(?:^|\s)(?:±|\+/-)?(\d+(?:\.\d+)?)\s*(mW|W|V|%)(?=\s|$)", original
    ):
        key = fields[unit]
        limit = float(amount) / (1000 if unit == "mW" else 1)
        if key in value and (value[key] > limit if unit == "%" else value[key] < limit):
            raise ValueError(f"{ref} 补料额定值或精度低于原件标注的 {amount}{unit}")
    return dict(value)


def checked_proposals(parts: list[Row], values: Any) -> Row:
    """只接受原件没有具体料号的位号。建议不能借补料改值、改封装、加器件。"""
    targets = {
        p["source_designator"]: p for p in parts if not p.get("supplier_part") and not p.get("mpn")
    }
    if not isinstance(values, dict) or not targets or set(values) != set(targets):
        raise ValueError("补料建议必须与待补位号一一对应，不能覆盖已有物料")
    keys = {
        "supplier_part",
        "mpn",
        "value",
        "package",
        "note",
        "constraints",
        "part_name",
        "manufacturer",
        "evidence",
    }
    clean: Row = {}
    for ref, item in values.items():
        if (
            not isinstance(item, dict)
            or set(item) - keys
            or any(
                not isinstance(v, str) or not v.isprintable() or len(v) > 512
                for k, v in item.items()
                if k != "constraints"
            )
        ):
            raise ValueError(f"{ref} 补料建议字段无效")
        spec: Row = {k: v.strip() for k, v in item.items() if k != "constraints"}
        if "constraints" in item:
            spec["constraints"] = _ratings(
                item["constraints"], str(targets[ref].get("value") or ""), ref
            )
        if not spec.get("mpn") or not re.fullmatch(r"C[1-9][0-9]*", spec.get("supplier_part", "")):
            raise ValueError(f"{ref} 需要具体型号及立创订货号")
        for field in ("value", "package"):
            original = str(targets[ref].get(field) or "").strip()
            if not original or original != spec.get(field):
                raise ValueError(f"{ref} 的原值、封装缺失或与建议不符，请单独核实")
        clean[ref] = spec
    return clean


def _file(base: Path, key: str) -> Path:
    if not isinstance(key, str) or not re.fullmatch(r"card-[a-z0-9-]{1,96}", key):
        raise ValueError("卡片编号无效")
    target = base / "card_notes" / (key + ".json")
    if target.resolve() != target or target.is_symlink():
        raise ValueError("历史卡片状态目录不能重定向")
    return target


def read_note(base: Path, library_id: str, key: str) -> Row:
    path = _file(base, key)
    if not path.exists():
        return {}
    if path.stat().st_size > 2 << 20:
        raise ValueError("卡片状态文件过大")
    data = get(path)
    if (
        not isinstance(data, dict)
        or data.get("library_id") != library_id
        or data.get("id") != key
        or type(data.get("trashed")) is not bool
        or not isinstance(data.get("material_proposals", {}), dict)
        or not isinstance(data.get("reuse_constraints", {}), dict)
    ):
        raise ValueError("历史卡片状态与当前库不一致，请核对个人目录")
    return data


def annotate(base: Path, card: Row) -> Row:
    note = read_note(base, card["library_id"], card["id"])
    if note.get("trashed"):
        card["trashed"] = True
        card["trashed_at"] = note.get("changed_at")
    proposals = note.get("material_proposals")
    if proposals and set(proposals) == set(card.get("missing_materials", [])):
        card["material_proposals"] = proposals
    if note.get("reuse_constraints"):
        if note.get("constraint_source") != card.get("source_sha256"):
            # 单个旧版本约束不能阻断整库检索。派生时仍按实际图板版本校验。
            card["constraints_stale"] = True
        else:
            card["reuse_constraints"] = note["reuse_constraints"]
    return card


def visible_index(index: Row, cards: list[Row]) -> tuple[Row, set[str], set[tuple[str, int]]]:
    """跳过已移除的定义页和宿主镜像。混合页仍可分卡检索其他来源。"""
    removed = [c for c in cards if c.get("trashed") and c["library_id"] == index["library_id"]]
    masters = {(c["module_id"], c["revision"]) for c in removed if c["source_type"] == "STANDALONE"}
    pages = {c["page"] for c in removed if c["source_type"] == "NATIVE_LIBRARY_PAGE"}
    if not pages:
        return index, pages, masters
    affected = [m for m in index["modules"] if m["page"] in pages and m.get("definition")]
    names = {m["board"] for m in affected}
    pages.update(m["instance_page"] for m in affected if m.get("instance_page"))
    for mod in index["modules"]:
        if not mod.get("definition") and any(
            (p.get("attrs") or {}).get("Reuse Block") in names for p in mod.get("parts", [])
        ):
            pages.add(mod["page"])
    return (
        dict(index, modules=[m for m in index["modules"] if m["page"] not in pages]),
        pages,
        masters,
    )


def require_active(home: Path, candidate: Row) -> Row:
    """不让删除前保存的检索编号重新选中回收站内容。"""
    key = candidate.get("candidate_id") or candidate.get("id")
    if not isinstance(key, str) or not key.startswith("card-") or not candidate.get("library_id"):
        return {}
    from .module_catalog import _root

    marker = local_bindings.bound_library(home)
    if marker["library_id"] != candidate["library_id"]:
        raise ValueError("历史库绑定已变化，请重新检索")
    note = read_note(_root(home, marker), marker["library_id"], key)
    if note.get("trashed"):
        raise ValueError("该来源已在回收站，请先恢复或重新检索")
    return note


def update_note(
    home: Path,
    library_id: str,
    key: str,
    *,
    trash: bool | None = None,
    proposals: Row | None = None,
    constraints: Row | None = None,
    source_sha256: str | None = None,
) -> Row:
    from .module_catalog import _root, list_cards

    if (trash is None) == (proposals is None and constraints is None):
        raise ValueError("每次只允许更新一种卡片状态")
    with local_bindings.selection_lock(home):
        marker = local_bindings.bound_library(home)
        if marker["library_id"] != library_id:
            raise ValueError("绑定库已变化，请刷新历史模块")
        base = _root(home, marker)
        path = _file(base, key)
        matches = [
            c
            for c in list_cards(home, include_trashed=True)
            if c["id"] == key and c["library_id"] == library_id
        ]
        if len(matches) != 1:
            raise ValueError("未找到唯一来源，卡片可能已变化，请刷新")
        card = matches[0]
        note = read_note(base, library_id, key) or dict(
            id=key, library_id=library_id, trashed=False
        )
        if trash is not None:
            if note["trashed"] == trash:
                raise ValueError("该来源状态已变化，请刷新历史模块")
            note["trashed"] = trash
        if proposals is not None:
            if note["trashed"] or not proposals or set(proposals) != set(card["missing_materials"]):
                raise ValueError("来源或待补位号已变化，未保存补料建议")
            note["material_proposals"] = proposals
        if constraints is not None:
            if (
                note["trashed"]
                or not constraints
                or not source_sha256
                or card.get("source_sha256") != source_sha256
            ):
                raise ValueError("历史卡片版本已变化，未保存约束")
            note.update(reuse_constraints=constraints, constraint_source=source_sha256)
        note["changed_at"] = datetime.now(UTC).isoformat()
        if marker != local_bindings.bound_library(home):
            raise ValueError("绑定库已变化，请重新核对来源")
        path.parent.mkdir(parents=True, exist_ok=True)
        put(_file(base, key), note)
        if read_note(base, library_id, key) != note:
            raise ValueError("个人目录回读不一致，请刷新后核对")
        return dict(ok=True, id=key, title=card["title"], trashed=note["trashed"])
