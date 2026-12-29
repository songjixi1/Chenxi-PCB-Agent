"""历史工程限于本地只读解码，保留宽容读取的缺项，不提供会话或写入操作。"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property, lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from eda_agent.eda_adapter.board_ingest import (
    extract_generic_board_from_epro2,
    extract_generic_board_from_snapshot,
)
from eda_agent.eda_adapter.host_scope import _meta as _meta
from eda_agent.eda_adapter.host_scope import host_pcbs as host_pcbs
from eda_agent.eda_adapter.offline import read_epro2
from eda_agent.eda_adapter.records import LIBRARY_KINDS, read_documents
from eda_agent.eda_adapter.records import Document as Document
from eda_agent.eda_adapter.schematic import Finding, PageOwner, inspect_export, read_page
from eda_agent.eda_adapter.schematic import SchematicSnapshot as SchematicSnapshot
from eda_agent.eda_adapter.symbols import PinBinding, bind_pins

from .historical_projection import project_endpoints as project_endpoints

MAX_ARCHIVE_BYTES = 64 << 20


def read_historical_board(
    path: Path, *, project_uuid: str = "", project_name: str = ""
) -> dict[str, Any]:
    """只读加载板级事实，供历史初排与归档复核使用。"""
    return extract_generic_board_from_epro2(
        path, project_uuid=project_uuid, project_name=project_name
    )


def historical_board(
    snapshot: SchematicSnapshot, *, archive_sha256: str, project_name: str, include_3d: bool = False
) -> dict[str, Any]:
    hosts = host_pcbs(snapshot.documents)
    board = extract_generic_board_from_snapshot(
        snapshot,
        archive_sha256=archive_sha256,
        project_name=project_name,
        target_pcb_uuid=hosts[0].uuid if len(hosts) == 1 else None,
        include_3d=include_3d,
    )
    if snapshot.merged_resources:
        board["merged_resources"] = list(snapshot.merged_resources)
    return board


def local_index_ids(path: Path) -> list[str]:
    """仅计算本地候选标识，不建立会话或推断所有者。"""
    from eda_agent.eda_adapter.online_project import ids

    return ids(path.resolve())


def verified_outline(snapshot: SchematicSnapshot, board: dict[str, Any]) -> bool:
    """唯一宿主与全部几何字段须可从原始板框记录独立重算。"""
    from eda_agent.pcb_organizer.board_outline import extract_verified_outline_polygon

    try:
        (pcb,) = host_pcbs(snapshot.documents)
        if pcb.uuid != board["pcb_doc_uuid"] or _meta(pcb).get("parent") != "":
            return False
        expected = extract_verified_outline_polygon(pcb).as_dict()
        actual = board["outline"]
        return type(actual["corner_radius_mil"]) in (int, float) and actual == expected
    except (KeyError, TypeError, ValueError):
        return False


def _split_stream(data: bytes) -> bytes:
    """4.1.128 有时把单份完整导出的末行直接与下一份文档头拼接。"""
    import re

    # 仅在文档边界补分隔符。记录仍由完整 JSON 解析器和删除标记检查核实。
    return re.sub(rb'(?:(?<=\})|(?<=[^|]\|\|))\n(?=\{"type":"DOCHEAD"|\Z)', b"|\n", data)


def _same_library_records(a: Document, b: Document) -> bool:
    """仅为分文件的重复库消除客户端标识、保存时间和简单符号的坐标约定差异。"""
    from decimal import Decimal

    from eda_agent.eda_adapter.cbb_live import _editor_hash
    from eda_agent.eda_adapter.content import content_hash
    from eda_agent.eda_adapter.records import Atom

    if sorted(t.content_hash for t in a.tombstones) != sorted(t.content_hash for t in b.tombstones):
        return False

    def core(d: Document) -> dict[str, object]:
        info = {
            k: v
            for k, v in d.head.data.items()
            if k not in ("user", "client", "editVersion", "updateTime")
        }
        if d.version and len(d.version) in (10, 13) and d.version.isdecimal():
            info.pop("version", None)
        return info

    if core(a) != core(b):
        return False

    def normalized(r: Atom) -> bytes:
        head, body = json.loads(json.dumps([dict(r.header), dict(r.data)]), parse_float=Decimal)
        # 若读数曾因浮点转换丢失精度，不放行宽容比对。
        if content_hash(head, body) != r.content_hash:
            raise ValueError("库图元无法精确回读")
        if isinstance(head.get("client"), str):
            del head["client"]
        head.pop("firstTicket", None)
        if (
            a.kind == "SYMBOL"
            and r.kind in {"CANVAS", "PIN", "RECT", "ATTR"}
            and body.get("rotation", 0) in (0, 180)
            and body.get("yAxisDirection", "down") in ("up", "down")
        ):
            down = body.pop("yAxisDirection", "down") == "down"
            for key in ("y", "dotY1", "dotY2", "originY"):
                value = body.get(key)
                if down and type(value) in (int, Decimal):
                    body[key] = value.copy_negate() if type(value) is Decimal else -value
        return content_hash(head, body)

    ids = {(r.kind, r.local_id): r for r in a.records}
    if len(ids) != len(a.records) or len(ids) != len(b.records):
        return False
    for row in b.records:
        other = ids.pop((row.kind, row.local_id), None)
        if other is None or (
            _editor_hash(row) != _editor_hash(other) and normalized(row) != normalized(other)
        ):
            return False
    return not ids


def _merge_document(docs: dict[str, Document], doc: Document, merged: list[str]) -> None:
    """逐图元比较转浮点前的语义摘要，仅忽略行序和编辑器票号等采集字段。"""
    old = docs.get(doc.uuid)
    if old is None:
        docs[doc.uuid] = doc
        return

    def signature(d: Document) -> tuple[bytes, list[bytes], list[bytes]]:
        from hashlib import sha256

        from eda_agent.eda_adapter.cbb_live import _editor_hash

        # 4.1.128 源数据写原理图与 PCB 同步会在内嵌库资源的 HEAD 中产生 user/updateTime 等会话元数据差异，
        # 只要库资源核心标识与全部图元记录、删除记录完全一致即视为同一份库资源。
        if d.kind in LIBRARY_KINDS:
            core_head = {
                k: v
                for k, v in d.head.data.items()
                if k not in ("user", "updateTime", "editVersion", "client")
            }
            head_sig = sha256(
                json.dumps(core_head, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).digest()
        else:
            head_sig = _editor_hash(d.head)
        return (
            head_sig,
            sorted(_editor_hash(r) for r in d.records),
            sorted(r.content_hash for r in d.tombstones),
        )

    # 多图页可携带同一符号的相同删除记录，不能仅因存在删除历史就判冲突。
    if (
        doc.kind not in LIBRARY_KINDS
        or old.kind != doc.kind
        or (signature(old) != signature(doc) and not _same_library_records(old, doc))
    ):
        raise ValueError(f"本地工程重复文档或库资源冲突 {doc.kind} {doc.uuid}")
    merged.append(f"{doc.kind} {doc.uuid}")


def _split_documents(data: bytes) -> tuple[Document, ...]:
    return read_documents(data, exported=True, split_library=True)


_decoder: ContextVar[Callable[[bytes], tuple[Document, ...]]] = ContextVar(
    "history_decoder", default=_split_documents
)


def read_library_documents(data: bytes) -> tuple[Document, ...]:
    return _decoder.get()(data)


@contextmanager
def reading_library() -> Iterator[None]:
    """只合并一次只读检索中相同字节的解码。每次仍实读文件、核对目录与版本。"""
    if _decoder.get() is not _split_documents:
        yield
        return
    decode = lru_cache(maxsize=128)(_split_documents)
    token = _decoder.set(decode)
    try:
        yield
    finally:
        _decoder.reset(token)
        decode.cache_clear()


def source_fingerprint(path: Path) -> str:
    """工作台和 CLI 采用相同的历史来源指纹。"""
    from hashlib import file_digest

    if path.suffix.lower() == ".eprj3":
        return str(folder_snapshot(path).archive_sha256)
    if path.suffix.lower() == ".epro2":
        with path.open("rb") as f:
            return file_digest(f, "sha256").hexdigest()
    raise ValueError("只支持已保存的本地工程或重开归档")


def folder_snapshot(path: Path) -> SchematicSnapshot:
    """用清单核对分文件文档集合。重复的库资源仅在内容相同时折叠，不制作导入包。"""
    from hashlib import sha256

    from eda_agent.eda_adapter.offline import _unique

    root = path.parent.resolve()
    files = sorted(
        f for f in root.rglob("*") if f.suffix.lower() in (".eprj3", ".esch2", ".epcb2", ".ecfg")
    )
    if [f for f in files if f.suffix.lower() == ".eprj3"] != [path.resolve()]:
        raise ValueError("本地清单不唯一，请提供完整工程归档")
    digest = sha256()
    docs: dict[str, Document] = {}
    merged: list[str] = []
    size = 0
    manifest: dict[str, Any] = {}
    for file in files:
        size += file.stat().st_size
        if size > MAX_ARCHIVE_BYTES or file.resolve() != file:
            raise ValueError("本地工程过大或存在间接引用，请提供归档")
        data = file.read_bytes()
        digest.update(file.relative_to(root).as_posix().encode() + b"\0" + sha256(data).digest())
        if file.suffix.lower() == ".eprj3":
            manifest = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
            continue
        for doc in read_library_documents(_split_stream(data)):
            _merge_document(docs, doc, merged)
    if not isinstance(manifest, dict) or manifest.get("cbb_project"):
        raise ValueError("需要宿主工程归档或本地清单")
    profile = manifest.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("本地工程缺少完整文档，请提供归档")
    for kind, key, field, link in (
        ("SCH_PAGE", "sheets", "schematic", "schematic_uuid"),
        ("SCH", "schematics", "board", "board"),
        ("PCB", "pcbs", "board", "board"),
    ):
        index = profile.get(key)
        actual = {d.uuid for d in docs.values() if d.kind == kind}
        if (
            not actual
            or not isinstance(index, dict)
            or actual != index.keys()
            or any(
                not isinstance(index[k], dict)
                or index[k].get("uuid") != k
                or not index[k].get(link)
                or index[k][link] != _meta(docs[k]).get(field)
                for k in actual
            )
        ):
            raise ValueError("清单与本地图页或 PCB 不符，请提供完整归档")
    boards = profile.get("boards")
    if (
        not isinstance(boards, dict)
        or any(
            not isinstance(item, dict)
            or item.get("uuid") != k
            or not isinstance(item.get("title"), str)
            for k, item in boards.items()
        )
        or any(
            _meta(d).get("board") not in boards for d in docs.values() if d.kind in ("PCB", "SCH")
        )
    ):
        raise ValueError("清单缺少板身份，请提供完整归档")
    pages = tuple(read_page(d) for d in docs.values() if d.kind == "SCH_PAGE")
    owners = []
    for page in pages:
        sch = _meta(page.document)["schematic"]
        if sch not in docs or docs[sch].kind != "SCH":
            raise ValueError("本地图页归属不明，请提供完整归档")
        owners.append(PageOwner(page.document.uuid, sch, _meta(docs[sch])["board"], ()))
    # 分文件格式的板信息只存在于清单。在已核实的宿主范围内投影原理图及封装。
    documents = tuple(docs.values())
    hosts = host_pcbs(documents, titles={k: v["title"] for k, v in boards.items()})
    if len(hosts) != 1 or _meta(hosts[0]).get("parent") != "":
        raise ValueError("请提供唯一宿主主板归档")
    documents = tuple(d for d in documents if d.kind != "PCB" or d == hosts[0])
    return SchematicSnapshot(digest.hexdigest(), documents, pages, tuple(owners), tuple(merged))


@dataclass(frozen=True)
class BoardRead:
    """单次只读请求共享一次宿主解析。不能跨请求复用，也不能代替写后重开或最终验版。"""

    path: Path

    @cached_property
    def snapshot(self) -> SchematicSnapshot:
        if self.path.suffix.lower() == ".eprj3":
            return folder_snapshot(self.path)
        return _archive_host(self.path)

    @cached_property
    def board(self) -> dict[str, Any]:
        return historical_board(
            self.snapshot, archive_sha256=self.snapshot.archive_sha256, project_name=self.path.stem
        )


def _archive_host(path: Path) -> SchematicSnapshot:
    payload = path.read_bytes()
    snapshot = inspect_export(payload, max_bytes=MAX_ARCHIVE_BYTES)
    pcbs = host_pcbs(snapshot.documents)
    if (
        len(pcbs) != 1
        or _meta(pcbs[0]).get("parent") != ""
        or _read_project2(payload).get("cbb_project")
    ):
        raise ValueError("布局检查需要唯一宿主主板，不能使用模块定义板")
    return snapshot


def read_footprint_silk_points(
    path: Path, fp_uuids: set[str], archive_sha256: str
) -> dict[str, list[tuple[float, float]]]:
    """只读返回指定封装的顶面丝印坐标，复用宿主校验与有效图元解码。"""
    snapshot = folder_snapshot(path) if path.suffix.lower() == ".eprj3" else _archive_host(path)
    if snapshot.archive_sha256 != archive_sha256:
        raise ValueError("读取接口朝向时工程基线变化")
    result: dict[str, list[tuple[float, float]]] = {}
    for doc in snapshot.documents:
        if doc.kind != "FOOTPRINT" or doc.uuid not in fp_uuids:
            continue
        points = result.setdefault(doc.uuid, [])
        for record in doc.records:
            if record.kind not in ("POLY", "FILL") or record.data.get("layerId") != 3:
                continue
            vertices = record.data.get("path")
            if not isinstance(vertices, (list, tuple)):
                continue
            values = [
                float(x)
                for item in vertices
                for x in (item if isinstance(item, list) else [item])
                if isinstance(x, (int, float))
            ]
            points.extend(zip(values[::2], values[1::2], strict=False))
    return result


def read_layout_board(path: Path, *, include_3d: bool = False) -> dict[str, Any]:
    """布局检查严格解码，拒绝按图元数猜宿主，核实板框与器件来自同一份归档。"""
    snapshot = folder_snapshot(path) if path.suffix.lower() == ".eprj3" else _archive_host(path)
    board = historical_board(
        snapshot,
        archive_sha256=snapshot.archive_sha256,
        project_name=path.stem,
        include_3d=include_3d,
    )
    board["outline_verified"] = verified_outline(snapshot, board)
    return board


def historical_bindings(snapshot: SchematicSnapshot) -> tuple[PinBinding, ...]:
    return bind_pins(snapshot)


def _json_header(line: bytes) -> dict[str, object] | None:
    text = line.rstrip(b"|").decode("utf-8-sig")
    try:
        header, _ = json.JSONDecoder().raw_decode(text)
    except (ValueError, json.JSONDecodeError):
        return None
    return header if isinstance(header, dict) else None


def _lenient_content(content: bytes) -> tuple[bytes, int, int]:
    """容忍 DELETE_DOC 与缺 id 的非承载图元，保留其余记录字节语义。

    仅用于历史挖掘；严格写入路径仍使用 `read_documents` 的原校验。
    """
    lines = content.splitlines()
    kept: list[bytes] = []
    delete_markers = 0
    malformed = 0
    for line in lines:
        header = _json_header(line)
        if header is None:
            malformed += 1
            continue
        record_type = header.get("type")
        if record_type == "DELETE_DOC":
            delete_markers += 1
            continue
        if record_type != "DOCHEAD":
            local_id = header.get("id")
            if not isinstance(local_id, str) or not local_id.strip():
                malformed += 1
                continue
        kept.append(line)
    if not kept:
        raise ValueError("归档记录流在宽容解码后为空")
    rebuilt = b"\n".join(kept)
    if content.endswith(b"\n"):
        rebuilt += b"\n"
    elif kept[-1].endswith(b"|"):
        rebuilt += b"\n"
    return rebuilt, delete_markers, malformed


def _historical_page_owner(document: Document, docs: dict[str, Document]) -> PageOwner:
    """只读历史挖掘的页归属：缺失父文档只降级，不伪造归属。"""
    meta = _meta(document)
    schematic_uuid = meta.get("schematic")
    schematic = docs.get(schematic_uuid) if isinstance(schematic_uuid, str) else None
    if schematic is None or schematic.kind != "SCH":
        return PageOwner(
            document.uuid,
            None,
            None,
            (Finding("SCHEMATIC_UNRESOLVED", (document.head.line,)),),
        )
    board_uuid = _meta(schematic).get("board")
    board = docs.get(board_uuid) if isinstance(board_uuid, str) else None
    if board is None or board.kind != "BOARD":
        return PageOwner(
            document.uuid,
            schematic.uuid,
            None,
            (Finding("BOARD_UNRESOLVED", (schematic.head.line,)),),
        )
    return PageOwner(document.uuid, schematic.uuid, board.uuid, ())


def _historical_snapshot(
    stream: Any, documents: tuple[Document, ...], warnings: list[str]
) -> SchematicSnapshot:
    """构造历史挖掘快照；坏图页显式留痕并跳过，不把缺失页面当空网表。"""
    docs_by_uuid = {document.uuid: document for document in documents}
    sheets = []
    owners: list[PageOwner] = []
    for document in documents:
        if document.kind != "SCH_PAGE":
            continue
        try:
            sheet = read_page(document)
        except ValueError as exc:
            warnings.append(f"原理图页 {document.uuid} 解析失败，已从挖掘快照跳过：{exc}")
            continue
        sheets.append(sheet)
        owners.append(_historical_page_owner(document, docs_by_uuid))
    return SchematicSnapshot(
        stream.archive_sha256,
        documents,
        tuple(sheets),
        tuple(owners),
    )


def _read_archive_documents(
    payload: bytes, *, max_bytes: int = MAX_ARCHIVE_BYTES
) -> tuple[Any, tuple[Document, ...], int, int]:
    stream = read_epro2(payload, max_bytes=max_bytes)
    content, delete_markers, malformed = _lenient_content(stream.content)
    documents = read_documents(content, exported=True)
    return stream, documents, delete_markers, malformed


def _first_editor_version(documents: tuple[Document, ...]) -> str | None:
    for document in documents:
        value = document.head.data.get("editVersion")
        if isinstance(value, str) and value:
            return value
    return None


def _read_project2(payload: bytes) -> dict[str, Any]:
    try:
        with ZipFile(BytesIO(payload)) as archive:
            names = {name.lower(): name for name in archive.namelist()}
            name = names.get("project2.json")
            if name is None:
                return {}
            data = archive.read(name)
        value = json.loads(data.decode("utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (BadZipFile, OSError, ValueError, json.JSONDecodeError):
        return {}


def _eprj3_documents(root: Path, files: list[Path]) -> tuple[Document, ...]:
    documents: list[Document] = []
    for file in files:
        if file.suffix.lower() not in (".esch2", ".epcb2", ".epan2"):
            continue
        try:
            data = _lenient_content(file.read_bytes())[0]
            documents.extend(read_documents(data, exported=True))
        except (ValueError, OSError):
            continue
    return tuple(documents)


def looks_like_epro2_zip(path: Path) -> bool:
    """只把包含 .epru 的备份 zip 当候选；避免把普通压缩包误当工程。"""
    try:
        with ZipFile(path) as archive:
            names = [name.lower() for name in archive.namelist()]
    except (BadZipFile, OSError):
        return False
    epru = [name for name in names if name.endswith(".epru")]
    return len(epru) == 1
