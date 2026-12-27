"""按新增 UID 的引用角色核实工程库重映射，不允许凭相似名称或外形合并定义。"""

from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import inspect_export

from .stage1_authority import _canonical

Row = dict[str, Any]
Links = dict[str, dict[str, str]]
Defaults = dict[str, tuple[str | None, str | None]]


def _catalog(raw: bytes) -> dict[str, Document]:
    docs = [
        d
        for d in inspect_export(raw, max_bytes=64 << 20).documents
        if d.kind in {"DEVICE", "SYMBOL", "FOOTPRINT"}
    ]
    indexed = {d.uuid: d for d in docs}
    if not indexed or len(indexed) != len(docs):
        raise ValueError("工程库文档身份缺失或重复")
    return indexed


def _body(doc: Document) -> dict[tuple[str, str], Row]:
    rows = {(r.kind, r.local_id): dict(r.data) for r in doc.records}
    if doc.tombstones or len(rows) != len(doc.records) or ("META", "META") not in rows:
        raise ValueError("工程库定义缺失、删除或重复")
    return rows


def _same_definition(old: Document, new: Document, links: dict[str, str]) -> None:
    left, right = _body(old), _body(new)
    if left.keys() != right.keys():
        raise ValueError("工程库定义记录覆盖不一致")
    for key, expected in left.items():
        actual = right[key]
        if key == ("META", "META"):
            if isinstance(expected.get("tags"), list) and actual.get("tags") == []:
                expected["tags"] = []
            if old.kind == "DEVICE":
                # 4.1.128 落地工程库 DEVICE META 不持久化顶层 description 字段，仅接受其被省略而非篡改。
                if isinstance(expected.get("description"), str) and "description" not in actual:
                    expected.pop("description")
                attrs = dict(expected["attributes"])
                for role in ("Symbol", "Footprint"):
                    if attrs.get(role):
                        attrs[role] = links[attrs[role]]
                expected["attributes"] = attrs
        if (
            old.kind == "SYMBOL"
            and "yAxisDirection" not in expected
            and actual.get("yAxisDirection") == "up"
            and key[0] in {"ATTR", "CANVAS", "COMPONENT", "LINE", "CIRCLE", "RECT", "PIN", "POLY"}
        ):
            # 仅在原生图元明确切换为向上坐标系时核对 Y 镜像。
            expected["yAxisDirection"] = "up"
            for field in ("y", "centerY", "dotY1", "dotY2", "startY", "endY"):
                if expected.get(field) is not None:
                    expected[field] = -expected[field]
            if "points" in expected:
                expected["points"] = [dict(p, y=-p["y"]) for p in expected["points"]]
        if _canonical(expected) != _canonical(actual):
            raise ValueError(f"{old.kind} 库图元、焊盘、属性或引用已改变")


def bind_libraries(
    doc: Row, snapshot: Any, rows: list[Row], mapping: list[Row]
) -> tuple[Links, Defaults]:
    """从签前派生归档和实测双网表定位库引用，按实例分别验证单射和完整定义。"""
    try:
        current = _catalog(snapshot.archive_bytes)
        schematic = snapshot.schematic_netlist["components"]
        pcb = snapshot.pcb_netlist["components"]
        ids = {(r["instance"], r["source_uid"]): r["unique_id"] for r in mapping}
        aliases: Links = {}
        defaults: Defaults = {}
        parts: dict[str, list[Row]] = defaultdict(list)
        for row in rows:
            parts[row["instance"]].append(row)
        for instance, path in doc["library_sources"].items():
            raw = Path(path).read_bytes()
            if sha256(raw).hexdigest() != doc["baseline"]["archives"][path]:
                raise ValueError("派生实例归档已变更")
            source = _catalog(raw)
            links: dict[str, str] = {}
            aliases[instance] = links
            for row in parts[instance]:
                uid = ids[(instance, row["source_uid"])]
                sch, board = schematic[uid]["props"], pcb[uid]["props"]
                if any(sch[k] != board[k] for k in ("Device", "Footprint")):
                    raise ValueError("原理图与 PCB 的器件或封装引用不一致")
                device = row["device"]
                old = _body(source[device])[("META", "META")]["attributes"]
                new = _body(current[sch["Device"]])[("META", "META")]["attributes"]
                for kind, a, b in (
                    ("DEVICE", device, sch["Device"]),
                    ("SYMBOL", row["symbol"], sch["Symbol"]),
                    ("FOOTPRINT", row["footprint"], sch["Footprint"]),
                    ("SYMBOL", old["Symbol"], new["Symbol"]),
                    ("FOOTPRINT", old["Footprint"], new["Footprint"]),
                ):
                    if (
                        not a
                        or not b
                        or source[a].kind != kind
                        or current[b].kind != kind
                        or links.setdefault(a, b) != b
                    ):
                        raise ValueError("器件默认引用或实例库引用角色不一致")
                defaults[uid] = (new["Symbol"], new["Footprint"])
            if not links or len(set(links.values())) != len(links):
                raise ValueError("库引用缺失或同一实例内发生多对一合并")
            for old_id, new_id in links.items():
                _same_definition(source[old_id], current[new_id], links)
        return aliases, defaults
    except (OSError, KeyError, AttributeError, TypeError, IndexError) as exc:
        raise ValueError("派生归档、图板或库引用证据不完整") from exc


def project_libraries(expected: Row, aliases: Links) -> None:
    """只投影已经核实的库标识，不更新原审批清单、引脚、焊盘和属性。"""
    for row in expected["components"]:
        if row["instance"] in aliases:
            links = aliases[row["instance"]]
            for key in ("device", "footprint", "symbol"):
                row[key] = links[row[key]]
