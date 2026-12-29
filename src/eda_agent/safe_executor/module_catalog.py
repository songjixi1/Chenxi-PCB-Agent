"""工作台的历史模块视图。只保留选中器件的图纸、位姿和焊盘示意，不保存源板或布线。"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.board_ingest import _extract_fp_geom
from eda_agent.eda_adapter.cbb_archive import _extract_symbol_pins, _part_pins
from eda_agent.eda_adapter.cbb_sch_layout import (
    Box,
    _bounds,
    _clear,
    _fill_page,
    _geometry,
    _pages,
    _symbols,
    _template_area,
)
from eda_agent.eda_adapter.cbb_sch_layout import _label as _label_points
from eda_agent.eda_adapter.pin_geometry import native_pin
from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot, Sheet
from eda_agent.eda_adapter.schematic_frames import is_title_block_instance
from eda_agent.eda_adapter.schematic_organizer import _load_snapshot
from eda_agent.pcb_organizer.generic_board import rot_pt
from eda_agent.workbench.geometry import symbol_lines

from . import standalone
from .catalog_notes import annotate, read_note
from .historical_source import _meta, folder_snapshot, read_library_documents, reading_library
from .local_bindings import bound_library
from .local_library import _source_poses
from .local_skill import Row, get, put

_BAD = (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError)


def _catalog_geometry(
    snap: SchematicSnapshot, sheet: Sheet, group: str | None = None
) -> tuple[list[Box], Box | None]:
    """统一到原生放置接口的 Y 向上坐标。左上锚点包括可见属性原点，避让另含文字宽高。"""
    symbols = _symbols(snap)
    geometry: dict[str, list[tuple[float, float]]] = defaultdict(list)
    anchors: list[tuple[float, float]] = []
    owners = {
        r.local_id: str(r.data.get("groupId") or r.local_id)
        for r in sheet.document.records
        if r.kind in ("COMPONENT", "WIRE")
    }
    frames = set()
    for inst in sheet.instances:
        gid = owners[inst.source.local_id]
        if is_title_block_instance(inst):
            frames.add(inst.source.local_id)
            continue
        if group is not None and gid != group:
            continue
        sym = symbols.get(inst.symbol or "")
        if not sym:
            raise ValueError("目录页缺少符号，无法确认模块占位")
        d: Row = dict(inst.source.data)
        origin = (float(d["x"]), float(d["y"]) * (1 if d.get("yAxisDirection") == "up" else -1))
        anchors.append(origin)
        geometry[gid].append(origin)
        # _geometry 的首点是原始坐标，之后的符号点由 native_pin 统一换算为 Y 向下。
        body = _geometry(replace(inst, attributes=()), sym)[1:]
        geometry[gid].extend((x, -y) for x, y in body)
    for wire in sheet.groups:
        gid = owners[wire.source.local_id]
        if group is not None and gid != group:
            continue
        for line in wire.segments:
            for x, y in (line.start_mil, line.end_mil):
                anchors.append((x / 10, y / 10))
                geometry[gid].append(anchors[-1])
    for r in sheet.document.records:
        d = dict(r.data)
        owner = str(d.get("parentId") or "")
        gid = owners.get(owner, str(d.get("groupId") or r.local_id))
        if owner in frames or (group is not None and gid != group):
            continue
        sign = 1 if d.get("yAxisDirection") == "up" else -1
        if r.kind in ("ATTR", "TEXT"):
            points = _label_points(d if r.kind == "ATTR" else dict(d, valueVisible=True))
            if points:
                # 排母位号常比第一脚更靠上。可见属性的定位点与估算文字边界必须分开。
                if r.kind == "ATTR" and owner in owners:
                    anchors.append((float(d["x"]), sign * float(d["y"])))
                geometry[gid].extend((x, sign * y) for x, y in points)
        elif r.kind == "RECT":
            geometry[gid].extend((d[f"dotX{k}"], sign * d[f"dotY{k}"]) for k in (1, 2))
    return [_bounds(points) for points in geometry.values()], _bounds(anchors) if anchors else None


def _catalog_slot(existing: list[Box], module: Box, anchor: Box, frame: Box | None) -> Row:
    """在既有行末续排，放不下时另起一行。不填旧分组中间的留白，不挪动旧图。"""
    rows: list[Box] = []
    for x, y, u, v in sorted(existing, key=lambda b: -b[3]):
        if rows and rows[-1][1] <= v:
            a, b, c, d = rows.pop()
            x, y, u, v = min(x, a), min(y, b), max(u, c), max(v, d)
        rows.append((x, y, u, v))
    width, height = module[2] - module[0], module[3] - module[1]
    if frame is None:
        left = min((b[0] for b in rows), default=75.0)
        top = max((b[3] for b in rows), default=125.0)
        right = (
            max([left + max(1080, width + 50), *(b[2] for b in rows)])
            if rows
            else left + width + 50
        )
        bottom = min((b[1] for b in rows), default=top) - height - (150 if rows else 50)
        frame = left, bottom, right, top
    # 两侧留出自动加后缀的位号与网标空间。这里仅计算插入位置，不创建框线或标题。
    page = _fill_page(["new"], {"new": (width + 50, height + 50)}, frame, (40, 35), {}, rows)
    if "new" not in page:
        raise ValueError("目录图框内没有足够空位，已保留旧图")
    left, _, _, top = page["new"]
    x = round((left + 25 + anchor[0] - module[0]) / 5) * 5
    y = round((top - 25 + anchor[3] - module[3]) / 5) * 5
    # 紧邻已放好的模块时沿用该行可见上缘，前提是仍完全落在本次预留的矩形内。
    for _, _, edge, row_top in rows:
        if math.isclose(left, edge + 40) and top - 45 <= row_top <= top - 5:
            y = round((row_top + anchor[3] - module[3]) / 5) * 5
            break
    dx, dy = x - anchor[0], y - anchor[3]
    estimate = [module[0] + dx, module[1] + dy, module[2] + dx, module[3] + dy]
    return dict(anchor_10mil=[x, y], estimated_bounds_10mil=estimate, existing_groups=len(existing))


def catalog_position(snap: SchematicSnapshot, sheet: Sheet, raw: bytes) -> Row:
    master = _load_snapshot(raw)
    (page,) = _pages(master)
    boxes, anchor = _catalog_geometry(master, page)
    if not boxes or anchor is None:
        raise ValueError("母版没有可验证的器件或导线")
    module = _bounds([p for a, b, c, d in boxes for p in ((a, b), (c, d))])
    existing, _ = _catalog_geometry(snap, sheet)
    frame = (
        _template_area(snap) if any(is_title_block_instance(i) for i in sheet.instances) else None
    )
    return _catalog_slot(existing, module, anchor, frame)


def catalog_readback(snap: SchematicSnapshot, sheet: Sheet, placed: Row, scope: Row) -> Row:
    # 放置回执的 groupId 是临时值，落盘后会换成 UUID。按新增 UID 集合定位实际分组。
    plan = scope["catalog_position"]
    previous = set(scope["expectedUids"])
    additions = set(placed["ids"]) - previous
    members = [i for i in sheet.instances if i.designator]
    if (
        not additions
        or {i.uid for i in members} != previous | additions
        or set(placed["ids"]) != previous | additions
        or len(members) != len(previous | additions)
        or len(placed["ids"]) != len(members)
    ):
        raise ValueError("原生目录重开后的器件身份变化")
    groups = {str(i.source.data.get("groupId") or "") for i in members if i.uid in additions}
    if len(groups) != 1 or not all(groups):
        raise ValueError("新增模块的器件没有集中在唯一分组")
    (group,) = groups
    names = [
        r.data.get("title")
        for r in sheet.document.records
        if r.kind == "GROUP" and r.local_id == group
    ]
    if names != [placed.get("groupName")] or any(
        i.source.data.get("groupId") == group and i.uid in previous for i in members
    ):
        raise ValueError("目录新增分组名称或归属不符")
    boxes, anchor = _catalog_geometry(snap, sheet, group)
    if len(boxes) != 1 or anchor is None:
        raise ValueError("重开后未定位到唯一新增原生分组")
    all_boxes, _ = _catalog_geometry(snap, sheet)
    all_boxes.remove(boxes[0])
    actual = [anchor[0], anchor[3]]
    return dict(
        **plan,
        group_uuid=group,
        group_name=names[0],
        added_uids=sorted(additions),
        actual_anchor_10mil=actual,
        actual_bounds_10mil=list(boxes[0]),
        anchor_matched=math.dist(actual, plan["anchor_10mil"]) <= 0.2,
        clear_of_existing=all(_clear(boxes[0], old, 0.01) for old in all_boxes),
    )


def _key(data: object) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return sha256(raw.encode()).hexdigest()[:16]


def _root(home: Path, marker: Row) -> Path:
    # 列表操作不调用会自动建目录的 library_storage。
    lid = str(marker["library_id"])
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", lid):
        raise ValueError("历史库标识无效")
    base = home.resolve() / "libraries" / lid / "assets"
    if base.resolve() != base or (base / "cards").resolve() != base / "cards":
        raise ValueError("模块目录不能重定向")
    return base


def _numbers(values: Any, n: int) -> list[float]:
    if not isinstance(values, (tuple, list)) or len(values) != n:
        return []
    out = [float(x) for x in values]
    return out if all(math.isfinite(x) for x in out) else []


def _svg(record: Row, pcb: bool) -> str:
    """固定尺寸的说明图。SVG 只从数值和转义位号重建，不解释存档中的标记。"""
    items = record["parts"]
    poses = record["poses"] if pcb else {k: p["at"] for k, p in items.items()}
    points = {d: row for d, p in poses.items() if (row := _numbers(p, 4 if pcb else 2))}
    lines = [] if pcb else [_numbers(line, 4) for line in record["lines"]]
    symbols = (
        [] if pcb else [_numbers(line, 4) for p in items.values() for line in p.get("symbol", [])]
    )
    pins = [] if pcb else [(d, q) for d, p in items.items() for q in p.get("pins", [])]
    pads: list[tuple[float, float, float, float, float, bool]] = []
    coords = [(v[0], v[1]) for v in points.values()]
    for line in lines + symbols:
        if line:
            coords.extend([(line[0], line[1]), (line[2], line[3])])
    if pcb:
        for d, (x, y, angle, layer) in points.items():
            for pad in items[d].get("pads", []):
                px, py, w, h, turn = _numbers(pad, 5)
                bot = layer == 2
                dx, dy = rot_pt(px, -py if bot else py, angle)
                pads.append((x + dx, y + dy, w, h, angle - turn if bot else angle + turn, bot))
                margin = math.hypot(w, h) / 2
                coords.extend(
                    [(x + dx - margin, y + dy - margin), (x + dx + margin, y + dy + margin)]
                )
    label = "PCB 位姿示意" if pcb else "原理图示意"
    if not points:
        label += " · 暂无对应位置"
    elif pcb:
        label += f" · {len(points)}/{len(items)} 件 · {len(pads)} 焊盘"
    else:
        label += f" · {len(points)} 件 · {len(pins)} 引脚 · {len(lines)} 线段"
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 440 220" role="img">',
        f'<title>{label}</title><rect width="440" height="220" rx="10" fill="#102338"/>',
        f'<text x="12" y="19" fill="#add8f7" font-size="12">{label}</text>',
    ]
    if not points:
        return "".join(svg) + "</svg>"
    x0, x1 = min(i[0] for i in coords), max(i[0] for i in coords)
    y0, y1 = min(i[1] for i in coords), max(i[1] for i in coords)
    scale = min(360 / max(1, x1 - x0), 139 / max(1, y1 - y0))

    def xy(x: float, y: float) -> tuple[float, float]:
        return 220 + (x - (x0 + x1) / 2) * scale, 124 - (y - (y0 + y1) / 2) * scale

    for i, line in enumerate(lines + symbols):
        if line:
            a, b = xy(*line[:2])
            c, f = xy(*line[2:])
            color = "#47cdc8" if i < len(lines) else "#a6c4ed"
            svg.append(f'<path stroke="{color}" fill="none" d="M{a:.2f},{b:.2f}L{c:.2f},{f:.2f}"/>')
    for d, pin in pins:
        a, b = xy(*_numbers(pin["at"], 2))
        caption = escape(f"{d}.{pin['number']} {pin['name']} {pin['net']}")
        svg.append(
            f'<circle cx="{a:.2f}" cy="{b:.2f}" r="1.5" fill="#8df9ea"><title>{caption}</title></circle>'
        )
    for x, y, w, h, angle, bot in pads:
        a, b = xy(x, y)
        w, h = max(1, w * scale), max(1, h * scale)
        color = "#71adf8" if bot else "#fc9070"
        svg.append(
            f'<rect transform="translate({a:.2f} {b:.2f}) rotate({-angle:.2f})" '
            f'x="{-w / 2:.2f}" y="{-h / 2:.2f}" width="{w:.2f}" height="{h:.2f}" fill="{color}"/>'
        )
    # 位号拥挤时沿 Y 错开，用引线指回原点，不改器件位置。
    placed: list[tuple[float, float]] = []
    for d in sorted(points):
        a, b = xy(*points[d][:2])
        tag = escape(str(d))
        svg.append(
            f'<circle cx="{a:.2f}" cy="{b:.2f}" r="3" fill="#ffcf66"><title>{tag}</title></circle>'
        )
        for off in (-9, 16, -23, 30, -37, 44):
            y_label = b + off
            if 34 <= y_label <= 214 and not any(
                abs(u - a) < 50 and abs(v - y_label) < 13 for u, v in placed
            ):
                placed.append((a, y_label))
                if off != -9:
                    svg.append(f'<path d="M{a:.2f},{b:.2f}V{y_label - 3:.2f}" stroke="#8da5bb"/>')
                svg.append(
                    f'<text x="{a:.2f}" y="{y_label:.2f}" font-size="12" fill="white" '
                    f'stroke="#102338" stroke-width="3" paint-order="stroke" text-anchor="middle">{tag}</text>'
                )
                break
    return "".join(svg) + "</svg>"


def _card(record: Row, *, render: bool = True) -> Row:
    parts, poses = record["parts"], record["poses"]
    has_sch = all(p.get("at") for p in parts.values())
    status = "PARTIAL" if poses else "SCHEMATIC_ONLY" if has_sch else "REFERENCE"
    if has_sch and poses.keys() == parts.keys():
        status = "COMPLETE"
    result = {k: v for k, v in record.items() if k not in ("parts", "poses", "lines")}
    anchor = record.get("anchor") if record.get("anchor") in poses else min(poses, default="")
    offsets = {
        d: [round(x - poses[anchor][0], 4), round(y - poses[anchor][1], 4), angle, layer]
        for d, (x, y, angle, layer) in poses.items()
    }
    result.update(
        members=sorted(parts),
        missing_materials=sorted(
            d for d, p in parts.items() if not p.get("supplier_part") and not p.get("mpn")
        ),
        materials={d: [p.get("mpn") or "", p.get("value") or ""] for d, p in parts.items()},
        supplier_parts={d: p["supplier_part"] for d, p in parts.items() if p.get("supplier_part")},
        pad_signatures={d: _key(sorted(p["pads"])) for d, p in parts.items() if p["pads"]},
        pad_sizes={
            d: sorted({f"{w:g}×{h:g}" for _, _, w, h, _ in p["pads"]})
            for d, p in parts.items()
            if p["pads"]
        },
        mpns=sorted({p["mpn"] for p in parts.values() if p.get("mpn")}),
        anchor=anchor,
        relative_poses=offsets,
        pin_details={
            d: [dict(pin) for pin in p["pins"]] for d, p in parts.items() if p.get("pins")
        },
        pad_count=sum(len(parts[d]["pads"]) for d in poses),
        status=status,
    )
    if render:
        result.update(schematic_svg=_svg(record, False), pcb_svg=_svg(record, True))
    return result


def _record(
    marker: Row,
    source: Path,
    page: str,
    source_type: str,
    parts: Row,
    poses: Row,
    lines: list[list[float]],
    ports: list[str],
    title: str,
    description: str,
    *,
    module_id: str = "",
    revision: int = 1,
) -> Row:
    family = _key([marker["library_id"], module_id or str(source).casefold(), page, sorted(parts)])
    geometry = dict(parts=parts, poses=poses, lines=lines, ports=sorted(set(ports)))
    # 展示用的供应商编号不改变旧卡引用。
    identity = dict(
        geometry,
        parts={
            ref: {key: value for key, value in item.items() if key != "supplier_part"}
            for ref, item in parts.items()
        },
    )
    return dict(
        id="card-" + _key([family, identity, revision if module_id else 0]),
        family_id=family,
        revision=revision,
        module_id=module_id,
        library_id=marker["library_id"],
        source_project=str(source),
        source_type=source_type,
        source_name=source.stem,
        page=page,
        title=title or source.stem,
        description=description,
        **geometry,
    )


def _parts(snap: SchematicSnapshot, sheet: Sheet, members: set[str]) -> Row:
    footprints = {d.uuid: d for d in snap.documents if d.kind == "FOOTPRINT"}
    symbols = _symbols(snap)
    names: dict[tuple[float, float], set[str]] = defaultdict(set)
    for wire in sheet.groups:
        if wire.net:
            for seg in wire.segments:
                names[seg.start_mil].add(wire.net)
                names[seg.end_mil].add(wire.net)
    devices = {
        d.uuid: _meta(d).get("attributes") or {} for d in snap.documents if d.kind == "DEVICE"
    }
    parts: Row = {}
    for inst in sheet.instances:
        des = inst.designator
        if not des or des not in members:
            continue
        if des in parts:
            raise ValueError("图页内位号不唯一")
        attrs = {a.data.get("key"): a.data.get("value") for a in inst.attributes}
        dev = devices.get(str(attrs.get("Device")), {})
        foot = footprints.get(str(attrs.get("Footprint") or dev.get("Footprint")))
        pads = []
        if foot:
            for pad in _extract_fp_geom(foot)["pads"]:
                pads.append(
                    [pad["x"], pad["y"], pad["copper_w"], pad["copper_h"], pad["pad_angle"]]
                )
        raw = inst.source.data
        pins: list[Row] = []
        drawing: list[list[float]] = []
        if sym := symbols.get(inst.symbol or ""):
            try:
                drawing = symbol_lines(inst, sym)
                for pin in _part_pins(_extract_symbol_pins(sym), inst.part):
                    px, py, _ = native_pin(raw, pin["source"])
                    nets = names.get((px * 10, -py * 10), set())
                    pins.append(
                        dict(
                            at=[px, -py],
                            number=str(pin["number"]),
                            name=str(pin.get("name") or ""),
                            net=next(iter(nets)) if len(nets) == 1 else "",
                            **({"ambiguous": True} if len(nets) > 1 else {}),
                        )
                    )
            except _BAD:
                # 符号缺分部或镜像无证据时保留位号，不猜引脚。
                pins, drawing = [], []
        at = []
        if raw.get("x") is not None and raw.get("y") is not None:
            at = _numbers([raw["x"], raw["y"]], 2)
            if at and raw.get("yAxisDirection") != "up":
                at[1] *= -1
        parts[des] = dict(
            at=at,
            uid=inst.uid or "",
            source_designator=des,
            supplier_part=str(attrs.get("Supplier Part") or dev.get("Supplier Part") or "").strip(),
            mpn=str(attrs.get("Manufacturer Part") or dev.get("Manufacturer Part") or ""),
            value=str(attrs.get("Value") or dev.get("Value") or ""),
            pads=pads,
            pins=pins,
            symbol=drawing,
        )
    return parts


def _lines(sheet: Sheet, group: str | None) -> tuple[list[list[float]], list[str]]:
    wires = [
        w for w in sheet.groups if group is None or str(w.source.data.get("groupId") or "") == group
    ]
    return (
        [[x / 10 for x in (*s.start_mil, *s.end_mil)] for w in wires for s in w.segments],
        sorted({w.net for w in wires if w.net}),
    )


def _mark_empty_pads(card: Row, pcb: Document | None, local_ids: dict[str, str]) -> None:
    """空网名和缺失记录分开。仅给图板身份明确、逐脚一一对应的器件标注空焊盘。"""
    if pcb is None or card["status"] != "COMPLETE":
        return
    if not any(not p.get("net") for group in card["pin_details"].values() for p in group):
        return
    pads: dict[str, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for row in pcb.records:
        if row.deleted or row.kind != "PAD_NET":
            continue
        try:
            key = json.loads(row.local_id)
        except (TypeError, ValueError):
            return
        if not isinstance(key, list) or len(key) != 4 or key[0] != "PAD_NET":
            return
        pads[str(key[1])][str(key[2])].append(row.data.get("padNet"))
    for ref, pins in card["pin_details"].items():
        if ref not in local_ids or not any(not p.get("net") for p in pins):
            continue
        found = pads.get(local_ids[ref], {})
        numbers = {p["number"] for p in pins}
        if (
            len(numbers) != len(pins)
            or numbers != found.keys()
            or any(p.get("ambiguous") for p in pins)
        ):
            continue
        if any(found[p["number"]] != [p.get("board_net") or p.get("net")] for p in pins):
            continue
        for pin in pins:
            if found[pin["number"]] == [""]:
                pin["empty_pad_net"] = True


def _native(marker: Row, base: Path, *, render: bool = True) -> list[Row]:
    source = Path(marker["index"])
    snap = folder_snapshot(source)
    profile = get(source)["profile"]
    boards = profile["boards"]
    owners = {o.page: o.board for o in snap.owners}
    # folder_snapshot 仅保留主板 PCB，定义页必须根据自身 board 找唯一子板。
    pcbs: dict[str, list[Document]] = defaultdict(list)
    for file in sorted(source.parent.rglob("*.epcb2")):
        for doc in read_library_documents(file.read_bytes()):
            if doc.kind == "PCB":
                pcbs[str(_meta(doc).get("board"))].append(doc)
    previous = base.parent / "index.json"
    notes: Row = {}
    if previous.is_file():
        index = get(previous)
        if (
            index.get("version") == snap.archive_sha256
            and index.get("library_id") == marker["library_id"]
        ):
            notes = {m["page"]: m.get("usage") for m in index.get("modules", [])}
    cards: list[Row] = []
    mirrors: dict[str, tuple[str, list[str]]] = {}
    definitions = {
        s["title"] for s in profile.get("blockSymbols", {}).values() if s.get("docType") == 17
    }
    for sheet in snap.sheets:
        page = sheet.document.uuid
        board = str(owners.get(page) or "")
        board_title = str(boards.get(board, {}).get("title") or "")
        group_titles = {
            r.local_id: str(r.data.get("title") or "")
            for r in sheet.document.records
            if r.kind == "GROUP"
        }
        groups: dict[str, set[str]] = defaultdict(set)
        for i in sheet.instances:
            if i.designator:
                groups[str(i.source.data.get("groupId") or "")].add(i.designator)
        for gid, members in groups.items():
            try:
                parts = _parts(snap, sheet, members)
                pcb = pcbs[board][0] if len(pcbs[board]) == 1 else None
                local_ids: dict[str, str] = {}
                poses, _ = _source_poses(pcb, list(parts.values()), local_ids=local_ids)
                lines, nets = _lines(sheet, gid if len(groups) > 1 else None)
                title = group_titles.get(gid) or board_title
                page_title = str(_meta(sheet.document).get("title") or "")
                if not gid and page_title and page_title != "P1":
                    title = f"{board_title} · {page_title}"
                card = _card(
                    _record(
                        marker,
                        source,
                        page,
                        "NATIVE_LIBRARY_PAGE",
                        parts,
                        poses,
                        lines,
                        nets,
                        title,
                        str(
                            (notes.get(page) if len(groups) == 1 else None)
                            or "原生历史图页，网络名供定位，外部端口须逐脚核实。"
                        ),
                    ),
                    render=render,
                )
                card["source_sha256"] = snap.archive_sha256
                _mark_empty_pads(card, pcb, local_ids)
                if gid and not poses:
                    mirrors[card["id"]] = (
                        title.rsplit("_", 1)[0],
                        sorted(m.rsplit("_", 1)[0] for m in members),
                    )
                cards.append(card)
            except _BAD:
                continue
    # 原生库中母版还可能在宿主页有一份同名、同成员的只读镜像。
    masters = [
        (c["title"], c["members"])
        for c in cards
        if c["title"] in definitions and c["status"] == "COMPLETE"
    ]
    return [c for c in cards if mirrors.get(c["id"]) not in masters]


def _legacy_root(home: Path, marker: Row, source: Path) -> Path:
    """只解析调用者选定的本机旧母版目录，不能以旧库名义读取另一个绑定库。"""
    path = Path(source)
    if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
        raise ValueError("请指定本机旧资产根目录的绝对路径")
    if path.name == "standalone_modules":
        path = path.parent
    current_root = _root(home, marker)
    if path == current_root:
        raise ValueError("已在当前库中，无需从旧集合导入")
    if any(p.parent.name.casefold() == "libraries" for p in (path, *path.parents)):
        raise ValueError("不从其他绑定库读取资产，请按正常流程选择历史库")
    # 不把其他 Windows 账号的个人目录当作公共归档。
    users = Path.home().resolve().parent
    if path.is_relative_to(users) and not path.is_relative_to(Path.home().resolve()):
        raise ValueError("旧集合位于其他用户目录")
    src = path / "standalone_modules"
    if not src.is_dir() or src.resolve(strict=True) != src or src.is_symlink():
        raise ValueError("所选目录缺少有效的 standalone_modules，或存在间接引用")
    for file in (path / "library.json", path.parent / "library.json"):
        if not file.is_file():
            continue
        if file.is_symlink():
            raise ValueError("旧集合身份文件不能重定向")
        info = get(file)
        if (info.get("account") and info["account"] != marker.get("account")) or (
            info.get("library_id") and info["library_id"] != marker["library_id"]
        ):
            raise ValueError("所选集合明确属于其他账号或绑定库")
    return path


def _preview_id(marker: Row, base: Path, digest: str) -> str:
    return "preview-" + _key([marker["library_id"], str(base).casefold(), digest])


def preview_legacy(home: Path, source: Path) -> list[Row]:
    """显式只读预览，未选择导入前不给当前库卡号，也不出现在日常检索中。"""
    marker = bound_library(home)
    base = _legacy_root(home, marker, source)
    preview = dict(library_id="legacy-" + _key(str(base).casefold()))
    return [
        dict(
            card,
            id=_preview_id(marker, base, card["card_digest"]),
            preview_only=True,
            library_root=str(base),
        )
        for card in _standalone(base, preview)
    ]


def _label(base: Path, card: Row, title: str = "") -> Row:
    """可选的别名只影响个人显示，保持原生图页与已核验母版内容不变。"""
    folder = base / "card_labels"
    key = card["id"]
    if not re.fullmatch(r"card-[a-z0-9-]+", key) or folder.resolve() != folder:
        raise ValueError("卡片标识或别名目录无效")
    file = folder / (key + ".json")
    if file.is_symlink():
        raise ValueError("卡片别名文件不能重定向")
    old = ""
    if file.is_file():
        try:
            old = str(get(file).get("title") or "")
        except _BAD:
            pass
    chosen = title.strip() or old
    if chosen and chosen != old and (old or chosen != card["title"]):
        folder.mkdir(parents=True, exist_ok=True)
        put(file, {"title": chosen})
    if chosen and chosen != card["title"]:
        return dict(card, original_title=card["title"], title=chosen)
    return card


def import_legacy(
    home: Path,
    source: Path,
    module_id: str,
    revision: int,
    *,
    title: str = "",
    preview_id: str | None = None,
) -> Row:
    """仅在明确导入单个版本时调用。旧库只读，写入当前助手母版目录，绝不覆盖。"""
    marker = bound_library(home)
    dest = _root(home, marker)
    base = _legacy_root(home, marker, source)
    payload, item = standalone.load_master_package(base, module_id, revision)
    if preview_id is not None and preview_id != _preview_id(marker, base, item["card_digest"]):
        raise ValueError("旧母版、来源或绑定库与预览不符，请重新核实")
    package = standalone._directory(dest, module_id) / str(revision)
    if package.exists():
        _, existing = standalone.load_master_package(dest, module_id, revision)
        if existing["card_digest"] != item["card_digest"]:
            raise ValueError("当前库同一母版版本已有不同内容，拒绝覆盖")
    else:

        def recheck() -> None:
            if bound_library(home)["library_id"] != marker["library_id"]:
                raise ValueError("导入期间绑定库已变化")

        # 保留已有来源与使用限制，交给既有母版发布入口复验、原子入库。
        item.pop("card_digest")
        standalone.publish(dest, item, payload, recheck)
    return _label(dest, _master_card(package, marker), title)


def legacy_action(home: Path, data: Row) -> Row:
    """显式查看旧母版目录。写入仅接受指定的一项，保留版本、来源与使用限制。"""
    if not isinstance(data.get("source"), str) or not data["source"].strip():
        raise ValueError("请用 --source 明确指定本机旧母版目录")
    source = Path(data["source"])
    module_id, revision = data.get("module_id"), data.get("revision")
    if module_id is not None and (not isinstance(module_id, str) or not module_id.strip()):
        raise ValueError("旧母版 module_id 须为非空字符串")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("旧母版 revision 须为正整数")
    if type(data.get("execute", False)) is not bool:
        raise ValueError("execute 须为布尔值")
    if data.get("execute"):
        if data.get("inspect_only") or data.get("query") or not module_id or revision is None:
            raise ValueError("导入仅可明确指定一个 module_id 和 revision，不与查询或只读选项混用")
        title = data.get("title", "")
        if not isinstance(title, str):
            raise ValueError("个人显示名 title 须为字符串")
        imported = import_legacy(
            home, source, module_id, revision, title=title, preview_id=data.get("preview_id")
        )
        return dict(
            ok=True,
            preview_only=False,
            card=imported,
            native_appended=False,
            library_switched=False,
            llm_guidance=dict(summary="已核实此版本在当前个人母版目录中，未向嘉立创原生库追加。"),
        )
    terms = str(data.get("query") or "").casefold().split()
    cards = []
    for card in preview_legacy(home, source):
        if (
            module_id
            and card["module_id"] != module_id
            or revision
            and card["revision"] != revision
        ):
            continue
        search = " ".join(
            [
                card["module_id"],
                card["title"],
                card["description"],
                card["source_name"],
                *card["mpns"],
                *card["ports"],
                *card["members"],
            ]
        ).casefold()
        if all(t in search for t in terms):
            bulky = {"schematic_svg", "pcb_svg", "relative_poses", "pin_details"}
            cards.append(
                card if data.get("details") else {k: v for k, v in card.items() if k not in bulky}
            )
    return dict(
        ok=True,
        preview_only=True,
        cards=cards,
        native_appended=False,
        library_switched=False,
        llm_guidance=dict(
            summary=f"旧目录中匹配 {len(cards)} 个已通过结构检查的版本。仅预览，未导入。",
            next_steps=[
                "用户明确要求导入时，再传 module_id、revision、preview_id 与 execute=true。"
            ],
        ),
    )


def _master_card(directory: Path, marker: Row, *, render: bool = True) -> Row:
    base = directory.parents[2]
    mid, rev = directory.parent.name, int(directory.name)
    payload, item = standalone.load_master_package(base, mid, rev)
    snap = _load_snapshot(payload)
    members = {p["designator"] for p in item["components"]}
    (sheet,) = [
        s for s in snap.sheets if members == {i.designator for i in s.instances if i.designator}
    ]
    parts = _parts(snap, sheet, members)
    poses = {
        p["designator"]: [
            p["dx_mil"],
            p["dy_mil"],
            p["angle_deg"],
            2 if p["side"] == "Bottom" else 1,
        ]
        for p in item["pcb_layout"]["members"]
    }
    lines, _ = _lines(sheet, None)
    card = _card(
        _record(
            marker,
            directory / "master.cbb.epro2",
            sheet.document.uuid,
            "STANDALONE",
            parts,
            poses,
            lines,
            [p["name"] for p in item["ports"]],
            item["name"],
            item["summary"],
            module_id=mid,
            revision=rev,
        ),
        render=render,
    )
    card["source_name"] = str(item["provenance"].get("source_project") or item["name"])
    card["card_digest"] = item["card_digest"]
    card["electrically_verified"] = item.get("electrically_verified") is True
    # 原图有时没有网标，用已在加载时验证的母版焊盘网络补全。保留原始图名。
    for part in item["components"]:
        for pin in card["pin_details"].get(part["designator"], []):
            net = part["pin_nets"].get(pin["number"])
            if net and pin["net"] != net:
                pin["board_net"] = net
    pcbs = [d for d in snap.documents if d.kind == "PCB"]
    if len(pcbs) == 1:
        local_ids: dict[str, str] = {}
        _source_poses(pcbs[0], list(parts.values()), local_ids=local_ids)
        _mark_empty_pads(card, pcbs[0], local_ids)
    card["applicable_conditions"] = item.get("applicable_conditions") or []
    return card


def _standalone(base: Path, marker: Row, *, render: bool = True) -> list[Row]:
    cards = []
    for path in sorted((base / "standalone_modules").glob("*/*/module_card.json")):
        try:
            cards.append(_master_card(path.parent, marker, render=render))
        except _BAD:
            continue
    return cards


def _from_result(marker: Row, result: Row, request: Row) -> Row | None:
    candidate = request.get("candidate") or {}
    temp = result.get("temp_master") or {}
    original = result.get("source_library") or temp.get("source") or candidate.get("source_project")
    if not original:
        return None
    source = Path(original).resolve()
    typ = "EXPLICIT_PROJECT" if source.suffix.lower() == ".eprj3" else "EXPLICIT_ARCHIVE"
    page = str(result.get("source_page_uuid") or candidate.get("page") or "")
    evidence = result.get("layout_evidence") or {}
    first = (evidence.get("channels") or [{}])[0]
    prefix = str(first.get("prefix") or "")
    mapping = first.get("source_to_target") or {}
    reverse = {new: old for old, new in mapping.items()}
    instance = (result.get("instances") or [{}])[0]
    members = set(result.get("source_members") or mapping or request.get("members") or [])
    if not members:
        members = {p["designator"] for p in instance.get("members", [])}
    if not members:
        return None
    pcb = first.get("source_poses") or {}
    poses = {d: p for d in members if (p := _numbers(pcb.get(d), 4)) and p[3] in (1, 2)}
    spec = result.get("synthesize_blueprint") or {}
    parts: Row = {}
    lines: list[list[float]] = []
    ports = [
        n
        for n, info in (result.get("port_evidence") or {}).items()
        if info.get("kind") == "EXTERNAL"
    ]
    if not ports:
        ports = list((result.get("channels") or [{}])[0].get("port_map") or {})
    if temp:
        ports.extend(p["name"] for p in temp.get("ports", []))
    # 仅保留源端位姿与首路原理图，通道平移、宿主位号和端口改名不产生新版。
    for item in spec.get("components", []):
        if item.get("channel") and prefix and item["channel"] != prefix:
            continue
        des = item.get("source_designator") or reverse.get(item.get("designator"))
        if isinstance(des, str) and des in members:
            coords = [item.get("x_10mil"), item.get("y_10mil")]
            parts[des] = dict(
                at=[] if None in coords else _numbers(coords, 2),
                mpn=str(item.get("mpn") or ""),
                pads=[],
                value=str(item.get("value") or ""),
            )
    origin: list[float] = next((p["at"] for _, p in sorted(parts.items()) if p["at"]), [])
    if origin:
        # 换成副本，避免修改派生器回执的原始坐标。
        origin = list(origin)
        for p in parts.values():
            p["at"] = [round(v - origin[i], 4) for i, v in enumerate(p["at"])]
        for wire in spec.get("preserved_wires", []):
            if wire.get("channel") and prefix and wire["channel"] != prefix:
                continue
            if line := _numbers(wire.get("line"), 4):
                lines.append([round(v - origin[i % 2], 4) for i, v in enumerate(line)])
    # 可重新解析时从源页补足真实焊盘和原始位置；子集绝不复制整页其他模块线段。
    if source.is_file() and source.suffix.lower() in (".eprj3", ".epro2"):
        try:
            snap = _load_snapshot(source)
            (sheet,) = [
                s
                for s in snap.sheets
                if (not page or page == s.document.uuid)
                and members <= {i.designator for i in s.instances}
            ]
            page = sheet.document.uuid
            original_parts = _parts(snap, sheet, members)
            for des, item in original_parts.items():
                if not item["mpn"]:
                    item["mpn"] = parts.get(des, {}).get("mpn", "")
            if not poses:
                pcbs = [
                    d
                    for d in snap.documents
                    if d.kind == "PCB"
                    and (not evidence.get("source_pcb") or d.uuid == evidence["source_pcb"])
                ]
                if len(pcbs) == 1:
                    poses, _ = _source_poses(pcbs[0], list(original_parts.values()))
            if members == {i.designator for i in sheet.instances if i.designator}:
                lines, _ = _lines(sheet, None)
            elif origin:
                anchor = next(d for d in sorted(parts) if parts[d]["at"])
                at = original_parts[anchor]["at"]
                lines = [[round(v + at[i % 2], 4) for i, v in enumerate(line)] for line in lines]
            parts = original_parts
        except _BAD:
            pass
    if parts.keys() != members:
        return None
    name = request.get("name") or request.get("module_name") or candidate.get("name")
    anchor_des = str(first.get("source_anchor") or request.get("anchor") or "")
    if not name:
        label = parts.get(anchor_des, {}).get("mpn") or anchor_des or sorted(parts)[0]
        name = f"{label} · {len(parts)} 件"
    desc = request.get("summary") or request.get("description") or result.get("conditions_note")
    record = _record(
        marker,
        source,
        page,
        typ,
        parts,
        poses,
        lines,
        ports,
        str(name),
        str(desc or "历史模块提取，复用前需检查工况、接口与手册。"),
    )
    record["anchor"] = anchor_des
    if typ == "EXPLICIT_ARCHIVE" and result.get("source_sha256"):
        record["source_sha256"] = result["source_sha256"]
    # 只保留本模块用到且在派生时已经逐脚核实的原理图别名。
    aliases = result.get("verified_net_aliases") or {}
    record["verified_net_aliases"] = {
        n: aliases[n]
        for p in parts.values()
        for pin in p.get("pins", [])
        if (n := pin.get("net", "").upper()) in aliases
    }
    return record


def _archived_card(home: Path, record: Row, *, render: bool = True) -> Row:
    card = _card(record, render=render)
    aliases = record.get("verified_net_aliases")
    if aliases is None and record.get("source_run"):
        # 旧卡不重写。仅从与卡号和来源一致的成功提取记录补充别名。
        from .local_design import record as run_dir

        try:
            run = run_dir(home, record["source_run"])
            receipt = get(run / "result.json")
            if (
                receipt.get("ok")
                and (receipt.get("card") or {}).get("id") == card["id"]
                and receipt.get("source_library") == card["source_project"]
            ):
                aliases = receipt.get("verified_net_aliases")
                request = get(run / "request.json")["arguments"]
                if not request.get("material_bindings") and receipt.get("channel_count") == 1:
                    for item in receipt.get("synthesize_blueprint", {}).get("components", []):
                        ref = item.get("source_designator")
                        if ref in card["members"] and item.get("supplier_part"):
                            card["supplier_parts"][ref] = item["supplier_part"]
        except _BAD:
            pass
    card["missing_materials"] = [
        d for d in card["missing_materials"] if not card["supplier_parts"].get(d)
    ]
    if isinstance(aliases, dict):
        for group in card["pin_details"].values():
            for pin in group:
                if resolved := aliases.get(pin["net"].upper()):
                    pin["board_net"] = resolved
    return card


def display_group(card: Row) -> str:
    """仅用于工作台折叠展示。缺物料、逐脚网络或姿态时保留独立条目。"""
    if card["status"] != "COMPLETE" or not card["members"]:
        return str(card["id"])
    rows = []
    poses = card["relative_poses"]
    x0, y0, *_ = poses[min(poses)]
    for ref in card["members"]:
        pins = card["pin_details"].get(ref) or []
        mpn, value = card["materials"][ref]
        supplier = card.get("supplier_parts", {}).get(ref)
        material = ["供应商", supplier, value] if supplier else ["型号", mpn, value]
        nets = [(p["number"], p.get("board_net") or p["net"]) for p in pins]
        if (
            not material[1]
            or not nets
            or any(
                not pin or (not net and p.get("empty_pad_net") is not True)
                for (pin, net), p in zip(nets, pins, strict=True)
            )
        ):
            return str(card["id"])
        x, y, angle, side = poses[ref]
        rows.append(
            [
                ref,
                material,
                sorted(nets),
                round((x - x0) * 100),
                round((y - y0) * 100),
                float(angle) % 360.0,
                int(side),
            ]
        )
    return _key([card["library_id"], card["pad_count"], rows])


@reading_library()
def list_cards(home: Path, *, include_trashed: bool = False, render: bool = True) -> list[Row]:
    """仅读取当前绑定库。单个旧页或坏包不影响其他来源。"""
    try:
        marker = bound_library(home)
        base = _root(home, marker)
    except _BAD:
        return []
    cards: list[Row] = []
    for path in sorted((base / "cards").glob("card-*.json")):
        try:
            if path.is_symlink() or path.stat().st_size > 8 << 20:
                continue
            record = get(path)
            if record["library_id"] == marker["library_id"] and record["id"] == path.stem:
                cards.append(_archived_card(home, record, render=render))
        except _BAD:
            continue
    try:
        cards.extend(_native(marker, base, render=render))
    except _BAD:
        pass
    cards.extend(_standalone(base, marker, render=render))
    cards = [annotate(base, _label(base, card)) for card in cards]
    if not include_trashed:
        cards = [card for card in cards if not card.get("trashed")]
    return sorted(cards, key=lambda c: (c["title"], c["family_id"], -c["revision"]))


def save_card(home: Path, result: Row, request: Row) -> Row | None:
    """从成功回执保存助手端来源记录。每个版本只读，重复提取不覆盖旧版本。"""
    if result.get("ok") is not True or result.get("copper_free_verified") is False:
        return None
    try:
        marker = bound_library(home)
    except _BAD:
        return None
    base = _root(home, marker)
    name = str(request.get("name") or request.get("card_name") or "").strip()
    if result.get("source_library") and Path(result["source_library"]).resolve() == Path(
        marker["index"]
    ):
        # 绑定库已有原生图页的实时视图，不再复制一张同名卡。
        refs = sorted(result.get("source_members") or [])
        match = next(
            (
                c
                for c in _native(marker, base)
                if c["page"] == result.get("source_page_uuid") and c["members"] == refs
            ),
            None,
        )
        if match:
            return _label(base, match, name)
    record = _from_result(marker, result, request)
    if record is None:
        return None
    return _store_record(home, marker, record, name, str(result.get("run") or ""))


def _store_record(home: Path, marker: Row, record: Row, name: str, source_run: str) -> Row:
    """保存已核实的记录，与工作台个人卡共用版本和别名逻辑。"""
    base = _root(home, marker)
    directory = base / "cards"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (record["id"] + ".json")
    if target.is_file() and not target.is_symlink():
        # 源归档更新时局部几何可能完全没变。为新快照另存版本，避免一直命中不可用的旧摘要。
        previous = get(target).get("source_sha256")
        if previous and record.get("source_sha256") and previous != record["source_sha256"]:
            record["id"] = "card-" + _key([record["id"], record["source_sha256"]])
            target = directory / (record["id"] + ".json")
    if target.is_file() and not target.is_symlink():
        if read_note(base, marker["library_id"], record["id"]).get("trashed"):
            raise ValueError("该版本已在回收站，请从历史模块恢复，无需重复收藏")
        return _label(base, _archived_card(home, get(target)), name)
    revision = 0
    for path in directory.glob("card-*.json"):
        if path.is_symlink():
            continue
        try:
            old = get(path)
            if old["family_id"] == record["family_id"]:
                revision = max(revision, int(old["revision"]))
        except _BAD:
            continue
    record.update(revision=revision + 1, source_run=source_run)
    card = _archived_card(home, record)
    put(target, record, new=True)
    return _label(base, card, name)
