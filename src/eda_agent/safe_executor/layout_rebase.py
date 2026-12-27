"""已登记工作工程的显式重排。仅接受夹在两次受控读取之间的布局差异。"""

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.records import Atom, Document

from .historical_source import _archive_host
from .stage1_ledger import digest

Row = dict[str, Any]


def _without(data: Mapping[str, object], fields: set[str]) -> Row:
    return {k: v for k, v in data.items() if k not in fields}


def _check_fields(old: Atom, new: Atom, allowed: set[str]) -> set[str]:
    a, b = old.data, new.data
    if (
        dict(old.header) != dict(new.header)
        or a.keys() != b.keys()
        or _without(a, allowed) != _without(b, allowed)
    ):
        raise ValueError(f"重排范围外的记录发生变化 {old.kind} {old.local_id}")
    changed = {k for k in allowed if a.get(k) != b.get(k)}
    if not changed:
        raise ValueError("记录摘要变化但无法归因到位姿")
    for field in changed:
        if field == "zIndex":
            if type(a[field]) is not int or type(b[field]) is not int or b[field] != -1:
                raise ValueError("属性显示顺序变化不符合原生重排记录")
        elif any(
            type(x) not in (int, float) or not math.isfinite(float(str(x)))
            for x in (a[field], b[field])
        ):
            raise ValueError("重排位姿缺少有效数字")
    return changed


def _check_documents(
    before: tuple[Document, ...], after: tuple[Document, ...], pcb: str, eligible: dict[str, str]
) -> int:
    docs = {(d.kind, d.uuid): d for d in after}
    if (
        len(docs) != len(before)
        or len(docs) != len(after)
        or ("PCB", pcb) not in docs
        or len({(d.kind, d.uuid) for d in before}) != len(before)
    ):
        raise ValueError("重排工程的文档数量或身份不唯一")
    reset: dict[str, set[str]] = {}
    shifted: set[str] = set()
    for doc in before:
        current = docs.get((doc.kind, doc.uuid))
        meta = {"client", "updateTime", "version"}
        if (
            not current
            or current.head.header != doc.head.header
            or _without(current.head.data, meta) != _without(doc.head.data, meta)
            or [r.content_hash for r in doc.tombstones]
            != [r.content_hash for r in current.tombstones]
        ):
            raise ValueError("重排工程的文档身份、属性或删除历史发生变化")
        items = {(r.kind, r.local_id): r for r in current.records}
        if (
            len(items) != len(doc.records)
            or len(items) != len(current.records)
            or len({(r.kind, r.local_id) for r in doc.records}) != len(items)
        ):
            raise ValueError("重排记录数量或身份异常")
        for old in doc.records:
            new = items.get((old.kind, old.local_id))
            if new and new.content_hash == old.content_hash:
                continue
            if (
                not new
                or doc.kind != "PCB"
                or doc.uuid != pcb
                or old.data.get("locked") is not False
            ):
                raise ValueError(f"重排以外的设计记录变化 {doc.kind} {old.kind} {old.local_id}")
            if old.kind == "COMPONENT" and old.local_id in eligible:
                _check_fields(old, new, {"x", "y", "angle"})
                shifted.add(old.local_id)
                continue
            pid = str(old.data.get("parentId", ""))
            key = old.data.get("key")
            if old.kind != "ATTR" or pid not in eligible or key not in ("Designator", "Footprint"):
                raise ValueError(f"禁止重排时修改 {old.kind} {old.local_id}")
            allowed = {"zIndex"}
            if key == "Designator" and old.local_id == eligible[pid]:
                allowed.update(("x", "y", "angle"))
            elif key != "Footprint" or old.data.get("valueVisible") is not False:
                raise ValueError("属性并非该器件的位号或隐藏封装标注")
            if "zIndex" in _check_fields(old, new, allowed):
                reset.setdefault(pid, set()).add(str(key))
    # 原生编辑器移动器件会成对重置位号与隐藏封装标注的显示顺序，不能改封装值。
    if any(
        pid not in shifted or keys != {"Designator", "Footprint"} for pid, keys in reset.items()
    ):
        raise ValueError("显示顺序重置与器件移动不对应")
    return len(reset)


def verify_relayout(previous: Path, source: Path, old: Row, fresh: Row, layout: Row) -> Row:
    def indexed(board: Row) -> Row:
        rows = {p["uid"]: p for p in board["components"]}
        if not rows or not all(rows) or len(rows) != len(board["components"]):
            raise ValueError("现场重排需要唯一器件身份")
        return rows

    first, second = indexed(old), indexed(fresh)
    if first.keys() != second.keys() or old["project_uuid"] != fresh["project_uuid"]:
        raise ValueError("现场重排的工程或器件身份发生变化")
    fixed = set(layout["options"].get("fixed_designators") or ())
    eligible: dict[str, str] = {}
    moved, silks = [], []
    for uid, part in sorted(first.items()):
        current = second[uid]
        if part == current:
            continue
        name = part["des"]
        if part["locked"] is not False or name in fixed or name not in layout["draft_poses"]:
            raise ValueError(f"受保护器件已变化 {name}")
        if _without(part, {"x", "y", "ang", "silkscreen"}) != _without(
            current, {"x", "y", "ang", "silkscreen"}
        ):
            raise ValueError(f"重排器件的非位姿属性发生变化 {name}")
        silk = part.get("silkscreen") or {}
        other = current.get("silkscreen") or {}
        geometry = {"x", "y", "angle", "local_dx", "local_dy", "local_angle_offset"}
        if _without(silk, geometry) != _without(other, geometry):
            raise ValueError(f"位号内容、可见性、图层或样式发生变化 {name}")
        eligible[part["pid"]] = silk.get("attr_id", "")
        if any(part[k] != current[k] for k in ("x", "y", "ang")):
            moved.append(name)
        if silk != other:
            silks.append(name)
    a, b = _archive_host(previous), _archive_host(source)
    if a.archive_sha256 != old["archive_sha256"] or b.archive_sha256 != fresh["archive_sha256"]:
        raise ValueError("重排核对期间源归档已变化")
    resets = _check_documents(a.documents, b.documents, old["pcb_doc_uuid"], eligible)
    return dict(
        moved=moved,
        silks=silks,
        display_order_resets=resets,
        before_sha256=digest(old["components"]),
        current_sha256=digest(fresh["components"]),
    )
