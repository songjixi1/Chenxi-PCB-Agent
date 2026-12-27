"""内部归档设计摘要。保留持久作用域标识，不用于推断重映射副本的设计等价性。"""

import json
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from math import isfinite


def exact_decimal(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("数值无效") from exc
    if not isfinite(float(value)) or (value and not float(value)):
        raise ValueError("数值超过可读范围")
    return value


def _canonical(value: object) -> object:
    # 容器使用类型标签，避免数字与字符串、用户数组发生编码碰撞。
    if isinstance(value, dict):
        return ["object", [(k, _canonical(value[k])) for k in sorted(value)]]
    if isinstance(value, list):
        return ["array", [_canonical(item) for item in value]]
    if type(value) is int or isinstance(value, Decimal):
        decimal = Decimal(value)
        if decimal.is_zero():
            return ["number", 0, "0", 0]
        sign, digits, exponent = decimal.as_tuple()
        if not isinstance(exponent, int):
            raise ValueError("非有限数值")
        raw = "".join(map(str, digits))
        significant = raw.rstrip("0")
        return ["number", sign, significant, exponent + len(raw) - len(significant)]
    if value is None or type(value) in (bool, str):
        return value
    raise ValueError("设计摘要不支持该类型")


def content_hash(header: dict[str, object], body: dict[str, object]) -> bytes:
    """在转成浮点数前保留完整十进制语义。只忽略已知外壳及文档头采集字段。"""
    envelope = {key: value for key, value in header.items() if key != "ticket"}
    if header.get("type") == "DOCHEAD":
        body = {
            key: value
            for key, value in body.items()
            if key not in ("version", "client", "updateTime")
        }
    encoded = json.dumps(_canonical([envelope, body]), ensure_ascii=False, separators=(",", ":"))
    return sha256(encoded.encode()).digest()


def numbers_for_reading(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, list):
        return [numbers_for_reading(item) for item in value]
    if isinstance(value, dict):
        return {key: numbers_for_reading(item) for key, item in value.items()}
    return value


def design_digest(records: Iterable[tuple[bytes, Iterable[bytes]]]) -> str:
    """按文档分组，保留主从关系和重复次数，排除归档成员路径、容器时间及记录行序。"""
    documents = []
    for head, rows in records:
        if len(head) != 32:
            raise ValueError("文档摘要缺失")
        doc = sha256(b"document/v1\0" + head)
        for digest in sorted(rows):
            if len(digest) != 32:
                raise ValueError("图元摘要缺失")
            doc.update(digest)
        documents.append(doc.digest())
    if not documents:
        raise ValueError("没有设计文档")
    return sha256(b"internal/archive-design/v1\0" + b"".join(sorted(documents))).hexdigest()
