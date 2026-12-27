"""本地布局前后双网表逐字段核验。仅按批准的器件身份和板面解释变化。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Any

from .stage1_authority import _canonical
from .stage1_ledger import digest

Row = dict[str, Any]
POLICY = "layout-netlists/v1"
_LAYERS = {1: "TopLayer", 2: "BottomLayer"}
_MISSING = object()
# 只接受器件属性中的说明文字。采购绑定、参数、封装、模型变换和未知字段仍严检。
_INFORMATION = {"Description", "Datasheet", "3D Model Title"}


def _changes(
    left: Any, right: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any, Any]]:
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            yield from _changes(left.get(key, _MISSING), right.get(key, _MISSING), (*path, key))
    elif left is _MISSING or right is _MISSING or _canonical(left) != _canonical(right):
        yield path, left, right


def _show(value: Any) -> Any:
    if value is _MISSING:
        return {"missing": True}
    if isinstance(value, (list, dict)) or len(str(value)) > 256:
        return {"sha256": digest(value)}
    return value


def check_initial_layers(doc: Row, pcb: Row) -> None:
    """能在写入前发现的板面矛盾立即拒绝。未输出板面字段的版本仍由三方位姿核验。"""
    for part in doc["baseline"]["preexisting_components"]:
        props = pcb["components"][part["unique_id"]]["props"]
        if "PCB Layer" in props and props["PCB Layer"] != _LAYERS[part["layer"]]:
            from .pose_checks import Mismatch

            raise Mismatch(
                dict(
                    stage="布局写前网表",
                    component=part["designator"],
                    field="PCB.props.PCB Layer",
                    expected=_LAYERS[part["layer"]],
                    actual=_show(props["PCB Layer"]),
                )
            )


def review(doc: Row, before: list[Row], after: Sequence[Row | None]) -> Row:
    """只解释明确的变更，其余一律保留。画布、归档、丝印及硬约束由原验收链另验。"""
    base = {p["unique_id"]: p for p in doc["baseline"]["preexisting_components"]}
    moves = {m["unique_id"]: m for m in doc["moves"]}
    if (
        len(base) != len(doc["baseline"]["preexisting_components"])
        or len(moves) != len(doc["moves"])
        or not moves.keys() <= base.keys()
    ):
        raise ValueError("布局网表的批准器件身份重复或缺失")
    planned: list[Row] = []
    warnings: list[Row] = []
    blocked: list[Row] = []
    split = doc["baseline"].get("pin_sync", [])
    detach = doc["baseline"].get("catalog", {}).get("detach")
    if detach:
        from .catalog_sheet import scope

        scope(doc)
        block_name = detach["plan"]["definition"]["boardName"]
    changes: dict[tuple[str, ...], Row] = {
        ("components", e["uid"], "pinInfoMap", e["pin"], "net"): e for e in split
    }
    if split:
        from .layout_pin_sync import check_scope

        check_scope(doc)
        new_net = split[0]["new"]
    for side, left, right in zip(("原理图", "PCB"), before, after, strict=True):
        if not isinstance(left, dict) or not isinstance(right, dict):
            raise ValueError(f"{side}网表缺失")
        for path, old, new in _changes(left, right):
            uid = path[1] if len(path) >= 2 and path[0] == "components" else ""
            part = base.get(uid, {})
            field = ".".join((side, *(path[2:] if uid and len(path) > 2 else path)))
            item = dict(
                stage="布局重开网表",
                component=part.get("designator", uid or "工程"),
                unique_id=uid,
                field=field,
                expected=_show(old),
                actual=_show(new),
            )
            prop = path[-1] if uid in base and len(path) == 4 and path[2] == "props" else ""
            if (
                detach
                and prop == "Reuse Block"
                and old == block_name
                and (new is _MISSING or new == "")
            ):
                planned.append(item)
                continue
            if split and side == "PCB":
                if (e := changes.get(path)) and old == e["old"] and new == e["new"]:
                    planned.append(item)
                    del changes[path]
                    continue
                if (
                    path == ("designRule", "netRule", new_net)
                    and old is _MISSING
                    and new == {"net": new_net, "ruleMap": {"TrackPhysics": ""}}
                ):
                    planned.append(item)
                    continue
            if prop == "PCB Layer" and side == "PCB":
                move = moves.get(uid, {})
                start = part["layer"]
                end = move.get("target_layer_id", start)
                item.update(before=_show(old), expected=_LAYERS[end])
                if (
                    start != end
                    and not part["locked"]
                    and move["designator"] == part["designator"]
                    and old == _LAYERS[start]
                    and new == _LAYERS[end]
                ):
                    planned.append(item)
                    continue
            elif prop in _INFORMATION and all(
                v is _MISSING or v is None or isinstance(v, str) for v in (old, new)
            ):
                warnings.append(item)
                continue
            if uid and path[2:3] == ("pinInfoMap",):
                item["category"] = "引脚或接网"
            else:
                item["category"] = "未授权变更"
            blocked.append(item)
        if not all(
            isinstance(view.get("components"), dict) and set(view["components"]) == set(base)
            for view in (left, right)
        ):
            if not blocked:
                raise ValueError(f"{side}网表与批准器件集合不符")
            continue
        if detach:
            for uid in base:
                if (
                    left["components"][uid]["props"].get("Reuse Block") != block_name
                    or right["components"][uid]["props"].get("Reuse Block", "") != ""
                ):
                    raise ValueError("模块引用未完全解除或原工程关联不符")
        if side == "PCB":
            # 两次均未提供板面属性时只依赖独立位姿证据。有明确板面时不接受过期值。
            for uid, part in base.items():
                if not all(
                    isinstance(view["components"][uid], dict)
                    and isinstance(view["components"][uid].get("props"), dict)
                    for view in (left, right)
                ):
                    if not blocked:
                        raise ValueError("器件网表属性缺失")
                    continue
                a = left["components"][uid]["props"].get("PCB Layer", _MISSING)
                b = right["components"][uid]["props"].get("PCB Layer", _MISSING)
                end = moves.get(uid, {}).get("target_layer_id", part["layer"])
                if (
                    a is not _MISSING
                    and a == b
                    and (a != _LAYERS[part["layer"]] or b != _LAYERS[end])
                ):
                    blocked.append(
                        dict(
                            stage="布局重开网表",
                            component=part["designator"],
                            unique_id=uid,
                            field="PCB.props.PCB Layer",
                            category="板面证据冲突",
                            before=_show(a),
                            expected=_LAYERS[end],
                            actual=_show(b),
                        )
                    )
    if changes:
        raise ValueError("重开网表未实读到全部批准的支路变化")
    return dict(
        policy=POLICY,
        before_sha256=digest(before),
        reopened_sha256=digest(after),
        planned=planned,
        warnings=warnings,
        blocked=blocked,
        passed=not blocked,
    )


def load_pair(folder: Path, phase: str, expected: str) -> list[Row]:
    path = folder / f"{phase}_netlists.json"
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("网表证据路径重定向")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("缺少布局网表证据") from exc
    if sha256(raw).hexdigest() != expected:
        raise ValueError("网表证据与实读摘要不符")
    pair = json.loads(raw)
    if not isinstance(pair, list) or len(pair) != 2 or digest(pair) != expected:
        raise ValueError("布局双网表证据格式不符")
    return pair


def validate_receipt(root: Path, doc: Row, initial: Row, receipt: Row) -> None:
    """旧回执继续要求原始摘要一致。新回执从两份实读原文按冻结计划重算。"""
    check = receipt["verification"]
    first = initial["netlists_sha256"]
    last = check["endpoints"]["netlists_sha256"]
    if "netlist_policy" not in initial and "netlist_review" not in check:
        if first != last or check["netlists_unchanged"] is not True:
            raise ValueError("历史布局网表摘要不符")
        return
    folder = Path(receipt["receipt_file"]).parent
    if (
        folder.parent != root / ".work/evidence"
        or not re.fullmatch("layout_[0-9a-f]{24}", folder.name)
        or initial.get("netlist_policy") != POLICY
    ):
        raise ValueError("布局网表核验版本或证据目录不符")
    result = review(doc, load_pair(folder, "before", first), load_pair(folder, "reopened", last))
    if (
        not result["passed"]
        or digest(result) != digest(check["netlist_review"])
        or check["netlists_unchanged"] is not (first == last)
    ):
        raise ValueError("布局网表分类结论与实读证据不一致")
