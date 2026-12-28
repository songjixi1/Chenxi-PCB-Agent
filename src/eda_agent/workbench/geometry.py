"""从同一工程解析主板、图页、实际焊盘和逐脚网络。坐标采用编辑器 Y 向上。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.cbb_archive import _extract_symbol_pins, _part_pins
from eda_agent.eda_adapter.cbb_sch_layout import _circuit, _meta, _pages, _symbols
from eda_agent.eda_adapter.pin_geometry import native_pin
from eda_agent.eda_adapter.schematic_organizer import (
    _body_box,
    _load_snapshot,
)
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.pcb_organizer.generic_board import layout_geometry, rot_pt, world_bbox
from eda_agent.pcb_organizer.trial_board import build_board
from eda_agent.pcb_organizer.trial_run import DEFAULT_RULES
from eda_agent.pcb_organizer.trial_source import read_trial_board

from .review import review_pairs

Row = dict[str, Any]


def bounds(points: list[Any]) -> list[float]:
    if not points:
        return [0, 0, 100, 100]
    x, y = zip(*points, strict=True)
    return [min(x), min(y), max(x), max(y)]


def symbol_lines(inst: Any, symbol: Any) -> list[list[float]]:
    """绘制原生符号线段，圆弧经控制点折线近似，不作为电气判断依据。"""
    import math

    lines = []
    for r in symbol.records:
        d = r.data
        if d.get("partId") != inst.part or d.get("display") is False:
            continue
        pts = []
        if r.kind == "POLY":
            pts = [(p["x"], p["y"]) for p in d["points"]]
            if pts and d.get("closed"):
                pts.append(pts[0])
        elif r.kind == "RECT":
            x, y, u, v = d["dotX1"], d["dotY1"], d["dotX2"], d["dotY2"]
            pts = [(x, y), (x, v), (u, v), (u, y), (x, y)]
        elif r.kind == "PIN":
            x, y = d["x"], d["y"]
            dx, dy = rot_pt(float(d.get("length") or 0), 0, d.get("rotation") or 0)
            pts = [(x, y), (x + dx, y + dy * (1 if d.get("yAxisDirection") == "up" else -1))]
        elif r.kind in ("CIRCLE", "ELLIPSE"):
            rx = d.get("radiusX", d.get("radius"))
            ry = d.get("radiusY", d.get("radius"))
            pts = [
                (
                    d["centerX"] + rx * math.cos(i * math.pi / 12),
                    d["centerY"] + ry * math.sin(i * math.pi / 12),
                )
                for i in range(25)
            ]
        elif r.kind == "ARC" and d.get("referX") is not None:
            pts = [(d[k + "X"], d[k + "Y"]) for k in ("start", "refer", "end")]
        if pts:
            path = [native_pin(inst.source.data, dict(d, x=x, y=y, rotation=0))[:2] for x, y in pts]
            lines.extend([[x, -y, u, -v] for (x, y), (u, v) in zip(path, path[1:], strict=False)])
    return lines


def _board_view(source: Path) -> tuple[Row, Row | None]:
    """只有归档的整套几何可核验时，才沿用试布对历史覆铜缓存的判断。"""
    if source.suffix.lower() == ".epro2":
        try:
            board = read_trial_board(source)
            return board, build_board(board, {}, DEFAULT_RULES)
        except ValueError:
            # 真正的布线、未识别的铜形等沿用只读浏览，不据此解除原有锁定。
            pass
    return layout_geometry(parse_layout_board(source)), None


def _mil(ring: list[Any]) -> list[list[float]]:
    return [[round(x / 0.0254, 6), round(y / 0.0254, 6)] for x, y in ring]


def _project_view(view: Row, geometry: Row) -> None:
    """投影原位铜形，不改焊盘中心的网表坐标。重复脚号按封装内源顺序对应。"""
    pads = ((c["ref"], p) for c in view["components"] for p in c["pads"])
    bore = {(h["ref"], tuple(h["at"]), h["r"]) for h in geometry["holes"]}
    for (ref, pad), item in zip(pads, geometry["pads"], strict=True):
        if (ref, pad["pin"], pad["net"]) != (item["ref"], item["num"], item["net"]):
            raise ValueError("试布与工作台的焊盘标识不一致")
        # 本轮支持的焊盘各层同形，分层特殊焊盘在试布输入端拦截。
        pad["copper_ring"] = _mil(next(iter(item["shapes"].values()))[0])
        if item.get("drill_shape"):
            pad["drill_shape"] = _mil(item["drill_shape"])
            bore.discard((ref, tuple(item["at"]), item["drill_r"]))
        elif item.get("drill_r") and (ref, tuple(item["at"]), item["drill_r"]) not in bore:
            pad["drill_r"] = round(item["drill_r"] / 0.0254, 6)
    obstacles = [
        dict(kind="hole", ref=ref, at=_mil([at])[0], r=round(r / 0.0254, 6), reason="机械孔")
        for ref, at, r in sorted(bore)
    ]
    for zone in geometry["keepouts"]:
        for ring in zone["polys"]:
            obstacles.append(
                dict(
                    kind="copper" if zone["tracks"] else "no_pour",
                    polygon=_mil(ring),
                    layers=zone["layers"],
                    net=zone.get("source_net", ""),
                    reason=zone["reason"],
                )
            )
    view["obstacles"] = obstacles
    view["holes"] = [_mil(ring) for ring in geometry["outline_holes"]]
    view["trial_notes"] = geometry.get("trial_notes", [])
    view["fixed_overhang"] = geometry.get("fixed_overhang", [])


def read_views(source: Path) -> Row:
    snap = _load_snapshot(source)
    b, geometry = _board_view(source)
    mismatched = bool(b.get("archive_sha256") and b["archive_sha256"] != snap.archive_sha256)
    if geometry is not None and mismatched:
        raise ValueError("读取归档时内容发生变化，请重新载入")
    pcb = next(doc for doc in snap.documents if doc.uuid == b["pcb_doc_uuid"])
    board = str(_meta(pcb).get("board") or "")
    board_name = next(
        (str(_meta(doc).get("title") or board) for doc in snap.documents if doc.uuid == board),
        board,
    )
    sheets = {o.page for o in snap.owners if o.board == board}
    symbols = _symbols(snap)
    circuit = _circuit(snap, allow_dangling_line_groups=True).partitions()
    names = {part["des"]: part["mpn"] or part["val"] for part in b["components"]}
    modules: dict[str, str] = {}
    views: list[Row] = []
    issues: list[Row] = []
    for page in _pages(snap):
        if page.document.uuid not in sheets:
            continue
        vid = "sch:" + page.document.uuid
        title = str(_meta(page.document).get("title") or vid)
        wires: list[Row] = []
        frames = []
        labels: list[Row] = []
        components: list[Row] = []
        nets = {
            str(r.data.get("parentId")): r.data.get("value")
            for r in page.document.records
            if r.kind == "ATTR" and r.data.get("key") == "NET"
        }
        for r in page.document.records:
            d: Any = r.data
            sy = 1 if d.get("yAxisDirection") == "up" else -1
            if r.kind == "LINE" and d.get("lineGroup"):
                wires.append(
                    dict(
                        points=[[d["startX"], sy * d["startY"]], [d["endX"], sy * d["endY"]]],
                        net=nets.get(str(d["lineGroup"])) or "",
                    )
                )
            elif r.kind == "RECT" and "dotX1" in d:
                frames.append(
                    bounds([[d["dotX1"], sy * d["dotY1"]], [d["dotX2"], sy * d["dotY2"]]])
                )
            elif r.kind == "TEXT" and d.get("value"):
                labels.append(
                    dict(text=d["value"], x=d["x"], y=sy * d["y"], size=d.get("fontSize") or 10)
                )
        for inst in page.instances:
            ref = inst.designator
            if not ref:
                continue
            d = inst.source.data
            sy = 1 if d.get("yAxisDirection") == "up" else -1
            x, y = d["x"], sy * d["y"]
            pose = dict(x=x, y=y, angle=float(d.get("rotation") or 0) % 360, side="Top")
            symbol = symbols.get(inst.symbol or "")
            pads = []
            box: list[float] = [x - 5, y - 5, x + 5, y + 5]
            if symbol:
                left, m, h, n = _body_box(inst, symbol)
                box = [left, min(-m, -n), h, max(-m, -n)]
                for pin in _part_pins(_extract_symbol_pins(symbol), inst.part):
                    px, py, _ = native_pin(d, pin["source"])
                    num = str(pin["number"])
                    peers, connected, links = circuit.get((ref, num), (frozenset(), False, ()))
                    pads.append(
                        dict(
                            pin=num,
                            name=pin["name"],
                            x=px,
                            y=-py,
                            w=2,
                            h=2,
                            net=" / ".join(links),
                            connected=connected,
                            peers=[f"{a}.{z}" for a, z in sorted(peers) if a != ref or z != num],
                        )
                    )
            fixed = bool(d.get("locked") or not symbol)
            group = title
            for x0, y0, x1, y1 in frames:
                if x0 <= x <= x1 and y0 <= y <= y1:
                    texts = [v for v in labels if x0 <= v["x"] <= x1 and y0 <= v["y"] <= y1]
                    if texts:
                        group = str(max(texts, key=lambda t: t["y"])["text"])
                    break
            modules[ref] = group
            components.append(
                dict(
                    id=vid + ":" + inst.source.local_id,
                    uid=inst.uid,
                    symbol=dict(lines=symbol_lines(inst, symbol) if symbol else []),
                    ref=ref,
                    name=names.get(ref, ""),
                    module=group,
                    box=box,
                    pads=pads,
                    locked=fixed,
                    fixed=fixed,
                    base=pose,
                    **pose,
                )
            )
        points = [xy for wire in wires for xy in wire["points"]] + [
            p for box in frames + [c["box"] for c in components] for p in (box[:2], box[2:])
        ]
        views.append(
            dict(
                id=vid,
                name=title,
                bbox=bounds(points),
                unit="10mil",
                components=components,
                wires=wires,
                frames=frames,
                labels=labels,
            )
        )
    parts = []
    routed = any(b.get("routing_summary", {}).values())
    for part in b["components"]:
        x, y, ang = part["x"], part["y"], part["ang"]
        ref = part["des"]
        pid = "pcb:" + str(part["pid"])
        pose = dict(x=x, y=y, angle=ang % 360, side=part["side"])
        pads = []
        for pad in part["pads"]:
            dx, dy = rot_pt(pad["x"], pad["y"], ang)
            num = str(pad.get("num") or "")
            net = str(pad.get("net") or "")
            pads.append(
                dict(
                    id=pad.get("id"),
                    pin=num,
                    x=x + dx,
                    y=y + dy,
                    w=pad["w"],
                    h=pad["h"],
                    net=net,
                    shape=pad.get("shape"),
                    through=bool(pad.get("through_hole")),
                    angle=ang + float(pad.get("pad_angle") or 0),
                )
            )
            key = (ref, num)
            if key in circuit:
                _, connected, links = circuit[key]
                if (
                    len(links) > 1
                    or (links and net.upper() != links[0].upper())
                    or (net and not connected)
                ):
                    issues.append(
                        dict(
                            view="pcb",
                            ids=[pid],
                            text=f"{ref}.{num} 图板网络待核",
                            reason=f"焊盘 {net or '无网'}，图纸 {' / '.join(links) or '无明确网标'}",
                        )
                    )
        fixed = bool(
            part.get("locked")
            or routed
            or not part["fp_verified"]
            or ref in b.get("fixed_overhang", [])
        )
        parts.append(
            dict(
                id=pid,
                uid=part["uid"],
                ref=ref,
                name=names[ref],
                value=part["val"],
                module=modules.get(ref, "未分组"),
                fp_box=world_bbox(part["bbox"], x, y, ang),
                box=world_bbox(part.get("body_bbox") or part["bbox"], x, y, ang),
                pads=pads,
                locked=fixed,
                fixed=fixed,
                base=pose,
                **pose,
            )
        )
    outline = b["outline"]
    polygon = outline.get("polygon_mil") or []
    if not polygon:
        issues.append(
            dict(view="pcb", ids=[], text="缺少板框", reason="仅按器件范围显示，未核验机械边界。")
        )
    if source.suffix.lower() == ".eprj3":
        import json

        info = json.loads(source.read_text("utf-8-sig"))
        board_name = (
            info.get("profile", {}).get("boards", {}).get(board, {}).get("title") or board_name
        )
    views.insert(
        0,
        dict(
            id="pcb",
            name="PCB",
            bbox=bounds(
                list(polygon) or [pt for c in parts for pt in (c["box"][:2], c["box"][2:])]
            ),
            outline=polygon,
            radius=outline.get("corner_radius_mil"),
            unit="mil",
            components=parts,
            wires=[],
        ),
    )
    if geometry is not None:
        _project_view(views[0], geometry)
        if b.get("source_routing_summary"):
            count = b["source_routing_summary"]["pours"]
            views[0]["orphan_pour_count"] = count
            issues.append(
                dict(
                    view="pcb",
                    ids=[],
                    text="历史覆铜结果待核",
                    reason=f"{count} 条覆铜结果已无所属边框，仅在离线试布中排除，归档未改动。",
                )
            )
        if b.get("fixed_overhang"):
            ids = [c["id"] for c in parts if c["ref"] in b["fixed_overhang"]]
            issues.append(
                dict(
                    view="pcb",
                    ids=ids,
                    text="原位本体外伸，已固定",
                    reason="、".join(b["fixed_overhang"]) + " 的焊盘均在板内，仍需核对机械空间。",
                )
            )
    from .archive_copper import archive_copper
    from .power_review import power_review
    from .stackup import stackup

    layers_info = stackup(source, snapshot=snap)
    views[0]["copper_stack"] = layers_info["layers"]
    power = power_review(b, source, views)
    if mismatched:
        issues.append(
            dict(
                view="pcb",
                ids=[],
                text="归档摘要变化",
                reason="未叠加不同版本铜面，请刷新后再核对。",
            )
        )
        for part in parts:
            part["fixed"] = True
    elif routed or b.get("standalone_pads"):
        copper = archive_copper(pcb, b, layers_info, power)
        views[0]["copper"] = copper
        views[0]["standalone_pads"] = copper["pads"]
        if routed:
            issues.append(
                dict(
                    view="pcb",
                    ids=[],
                    text="板上已有布线或铜皮",
                    reason=(
                        "原位只读，可按物理层查看归档铜形和批注。"
                        if copper["layers"]
                        else "铜层未核实，保留原位，允许批注。"
                    ),
                )
            )
        for key, point in b.get("logical_pins", {}).items():
            if point["conflict"]:
                issues.append(
                    dict(
                        view="pcb",
                        ids=[],
                        text=f"{key} 铜盘连接冲突",
                        reason="同号焊盘的网络或身份不一致，未合并成逻辑脚。",
                    )
                )
    return dict(
        project=source.stem,
        power=power,
        stackup=layers_info,
        board=board_name,
        board_id=board,
        pcb_id=pcb.uuid,
        review_pairs=review_pairs(b, parts),
        views=views,
        issues=issues,
        baseline=snap.archive_sha256,
    )
