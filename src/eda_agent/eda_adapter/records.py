"""解析已导出且无修订冲突的记录流。仅处理内存，不推断增量日志的最终状态。"""

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class Document:
    head: Atom
    uuid: str
    kind: str
    version: str | None
    records: tuple[Atom, ...]


def required_text(fields: Mapping[str, object], name: str, line: int) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"第 {line} 行缺少有效的 {name}")
    return value


def _atoms(payload: bytes) -> Iterator[Atom]:
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique, parse_float=exact_decimal, parse_constant=_finite
    )
    for index, raw in enumerate(BytesIO(payload), 1):
        if not raw.endswith(b"|\n"):
            raise ValueError(f"第 {index} 行记录未完整终止")
        try:
            text = raw[:-2].decode("utf-8-sig" if index == 1 else "utf-8")
            # 键式 id 和属性值可能包含分隔符，需要先消费完整的外壳对象。
            header, end = decoder.raw_decode(text)
            if text[end : end + 2] != "||":
                raise ValueError
            body = decoder.decode(text[end + 2 :])
            if not isinstance(header, dict) or not isinstance(body, dict):
                raise ValueError
            digest = content_hash(header, body)
            context = None
            if header.get("type") == "ATTR" and body.get("key") == "Value" and "value" in body:
                context = content_hash(header, {k: v for k, v in body.items() if k != "value"})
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
            index, kind, local_id, MappingProxyType(header), MappingProxyType(body), digest, context
        )


def _document(head: Atom, records: list[Atom]) -> Document:
    kind = required_text(head.data, "docType", head.line)
    uuid = required_text(head.data, "uuid", head.line)
    required_text(head.data, "client", head.line)
    version = head.data.get("version")
    if version is not None:
        version = required_text(head.data, "version", head.line)
    # 不能把 ticket 或 updateTime 当成独立核实过的文档版本。
    return Document(head, uuid, kind, version, tuple(records))


def read_documents(payload: bytes) -> tuple[Document, ...]:
    """按文档隔离图元。多版本或同一文档重复键须另行对账，禁止末条覆盖。"""
    documents: list[Document] = []
    head: Atom | None = None
    records: list[Atom] = []
    seen_docs: set[str] = set()
    seen_atoms: dict[str, int] = {}
    for item in _atoms(payload):
        if item.kind == "DOCHEAD":
            if head is not None:
                documents.append(_document(head, records))
            uuid = required_text(item.data, "uuid", item.line)
            if uuid in seen_docs:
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
