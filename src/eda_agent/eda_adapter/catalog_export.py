"""由已验收的单实例归档派生单板展示文件。原库与独立母版保持不变。"""

from __future__ import annotations

import json
import re
from hashlib import sha256
from io import BytesIO
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .cbb_archive import _serialize_atom_line
from .cbb_live import _copy_scope
from .cbb_sch_layout import _meta, verify_schematic_netlist_equivalence
from .offline import read_epro2
from .schematic import inspect_export

_LIMIT = 64 << 20


def _pack(raw: bytes, member: str, content: bytes, title: str) -> bytes:
    buf = BytesIO()
    with ZipFile(BytesIO(raw)) as src, ZipFile(buf, "w") as out:
        if (
            len(set(src.namelist())) != len(src.namelist())
            or sum(i.file_size for i in src.infolist()) > _LIMIT
        ):
            raise ValueError("重复文件或归档超限")
        meta = json.loads(src.read("project2.json"))
        if meta.get("cbb_project"):
            raise ValueError("禁止将母版本身作为展示板")
        meta["title"] = title
        for filename in src.namelist():
            if filename == member:
                data = content
            elif filename == "project2.json":
                data = json.dumps(meta, ensure_ascii=False).encode()
            elif filename.startswith("IMAGE/"):
                data = src.read(filename)
            else:
                raise ValueError("展示工程包含未知文件")
            out.writestr(ZipInfo(filename), data, compress_type=ZIP_DEFLATED)
    return buf.getvalue()


def single_board(
    raw: bytes, catalog: dict[str, Any], count: int, *, annotated: bool = False
) -> bytes:
    """仅在已识别的宿主中解除唯一母版链接，不按板名或文档顺序猜测。"""
    scope = _copy_scope(raw)
    ((symbol, binding),) = scope.definitions.items()
    host = scope.host
    if host["pageUuids"] != [catalog["page"]] or not count:
        raise ValueError("仅接受一个展示页")
    remove = {
        symbol,
        binding["boardUuid"],
        binding["schematicUuid"],
        binding["pcbDocUuid"],
        *binding["pageUuids"],
    }
    old, title = binding["boardName"], catalog["board_name"]
    snap = inspect_export(raw, max_bytes=_LIMIT)
    frames = {
        d.uuid for d in snap.documents if d.kind == "SYMBOL" and _meta(d).get("docType") == 20
    }
    frame_ids = {
        i.source.local_id
        for t in snap.sheets
        if t.document.uuid == catalog["page"]
        for i in t.instances
        if not i.designator and i.symbol in frames
    }
    stream = read_epro2(raw, max_bytes=_LIMIT)
    lines = stream.content.decode("utf8").splitlines(keepends=True)
    docs = sorted(snap.documents, key=lambda d: d.head.line)
    for i, doc in enumerate(docs):
        if doc.uuid in remove:
            stop = docs[i + 1].head.line - 1 if i + 1 < len(docs) else len(lines)
            for j in range(doc.head.line - 1, stop):
                lines[j] = ""
            continue
        links: set[str] = set()
        page = doc.uuid == catalog["page"]
        pcb = doc.uuid == host["pcbDocUuid"]
        for r in doc.records:
            data: dict[str, Any] = dict(r.data)
            if doc.uuid == host["boardUuid"] and r.kind == "META":
                data["title"] = title
            elif (
                page
                and r.kind == "ATTR"
                and data.get("parentId") in frame_ids
                and (
                    data.get("key") == "@Board Name"
                    or not annotated
                    and data.get("key") == "@Project Name"
                )
            ):
                data["value"] = title
            elif (
                page
                and r.kind == "GROUP"
                and re.fullmatch(re.escape(old) + r"(?:_\d+)?", str(data.get("title")))
            ):
                data["title"] = title
            elif page and r.kind == "ATTR" and data.get("key") == "Reuse Block":
                if data["value"] != old or data.get("valueVisible") or data.get("keyVisible"):
                    raise ValueError("复用属性有歧义或在图面上可见")
                links.add(data["parentId"])
                lines[r.line - 1] = ""
                continue
            elif pcb and r.kind == "COMPONENT":
                attrs = dict(data["attrs"])
                if attrs.pop("Reuse Block", None) != old:
                    raise ValueError("宿主 PCB 上存在其他来源的器件")
                links.add(r.local_id)
                data["attrs"] = attrs
            else:
                continue
            lines[r.line - 1] = _serialize_atom_line(dict(r.header), data)
        if page or pcb:
            members = {r.local_id for r in doc.records if r.kind == "COMPONENT"}
            if len(links) != count or links != members - (frame_ids if page else set()):
                raise ValueError("存在未确认归属的原生器件")
        if page and not annotated:
            records = doc.records
            style = next(r.data for r in records if r.kind == "TEXT")
            last = max(r.line for r in records) - 1
            ticket = max(int(str(r.header.get("ticket", 0))) for r in records)
            z = max(int(str(r.data.get("zIndex") or 0)) for r in records)
            for n, row in enumerate(catalog["rows"], 1):
                ident = sha256(f"{snap.archive_sha256}/catalog/{n}".encode()).hexdigest()[:16]
                lines[last] += _serialize_atom_line(
                    dict(type="TEXT", id=ident, ticket=ticket + n),
                    dict(
                        style,
                        x=row["x"],
                        y=-row["y"],
                        fontSize=row["size"],
                        fontWeight=row["bold"],
                        value=row["value"],
                        zIndex=z + n,
                    ),
                )
    content = "".join(lines)
    if any(key in content for key in [*remove, old, '"Reuse Block"']):
        raise ValueError("仍有定义板引用，不发布单板文件")
    result = _pack(raw, stream.member, content.encode(), title)
    after = inspect_export(result, max_bytes=_LIMIT)
    check = _copy_scope(result)
    if (
        check.host != host
        or check.definitions
        or not verify_schematic_netlist_equivalence(snap, after)["equivalent"]
    ):
        raise ValueError("单板身份、定义板分离或引脚网络核验失败")
    (board,) = (d for d in after.documents if d.kind == "BOARD")
    (sheet,) = after.sheets
    notes = {
        (r.data["x"], r.data["y"], r.data["value"])
        for r in sheet.document.records
        if r.kind == "TEXT"
    }
    if _meta(board)["title"] != title or not all(
        (r["x"], -r["y"], r["value"]) in notes for r in catalog["rows"]
    ):
        raise ValueError("缺少板名或图注")
    return result
