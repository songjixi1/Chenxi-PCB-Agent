"""解析已导出且无修订冲突的记录流。仅处理内存，不推断增量日志的最终状态。"""

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from types import MappingProxyType

from .content import content_hash, exact_decimal, numbers_for_reading
from .offline import _finite, _unique


@dataclass(frozen=True, slots=True)
class Atom:
    line: int
    kind: str
    local_id: str
    header: Mapping[str, object]
    data: Mapping[str, object]
    content_hash: bytes = b""
    value_context: bytes | None = None
    deleted: bool = False
    # 保留转浮点之前的非坐标字段摘要，供主板逐件平移复核。
    move_context: bytes | None = None
    # 部分本地完整导出会在保存重开后去除首次票号。原始摘要始终保留。
    without_first_ticket: bytes | None = None


@dataclass(frozen=True, slots=True)
class Document:
    head: Atom
    uuid: str
    kind: str
    version: str | None
    records: tuple[Atom, ...]
    tombstones: tuple[Atom, ...] = ()


def required_text(fields: Mapping[str, object], name: str, line: int) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"第 {line} 行缺少有效的 {name}")
    return value


def _atoms(payload: bytes, *, exported: bool = False) -> Iterator[Atom]:
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique, parse_float=exact_decimal, parse_constant=_finite
    )
    for index, raw in enumerate(BytesIO(payload), 1):
        # 4.1.128 完整导出流的末行可以直接结束于 JSON 对象。
        if raw.endswith(b"|\n"):
            raw = raw[:-2]
        elif not (exported and raw.endswith(b"}")):
            raise ValueError(f"第 {index} 行记录未完整终止")
        try:
            text = raw.decode("utf-8-sig" if index == 1 else "utf-8")
            # 键式 id 和属性值可能包含分隔符，需要先消费完整的外壳对象。
            header, end = decoder.raw_decode(text)
            if text[end : end + 2] != "||":
                raise ValueError
            body_text = text[end + 2 :]
            deleted = exported and not body_text
            body = {} if deleted else decoder.decode(body_text)
            if not isinstance(header, dict) or not isinstance(body, dict):
                raise ValueError
            if deleted and (
                header.get("type") in ("DOCHEAD", "DELETE_DOC")
                or type(header.get("ticket")) is not int
                or header["ticket"] < 0
            ):
                raise ValueError
            digest = content_hash(header, body)
            without_first_ticket = None
            if exported and not deleted and "firstTicket" in header:
                without_first_ticket = content_hash(
                    {k: v for k, v in header.items() if k != "firstTicket"}, body
                )
            if deleted:
                digest = sha256(b"deleted\0" + digest).digest()
            context = None
            if header.get("type") == "ATTR" and body.get("key") == "Value" and "value" in body:
                context = content_hash(header, {k: v for k, v in body.items() if k != "value"})
            move_context = None
            if header.get("type") in ("COMPONENT", "ATTR") and all(
                type(body.get(k)) in (Decimal, int)
                and Decimal(str(numbers_for_reading(body[k]))) == body[k]
                for k in ("x", "y")
            ):
                move_context = content_hash(
                    header, {k: v for k, v in body.items() if k not in ("x", "y")}
                )
            header = {key: numbers_for_reading(value) for key, value in header.items()}
            body = {key: numbers_for_reading(value) for key, value in body.items()}
        except (ValueError, RecursionError) as error:
            raise ValueError(f"第 {index} 行记录无效或存在不支持的删除标记") from error
        kind = required_text(header, "type", index)
        if kind == "DOCHEAD":
            if "id" in header:
                raise ValueError(f"第 {index} 行文档头不能带图元 ID")
            local_id = ""
        else:
            local_id = required_text(header, "id", index)
        yield Atom(
            index,
            kind,
            local_id,
            MappingProxyType(header),
            MappingProxyType(body),
            digest,
            context,
            deleted,
            move_context,
            without_first_ticket,
        )


def _document(head: Atom, records: list[Atom]) -> Document:
    kind = required_text(head.data, "docType", head.line)
    uuid = required_text(head.data, "uuid", head.line)
    required_text(head.data, "client", head.line)
    version = head.data.get("version")
    if kind == "FOOTPRINT" and type(version) is int and version > 0:
        version = str(version)
    elif version is not None:
        version = required_text(head.data, "version", head.line)
    # 不能把 ticket 或 updateTime 当成独立核实过的文档版本。
    return Document(
        head,
        uuid,
        kind,
        version,
        tuple(a for a in records if not a.deleted),
        tuple(a for a in records if a.deleted),
    )


LIBRARY_KINDS = frozenset({"SYMBOL", "FOOTPRINT", "DEVICE", "FONT", "BLOB"})


def read_documents(
    payload: bytes, *, exported: bool = False, split_library: bool = False
) -> tuple[Document, ...]:
    """按文档隔离图元。多版本或同一文档重复键须另行对账，禁止末条覆盖。"""
    documents: list[Document] = []
    head: Atom | None = None
    records: list[Atom] = []
    seen_docs: set[str] = set()
    seen_atoms: dict[str, int] = {}
    # 半离线分文件末行可为省略行尾的删除记录。只补分隔符，仍校验完整头、票号和标识。
    if exported and split_library and payload.endswith(b"}||"):
        payload += b"|\n"
    for item in _atoms(payload, exported=exported):
        if item.kind == "DELETE_DOC":
            raise ValueError("归档存在文档删除标记，需独立对账")
        if item.kind == "DOCHEAD":
            if head is not None:
                documents.append(_document(head, records))
            uuid = required_text(item.data, "uuid", item.line)
            if uuid in seen_docs and not (
                split_library and item.data.get("docType") in LIBRARY_KINDS
            ):
                raise ValueError(f"第 {item.line} 行文档重复，无法唯一确认快照")
            seen_docs.add(uuid)
            head = item
            records = []
            seen_atoms = {}
        else:
            if head is None:
                raise ValueError("记录流必须以 DOCHEAD 开始")
            if item.local_id in seen_atoms:
                previous = seen_atoms[item.local_id]
                raise ValueError(f"第 {previous} 和 {item.line} 行图元身份重复，拒绝覆盖")
            seen_atoms[item.local_id] = item.line
            records.append(item)
    if head is None:
        raise ValueError("缺少 DOCHEAD")
    documents.append(_document(head, records))
    return tuple(documents)
