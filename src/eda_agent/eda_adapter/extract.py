"""按已确定的成员与导线范围加工派生记录流。不推断模块边界，不写工程或个人库。"""

import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

from .offline import read_epro2
from .pcb import FootprintInstance, read_host_pcb
from .pin_geometry import GeometryReadback, Point, locate_pins
from .records import read_documents
from .schematic import SchematicSnapshot, Segment, _inspect_stream
from .symbols import bind_pins, symbol_roles

Pin = tuple[str, str]


@dataclass(frozen=True, slots=True)
class WireCut:
    page: str
    wire: str
    segments: frozenset[str]
    pins: frozenset[Pin]
    source_net: str
    output_net: str


@dataclass(frozen=True, slots=True)
class Selection:
    """适配器内部的只读投影，等待公共契约确认后由执行器转换。"""

    project: str
    board: str
    host: str
    host_version: str
    archive_sha256: str
    design_digest: str
    members: frozenset[str]
    wires: tuple[WireCut, ...]


@dataclass(frozen=True, slots=True)
class DerivedRecords:
    content: bytes
    sha256: str
    kept_documents: tuple[str, ...]
    dropped_records: int
    explicit_nets: int


def _rewrite(raw: bytes, field: str, value: str) -> bytes:
    # 只替换顶层字段的 JSON 字符串值。避免重编码坐标、科学计数及同名嵌套属性。
    text = raw.decode()
    decoder = json.JSONDecoder()
    _, end = decoder.raw_decode(text)
    pos = end + 2

    def skip(i: int) -> int:
        while text[i] in " \t\r\n":
            i += 1
        return i

    pos = skip(pos) + 1
    while text[skip(pos)] != "}":
        key, pos = decoder.raw_decode(text, skip(pos))
        start = skip(skip(pos) + 1)
        old, pos = decoder.raw_decode(text, start)
        if key == field and isinstance(old, str):
            return (text[:start] + json.dumps(value, ensure_ascii=False) + text[pos:]).encode()
        pos = skip(pos)
        if text[pos] == ",":
            pos += 1
    raise ValueError("缺少可改写的网络字段")


def _label(cut: WireCut, used: set[str]) -> bytes:
    seed = json.dumps(["explicit-net", cut.page, cut.wire], separators=(",", ":")).encode()
    local = sha256(seed).hexdigest()[:16]
    if local in used:
        raise ValueError("派生网名属性标识冲突")
    used.add(local)
    header = {"type": "ATTR", "ticket": 1, "id": local}
    data = {
        "parentId": cut.wire,
        "key": "NET",
        "value": cut.output_net,
        "keyVisible": False,
        "valueVisible": False,
        "x": None,
        "y": None,
        "rotation": 0,
        "color": None,
        "fillColor": None,
        "fontFamily": None,
        "fontSize": None,
        "underline": None,
        "italic": None,
        "fontWeight": None,
        "align": "LEFT_BOTTOM",
        "zIndex": None,
    }
    return (
        "||".join(
            json.dumps(obj, ensure_ascii=False, separators=(",", ":")) for obj in (header, data)
        )
        + "|\n"
    ).encode()


def _points(lines: tuple[Segment, ...]) -> set[Point]:
    adjacent: dict[Point, set[Point]] = defaultdict(set)
    for line in lines:
        a, b = line.start_mil, line.end_mil
        if a == b:
            raise ValueError("裁切线段长度为零")
        adjacent[a].add(b)
        adjacent[b].add(a)
    if not adjacent:
        raise ValueError("裁切导线没有线段")
    todo = [next(iter(adjacent))]
    reached: set[Point] = set()
    while todo:
        point = todo.pop()
        if point not in reached:
            reached.add(point)
            todo.extend(adjacent[point] - reached)
    if reached != adjacent.keys():
        raise ValueError("裁切后导线分裂")
    return reached


def _part_pins(
    snapshot: SchematicSnapshot,
    selection: Selection,
    geometry: Mapping[str, GeometryReadback],
    parts: dict[str, FootprintInstance],
    keep: set[int],
    libraries: set[str],
) -> dict[Pin, tuple[str, Point, str]]:
    if geometry.keys() != selection.members:
        raise ValueError("几何读回范围不符")
    owners = {o.page: o for o in snapshot.owners if o.board == selection.board}
    roles = symbol_roles(snapshot)
    seen: set[str] = set()
    points: dict[Pin, tuple[str, Point, str]] = {}
    docs = {doc.uuid: doc for doc in snapshot.documents}
    for binding in bind_pins(snapshot):
        instance = binding.instance
        uid = instance.uid
        if binding.page not in owners or uid is None or uid not in selection.members:
            continue
        if uid in seen or not instance.symbol or roles.get(instance.symbol) != "PART":
            raise ValueError("组件身份多解或非物理元件")
        seen.add(uid)
        part = parts[uid]
        attrs = {a.data.get("key"): a.data.get("value") for a in instance.attributes}
        if (
            not part.device
            or not part.footprint
            or not part.designator
            or part.designator != instance.designator
            or attrs.get("Device") != part.device
            or attrs.get("Footprint") != part.footprint
        ):
            raise ValueError("元件引用不一致")
        metas = [r for r in docs[part.device].records if r.kind == "META"]
        refs = metas[0].data.get("attributes") if len(metas) == 1 else None
        if (
            not isinstance(refs, dict)
            or refs.get("Symbol") != instance.symbol
            or refs.get("Footprint") != part.footprint
        ):
            raise ValueError("器件库引用不一致")
        libraries.update((instance.symbol, part.device, part.footprint))
        keep.update(
            r.line for r in (instance.source, *instance.attributes, part.source, *part.attributes)
        )
        pins = locate_pins(
            snapshot, project=selection.project, binding=binding, readback=geometry[uid]
        )
        padnets: dict[str, set[str | None]] = defaultdict(set)
        for pad in part.pad_nets:
            padnets[pad.number].add(pad.net)
        if {p.number for p in pins} != padnets.keys():
            raise ValueError("引脚与焊盘覆盖不一致")
        for pin in pins:
            if not pin.number or pin.confirmed_mil is None:
                raise ValueError("引脚连接点缺证或冲突")
            names = padnets[pin.number]
            if len(names) != 1 or None in names:
                raise ValueError("同号焊盘网络不唯一")
            points[uid, pin.number] = (binding.page, pin.confirmed_mil, next(iter(names)) or "")
    if seen != selection.members:
        raise ValueError("缺少选中的图页元件")
    return points


def _crop_wires(
    snapshot: SchematicSnapshot,
    selection: Selection,
    points: dict[Pin, tuple[str, Point, str]],
    keep: set[int],
    rows: list[bytes],
    insert: dict[int, bytes],
) -> dict[Pin, str]:
    from fractions import Fraction

    sheets = {sheet.document.uuid: sheet for sheet in snapshot.sheets}
    groups = {(page, w.source.local_id): w for page, sheet in sheets.items() for w in sheet.groups}
    used = {page: {r.local_id for r in sheet.document.records} for page, sheet in sheets.items()}
    covered: dict[Pin, str] = {}
    seen: set[tuple[str, str]] = set()
    renames: dict[str, str] = {}
    reverse: dict[str, str] = {}
    for cut in selection.wires:
        key = (cut.page, cut.wire)
        group = groups.get(key)
        if (
            not group
            or group.source.kind != "WIRE"
            or key in seen
            or not cut.pins
            or not cut.source_net.strip()
            or not cut.output_net.strip()
            or any(ord(c) < 32 for c in cut.output_net)
        ):
            raise ValueError("导线范围或网名不明确")
        seen.add(key)
        if (
            group.net not in (None, "", cut.source_net)
            or renames.setdefault(cut.source_net, cut.output_net) != cut.output_net
            or reverse.setdefault(cut.output_net, cut.source_net) != cut.source_net
        ):
            raise ValueError("导线网名冲突、拆分或合并")
        segments = tuple(s for s in group.segments if s.source.local_id in cut.segments)
        if len(segments) != len(cut.segments):
            raise ValueError("线段不属于选中导线")
        vertices = _points(segments)
        hits = set()
        for pin, (page, point, net) in points.items():
            if page != cut.page:
                continue
            if point in vertices:
                if net != cut.source_net or pin in covered:
                    raise ValueError("导线触点多解或与焊盘网名不符")
                hits.add(pin)
            else:
                for line in segments:
                    if any(
                        not min(a, b) <= v <= max(a, b)
                        for a, b, v in zip(line.start_mil, line.end_mil, point, strict=True)
                    ):
                        continue
                    x, y, x1, y1, x2, y2 = map(
                        lambda n: Fraction(str(n)), (*point, *line.start_mil, *line.end_mil)
                    )
                    if (x - x1) * (y2 - y1) == (y - y1) * (x2 - x1):
                        raise ValueError("线段中部存在未核实的引脚接触")
        if hits != cut.pins:
            raise ValueError("连接点与裁切声明不符")
        for pin in hits:
            covered[pin] = cut.output_net
        keep.add(group.source.line)
        keep.update(s.source.line for s in segments)
        keep.update(a.line for a in group.attributes)
        labels = [a for a in group.attributes if a.data.get("key") == "NET"]
        if labels:
            label = labels[0]
            rows[label.line - 1] = _rewrite(rows[label.line - 1], "value", cut.output_net)
        else:
            insert[group.source.line] = _label(cut, used[cut.page])
    if covered.keys() != {k for k, (_, _, net) in points.items() if net}:
        raise ValueError("非空网络没有完整的显式导线")
    return covered


def derive_records(
    payload: bytes,
    *,
    max_bytes: int,
    selection: Selection,
    geometry: Mapping[str, GeometryReadback],
) -> DerivedRecords:
    """保留选定子电路和原封装位置，剔除宿主布线与无关文档。输出仅为待校验的派生记录流。"""
    if not selection.members or any(not uid.strip() for uid in selection.members):
        raise ValueError("裁切成员为空")
    archive = read_epro2(payload, max_bytes=max_bytes)
    snapshot = _inspect_stream(archive)
    if (
        snapshot.archive_sha256 != selection.archive_sha256
        or snapshot.design_digest != selection.design_digest
    ):
        raise ValueError("历史归档基线不符")
    host = read_host_pcb(
        snapshot,
        board=selection.board,
        primary_pcb=selection.host,
        expected_version=selection.host_version,
    )
    parts = {p.uid: p for p in host.components if p.uid and p.uid in selection.members}
    if host.findings or parts.keys() != selection.members:
        raise ValueError("历史主板元件缺失或冲突")
    rows = list(BytesIO(archive.content))
    keep: set[int] = set()
    libraries: set[str] = set()
    insert: dict[int, bytes] = {}
    points = _part_pins(snapshot, selection, geometry, parts, keep, libraries)
    covered = _crop_wires(snapshot, selection, points, keep, rows, insert)
    for uid, part in parts.items():
        for pad in part.pad_nets:
            keep.add(pad.source.line)
            if pad.net:
                index = pad.source.line - 1
                rows[index] = _rewrite(rows[index], "padNet", covered[uid, pad.number])
    pages = {page for page, _, _ in points.values()}
    if any(sheet.findings for sheet in snapshot.sheets if sheet.document.uuid in pages):
        raise ValueError("来源图页存在未解决的引用")
    schematics = {o.schematic for o in snapshot.owners if o.page in pages}
    if len(schematics) != 1 or None in schematics:
        raise ValueError("裁切范围跨原理图或归属未核实")
    selected = {selection.board, selection.host, *schematics, *pages, *libraries}
    for doc in snapshot.documents:
        if doc.uuid not in selected:
            continue
        if not doc.version:
            raise ValueError("来源文档版本缺失")
        keep.add(doc.head.line)
        for row in doc.records:
            if (
                doc.uuid in libraries
                or row.kind in ("CANVAS", "META")
                or (
                    doc.uuid == selection.host and row.kind in ("LAYER", "LAYER_PHYS", "LAYER_FILL")
                )
            ):
                keep.add(row.line)
            if row.line not in keep:
                continue
            if row.kind == "IMAGE" or row.data.get("images"):
                raise ValueError("外部图像依赖待核实")
            if doc.uuid in pages or doc.uuid == selection.host:
                if (
                    row.data.get("groupId") not in (None, "", 0)
                    or row.data.get("partitionId") is not None
                ):
                    raise ValueError("分组或分区依赖未核实")
    raw = b"".join(row + insert.get(n, b"") for n, row in enumerate(rows, 1) if n in keep)
    if len(raw) > max_bytes:
        raise ValueError("派生记录超过上限")
    derived = read_documents(raw)
    if {doc.uuid for doc in derived} != selected:
        raise ValueError("裁切后文档依赖不完整")
    return DerivedRecords(
        raw,
        sha256(raw).hexdigest(),
        tuple(doc.uuid for doc in derived),
        len(rows) - len(keep),
        len(selection.wires),
    )
