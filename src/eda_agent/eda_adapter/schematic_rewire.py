"""大模型自主原理图拆线重构原语（Rewire / Recompose）。

定位：把“怎么摆器件、怎么分区对齐、哪些连线改用清爽局部网标/NetFlag、哪些保留直连正交线”
的审美与架构决策完全交给大模型；底层工具负责最繁琐且易出错的机械工作：
1. 完整记忆受影响器件及波及邻居的每一个物理引脚原有电气网络（含命名网与匿名网）；
2. 仅拆除触碰目标器件的旧乱线与孤立旧 NetFlag，不误伤页内无关器件；
3. 按大模型指定的 (x, y, rotation) 精准移动/旋转器件（保留 Unique ID 与 PCB 封装绑定）；
4. 调用官方 4.1.128 `SCH_SourcePin.getGeometry` 获取移动后每个引脚的精确坐标与引出边，
   自动向外拉出零碰撞正交短线、标注准确网络名、并对电源/地挂规范朝向的原生 NetFlag；
5. 自动执行 `checkComponentOverlaps()` 零重叠复查，并配合独立重开验证全板逐脚电气等价。
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cbb_archive import _extract_symbol_pins, _part_pins
from .cbb_sch_layout import (
    _circuit,
    _meta,
    _pages,
    _symbols,
    verify_schematic_netlist_equivalence,
)
from .pin_geometry import native_pin
from .schematic import SchematicSnapshot
from .schematic_frames import (
    NATIVE_DRAW_FRAMES_JS,
    extract_sheet_title_blocks,
    is_title_block_instance,
    partition_primitive_ids,
    verify_title_blocks_preserved,
)
from .schematic_frames import partition_frames as existing_partitions
from .schematic_organizer import NATIVE_PAGE_JS, _load_snapshot, _num, _pick_page
from .schematic_router import (
    NATIVE_SCH_ORTHO_ROUTER_JS,
    classify_page_nets,
    is_ground_net,
    is_power_net,
)

Row = dict[str, Any]


def _editor_pin(data: Mapping[str, object], pin: Mapping[str, object]) -> tuple[float, float, str]:
    """归档推算的图页 Y、引出角均以向下为正，转为编辑器的 Y 向上坐标。"""
    x, y, angle = native_pin(data, pin)
    return x, -y, ("right", "bottom", "left", "top")[int(angle // 90)]


def _pt_on_seg(px: float, py: float, sx: float, sy: float, ex: float, ey: float) -> bool:
    # 端点、T 接和斜线均按实际坐标判断。相隔半格的邻网不算相接。
    if not (min(sx, ex) <= px <= max(sx, ex) and min(sy, ey) <= py <= max(sy, ey)):
        return False
    return abs((px - sx) * (ey - sy) - (py - sy) * (ex - sx)) <= 1e-8


def infer_framed_rewire(source: Path | bytes | SchematicSnapshot, spec: Row) -> Row:
    """已有完整原生分区时，沿用器件和图框布局，仅在各区内部重算导线。"""
    snap = _load_snapshot(source)
    page = _pick_page(snap, str(spec.get("page_uuid") or ""), str(spec.get("page_name") or ""))
    frames = existing_partitions(page)
    if not frames:
        return {}
    members: dict[str, list[str]] = defaultdict(list)
    placements: dict[str, Row] = {}
    for inst in page.instances:
        des = inst.designator
        if not des:
            continue
        row = inst.source.data
        x = _num(row.get("x"))
        y = _num(row.get("y")) * (1 if row.get("yAxisDirection") == "up" else -1)
        matches = [fr["id"] for fr in frames if fr["x1"] < x < fr["x2"] and fr["y1"] < y < fr["y2"]]
        if len(matches) != 1:
            raise ValueError(f"{des} 未唯一落在既有分区内，请指定整理分区或目标位姿")
        members[matches[0]].append(des)
        if not row.get("locked"):
            placements[des] = dict(x=x, y=y, rotation=_num(row.get("rotation")))
    if not placements:
        raise ValueError("图页没有可重连的未锁定器件")
    return dict(
        mode="rewire",
        placements=placements,
        page_uuid=page.document.uuid,
        sections=[dict(id=fr["id"], title=fr["title"], members=members[fr["id"]]) for fr in frames],
        draw_section_frames=spec.get("draw_section_frames") is not False
        and any(members[fr["id"]] and not fr.get("note") for fr in frames),
        clear_existing_frames=False,
        preserve_partition_layout=True,
    )


def plan_schematic_rewire(
    source: Path | bytes | SchematicSnapshot,
    spec: Row,
) -> Row:
    """规划原理图拆线重摆与自动重连方案，完整保护原有电气网络（含匿名直连网与邻件波及脚）。"""
    snap = _load_snapshot(source)
    pages = _pages(snap)
    if not pages:
        raise ValueError("工程缺少原理图页")

    req_uuid = str(spec.get("page_uuid") or "").strip()
    req_name = str(spec.get("page_name") or "").strip()
    page = _pick_page(snap, req_uuid, req_name)
    page_uuid = page.document.uuid
    page_name = str(_meta(page.document).get("title") or "P1")

    raw_placements = spec.get("placements") or {}
    if not isinstance(raw_placements, dict):
        raise ValueError("mode=rewire 的 placements 须为字典（位号 -> {x, y, rotation?}）")
    if not raw_placements and not (spec.get("frames") or spec.get("sections")):
        raise ValueError("mode=rewire 需要非空的 placements 字典或分区 frames/sections")

    symbols = _symbols(snap)
    by_des = {i.designator: i for i in page.instances if i.designator}

    if not by_des and not spec.get("frames"):
        raise ValueError(f"图页 {page_name} 没有可整理器件")

    # 校验目标器件与锁定状态
    placements: dict[str, Row] = {}
    for des_raw, cfg in raw_placements.items():
        des = str(des_raw).strip()
        if des not in by_des:
            raise ValueError(f"目标图页 {page_name} 未找到器件：{des}")
        inst = by_des[des]
        if sum(i.designator == des for i in page.instances) != 1:
            raise ValueError(f"位号 {des} 对应多个符号分部，无法仅按位号拆线")
        if inst.source.data.get("locked"):
            raise ValueError(f"器件 {des} 已锁定，禁止拆线移动")
        if not isinstance(cfg, dict) or cfg.get("x") is None or cfg.get("y") is None:
            raise ValueError(f"器件 {des} 缺少目标坐标 x / y")
        cur_rot = int(round(_num(inst.source.data.get("rotation")))) % 360
        if not all(math.isfinite(float(cfg[k])) for k in ("x", "y")):
            raise ValueError(f"器件 {des} 的坐标须为有限数值")
        rot = float(cfg.get("rotation", cur_rot)) % 360
        if rot % 90 != 0:
            raise ValueError(f"器件 {des} 旋转角须为 90° 整数倍，收到：{rot}")
        placements[des] = dict(
            designator=des,
            primitive_id=inst.source.local_id,
            x=round(float(cfg["x"]), 4),
            y=round(float(cfg["y"]), 4),
            rotation=int(rot),
            before_x=_num(inst.source.data.get("x")),
            before_y=_num(inst.source.data.get("y"))
            * (1 if inst.source.data.get("yAxisDirection") == "up" else -1),
            before_rotation=cur_rot,
        )

    # 1. 全板真实电气网络分区（用于 100% 还原每个引脚的命名网与匿名网）
    circ = _circuit(snap, allow_dangling_line_groups=True)
    partitions = circ.partitions()
    existing_nets_upper = {
        n.upper() for (_peers, _conn, names) in partitions.values() for n in names if n
    }

    # 2. 扫描目标页上的全部导线组与 NetFlag，定位触碰目标器件的旧导线及连带波及的未动器件引脚
    wire_segs: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    for group in page.groups:
        for segment in group.segments:
            x, y = segment.start_mil
            u, v = segment.end_mil
            wire_segs[group.source.local_id].append((x / 10, y / 10, u / 10, v / 10))

    comp_pin_raw: dict[str, dict[str, tuple[float, float]]] = {}
    for des, inst in by_des.items():
        sym = symbols.get(inst.symbol or "")
        if not sym:
            continue
        pins = _part_pins(_extract_symbol_pins(sym), inst.part)
        comp_pin_raw[des] = {
            str(p["number"]): _editor_pin(inst.source.data, p["source"])[:2] for p in pins
        }

    # 严禁把原理图原生图框/标题栏（Drawing Symbol）当成可删 NetFlag！
    title_blocks = extract_sheet_title_blocks(page)
    protected_tb_ids = {str(tb["primitive_id"]) for tb in title_blocks}
    flag_instances = [
        i for i in page.instances if not i.designator and not is_title_block_instance(i)
    ]
    flag_pin_raw: dict[str, list[tuple[float, float]]] = {}
    for fi in flag_instances:
        sym = symbols.get(fi.symbol or "")
        if not sym:
            continue
        pins = _part_pins(_extract_symbol_pins(sym), fi.part)
        if pins:
            flag_pin_raw[fi.source.local_id] = [
                _editor_pin(fi.source.data, p["source"])[:2] for p in pins
            ]

    # 找出每个导线组触碰到的器件引脚与 NetFlag
    wire_to_pins: dict[str, set[tuple[str, str]]] = defaultdict(set)
    wire_to_flags: dict[str, set[str]] = defaultdict(set)
    for wid, segs in wire_segs.items():
        for des, pmap in comp_pin_raw.items():
            for pnum, (px, py) in pmap.items():
                if any(_pt_on_seg(px, py, sx, sy, ex, ey) for sx, sy, ex, ey in segs):
                    wire_to_pins[wid].add((des, pnum))
        for fid, fpts in flag_pin_raw.items():
            for fx, fy in fpts:
                if any(_pt_on_seg(fx, fy, sx, sy, ex, ey) for sx, sy, ex, ey in segs):
                    wire_to_flags[wid].add(fid)
                    break

    # 确定待拆除的旧导线：凡触碰目标器件的导线（及通过多跳仅服务于目标器件的中间导线）+ 用户显式 remove_wire_ids
    target_set = set(placements.keys())
    remove_wire_ids: set[str] = {str(w) for w in (spec.get("remove_wire_ids") or []) if w}
    if spec.get("detach_wires", True):
        for wid, touched_pins in wire_to_pins.items():
            if any(des in target_set for des, _ in touched_pins):
                remove_wire_ids.add(wid)

    # 扩展清理仅与待删导线相接且不触碰任何未动器件的孤立中间导线
    if remove_wire_ids:
        changed = True
        while changed:
            changed = False
            rem_pts = [
                pt
                for wid in remove_wire_ids
                for sx, sy, ex, ey in wire_segs.get(wid, ())
                for pt in ((sx, sy), (ex, ey))
            ]
            for wid, segs in wire_segs.items():
                if wid in remove_wire_ids:
                    continue
                if any(des not in target_set for des, _ in wire_to_pins.get(wid, ())):
                    continue
                if any(
                    _pt_on_seg(px, py, sx, sy, ex, ey)
                    for px, py in rem_pts
                    for sx, sy, ex, ey in segs
                ):
                    remove_wire_ids.add(wid)
                    changed = True

    # 找出被波及的未移动器件引脚（原共享导线被拆，须在其原位自动补齐正交短线与原网络名）
    collateral_pins: dict[str, set[str]] = defaultdict(set)
    kept_wire_ids = set(wire_segs.keys()) - remove_wire_ids
    for wid in remove_wire_ids:
        for des, pnum in wire_to_pins.get(wid, ()):
            if des not in target_set:
                still_wired = any((des, pnum) in wire_to_pins.get(kw, ()) for kw in kept_wire_ids)
                if not still_wired:
                    collateral_pins[des].add(pnum)

    # 找出待清理的孤立旧 NetFlag（原仅附着于待删导线或目标器件引脚，未附着于保留导线或未动器件）
    remove_flag_ids: set[str] = set()
    kept_flag_ids: set[str] = set()
    for kw in kept_wire_ids:
        kept_flag_ids.update(wire_to_flags.get(kw, ()))
    for fid, fpts in flag_pin_raw.items():
        if fid in kept_flag_ids:
            continue
        touches_unmoved_pin = any(
            (fx, fy) == (px, py)
            for fx, fy in fpts
            for des, pmap in comp_pin_raw.items()
            if des not in target_set
            for px, py in pmap.values()
        )
        if touches_unmoved_pin:
            continue
        touches_removed_wire = any(fid in wire_to_flags.get(rw, ()) for rw in remove_wire_ids)
        touches_target_pin = any(
            (fx, fy) == (px, py)
            for fx, fy in fpts
            for des in target_set
            for px, py in comp_pin_raw.get(des, {}).values()
        )
        if touches_removed_wire or touches_target_pin:
            remove_flag_ids.add(fid)

    for row in page.document.records:
        if row.data.get("locked") and (
            row.local_id in remove_flag_ids
            or row.local_id in remove_wire_ids
            or row.data.get("lineGroup") in remove_wire_ids
        ):
            raise ValueError(f"重连涉及锁定图元 {row.local_id}，请调整目标范围")

    # 3. 为每个目标器件引脚 + 被波及未动器件引脚分配精确目标网络（命名网直保，匿名网生成唯一 AUTO_* 名）
    anon_net_names: dict[frozenset[tuple[str, str]], str] = {}
    generated_auto_nets: list[str] = []

    # 可选权威焊盘网表（当源图页存在旧画布导线重叠意外并网时，用 PCB 实读网表精确消歧）
    pcb_pin_nets: dict[tuple[str, str], str] = {}
    if isinstance(source, Path) and source.suffix.lower() in (".epro2", ".eprj3"):
        try:
            from eda_agent.historical_assets.project_parser import parse_layout_board

            pb = parse_layout_board(source)
            for comp in pb.get("components") or []:
                cdes = str(comp.get("des") or "")
                for pad in comp.get("pads") or []:
                    pnet = str(pad.get("net") or "").strip()
                    pnum = str(pad.get("num") or "").strip()
                    if cdes and pnum and pnet:
                        pcb_pin_nets[(cdes, pnum)] = pnet
        except Exception:
            pass
    explicit_pin_nets: dict[tuple[str, str], str] = {}
    for raw_k, raw_v in (spec.get("authoritative_pin_nets") or {}).items():
        if "." in str(raw_k) and raw_v:
            d_k, p_k = str(raw_k).split(".", 1)
            explicit_pin_nets[(d_k, p_k)] = str(raw_v)

    def _resolve_pin_net(des: str, pnum: str) -> str | None:
        if (des, pnum) in explicit_pin_nets:
            return explicit_pin_nets[(des, pnum)]
        info = partitions.get((des, pnum))
        if not info:
            return pcb_pin_nets.get((des, pnum))
        peers, connected, names = info
        if not connected:
            return None
        if len(names) == 1:
            return str(names[0])
        if len(names) > 1:
            # 若画布旧导线意外叠碰导致多个命名网合并，优先用 PCB 权威焊盘网表精确拆开！
            pcb_n = pcb_pin_nets.get((des, pnum))
            if pcb_n and pcb_n.upper() in names:
                return pcb_n
            raise ValueError(f"引脚 {des}.{pnum} 存在并网歧义 {names}，缺少可消歧的实读焊盘网络")
        # 匿名网：生成全局唯一且确定的网络名，确保拆掉长导线后拓扑集合 100% 等价
        if peers not in anon_net_names:
            first_des, first_pin = sorted(peers)[0]
            base_name = f"AUTO_{first_des}_{first_pin}".upper()
            cand = base_name
            idx = 1
            while cand in existing_nets_upper:
                idx += 1
                cand = f"{base_name}_{idx}"
            existing_nets_upper.add(cand)
            anon_net_names[peers] = cand
            generated_auto_nets.append(cand)
        # 若该匿名网有未动对端且对端尚无该网标，自动加入 collateral_pins 同步补标，绝不拆断匿名连接！
        for peer_des, peer_pin in peers:
            if peer_des not in target_set and peer_des in by_des:
                collateral_pins[peer_des].add(peer_pin)
        return anon_net_names[peers]

    # 先遍历目标器件引脚（可能扩展 collateral_pins 以保护跨界匿名网）
    rewire_pins: dict[str, dict[str, str]] = {}
    for des in sorted(placements.keys()):
        pin_nets: dict[str, str] = {}
        for pnum in sorted(comp_pin_raw.get(des, {}).keys()):
            net = _resolve_pin_net(des, pnum)
            if net:
                pin_nets[pnum] = net
        rewire_pins[des] = pin_nets

    collateral_rewire: dict[str, dict[str, str]] = {}
    for des, pnums in sorted(collateral_pins.items()):
        c_nets: dict[str, str] = {}
        for pnum in sorted(pnums):
            net = _resolve_pin_net(des, pnum)
            if net:
                c_nets[pnum] = net
        if c_nets:
            collateral_rewire[des] = c_nets

    # 3.5 计算跨页网络、重摆后预计引脚/本体包围盒，并自动划分直连导线网与标签短线网
    auto_route = bool(spec.get("auto_route_internal_wires", True))
    clean_power_stubs = bool(spec.get("clean_power_stubs", True))
    merge_power_buses = bool(spec.get("merge_power_buses", spec.get("place_net_flags", True)))

    net_pages: dict[str, set[str]] = defaultdict(set)
    for pg in pages:
        for inst in pg.instances:
            if not inst.designator:
                continue
            sym = symbols.get(inst.symbol or "")
            if not sym:
                continue
            for p in _part_pins(_extract_symbol_pins(sym), inst.part):
                pinfo = partitions.get((inst.designator, str(p["number"])))
                if pinfo and pinfo[1] and pinfo[2]:
                    net_pages[str(pinfo[2][0]).upper()].add(pg.document.uuid)
    cross_page_nets = {n for n, pg_set in net_pages.items() if len(pg_set) > 1}

    pred_pin_coords: dict[tuple[str, str], tuple[float, float, str]] = {}
    pred_comp_boxes: dict[str, list[float]] = {}
    for des, inst in by_des.items():
        sym = symbols.get(inst.symbol or "")
        if not sym:
            continue
        src_data = dict(inst.source.data)
        if des in placements:
            pl = placements[des]
            src_data["yAxisDirection"] = "up"
            src_data["x"] = pl["x"]
            src_data["y"] = pl["y"]
            src_data["rotation"] = pl["rotation"]
        # 预测本体包围盒（Y-up 逻辑单位）
        box_pts: list[tuple[float, float]] = []
        for r in sym.records:
            raw_bbox = r.data.get("BBOX")
            if (
                r.kind == "PART"
                and inst.part in (r.local_id, r.data.get("title"))
                and isinstance(raw_bbox, (list, tuple))
                and len(raw_bbox) == 4
            ):
                x0, y0, x1, y1 = (
                    float(raw_bbox[0]),
                    float(raw_bbox[1]),
                    float(raw_bbox[2]),
                    float(raw_bbox[3]),
                )
                for a in (x0, x1):
                    for b in (y0, y1):
                        box_pts.append(
                            native_pin(src_data, dict(x=a, y=b, partId=inst.part, rotation=0))[:2]
                        )
        if box_pts:
            xs = [pt[0] for pt in box_pts]
            ys = [pt[1] for pt in box_pts]
            pred_comp_boxes[des] = [
                round(min(xs), 2),
                round(-max(ys), 2),
                round(max(xs), 2),
                round(-min(ys), 2),
            ]
        for p in _part_pins(_extract_symbol_pins(sym), inst.part):
            pred_pin_coords[(des, str(p["number"]))] = _editor_pin(src_data, p["source"])

    # 未参与拆线的器件和导线同样是障碍。按目标位姿整页预测，再用实测几何更新本次重连引脚。
    predicted_geometry: dict[str, Row] = {}
    for (des, pnum), (px, py, side) in pred_pin_coords.items():
        predicted_geometry.setdefault(des, {})[pnum] = dict(x=px, y=py, side=side)
    kept_segments = [seg for wid in sorted(kept_wire_ids) for seg in wire_segs[wid]]

    section_of_comp: dict[str, str] = {}
    for sec in spec.get("sections") or spec.get("frames") or []:
        if isinstance(sec, dict):
            sname = str(sec.get("id") or sec.get("title") or sec.get("name") or "")
            for member in sec.get("members") or sec.get("components") or []:
                section_of_comp[str(member)] = sname

    direct_wire_nets: dict[str, list[list[str]]] = {}
    net_classification_summary: Row = {}
    if auto_route:
        combined_pins: dict[str, dict[str, str]] = {}
        for des, pnet_map in rewire_pins.items():
            combined_pins[des] = dict(pnet_map)
        for des, pnet_map in collateral_rewire.items():
            combined_pins.setdefault(des, {}).update(pnet_map)
        classified = classify_page_nets(
            combined_pins,
            pred_pin_coords,
            cross_page_nets=cross_page_nets,
            section_of_comp=section_of_comp,
            max_direct_pins=int(spec.get("max_direct_pins", 5)),
            max_direct_span=float(spec.get("max_direct_span", 520.0)),
            force_direct_nets={str(n) for n in (spec.get("force_direct_nets") or [])},
            force_label_nets={str(n) for n in (spec.get("force_label_nets") or [])},
        )
        direct_wire_nets = {
            net: [[d, p] for d, p in pins] for net, pins in classified["direct_wire"].items()
        }
        net_classification_summary = classified["summary"]

    # 校验可选 explicit_wires（必须正交）
    explicit_wires: list[Row] = []
    for w_idx, raw_w in enumerate(spec.get("explicit_wires") or []):
        if not isinstance(raw_w, dict) or not isinstance(raw_w.get("points"), list):
            raise ValueError(f"explicit_wires[{w_idx}] 须包含偶数长度坐标数组 points")
        pts = [round(float(v), 4) for v in raw_w["points"]]
        if len(pts) < 4 or len(pts) % 2 != 0:
            raise ValueError(f"explicit_wires[{w_idx}].points 至少需要 2 个点（4 个数值）")
        for k in range(0, len(pts) - 2, 2):
            if abs(pts[k] - pts[k + 2]) > 0.01 and abs(pts[k + 1] - pts[k + 3]) > 0.01:
                raise ValueError(f"explicit_wires[{w_idx}] 包含斜线段，仅允许水平/垂直正交导线")
        explicit_wires.append(dict(points=pts, net=str(raw_w.get("net") or "")))

    from .schematic_annotations import page_frames

    partition_frames = page_frames(snap, page, spec)
    if not placements and not partition_frames:
        raise ValueError("没有可整理的器件或有效的分区框")
    clear_ids = (
        partition_primitive_ids(page, spec.get("clear_title_prefixes") or [])
        if spec.get("clear_existing_frames")
        else []
    )
    safe_remove_flags = sorted(fid for fid in remove_flag_ids if fid not in protected_tb_ids)

    return dict(
        ok=True,
        mode="rewire",
        page_uuid=page_uuid,
        page_name=page_name,
        placements=placements,
        rewire_pins=rewire_pins,
        collateral_rewire=collateral_rewire,
        remove_wire_ids=sorted(remove_wire_ids),
        remove_flag_ids=safe_remove_flags,
        generated_auto_nets=sorted(generated_auto_nets),
        auto_route_internal_wires=auto_route,
        clean_power_stubs=clean_power_stubs,
        merge_power_buses=merge_power_buses,
        section_of_comp=section_of_comp,
        direct_wire_nets=direct_wire_nets,
        comp_boxes=pred_comp_boxes,
        predicted_geometry=predicted_geometry,
        kept_segments=kept_segments,
        net_classification=net_classification_summary,
        explicit_wires=explicit_wires,
        partition_frames=partition_frames,
        preserved_partition_layout=bool(spec.get("preserve_partition_layout")),
        clear_existing_frames=bool(spec.get("clear_existing_frames", False)),
        clear_primitive_ids=clear_ids,
        clear_title_prefixes=list(spec.get("clear_title_prefixes") or []),
        title_blocks=title_blocks,
        protected_title_block_ids=sorted(protected_tb_ids),
        stub_len_10mil=int(spec.get("stub_len_10mil", 25)),
        place_net_flags=bool(spec.get("place_net_flags", True)),
        pcb_untouched=True,
    )


def _verify_instances(before: SchematicSnapshot, after: SchematicSnapshot, plan: Row | None) -> Row:
    """逐实例核验图页、符号绑定、锁定与编辑器坐标，位号相同不代表还是原来那颗器件。"""

    def table(snap: SchematicSnapshot) -> dict[tuple[str, str], Row]:
        result: dict[tuple[str, str], Row] = {}
        for page in _pages(snap):
            for inst in page.instances:
                if not inst.designator:
                    continue
                row = inst.source.data
                result[page.document.uuid, inst.source.local_id] = dict(
                    designator=inst.designator,
                    uid=inst.uid,
                    symbol=inst.symbol,
                    part=inst.part,
                    locked=bool(row.get("locked")),
                    mirror=bool(row.get("isMirror")),
                    x=_num(row.get("x")),
                    y=_num(row.get("y")) * (1 if row.get("yAxisDirection") == "up" else -1),
                    rotation=_num(row.get("rotation")) % 360,
                )
        return result

    left, right = table(before), table(after)
    targets = {
        (str(plan["page_uuid"]), str(item["primitive_id"])): item
        for item in (plan or {}).get("placements", {}).values()
        if plan is not None
    }
    mismatches = []
    max_error = 0.0
    for key in sorted(left.keys() | right.keys() | targets.keys()):
        old, new, target = left.get(key), right.get(key), targets.get(key)
        expected = dict(old or {})
        if target:
            expected.update({k: target[k] for k in ("designator", "x", "y", "rotation")})
        reasons: list[str] = []
        if old is None or new is None:
            reasons.append("图元新增、丢失或换页")
        else:
            reasons.extend(
                k
                for k in ("designator", "uid", "symbol", "part", "locked", "mirror")
                if expected[k] != new[k]
            )
            if plan is not None or old["locked"]:
                distance = 10 * math.hypot(expected["x"] - new["x"], expected["y"] - new["y"])
                max_error = max(max_error, distance)
                if distance > (2.0 if target else 1e-5):
                    reasons.append("位置偏移")
                if expected["rotation"] != new["rotation"]:
                    reasons.append("角度变化")
        if reasons:
            mismatches.append(
                dict(
                    page_uuid=key[0],
                    primitive_id=key[1],
                    target=bool(target),
                    expected=expected,
                    actual=new,
                    reasons=reasons,
                )
            )
    return dict(
        instance_count=len(left),
        target_count=len(targets),
        pose_checked=plan is not None,
        max_error_mil=round(max_error, 4) if plan is not None else None,
        mismatches=mismatches,
    )


def verify_rewire_equivalence(
    before_archive: Path | bytes,
    after_archive: Path | bytes,
    *,
    generated_auto_nets: list[str] | None = None,
    plan: Row | None = None,
) -> Row:
    """核验拆线重构后的全板电气等价性及原理图图框完整性：
    - 器件集合、参数、封装、逐脚物理连通分区必须 100% 一致；
    - 既有命名网不得丢失或篡改；仅允许为原匿名直连网新增本轮生成的 AUTO_* 标签；
    - 原有原理图图框/标题栏必须 100% 保留、不得丢失或漂移。
    """
    before_snap = _load_snapshot(before_archive)
    after_snap = _load_snapshot(after_archive)
    eq = verify_schematic_netlist_equivalence(
        before_snap, after_snap, allow_dangling_line_groups=True
    )
    tb_check = verify_title_blocks_preserved(before_snap, after_snap)
    instance_check = _verify_instances(before_snap, after_snap, plan)
    allowed_auto = {n.upper() for n in (generated_auto_nets or [])}
    disallowed_named: list[Row] = []
    for item in eq.get("named_net_mismatches") or []:
        before_names = tuple(item.get("before") or ())
        after_names = tuple(item.get("after") or ())
        if not before_names and after_names and all(n.upper() in allowed_auto for n in after_names):
            continue
        disallowed_named.append(item)

    equivalent = (
        not eq.get("missing_components")
        and not eq.get("extra_components")
        and not eq.get("changed_components")
        and not eq.get("pin_connectivity_mismatches")
        and not disallowed_named
        and bool(tb_check["preserved"])
        and not instance_check["mismatches"]
    )
    return dict(
        equivalent=equivalent,
        title_block_preservation=tb_check,
        instance_check=instance_check,
        missing_components=eq.get("missing_components", []),
        extra_components=eq.get("extra_components", []),
        changed_components=eq.get("changed_components", []),
        pin_connectivity_mismatches=eq.get("pin_connectivity_mismatches", []),
        named_net_mismatches=disallowed_named,
        auto_labeled_anonymous_nets=sorted(allowed_auto),
        summary=eq.get("summary", {}),
    )


def render_schematic_rewire_script(plan: Row, *, preview_only: bool = False) -> str:
    """将大模型自主拆线重摆方案编译为 4.1.128 官方 SCH_Source + 编辑器混合脚本（含模块内真实正交连线、清爽电源符号与图框保护）。"""
    nets = {
        net
        for item in (plan["rewire_pins"], plan["collateral_rewire"])
        for pins in item.values()
        for net in pins.values()
    }
    payload = dict(
        previewOnly=preview_only,
        powerNets=sorted(n for n in nets if is_power_net(n)),
        groundNets=sorted(n for n in nets if is_ground_net(n)),
        pageUuid=str(plan["page_uuid"]),
        pageName=str(plan["page_name"]),
        placements=list(plan["placements"].values()),
        rewirePins=plan["rewire_pins"],
        collateralRewire=plan["collateral_rewire"],
        removeWireIds=plan["remove_wire_ids"],
        removeFlagIds=plan["remove_flag_ids"],
        autoRouteInternalWires=bool(plan.get("auto_route_internal_wires", True)),
        cleanPowerStubs=bool(plan.get("clean_power_stubs", True)),
        mergePowerBuses=bool(plan.get("merge_power_buses", True)),
        sectionOfComp=dict(plan.get("section_of_comp") or {}),
        directWireNets=dict(plan.get("direct_wire_nets") or {}),
        compBoxes=dict(plan.get("comp_boxes") or {}),
        predictedGeometry=plan.get("predicted_geometry", {}),
        keptSegments=plan.get("kept_segments", []),
        explicitWires=plan["explicit_wires"],
        partitionFrames=list(plan.get("partition_frames") or []),
        clearExistingFrames=bool(plan.get("clear_existing_frames", False)),
        clearPrimitiveIds=plan.get("clear_primitive_ids", []),
        protectedTitleBlockIds=list(plan.get("protected_title_block_ids") or []),
        stubLen=int(plan.get("stub_len_10mil", 25)),
        placeNetFlags=bool(plan.get("place_net_flags", True)),
    )
    return (
        "const args = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
        + NATIVE_SCH_ORTHO_ROUTER_JS
        + """
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
const isPowerNet = n => args.powerNets.includes(n);
const isGroundNet = n => args.groundNets.includes(n);
const allTargetPins = {};
for (const [des, pmap] of Object.entries(args.rewirePins || {})) {
    allTargetPins[des] = Object.assign({}, pmap);
}
for (const [des, pmap] of Object.entries(args.collateralRewire || {})) {
    allTargetPins[des] = Object.assign(allTargetPins[des] || {}, pmap);
}
// 写入前用归档推算几何检查可行性；移动后按原生脚位再算一次，几何不符时不绘线。
const planWires = geomByDes => {
// 3b. 对模块内/同页局部信号网执行真实正交避障导线直连（避开器件本体 + 所有异网引脚及引出走廊，零意外短路）
const stubLen = Number(args.stubLen || 25);
const directWiredPins = new Set();
const directWiredList = [];
const usedHorizY = new Set();
const usedVertX = new Set();
const compBoxes = args.compBoxes || {};
const pinNetLookup = {};
for (const [des, pmap] of Object.entries(allTargetPins)) {
    for (const [pnum, netName] of Object.entries(pmap || {})) {
        pinNetLookup[des + "." + String(pnum)] = String(netName);
    }
}
const routedObsByNet = Object.create(null);
const occupy = (net, line) => {
    const boxes = routedObsByNet[net] ??= [];
    for (let k=2; k<line.length; k+=2) {
        const [x,y,u,v] = line.slice(k-2,k+2);
        boxes.push([Math.min(x,u)-1.5, Math.min(y,v)-1.5, Math.max(x,u)+1.5, Math.max(y,v)+1.5]);
    }
};
for (const ew of args.explicitWires) occupy(ew.net, ew.points);

// 基于移动后的实时精确引脚几何构建严格的器件本体避障盒：
// 沿有引脚引出的方向内缩 6 单位（绝不误堵自身引脚端点与公共母线），沿无引脚方向覆盖完整本体，严禁导线从元件底下穿过！
const liveCompBoxes = {...compBoxes};
for (const [des, pmap] of Object.entries(geomByDes)) {
    if (compBoxes[des]) continue;
    const pts = Object.values(pmap || {}).filter(g => g && Number.isFinite(g.x) && Number.isFinite(g.y));
    if (pts.length === 0) continue;
    let minX = Math.min(...pts.map(p => p.x));
    let maxX = Math.max(...pts.map(p => p.x));
    let minY = Math.min(...pts.map(p => p.y));
    let maxY = Math.max(...pts.map(p => p.y));
    const hasLR = pts.some(p => p.side === "left" || p.side === "right");
    const hasTB = pts.some(p => p.side === "top" || p.side === "bottom");
    if (pts.every(p=>p.side==="left")) {
        minX=maxX+6;
        maxX=minX+16;
    } else if (pts.every(p=>p.side==="right")) {
        maxX=minX-6;
        minX=maxX-16;
    } else if (maxX - minX < 14) {
        const cx = (minX + maxX) / 2;
        minX = cx - 8;
        maxX = cx + 8;
    } else if (hasLR) {
        minX += 6;
        maxX -= 6;
    }
    if (pts.every(p=>p.side==="top")) {
        maxY=minY-6;
        minY=maxY-16;
    } else if (pts.every(p=>p.side==="bottom")) {
        minY=maxY+6;
        maxY=minY+16;
    } else if (maxY - minY < 14) {
        const cy = (minY + maxY) / 2;
        minY = cy - 8;
        maxY = cy + 8;
    } else if (hasTB) {
        minY += 6;
        maxY -= 6;
    }
    liveCompBoxes[des] = [minX, minY, maxX, maxY];
}
// 预计算直连引脚集合与电源/地脚真实短线长度，避免把未连空脚、同区待直连兄弟脚或孤立电源脚误建成 68 单位铁墙阻挡邻脚出线！
const plannedDirectPinSet = new Set();
if (args.autoRouteInternalWires !== false) {
    const _sec = args.sectionOfComp || {};
    for (const rawMembers of Object.values(args.directWireNets || {})) {
        const bks = {};
        for (const [des, pnum] of rawMembers || []) {
            const sk = _sec[des] || "";
            if (!bks[sk]) bks[sk] = [];
            bks[sk].push(des + "." + String(pnum));
        }
        for (const arr of Object.values(bks)) {
            if (arr.length >= 2) {
                for (const pk of arr) plannedDirectPinSet.add(pk);
            }
        }
    }
}
const pwrStubLenByPin = {};
for (const [des, pmap] of Object.entries(geomByDes)) {
    const bySide = { left: [], right: [], top: [], bottom: [] };
    for (const [pnum, g] of Object.entries(pmap || {})) {
        const pk = des + "." + pnum;
        const pNet = pinNetLookup[pk] || "";
        if (!pNet || !(isGroundNet(pNet) || isPowerNet(pNet))) continue;
        const sd = bySide[g.side] ? g.side : "right";
        bySide[sd].push({ pk, pos: (sd === "left" || sd === "right") ? g.y : g.x });
    }
    for (const list of Object.values(bySide)) {
        list.sort((a, b) => a.pos - b.pos);
        let step = 0, last = -1e9;
        for (const it of list) {
            if (Math.abs(it.pos - last) <= 25) step++;
            else step = 0;
            last = it.pos;
            pwrStubLenByPin[it.pk] = 20 + 25 * (step % 3) + 4;
        }
    }
}
const _buildObstaclesForNet = (netName, uKey, vKey, corridors=true) => {
    const obs = args.keptSegments.map(([x,y,u,v]) =>
        [Math.min(x,u),Math.min(y,v),Math.max(x,u),Math.max(y,v)]);
    // 1. 避开全部器件本体（liveCompBoxes 严格覆盖实测引脚间本体区，配合 _segHitsBox 的 2 单位留白，绝不阻挡自身出脚且严禁导线从任何元件本体底下穿过！）
    for (const box of Object.values(liveCompBoxes)) {
        if (Array.isArray(box) && box.length === 4) {
            obs.push([box[0], box[1], box[2], box[3]]);
        }
    }
    // 2. 精确避开所有异网引脚点及其实际外伸短线走廊（空脚与待直连兄弟脚仅保护脚点，电源脚按真实阶梯长度保护，杜绝假墙误挡出线）
    for (const [des, pmap] of Object.entries(geomByDes)) {
        for (const [pnum, g] of Object.entries(pmap || {})) {
            const pk = des + "." + pnum;
            if (pk === uKey || pk === vKey) continue;
            const pNet = pinNetLookup[pk] || "";
            if (pNet === String(netName)) continue;
            if (!pNet || !corridors) {
                obs.push([g.x - 1.5, g.y - 1.5, g.x + 1.5, g.y + 1.5]);
                continue;
            }
            const sv = _SIDE_VEC[g.side] || [1, 0];
            // 待直连兄弟脚同样按 stubLen+4 保护内侧出脚通道：允许邻脚平行直出，且即使回退为短线标签也绝不会与竖向走线形成 T 接短路！
            const corridor = plannedDirectPinSet.has(pk)
                ? (stubLen + 4)
                : ((isGroundNet(pNet) || isPowerNet(pNet))
                    ? (pwrStubLenByPin[pk] || 24)
                    : (stubLen + 2));
            const ex = g.x + sv[0] * corridor;
            const ey = g.y + sv[1] * corridor;
            obs.push([
                Math.min(g.x, ex) - 1.5,
                Math.min(g.y, ey) - 1.5,
                Math.max(g.x, ex) + 1.5,
                Math.max(g.y, ey) + 1.5,
            ]);
        }
    }
    // 3. 避开所有已绘异网直连导线的全部线段与转角，杜绝共线重叠或 T 接意外合网！
    for (const [otherNet, boxes] of Object.entries(routedObsByNet)) {
        if (otherNet === String(netName)) continue;
        for (const bx of boxes) obs.push(bx);
    }
    return obs;
};

if (args.autoRouteInternalWires !== false) {
    const secOf = args.sectionOfComp || {};
    // 优先布短距/窄跨度局部信号线，再布长跨度电源/绕行线，避免先布的长竖线堵死内侧密脚通道！
    const directEntries = Object.entries(args.directWireNets || {}).map(([netName, rawMembers]) => {
        const pts = [];
        for (const [des, pnum] of rawMembers || []) {
            const g = geomByDes[des]?.[String(pnum)];
            if (g) pts.push(g);
        }
        const span = pts.length >= 2
            ? (Math.max(...pts.map(p => p.x)) - Math.min(...pts.map(p => p.x)))
              + (Math.max(...pts.map(p => p.y)) - Math.min(...pts.map(p => p.y)))
            : 1e6;
        const pwrPen = (isPowerNet(netName) || isGroundNet(netName)) ? 10000 : 0;
        return { netName, rawMembers, sortKey: pwrPen + span };
    });
    directEntries.sort((a, b) => a.sortKey - b.sortKey);
    for (const { netName, rawMembers } of directEntries) {
        // 按功能分区拆分：严禁普通信号导线跨越黑色功能分区隔离边框，跨区自动截断改用网络标签！
        const buckets = {};
        for (const [des, pnum] of rawMembers || []) {
            const g = geomByDes[des]?.[String(pnum)];
            if (!g) continue;
            const sk = secOf[des] || "";
            if (!buckets[sk]) buckets[sk] = [];
            buckets[sk].push({ des, pin: String(pnum), x: g.x, y: g.y, side: g.side });
        }
        for (const valid of Object.values(buckets)) {
            if (valid.length < 2) continue;
            // Prim 曼哈顿最小生成树（严格局限在单个功能分区内部）
            const inTree = [valid[0]];
            const rem = valid.slice(1);
            const edges = [];
            while (rem.length > 0) {
                let bestU = null, bestVIdx = -1, bestD = Infinity;
                for (const u of inTree) {
                    for (let j = 0; j < rem.length; j++) {
                        const v = rem[j];
                        const d = Math.abs(u.x - v.x) + Math.abs(u.y - v.y);
                        if (d < bestD) { bestD = d; bestU = u; bestVIdx = j; }
                    }
                }
                const v = rem.splice(bestVIdx, 1)[0];
                edges.push([bestU, v]);
                inTree.push(v);
            }
            for (const [u, v] of edges) {
                const uKey = u.des + "." + u.pin;
                const vKey = v.des + "." + v.pin;
                const obs = _buildObstaclesForNet(netName, uKey, vKey);
                const poly = _routeOrtho([u.x, u.y], u.side, [v.x, v.y], v.side, obs, usedHorizY, usedVertX);
                if (!poly) {
                    // 若存在不可避让的障碍，安全退回为清晰短线标签，绝不强行穿件或短路！
                    continue;
                }
                const flat = [];
                for (const pt of poly) { flat.push(pt[0], pt[1]); }
                directWiredPins.add(uKey);
                directWiredPins.add(vKey);
                occupy(netName, flat);
                directWiredList.push({
                    net: String(netName),
                    from: uKey,
                    to: vKey,
                    points: flat,
                });
            }
        }
    }
}

// 3b-2. 共享电源/地母线合并（专业工程师画法：同分区内一排并列电容/无源件的 top 电源脚或 bottom 地脚
// 用连续水平母线 U-chain 串接，整条母线只挂 1 个朝上的 Power 或朝下的 Ground 符号，彻底消除满屏插旗子！）
const wired = [];
if (args.mergePowerBuses !== false) {
    const secOf = args.sectionOfComp || {};
    // 收集所有 top 电源脚与 bottom 地脚，按 (section, side, net) 分簇
    const railBuckets = {};
    for (const [des, pmap] of Object.entries(allTargetPins)) {
        const gmap = geomByDes[des] || {};
        for (const [pnum, netNameRaw] of Object.entries(pmap || {})) {
            const pk = des + "." + String(pnum);
            if (directWiredPins.has(pk)) continue;
            const g = gmap[String(pnum)];
            if (!g) continue;
            const netName = String(netNameRaw);
            const isGnd = isGroundNet(netName);
            const isPwr = !isGnd && isPowerNet(netName);
            if ((isPwr && g.side === "top") || (isGnd && g.side === "bottom")) {
                const bkey = `${secOf[des] || "_"}|${g.side}|${netName}`;
                if (!railBuckets[bkey]) railBuckets[bkey] = [];
                railBuckets[bkey].push({ des, pin: String(pnum), pk, netName, isGnd, x: g.x, y: g.y, side: g.side });
            }
        }
    }
    for (const items of Object.values(railBuckets)) {
        if (items.length < 2) continue;
        // 按 y 相近（<= 45 单位）且 x 间距合理（<= 200 单位）分成连续水平排
        items.sort((a, b) => a.y - b.y || a.x - b.x);
        const rows = [];
        for (const it of items) {
            let placed = false;
            for (const row of rows) {
                const last = row[row.length - 1];
                if (Math.abs(it.y - last.y) <= 45 && Math.abs(it.x - last.x) <= 200) {
                    row.push(it);
                    placed = true;
                    break;
                }
            }
            if (!placed) rows.push([it]);
        }
        for (const row of rows) {
            if (row.length < 2) continue;
            row.sort((a, b) => a.x - b.x);
            const isGnd = row[0].isGnd;
            const netName = row[0].netName;
            const railY = isGnd
                ? Math.min(...row.map(r => r.y)) - 15
                : Math.max(...row.map(r => r.y)) + 15;
            // 原生源文档不会把独立旗标支线自动合入另一条 WIRE 的中间折点。
            // 每组导线显式写 NET，包括多引脚母线上相邻两脚之间的每一组。
            const obs = _buildObstaclesForNet(netName);
            const clear = (x,y,u,v) => !obs.some(box => _segHitsBox([x,y],[u,v],box,1));
            if (!clear(row[0].x, railY, row[row.length-1].x, railY)
                || !row.every(it => clear(it.x,it.y,it.x,railY))
                || new Set(row.map(it => it.x)).size !== row.length) continue;
            // 每根支线只画一次，在母线端点形成 T 接，避免重叠线和多余网标。
            for (let k = 0; k < row.length - 1; k++) {
                const a = row[k], b = row[k + 1];
                const line = k === 0 ? [a.x,a.y,a.x,railY,b.x,railY,b.x,b.y]
                    : [a.x,railY,b.x,railY,b.x,b.y];
                occupy(netName, line);
                wired.push({ designator: a.des, pin: a.pin, side: a.side, net: netName, line, bus: true });
            }
            for (const it of row) directWiredPins.add(it.pk);
        }
    }
}

// 3c. 对其余引脚（电源/地、跨页/高扇出总线或安全回退脚）绘制严格直出不撞邻脚的正交短线与规范 NetFlag
const wireComponentPins = (des, pinNetMap) => {
    const pmap = geomByDes[des] || {};
    const sideGroups = { left: [], right: [], top: [], bottom: [] };
    for (const [pinNum, netNameRaw] of Object.entries(pinNetMap || {})) {
        if (directWiredPins.has(des + "." + String(pinNum))) continue;
        const pin = pmap[String(pinNum)];
        check(pin, "器件 " + des + " 缺少引脚 " + pinNum);
        const side = sideGroups[pin.side] ? pin.side : "right";
        sideGroups[side].push({ pinNum: String(pinNum), netName: String(netNameRaw), x: pin.x, y: pin.y, side });
    }
    for (const side of ["left", "right", "top", "bottom"]) {
        const list = sideGroups[side];
        if (!list.length) continue;
        list.sort((a, b) => (side === "left" || side === "right") ? (a.y - b.y) : (a.x - b.x));
        for (const item of list) {
            const { pinNum, netName, x: px, y: py } = item;
            const isGnd = isGroundNet(netName);
            const isPwr = !isGnd && isPowerNet(netName);
            const useFlag = args.placeNetFlags !== false && (isGnd || isPwr);
            const pk = des + "." + pinNum;
            const wanted = useFlag ? (pwrStubLenByPin[pk] || 24) - 4 : stubLen;
            const [dx,dy] = _SIDE_VEC[side];
            const obs = _buildObstaclesForNet(netName, pk, null, false);
            let length = wanted;
            while (length >= 5 && obs.some(box =>
                _segHitsBox([px,py],[px+dx*length,py+dy*length],box,1))) length -= 5;
            check(length >= 5, "引出线被器件、异网或保留导线阻挡：" + pk + " / " + netName);
            const x = px + dx*length, y = py + dy*length;
            const line = [px,py,x,y];
            const rotation = ({top:0, bottom:180, left:90, right:270}[side] + (isGnd ? 180 : 0)) % 360;
            const flag = useFlag ? { type: isGnd ? "Ground" : "Power", net: netName, x, y, rotation } : null;
            occupy(netName, line);
            wired.push({designator:des,pin:pinNum,side,net:netName,line,flag});
        }
    }
};

for (const [des, pmap] of Object.entries(args.rewirePins || {})) {
    wireComponentPins(des, pmap);
}
for (const [des, pmap] of Object.entries(args.collateralRewire || {})) {
    wireComponentPins(des, pmap);
}

// 每条直连均显式写 NET。若末段更宽，将其放到首段以便容纳网名。
const span = ([x,y,u,v]) => Math.abs(x-u) + Math.abs(y-v) + (y === v ? 10 : 0);
for (const edge of directWiredList) {
    edge.label = true;
    const pts = edge.points;
    if (span(pts.slice(-4)) > span(pts)) {
        const reverse = [];
        for (let i=pts.length-2; i>=0; i-=2) reverse.push(pts[i],pts[i+1]);
        edge.points = reverse;
        [edge.from,edge.to] = [edge.to,edge.from];
    }
}
return {directWiredList, wired};
};
const preview = planWires(args.predictedGeometry);
if (args.previewOnly) return preview;
const info = await eda.dmt_Project.getCurrentProjectInfo();
check(info && info.itemType === "Project", "未打开有效嘉立创工程");
const projectId = info.uuid;
const boards = await eda.dmt_Board.getAllBoardsInfo();
check(Array.isArray(boards) && boards.length > 0, "缺少板卡");
"""
        + NATIVE_PAGE_JS
        + """
// 先只读核实图页和目标器件，禁止在旧位置已经改变后继续拆除原导线。
const tab = await eda.dmt_EditorControl.openDocument(pageUuid);
check(tab && await eda.dmt_EditorControl.waitForDocumentReady(tab, 15000), "原理图打开超时");
await eda.dmt_EditorControl.activateDocument(tab);
await eda.sch_Document.waitForAllDocsConsistent();

const allParts = await eda.sch_PrimitiveComponent.getAll("part");
const byDes = new Map();
for (const p of allParts || []) {
    const des = String(p.getState_Designator() || "");
    if (des) byDes.set(des, p);
}

for (const pl of args.placements) {
    const obj = byDes.get(pl.designator);
    check(obj && String(obj.getState_PrimitiveId()) === pl.primitive_id
        && Math.abs(Number(obj.getState_X()) - pl.before_x) < 0.01
        && Math.abs(Number(obj.getState_Y()) - pl.before_y) < 0.01
        && ((Number(obj.getState_Rotation() || 0) % 360 + 360) % 360) === pl.before_rotation
        && !obj.getState_PrimitiveLock?.(), "目标器件已变化或锁定：" + pl.designator);
}
// 1. 拆除待重构区域的旧乱线与孤立旧 NetFlag（不影响未动器件）
let removedWires = 0;
for (const wid of args.removeWireIds || []) {
    const r = await eda.sch_SourcePrimitiveWire.remove({
        projectId, schematicName, pageName, primitiveId: String(wid)
    });
    check(r?.ok, "移除旧导线失败：" + wid);
    removedWires++;
}
let removedFlags = 0;
const protectedSet = new Set((args.protectedTitleBlockIds || []).map(String));
for (const fid of args.removeFlagIds || []) {
    if (protectedSet.has(String(fid))) continue;
    const target = {projectId, schematicName, pageName, primitiveId: String(fid)};
    let result = await eda.sch_SourcePrimitiveComponent.removeNetFlag(target);
    // 4.1.128 的孤立 Netport-BI 需按普通图元删除。
    if (!result?.ok && result?.error?.code === "PRIMITIVE_TYPE_MISMATCH") {
        result = await eda.sch_SourcePrimitiveComponent.remove({...target, withWires: false});
    }
    check(result?.ok, "移除旧网标失败：" + fid + " " + JSON.stringify(result?.error));
    removedFlags++;
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });

await eda.sch_Document.waitForAllDocsConsistent();
// 重新取得源文档修改后的对象引用。
byDes.clear();
for (const p of await eda.sch_PrimitiveComponent.getAll("part") || []) {
    byDes.set(String(p.getState_Designator() || ""), p);
}
const moved = [];
let actuallyMoved = 0;
for (const pl of args.placements || []) {
    const obj = byDes.get(pl.designator);
    check(obj, "未找到原理图器件：" + pl.designator);
    const pid = obj.getState_PrimitiveId();
    const curX = Number(obj.getState_X?.() ?? NaN);
    const curY = Number(obj.getState_Y?.() ?? NaN);
    const curRot = ((Number(obj.getState_Rotation?.() ?? 0) % 360) + 360) % 360;
    const tgtRot = ((Number(pl.rotation) % 360) + 360) % 360;
    const needMove = !Number.isFinite(curX) || !Number.isFinite(curY)
        || Math.abs(curX - Number(pl.x)) > 0.01
        || Math.abs(curY - Number(pl.y)) > 0.01
        || curRot !== tgtRot;
    if (needMove) {
        await eda.sch_PrimitiveComponent.modify(pid, {
            x: Number(pl.x),
            y: Number(pl.y),
            rotation: tgtRot,
        });
        actuallyMoved++;
    }
    moved.push({ designator: pl.designator, primitiveId: pid, x: Number(pl.x), y: Number(pl.y), rotation: tgtRot });
}
await eda.sch_Document.waitForAllDocsConsistent();
if (actuallyMoved > 0) {
    check(await eda.sch_Document.save() === true, "器件重摆后原理图保存失败");
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });

// 3a. 预先采集全部待重连器件的官方精确引脚几何 (SCH_SourcePin.getGeometry)
const geomByDes = {...args.predictedGeometry};
for (const des of Object.keys(allTargetPins)) {
    const compInfo = await eda.sch_SourcePrimitiveComponent.get({
        projectId, schematicName, pageName, designator: des
    });
    check(compInfo && compInfo.ok && compInfo.value?.primitiveId, "读取重摆后器件失败：" + des);
    const pid = compInfo.value.primitiveId;
    const geomRes = await eda.sch_SourcePin.getGeometry({
        projectId, schematicName, pageName, primitiveId: pid
    });
    check(geomRes && geomRes.ok && Array.isArray(geomRes.value), "读取引脚精确几何失败：" + des);
    const pmap = {};
    for (const p of geomRes.value) {
        pmap[String(p.pinNumber)] = {
            x: Number(p.x),
            y: Number(p.y),
            side: String(p.side || "right").toLowerCase(),
        };
    }
    geomByDes[des] = pmap;
}

const {directWiredList, wired} = planWires(geomByDes);
const flags = [];
const addLine = async (line, net, where) => {
    const opt = {projectId,schematicName,pageName,line};
    if (net) opt.net = net;
    const r = await eda.sch_SourcePrimitiveWire.add(opt);
    check(r?.ok, "绘制导线失败：" + where + " " + JSON.stringify(r?.error || r));
};
for (const edge of directWiredList) {
    await addLine(edge.points, edge.net, edge.from + " → " + edge.to);
}
for (const item of wired) {
    let label = item.net;
    if (item.flag) {
        const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
            projectId, schematicName, pageName, ...item.flag
        });
        if (r?.ok) {
            flags.push({designator:item.designator, pin:item.pin, ...item.flag});
            if (args.cleanPowerStubs !== false) label = null;
        }
    }
    await addLine(item.line, label, item.designator + "." + item.pin);
}

// 4. 绘制大模型显式指定的直连正交导线
let explicitCount = 0;
for (const ew of args.explicitWires || []) {
    const opt = { projectId, schematicName, pageName, line: ew.points };
    if (ew.net) opt.net = String(ew.net);
    const wRes = await eda.sch_SourcePrimitiveWire.add(opt);
    check(wRes && wRes.ok, "绘制显式导线失败：" + JSON.stringify(wRes?.error || wRes));
    explicitCount++;
}

await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
await eda.sch_Document.waitForAllDocsConsistent();
await new Promise(r => setTimeout(r, 500));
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
    mode: "rewire",
    pageUuid,
    pageName,
    movedCount: moved.length,
    removedWireCount: removedWires,
    removedFlagCount: removedFlags,
    directWireCount: directWiredList.length,
    directLabelCount: directWiredList.filter(edge => edge.label).length,
    directWires: directWiredList,
    wiredStubCount: wired.length,
    netFlagCount: flags.length,
    explicitWireCount: explicitCount,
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
