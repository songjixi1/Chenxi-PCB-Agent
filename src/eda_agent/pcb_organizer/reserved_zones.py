"""T5 临时预留区域约束：以真实板框为基准解析尺寸/单位/板面/用途，按实际封装轮廓检冲突。

特性：
- 区分预留器件空间（component_clearance）、禁铜（copper_keepout）与限高（height_limit），
  绝不把临时空间预留擅自写入永久禁铜；
- 按器件实际旋转包围盒检查碰撞，不止看器件中心，且考虑通孔跨面影响；
- 冲突涉及固定接口或锁定器件时严禁暗移，明确列出冲突与可选方案交由用户决定；
- 仅针对受影响的可移动器件生成最小避让位姿，保持无关区域不动，支持草案继承与叠图展示。
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import generic_board as geo

Row = dict[str, Any]
MIL_PER_MM = 1.0 / 0.0254
_PURPOSES = frozenset({"component_clearance", "copper_keepout", "height_limit", "assembly_zone"})
_SIDES = frozenset({"Top", "Bottom", "Both"})


def _to_mil(spec: Row, key_mm: str, key_mil: str, default: float = 0.0) -> float:
    if spec.get(key_mil) is not None:
        return float(spec[key_mil])
    if spec.get(key_mm) is not None:
        return float(spec[key_mm]) * MIL_PER_MM
    return default


def resolve_reserved_zone(board: Row, spec: Row) -> Row:
    """将用户描述的区域（角/边/坐标 + mm 或 mil 尺寸 + 板面 + 用途）解析到真实板框坐标系。"""
    outline = board.get("outline") or {}
    min_x = float(outline["min_x"])
    min_y = float(outline["min_y"])
    max_x = float(outline["max_x"])
    max_y = float(outline["max_y"])
    bw, bh = max_x - min_x, max_y - min_y
    if bw <= 0 or bh <= 0:
        raise ValueError("板框尺寸无效，无法解析预留区域")

    w_mil = _to_mil(spec, "width_mm", "width_mil")
    h_mil = _to_mil(spec, "height_mm", "height_mil")
    if w_mil <= 0 or h_mil <= 0:
        raise ValueError("预留区域宽高必须为正数")

    off_x = _to_mil(spec, "offset_x_mm", "offset_x_mil", 0.0)
    off_y = _to_mil(spec, "offset_y_mm", "offset_y_mil", 0.0)
    if off_x < 0 or off_y < 0:
        raise ValueError("边距偏移不能为负")

    anchor = str(spec.get("corner") or spec.get("anchor") or "bottom_right").strip().lower()
    if anchor == "bottom_right":
        x0, x1 = max_x - off_x - w_mil, max_x - off_x
        y0, y1 = min_y + off_y, min_y + off_y + h_mil
    elif anchor == "bottom_left":
        x0, x1 = min_x + off_x, min_x + off_x + w_mil
        y0, y1 = min_y + off_y, min_y + off_y + h_mil
    elif anchor == "top_right":
        x0, x1 = max_x - off_x - w_mil, max_x - off_x
        y0, y1 = max_y - off_y - h_mil, max_y - off_y
    elif anchor == "top_left":
        x0, x1 = min_x + off_x, min_x + off_x + w_mil
        y0, y1 = max_y - off_y - h_mil, max_y - off_y
    elif anchor == "center":
        cx, cy = (min_x + max_x) / 2.0, (min_y + max_y) / 2.0
        x0, x1 = cx - w_mil / 2.0, cx + w_mil / 2.0
        y0, y1 = cy - h_mil / 2.0, cy + h_mil / 2.0
    elif anchor == "point":
        px = _to_mil(spec, "x_mm", "x_mil")
        py = _to_mil(spec, "y_mm", "y_mil")
        # point 按左下角相对板框原点 (min_x, min_y) 定位
        x0, x1 = min_x + px, min_x + px + w_mil
        y0, y1 = min_y + py, min_y + py + h_mil
    else:
        raise ValueError(f"不支持的区域锚点：{anchor}")

    raw_side = str(spec.get("side") or "Top").strip()
    side = {"top": "Top", "bottom": "Bottom", "both": "Both"}.get(raw_side.lower(), raw_side)
    if side not in _SIDES:
        raise ValueError(f"板面仅支持 Top / Bottom / Both，收到：{raw_side}")
    purpose = str(spec.get("purpose") or "component_clearance")
    if purpose not in _PURPOSES:
        raise ValueError(f"不支持的区域用途：{purpose}")

    inside_board = (
        x0 >= min_x - 1e-3 and x1 <= max_x + 1e-3 and y0 >= min_y - 1e-3 and y1 <= max_y + 1e-3
    )
    if not inside_board:
        raise ValueError("预留区域超出真实板框范围，请检查尺寸或边距")

    return dict(
        id=str(spec.get("id") or spec.get("name") or f"zone_{anchor}"),
        name=str(spec.get("name") or spec.get("id") or f"预留区({anchor})"),
        anchor=anchor,
        side=side,
        purpose=purpose,
        write_permanent_keepout=False,
        max_height_mm=float(spec["max_height_mm"])
        if spec.get("max_height_mm") is not None
        else None,
        width_mm=round(w_mil / MIL_PER_MM, 3),
        height_mm=round(h_mil / MIL_PER_MM, 3),
        box_mil=[round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
        spec=dict(spec),
    )


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    clearance_mil: float = 0.0,
) -> bool:
    return not (
        a[2] + clearance_mil <= b[0]
        or b[2] + clearance_mil <= a[0]
        or a[3] + clearance_mil <= b[1]
        or b[3] + clearance_mil <= a[1]
    )


def _component_world_box(
    part: Row, pose: tuple[float, float, float]
) -> tuple[float, float, float, float]:
    local = part.get("bbox") or part.get("body_bbox") or [-20.0, -20.0, 20.0, 20.0]
    if part.get("local_mirror_pending"):
        local = [local[0], -local[3], local[2], -local[1]]
    return geo.world_bbox(local, pose[0], pose[1], pose[2])


def _is_through_hole(part: Row) -> bool:
    return any(bool(pad.get("through_hole")) for pad in part.get("pads", []))


def _side_conflicts(part: Row, zone_side: str) -> bool:
    if zone_side == "Both" or _is_through_hole(part):
        return True
    return str(part.get("side") or "Top") == zone_side


def _alternative_zone_options(
    board: Row, zone: Row, fixed_boxes: list[tuple[str, tuple[float, float, float, float]]]
) -> list[Row]:
    """当预留区与固定接口冲突时，生成清晰的备选方案供用户决定（绝不暗移固定件）。"""
    outline = board["outline"]
    min_x, min_y, max_x, max_y = (
        float(outline["min_x"]),
        float(outline["min_y"]),
        float(outline["max_x"]),
        float(outline["max_y"]),
    )
    zx0, zy0, zx1, zy1 = zone["box_mil"]
    zw, zh = zx1 - zx0, zy1 - zy0
    options: list[Row] = []

    # 备选 1：紧邻冲突固定件向板内平移留空区（左移或上移）
    margin = 20.0
    candidates = [
        ("向左侧避开固定件", (min(b[0] for _, b in fixed_boxes) - margin - zw, zy0)),
        ("向上方避开固定件", (zx0, max(b[3] for _, b in fixed_boxes) + margin)),
        ("向右侧避开固定件", (max(b[2] for _, b in fixed_boxes) + margin, zy0)),
        ("向下方避开固定件", (zx0, min(b[1] for _, b in fixed_boxes) - margin - zh)),
    ]
    for label, (nx0, ny0) in candidates:
        nx1, ny1 = nx0 + zw, ny0 + zh
        if nx0 >= min_x and nx1 <= max_x and ny0 >= min_y and ny1 <= max_y:
            cand_box = (nx0, ny0, nx1, ny1)
            if not any(_boxes_overlap(cand_box, fb, 5.0) for _, fb in fixed_boxes):
                options.append(
                    dict(
                        option="shift_zone",
                        description=f"{label}（保留固定接口原位）",
                        suggested_box_mil=[round(v, 2) for v in cand_box],
                    )
                )
    if zone["side"] != "Both":
        alt_side = "Bottom" if zone["side"] == "Top" else "Top"
        options.append(
            dict(
                option="flip_zone_side",
                description=f"若机械装配允许，将预留区域改到背面（{alt_side}）以避开正面贴片接口",
                suggested_side=alt_side,
            )
        )
    conflict_names = sorted({des for des, _ in fixed_boxes})
    options.append(
        dict(
            option="release_fixed",
            description=f"由用户明确放开固定件 {', '.join(conflict_names)} 的位置约束后再重排",
            affected_fixed=conflict_names,
        )
    )
    return options


def check_reserved_zones(
    board: Row,
    poses: Mapping[str, Any],
    zones_spec: list[Row],
    *,
    fixed_designators: set[str] | None = None,
    clearance_mil: float = 10.0,
) -> Row:
    """按实际旋转封装轮廓核验全部预留区域，严格区分固定件冲突与可移动件冲突。"""
    fixed_set = set(fixed_designators or ())
    resolved_zones = [
        z if "box_mil" in z and "width_mm" in z else resolve_reserved_zone(board, z)
        for z in zones_spec
    ]
    parts = {str(p["des"]): p for p in board.get("components", [])}
    zone_results: list[Row] = []
    all_fixed_conflicts: list[Row] = []
    all_movable_conflicts: list[Row] = []

    for zone in resolved_zones:
        # 板载模块的天线投影区天然与其封装相交。仅对绑定到同一位姿的模块
        # 分开核实自身全部焊盘，其他器件仍按原有装配净距检查。
        spec = zone.get("spec", zone)
        owner = spec.get("owner_designator") if zone.get("purpose") == "copper_keepout" else None
        if owner and (owner not in parts or not spec.get("owner_pose_mil")):
            raise ValueError("器件下方禁铜区须绑定实际器件和基准位姿")
        zbox = (
            float(zone["box_mil"][0]),
            float(zone["box_mil"][1]),
            float(zone["box_mil"][2]),
            float(zone["box_mil"][3]),
        )
        fixed_hits: list[Row] = []
        fixed_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
        movable_hits: list[Row] = []
        for des, part in sorted(parts.items()):
            if not _side_conflicts(part, str(zone["side"])):
                continue
            p_raw = poses.get(des)
            pose = (
                (float(p_raw[0]), float(p_raw[1]), float(p_raw[2]))
                if p_raw is not None
                else (float(part["x"]), float(part["y"]), float(part["ang"]))
            )
            cbox = _component_world_box(part, pose)
            if des == owner:
                if list(pose) != list(spec["owner_pose_mil"]):
                    raise ValueError(f"{des} 位姿变化，须重新核实器件下方的禁铜区位置")
                if not part.get("pads") or part.get("fp_verified") is not True:
                    raise ValueError(f"{des} 缺少可核实的封装焊盘，不能核对器件下方禁铜区")
                projected = geo.layout_geometry({"components": [part]})["components"][0]
                boxes = [
                    geo.pad_world_bbox(pad, *pose)
                    for pad in projected["pads"]
                    if zone["side"] == "Both" or zone["side"] in geo.copper_layers(projected, pad)
                ]
                if not boxes:
                    raise ValueError(f"{des} 指定板面没有可核实的铜焊盘")
                clearance = min(geo.box_gap(box, zbox) for box in boxes)
                zone["owner_pad_gap_mil"] = round(clearance, 4)
                zone["copper_scope"] = "仅核器件焊盘，走线、过孔、铺铜与实际禁布规则须另核"
                if clearance > 0:
                    continue
            elif not _boxes_overlap(cbox, zbox, clearance_mil):
                continue
            entry = dict(
                zone_id=zone["id"],
                designator=des,
                side=part.get("side"),
                through_hole=_is_through_hole(part),
                locked=bool(part.get("locked")),
                fixed=bool(part.get("locked") or des in fixed_set),
                component_box_mil=[round(v, 2) for v in cbox],
                zone_box_mil=[round(v, 2) for v in zbox],
            )
            if entry["fixed"]:
                fixed_hits.append(entry)
                fixed_boxes.append((des, cbox))
            else:
                movable_hits.append(entry)
        options = _alternative_zone_options(board, zone, fixed_boxes) if fixed_hits else []
        zone_results.append(
            dict(
                zone=zone,
                passed=not fixed_hits and not movable_hits,
                fixed_conflicts=fixed_hits,
                movable_conflicts=movable_hits,
                resolution_options=options,
            )
        )
        all_fixed_conflicts.extend(fixed_hits)
        all_movable_conflicts.extend(movable_hits)

    return dict(
        ok=True,
        passed=not all_fixed_conflicts and not all_movable_conflicts,
        requires_user_decision=bool(all_fixed_conflicts),
        zones=resolved_zones,
        zone_results=zone_results,
        fixed_conflicts=all_fixed_conflicts,
        movable_conflicts=all_movable_conflicts,
        temporary_policy_note="预留空间仅作为当前草案及后续改版的布局约束保存，不擅自写入永久禁铜规则",
    )


def suggest_minimal_relocation(
    board: Row,
    poses: Mapping[str, Any],
    zones_spec: list[Row],
    *,
    fixed_designators: set[str] | None = None,
    clearance_mil: float = 20.0,
) -> Row:
    """只移动与预留区重叠的可移动器件，尽量保持无关区域原位，绝不暗移固定件或锁定件。"""
    fixed_set = set(fixed_designators or ())
    report = check_reserved_zones(board, poses, zones_spec, fixed_designators=fixed_set)
    if report["requires_user_decision"]:
        return dict(
            ok=False,
            status="FIXED_CONFLICT_NEEDS_DECISION",
            relocated={},
            untouched=sorted(poses.keys()),
            report=report,
            reason="固定接口或锁定件占用目标预留区，已停止自动避让，请用户从 resolution_options 中决定",
        )
    if report["passed"]:
        return dict(
            ok=True,
            status="ALREADY_CLEAR",
            relocated={},
            untouched=sorted(poses.keys()),
            report=report,
        )

    outline = board["outline"]
    min_x, min_y, max_x, max_y = (
        float(outline["min_x"]),
        float(outline["min_y"]),
        float(outline["max_x"]),
        float(outline["max_y"]),
    )
    parts = {str(p["des"]): p for p in board.get("components", [])}
    current: dict[str, list[float]] = {
        str(d): [float(v[0]), float(v[1]), float(v[2])] for d, v in poses.items()
    }
    affected = sorted({hit["designator"] for hit in report["movable_conflicts"]})
    zone_boxes = [
        (
            float(z["box_mil"][0]),
            float(z["box_mil"][1]),
            float(z["box_mil"][2]),
            float(z["box_mil"][3]),
        )
        for z in report["zones"]
    ]
    relocated: dict[str, Row] = {}
    unresolved: list[str] = []

    for des in affected:
        part = parts[des]
        ox, oy, oang = current[des]
        obox = _component_world_box(part, (ox, oy, oang))
        half_w = (obox[2] - obox[0]) / 2.0
        half_h = (obox[3] - obox[1]) / 2.0
        other_boxes = [
            _component_world_box(
                parts[other], (current[other][0], current[other][1], current[other][2])
            )
            for other in current
            if other != des and _side_conflicts(parts[other], str(part.get("side") or "Top"))
        ]

        # 在同心螺旋网格上寻找离原位最近的合法无碰撞点（兼顾最小扰动与边界余量）
        best: tuple[float, float, float] | None = None
        step = 40.0
        for ring in range(1, 35):
            r_dist = ring * step
            for dx in (-r_dist, 0.0, r_dist):
                for dy in (-r_dist, 0.0, r_dist):
                    if dx == 0.0 and dy == 0.0:
                        continue
                    nx, ny = ox + dx, oy + dy
                    if (
                        nx - half_w < min_x + 15.0
                        or nx + half_w > max_x - 15.0
                        or ny - half_h < min_y + 15.0
                        or ny + half_h > max_y - 15.0
                    ):
                        continue
                    cand_box = _component_world_box(part, (nx, ny, oang))
                    if any(_boxes_overlap(cand_box, zb, clearance_mil) for zb in zone_boxes):
                        continue
                    if any(_boxes_overlap(cand_box, ob, clearance_mil) for ob in other_boxes):
                        continue
                    dist = (dx * dx + dy * dy) ** 0.5
                    if best is None or dist < best[0]:
                        best = (dist, nx, ny)
            if best is not None:
                break
        if best is None:
            unresolved.append(des)
        else:
            _, nx, ny = best
            current[des] = [round(nx, 2), round(ny, 2), oang]
            relocated[des] = dict(
                before=[ox, oy, oang],
                after=[round(nx, 2), round(ny, 2), oang],
                shift_mil=round(best[0], 2),
            )

    after_report = check_reserved_zones(board, current, zones_spec, fixed_designators=fixed_set)
    return dict(
        ok=not unresolved and after_report["passed"],
        status="RELOCATED" if (not unresolved and after_report["passed"]) else "PARTIAL_UNRESOLVED",
        relocated=relocated,
        unresolved=unresolved,
        untouched=sorted(set(current) - set(relocated)),
        poses=current,
        report=after_report,
    )


def render_zones_overlay_svg(
    board: Row,
    before_poses: Mapping[str, Any],
    after_poses: Mapping[str, Any],
    zone_report: Row,
    out_path: Path,
) -> str:
    """叠加显示板框、预留区边界、受影响器件前后位置与位移箭头。"""
    outline = board["outline"]
    min_x, min_y, max_x, max_y = (
        float(outline["min_x"]),
        float(outline["min_y"]),
        float(outline["max_x"]),
        float(outline["max_y"]),
    )
    pad = 120.0
    vx, vy = min_x - pad, -max_y - pad
    vw, vh = (max_x - min_x) + 2 * pad, (max_y - min_y) + 2 * pad
    parts = {str(p["des"]): p for p in board.get("components", [])}
    moved = {
        des
        for des in parts
        if before_poses.get(des) is not None
        and after_poses.get(des) is not None
        and list(before_poses[des]) != list(after_poses[des])
    }
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}" width="1100">',
        f'<rect x="{vx:.1f}" y="{vy:.1f}" width="{vw:.1f}" height="{vh:.1f}" fill="#f8fafc"/>',
        f'<rect x="{min_x:.1f}" y="{-max_y:.1f}" width="{max_x - min_x:.1f}" height="{max_y - min_y:.1f}" '
        f'fill="#ffffff" stroke="#0f172a" stroke-width="6"/>',
    ]
    for zone in zone_report.get("zones") or []:
        zx0, zy0, zx1, zy1 = zone["box_mil"]
        svg.append(
            f'<rect x="{zx0:.1f}" y="{-zy1:.1f}" width="{zx1 - zx0:.1f}" height="{zy1 - zy0:.1f}" '
            f'fill="#fef3c7" fill-opacity="0.55" stroke="#d97706" stroke-dasharray="14,8" stroke-width="5"/>'
        )
        label = f"{zone['name']} ({zone['width_mm']}x{zone['height_mm']}mm {zone['side']})"
        svg.append(
            f'<text x="{zx0 + 12:.1f}" y="{-zy1 + 42:.1f}" font-size="28" font-family="sans-serif" '
            f'font-weight="bold" fill="#92400e">{html.escape(label)}</text>'
        )
    for des, part in sorted(parts.items()):
        ap = after_poses.get(des) or [part["x"], part["y"], part["ang"]]
        abox = _component_world_box(part, (float(ap[0]), float(ap[1]), float(ap[2])))
        is_moved = des in moved
        if is_moved:
            bp = before_poses[des]
            bbox_old = _component_world_box(part, (float(bp[0]), float(bp[1]), float(bp[2])))
            svg.append(
                f'<rect x="{bbox_old[0]:.1f}" y="{-bbox_old[3]:.1f}" '
                f'width="{bbox_old[2] - bbox_old[0]:.1f}" height="{bbox_old[3] - bbox_old[1]:.1f}" '
                f'fill="none" stroke="#94a3b8" stroke-dasharray="8,6" stroke-width="3"/>'
            )
            svg.append(
                f'<line x1="{float(bp[0]):.1f}" y1="{-float(bp[1]):.1f}" '
                f'x2="{float(ap[0]):.1f}" y2="{-float(ap[1]):.1f}" stroke="#2563eb" stroke-width="4"/>'
            )
        fill = "#bfdbfe" if is_moved else "#e2e8f0"
        stroke = "#1d4ed8" if is_moved else "#475569"
        svg.append(
            f'<rect x="{abox[0]:.1f}" y="{-abox[3]:.1f}" width="{abox[2] - abox[0]:.1f}" '
            f'height="{abox[3] - abox[1]:.1f}" fill="{fill}" stroke="{stroke}" stroke-width="3"/>'
        )
        svg.append(
            f'<text x="{abox[0] + 6:.1f}" y="{-abox[3] + 24:.1f}" font-size="22" '
            f'font-family="monospace" fill="#0f172a">{html.escape(des)}</text>'
        )
    svg.append("</svg>")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(svg), encoding="utf-8")
    return str(out_path)
