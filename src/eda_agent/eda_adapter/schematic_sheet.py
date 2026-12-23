"""原生单页原理图整理。仅在内存中平移完整分组，图框取自相同的默认图纸资源。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .cbb_archive import _page_frame, _serialize_atom_line
from .cbb_sch_layout import (
    _bounds,
    _clear,
    _geometry,
    _label,
    _meta,
    _pages,
    _symbols,
    _width,
    verify_schematic_netlist_equivalence,
)
from .offline import read_epro2
from .records import Atom
from .schematic import SchematicSnapshot, inspect_export

Row = dict[str, Any]
_LIMIT = 64 << 20
_PAPER = {"A4": (1170, 825), "A3": (1654, 1169), "A2": (2339, 1654)}
_PRIVATE = re.compile(r"PRIVATE_[a-fA-F0-9]{24}")


def _template(snap: SchematicSnapshot, request: Row, name: str) -> tuple[str, str]:
    path = Path(request["template"])
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != request["template_sha256"]:
        raise ValueError("原生图框模板已改变")
    template = inspect_export(raw, max_bytes=_LIMIT)
    (default,) = [_meta(d)["defaultSheet"] for d in snap.documents if d.kind == "CONFIG"]
    library = {d.uuid: d for d in template.documents}
    device = library[default]
    symbol = library[_meta(device)["attributes"]["Symbol"]]
    placed = next(i for sh in template.sheets for i in sh.instances if i.symbol == symbol.uuid)
    attrs = {str(a.data["key"]): dict(a.data) for a in placed.attributes}
    if (
        device.kind != "DEVICE"
        or symbol.kind != "SYMBOL"
        or _meta(symbol).get("docType") != 20
        or placed.designator
        or placed.uid
        or attrs["Device"]["value"] != device.uuid
        or _meta(device)["attributes"].get("Footprint")
        or any(r.kind == "PIN" for r in symbol.records)
        or any(d.tombstones for d in (symbol, device))
        or {symbol.uuid, device.uuid, "BLOB"} & {d.uuid for d in snap.documents}
    ):
        raise ValueError("需要无引脚、无封装且与源工程默认图框一致的原生图纸")
    paper = request["paper"]
    w, h = _PAPER[paper]
    keys = ("Border", "Blade Width", "Title Block", "Title Block Position", "Company")
    values = {k: attrs[k].get("value") for k in keys}
    values.update(
        {
            "Device": device.uuid,
            "Symbol": symbol.uuid,
            "Size": paper,
            "Page Size": paper,
            "Width": str(w),
            "Height": str(h),
            "Region Start": "1",
            "X Region Count": str(round(w / 200)),
            "Y Region Count": str(round(h / 200)),
            "Version": "V1.0",
            "Border": "1",
            "Title Block": "1",
        }
    )
    (page,) = _pages(snap)
    caption = _meta(page.document)["title"]
    frame = "".join(
        _page_frame(snap.archive_sha256, placed.part or "", values, attrs, {}, name, caption, 1, 1)
    )
    blocks = [symbol, device]
    blobs = {
        str(r.data["content"])[5:]
        for r in symbol.records
        if r.kind == "OBJ" and str(r.data.get("content", "")).startswith("blob:")
    }
    assets: list[Atom] = []
    if blobs:
        blob = library["BLOB"]
        included = [r for r in blob.records if r.kind == "BLOB" and r.local_id in blobs]
        if len(included) != len(blobs):
            raise ValueError("原生标题栏图像资源缺失")
        assets.extend((blob.head, *included))
    for doc in blocks:
        assets.extend((doc.head, *doc.records))
    lines = read_epro2(raw, max_bytes=_LIMIT).content.decode("utf-8").splitlines(keepends=True)
    return "".join(lines[r.line - 1] for r in assets), frame


def _text(text: str) -> str:
    if not text or not text.isprintable() or len(text) > 100:
        raise ValueError("分区标题为空或含不可见字符")
    return text


def arrange_sheet(raw: bytes, request: Row, name: str) -> tuple[bytes, Row]:
    """在可验证的分组范围内同步平移器件、属性与线组，不改器件、网络和 PCB。"""
    snap = inspect_export(raw, max_bytes=_LIMIT)
    (page,) = _pages(snap)
    records = page.document.records
    symbols = _symbols(snap)
    groups = {r.local_id for r in records if r.kind == "GROUP"}
    owners = {
        r.local_id: str(r.data.get("groupId", ""))
        for r in records
        if r.kind in ("COMPONENT", "WIRE")
    }
    if not groups or set(owners.values()) != groups or page.document.tombstones:
        raise ValueError("主图页需要完整、独立的原生分组")
    by_ref = {i.designator: owners[i.source.local_id] for i in page.instances}
    if not all(by_ref) or len(by_ref) != len(page.instances):
        raise ValueError("图页有现存图框、重复位号或未标明身份的器件")
    boxes = {by_ref[r["anchor"]]: r for r in request["regions"]}
    if boxes.keys() != groups or len(boxes) != len(request["regions"]):
        raise ValueError("每个原生分组必须且只能指定一个区域")
    geometry: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for i in page.instances:
        geometry[owners[i.source.local_id]].extend(_geometry(i, symbols[i.symbol or ""]))
    parts: dict[str, list[Atom]] = defaultdict(list)
    notes = []
    aliases: dict[str, str] = {}
    for r in records:
        d: Row = dict(r.data)
        if r.kind in {"CANVAS", "META", "GROUP"}:
            continue
        if d.get("locked") or d.get("yAxisDirection") == "up":
            raise ValueError("禁止移动锁定图元或未归一化的图页")
        if r.kind in ("TEXT", "RECT"):
            notes.append(r)
            continue
        if r.kind not in ("LINE", "ATTR", "COMPONENT", "WIRE"):
            raise ValueError("无法证明独立分组归属的图元")
        parent = {"LINE": "lineGroup", "ATTR": "parentId"}.get(r.kind)
        group = owners[str(d[parent]) if parent else r.local_id]
        parts[group].append(r)
        if r.kind == "LINE":
            geometry[group].extend([(d["startX"], d["startY"]), (d["endX"], d["endY"])])
        if r.kind == "ATTR":
            if (
                d.get("key") == "NET"
                and d.get("valueVisible")
                and _PRIVATE.fullmatch(str(d["value"]))
            ):
                aliases.setdefault(d["value"], f"N{len(aliases) + 1:02}")
            else:
                geometry[group].extend(_label(d))
    if sorted(r.local_id for r in notes) != sorted(request["replace_annotations"]):
        raise ValueError("既有标注未逐项指定，禁止覆盖")
    if not notes or {r.kind for r in notes} != {"TEXT", "RECT"}:
        raise ValueError("缺少原生图框和文字样式")
    style = {r.kind: dict(r.data) for r in notes}
    assets, frame = _template(snap, request, name)
    stream = read_epro2(raw, max_bytes=_LIMIT)
    lines = stream.content.decode("utf-8").splitlines(keepends=True)
    for r in notes:
        lines[r.line - 1] = ""
    decorations: list[str] = []
    ticket = max(int(str(r.header.get("ticket", 0))) for r in records)
    z = max(int(str(r.data.get("zIndex") or 0)) for r in records)

    def draw(kind: str, data: Row) -> None:
        num = len(decorations) + 1
        key = sha256(f"{snap.archive_sha256}/sheet/{num}".encode()).hexdigest()[:16]
        decorations.append(
            _serialize_atom_line(
                dict(type=kind, id=key, ticket=ticket + num),
                dict(style[kind], zIndex=z + num, **data),
            )
        )

    def label(x: float, y: float, text: str, size: int, bold: bool = False) -> None:
        draw(
            "TEXT",
            dict(
                x=x,
                y=y,
                value=_text(text),
                fontSize=size,
                fontWeight=bold,
                align="LEFT_BOTTOM",
                color="#000000",
                rotation=0,
            ),
        )

    width, height = _PAPER[request["paper"]]
    label(48, -height + 61, request["title"], 21, True)
    if aliases:
        label(48, -195, "N 编号为模块内部连接的显示简写，同号相连。实际网名保留在导线属性中。", 10)
    occupied: list[tuple[float, float, float, float]] = []
    shifts = []
    for gid, region in boxes.items():
        x, y, w, h = region["box"]
        box = (x, y, x + w, y + h)
        if (
            not all(type(n) is int for n in box)
            or min(x, y) < 35
            or y < 80
            or x + w > width - 35
            or y + h > height - 220
            or any(not _clear(box, other, 12) for other in occupied)
            or _width(_text(region["title"]), 15) > w - 32
            or _width(_text(region["subtitle"]), 10) > w - 32
        ):
            raise ValueError("区域重叠、标题溢出或侵入图框标题栏")
        occupied.append(box)
        left, top, right, low = _bounds(geometry[gid])
        if w < math.ceil(right - left) + 32 or h < math.ceil(low - top) + 63:
            raise ValueError(f"{region['anchor']} 区域不足，需容纳 {right - left} × {low - top}")
        dx = round(x + (w - left - right) / 2)
        dy = round(y - height + (h + 39 - top - low) / 2)
        draw(
            "RECT",
            dict(
                dotX1=x,
                dotY1=y - height,
                dotX2=x + w,
                dotY2=y + h - height,
                strokeWidth=1,
                strokeColor="#000000",
            ),
        )
        label(x + 14, y - height + 22, region["title"], 15, True)
        label(x + 14, y - height + 39, region["subtitle"], 10)
        shifts.append(dict(group=gid, dx=dx, dy=dy, **region))
        for r in parts[gid]:
            data: Row = dict(r.data)
            if r.kind == "WIRE":
                continue
            for kx, ky in (
                (("startX", "startY"), ("endX", "endY")) if r.kind == "LINE" else (("x", "y"),)
            ):
                if data.get(kx) is None and data.get(ky) is None:
                    continue
                data[kx], data[ky] = round(float(data[kx]) + dx, 8), round(float(data[ky]) + dy, 8)
            if (
                r.kind == "ATTR"
                and data.get("key") == "NET"
                and data.get("valueVisible")
                and data.get("value") in aliases
            ):
                data["valueVisible"] = False
                label(float(data["x"]), float(data["y"]) - 2, aliases[str(data["value"])], 9)
            lines[r.line - 1] = _serialize_atom_line(dict(r.header), data)
    last = max(r.line for r in records)
    lines[last - 1] += frame + "".join(decorations)
    content = (assets + "".join(lines)).encode()
    buf = BytesIO()
    with ZipFile(BytesIO(raw)) as src, ZipFile(buf, "w") as out:
        for filename in src.namelist():
            out.writestr(
                ZipInfo(filename),
                content if filename == stream.member else src.read(filename),
                compress_type=ZIP_DEFLATED,
            )
    result = buf.getvalue()
    after = inspect_export(result, max_bytes=_LIMIT)
    equivalent = verify_schematic_netlist_equivalence(snap, after)
    if not equivalent["equivalent"]:
        raise ValueError("整理前后原理图引脚分区或网络发生变化")
    return result, dict(
        output_sha256=after.archive_sha256,
        paper=request["paper"],
        size=[width, height],
        title=request["title"],
        groups=shifts,
        aliases=aliases,
        netlist=equivalent["summary"],
        replaced_annotations=sorted(r.local_id for r in notes),
    )
