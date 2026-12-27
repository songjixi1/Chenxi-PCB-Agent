"""签批只接受经复核的目录条目，不允许从自由文本或位号推断采购身份。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from .stage1_ledger import digest

Row = dict[str, Any]


def _record(key: str) -> Row:
    path = Path(__file__).resolve().parents[3] / "knowledge/pcb/materials.json"
    if not path.is_file():
        path = Path(sys.prefix) / "share/eda-agent/pcb/materials.json"
    record = json.loads(path.read_text(encoding="utf-8")).get(key)
    if not isinstance(record, dict) or not key:
        raise ValueError("物料不在复核目录")
    return record


def selection(key: str, value: str, pins: dict[str, str], grounds: set[str]) -> Row:
    record = _record(key)
    positive = record.get("positive_pin")
    if (
        record["value"] != value
        or set(record["pins"]) != pins.keys()
        or len(set(pins.values())) != len(pins)
        or not all(pins.values())
        or key != f"{record['supplier']}:{record['part']}"
        or not record["location"]
        or not record["datasheet"].startswith("https://")
        or not re.fullmatch("[a-f0-9]{64}", record["sha256"])
    ):
        raise ValueError("物料与参数、引脚或原厂依据不符")
    if positive and (
        positive not in pins
        or pins[positive] in grounds
        or not any(net in grounds for net in pins.values())
    ):
        raise ValueError("极性物料的正负端与回流网络不符")
    props = {
        "Manufacturer": record["manufacturer"],
        "Manufacturer Part": record["mpn"],
        "Supplier": record["supplier"],
        "Supplier Part": record["part"],
        "Supplier Footprint": record["package"],
        "Datasheet": record["datasheet"],
    }
    extra = record["attributes"]
    if set(extra) & (
        props.keys()
        | {
            "Unique ID",
            "Symbol",
            "Device",
            "DeviceName",
            "Footprint",
            "Designator",
            "Value",
            "Name",
            "NET",
            "Add into BOM",
            "Convert to PCB",
        }
    ):
        raise ValueError("附加物料属性不得改写器件身份")
    if any(
        not isinstance(v, str) or not v.strip() or not v.isprintable() or v.startswith("=")
        for v in [*props.values(), *extra.values()]
    ):
        raise ValueError("采购属性为空或格式无效")
    return dict(
        key=key,
        properties=props,
        attributes=extra,
        source_sha256=record["sha256"],
        location=record["location"],
        digest=digest(record),
    )
