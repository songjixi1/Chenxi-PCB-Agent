"""试布源只读检查；同一次解析同时用于原始图元筛查、布局和板框投影。"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from eda_agent.historical_assets.project_parser import read_layout_primitives

from .generic_board import audit_physical_layout, layout_geometry, organize_silkscreen
from .trial_engine import digest
from .trial_primitives import project

Row = dict[str, Any]
Profile = list[tuple[int, str, float | None]]
_META = frozenset(
    """
    META CANVAS ACTIVE_LAYER LAYER LAYER_PHYS PRIMITIVE RULE RULE_TEMPLATE SILK_OPTS
    PREFERENCE PANELIZE D3_ATTRIBUTE ELE_PLACEHOLDER COMPONENT NET PAD_NET ATTR
    FONT GROUP DIMENSION
""".split()
)


def _check_primitive(kind: str, data: Row, footprint: bool) -> None:
    layer = data.get("layerId")
    # https://prodocs.lceda.cn/cn/format/primitives/footprint/fill/
    if kind == "FILL" and layer == 12:
        raise ValueError("多层 FILL（层 12）表示贯穿槽孔，尚未投影其机械边界，不能忽略后试布")
    if kind == "PAD" and footprint:
        # 无钻孔贴片的铜形中心按原生坐标量化，近似误差上限每轴 0.01 mil。
        # 不把这个容差用于通孔、槽孔或特殊铜形。
        hole = data.get("hole") or {}
        smd = layer in (1, 2) and not (hole.get("width") or hole.get("height"))
        limit = 0.01 if smd else 0.00501
        if (
            data.get("specialPad")
            or (data.get("defaultPad") or {}).get("padType")
            not in ("RECT", "OVAL", "ROUND", "ELLIPSE", "CIRCLE")
            or any(not abs(float(data.get(k) or 0)) <= limit for k in ("padOffsetX", "padOffsetY"))
        ):
            raise ValueError("封装含非标准铜形、分层焊盘或明显偏心孔，尚不能可靠试布")
        return
    if kind in _META or (kind == "RULE_SELECTOR" and footprint):
        return
    # read_layout_primitives 已验证主板 BOARD 与 11 层板框的轮廓一致。
    if kind == "BOARD" and not footprint and data.get("path") and layer is None:
        return
    if kind in {"POLY", "FILL", "STRING", "LINE", "ARC", "TEXT", "CIRCLE", "RECT"}:
        if layer in (3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 48, 49, 50, 51):
            return
        if not footprint and layer == 11 and kind in {"POLY", "LINE", "ARC", "CIRCLE", "RECT"}:
            return
    raise ValueError(f"未支持的铜、区域或图元 {kind}（层 {layer}），不能忽略后试布")


def _layer_id(kind: str, data: Row) -> int:
    """层号可只保存在记录头。旧快照仅有正文时仍可读图层，物理堆叠必须有头。"""
    raw = data.get("_record_id")
    payload = data.get("layerId")
    if raw in (None, "") and kind == "LAYER" and type(payload) is int:
        return payload
    if not isinstance(raw, str):
        raise ValueError(f"{kind} 图层记录编号不规范")
    try:
        key = json.loads(raw)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{kind} 图层记录编号不规范") from exc
    if not (isinstance(key, list) and len(key) == 2 and key[0] == kind and type(key[1]) is int):
        raise ValueError(f"{kind} 图层记录编号不规范")
    code = key[1]
    if "layerId" in data and (type(payload) is not int or payload != code):
        raise ValueError(f"{kind} 图层记录头 {code} 与正文层号冲突")
    return code


def copper_profile(records: Iterable[tuple[str, Row]]) -> Profile:
    """以主板 LAYER.use 核对铜层集合，以 LAYER_PHYS.zIndex 核对物理堆叠顺序。

    https://prodocs.lceda.cn/cn/format/primitives/pcb/layer/
    https://prodocs.lceda.cn/cn/format/primitives/reference/e-layer-code/
    """
    types: dict[int, str] = {}
    positions: dict[int, int] = {}
    thickness: dict[int, float] = {}
    inner = {"SIGNAL", "PLANE", "INTERNAL", "INNER"}
    for kind, data in records:
        if kind == "LAYER":
            code = _layer_id(kind, data)
            role = data.get("layerType")
            if code not in (1, 2) and not 15 <= code <= 46:
                if role in inner | {"TOP", "BOTTOM"} and data.get("use"):
                    raise ValueError("发现未识别编号的铜层")
                continue
            if code in types or type(data.get("use")) is not bool:
                raise ValueError("铜层重复或启用状态不明确")
            if role not in {1: {"TOP"}, 2: {"BOTTOM"}}.get(code, inner):
                raise ValueError("铜层编号与类型不一致")
            types[code] = role if data["use"] else ""
        elif kind == "LAYER_PHYS":
            code = _layer_id(kind, data)
            if code not in (1, 2) and not 15 <= code <= 46:
                continue
            pos = data.get("zIndex")
            if type(pos) is not int or code in positions or pos in positions.values():
                raise ValueError("物理铜层顺序缺失或重复")
            positions[code] = pos
            raw = data.get("thickness")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 < raw < math.inf:
                thickness[code] = float(raw)
    if not types.get(1) or not types.get(2):
        raise ValueError("未核实顶层和底层均启用")
    if set(positions) != {code for code, role in types.items() if role}:
        raise ValueError("启用铜层与物理堆叠不一致")
    ordered = sorted(positions, key=positions.__getitem__)
    if ordered[0] != 1 or ordered[-1] != 2:
        raise ValueError("物理堆叠的顶底层位置异常")
    return [(code, types[code], thickness.get(code)) for code in ordered]


def stack_names(profile: Profile) -> list[str]:
    """内层名按由顶至底的实际位置归一化，独立于图层别名。"""
    return ["Top", *(f"Inner{i}" for i in range(1, len(profile) - 1)), "Bottom"]


def stack_issue(profile: Profile) -> str:
    """内电层用负片绘制，画线会留下无铜区域，不能等同正片信号层。"""
    # https://prodocs.lceda.cn/cn/pcb/tools-layer-manager/
    if len(profile) not in (2, 4):
        return f"不支持折叠 {len(profile)} 层板，当前试布需要双层或四层"
    if len(profile) == 4 and profile[2][1] != "SIGNAL":
        return f"L3（层 {profile[2][0]}）未确认为正片信号层，不能试布电源线"
    return ""


def read_trial_board(path: Path) -> Row:
    if path.suffix.lower() not in {".epro2", ".eprj3", ".zip"}:
        raise ValueError("试布需要已保存的 .eprj3 工程或重开归档")
    board, stream = read_layout_primitives(path)
    records = list(stream)
    if not board["outline_verified"]:
        raise ValueError("主板板框未核实")
    records_by_layer = []
    for kind, data, footprint in records:
        if not footprint and kind in {"LAYER", "LAYER_PHYS"}:
            records_by_layer.append((kind, data))
    profile = copper_profile(records_by_layer)
    if issue := stack_issue(profile):
        raise ValueError(issue)
    result: Row = dict(
        layout_geometry(board), copper_stack=stack_names(profile), copper_profile=profile
    )
    names = dict(zip((r[0] for r in profile), result["copper_stack"], strict=True))
    project(result, records, names, _check_primitive)
    return result


def comparison_id(board: Row, fixed: set[str]) -> str:
    """同位号、同封装局部铜形、同端点、同板面、同板框才可比较，固定项含位姿。"""
    shape = []
    for c in sorted(board["components"], key=lambda x: x["des"]):
        stable = {k: c.get(k) for k in ("des", "side", "fp_uuid", "mpn", "val", "locked", "holes")}
        if c["locked"] or c["des"] in fixed or c["des"] in board.get("fixed_overhang", []):
            stable["pose"] = [c["x"], c["y"], c["ang"]]
        stable["pads"] = sorted(
            ({k: v for k, v in pad.items() if k != "id"} for pad in c["pads"]), key=digest
        )
        shape.append(stable)
    return digest(
        [
            board["outline"],
            board.get("copper_stack"),
            board.get("copper_profile"),
            board.get("trial_keepouts", []),
            shape,
        ]
    )


def audit_pose(board: Row, poses: Row, fixed: set[str], labels: set[str] | None = None) -> Row:
    parts = []
    overhang = set(board.get("fixed_overhang", []))
    fixed = fixed | overhang
    refs = {c["des"] for c in board["components"]}
    if not fixed <= refs or not poses.keys() <= refs:
        raise ValueError("固定项或候选位号不属于已读主板")
    if fixed.intersection(poses):
        raise ValueError("不允许对固定件提交候选位姿")
    for c in board["components"]:
        if c["des"] in poses:
            x, y, a = poses[c["des"]]
            if not all(type(n) in (int, float) and math.isfinite(n) for n in (x, y, a)):
                raise ValueError("候选位姿需要三个有限数")
            c = dict(c, x=x, y=y, ang=a)
        parts.append(c)
    silk = None
    if labels:
        if (
            not labels <= refs
            or labels & fixed
            or any(c["locked"] and c["des"] in labels for c in parts)
        ):
            raise ValueError("位号候选包含未知或固定对象")
        positions = {p["des"]: (p["x"], p["y"], p["ang"]) for p in parts}
        silk = organize_silkscreen(
            board, positions, fixed_labels=refs - labels, min_silk_gap_mil=8
        )["silk_poses"]
    audit = audit_physical_layout(dict(board, components=parts), silk_poses=silk)
    if silk and labels:
        audit["candidate_labels"] = {n: silk[n] for n in labels if n in silk}
    if set(audit["oob_components"]) - overhang or any(
        audit[k] != 0
        for k in (
            "body_overlap_count",
            "pad_overlap_count",
            "pad_body_overlap_count",
            "cross_side_th_violations",
        )
    ):
        raise ValueError("布局存在越界、干涉或跨层冲突，先处理再试布")
    return audit
