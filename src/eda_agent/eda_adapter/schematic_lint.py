"""原理图视觉与结构质检器（Schematic Visual Linter）。

移植与融合：
- easyeda-agent (MIT, Copyright 2026 zhoushoujianwork) `scripts/lint.py` 质检规则：
  flag 过密警告 (`flag_density`)、短局部信号网分散标签 (`local_net_as_flag`)、
  标识压脚 (`flag_on_pin`)、零长/悬空线、朝向异常、器件重叠、异网标识共线穿件。
- 本项目 `schematic_organizer.py`：导线穿越器件本体、交叉/折返、原生图框保护、
  真实直连导线覆盖率 (`direct_wire_ratio`)。
"""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

from .cbb_archive import _extract_symbol_pins, _part_pins
from .cbb_sch_layout import _Circuit, _circuit, _meta, _pages, _symbols
from .pin_geometry import native_pin
from .schematic import SchematicSnapshot, Sheet
from .schematic_frames import extract_sheet_title_blocks, is_title_block_instance
from .schematic_organizer import (
    _body_box,
    _count_wire_foldbacks,
    _load_snapshot,
    _num,
    _segments_properly_cross,
)
from .schematic_router import is_ground_net, is_power_net

Row = dict[str, Any]


def _seg_through_box(
    seg: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
    tol: float = 1.0,
) -> bool:
    """判断正交线段内部是否穿越矩形本体（仅端点贴边不算穿越）。"""
    ax, ay, bx, by = seg
    x0, y0, x1, y1 = box
    if abs(ay - by) <= 0.5:
        if not (y0 + tol < ay < y1 - tol):
            return False
        lo, hi = min(ax, bx), max(ax, bx)
        return hi > x0 + tol and lo < x1 - tol
    if abs(ax - bx) <= 0.5:
        if not (x0 + tol < ax < x1 - tol):
            return False
        lo, hi = min(ay, by), max(ay, by)
        return hi > y0 + tol and lo < y1 - tol
    return False


def _physical_roots(
    page: Sheet, pin_coords: dict[tuple[str, str], tuple[float, float]]
) -> dict[tuple[str, str], tuple[Any, ...]]:
    """只按实体线段判断直连，跨组 T 接导通，交叉内点、同名网标均不代表画了导线。"""
    graph = _Circuit()
    lines = [seg for group in page.groups for seg in group.segments]
    points = {v for line in lines for v in (line.start_mil, line.end_mil)}
    pins = {pin: (round(x * 10, 3), round(-y * 10, 3)) for pin, (x, y) in pin_coords.items()}
    points.update(pins.values())
    for line in lines:
        for pt in points:
            if line.contains(pt):
                graph.join(line.start_mil, pt)
    return {pin: graph.root(pt) for pin, pt in pins.items()}


def lint_schematic(source: Path | bytes | SchematicSnapshot) -> Row:
    """对真实原理图快照/归档执行全面视觉与可读性质检。"""
    snap = _load_snapshot(source)
    pages = _pages(snap)
    symbols = _symbols(snap)
    circ = _circuit(snap, allow_dangling_line_groups=True)
    partitions = circ.partitions()

    page_results: list[Row] = []
    total_critical = 0
    total_warnings = 0

    for page in pages:
        title = str(_meta(page.document).get("title") or "P1")
        title_blocks = extract_sheet_title_blocks(page)
        tb_ids = {str(tb["primitive_id"]) for tb in title_blocks}
        records = page.document.records

        # 1. 本体和引脚内部统一为 native_pin 的 Y 向下坐标，返回定位时转为编辑器 Y 向上。
        parts = [i for i in page.instances if i.designator and i.source.local_id not in tb_ids]
        flags = [i for i in page.instances if not i.designator and not is_title_block_instance(i)]
        comp_boxes: dict[str, tuple[float, float, float, float]] = {}
        pin_coords: dict[tuple[str, str], tuple[float, float]] = {}
        pin_at_pt: dict[tuple[int, int], list[tuple[str, str]]] = defaultdict(list)

        for inst in parts:
            des = str(inst.designator or "")
            if not des:
                continue
            sym = symbols.get(inst.symbol or "")
            if not sym:
                continue
            comp_boxes[des] = _body_box(inst, sym)
            pins = _part_pins(_extract_symbol_pins(sym), inst.part)
            for p in pins:
                px, py = native_pin(inst.source.data, p["source"])[:2]
                key = (des, str(p["number"]))
                pin_coords[key] = (px, py)
                pin_at_pt[(round(px * 2), round(py * 2))].append(key)

        flag_on_pin: list[str] = []
        for fi in flags:
            sym = symbols.get(fi.symbol or "")
            if not sym:
                continue
            attrs = {item.data.get("key"): item.data.get("value") for item in fi.attributes}
            fnet = str(attrs.get("NET") or attrs.get("Name") or fi.source.local_id)
            for p in _part_pins(_extract_symbol_pins(sym), fi.part):
                fx, fy = native_pin(fi.source.data, p["source"])[:2]
                ptk = (round(fx * 2), round(fy * 2))
                if ptk in pin_at_pt:
                    flag_on_pin.append(f"{fnet}@{pin_at_pt[ptk][0][0]}.{pin_at_pt[ptk][0][1]}")

        # 2. 器件本体重叠
        comp_overlaps = [
            [a, b]
            for (a, ba), (b, bb) in combinations(comp_boxes.items(), 2)
            if (min(ba[2], bb[2]) - max(ba[0], bb[0]) > 1e-2)
            and (min(ba[3], bb[3]) - max(ba[1], bb[1]) > 1e-2)
        ]

        # 3. 导线几何统计（与 native_pin/_body_box 一致）
        all_segs: list[tuple[float, float, float, float]] = []
        zero_wires = 0
        foldbacks = 0
        for r in records:
            if r.kind != "LINE" or not r.data.get("lineGroup"):
                continue
            sx, sy = _num(r.data.get("startX")), _num(r.data.get("startY"))
            ex, ey = _num(r.data.get("endX")), _num(r.data.get("endY"))
            if abs(sx - ex) < 1e-4 and abs(sy - ey) < 1e-4:
                zero_wires += 1

        for g in page.groups:
            g_segs: list[tuple[float, float, float, float]] = []
            for s in g.segments:
                # 线段以 Y 向上的 mil 储存，转为 Y 向下的 10 mil。
                seg = (
                    s.start_mil[0] / 10.0,
                    -s.start_mil[1] / 10.0,
                    s.end_mil[0] / 10.0,
                    -s.end_mil[1] / 10.0,
                )
                g_segs.append(seg)
            foldbacks += _count_wire_foldbacks(g_segs)
            all_segs.extend(g_segs)

        crossings = sum(
            1 for s1, s2 in combinations(all_segs, 2) if _segments_properly_cross(s1, s2)
        )

        # 导线穿件统计（既检查穿其他器件，也检查同器件对侧引脚之间直接从元件本体正中横穿！）
        wire_through_body: list[str] = []
        for des, box in comp_boxes.items():
            # 内核框（略内缩，识别从元件本体正底下穿过的线段）
            bw, bh = box[2] - box[0], box[3] - box[1]
            core = (
                box[0] + min(4.0, bw * 0.2),
                box[1] + min(4.0, bh * 0.2),
                box[2] - min(4.0, bw * 0.2),
                box[3] - min(4.0, bh * 0.2),
            )
            for seg in all_segs:
                if _seg_through_box(seg, box, tol=1.5):
                    a_in = (
                        box[0] - 1.0 <= seg[0] <= box[2] + 1.0
                        and box[1] - 1.0 <= seg[1] <= box[3] + 1.0
                    )
                    b_in = (
                        box[0] - 1.0 <= seg[2] <= box[2] + 1.0
                        and box[1] - 1.0 <= seg[3] <= box[3] + 1.0
                    )
                    if not (a_in or b_in):
                        wire_through_body.append(des)
                        break
                    # 若两点分别位于器件两端且线段横贯内核（如按键/电容引脚间直穿本体）也判定为导线穿件！
                    if a_in and b_in and core[2] > core[0] + 1.0 and core[3] > core[1] + 1.0:
                        if _seg_through_box(seg, core, tol=0.5):
                            wire_through_body.append(des)
                            break

        # 3b. 原理图图框外框与右下角标题栏冲突检查（电路器件、导线与分区框均严禁侵占图框/标题栏！）
        title_block_conflicts: list[str] = []
        if title_blocks:
            ib = title_blocks[0].get("interior_box")
            if isinstance(ib, list) and len(ib) == 4:
                ix1, iy1, ix2, iy2 = (float(ib[0]), float(ib[1]), float(ib[2]), float(ib[3]))
                tb_left = ix2 - 710.0
                tb_top = iy1 + 180.0
                for des, box in comp_boxes.items():
                    bx0, bx1 = sorted((box[0], box[2]))
                    by0, by1 = sorted((-box[1], -box[3]))
                    if bx0 < ix1 - 2.0 or bx1 > ix2 + 2.0 or by0 < iy1 - 2.0 or by1 > iy2 + 2.0:
                        title_block_conflicts.append(f"{des}超出图框内框")
                    elif bx1 > tb_left and by0 < tb_top:
                        title_block_conflicts.append(f"{des}侵占右下角标题栏")
                for wire in page.groups:
                    for line in wire.segments:
                        points = [(x / 10, y / 10) for x, y in (line.start_mil, line.end_mil)]
                        if any(
                            not (ix1 - 2 <= x <= ix2 + 2 and iy1 - 2 <= y <= iy2 + 2)
                            for x, y in points
                        ):
                            title_block_conflicts.append(
                                f"导线 {wire.net or wire.source.local_id} 超出内框"
                            )
                            break
                        if any(x > tb_left and y < tb_top for x, y in points):
                            title_block_conflicts.append(
                                f"导线 {wire.net or wire.source.local_id} 侵占标题栏"
                            )
                            break
                for r in records:
                    if r.kind == "RECT":
                        rx1 = _num(r.data.get("dotX1"), _num(r.data.get("x")))
                        rx2 = _num(r.data.get("dotX2"), rx1 + _num(r.data.get("width")))
                        ry1_raw = _num(r.data.get("dotY1"), _num(r.data.get("y")))
                        ry2_raw = _num(r.data.get("dotY2"), ry1_raw + _num(r.data.get("height")))
                        ry1, ry2 = (
                            sorted((ry1_raw, ry2_raw))
                            if r.data.get("yAxisDirection") == "up"
                            else sorted((-ry1_raw, -ry2_raw))
                        )
                        fx1, fx2 = sorted((rx1, rx2))
                        if fx2 > tb_left + 1.0 and ry1 < tb_top - 1.0:
                            title_block_conflicts.append(
                                f"分区框[{round(fx1)},{round(ry1)},{round(fx2)},{round(ry2)}]侵占右下角标题栏"
                            )

        # 4. 局部信号网直连覆盖率（核心视觉指标：检测 flag-every-pin 反模式！）
        # 对本页同网 >=2 个引脚的非电源/地信号网，检查它们是否由物理相连导线直连
        page_pin_set = set(pin_coords.keys())
        local_sig_nets = 0
        direct_wired_sig_nets = 0
        scattered_local_nets: list[str] = []

        # 收集功能分区黑色框矩形（Y 轴向上正坐标），跨不同黑框的信号按专业规范应改用网络标签，不应误报为"未直连"
        frame_rects: list[tuple[float, float, float, float]] = []
        for r in records:
            if r.kind == "RECT":
                rx1 = _num(r.data.get("dotX1"), _num(r.data.get("x")))
                rx2 = _num(r.data.get("dotX2"), rx1 + _num(r.data.get("width")))
                ry1_raw = _num(r.data.get("dotY1"), _num(r.data.get("y")))
                ry2_raw = _num(r.data.get("dotY2"), ry1_raw + _num(r.data.get("height")))
                ry1, ry2 = (
                    sorted((ry1_raw, ry2_raw))
                    if r.data.get("yAxisDirection") == "up"
                    else sorted((-ry1_raw, -ry2_raw))
                )
                fx1, fx2 = sorted((rx1, rx2))
                if fx2 - fx1 >= 40.0 and ry2 - ry1 >= 40.0:
                    frame_rects.append((fx1, ry1, fx2, ry2))

        def _frame_index_of(
            pt: tuple[float, float],
            rects: list[tuple[float, float, float, float]],
        ) -> int:
            px, py = pt[0], -pt[1]
            for rect_idx, (fx1, fy1, fx2, fy2) in enumerate(rects):
                if fx1 - 2.0 <= px <= fx2 + 2.0 and fy1 - 2.0 <= py <= fy2 + 2.0:
                    return rect_idx
            return -1

        physical = _physical_roots(page, pin_coords)
        incomplete: list[Row] = []
        seen_parts: set[frozenset[tuple[str, str]]] = set()
        for pk in sorted(page_pin_set):
            info = partitions.get(pk)
            if not info:
                continue
            peers, connected, names = info
            if not connected or peers in seen_parts:
                continue
            seen_parts.add(peers)
            net_name = str(names[0]) if names else ""
            if is_ground_net(net_name) or is_power_net(net_name):
                continue
            page_peers = sorted(peers & page_pin_set)
            if not (2 <= len(page_peers) <= 5):
                continue
            # 按分区统计。跨分区网标允许，但每个区内必须把全部本地引脚画通才算直连。
            by_fr: dict[int, list[tuple[str, str]]] = defaultdict(list)
            for peer_key in page_peers:
                by_fr[_frame_index_of(pin_coords[peer_key], frame_rects)].append(peer_key)
            groups = [part for part in by_fr.values() if len(part) > 1]
            if not groups:
                continue
            local_sig_nets += 1
            fully_connected = True
            for part in groups:
                roots = {physical[pin] for pin in part}
                if len(roots) == 1:
                    continue
                fully_connected = False
                xs, ys = zip(*(pin_coords[pin] for pin in part), strict=True)
                span = max(xs) - min(xs) + max(ys) - min(ys)
                incomplete.append(
                    dict(
                        net=net_name,
                        designators=sorted({des for des, _ in part}),
                        pins=[
                            dict(des=des, pin=pin, x=x, y=-y)
                            for des, pin in part
                            for x, y in [pin_coords[des, pin]]
                        ],
                        physical_groups=len(roots),
                        span=round(span, 3),
                    )
                )
                if span <= 350.0:
                    scattered_local_nets.append(
                        f"{net_name or 'ANON'}({len(part)}脚, 跨度{round(span)}u)"
                    )
            if fully_connected:
                direct_wired_sig_nets += 1

        direct_wire_ratio = (
            round(direct_wired_sig_nets / local_sig_nets, 3) if local_sig_nets else 1.0
        )
        total_pins = len(pin_coords)
        flag_density = round(len(flags) / total_pins, 3) if total_pins else 0.0

        # 同一基线的网标挤压。字宽是估算值，仅提示定位，不代替客户端实际渲染。
        labels: list[Row] = []
        for wire in page.groups:
            for attr in wire.attributes:
                data = attr.data
                if not (data.get("key") == "NET" and wire.net and data.get("valueVisible")):
                    continue
                if data.get("x") is None or data.get("y") is None:
                    continue
                labels.append(
                    dict(
                        net=wire.net,
                        wire_id=wire.source.local_id,
                        x=_num(data.get("x")),
                        y=_num(data.get("y")) * (1 if data.get("yAxisDirection") == "up" else -1),
                        vertical=bool(_num(data.get("rotation")) % 180),
                        width=round(len(wire.net) * 0.55 * _num(data.get("fontSize"), 6.5), 2),
                    )
                )
        crowded_labels = []
        for first, second in combinations(labels, 2):
            if first["vertical"] != second["vertical"]:
                continue
            dx, dy = abs(first["x"] - second["x"]), abs(first["y"] - second["y"])
            gap, along = (dx, dy) if first["vertical"] else (dy, dx)
            if gap < 1 and along < (first["width"] + second["width"]) / 2:
                crowded_labels.append(dict(first=first, second=second))

        issues: list[str] = []
        if crowded_labels:
            issues.append(f"同排网标预计重叠 {len(crowded_labels)} 处，请在原生图页核对")
            total_warnings += len(crowded_labels)
        if comp_overlaps:
            issues.append(f"存在 {len(comp_overlaps)} 对器件本体重叠：{comp_overlaps[:5]}")
            total_critical += len(comp_overlaps)
        if flag_on_pin:
            issues.append(f"存在 {len(flag_on_pin)} 处标识压引脚：{flag_on_pin[:5]}")
            total_critical += len(flag_on_pin)
        if zero_wires:
            issues.append(f"存在 {zero_wires} 条零长度导线")
            total_critical += zero_wires
        if wire_through_body:
            issues.append(f"存在导线从元件本体底下穿过：{sorted(set(wire_through_body))[:6]}")
            total_critical += len(set(wire_through_body))
        if title_block_conflicts:
            issues.append(f"存在电路或分区框与原理图图框/标题栏冲突：{title_block_conflicts[:6]}")
            total_critical += len(title_block_conflicts)
        if scattered_local_nets:
            issues.append(
                f"{len(scattered_local_nets)} 条同页近距信号网未用真实导线直连：{scattered_local_nets[:6]}"
            )
            total_warnings += len(scattered_local_nets)
        if crossings > 6:
            issues.append(f"导线交叉较多：{crossings} 处")
            total_warnings += 1
        if not parts:
            issues.append("图页无可检查器件")
            total_warnings += 1
        if not title_blocks:
            issues.append("缺少原生原理图图框/标题栏")
            total_warnings += 1

        page_results.append(
            dict(
                page_uuid=page.document.uuid,
                title=title,
                component_count=len(parts),
                pin_count=total_pins,
                wire_group_count=len(page.groups),
                wire_segment_count=len(all_segs),
                flag_count=len(flags),
                title_block_count=len(title_blocks),
                comp_overlaps=comp_overlaps,
                flag_on_pin=flag_on_pin,
                zero_length_wires=zero_wires,
                wire_crossings=crossings,
                wire_foldbacks=foldbacks,
                wire_through_body=sorted(set(wire_through_body)),
                title_block_conflicts=title_block_conflicts,
                local_signal_nets=local_sig_nets,
                direct_wired_signal_nets=direct_wired_sig_nets,
                direct_wire_ratio=direct_wire_ratio,
                scattered_local_nets=scattered_local_nets,
                incomplete_direct_connections=incomplete,
                flag_density=flag_density,
                estimated_label_overlaps=crowded_labels,
                issues=issues,
            )
        )

    passed = total_critical == 0 and total_warnings == 0
    return dict(
        passed=passed,
        critical_count=total_critical,
        warning_count=total_warnings,
        pages=page_results,
    )
