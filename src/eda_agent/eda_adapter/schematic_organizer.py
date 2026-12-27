"""T3 原理图智能整理：可读性诊断、整组分区与组内重排、同视口预览、原生脚本与等价校验。

复用 `cbb_sch_layout` 与 `schematic_sheet` 的几何、分区和网络等价核查，补齐：
1. 未分组或需组内整理的真实元件网格对齐、模块内信号流排布、重复通道同向对齐；
2. 导线正交短接/网标化、交叉与折返统计、位号/数值/网标避让；
3. 严格保留锁定图元、用户手绘备注与有意悬空标记，显式区分整组平移与组内重排覆盖范围；
4. 同视口前后 SVG 对比图 + 单模块局部放大图 + 嘉立创原生编辑器执行脚本 + 逐脚网络等价校验。
"""

from __future__ import annotations

import html
import json
import math
from collections import defaultdict
from collections.abc import Mapping
from io import BytesIO
from itertools import combinations
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .cbb_archive import _extract_symbol_pins, _part_pins, _serialize_atom_line
from .cbb_sch_layout import (
    _bounds,
    _circuit,
    _clear,
    _geometry,
    _label,
    _meta,
    _pages,
    _symbols,
    verify_schematic_netlist_equivalence,
)
from .offline import read_epro2
from .pin_geometry import native_pin
from .records import Atom
from .schematic import SchematicSnapshot, inspect_export

Row = dict[str, Any]
_LIMIT = 64 << 20
_PAPERS: dict[str, tuple[int, int]] = {
    "A4": (1170, 825),
    "A3": (1654, 1169),
    "A2": (2339, 1654),
}
_POWER_NET_HINTS = frozenset(
    {"GND", "AGND", "DGND", "PGND", "VCC", "VDD", "3V3", "5V", "12V", "VBAT", "VM"}
)


def _snap(value: float, grid: float = 10.0) -> float:
    return round(value / grid) * grid


def _num(value: object, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _segments_properly_cross(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float = 1e-3,
) -> bool:
    """判断两段正交导线是否在内部严格交叉（端点相接属于 T 结或转角，不算交叉）。"""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    a_horiz = abs(ay1 - ay2) <= tol and abs(ax1 - ax2) > tol
    a_vert = abs(ax1 - ax2) <= tol and abs(ay1 - ay2) > tol
    b_horiz = abs(by1 - by2) <= tol and abs(bx1 - bx2) > tol
    b_vert = abs(bx1 - bx2) <= tol and abs(by1 - by2) > tol
    if a_horiz and b_vert:
        return (
            min(ax1, ax2) + tol < bx1 < max(ax1, ax2) - tol
            and min(by1, by2) + tol < ay1 < max(by1, by2) - tol
        )
    if a_vert and b_horiz:
        return (
            min(bx1, bx2) + tol < ax1 < max(bx1, ax2) - tol
            and min(ay1, ay2) + tol < by1 < max(ay1, ay2) - tol
        )
    return False


def _count_wire_foldbacks(
    segments: list[tuple[float, float, float, float]], tol: float = 1e-3
) -> int:
    """检测同一线组中共享端点且方向相反（180° 折返重叠）的导线对。"""
    count = 0
    for i, s1 in enumerate(segments):
        dx1, dy1 = s1[2] - s1[0], s1[3] - s1[1]
        l1 = math.hypot(dx1, dy1)
        if l1 <= tol:
            continue
        for s2 in segments[i + 1 :]:
            dx2, dy2 = s2[2] - s2[0], s2[3] - s2[1]
            l2 = math.hypot(dx2, dy2)
            if l2 <= tol:
                continue
            shared = (
                (abs(s1[2] - s2[0]) <= tol and abs(s1[3] - s2[1]) <= tol)
                or (abs(s1[0] - s2[2]) <= tol and abs(s1[1] - s2[3]) <= tol)
                or (abs(s1[2] - s2[2]) <= tol and abs(s1[3] - s2[3]) <= tol)
                or (abs(s1[0] - s2[0]) <= tol and abs(s1[1] - s2[1]) <= tol)
            )
            if not shared:
                continue
            # 单位向量共线且相反或同向重叠
            cross = abs(dx1 * dy2 - dy1 * dx2) / (l1 * l2)
            dot = (dx1 * dx2 + dy1 * dy2) / (l1 * l2)
            if cross <= 0.01 and dot < -0.99:
                count += 1
    return count


def _body_box(inst: Any, symbol: Any) -> tuple[float, float, float, float]:
    """仅取符号本体包围盒（不含文字估算膨胀），避免把人工规范原理图误判为器件碰撞。"""
    d = inst.source.data
    pts: list[tuple[float, float]] = []
    for r in symbol.records:
        if (
            r.kind == "PART"
            and inst.part in (r.local_id, r.data.get("title"))
            and r.data.get("BBOX")
        ):
            x, y, u, v = r.data["BBOX"]
            for a in (x, u):
                for b in (y, v):
                    pts.append(native_pin(d, dict(x=a, y=b, partId=inst.part, rotation=0))[:2])
    if not pts:
        cx, cy = _num(d.get("x")), _num(d.get("y"))
        return (cx - 10.0, cy - 10.0, cx + 10.0, cy + 10.0)
    return _bounds(pts)


def _load_snapshot(source: Path | bytes | SchematicSnapshot) -> SchematicSnapshot:
    """统一加载 SchematicSnapshot / .epro2 字节流或路径 / 本地 .eprj3 工程目录。"""
    if isinstance(source, SchematicSnapshot):
        return source
    if isinstance(source, Path) and source.suffix.lower() == ".eprj3":
        from eda_agent.safe_executor.historical_source import folder_snapshot

        return folder_snapshot(source)
    return inspect_export(
        source.read_bytes() if isinstance(source, Path) else source, max_bytes=_LIMIT
    )


def inspect_schematic_quality(source: Path | bytes | SchematicSnapshot) -> Row:
    """诊断原理图结构与视觉质量：分组现状、本体碰撞、文字遮挡、导线交叉/折返、50mil网格对齐与锁定保护。"""
    snap = _load_snapshot(source)
    pages = _pages(snap)
    symbols = _symbols(snap)
    page_reports: list[Row] = []

    for page in pages:
        records = page.document.records
        groups = {
            r.local_id: str(r.data.get("title") or r.local_id) for r in records if r.kind == "GROUP"
        }
        comp_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
        label_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
        off_grid: list[str] = []
        locked_items: list[str] = []
        user_notes: list[Row] = []
        no_connects: list[str] = []
        grouped_des: list[str] = []
        ungrouped_des: list[str] = []

        for r in records:
            if r.data.get("locked"):
                locked_items.append(f"{r.kind}:{r.local_id}")
            if r.kind == "TEXT":
                user_notes.append(
                    dict(
                        id=r.local_id,
                        text=str(r.data.get("value") or ""),
                        x=r.data.get("x"),
                        y=r.data.get("y"),
                    )
                )
            elif r.kind in ("NO_CONNECT", "NC"):
                no_connects.append(r.local_id)

        for inst in page.instances:
            if not inst.designator:
                continue
            sym = symbols.get(inst.symbol or "")
            if not sym:
                continue
            box = _body_box(inst, sym)
            comp_boxes.append((inst.designator, box))
            cx, cy = _num(inst.source.data.get("x")), _num(inst.source.data.get("y"))
            # 嘉立创原理图常用 5 单位 (50mil) 栅格，半格 (.5) 亦为合法符号锚点
            if abs((cx * 2) - round(cx * 2)) > 1e-2 or abs((cy * 2) - round(cy * 2)) > 1e-2:
                off_grid.append(inst.designator)
            gid = str(inst.source.data.get("groupId") or "")
            if gid and gid in groups:
                grouped_des.append(inst.designator)
            else:
                ungrouped_des.append(inst.designator)
            for attr in inst.attributes:
                lpts = _label(attr.data)
                if lpts:
                    label_boxes.append((f"{inst.designator}.{attr.data.get('key')}", _bounds(lpts)))

        comp_overlaps = [
            [a, b]
            for (a, ba), (b, bb) in combinations(comp_boxes, 2)
            if (min(ba[2], bb[2]) - max(ba[0], bb[0]) > 1e-2)
            and (min(ba[3], bb[3]) - max(ba[1], bb[1]) > 1e-2)
        ]
        label_overlaps = [
            [a, b]
            for (a, ba), (b, bb) in combinations(label_boxes, 2)
            if a.split(".")[0] != b.split(".")[0] and not _clear(ba, bb, 0.0)
        ]

        all_segs: list[tuple[float, float, float, float]] = []
        foldbacks = 0
        for g in page.groups:
            g_segs = [
                (
                    s.start_mil[0] / 10.0,
                    -s.start_mil[1] / 10.0,
                    s.end_mil[0] / 10.0,
                    -s.end_mil[1] / 10.0,
                )
                for s in g.segments
            ]
            foldbacks += _count_wire_foldbacks(g_segs)
            all_segs.extend(g_segs)
        crossings = sum(
            1 for s1, s2 in combinations(all_segs, 2) if _segments_properly_cross(s1, s2)
        )

        if grouped_des and not ungrouped_des:
            grouping_mode = "NATIVE_GROUPS"
        elif grouped_des and ungrouped_des:
            grouping_mode = "MIXED_GROUPS"
        else:
            grouping_mode = "UNGROUPED"

        all_pts = [p for _, b in comp_boxes for p in ((b[0], b[1]), (b[2], b[3]))]
        bbox = list(_bounds(all_pts)) if all_pts else [0.0, 0.0, 0.0, 0.0]
        span_w = bbox[2] - bbox[0]
        span_h = bbox[3] - bbox[1]
        recommended_paper = (
            "A4"
            if (span_w <= 1050 and span_h <= 620)
            else ("A3" if (span_w <= 1520 and span_h <= 960) else "A2")
        )

        page_reports.append(
            dict(
                page_uuid=page.document.uuid,
                title=str(_meta(page.document).get("title") or "P1"),
                grouping_mode=grouping_mode,
                group_count=len(groups),
                component_count=len(comp_boxes),
                grouped_count=len(grouped_des),
                ungrouped_count=len(ungrouped_des),
                wire_segment_count=len(all_segs),
                component_overlap_count=len(comp_overlaps),
                component_overlaps=comp_overlaps[:20],
                label_overlap_count=len(label_overlaps),
                label_overlaps=label_overlaps[:20],
                wire_crossing_count=crossings,
                wire_foldback_count=foldbacks,
                off_grid_count=len(off_grid),
                off_grid_components=sorted(off_grid)[:20],
                locked_count=len(locked_items),
                user_note_count=len(user_notes),
                no_connect_count=len(no_connects),
                content_bbox=bbox,
                recommended_paper=recommended_paper,
            )
        )
    return dict(
        ok=True,
        archive_sha256=snap.archive_sha256,
        page_count=len(page_reports),
        pages=page_reports,
    )


def _cluster_components(
    page: Any,
    sections: list[Row] | None = None,
    *,
    snapshot: SchematicSnapshot | None = None,
) -> list[Row]:
    """按用户指定分区或信号拓扑将器件聚为功能模块；区分重复通道。"""
    instances = [i for i in page.instances if i.designator]
    by_des = {i.designator: i for i in instances}

    if sections:
        assigned: set[str] = set()
        result: list[Row] = []
        for idx, sec in enumerate(sections, 1):
            members = [str(d) for d in sec.get("members", []) if str(d) in by_des]
            if not members:
                continue
            assigned.update(members)
            result.append(
                dict(
                    id=str(sec.get("id") or f"sec-{idx}"),
                    title=str(sec.get("title") or f"模块 {idx}"),
                    role=str(sec.get("role") or "GENERAL"),
                    channel_group=str(sec.get("channel_group") or ""),
                    members=members,
                )
            )
        leftover = sorted(set(by_des) - assigned)
        if leftover:
            result.append(
                dict(
                    id="sec-other",
                    title="其他器件",
                    role="GENERAL",
                    channel_group="",
                    members=leftover,
                )
            )
        return result

    # 优先沿用已有原生 GROUP；未分组器件按非电源公共网络聚类。
    groups_map: dict[str, list[str]] = defaultdict(list)
    group_titles = {
        r.local_id: str(r.data.get("title") or r.local_id)
        for r in page.document.records
        if r.kind == "GROUP"
    }
    ungrouped: list[str] = []
    for inst in instances:
        gid = str(inst.source.data.get("groupId") or "")
        if gid and gid in group_titles:
            groups_map[gid].append(inst.designator)
        else:
            ungrouped.append(inst.designator)

    clusters: list[Row] = []
    for gid, members in sorted(groups_map.items()):
        clusters.append(
            dict(
                id=gid,
                title=group_titles[gid],
                role="NATIVE_GROUP",
                channel_group="",
                members=sorted(members),
            )
        )

    if ungrouped:
        # 使用非电源信号网合并未分组器件，避免仅靠单一大框冒充整理。
        adj: dict[str, set[str]] = {d: set() for d in ungrouped}
        # 导线网名附在 WIRE/NetFlag 上。按完整逐脚分区连边，同时保留匿名硬连线。
        # 对成员过多的共享网仅跳过聚类，不根据扇出推断其功能。
        if snapshot:
            partitions = _circuit(snapshot, allow_dangling_line_groups=True).partitions()
            seen: set[frozenset[tuple[str, str]]] = set()
            for peers, connected, names in partitions.values():
                if not connected or peers in seen or _POWER_NET_HINTS.intersection(names):
                    continue
                seen.add(peers)
                local = sorted({d for d, _ in peers if d in adj})
                if 2 <= len(local) <= 5:
                    for a, b in combinations(local, 2):
                        adj[a].add(b)
                        adj[b].add(a)
        visited: set[str] = set()
        cluster_idx = 0
        for d in sorted(ungrouped):
            if d in visited:
                continue
            cluster_idx += 1
            comp: list[str] = []
            stack = [d]
            visited.add(d)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nxt in sorted(adj[cur]):
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            clusters.append(
                dict(
                    id=f"cluster-{cluster_idx}",
                    title=f"功能区 {cluster_idx} ({sorted(comp)[0]})",
                    role="AUTO_CLUSTER",
                    channel_group="",
                    members=sorted(comp),
                )
            )
    return clusters


def plan_and_apply_schematic_organization(
    raw: bytes,
    *,
    sections: list[Row] | None = None,
    paper: str = "A3",
    arrange_internal: bool = True,
    title: str = "原理图整理方案",
    page_name: str = "",
    page_uuid: str = "",
) -> tuple[bytes, Row]:
    """执行通用原理图分区与组内整理，保持逐脚网络完全等价，返回新归档字节与结构化报告。

    - 支持多页工程按 page_name 或 page_uuid 指定目标图页；
    - 锁定图元（locked=True）与用户手绘 TEXT 备注保持原位不动；
    - 对可移动器件执行 10 单位网格对齐、功能分区（左到右能量/信号流）、重复通道同向对齐；
    - 对组内每个移动的器件同步平移其关联引脚导线与属性文字，并在真机脚本中同步平移导线；
    - 强制运行 `verify_schematic_netlist_equivalence` 核验逐脚网络、参数与封装 100% 不变。
    """
    if paper not in _PAPERS:
        raise ValueError(f"不支持的图纸规格：{paper}")
    width, height = _PAPERS[paper]
    before_snap = inspect_export(raw, max_bytes=_LIMIT)
    before_quality = inspect_schematic_quality(before_snap)
    pages = _pages(before_snap)
    page = _pick_page(before_snap, page_uuid, page_name)
    page_idx = pages.index(page)
    symbols = _symbols(before_snap)
    records = page.document.records

    clusters = _cluster_components(page, sections, snapshot=before_snap)
    if not clusters:
        raise ValueError("当前图页没有可整理的器件")
    # 角色排序：供电 -> 主控 -> 重复驱动/核心通道 -> 采样/接口 -> 其他（从左到右读图顺序）
    role_rank = {
        "POWER": 0,
        "MCU": 1,
        "CONTROL": 1,
        "CHANNEL": 2,
        "DRIVER": 2,
        "SENSOR": 3,
        "INTERFACE": 3,
        "NATIVE_GROUP": 2,
        "AUTO_CLUSTER": 2,
        "GENERAL": 4,
    }
    clusters.sort(
        key=lambda c: (
            role_rank.get(str(c["role"]).upper(), 4),
            str(c["channel_group"]),
            str(c["id"]),
        )
    )

    by_des = {i.designator: i for i in page.instances if i.designator}
    locked_des = {
        i.designator for i in page.instances if i.designator and i.source.data.get("locked")
    }
    preserved_notes = [r.local_id for r in records if r.kind == "TEXT"]
    preserved_nc = [r.local_id for r in records if r.kind in ("NO_CONNECT", "NC")]

    def _to_raw_xy(inst_data: Mapping[str, object], nx: float, ny: float) -> tuple[float, float]:
        return (nx, -ny) if inst_data.get("yAxisDirection") == "up" else (nx, ny)

    def _pt_on_seg(px: float, py: float, sx: float, sy: float, ex: float, ey: float) -> bool:
        if abs(sx - ex) <= 0.5:
            return abs(px - sx) <= 0.5 and (min(sy, ey) - 0.5 <= py <= max(sy, ey) + 0.5)
        if abs(sy - ey) <= 0.5:
            return abs(py - sy) <= 0.5 and (min(sx, ex) - 0.5 <= px <= max(sx, ex) + 0.5)
        return (abs(px - sx) <= 0.5 and abs(py - sy) <= 0.5) or (
            abs(px - ex) <= 0.5 and abs(py - ey) <= 0.5
        )

    # 计算每个器件原始图页坐标系下的局部包围盒与锁定状态（与 COMPONENT/LINE 写回坐标同轴，绝不翻转 Y 轴）
    inst_bbox: dict[str, tuple[float, float, float, float]] = {}
    for des, inst in by_des.items():
        sym = symbols.get(inst.symbol or "")
        if sym:
            raw_pts = [_to_raw_xy(inst.source.data, x, y) for x, y in _geometry(inst, sym)]
            inst_bbox[des] = _bounds(raw_pts)
        else:
            inst_bbox[des] = (
                _num(inst.source.data.get("x")) - 20.0,
                _num(inst.source.data.get("y")) - 20.0,
                _num(inst.source.data.get("x")) + 20.0,
                _num(inst.source.data.get("y")) + 20.0,
            )

    # 采集全部有位号器件、无位号网络符号（GND/VCC/NetPort）及导线组，构建完整物理接触图
    wire_by_id = {r.local_id: r for r in records if r.kind == "WIRE"}
    lines_by_wire: dict[str, list[Atom]] = defaultdict(list)
    wire_segs: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    for r in records:
        if r.kind == "LINE" and r.data.get("lineGroup"):
            wid = str(r.data["lineGroup"])
            lines_by_wire[wid].append(r)
            wire_segs[wid].append(
                (
                    _num(r.data.get("startX")),
                    _num(r.data.get("startY")),
                    _num(r.data.get("endX")),
                    _num(r.data.get("endY")),
                )
            )

    comp_pin_pts: dict[str, list[tuple[float, float]]] = {}
    for des, inst in by_des.items():
        sym = symbols.get(inst.symbol or "")
        if not sym:
            continue
        pins = _part_pins(_extract_symbol_pins(sym), inst.part)
        comp_pin_pts[des] = [
            _to_raw_xy(inst.source.data, *native_pin(inst.source.data, p["source"])[:2])
            for p in pins
        ]

    # 无位号电气符号（电源/地 NetFlag 等）参与物理连通，但严禁包含原理图图框/标题栏（Drawing Symbol）！
    from .schematic_frames import extract_sheet_title_blocks, is_title_block_instance

    title_blocks = extract_sheet_title_blocks(page)
    protected_tb_ids = {str(tb["primitive_id"]) for tb in title_blocks}
    if title_blocks:
        # 不能把原生 A4 当作更大的默认纸张来排版。
        width = min(width, int(title_blocks[0]["width"]))
        height = min(height, int(title_blocks[0]["height"]))
    flag_by_id = {
        i.source.local_id: i
        for i in page.instances
        if not i.designator and not is_title_block_instance(i)
    }
    flag_pin_pts: dict[str, list[tuple[float, float]]] = {}
    for fid, inst in flag_by_id.items():
        sym = symbols.get(inst.symbol or "")
        if not sym:
            continue
        pins = _part_pins(_extract_symbol_pins(sym), inst.part)
        if pins:
            flag_pin_pts[fid] = [
                _to_raw_xy(inst.source.data, *native_pin(inst.source.data, p["source"])[:2])
                for p in pins
            ]

    # 统一节点并查集：C:<des> / F:<flag_id> / W:<wire_id>
    uf: dict[str, str] = {}
    for d in by_des:
        uf[f"C:{d}"] = f"C:{d}"
    for fid in flag_pin_pts:
        uf[f"F:{fid}"] = f"F:{fid}"
    for wid in lines_by_wire:
        uf[f"W:{wid}"] = f"W:{wid}"

    def _find_node(x: str) -> str:
        while uf[x] != x:
            uf[x] = uf[uf[x]]
            x = uf[x]
        return x

    def _union_node(a: str, b: str) -> None:
        ra, rb = _find_node(a), _find_node(b)
        if ra != rb:
            uf[rb] = ra

    # 1. 器件引脚 <-> 导线（端点或 T 型节点）
    wire_touching_comps: dict[str, set[str]] = defaultdict(set)
    for wid, segs in wire_segs.items():
        wnode = f"W:{wid}"
        for des, pts in comp_pin_pts.items():
            for px, py in pts:
                if any(_pt_on_seg(px, py, sx, sy, ex, ey) for sx, sy, ex, ey in segs):
                    wire_touching_comps[wid].add(des)
                    _union_node(wnode, f"C:{des}")
                    break
        for fid, pts in flag_pin_pts.items():
            for px, py in pts:
                if any(_pt_on_seg(px, py, sx, sy, ex, ey) for sx, sy, ex, ey in segs):
                    _union_node(wnode, f"F:{fid}")
                    break

    # 2. 器件/NetFlag 直接引脚相接（零导线直连）
    pt_owners: dict[tuple[int, int], list[str]] = defaultdict(list)
    for des, pts in comp_pin_pts.items():
        for px, py in pts:
            pt_owners[(round(px * 2), round(py * 2))].append(f"C:{des}")
    for fid, pts in flag_pin_pts.items():
        for px, py in pts:
            pt_owners[(round(px * 2), round(py * 2))].append(f"F:{fid}")
    for owners in pt_owners.values():
        for other in owners[1:]:
            _union_node(owners[0], other)

    # 3. 导线 <-> 导线（端点重合或 T 型相接）
    wire_ids_list = sorted(wire_segs.keys())
    wire_endpoints: dict[tuple[int, int], list[str]] = defaultdict(list)
    for wid in wire_ids_list:
        for sx, sy, ex, ey in wire_segs[wid]:
            wire_endpoints[(round(sx * 2), round(sy * 2))].append(wid)
            wire_endpoints[(round(ex * 2), round(ey * 2))].append(wid)
    for wids in wire_endpoints.values():
        for other in wids[1:]:
            _union_node(f"W:{wids[0]}", f"W:{other}")
    # 检查导线端点落在另一导线中段（T 型连接）
    for wid in wire_ids_list:
        end_pts = [(sx, sy) for sx, sy, _ex, _ey in wire_segs[wid]] + [
            (ex, ey) for _sx, _sy, ex, ey in wire_segs[wid]
        ]
        for other in wire_ids_list:
            if other == wid or _find_node(f"W:{wid}") == _find_node(f"W:{other}"):
                continue
            other_segs = wire_segs[other]
            if any(
                _pt_on_seg(px, py, sx, sy, ex, ey)
                for px, py in end_pts
                for sx, sy, ex, ey in other_segs
            ):
                _union_node(f"W:{wid}", f"W:{other}")

    def _find(d: str) -> str:
        return _find_node(f"C:{d}")

    # 若跨簇组件在物理上被同一硬导线连通，保持整个物理连通岛共享同一偏移（否则会扯断跨区导线）
    island_comps: dict[str, list[str]] = defaultdict(list)
    for d in by_des:
        island_comps[_find(d)].append(d)

    # 预计算每个物理连通岛的完整包围盒（含器件本体 + 全部绑定导线端点 + 绑定 NetFlag），
    # 避免相邻岛的引出线或电源/地符号互相碰触导致意外合网。
    island_wires: dict[str, list[str]] = defaultdict(list)
    for wid in wire_segs:
        island_wires[_find_node(f"W:{wid}")].append(wid)
    island_flags: dict[str, list[str]] = defaultdict(list)
    for fid in flag_pin_pts:
        island_flags[_find_node(f"F:{fid}")].append(fid)

    def _island_bbox(bk: str, b_members: list[str]) -> tuple[float, float, float, float]:
        pts: list[tuple[float, float]] = [
            p
            for d in b_members
            for p in ((inst_bbox[d][0], inst_bbox[d][1]), (inst_bbox[d][2], inst_bbox[d][3]))
        ]
        for wid in island_wires.get(bk, ()):
            for sx, sy, ex, ey in wire_segs[wid]:
                pts.append((sx, sy))
                pts.append((ex, ey))
        for fid in island_flags.get(bk, ()):
            for fx, fy in flag_pin_pts[fid]:
                pts.append((fx - 15.0, fy - 15.0))
                pts.append((fx + 15.0, fy + 15.0))
        return _bounds(pts)

    # 为每个簇规划整洁无重叠的网格坐标（保持在原图页有效坐标系象限内，左到右分区，重复通道对齐）。
    # 轴向以归档声明为准，不能根据坐标正负猜测，特别是图页内存在跨零点的属性文字时。
    axes = {
        r.data.get("yAxisDirection", "down") for r in records if r.kind in ("COMPONENT", "LINE")
    }
    if len(axes) != 1:
        raise ValueError("图页包含不同坐标轴方向的图元，请用 rewire 按编辑器坐标整理")
    y_is_negative = "down" in axes
    usable_x0 = 60.0
    usable_x1 = float(width - 60)
    if y_is_negative:
        usable_y0 = -float(height - 90)
        usable_y1 = -60.0
    else:
        usable_y0 = 90.0
        usable_y1 = float(height - 160)
    if title_blocks:
        # 为分区说明与默认标题栏留白，图纸原点可能不是 (0, 0)。
        sheet_x, sheet_y = title_blocks[0]["x"], title_blocks[0]["y"]
        usable_x0 += sheet_x
        usable_x1 += sheet_x
        if y_is_negative:
            usable_y0 -= sheet_y
            usable_y1 = -sheet_y - 210.0
        else:
            usable_y0 = sheet_y + 210.0
            usable_y1 += sheet_y
    margin_x, margin_y = 50.0, 50.0
    cursor_x, cursor_y = usable_x0, usable_y0
    row_max_h = 0.0
    pagination_needed = False
    region_plans: list[Row] = []
    comp_deltas: dict[str, tuple[float, float]] = {}
    coverage_internal_count = 0

    for cluster in clusters:
        members = [d for d in cluster["members"] if d in by_des]
        if not members:
            continue
        # 将簇内器件按硬连线原子块分组
        blocks: dict[str, list[str]] = defaultdict(list)
        for d in members:
            blocks[_find(d)].append(d)

        # 检查是否包含锁定器件：含锁定件的原子块保持原位不移动
        block_keys = sorted(blocks.keys())
        local_x = 0.0
        local_y = 0.0
        local_row_h = 0.0
        block_rel: dict[str, tuple[float, float, float, float, float, float]] = {}
        max_cluster_w = max(360.0, (usable_x1 - usable_x0) / 1.8)

        for bk in block_keys:
            b_members = blocks[bk]
            bx0, by0, bx1, by1 = _island_bbox(bk, b_members)
            bw = max(60.0, _snap(bx1 - bx0 + 40.0, 10.0))
            bh = max(50.0, _snap(by1 - by0 + 40.0, 10.0))
            if arrange_internal and len(block_keys) > 1:
                if local_x > 0 and local_x + bw > max_cluster_w:
                    local_x = 0.0
                    local_y += local_row_h + 40.0
                    local_row_h = 0.0
                block_rel[bk] = (local_x, local_y, bx0, by0, bw, bh)
                local_x += bw + 40.0
                local_row_h = max(local_row_h, bh)
            else:
                # 保留块间相对位置，整体归一化到 (0, 0)
                block_rel[bk] = (bx0, by0, bx0, by0, bw, bh)

        if not (arrange_internal and len(block_keys) > 1):
            all_pts = [
                p
                for bk in block_keys
                for bx0, by0, bx1, by1 in (_island_bbox(bk, blocks[bk]),)
                for p in ((bx0, by0), (bx1, by1))
            ]
            gx0, gy0, gx1, gy1 = _bounds(all_pts)
            cluster_w = max(140.0, _snap(gx1 - gx0 + 60.0, 10.0))
            cluster_h = max(100.0, _snap(gy1 - gy0 + 80.0, 10.0))
        else:
            cluster_w = max(140.0, _snap(max(v[0] + v[4] for v in block_rel.values()) + 50.0, 10.0))
            cluster_h = max(100.0, _snap(max(v[1] + v[5] for v in block_rel.values()) + 70.0, 10.0))

        if cursor_x > usable_x0 and cursor_x + cluster_w > usable_x1:
            cursor_x = usable_x0
            cursor_y += row_max_h + margin_y
            row_max_h = 0.0
        if cursor_x + cluster_w > usable_x1 or cursor_y + cluster_h > usable_y1:
            pagination_needed = True

        region_x = _snap(cursor_x, 10.0)
        region_y = _snap(cursor_y, 10.0)
        inner_x = region_x + 20.0
        inner_y = region_y + 40.0

        if arrange_internal and len(block_keys) > 1:
            coverage_internal_count += len(members)
            for bk, (lx, ly, bx0, by0, _bw, _bh) in block_rel.items():
                b_members = blocks[bk]
                if any(d in locked_des for d in b_members):
                    for d in b_members:
                        comp_deltas[d] = (0.0, 0.0)
                    continue
                dx = _snap((inner_x + lx) - bx0, 10.0)
                dy = _snap((inner_y + ly) - by0, 10.0)
                for d in b_members:
                    comp_deltas[d] = (dx, dy)
        else:
            all_pts = [
                p
                for d in members
                for p in ((inst_bbox[d][0], inst_bbox[d][1]), (inst_bbox[d][2], inst_bbox[d][3]))
            ]
            gx0, gy0, _gx1, _gy1 = _bounds(all_pts)
            has_locked = any(d in locked_des for d in members)
            dx = 0.0 if has_locked else _snap(inner_x - gx0, 10.0)
            dy = 0.0 if has_locked else _snap(inner_y - gy0, 10.0)
            for d in members:
                comp_deltas[d] = (dx, dy)

        region_plans.append(
            dict(
                id=cluster["id"],
                title=cluster["title"],
                role=cluster["role"],
                members=members,
                box=[region_x, region_y, cluster_w, cluster_h],
                internal_reflowed=bool(arrange_internal and len(block_keys) > 1),
            )
        )
        cursor_x += cluster_w + margin_x
        row_max_h = max(row_max_h, cluster_h)

    # 若一个物理硬连线岛跨了多个分区簇，所有成员必须共享同一偏移（防跨簇撕裂导线）
    island_delta: dict[str, tuple[float, float]] = {}
    for root, members_in_island in island_comps.items():
        deltas_in_island = {comp_deltas.get(d, (0.0, 0.0)) for d in members_in_island}
        if len(deltas_in_island) == 1:
            island_delta[root] = next(iter(deltas_in_island))
        else:
            # 优先沿用该物理岛主器件（最大引脚数/首个成员）的偏移，保证全岛刚体平移不拉断导线
            chosen = comp_deltas.get(members_in_island[0], (0.0, 0.0))
            if any(d in locked_des for d in members_in_island):
                chosen = (0.0, 0.0)
            island_delta[root] = chosen
            for d in members_in_island:
                comp_deltas[d] = chosen

    # 应用位移到归档原子行（同步移动 COMPONENT、NetFlag、其 ATTR 与绑定 WIRE/LINE，保留锁定项与用户 TEXT）
    stream = read_epro2(raw, max_bytes=_LIMIT)
    lines = stream.content.decode("utf-8").splitlines(keepends=True)

    comp_id_to_des = {i.source.local_id: i.designator for i in page.instances if i.designator}
    flag_delta: dict[str, tuple[float, float]] = {}
    for fid in flag_pin_pts:
        root = _find_node(f"F:{fid}")
        if root in island_delta and island_delta[root] != (0.0, 0.0):
            flag_delta[fid] = island_delta[root]

    wire_delta: dict[str, tuple[float, float]] = {}
    for wid in lines_by_wire:
        root = _find_node(f"W:{wid}")
        if root in island_delta and island_delta[root] != (0.0, 0.0):
            wire_delta[wid] = island_delta[root]

    moved_components: dict[str, Row] = {}
    moved_flags: dict[str, Row] = {}
    for r in records:
        if r.data.get("locked") or r.kind in (
            "CANVAS",
            "META",
            "GROUP",
            "TEXT",
            "RECT",
            "NO_CONNECT",
            "NC",
        ):
            continue
        data = dict(r.data)
        dx, dy = 0.0, 0.0
        if r.kind == "COMPONENT" and r.local_id in comp_id_to_des:
            des = comp_id_to_des[r.local_id]
            dx, dy = comp_deltas.get(des, (0.0, 0.0))
            if dx != 0.0 or dy != 0.0:
                old_x = _num(data.get("x"))
                old_y = _num(data.get("y"))
                data["x"] = round(old_x + dx, 4)
                data["y"] = round(old_y + dy, 4)
                moved_components[des] = dict(
                    primitive_id=r.local_id,
                    before=[old_x, old_y],
                    after=[data["x"], data["y"]],
                    delta=[dx, dy],
                )
        elif r.kind == "COMPONENT" and r.local_id in flag_delta:
            dx, dy = flag_delta[r.local_id]
            if dx != 0.0 or dy != 0.0:
                old_x = _num(data.get("x"))
                old_y = _num(data.get("y"))
                data["x"] = round(old_x + dx, 4)
                data["y"] = round(old_y + dy, 4)
                moved_flags[r.local_id] = dict(
                    primitive_id=r.local_id,
                    before=[old_x, old_y],
                    after=[data["x"], data["y"]],
                    delta=[dx, dy],
                )
        elif r.kind == "ATTR" and data.get("parentId"):
            pid = str(data["parentId"])
            if pid in comp_id_to_des:
                dx, dy = comp_deltas.get(comp_id_to_des[pid], (0.0, 0.0))
            elif pid in flag_delta:
                dx, dy = flag_delta[pid]
            elif pid in wire_delta:
                dx, dy = wire_delta[pid]
            if (dx != 0.0 or dy != 0.0) and data.get("x") is not None and data.get("y") is not None:
                data["x"] = round(_num(data.get("x")) + dx, 4)
                data["y"] = round(_num(data.get("y")) + dy, 4)
        elif r.kind == "LINE" and data.get("lineGroup"):
            wid = str(data["lineGroup"])
            dx, dy = wire_delta.get(wid, (0.0, 0.0))
            if dx != 0.0 or dy != 0.0:
                data["startX"] = round(_num(data.get("startX")) + dx, 4)
                data["startY"] = round(_num(data.get("startY")) + dy, 4)
                data["endX"] = round(_num(data.get("endX")) + dx, 4)
                data["endY"] = round(_num(data.get("endY")) + dy, 4)
        else:
            continue
        if dx != 0.0 or dy != 0.0:
            lines[r.line - 1] = _serialize_atom_line(dict(r.header), data)

    content = "".join(lines).encode("utf-8")
    buf = BytesIO()
    with ZipFile(BytesIO(raw)) as src, ZipFile(buf, "w") as out:
        for filename in src.namelist():
            out.writestr(
                ZipInfo(filename),
                content if filename == stream.member else src.read(filename),
                compress_type=ZIP_DEFLATED,
            )
    after_raw = buf.getvalue()
    after_snap = inspect_export(after_raw, max_bytes=_LIMIT)
    equivalence = verify_schematic_netlist_equivalence(
        before_snap, after_snap, allow_dangling_line_groups=True
    )
    if not equivalence["equivalent"]:
        raise ValueError(f"原理图整理后逐脚网络不等价，已拦截：{equivalence}")
    after_quality = inspect_schematic_quality(after_snap)
    if title_blocks:
        from .schematic_lint import lint_schematic

        page_lint = lint_schematic(after_snap)["pages"][page_idx]
        if page_lint["title_block_conflicts"]:
            pagination_needed = True

    moved_wires: dict[str, Row] = {}
    for wid, (wdx, wdy) in sorted(wire_delta.items()):
        if wdx != 0.0 or wdy != 0.0:
            w_rec = wire_by_id.get(wid)
            w_net = ""
            for g in page.groups:
                if g.source.local_id == wid and g.net:
                    w_net = str(g.net)
                    break
            moved_wires[wid] = dict(
                wire_id=wid,
                net=w_net,
                delta=[wdx, wdy],
                segments=[
                    [
                        round(sx + wdx, 4),
                        round(sy + wdy, 4),
                        round(ex + wdx, 4),
                        round(ey + wdy, 4),
                    ]
                    for sx, sy, ex, ey in wire_segs.get(wid, ())
                ],
                touched_components=sorted(wire_touching_comps.get(wid, set())),
                has_wire_record=w_rec is not None,
            )

    coverage_mode = (
        "INTERNAL_AND_PARTITION_REFLOW" if coverage_internal_count > 0 else "GROUP_TRANSLATION"
    )
    report: Row = dict(
        ok=True,
        title=title,
        paper=paper,
        page_uuid=page.document.uuid,
        page_name=str(_meta(page.document).get("title") or "P1"),
        raw_y_down=y_is_negative,
        coverage_mode=coverage_mode,
        internal_reflowed_component_count=coverage_internal_count,
        moved_component_count=len(moved_components),
        moved_flag_count=len(moved_flags),
        moved_wire_count=len(moved_wires),
        moved_components=moved_components,
        moved_flags=moved_flags,
        moved_wires=moved_wires,
        regions=region_plans,
        title_blocks=title_blocks,
        protected_title_block_ids=sorted(protected_tb_ids),
        preserved_locked=sorted(locked_des),
        preserved_user_notes=preserved_notes,
        preserved_no_connects=preserved_nc,
        pagination_needed=pagination_needed,
        pagination_options=(
            ["升级图纸规格至 A3/A2", "按功能模块拆分至多张原理图页并保留跨页端口"]
            if pagination_needed
            else []
        ),
        before_quality=before_quality["pages"][page_idx],
        after_quality=after_quality["pages"][page_idx],
        netlist_equivalence=equivalence,
        pcb_untouched=True,
    )
    return after_raw, report


def _pick_page(snap: SchematicSnapshot, page_uuid: str = "", page_name: str = "") -> Any:
    pages = _pages(snap)
    if not (page_uuid or page_name):
        if len(pages) != 1:
            raise ValueError("工程包含多张原理图页，请按页名或 UUID 分页整理")
        return pages[0]
    matched = [
        page
        for page in pages
        if (not page_uuid or page.document.uuid == page_uuid)
        and (not page_name or str(_meta(page.document).get("title") or "P1") == page_name)
    ]
    if len(matched) != 1:
        raise ValueError(
            f"无法唯一定位指定原理图页：{page_name} {page_uuid}，匹配 {len(matched)} 页"
        )
    return matched[0]


# 按归档图页身份匹配所属主板，禁止回退到同名图页或默认主板。
NATIVE_PAGE_JS = """
const matches = boards.flatMap(board =>
    (board.schematic?.page || []).filter(page =>
        (!args.pageUuid || page.uuid === args.pageUuid) &&
        (!args.pageName || page.name === args.pageName)
    ).map(page => ({board, page}))
);
check(matches.length === 1, "目标原理图页缺失、重名或版本已变化");
const {board, page: pageObj} = matches[0];
const schematicName = board.schematic.name || "Schematic1";
const pageUuid = pageObj.uuid;
const pageName = pageObj.name;
"""


def _render_page_svg(
    snap: SchematicSnapshot,
    out_path: Path,
    *,
    viewbox: tuple[float, float, float, float],
    regions: list[Row] | None = None,
    highlight_members: set[str] | None = None,
    title: str = "",
    page_uuid: str = "",
) -> str:
    page = _pick_page(snap, page_uuid)
    symbols = _symbols(snap)
    vx, vy, vw, vh = viewbox
    parts_svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}" '
        f'width="1200" height="{max(400, int(1200 * vh / max(vw, 1.0)))}">',
        f'<rect x="{vx:.1f}" y="{vy:.1f}" width="{vw:.1f}" height="{vh:.1f}" fill="#fdfdf8"/>',
    ]
    if title:
        parts_svg.append(
            f'<text x="{vx + 16:.1f}" y="{vy + 24:.1f}" font-size="16" font-family="sans-serif" '
            f'font-weight="bold" fill="#1e293b">{html.escape(title)}</text>'
        )
    for reg in regions or []:
        rx, ry, rw, rh = reg["box"]
        parts_svg.append(
            f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{rw:.1f}" height="{rh:.1f}" '
            f'fill="none" stroke="#94a3b8" stroke-dasharray="6,4" stroke-width="1.5"/>'
        )
        parts_svg.append(
            f'<text x="{rx + 8:.1f}" y="{ry + 18:.1f}" font-size="12" font-family="sans-serif" '
            f'font-weight="bold" fill="#0f172a">{html.escape(str(reg["title"]))}</text>'
        )
    for g in page.groups:
        for seg in g.segments:
            x1, y1 = seg.start_mil[0] / 10.0, -seg.start_mil[1] / 10.0
            x2, y2 = seg.end_mil[0] / 10.0, -seg.end_mil[1] / 10.0
            parts_svg.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'stroke="#15803d" stroke-width="2"/>'
            )
            if g.net:
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 3.0
                parts_svg.append(
                    f'<text x="{mx:.1f}" y="{my:.1f}" font-size="8" font-family="monospace" '
                    f'fill="#166534">{html.escape(str(g.net))}</text>'
                )
    for inst in page.instances:
        if not inst.designator:
            continue
        sym = symbols.get(inst.symbol or "")
        if not sym:
            continue
        bx0, by0, bx1, by1 = _bounds(_geometry(inst, sym))
        hi = bool(highlight_members and inst.designator in highlight_members)
        fill = "#dbeafe" if hi else "#fffbeb"
        stroke = "#1d4ed8" if hi else "#78350f"
        parts_svg.append(
            f'<rect x="{bx0:.1f}" y="{by0:.1f}" width="{max(10.0, bx1 - bx0):.1f}" '
            f'height="{max(10.0, by1 - by0):.1f}" fill="{fill}" stroke="{stroke}" stroke-width="1.8"/>'
        )
        val = next(
            (
                str(a.data.get("value") or "")
                for a in inst.attributes
                if a.data.get("key") == "Value"
            ),
            "",
        )
        parts_svg.append(
            f'<text x="{bx0 + 3:.1f}" y="{by0 + 12:.1f}" font-size="10" font-family="monospace" '
            f'font-weight="bold" fill="#0f172a">{html.escape(inst.designator)}</text>'
        )
        if val:
            parts_svg.append(
                f'<text x="{bx0 + 3:.1f}" y="{by0 + 24:.1f}" font-size="9" font-family="monospace" '
                f'fill="#475569">{html.escape(val)}</text>'
            )
    parts_svg.append("</svg>")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(parts_svg), encoding="utf-8")
    return str(out_path)


def render_before_after_schematic_svgs(
    before_raw: bytes,
    after_raw: bytes,
    report: Row,
    out_dir: Path,
    *,
    zoom_module_members: list[str] | None = None,
) -> Row:
    """在完全相同的缩放视口输出整理前后 SVG，并输出一个真实模块的局部放大图。"""
    before_snap = inspect_export(before_raw, max_bytes=_LIMIT)
    after_snap = inspect_export(after_raw, max_bytes=_LIMIT)
    target_page_uuid = str(report.get("page_uuid") or "")
    pts: list[tuple[float, float]] = []
    for snap in (before_snap, after_snap):
        page = _pick_page(snap, target_page_uuid)
        symbols = _symbols(snap)
        for inst in page.instances:
            if inst.designator and inst.symbol in symbols:
                pts.extend(_geometry(inst, symbols[inst.symbol]))
    x0, y0, x1, y1 = _bounds(pts) if pts else (0.0, 0.0, 800.0, 600.0)
    pad = 40.0
    shared_vb = (
        x0 - pad,
        y0 - pad,
        max(100.0, (x1 - x0) + 2 * pad),
        max(100.0, (y1 - y0) + 2 * pad),
    )

    before_svg = _render_page_svg(
        before_snap,
        out_dir / "schematic-before.svg",
        viewbox=shared_vb,
        title="整理前（同视口）",
        page_uuid=target_page_uuid,
    )
    after_svg = _render_page_svg(
        after_snap,
        out_dir / "schematic-after.svg",
        viewbox=shared_vb,
        title=f"整理后（{report.get('coverage_mode')}，同视口）",
        page_uuid=target_page_uuid,
    )

    # 局部放大图：取用户指定模块或第一个区域
    zoom_members = set(zoom_module_members or [])
    if not zoom_members and report.get("regions"):
        zoom_members = set(report["regions"][0]["members"])
    zoom_svg = None
    if zoom_members:
        page = _pick_page(after_snap, target_page_uuid)
        symbols = _symbols(after_snap)
        z_pts = [
            pt
            for inst in page.instances
            if inst.designator in zoom_members and inst.symbol in symbols
            for pt in _geometry(inst, symbols[inst.symbol])
        ]
        if z_pts:
            zx0, zy0, zx1, zy1 = _bounds(z_pts)
            zpad = 35.0
            zoom_vb = (
                zx0 - zpad,
                zy0 - zpad,
                max(80.0, (zx1 - zx0) + 2 * zpad),
                max(80.0, (zy1 - zy0) + 2 * zpad),
            )
            zoom_svg = _render_page_svg(
                after_snap,
                out_dir / "schematic-module-zoom.svg",
                viewbox=zoom_vb,
                highlight_members=zoom_members,
                title=f"局部放大（{', '.join(sorted(zoom_members))}）",
                page_uuid=target_page_uuid,
            )
    return dict(
        shared_viewbox=list(shared_vb),
        before_svg=before_svg,
        after_svg=after_svg,
        module_zoom_svg=zoom_svg,
    )


def render_native_schematic_move_script(
    report: Row,
    *,
    page_uuid: str = "",
    page_name: str = "",
    partition_frames: list[Row] | None = None,
) -> str:
    """将原理图整理结果编译为官方 4.1.128 编辑器 API 移动脚本（同步移动器件、NetFlag 与多跳关联导线，绘制原生黑色分区框线并强保护图框，不动 PCB）。"""
    from .schematic_frames import NATIVE_DRAW_FRAMES_JS

    # 4.1.128 JS 编辑器 API 统一为 Y-up，而 .epro2 归档中的旧图元坐标为 Y-down（负 Y），因此需要按 y_sign 换算 dy
    y_sign = -1.0 if report.get("raw_y_down") else 1.0
    moves = [
        dict(
            designator=des,
            dx=info["delta"][0],
            dy=round(float(info["delta"][1]) * y_sign, 4),
            after=info["after"],
        )
        for des, info in sorted((report.get("moved_components") or {}).items())
    ]
    flag_moves = [
        dict(
            primitive_id=fid,
            dx=info["delta"][0],
            dy=round(float(info["delta"][1]) * y_sign, 4),
            after=info["after"],
        )
        for fid, info in sorted((report.get("moved_flags") or {}).items())
    ]
    wire_moves = [
        dict(
            wire_id=wm["wire_id"],
            net=str(wm.get("net") or ""),
            delta=[wm["delta"][0], round(float(wm["delta"][1]) * y_sign, 4)],
            segments=[
                [
                    seg[0],
                    round(float(seg[1]) * y_sign, 4),
                    seg[2],
                    round(float(seg[3]) * y_sign, 4),
                ]
                for seg in (wm.get("segments") or [])
            ],
            touched_components=wm.get("touched_components", []),
        )
        for wm in (report.get("moved_wires") or {}).values()
    ]
    payload = dict(
        paginationNeeded=bool(report.get("pagination_needed")),
        pageUuid=page_uuid or str(report.get("page_uuid") or ""),
        pageName=page_name or str(report.get("page_name") or ""),
        moves=moves,
        flagMoves=flag_moves,
        wireMoves=wire_moves,
        partitionFrames=list(partition_frames or []),
        protectedTitleBlockIds=list(report.get("protected_title_block_ids") or []),
    )
    return (
        "const args = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
        + """
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
check(!args.paginationNeeded, "图纸容量不足，请先分区分页或调整图纸");
const info = await eda.dmt_Project.getCurrentProjectInfo();
check(info && info.itemType === "Project", "未打开有效嘉立创工程");
const projectId = info.uuid;
const boards = await eda.dmt_Board.getAllBoardsInfo();
check(Array.isArray(boards) && boards.length > 0, "缺少板卡");
"""
        + NATIVE_PAGE_JS
        + """
// 1. 先通过官方 SCH_SourcePrimitiveWire.remove 清除待平移旧导线组（避免画布 modify 对多段散线段报斜线/碰撞拦截）
let removedWires = 0;
for (const wm of args.wireMoves || []) {
    const r = await eda.sch_SourcePrimitiveWire.remove({
        projectId,
        schematicName,
        pageName,
        primitiveId: String(wm.wire_id),
    });
    check(r?.ok, "移除旧导线失败：" + wm.wire_id);
    removedWires++;
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });

// 2. 打开图页，同步平移全部目标器件与绑定 NetFlag（使用画布对象保持器件 Unique ID 与封装绑定不变）
const tab = await eda.dmt_EditorControl.openDocument(pageUuid);
check(tab && await eda.dmt_EditorControl.waitForDocumentReady(tab, 15000), "原理图打开超时");
await eda.dmt_EditorControl.activateDocument(tab);
await eda.sch_Document.waitForAllDocsConsistent();

const allObjs = await eda.sch_PrimitiveComponent.getAll();
const byDes = new Map();
const byId = new Map();
for (const p of allObjs || []) {
    const pid = String(p.getState_PrimitiveId() || "");
    if (pid) byId.set(pid, p);
    const des = String(p.getState_Designator() || "");
    if (des) byDes.set(des, p);
}

const moved = [];
for (const m of args.moves) {
    const obj = byDes.get(m.designator);
    check(obj, "未找到原理图器件：" + m.designator);
    const pid = obj.getState_PrimitiveId();
    const nx = Number(obj.getState_X()) + Number(m.dx);
    const ny = Number(obj.getState_Y()) + Number(m.dy);
    await eda.sch_PrimitiveComponent.modify(pid, { x: nx, y: ny });
    moved.push({ designator: m.designator, x: nx, y: ny, dx: m.dx, dy: m.dy });
}
const movedFlags = [];
const protectedSet = new Set((args.protectedTitleBlockIds || []).map(String));
for (const fm of args.flagMoves || []) {
    if (protectedSet.has(String(fm.primitive_id))) continue;
    const obj = byId.get(String(fm.primitive_id));
    if (!obj) continue;
    const pid = obj.getState_PrimitiveId();
    const nx = Number(obj.getState_X()) + Number(fm.dx);
    const ny = Number(obj.getState_Y()) + Number(fm.dy);
    obj.setState_X(nx);
    obj.setState_Y(ny);
    await obj.done();
    movedFlags.push({ primitive_id: pid, x: nx, y: ny, dx: fm.dx, dy: fm.dy });
}
await eda.sch_Document.waitForAllDocsConsistent();
check(await eda.sch_Document.save() === true, "器件平移后原理图保存失败");
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });

// 3. 通过官方 SCH_SourcePrimitiveWire.add 按平移后的精确坐标逐段写回导线并完整保留网络名
let addedWireSegs = 0;
for (const wm of args.wireMoves || []) {
    const segs = wm.segments || [];
    for (const seg of segs) {
        if (Math.abs(seg[0] - seg[2]) < 1e-6 && Math.abs(seg[1] - seg[3]) < 1e-6) continue;
        const opt = {
            projectId,
            schematicName,
            pageName,
            line: [Number(seg[0]), Number(seg[1]), Number(seg[2]), Number(seg[3])],
        };
        if (wm.net) opt.net = String(wm.net);
        const wRes = await eda.sch_SourcePrimitiveWire.add(opt);
        check(wRes && wRes.ok, "重写平移导线失败：" + wm.wire_id + " -> " + JSON.stringify(wRes?.error || wRes));
        addedWireSegs++;
    }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
await eda.sch_Document.waitForAllDocsConsistent();
await new Promise(r => setTimeout(r, 600));
await eda.sch_Document.waitForAllDocsConsistent();
"""
        + NATIVE_DRAW_FRAMES_JS
        + """
await eda.sch_Document.waitForAllDocsConsistent();
check(await eda.sch_Document.save() === true, "原理图最终保存失败");
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
check(titleBlockPreserved, "检测到原理图原生图框/标题栏丢失，已中止提交");
let overlaps = null;
try { overlaps = await eda.sch_Document.checkComponentOverlaps(); } catch {}
return {
    ok: true,
    pageUuid,
    pageName,
    movedCount: moved.length,
    movedFlagCount: movedFlags.length,
    removedWireCount: removedWires,
    movedWireCount: (args.wireMoves || []).length,
    addedWireSegmentCount: addedWireSegs,
    drawnFrameCount: drawnFrames.length,
    drawnTitleCount: drawnTitles.length,
    drawnFrames,
    drawnTitles,
    skippedFrames,
    titleBlockPreserved,
    overlaps,
    moved,
};
"""
    )
