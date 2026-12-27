"""P5.4-C 结构化布局质量反馈、矢量预览图生成与最多 3 轮历史最优迭代保护器。

零外部依赖、纯确定性计算：
- `evaluate_layout_quality`：为纯文本与多模态模型提供结构化空间与视觉美学诊断（绝不含时间戳或随机路径，确保计划哈希可重算）。
- `render_layout_preview_svg`：毫秒级输出含真实板框、正反面器件、穿透通孔焊盘与位号的矢量预览图。
- `LayoutIterationTracker`：默认最多 3 轮迭代，自动保留历史最优方案，防止越改越差与无限消耗 Token。
"""

from __future__ import annotations

import html
import math
import re
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import generic_board as geo
from .constraint_graph import component_box

MIL_MM = 1000.0 / 25.4
Row = dict[str, Any]
Pose = tuple[float, float, float]

_MOUNT_RE = re.compile(r"(?i)(?:screw|mount|hole|m[2345](?:$|[\s_-])|螺丝|安装孔|定位孔)")
_CONN_RE = re.compile(
    r"(?i)(?:^|[\s_-])(?:conn(?:ector)?|header|pinheader|hdr|socket|terminal|usb|jack|plug|jst|xh[\d.]*|ph[\d.]*|vh[\d.]*|kf\d+|wj\d+|\d+x\d+p|[1-9]\d?p)(?:$|[\s_-])|接插件|排针|排母|端子|连接器"
)


def _natural_key(text: str) -> tuple[Any, ...]:
    return tuple(int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text))


def _is_mounting_part(part: Row) -> bool:
    text = " ".join(str(part.get(k) or "") for k in ("des", "dev_name", "mpn", "val"))
    return bool(_MOUNT_RE.search(text)) and len(part.get("pads") or []) <= 2


def _is_connector_part(part: Row) -> bool:
    if part.get("kind") == "connector":
        return True
    text = " ".join(str(part.get(k) or "") for k in ("dev_name", "mpn", "val", "fp_name"))
    if _CONN_RE.search(text):
        return True
    checker = getattr(geo, "_is_connector_component", None)
    return bool(checker(part)) if callable(checker) else False


def _infer_connector_orientation(part: Row, silk_pts: list[tuple[float, float]]) -> Row:
    """纯几何推断接插件 0° 时引脚排布轴、进线口侧向及贴各板边的推荐旋转角（逆时针）。"""
    pads = part.get("pads") or []
    xs = [float(pd["x"]) for pd in pads if "x" in pd]
    ys = [float(pd["y"]) for pd in pads if "y" in pd]
    span_x = (max(xs) - min(xs)) if len(xs) >= 2 else 0.0
    span_y = (max(ys) - min(ys)) if len(ys) >= 2 else 0.0
    bx0, by0, bx1, by1 = [float(v) for v in (part.get("bbox") or [0.0, 0.0, 0.0, 0.0])]
    w_mil, h_mil = abs(bx1 - bx0), abs(by1 - by0)
    cx, cy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0

    if span_x > span_y + 1e-3:
        pin_axis = "x"
    elif span_y > span_x + 1e-3:
        pin_axis = "y"
    else:
        pin_axis = "x" if w_mil >= h_mil else "y"

    # 沿垂直于 pin_axis 的法向检测丝印细节非对称性（侧进线槽/进线箭头/缺口集中侧）
    entry_side = "top_z"
    if silk_pts:
        mean_x = sum(pt[0] for pt in silk_pts) / len(silk_pts)
        # 丝印点来自封装库，布局板中的底面外框和焊盘已沿局部 X 轴镜像。
        mean_y = sum(pt[1] for pt in silk_pts) / len(silk_pts)
        if part.get("side") == "Bottom":
            mean_y = -mean_y
        if pin_axis == "y" and w_mil > 1e-3:
            ratio = (mean_x - cx) / (w_mil / 2.0)
            if abs(ratio) >= 0.18:
                entry_side = "-x" if ratio < 0 else "+x"
        elif pin_axis == "x" and h_mil > 1e-3:
            ratio = (mean_y - cy) / (h_mil / 2.0)
            if abs(ratio) >= 0.18:
                entry_side = "-y" if ratio < 0 else "+y"

    # 嘉立创 PCB 坐标系（X 向右、Y 向上，正角逆时针）各边朝外对应旋转角
    if entry_side == "-x":
        rot_map = {"left": 0, "bottom": 90, "right": 180, "top": 270}
    elif entry_side == "+x":
        rot_map = {"right": 0, "top": 90, "left": 180, "bottom": 270}
    elif entry_side == "-y":
        rot_map = {"bottom": 0, "right": 90, "top": 180, "left": 270}
    elif entry_side == "+y":
        rot_map = {"top": 0, "left": 90, "bottom": 180, "right": 270}
    elif pin_axis == "x":
        rot_map = {"top": 0, "bottom": 0, "left": 90, "right": 90}
    else:
        rot_map = {"left": 0, "right": 0, "top": 90, "bottom": 90}

    return {
        "pin_axis_at_0deg": pin_axis,
        "entry_side_at_0deg": entry_side,
        "recommended_rotation_by_edge": rot_map,
    }


def _extract_footprint_silk_points(
    source: Path, fp_uuids: set[str], archive_sha256: str
) -> dict[str, list[tuple[float, float]]]:
    """仅通过安全执行器读取同一基线的封装丝印几何。"""
    from eda_agent.historical_assets.project_parser import layout_silk_points

    if not fp_uuids:
        return {}
    return layout_silk_points(source, fp_uuids, archive_sha256)


def build_board_brief(
    source: Path,
    *,
    supply_declarations: list[Row] | None = None,
    manual_snapshot: Row | None = None,
) -> Row | None:
    """为整板 project_context 构造极轻量通用建筑蓝图摘要（板框、接口含朝向、安装孔与同封装重复组）。"""
    if source.suffix.lower() not in {".epro2", ".eprj3"} or not source.is_file():
        return None
    try:
        from eda_agent.historical_assets.project_parser import parse_layout_board

        board = parse_layout_board(source)
    except Exception:
        return None
    outline = board.get("outline")
    if not isinstance(outline, dict):
        return None
    from eda_agent.historical_assets.project_reader import read_graph, read_layout_circuit
    from eda_agent.module_engine.manual_sources import ManualIndex

    from .board_channels import plan_board_channels
    from .layout_preflight import check_circuit

    preflight = None
    try:
        if manual_snapshot is None:
            plan = plan_board_channels(
                board, read_graph(source), supply_declarations=supply_declarations
            )
        else:
            graph, members = read_layout_circuit(source)
            preflight, _, _, reviewed_plan = check_circuit(
                board,
                graph,
                members,
                ManualIndex.model_validate(manual_snapshot),
                supply_declarations=supply_declarations,
            )
            if reviewed_plan is None:
                raise ValueError("引脚存在网络冲突，请先核对原理图与 PCB")
            plan = reviewed_plan
        channels = plan.brief(compact=True)
    except ValueError as exc:
        if supply_declarations is not None and not preflight:
            raise
        if manual_snapshot is not None and preflight is None:
            preflight = dict(status="BLOCKED", blockers=[dict(code="EVIDENCE", message=str(exc))])
        channels = {"status": "UNKNOWN", "reason": str(exc)}
    width_mm = round((float(outline["max_x"]) - float(outline["min_x"])) / MIL_MM, 2)
    height_mm = round((float(outline["max_y"]) - float(outline["min_y"])) / MIL_MM, 2)
    radius_mil = float(outline.get("corner_radius_mil") or outline.get("corner_radius") or 0.0)

    comps = board.get("components") or []
    conn_fps = {
        str(p.get("fp_uuid") or "")
        for p in comps
        if not _is_mounting_part(p) and _is_connector_part(p) and p.get("fp_uuid")
    }
    silk_by_fp = _extract_footprint_silk_points(source, conn_fps, board["archive_sha256"])

    connectors: list[Row] = []
    mounting: list[Row] = []
    by_fp: dict[tuple[Any, ...], list[Row]] = defaultdict(list)

    for p in comps:
        des = str(p.get("des") or "")
        side = str(p.get("side") or "Top")
        dev = str(p.get("dev_name") or p.get("mpn") or "")
        bx0, by0, bx1, by1 = p.get("bbox") or [0.0, 0.0, 0.0, 0.0]
        w_mm = round(abs(float(bx1) - float(bx0)) / MIL_MM, 2)
        h_mm = round(abs(float(by1) - float(by0)) / MIL_MM, 2)
        if _is_mounting_part(p):
            mounting.append({"des": des, "side": side, "w_mm": w_mm, "h_mm": h_mm})
        elif _is_connector_part(p):
            orient = _infer_connector_orientation(
                p, silk_by_fp.get(str(p.get("fp_uuid") or ""), [])
            )
            connectors.append(
                {
                    "des": des,
                    "device": dev,
                    "side": side,
                    "w_mm": w_mm,
                    "h_mm": h_mm,
                    **orient,
                }
            )
        # CBB 多实例克隆后封装 UUID 可能独立派生，优先按器件型号、板面、尺寸与焊盘数归组。
        pad_count = len(p.get("pads") or [])
        fp_key: tuple[Any, ...] = (
            (side, dev, round(w_mm, 1), round(h_mm, 1), pad_count)
            if dev
            else (side, str(p.get("fp_uuid") or ""), round(w_mm, 1), round(h_mm, 1), pad_count)
        )
        by_fp[fp_key].append({"des": des, "w_mm": w_mm, "h_mm": h_mm})

    repeated_groups: list[Row] = []
    for key, items in by_fp.items():
        side = str(key[0])
        dev = str(key[1])
        if len(items) >= 4:
            items_sorted = sorted(items, key=lambda x: _natural_key(str(x["des"])))
            repeated_groups.append(
                {
                    "device": dev,
                    "side": side,
                    "count": len(items_sorted),
                    "w_mm": items_sorted[0]["w_mm"],
                    "h_mm": items_sorted[0]["h_mm"],
                    "designators": [x["des"] for x in items_sorted],
                }
            )
    repeated_groups.sort(key=lambda g: (-int(g["count"]), str(g["device"])))

    return {
        "outline_mm": {
            "kind": outline.get("kind", "RECTANGLE"),
            "width_mm": width_mm,
            "height_mm": height_mm,
            "corner_radius_mm": round(radius_mil / MIL_MM, 2),
        },
        "component_count": len(board.get("components") or []),
        "channel_plan": channels,
        **({"preflight": preflight} if preflight is not None else {}),
        "connectors": sorted(connectors, key=lambda x: _natural_key(str(x["des"]))),
        "mounting_parts": sorted(mounting, key=lambda x: _natural_key(str(x["des"]))),
        "repeated_groups": repeated_groups[:8],
    }


def evaluate_layout_quality(
    board: Row,
    poses: Mapping[str, Pose],
    after_audit: Row,
    constraint_summary: Row | None = None,
) -> Row:
    """基于已求解位姿与确定性审计，输出面向大模型架构师迭代的紧凑质量反馈。"""
    outline = board["outline"]
    min_x, min_y = float(outline["min_x"]), float(outline["min_y"])
    max_x, max_y = float(outline["max_x"]), float(outline["max_y"])
    width_mil = max(max_x - min_x, 1.0)
    height_mil = max(max_y - min_y, 1.0)
    mid_x = (min_x + max_x) / 2.0
    mid_y = (min_y + max_y) / 2.0

    parts = {p["des"]: p for p in board["components"]}
    quadrants = {"top_left": 0, "top_right": 0, "bottom_left": 0, "bottom_right": 0}
    corners = [
        ("bottom_left", (min_x, min_y)),
        ("bottom_right", (max_x, min_y)),
        ("top_left", (min_x, max_y)),
        ("top_right", (max_x, max_y)),
    ]

    mounting_items: list[Row] = []
    angles_by_side: dict[str, list[int]] = defaultdict(list)

    for des, pose in sorted(poses.items()):
        part = parts.get(des)
        if not part:
            continue
        cx, cy, ang = pose
        q_key = f"{'top' if cy >= mid_y else 'bottom'}_{'right' if cx >= mid_x else 'left'}"
        quadrants[q_key] += 1
        angles_by_side[str(part.get("side", "Top"))].append(int(round(ang)) % 360)
        if _is_mounting_part(part):
            nearest_name, nearest_dist = min(
                ((name, math.hypot(cx - kx, cy - ky)) for name, (kx, ky) in corners),
                key=lambda item: item[1],
            )
            mounting_items.append(
                {
                    "designator": des,
                    "nearest_corner": nearest_name,
                    "corner_distance_mm": round(nearest_dist / MIL_MM, 2),
                    "at_corner": nearest_dist <= 450.0,
                }
            )

    # 检测同侧相邻接插件拥挤情况（基于 connector_edge_check 中已识别的接插件）
    conn_check = after_audit.get("connector_edge_check") or {}
    checked_conns = conn_check.get("checked_connectors") or []
    by_edge: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = defaultdict(list)
    for row in checked_conns:
        des = str(row.get("designator") or "")
        edge = str(row.get("nearest_edge") or "")
        if des in poses and des in parts and edge:
            by_edge[edge].append((des, component_box(parts[des], poses[des])))

    crowded_connectors: list[Row] = []
    for edge, items in sorted(by_edge.items()):
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                d1, b1 = items[i]
                d2, b2 = items[j]
                gap_mil = geo.box_gap(b1, b2)
                if gap_mil < 120.0:
                    crowded_connectors.append(
                        {
                            "edge": edge,
                            "pair": [d1, d2],
                            "gap_mm": round(gap_mil / MIL_MM, 2),
                        }
                    )

    # 计算朝向一致性（主朝向占比）
    orient_ratios: list[float] = []
    for angs in angles_by_side.values():
        if angs:
            counts: dict[int, int] = defaultdict(int)
            for a in angs:
                counts[a] += 1
            orient_ratios.append(max(counts.values()) / len(angs))
    orientation_uniformity = round(sum(orient_ratios) / max(len(orient_ratios), 1), 3)

    # 象限均衡度
    q_vals = list(quadrants.values())
    q_mean = sum(q_vals) / 4.0
    q_balance = (
        round(max(0.0, 1.0 - (max(q_vals) - min(q_vals)) / max(sum(q_vals), 1)), 3)
        if q_mean > 0
        else 1.0
    )

    # 生成简洁确定性改进提示
    hints: list[str] = []
    off_corner = [m["designator"] for m in mounting_items if not m["at_corner"]]
    if off_corner:
        hints.append(
            f"安装孔 {off_corner} 距板角偏远，建议使用 anchor 约束分别锚定至 top_left/top_right/bottom_left/bottom_right 四角。"
        )
    if crowded_connectors:
        pairs_txt = "、".join(
            f"{c['pair'][0]}/{c['pair'][1]}({c['gap_mm']}mm)" for c in crowded_connectors[:4]
        )
        hints.append(
            f"同侧相邻接插件间距偏近：{pairs_txt}，建议通过 edge_preferences 分边或 anchor 错开。"
        )
    crossings = int(after_audit.get("ratsnest_crossings") or 0)
    if crossings > max(25, len(poses) * 2):
        hints.append(
            f"当前飞线交叉 {crossings} 处，建议通过 zone_hints/array/relative 按信号与电源流向重排核心模块。"
        )

    # 综合美学与工程质量分（0~100，仅作同工程多轮迭代排序参考）
    cs = constraint_summary or {}
    c_total = int(cs.get("total", 0))
    c_sat = int(cs.get("satisfied", 0))
    c_ratio = (c_sat / c_total) if c_total > 0 else 0.5
    corner_ratio = (
        sum(1 for m in mounting_items if m["at_corner"]) / len(mounting_items)
        if mounting_items
        else 1.0
    )
    hpwl_mil = float(after_audit.get("signal_hpwl_mil") or 0.0)
    hpwl_norm = hpwl_mil / max(len(poses) * (width_mil + height_mil) * 0.25, 1.0)
    hpwl_score = max(0.0, 1.0 - min(hpwl_norm, 1.5) / 1.5)
    cross_score = max(0.0, 1.0 - min(crossings / max(len(poses) * 6.0, 10.0), 1.0))
    conn_score = max(0.0, 1.0 - 0.25 * len(crowded_connectors))

    composite_score = round(
        100.0
        * (
            0.30 * c_ratio
            + 0.20 * corner_ratio
            + 0.20 * hpwl_score
            + 0.15 * cross_score
            + 0.10 * conn_score
            + 0.05 * ((orientation_uniformity + q_balance) / 2.0)
        ),
        2,
    )

    return {
        "board_size_mm": [round(width_mil / MIL_MM, 2), round(height_mil / MIL_MM, 2)],
        "quadrant_counts": quadrants,
        "mounting_corner_check": {
            "count": len(mounting_items),
            "all_at_corners": bool(mounting_items) and not off_corner,
            "items": mounting_items[:8],
        },
        "crowded_connector_pairs": crowded_connectors[:8],
        "orientation_uniformity": orientation_uniformity,
        "quadrant_balance": q_balance,
        "signal_hpwl_mil": round(hpwl_mil, 1),
        "ratsnest_crossings": crossings,
        "composite_score": composite_score,
        "improvement_hints": hints,
    }


def render_layout_preview_svg(board: Row, poses: Mapping[str, Pose], out_svg: Path) -> str:
    """零依赖生成高清晰度矢量 SVG 预览图（含圆角/异形板框、正反面器件、穿透通孔与位号）。"""
    outline = board["outline"]
    min_x, min_y = float(outline["min_x"]), float(outline["min_y"])
    max_x, max_y = float(outline["max_x"]), float(outline["max_y"])
    # 板尺寸只取板框。首次同步常在板外散放，画布需覆盖所有目标封装。
    parts = {p["des"]: p for p in board["components"]}
    boxes = [component_box(parts[d], pose) for d, pose in poses.items() if d in parts]
    left, top = min([min_x] + [b[0] for b in boxes]), max([max_y] + [b[3] for b in boxes])
    span_x = max(max([max_x] + [b[2] for b in boxes]) - left, 100.0)
    span_y = max(top - min([min_y] + [b[1] for b in boxes]), 100.0)
    w_px = 1200.0
    pad = 40.0
    scale = (w_px - 2 * pad) / span_x
    h_px = max(360.0, span_y * scale + 2 * pad + 32.0)

    def sx(wx: float) -> float:
        return round(pad + (wx - left) * scale, 2)

    def sy(wy: float) -> float:
        return round(pad + 24.0 + (top - wy) * scale, 2)

    poly = outline.get("polygon_mil") or [
        [min_x, min_y],
        [max_x, min_y],
        [max_x, max_y],
        [min_x, max_y],
    ]
    poly_str = " ".join(f"{sx(float(x))},{sy(float(y))}" for x, y in poly)

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(w_px)}" height="{int(h_px)}" '
        f'viewBox="0 0 {int(w_px)} {int(h_px)}" style="background:#0f172a;font-family:Consolas,sans-serif">',
        f'<text x="{int(pad)}" y="22" fill="#e2e8f0" font-size="14" font-weight="bold">'
        f"PCB 预览 ({len(poses)} 件 · {(max_x - min_x) / MIL_MM:.1f} × {(max_y - min_y) / MIL_MM:.1f} mm | 红=Top 蓝=Bottom 黄圈=通孔)</text>",
        f'<polygon points="{poly_str}" fill="#0d3b2e" stroke="#facc15" stroke-width="2"/>',
    ]

    for side_pass in ("Bottom", "Top"):
        fill = "#2563eb" if side_pass == "Bottom" else "#dc2626"
        stroke = "#bfdbfe" if side_pass == "Bottom" else "#fecaca"
        for des, pose in sorted(poses.items()):
            part = parts.get(des)
            if not part or str(part.get("side", "Top")) != side_pass:
                continue
            bx0, by0, bx1, by1 = component_box(part, pose)
            rx, ry = sx(bx0), sy(by1)
            rw, rh = (
                max(2.0, round((bx1 - bx0) * scale, 2)),
                max(2.0, round((by1 - by0) * scale, 2)),
            )
            lines.append(
                f'<rect x="{rx}" y="{ry}" width="{rw}" height="{rh}" '
                f'fill="{fill}" fill-opacity="0.72" stroke="{stroke}" stroke-width="1"/>'
            )
            cx, cy, ang = pose
            for pad_rec in part.get("pads") or []:
                px, py = geo.rot_pt(float(pad_rec.get("x", 0.0)), float(pad_rec.get("y", 0.0)), ang)
                pw = max(2.0, float(pad_rec.get("w", 12.0)) * scale)
                ph = max(2.0, float(pad_rec.get("h", 12.0)) * scale)
                if int(round(ang + float(pad_rec.get("pad_angle", 0.0)))) % 180 == 90:
                    pw, ph = ph, pw
                th = bool(pad_rec.get("through_hole", False)) or pad_rec.get("layer_id") == 12
                pcol = "#eab308" if th else ("#f59e0b" if side_pass == "Top" else "#38bdf8")
                pcx, pcy = sx(cx + px), sy(cy + py)
                lines.append(
                    f'<rect x="{round(pcx - pw / 2, 2)}" y="{round(pcy - ph / 2, 2)}" '
                    f'width="{round(pw, 2)}" height="{round(ph, 2)}" fill="{pcol}"/>'
                )
                if th:
                    hd = (
                        max(float(pad_rec.get("hole_w", 0.0)), float(pad_rec.get("hole_h", 0.0)))
                        * scale
                    )
                    if hd > 1.0:
                        lines.append(
                            f'<circle cx="{pcx}" cy="{pcy}" r="{round(hd / 2, 2)}" fill="#0f172a"/>'
                        )
            lines.append(
                f'<text x="{sx(cx)}" y="{sy(cy) + 3}" fill="#f8fafc" font-size="11" '
                f'stroke="#0f172a" stroke-width="3" paint-order="stroke" '
                f'text-anchor="middle">{html.escape(des)}</text>'
            )

    lines.append("</svg>")
    out_svg.parent.mkdir(parents=True, exist_ok=True)
    out_svg.write_text("\n".join(lines), encoding="utf-8")
    return str(out_svg.absolute())


class LayoutIterationTracker:
    """最多 N 轮（默认 3 轮）布局迭代保护器，自动保留历史最优方案，防止越改越差。"""

    def __init__(self, *, max_rounds: int = 3) -> None:
        if max_rounds < 1:
            raise ValueError("max_rounds 必须 >= 1")
        self.max_rounds = max_rounds
        self._records: list[Row] = []
        self._best_index: int | None = None

    @property
    def rounds(self) -> int:
        return len(self._records)

    @property
    def best_round(self) -> int | None:
        return (self._best_index + 1) if self._best_index is not None else None

    @property
    def best_plan(self) -> Row | None:
        if self._best_index is None:
            return None
        plan: Row = self._records[self._best_index]["plan"]
        return plan

    @property
    def best_options(self) -> Row | None:
        if self._best_index is None:
            return None
        opts: Row = self._records[self._best_index]["options"]
        return opts

    @staticmethod
    def _rank_key(plan: Row) -> tuple[float, ...]:
        feasible = 1 if plan.get("feasible") is True else 0
        after = plan.get("after") or {}
        hard_ok = 1 if after.get("hard_passed") is True else 0
        cs = plan.get("constraint_summary") or {}
        hard_infeasible = int(cs.get("hard_infeasible", 0))
        qf = plan.get("layout_quality_feedback") or {}
        score = float(qf.get("composite_score", 0.0))
        hpwl = float(after.get("signal_hpwl_mil") or 1e12)
        summary = ((plan.get("metrics") or {}).get("board_channels") or {}).get("summary") or {}
        # 先比较验证范围与关键通道。保留未接入新版检查的历史记录间的原排序。
        return (
            feasible,
            hard_ok,
            -hard_infeasible,
            int(bool(summary.get("path_count"))),
            -summary.get("unknown_count", 0),
            -summary.get("corridor_unknown_count", 0),
            -summary.get("critical_risk_count", 0),
            -summary.get("corridor_risk_count", 0),
            -summary.get("conflict_count", 0),
            score,
            -hpwl,
        )

    def record(self, plan: Row, *, options: Row | None = None) -> Row:
        if len(self._records) >= self.max_rounds:
            raise ValueError(f"已超过最大迭代轮数上限（{self.max_rounds}）")
        rank = self._rank_key(plan)
        digest = ((plan.get("metrics") or {}).get("channel_plan") or {}).get("plan_digest")
        if (
            self._records
            and digest
            and any(r["plan_digest"] and digest != r["plan_digest"] for r in self._records)
        ):
            raise ValueError("整板通道必查清单或来源不同，不能跨基线选优")
        idx = len(self._records)
        is_best = False
        if self._best_index is None or rank > self._records[self._best_index]["rank"]:
            self._best_index = idx
            is_best = True
        qf = plan.get("layout_quality_feedback") or {}
        entry: Row = {
            "round": idx + 1,
            "rank": rank,
            "plan_digest": digest,
            "is_best": is_best,
            "feasible": bool(plan.get("feasible")),
            "hard_passed": bool((plan.get("after") or {}).get("hard_passed")),
            "score": float(qf.get("composite_score", 0.0)),
            "constraint_summary": plan.get("constraint_summary"),
            "plan": plan,
            "options": dict(options or {}),
        }
        self._records.append(entry)
        return {k: v for k, v in entry.items() if k not in ("plan", "options", "rank")}

    def summary_history(self) -> list[Row]:
        return [
            {k: v for k, v in r.items() if k not in ("plan", "options", "rank")}
            for r in self._records
        ]
