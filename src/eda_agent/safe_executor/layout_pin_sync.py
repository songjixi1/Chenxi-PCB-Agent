"""已登记工作工程的局部拆网。仅允许原理图已实接、原 PCB 尚未布线的独立支路。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

Row = dict[str, Any]


class PinSplit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    uid: str = Field(min_length=1)
    pin: str = Field(min_length=1)
    old: str = Field(min_length=1)
    new: str = Field(pattern=r"^\$[0-9]+N[0-9]+$")


def after_sync(before: Row, changes: list[Row]) -> Row:
    """逐 UID 与脚号推导新端点。只有单一现有网络拆出一条新支路。"""
    after = deepcopy(before)
    parts = {r["source_uid"]: r for r in after["components"]}
    entries = [PinSplit.model_validate(c) for c in changes]
    if (
        len(entries) < 2
        or len({(e.old, e.new) for e in entries}) != 1
        or len({e.uid for e in entries}) < 2
    ):
        raise ValueError("仅允许同一网络跨器件拆出一条新支路")
    old, new = entries[0].old, entries[0].new
    if (
        not old.strip()
        or re.fullmatch(r"\$[0-9]+N[0-9]+", old)
        or any(new in p["pins"].values() for p in parts.values())
    ):
        raise ValueError("禁止合网或借用已有匿名网")
    for e in entries:
        p = parts.get(e.uid)
        if not p or p["pins"].get(e.pin) != old or len(p["pads"].get(e.pin, [])) != 1:
            raise ValueError("拆网引脚不存在、重复、旧网不同或焊盘不唯一")
        p["pins"][e.pin] = new
    if not any(old in p["pins"].values() for p in parts.values()):
        raise ValueError("不允许整网改名")
    return after


def check_scope(doc: Row) -> None:
    from .human_signer import DOMAIN

    base = doc["baseline"]
    if "pin_sync" not in base:
        if doc["before"] != doc["after"]:
            raise ValueError("普通布局不得变更接网")
        return
    workspace = base.get("writeback", {})
    if (
        doc["domain"] != DOMAIN
        or not workspace.get("designated")
        or not workspace.get("receipt_id")
        or not workspace.get("prior_archive_sha256")
        or "continuation" in base
        or "sheet_review" in base
        or after_sync(doc["before"], base["pin_sync"]) != doc["after"]
    ):
        raise ValueError("拆网必须绑定已登记工程、独立人工签批与逐脚目标")
