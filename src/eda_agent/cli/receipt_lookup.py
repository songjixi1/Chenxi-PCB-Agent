"""仅从同一份完整回执读取 PCB 草稿，不连接工作台或重新打开工程。"""

from __future__ import annotations

from typing import Any

from .brief import select_fields

Row = dict[str, Any]
_PART = ("id", "ref", "x", "y", "angle", "side", "locked", "fixed", "box", "pins")
_PIN = ("pin", "net", "x", "y")
_IDENTITY = (
    "ok",
    "scope",
    "project",
    "source",
    "board",
    "board_id",
    "pcb_id",
    "baseline",
    "revision",
    "base_revision",
    "copied_revision",
    "baseline_revision",
    "draft_only",
    "write_status",
)


def _columns(index: Row, key: str, required: tuple[str, ...]) -> list[str]:
    columns = index.get(key)
    if (
        not isinstance(columns, list)
        or not all(isinstance(c, str) for c in columns)
        or len(columns) != len(set(columns))
        or not set(required).issubset(columns)
    ):
        raise ValueError(f"回执 pcb_index.{key} 缺少必要字段或列名重复")
    return columns


def _record(values: Any, columns: list[str], where: str) -> Row:
    if not isinstance(values, list) or len(values) != len(columns):
        raise ValueError(f"回执 PCB 索引{where}字段数与列名不符")
    return dict(zip(columns, values, strict=True))


def _index(result: Any) -> Row:
    if not isinstance(result, dict) or not isinstance(result.get("pcb_index"), dict):
        raise ValueError("缺少 pcb_index，请指定已保存的 continue 或 handoff 完整回执文件")
    for key in ("scope", "board_id"):
        value = result.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"回执缺少有效的工程或主板标识 {key}")
    for key in ("revision", "base_revision"):
        value = result.get(key)
        if type(value) is not int or value < 1:
            raise ValueError(f"回执缺少有效的草稿版本 {key}")
    index: Row = result["pcb_index"]
    if (
        index.get("unit") != "mil"
        or "bounds" not in index
        or not isinstance(index.get("rows"), list)
    ):
        raise ValueError("回执 pcb_index 的单位、边界或器件列表不完整")
    return index


def lookup_receipt(
    result: Any,
    *,
    fields: list[str] | None = None,
    refs: list[str] | None = None,
    nets: list[str] | None = None,
) -> Row:
    """字段路径沿用 show 的顶层键。位号与网名均精确匹配，不合并同名器件或重复焊盘。"""
    for label, keys in (("--field 字段", fields), ("--ref 位号", refs), ("--net 网名", nets)):
        if keys and any(not key.strip() for key in keys):
            raise ValueError(f"{label}不能为空")
    selected = select_fields(result, fields or [])
    if not refs and not nets:
        return selected
    if "pcb_lookup" in selected:
        raise ValueError("pcb_lookup 为查询结果名，请单独用 --field 读取同名原字段")

    index = _index(result)
    columns = _columns(index, "columns", _PART)
    pin_columns = _columns(index, "pin_columns", _PIN)
    parts: dict[str, list[Row]] = {name: [] for name in refs or []}
    endpoints: dict[str, list[Row]] = {name: [] for name in nets or []}
    for number, values in enumerate(index["rows"], 1):
        part = _record(values, columns, f"第 {number} 行")
        ref, uid = part["ref"], part["id"]
        if (
            not isinstance(uid, str)
            or not uid.strip()
            or not isinstance(ref, str)
            or not ref.strip()
        ):
            raise ValueError(f"回执 PCB 索引第 {number} 行缺少器件标识或位号")
        if not endpoints and ref not in parts:
            continue
        if not isinstance(part["pins"], list):
            raise ValueError(f"回执 PCB 索引中 {ref} 的焊盘列表缺失")
        pins = []
        for pad in part["pins"]:
            pin = _record(pad, pin_columns, f"中 {ref} 的焊盘")
            net = pin["net"]
            if net is not None and not isinstance(net, str):
                raise ValueError(f"回执 PCB 索引中 {ref} 的网名无效")
            if net in endpoints:
                endpoints[net].append(dict(id=uid, ref=ref, pin=pin["pin"], x=pin["x"], y=pin["y"]))
            if ref in parts:
                pins.append(pin)
        if ref in parts:
            parts[ref].append(dict(part, pins=pins))

    missing = []
    for label, group in (("位号", parts), ("网名", endpoints)):
        absent = [name for name, rows in group.items() if not rows]
        if absent:
            missing.append(label + " " + "、".join(absent))
    if missing:
        raise ValueError("回执 PCB 索引未找到" + "，".join(missing) + "，请核对原文和大小写")

    identity = {k: result[k] for k in _IDENTITY if k in result}
    lookup = dict(
        unit=index["unit"],
        bounds=index["bounds"],
        note=index.get("note"),
        refs=parts,
        nets=endpoints,
    )
    return {**identity, **selected, "pcb_lookup": lookup}
