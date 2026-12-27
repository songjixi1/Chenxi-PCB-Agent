"""从图页提取带行号的事实，按页解析引用，保留未能归组的记录。"""

import math
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from .content import design_digest
from .offline import ArchiveStream, read_epro2
from .records import Atom, Document, read_documents, required_text


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    lines: tuple[int, ...]


Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class Segment:
    source: Atom
    start_mil: tuple[float, float]
    end_mil: tuple[float, float]

    def contains(self, point: Point) -> bool:
        if any(
            not min(a, b) <= v <= max(a, b)
            for a, b, v in zip(self.start_mil, self.end_mil, point, strict=True)
        ):
            return False
        x, y, x1, y1, x2, y2 = map(
            lambda n: Fraction(str(n)), (*point, *self.start_mil, *self.end_mil)
        )
        return (x - x1) * (y2 - y1) == (y - y1) * (x2 - x1)


def connected_vertices(lines: tuple[Segment, ...]) -> set[Point]:
    adjacent: dict[Point, set[Point]] = defaultdict(set)
    for line in lines:
        a, b = line.start_mil, line.end_mil
        if a == b:
            raise ValueError("线段长度为零")
        adjacent[a].add(b)
        adjacent[b].add(a)
    if not adjacent:
        raise ValueError("导线没有线段")
    todo = [next(iter(adjacent))]
    reached: set[Point] = set()
    while todo:
        point = todo.pop()
        if point not in reached:
            reached.add(point)
            todo.extend(adjacent[point] - reached)
    if reached != adjacent.keys():
        raise ValueError("导线分裂")
    return reached


@dataclass(frozen=True, slots=True)
class WireGroup:
    source: Atom
    segments: tuple[Segment, ...]
    net: str | None
    attributes: tuple[Atom, ...]


@dataclass(frozen=True, slots=True)
class Instance:
    source: Atom
    uid: str | None
    designator: str | None
    symbol: str | None
    part: str | None
    attributes: tuple[Atom, ...]


@dataclass(frozen=True, slots=True)
class Sheet:
    document: Document
    instances: tuple[Instance, ...]
    groups: tuple[WireGroup, ...]
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class PageOwner:
    page: str
    schematic: str | None
    board: str | None
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class SchematicSnapshot:
    archive_sha256: str
    documents: tuple[Document, ...]
    sheets: tuple[Sheet, ...]
    owners: tuple[PageOwner, ...]
    merged_resources: tuple[str, ...] = ()

    @property
    def design_digest(self) -> str:
        return design_digest(
            (doc.head.content_hash, (row.content_hash for row in (*doc.records, *doc.tombstones)))
            for doc in self.documents
        )


def _coord(atom: Atom, key: str) -> float:
    raw = atom.data.get(key)
    if isinstance(raw, bool) or not isinstance(raw, (float, int)):
        raise ValueError(f"第 {atom.line} 行缺少有效坐标")
    try:
        # 与引脚几何统一，先按归档十进制换算，再转浮点。禁止容差吸附端点。
        mil = float(Decimal(str(raw)) * 10)
    except OverflowError as error:
        raise ValueError(f"第 {atom.line} 行坐标越界") from error
    if not math.isfinite(mil):
        raise ValueError(f"第 {atom.line} 行坐标越界")
    return mil


def _segment(atom: Atom) -> Segment:
    direction = atom.data.get("yAxisDirection", "down")
    if direction not in ("up", "down"):
        raise ValueError(f"第 {atom.line} 行坐标方向不明")
    # 内部统一采用 Y 向上的原理图 mil 坐标，不与 PCB 坐标混用。
    sign = 1 if direction == "up" else -1
    return Segment(
        atom,
        (_coord(atom, "startX"), sign * _coord(atom, "startY")),
        (_coord(atom, "endX"), sign * _coord(atom, "endY")),
    )


def _attributes(rows: tuple[Atom, ...], findings: list[Finding]) -> dict[str, str]:
    grouped: dict[str, list[Atom]] = defaultdict(list)
    for row in rows:
        grouped[required_text(row.data, "key", row.line)].append(row)
    result: dict[str, str] = {}
    for key, atoms in grouped.items():
        if len(atoms) > 1:
            findings.append(Finding("ATTRIBUTE_AMBIGUOUS", tuple(a.line for a in atoms)))
            continue
        field = atoms[0].data.get("value")
        if not isinstance(field, str) or (not field.strip() and not (key == "NET" and field == "")):
            findings.append(Finding("ATTRIBUTE_VALUE_UNKNOWN", (atoms[0].line,)))
            continue
        result[key] = field
    return result


def read_page(document: Document) -> Sheet:
    if document.kind != "SCH_PAGE":
        raise ValueError("只允许投影原理图页")
    findings: list[Finding] = []
    if document.version is None:
        findings.append(Finding("DOCUMENT_VERSION_MISSING", (document.head.line,)))
    records = {row.local_id: row for row in document.records}
    attrs: dict[str, list[Atom]] = defaultdict(list)
    lines: dict[str, list[Segment]] = defaultdict(list)
    for row in document.records:
        if row.kind == "LINE":
            group = required_text(row.data, "lineGroup", row.line)
            if group not in records or records[group].kind not in ("WIRE", "BUS"):
                findings.append(Finding("LINE_GROUP_DANGLING", (row.line,)))
                continue
            lines[group].append(_segment(row))
        elif row.kind == "ATTR":
            parent = required_text(row.data, "parentId", row.line)
            if parent not in records:
                findings.append(Finding("ATTRIBUTE_PARENT_MISSING", (row.line,)))
            else:
                attrs[parent].append(row)
    groups: list[WireGroup] = []
    instances: list[Instance] = []
    by_uid: dict[str, list[int]] = defaultdict(list)
    for row in document.records:
        if row.kind not in ("WIRE", "BUS", "COMPONENT"):
            continue
        attributes = tuple(attrs[row.local_id])
        values = _attributes(attributes, findings)
        if row.kind == "COMPONENT":
            uid = values.get("Unique ID")
            part = row.data.get("partId")
            part_id = part if isinstance(part, str) and part.strip() else None
            instances.append(
                Instance(
                    row, uid, values.get("Designator"), values.get("Symbol"), part_id, attributes
                )
            )
            if uid is not None:
                by_uid[uid].append(row.line)
            elif "Designator" in values:
                findings.append(Finding("COMPONENT_UID_MISSING", (row.line,)))
        else:
            segments = tuple(lines[row.local_id])
            if not segments:
                findings.append(Finding("LINE_GROUP_EMPTY", (row.line,)))
            groups.append(WireGroup(row, segments, values.get("NET"), attributes))
    for sources in by_uid.values():
        if len(sources) > 1:
            findings.append(Finding("COMPONENT_UID_AMBIGUOUS", tuple(sources)))
    return Sheet(document, tuple(instances), tuple(groups), tuple(findings))


def _owner(page: Document, docs: dict[str, Document]) -> PageOwner:
    def parent(doc: Document, key: str, kind: str) -> Document | None:
        rows = [r for r in doc.records if r.kind == "META"]
        if len(rows) != 1 or rows[0].local_id != "META":
            return None
        uid = rows[0].data.get(key)
        target = docs.get(uid) if isinstance(uid, str) else None
        return target if target is not None and target.kind == kind else None

    schematic = parent(page, "schematic", "SCH")
    if schematic is None:
        return PageOwner(
            page.uuid, None, None, (Finding("SCHEMATIC_UNRESOLVED", (page.head.line,)),)
        )
    board = parent(schematic, "board", "BOARD")
    if board is None:
        return PageOwner(
            page.uuid, schematic.uuid, None, (Finding("BOARD_UNRESOLVED", (schematic.head.line,)),)
        )
    return PageOwner(page.uuid, schematic.uuid, board.uuid, ())


def inspect_schematic(payload: bytes, *, max_bytes: int) -> SchematicSnapshot:
    """只读离线归档。保留符号与 PCB 等文档供后续核验，不把物理件数等同于实例数。"""
    return _inspect_stream(read_epro2(payload, max_bytes=max_bytes))


def inspect_export(payload: bytes, *, max_bytes: int) -> SchematicSnapshot:
    """仅供只读构图。保留删除证据，不改变写入前清单与裁切的严格解析。"""
    if len(payload) > max_bytes:
        raise ValueError("归档超过上限")
    return _inspect_stream(read_epro2(payload, max_bytes=max_bytes), exported=True)


def snapshot_from_documents(
    archive_sha256: str, documents: tuple[Document, ...]
) -> SchematicSnapshot:
    """由已解码文档构造只读快照；供严格导出与历史工程容错挖掘共用同一投影规则。"""
    sheets = tuple(read_page(doc) for doc in documents if doc.kind == "SCH_PAGE")
    if not sheets:
        raise ValueError("归档缺少原理图页")
    docs = {doc.uuid: doc for doc in documents}
    return SchematicSnapshot(
        archive_sha256,
        documents,
        sheets,
        tuple(_owner(sheet.document, docs) for sheet in sheets),
    )


def _inspect_stream(archive: ArchiveStream, *, exported: bool = False) -> SchematicSnapshot:
    return snapshot_from_documents(
        archive.archive_sha256, read_documents(archive.content, exported=exported)
    )
