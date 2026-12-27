"""个人目录中的按库、按来源记录。只改变检索可见性和补料建议，保留原始图板。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import local_bindings
from .local_skill import get, put

Row = dict[str, Any]


def checked_proposals(parts: list[Row], values: Any) -> Row:
    """只接受原件没有具体料号的位号。建议不能借补料改值、改封装、加器件。"""
    targets = {
        p["source_designator"]: p for p in parts if not p.get("supplier_part") and not p.get("mpn")
    }
    if not isinstance(values, dict) or not targets or set(values) != set(targets):
        raise ValueError("补料建议必须与待补位号一一对应，不能覆盖已有物料")
    clean: Row = {}
    for ref, item in values.items():
        keys = {"supplier_part", "mpn", "value", "package", "note"}
        if (
            not isinstance(item, dict)
            or set(item) - keys
            or any(
                not isinstance(v, str) or not v.isprintable() or len(v) > 512 for v in item.values()
            )
        ):
            raise ValueError(f"{ref} 补料建议字段无效")
        spec = {k: v.strip() for k, v in item.items()}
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


def require_active(home: Path, candidate: Row) -> None:
    """不让删除前保存的检索编号重新选中回收站内容。"""
    key = candidate.get("candidate_id") or candidate.get("id")
    if not isinstance(key, str) or not key.startswith("card-") or not candidate.get("library_id"):
        return
    from .module_catalog import _root

    marker = local_bindings.bound_library(home)
    if marker["library_id"] != candidate["library_id"]:
        raise ValueError("历史库绑定已变化，请重新检索")
    if read_note(_root(home, marker), marker["library_id"], key).get("trashed"):
        raise ValueError("该来源已在回收站，请先恢复或重新检索")


def update_note(
    home: Path,
    library_id: str,
    key: str,
    *,
    trash: bool | None = None,
    proposals: Row | None = None,
) -> Row:
    from .module_catalog import _root, list_cards

    if (trash is None) == (proposals is None):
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
        else:
            if note["trashed"] or not proposals or set(proposals) != set(card["missing_materials"]):
                raise ValueError("来源或待补位号已变化，未保存补料建议")
            note["material_proposals"] = proposals
        note["changed_at"] = datetime.now(UTC).isoformat()
        if marker != local_bindings.bound_library(home):
            raise ValueError("绑定库已变化，请重新核对来源")
        path.parent.mkdir(parents=True, exist_ok=True)
        put(_file(base, key), note)
        if read_note(base, library_id, key) != note:
            raise ValueError("个人目录回读不一致，请刷新后核对")
        return dict(ok=True, id=key, title=card["title"], trashed=note["trashed"])
