"""Read-only native schematic geometry and connectivity, in 10 mil page units."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, product
from pathlib import Path
from typing import Any

from .cbb_archive import _extract_symbol_pins, _part_pins
from .pin_geometry import native_pin
from .records import Document
from .schematic import Instance, SchematicSnapshot, Sheet, inspect_export

Box = tuple[float, float, float, float]
Point = tuple[float, float]
Pin = tuple[str, str]
Source = Path | bytes | SchematicSnapshot
DEFAULT_AREA: Box = (45.0, 220.0, 1125.0, 785.0)
PAD_X, PAD_BOTTOM, HEADER_H = 25.0, 20.0, 48.0
GAP_X, GAP_Y = 40.0, 35.0


def _snapshot(source: Source) -> SchematicSnapshot:
    if isinstance(source, SchematicSnapshot):
        return source
    return inspect_export(
        source.read_bytes() if isinstance(source, Path) else source, max_bytes=64 << 20
    )


def _meta(doc: Document) -> Mapping[str, Any]:
    return next((r.data for r in doc.records if r.kind == "META"), {})


def _pages(s: SchematicSnapshot) -> list[Sheet]:
    refs = {
        a.data.get("value")
        for t in s.sheets
        for i in t.instances
        for a in i.attributes
        if a.data.get("key") == "Reuse Block" and a.data.get("value")
    }
    definitions = {d.uuid for d in s.documents if d.kind == "SCH" and _meta(d).get("title") in refs}
    pages = [t for t in s.sheets if _meta(t.document).get("schematic") not in definitions]
    if not pages:
        raise ValueError("No independent schematic page")
    return pages


def _bounds(points: list[Point]) -> Box:
    if not points or not all(math.isfinite(v) for p in points for v in p):
        raise ValueError("Empty or invalid geometry")
    xs, ys = zip(*points, strict=True)
    return min(xs), min(ys), max(xs), max(ys)


def _label(d: Mapping[str, Any]) -> list[Point]:
    if (
        not (d.get("valueVisible") or d.get("keyVisible"))
        or d.get("x") is None
        or d.get("y") is None
    ):
        return []
    x, y = d["x"], d["y"]
    text = (str(d.get("key")) if d.get("keyVisible") else "") + str(d.get("value") or "")
    # Native exports do not carry rendered glyph metrics. Reserve both
    # directions when the editor chooses alignment at display time.
    h = float(d.get("fontSize") or 10)
    w = max(1, sum(1 if ord(c) > 127 else 0.7 for c in text)) * h
    if (d.get("rotation") or 0) % 180:
        w, h = h, w
    return [(x - w, y - h), (x + w, y + h)]


def _geometry(i: Instance, symbol: Document) -> list[Point]:
    d: Mapping[str, Any] = i.source.data
    points = [(d["x"], d["y"])]
    for r in symbol.records:
        if r.kind == "PART" and i.part in (r.local_id, r.data.get("title")) and r.data.get("BBOX"):
            body: Mapping[str, Any] = r.data
            x, y, u, v = body["BBOX"]
            for a, b in product((x, u), (y, v)):
                points.append(native_pin(d, dict(x=a, y=b, partId=i.part, rotation=0))[:2])
        if r.kind == "PIN" and r.data.get("partId") == i.part:
            points.append(native_pin(d, r.data)[:2])
    for attr in i.attributes:
        points.extend(_label(attr.data))
    return points


def _symbols(s: SchematicSnapshot) -> dict[str, Document]:
    return {d.uuid: d for d in s.documents if d.kind == "SYMBOL"}


def schematic_bbox(source: Source) -> Box:
    """Measure one CBB page in its native unshifted coordinate system."""
    s = _snapshot(source)
    (page,) = _pages(s)
    symbols = _symbols(s)
    points: list[Point] = []
    for i in page.instances:
        symbol = symbols[i.symbol or ""]
        if str(_meta(symbol).get("docType")) != "20":
            # Native insertion uses component origins and wire endpoints only.
            data: Mapping[str, Any] = i.source.data
            points.append((data["x"], data["y"]))
    for group in page.groups:
        for line in group.segments:
            for x, y in (line.start_mil, line.end_mil):
                points.append((x / 10, -y / 10))
    return _bounds(points)


@dataclass(frozen=True)
class Placement:
    instance_id: str
    schematic_x: float
    schematic_y: float
    bbox: Box
    members: tuple[str, ...] = ()
    page_index: int = 0
    page_name: str = "P1"
    frame_box: Box | None = None
    title_text: str = ""
    summary_text: str = ""


@dataclass(frozen=True)
class SchematicLayoutPlan:
    placements: tuple[Placement, ...]
    usable_area: Box
    coverage: float
    overlap_count: int
    overflow_warning: str | None
    suggested_pages: tuple[tuple[str, ...], ...]


def _clear(a: Box, b: Box, gap: float) -> bool:
    return any(a[k + 2] + gap <= b[k] or b[k + 2] + gap <= a[k] for k in (0, 1))


def _pack(
    boxes: Mapping[str, Box],
    area: Box,
    gap: float,
    fixed: Mapping[str, Point],
    members: Mapping[str, tuple[str, ...]],
) -> SchematicLayoutPlan:
    left, top, right, bottom = area
    if (
        not all(map(math.isfinite, (*area, gap)))
        or gap < 0
        or left >= right
        or top >= bottom
        or fixed.keys() - boxes.keys()
    ):
        raise ValueError("Invalid layout constraints")
    result: list[Placement] = []
    pages: list[list[str]] = [[]]
    occupied: list[Box] = []
    offset = 0.0
    overflow = False
    coverage = 0.0
    for key in [k for k in boxes if k in fixed] + [k for k in boxes if k not in fixed]:
        x, y, u, v = boxes[key]
        w, h = u - x, v - y
        if key in fixed:
            dx, dy = fixed[key]
            if not all(map(math.isfinite, (dx, dy))):
                raise ValueError("Invalid fixed anchor")
            box = (x + dx, y + dy, u + dx, v + dy)
        else:
            # Bottom-left packing uses actual previous edges, not a fixed pitch.
            xs = sorted({left + offset, *(b[2] + gap for b in occupied)})
            ys = sorted({top, *(b[3] + gap for b in occupied)})
            candidate = next(
                (
                    (a, b, a + w, b + h)
                    for b, a in product(ys, xs)
                    if a >= left + offset
                    and b >= top
                    and a + w <= right + offset
                    and b + h <= bottom
                    and all(_clear((a, b, a + w, b + h), o, gap) for o in occupied)
                ),
                None,
            )
            if candidate is None:
                overflow = True
                if occupied:
                    offset = max(right + offset, max(b[2] for b in occupied)) + gap - left
                    occupied = []
                    pages.append([])
                candidate = (left + offset, top, left + offset + w, top + h)
            box = candidate
            dx, dy = box[0] - x, box[1] - y
        overflow |= box[0] < left or box[1] < top or box[2] > right or box[3] > bottom
        coverage += max(0.0, min(right, box[2]) - max(left, box[0])) * max(
            0.0, min(bottom, box[3]) - max(top, box[1])
        )
        occupied.append(box)
        pages[-1].append(key)
        result.append(Placement(key, dx, dy, box, members.get(key, ())))
    overlaps = sum(not _clear(a.bbox, b.bbox, 0) for a, b in combinations(result, 2))
    return SchematicLayoutPlan(
        tuple(result),
        area,
        coverage / ((right - left) * (bottom - top)),
        overlaps,
        "Outside usable area. Rebase suggested pages or enlarge sheet." if overflow else None,
        tuple(tuple(p) for p in pages if p),
    )


def _template_area(s: SchematicSnapshot) -> Box:
    default = next((_meta(d).get("defaultSheet") for d in s.documents if d.kind == "CONFIG"), None)
    devices = {d.uuid: _meta(d).get("attributes") or {} for d in s.documents if d.kind == "DEVICE"}
    preferred = devices.get(str(default), {}).get("Symbol", default)
    placed = {i.symbol: i for page in s.sheets for i in page.instances if not i.designator}
    frames = [d for d in _symbols(s).values() if str(_meta(d).get("docType")) == "20"]
    if not frames:
        return DEFAULT_AREA
    frame = min(frames, key=lambda d: (d.uuid != preferred, d.uuid not in placed, d.uuid))
    values: dict[Any, Any] = {
        r.data["key"]: r.data.get("value") for r in frame.records if r.kind == "ATTR"
    }
    instance = placed.get(frame.uuid)
    attrs = {r.data["key"]: r.data.get("value") for r in instance.attributes} if instance else {}
    device = devices.get(str(attrs.get("Device", default)), {})
    if device.get("Symbol") == frame.uuid:
        values.update(device)
    values.update(attrs)
    if not values.get("Width") or not values.get("Height"):
        return DEFAULT_AREA
    sx, sy = float(values["Width"]) / 1170, float(values["Height"]) / 825
    a, b, c, d = DEFAULT_AREA
    return a * sx, b * sy, c * sx, d * sy


def _width(text: str, size: int) -> float:
    return sum(size * (0.7 if c.isascii() and c not in "MW@" else 1) for c in text)


def _fit(text: str, width: float, size: int) -> str:
    """Reserve an ellipsis only when the full line does not fit."""
    text = " ".join(text.split())
    if _width(text, size) <= width:
        return text
    used = float(size)
    for index, char in enumerate(text):
        used += _width(char, size)
        if used > width:
            return text[:index].rstrip() + "…"
    return text


def _caption(
    name: str,
    key: str,
    ports: Mapping[str, str | None],
    changes: Mapping[str, Sequence[str]],
    width: float,
) -> tuple[str, str]:
    width -= 24
    tag = f" [{key}]" if name != key else ""
    if _width(tag, 14) + 14 > width:
        title = _fit(key, width, 14)
    else:
        title = _fit(name, width - _width(tag, 14), 14) + tag
    labels = [f"{k}→{v}" for k, v in ports.items() if v and k != v]
    labels.extend(k for k, v in ports.items() if not v or k == v)
    suffix = ""
    if changes:
        edits = ", ".join(f"{k}={v[1]}" for k, v in changes.items())
        suffix = " | " + _fit(f"改参: {edits}", width * 0.5, 10)
    available = width - _width(suffix, 10)
    summary = "端口: " + ", ".join(labels) if labels else f"功能: {name}"
    while len(labels) > 1 and _width(summary, 10) > available:
        labels.pop()
        summary = "端口: " + ", ".join(labels) + "…"
    return title, _fit(summary, available, 10) + suffix


def _occupied(source: Source) -> list[Box]:
    """归档纵轴向下，原生放置接口纵轴向上。沿用相同的 10 mil 单位。"""
    snap = _snapshot(source)
    pages = _pages(snap)
    if len(pages) != 1:
        raise ValueError("增量放置要求唯一宿主图页")
    page, symbols = pages[0], _symbols(snap)
    boxes = []
    for part in page.instances:
        symbol = symbols.get(part.symbol or "")
        if not symbol:
            raise ValueError("原理图符号缺少占位证据")
        if str(_meta(symbol).get("docType")) != "20":
            boxes.append(_bounds([(x, -y) for x, y in _geometry(part, symbol)]))
    for group in page.groups:
        for line in group.segments:
            boxes.append(_bounds([(x / 10, y / 10) for x, y in (line.start_mil, line.end_mil)]))
    for record in page.document.records:
        if record.kind == "ATTR" and (labels := _label(record.data)):
            boxes.append(_bounds([(x, -y) for x, y in labels]))
    return boxes


def _fill_page(
    keys: Sequence[str],
    sizes: Mapping[str, Point],
    area: Box,
    gap: Point,
    pinned: Mapping[str, Box],
    obstacles: Sequence[Box] = (),
) -> dict[str, Box]:
    """Pack from the upper left, trying exposed edges before opening another row."""
    left, bottom, right, top = area
    gx, gy = gap
    page = dict(pinned)
    for key in keys:
        w, h = sizes[key]
        occupied = (*obstacles, *page.values())
        xs = sorted({left, *(b[2] + gx for b in occupied)})
        ys = sorted({top, *(b[1] - gy for b in occupied)}, reverse=True)
        for y, x in product(ys, xs):
            if (
                left <= x
                and x + w <= right
                and bottom <= y - h
                and y <= top
                and all(
                    x + w + gx <= a or c + gx <= x or y + gy <= b or d + gy <= y - h
                    for a, b, c, d in occupied
                )
            ):
                page[key] = (x, y - h, x + w, y)
                break
    if pinned or obstacles or not page:
        return page
    dx = (right - max(b[2] for b in page.values())) / 2
    dy = (bottom - min(b[1] for b in page.values())) / 2
    return {k: (a + dx, b + dy, c + dx, d + dy) for k, (a, b, c, d) in page.items()}


def plan_cbb_schematic_placements(
    instances: Mapping[str, Source],
    *,
    usable_area: Box | None = None,
    spacing: float | None = None,
    fixed: Mapping[str, Point] | None = None,
    groups: Mapping[str, str] | None = None,
    template: Source | None = None,
    protect_existing: bool = False,
    names: Mapping[str, str] | None = None,
    ports: Mapping[str, Mapping[str, str | None]] | None = None,
    overrides: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
) -> SchematicLayoutPlan:
    """API anchors are circuit top-left corners. bbox uses (xmin,ymin,xmax,ymax)."""
    fixed = fixed or {}
    if protect_existing and template is None:
        raise ValueError("增量放置缺少宿主图页")
    obstacles = _occupied(template) if protect_existing and template is not None else []
    gap = (GAP_X, GAP_Y) if spacing is None else (spacing, spacing)
    if usable_area is None:
        source = template if template is not None else next(iter(instances.values()), None)
        usable_area = _template_area(_snapshot(source)) if source is not None else DEFAULT_AREA
    left, bottom, right, top = usable_area
    if (
        not all(map(math.isfinite, (*usable_area, *gap)))
        or min(gap) < 0
        or left >= right
        or bottom >= top
        or fixed.keys() - instances.keys()
    ):
        raise ValueError("Invalid layout constraints")
    sizes: dict[str, Point] = {}
    pinned: dict[str, Box] = {}
    clusters: dict[str, list[str]] = defaultdict(list)
    margins: dict[str, Box] = {}
    for key, raw in instances.items():
        a, b, c, d = schematic_bbox(raw)
        w, h = c - a, d - b
        lx = rx = above = below = 0.0
        if protect_existing:
            # 原生锚点只含器件原点和线端。另留出超出锚点框的符号、引脚和文字。
            bounds = _occupied(raw)
            lx = max(0.0, a - min(box[0] for box in bounds))
            rx = max(0.0, max(box[2] for box in bounds) - c)
            above = max(0.0, max(box[3] for box in bounds) + b)
            below = max(0.0, -d - min(box[1] for box in bounds))
        margins[key] = lx, below, rx, above
        if key in fixed:
            x, y = fixed[key]
            if not all(map(math.isfinite, (x, y))):
                raise ValueError("Invalid fixed anchor")
            pinned[key] = (x - lx, y - h - below, x + w + rx, y + above)
            if protect_existing and any(not _clear(pinned[key], old, 1e-6) for old in obstacles):
                raise ValueError(f"{key} 原理图位置与既有宿主符号或导线重叠")
        else:
            sizes[key] = (w + lx + rx + 2 * PAD_X, h + above + below + HEADER_H + PAD_BOTTOM)
            clusters[(groups or {}).get(key, "")].append(key)
    if any(w > right - left or h > top - bottom for w, h in sizes.values()):
        # No amount of pagination can fit an indivisible oversized circuit.
        return SchematicLayoutPlan(
            (), usable_area, 0, 0, "单个模块超出绘图区，请扩大图框", tuple((k,) for k in instances)
        )
    for keys in clusters.values():
        keys.sort(key=lambda k: (-sizes[k][1], -sizes[k][0], k))
    order = [key for keys in clusters.values() for key in keys]
    page = _fill_page(order, sizes, usable_area, gap, pinned, obstacles)
    if len(page) < len(instances) and len(clusters) > 1:
        for axis in (1, 0):
            order.sort(key=lambda k: -sizes[k][axis])
            page = _fill_page(order, sizes, usable_area, gap, pinned, obstacles)
            if len(page) == len(instances):
                break
    pages: list[tuple[str, dict[str, Box]]] = []
    if protect_existing and len(page) != len(instances):
        raise ValueError("既有宿主图页没有足够空位，禁止自动增页或覆盖原电路")
    if len(page) == len(instances):
        if page:
            pages.append(("", page))
    else:
        if pinned:
            pages.append(("指定位置", pinned))
        for group, keys in clusters.items():
            remaining = keys
            while remaining:
                page = _fill_page(remaining, sizes, usable_area, gap, {})
                if not page:
                    raise ValueError("模块无法放入图框")
                pages.append((group, page))
                remaining = [k for k in remaining if k not in page]

    result = []
    covered = 0.0
    overlaps = 0
    for index, (group, page) in enumerate(pages):
        label = re.sub(r"[^\w-]+", "_", group).strip("_")[:24] or "模块"
        page_name = "P1" if len(pages) == 1 else f"P{index + 1}_{label}"
        overlaps += sum(not _clear(a, b, 0) for a, b in combinations(page.values(), 2))
        for key, (x, low, end, y) in page.items():
            covered += max(0.0, min(end, right) - max(left, x)) * max(
                0.0, min(y, top) - max(bottom, low)
            )
            frame = None
            title = summary = ""
            if key not in pinned:
                frame = (x, y, end - x, y - low)
                title, summary = _caption(
                    (names or {}).get(key, group or key),
                    key,
                    (ports or {}).get(key, {}),
                    (overrides or {}).get(key, {}),
                    frame[2],
                )
                x, low, end, y = x + PAD_X, low + PAD_BOTTOM, end - PAD_X, y - HEADER_H
            lx, below, rx, above = margins[key]
            x, low, end, y = x + lx, low + below, end - rx, y - above
            result.append(
                Placement(
                    key,
                    x,
                    y,
                    (x, low, end, y),
                    page_index=index,
                    page_name=page_name,
                    frame_box=frame,
                    title_text=title,
                    summary_text=summary,
                )
            )
    coverage = covered / ((right - left) * (top - bottom) * max(1, len(pages)))
    return SchematicLayoutPlan(
        tuple(result),
        usable_area,
        coverage,
        overlaps,
        None,
        tuple(tuple(page) for _, page in pages),
    )


def plan_schematic_partition_layout(
    source: Source,
    modules: Mapping[str, Sequence[str]] | None = None,
    *,
    usable_area: Box = DEFAULT_AREA,
    spacing: float = 150,
) -> SchematicLayoutPlan:
    """Allocate component regions without editing wires. Keep unassigned parts by native group."""
    s = _snapshot(source)
    symbols = _symbols(s)
    assigned = {uid: k for k, ids in (modules or {}).items() for uid in ids}
    if len(assigned) != sum(map(len, (modules or {}).values())):
        raise ValueError("Duplicate member")
    regions: dict[str, list[Point]] = defaultdict(list)
    members: dict[str, list[str]] = defaultdict(list)
    seen: set[str] = set()
    for page in _pages(s):
        for i in page.instances:
            if not i.designator:
                continue
            uid = i.uid or i.source.local_id
            if uid in seen:
                raise ValueError("Ambiguous component UID")
            seen.add(uid)
            key = assigned.get(uid, str(i.source.data.get("groupId") or page.document.uuid))
            members[key].append(uid)
            regions[key].extend(_geometry(i, symbols[i.symbol or ""]))
    if assigned.keys() - seen:
        raise ValueError("Unknown component UID")
    return _pack(
        {k: _bounds(regions[k]) for k in sorted(regions)},
        usable_area,
        spacing,
        {},
        {k: tuple(sorted(v)) for k, v in members.items()},
    )


Table = Mapping[Pin, Any]


class _Circuit:
    """Union pin, wire and label nodes. Only pin sets survive canonicalization."""

    def __init__(self, *, case_insensitive_nets: bool = False) -> None:
        self.parent: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        self.names: dict[tuple[Any, ...], str] = {}
        self.components: dict[str, tuple[str, ...]] = {}
        self.pins: set[Pin] = set()
        self.contacts: set[Pin] = set()
        # 端点是本实例内的电气短接，不是全板同名的电源标志。
        self.short_nodes: set[tuple[Any, ...]] = set()
        self.case_insensitive_nets = case_insensitive_nets

    def root(self, node: tuple[Any, ...]) -> tuple[Any, ...]:
        while node in self.parent:
            parent = self.parent[node]
            self.parent[node] = self.parent.get(parent, parent)
            node = self.parent[node]
        return node

    def join(self, a: tuple[Any, ...], b: tuple[Any, ...]) -> None:
        a, b = self.root(a), self.root(b)
        if a != b:
            self.parent[b] = a

    def label(self, node: tuple[Any, ...], name: str, anonymous: bool = False) -> None:
        if name:
            norm = name.upper() if (self.case_insensitive_nets and not anonymous) else name
            label = ("anonymous" if anonymous else "net", norm)
            self.join(node, label)
            if not anonymous:
                self.names[label] = norm

    def partitions(self) -> dict[Pin, tuple[frozenset[Pin], bool, tuple[str, ...]]]:
        peers: dict[tuple[Any, ...], set[Pin]] = defaultdict(set)
        names: dict[tuple[Any, ...], set[str]] = defaultdict(set)
        for p in self.pins:
            peers[self.root(p)].add(p)
        for node, name in self.names.items():
            names[self.root(node)].add(name)
        return {
            p: (
                frozenset(peers[self.root(p)]),
                p in self.contacts or len(peers[self.root(p)]) > 1,
                tuple(sorted(names[self.root(p)])),
            )
            for p in self.pins
        }


def _circuit(
    source: Source | Table,
    *,
    allow_dangling_line_groups: bool = False,
    case_sensitive_nets: bool = False,
) -> _Circuit:
    # ECO 核对需要保留原始网名分区，同时兼容原生图页的悬空图元和电源符号。
    c = _Circuit(case_insensitive_nets=allow_dangling_line_groups and not case_sensitive_nets)
    if isinstance(source, Mapping):
        for p, row in source.items():
            c.pins.add(p)
            if not isinstance(row, Mapping):
                row = {"net": row}
            c.components[p[0]] = tuple(str(row.get(k) or "") for k in ("value", "footprint"))
            groups = row.get("wire_groups", ())
            for group in groups:
                c.join(p, ("wire", group if isinstance(group, str) else tuple(group)))
            names = row.get("nets", ())
            for name in names:
                c.label(p, name)
            net = row.get("net") or ""
            c.label(p, net, row.get("anonymous", net.startswith("$")))
            if row.get("touched", bool(net or names or groups)):
                c.contacts.add(p)
        return c
    s = _snapshot(source)
    symbols = _symbols(s)
    devices = {d.uuid: _meta(d).get("attributes") or {} for d in s.documents if d.kind == "DEVICE"}
    blocked_codes = (
        {"ATTRIBUTE_AMBIGUOUS", "LINE_GROUP_EMPTY"}
        if allow_dangling_line_groups
        else {"ATTRIBUTE_AMBIGUOUS", "LINE_GROUP_DANGLING", "LINE_GROUP_EMPTY"}
    )
    for page in _pages(s):
        if any(f.code in blocked_codes for f in page.findings):
            raise ValueError("Incomplete schematic records")
        points: dict[Point, list[tuple[Any, ...]]] = defaultdict(list)

        def _pt_key(pt: Point) -> Point:
            return (round(pt[0], 3), round(pt[1], 3))

        for g in page.groups:
            if g.source.kind != "WIRE":
                raise ValueError("Unsupported bus connectivity")
            for line in g.segments:
                node = ("wire", page.document.uuid, line.source.local_id)
                c.label(node, g.net or "")
                points[_pt_key(line.start_mil)].append(node)
                points[_pt_key(line.end_mil)].append(node)
        for i in page.instances:
            sym = symbols.get(i.symbol or "")
            if not sym:
                raise ValueError("Unresolved symbol")
            attrs = {str(a.data["key"]): a.data.get("value") for a in i.attributes}
            defaults = devices.get(str(attrs.get("Device")), {})
            des = i.designator
            if des:
                identity = tuple(
                    str(attrs.get(k) or defaults.get(k) or "")
                    for k in ("Value", "Footprint", "Manufacturer Part")
                )
                if c.components.setdefault(des, identity) != identity:
                    raise ValueError("Conflicting component identity")
            all_pins = _extract_symbol_pins(sym)
            if not all_pins:
                continue
            pins = _part_pins(all_pins, i.part)
            if not pins:
                raise ValueError("Unresolved part")
            for pin in pins:
                x, y, _ = native_pin(i.source.data, pin["source"])
                pos = _pt_key((x * 10, -y * 10))
                if not des:
                    if (
                        _meta(sym).get("docType") == 22
                        and _meta(sym).get("title") == "Short-Symbol"
                    ):
                        if len(pins) != 2:
                            raise ValueError("短接符号必须有两个引脚")
                        tie = ("short", page.document.uuid, i.source.local_id)
                        c.short_nodes.add(tie)
                        points[pos].append(tie)
                        continue
                    name = (
                        attrs.get("NET")
                        or attrs.get("Name")
                        or attrs.get("Global Net Name")
                        or defaults.get("Global Net Name")
                        or defaults.get("Name")
                    )
                    if not name and allow_dangling_line_groups:
                        sym_name = next(
                            (
                                str(r.data.get("value") or "")
                                for r in sym.records
                                if r.kind == "ATTR" and r.data.get("key") == "Symbol"
                            ),
                            "",
                        )
                        if sym_name.startswith("Ground-"):
                            name = sym_name.split("-", 1)[1]
                        elif sym_name:
                            name = sym_name
                    if not name:
                        raise ValueError("Unnamed electrical symbol")
                    flag = ("flag", page.document.uuid, i.source.local_id)
                    c.label(flag, str(name))
                    points[pos].append(flag)
                    continue
                p = (des, pin["number"])
                if not p[1] or p in c.pins:
                    raise ValueError("Missing or duplicate pin number")
                c.pins.add(p)
                points[pos].append(p)
        # T junctions connect at endpoints. Interior crossings alone do not.
        for pos, nodes in points.items():
            for group in page.groups:
                for line in group.segments:
                    if line.contains(pos):
                        nodes.append(("wire", page.document.uuid, line.source.local_id))
            for other in nodes[1:]:
                c.join(nodes[0], other)
            if len(nodes) > 1:
                c.contacts.update(p for p in nodes if p in c.pins)
    return c


def verify_schematic_netlist_equivalence(
    before: Source | Table,
    after: Source | Table,
    *,
    allow_dangling_line_groups: bool = False,
) -> dict[str, Any]:
    """Compare archives or (designator, pin) tables. '$' shorthand is anonymous.
    Explicit NET attributes and entries in 'nets' are always literal.
    """
    a = _circuit(before, allow_dangling_line_groups=allow_dangling_line_groups)
    b = _circuit(after, allow_dangling_line_groups=allow_dangling_line_groups)
    left, right = a.partitions(), b.partitions()
    missing = sorted(a.components.keys() - b.components.keys())
    extra = sorted(b.components.keys() - a.components.keys())
    changed = sorted(
        k for k in a.components.keys() & b.components.keys() if a.components[k] != b.components[k]
    )
    mismatches: list[dict[str, Any]] = []
    labels = []
    for pin in sorted(a.pins | b.pins):
        old, new = left.get(pin), right.get(pin)
        if old is None or new is None:
            mismatches.append(dict(pin=pin, reason="missing_pin" if new is None else "extra_pin"))
            continue
        if old[:2] != new[:2]:
            lost, gained = old[0] - new[0], new[0] - old[0]
            reason = (
                "rewired"
                if lost and gained
                else "merge"
                if gained
                else "split"
                if lost
                else "contact"
            )
            mismatches.append(
                dict(
                    pin=pin,
                    reason=reason,
                    lost=sorted(lost),
                    gained=sorted(gained),
                    connected=new[1],
                )
            )
        if old[2] != new[2]:
            labels.append(dict(pin=pin, before=old[2], after=new[2]))
    return dict(
        equivalent=not any((missing, extra, changed, mismatches, labels)),
        missing_components=missing,
        extra_components=extra,
        changed_components=changed,
        pin_connectivity_mismatches=mismatches,
        named_net_mismatches=labels,
        summary=dict(
            components_before=len(a.components),
            components_after=len(b.components),
            pins_before=len(left),
            pins_after=len(right),
        ),
    )
