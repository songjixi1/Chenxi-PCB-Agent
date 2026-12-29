"""仅解析内存载荷。拒绝重复键、截断数据和不明确的归档入口。"""

import json
import math
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import Any
from zipfile import BadZipFile, ZipFile

MAX_CODE_BYTES = 1 << 20


def code_size(script: str) -> int:
    """校验最终模板编码的字节数，无需创建脚本文件。"""
    size = len(script.encode("utf-8"))
    if size > MAX_CODE_BYTES:
        raise ValueError("CODE_TOO_LARGE")
    return size


def check_outcome(exit_code: int, outer_ok: object, inner_ok: object) -> None:
    """只核实两层回执，导入身份及持久化仍须独立读回。"""
    if exit_code != 0 or outer_ok is not True:
        raise ValueError("CLI_TRANSPORT_ERROR")
    if inner_ok is not True:
        raise ValueError("CLI_BUSINESS_ERROR")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("载荷存在重复键")
        result[key] = value
    return result


def _finite(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("载荷存在无效数值")
    return value


def _mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not key.strip() for key in value):
        raise ValueError("缺少有效的网表映射")
    return dict(value)


def read_pin_maps(payload: bytes) -> dict[str, dict[str, object]]:
    """保留原始引脚值和显式空网，不从位号、键名或缺失值猜测连接。"""
    data = _read_netlist(payload)
    components = _mapping(data.get("components"))
    return {
        uid: _mapping(_mapping(component).get("pinInfoMap"))
        for uid, component in components.items()
    }


def _read_netlist(payload: bytes) -> dict[str, object]:
    return _mapping(
        json.loads(
            payload.decode("utf-8-sig"),
            object_pairs_hook=_unique,
            parse_constant=_finite,
            parse_float=_finite,
        )
    )


def read_live_board(raw: object, rows: object) -> tuple[dict[str, object], list[dict[str, Any]]]:
    """从原始网表关联实测器件。仅显式空字符串代表未连，拒绝重复键和孤立端点。"""
    if not isinstance(raw, str) or not isinstance(rows, list):
        raise ValueError("缺少完整的主板网表或器件清单")
    return _match_live_board(_read_netlist(raw.encode("utf-8")), rows)


def _match_live_board(
    data: dict[str, object], rows: list[object]
) -> tuple[dict[str, object], list[dict[str, Any]]]:
    components = _mapping(data.get("components"))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in rows:
        row = _mapping(item)
        uid = row.get("unique_id")
        if not isinstance(uid, str) or uid in seen or uid not in components:
            raise ValueError("实测器件身份重复或与主板网表不一致")
        seen.add(uid)
        pins = _mapping(_mapping(components[uid]).get("pinInfoMap"))
        nets: dict[str, str] = {}
        for number, info in pins.items():
            net = _mapping(info).get("net")
            if not isinstance(net, str) or net != net.strip():
                raise ValueError(f"缺少明确网络证据：{uid}.{number}")
            nets[number] = net
        row["pin_nets"] = nets
        result.append(row)
    if seen != components.keys():
        raise ValueError("主板网表包含未在器件清单中出现的身份")
    return data, result


@dataclass(frozen=True)
class ArchiveStream:
    archive_sha256: str
    member: str
    content: bytes


def read_epro2(payload: bytes, *, max_bytes: int) -> ArchiveStream:
    """读取唯一的 epru 流，限制解压体积。多入口归档留待明确指定，绝不解压到磁盘。"""
    if max_bytes <= 0:
        raise ValueError("无效读取上限")
    try:
        with ZipFile(BytesIO(payload)) as archive:
            candidates = [i for i in archive.infolist() if i.filename.lower().endswith(".epru")]
            if len(candidates) != 1:
                raise ValueError("归档记录流不唯一或缺失")
            member = candidates[0]
            if member.flag_bits & 1 or not 0 < member.file_size <= max_bytes:
                raise ValueError("记录流加密、为空或超过上限")
            with archive.open(member) as stream:
                data = stream.read(max_bytes + 1)
            if len(data) != member.file_size:
                raise ValueError("归档长度不一致")
            return ArchiveStream(sha256(payload).hexdigest(), member.filename, data)
    except (BadZipFile, NotImplementedError, EOFError) as exc:
        raise ValueError("归档损坏或格式不支持") from exc
