"""从历史模块、底板快照和独立重开结果生成单文件复用对照页。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from html import escape
from pathlib import Path, PureWindowsPath
from typing import Any

from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.constraint_graph import component_box

Row = dict[str, Any]
Pose = tuple[float, float, float, str]
_COLORS = ("#36e0d0", "#ffbb54", "#aa9bff", "#fc8ead", "#71bbff", "#adce47")


def _name(value: object) -> str:
    return escape(PureWindowsPath(str(value or "")).name or "未记录")


def _pose(value: Any) -> Pose | None:
    if isinstance(value, Mapping):
        value = [value.get(k) for k in ("x", "y", "ang", "side")]
    if not isinstance(value, (list, tuple)) or len(value) < 4 or not value[3]:
        return None
    try:
        x, y, a = (float(n) for n in value[:3])
    except (TypeError, ValueError):
        return None
    if not all(map(math.isfinite, (x, y, a))):
        return None
    return x, y, a % 360, {"1": "Top", "2": "Bottom"}.get(str(value[3]), str(value[3]))


def _parts(board: Row) -> dict[str, Row]:
    return {p["des"]: p for p in board.get("components", []) if p.get("des")}


_PAD_LABELS = {
    "x": "中心 X",
    "y": "中心 Y",
    "layer_id": "焊盘层",
    "through_hole": "通孔",
    "hole_type": "孔型",
    "hole_w": "孔宽",
    "hole_h": "孔高",
    "shape": "铜形状",
    "copper_w": "铜宽",
    "copper_h": "铜高",
    "pad_angle": "焊盘角度",
}
_PAD_STATUS = {
    "PADS_MATCH": "已核焊盘参数一致",
    "SIZE_CHANGED": "焊盘或孔径尺寸变化",
    "PAD_GEOMETRY_CHANGED": "焊盘形状或角度变化",
    "MISSING_EVIDENCE": "缺少逐脚几何证据",
    "INCOMPATIBLE": "脚号、中心或安装方式不兼容",
}


def _pad_groups(part: Row) -> dict[str, list[Row]]:
    """同脚号可有多个焊盘，不能用后一个覆盖前一个。"""
    groups: dict[str, list[Row]] = {}
    for pad in part.get("pads") or []:
        key = pad.get("num")
        if key is None or not str(key).strip():
            return {}
        groups.setdefault(str(key), []).append(pad)
    # 局部 ID、取数顺序和网络名均不属于封装几何。
    for pads in groups.values():
        pads.sort(key=lambda p: tuple(str(p.get(k)) for k in _PAD_LABELS))
    return groups


def _field(pad: Row, key: str) -> Any:
    value = pad.get(key)
    if key == "through_hole":
        return value if isinstance(value, bool) else None
    if key in ("shape", "hole_type"):
        if key == "hole_type" and pad.get("through_hole") is False and not value:
            return ""
        return value if isinstance(value, str) and value.strip() else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if key == "pad_angle":
        return value % 360
    if key in ("copper_w", "copper_h") and value <= 0:
        return None
    if key in ("hole_w", "hole_h") and (value < 0 or (pad.get("through_hole") and not value)):
        return None
    return value


def _pad_review(old: Row, new: Row) -> Row:
    left, right = _pad_groups(old), _pad_groups(new)
    missing = (
        not left
        or not right
        or any(p.get("fp_verified") is False or p.get("fp_reference_conflict") for p in (old, new))
    )
    incompatible = False
    differences: list[Row] = []
    checked = 0
    max_delta = 0.0
    for pin in sorted(left.keys() | right.keys(), key=lambda k: (len(k), k)):
        before, after = left.get(pin, []), right.get(pin, [])
        if len(before) != len(after):
            incompatible |= bool(left and right)
            differences.append(dict(pin=pin, counts=[len(before), len(after)]))
            continue
        for i, (a, b) in enumerate(zip(before, after, strict=True), start=1):
            changed: Row = {}
            absent = []
            for key in _PAD_LABELS:
                v, w = _field(a, key), _field(b, key)
                if v is None or w is None:
                    absent.append(key)
                elif v != w and not (
                    isinstance(v, (int, float)) and math.isclose(v, w, rel_tol=0, abs_tol=1e-6)
                ):
                    changed[key] = [v, w]
            if not {"x", "y"}.intersection(absent):
                max_delta = max(max_delta, math.hypot(a["x"] - b["x"], a["y"] - b["y"]))
            if {"x", "y", "layer_id", "through_hole", "hole_type"}.intersection(changed):
                incompatible = True
            if (
                "pad_angle" in changed
                and a.get("through_hole")
                and a.get("hole_w") != a.get("hole_h")
            ):
                incompatible = True
            missing |= bool(absent)
            checked += 1
            if changed or absent:
                differences.append(dict(pin=pin, occurrence=i, changes=changed, missing=absent))
    shape_change = any(
        {"shape", "pad_angle"}.intersection(item.get("changes", {})) for item in differences
    )
    status = (
        "INCOMPATIBLE"
        if incompatible
        else "MISSING_EVIDENCE"
        if missing
        else "PAD_GEOMETRY_CHANGED"
        if shape_change
        else "SIZE_CHANGED"
        if differences
        else "PADS_MATCH"
    )
    summary = _PAD_STATUS[status]
    if incompatible:
        reasons = []
        for item in differences:
            changed = item.get("changes", {})
            if item.get("counts"):
                reason = "脚号或焊盘数量变化"
            elif {"x", "y"}.intersection(changed):
                reason = "焊盘中心漂移"
            elif {"through_hole", "layer_id"}.intersection(changed):
                reason = "安装方式或焊盘层变化"
            elif "hole_type" in changed:
                reason = "孔型变化"
            elif "pad_angle" in changed:
                reason = "孔方向变化"
            else:
                continue
            reasons.append(f"{item['pin']} 脚{reason}")
        summary += "（" + "、".join(reasons[:3]) + "）"
    return dict(
        status=status,
        summary=summary,
        pads_compared=checked,
        max_center_delta_mil=round(max_delta, 6) if checked and not missing else None,
        differences=differences,
    )


def footprint_review(source: Row, targets: dict[str, Row], mapping: Row) -> Row:
    """逐脚核对封装局部几何，位号、网名及整组平移旋转不参与比较。"""
    origins = _parts(source)
    parts = {}
    for old, new in mapping.items():
        origin, actual = origins.get(old, {}), targets.get(new, {})
        # 顶视图下跨面实例的局部焊盘已镜像。仅在比对副本中还原同面，实际板面由位姿核验。
        if origin.get("layer") in (1, 2) and actual.get("layer") == 3 - origin["layer"]:
            actual = geo.apply_component_pose(actual, 0.0, 0.0, 0.0, origin["layer"])
        parts[new] = dict(source=old, **_pad_review(origin, actual))
    blockers = [
        f"{ref} {row['summary']}"
        for ref, row in parts.items()
        if row["status"] in {"MISSING_EVIDENCE", "INCOMPATIBLE"}
    ]
    if not parts or len(parts) != len(mapping):
        blockers.append("来源和目标位号未能一一对应")
    return dict(
        parts=parts,
        blockers=blockers,
        warnings=[
            f"{ref} {row['summary']}，须复核新封装配合及间距"
            for ref, row in parts.items()
            if row["status"] in {"SIZE_CHANGED", "PAD_GEOMETRY_CHANGED"}
        ],
        scope="仅比较按脚号匹配的焊盘中心、层、孔型、尺寸、铜形状与角度。未验证独立机械孔、本体和插接配合。",
    )


def _footprint_table(review: Row) -> str:
    rows = []
    for ref, part in review["parts"].items():
        note = escape(part["summary"])
        delta = part["max_center_delta_mil"]
        if delta is not None:
            note += f" · 中心最大偏差 {delta:g} mil"
        if part["status"] == "PADS_MATCH":
            rows.append(
                f"<tr><th>{escape(ref)}</th><td>{part['pads_compared']} 脚</td><td>{note}</td></tr>"
            )
            continue
        if part["status"] in ("INCOMPATIBLE", "MISSING_EVIDENCE"):
            note += "，不能直接继承布局"
        else:
            note += "，请复核新封装配合及间距"
        rows.append(f'<tr class="warn"><th>{escape(ref)}</th><td colspan="2">{note}</td></tr>')
        for row in part["differences"]:
            fields = [f"{_PAD_LABELS[k]} {a} → {b}" for k, (a, b) in row.get("changes", {}).items()]
            if row.get("counts"):
                fields.append("焊盘数量 " + " → ".join(map(str, row["counts"])))
            if row.get("missing"):
                fields.append("缺少" + "、".join(_PAD_LABELS[k] for k in row["missing"]))
            rows.append(
                f"<tr><td></td><th>{escape(ref)}.{escape(row['pin'])}</th>"
                f"<td>{escape('　'.join(fields))}</td></tr>"
            )
    return (
        "<h3>封装逐脚复核</h3><p>尺寸单位为 mil，角度单位为度。"
        + escape(str(review["scope"]))
        + '</p><div class="scroll"><table><thead><tr><th>位号</th><th>脚号</th>'
        "<th>历史 → 重开实读</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def _outline(board: Row) -> list[list[list[float]]]:
    o = board.get("outline") or {}
    if o.get("polygon_mil"):
        return [o["polygon_mil"], *(o.get("holes_mil") or [])]
    if all(k in o for k in ("min_x", "max_x", "min_y", "max_y")):
        x, y, u, v = (o[k] for k in ("min_x", "min_y", "max_x", "max_y"))
        return [[[x, y], [u, y], [u, v], [x, v]]]
    return []


def _label(part: Row) -> tuple[geo.Box, float, float] | None:
    s = part.get("silkscreen") or {}
    if not s.get("visible") or s.get("x") is None or s.get("y") is None:
        return None
    size, angle = float(s.get("font_size") or 32), float(s.get("angle") or 0)
    bounds = geo.silkscreen_world_bbox(
        part["des"],
        s["x"],
        s["y"],
        angle,
        size,
        float(s.get("stroke_width") or 0),
        s.get("origin") or "LEFT_BOTTOM",
    )
    return bounds, size, angle


def _extent(parts: Row, outline: list[list[list[float]]]) -> geo.Box | None:
    boxes = [(x, y, x, y) for ring in outline for x, y in ring]
    for part in parts.values():
        if at := _pose(part):
            if part.get("bbox") or part.get("pads"):
                boxes.append(component_box(dict(part, pads=part.get("pads") or []), at[:3]))
            else:
                boxes.append((at[0], at[1], at[0], at[1]))
            if label := _label(part):
                boxes.append(label[0])
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _pad(p: Row, bottom: bool) -> str:
    x, y, angle = float(p["x"]), -float(p["y"]), -float(p.get("pad_angle") or 0)
    w, h = (float(p.get("copper_" + k) or p.get(k) or 0) for k in ("w", "h"))
    hw, hh = (float(p.get("hole_" + k) or 0) for k in ("w", "h"))
    hole = bool(hw or hh or p.get("through_hole") or p.get("layer_id") == 12)
    color = "#ffc66b" if hole else "#6fc5ff" if bottom else "#ff907f"
    radius = min(w, h) / 2 if p.get("shape") in ("ELLIPSE", "CIRCLE", "ROUND", "OVAL") else 0
    title = escape(f"{p.get('num', '')} · {p.get('net') or '无网络'}")
    return (
        f'<g transform="translate({x} {y}) rotate({angle})"><title>{title}</title>'
        f'<rect x="{-w / 2}" y="{-h / 2}" width="{w}" height="{h}" rx="{radius}" fill="{color}"/>'
        f'<ellipse rx="{hw / 2}" ry="{hh / 2}" fill="#0f2138"/></g>'
    )


def _svg(
    parts: Row,
    rings: list[list[list[float]]],
    colors: Row,
    bounds: geo.Box | None,
    width: float,
    title: str,
) -> str:
    if bounds is None:
        return '<div class="blank">缺少可用位姿或图板数据</div>'
    x0, y0, x1, y1 = bounds
    h = width * 0.62
    left, top = (x0 + x1 - width) / 2, (-y0 - y1 - h) / 2
    buf = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {h}" '
        f'role="img" aria-label="{escape(title)}">'
    ]
    if rings:
        path = "".join("M" + " ".join(f"{x},{-y}" for x, y in ring) + "Z" for ring in rings)
        buf.append(
            f'<path d="{path}" fill="#11354a" fill-rule="evenodd" stroke="#75cbdc" '
            'vector-effect="non-scaling-stroke"/>'
        )
    labels = []
    for ref in sorted(parts, key=lambda d: d in colors):
        p = parts[ref]
        at = _pose(p)
        if at is None:
            continue
        x, y, angle, side = at
        color = colors.get(ref, "#98adbf")
        opacity = 1 if ref in colors else 0.5
        buf.append(
            f'<g opacity="{opacity}" transform="translate({x} {-y}) rotate({-angle})">'
            f"<title>{escape(ref)} · {escape(side)} · {angle:g}°</title>"
        )
        box = p.get("bbox") or p.get("body_bbox")
        if box:
            xmin, ymin, xmax, ymax = box
            buf.append(
                f'<rect x="{xmin}" y="{-ymax}" width="{xmax - xmin}" height="{ymax - ymin}" fill="{color}" '
                f'fill-opacity=".22" stroke="{color}" stroke-width="1.6" '
                'vector-effect="non-scaling-stroke"/>'
            )
        else:
            buf.append(f'<circle r="{width * 0.009}" fill="{color}"/>')
        buf.extend(_pad(pad, side == "Bottom") for pad in p.get("pads") or [])
        buf.append("</g>")
        label = _label(p)
        if label:
            (xmin, ymin, xmax, ymax), size, rotation = label
            x, y = (xmin + xmax) / 2, (ymin + ymax) / 2
            style = 'fill="#fff"'
        else:
            size, rotation = width * 0.022, 0.0
            style = 'fill="#c2d3e8" font-style="italic"'
        labels.append(
            f'<text transform="translate({x} {-y}) rotate({-rotation})" '
            f'font-size="{size}" {style} opacity="{opacity}">{escape(ref)}</text>'
        )
    return "".join(buf + labels) + "</svg>"


def _pair(a: Row, b: Row, ca: Row, cb: Row, titles: tuple[str, str], whole: bool) -> str:
    rows = []
    width = 100.0
    for board, colors, title in zip((a, b), (ca, cb), titles, strict=True):
        parts = _parts(board)
        rings = _outline(board) if whole else []
        if not whole:
            parts = {ref: parts[ref] for ref in colors if ref in parts}
        bounds = _extent(parts, rings)
        if bounds:
            x, y, u, v = bounds
            width = max(width, (u - x) * 1.13, (v - y) * 1.13 / 0.62)
        count = sum(_pose(p) is not None for p in parts.values())
        n = f"{count} 件" if whole else f"{count}/{len(colors)} 件"
        rows.append((parts, rings, colors, bounds, title, n))
    return (
        '<div class="pair">'
        + "".join(
            f"<figure><figcaption>{title}<small>{n}</small></figcaption>"
            + _svg(parts, rings, colors, bounds, width, title)
            + "</figure>"
            for parts, rings, colors, bounds, title, n in rows
        )
        + "</div>"
    )


def _fmt(pose: Pose | None) -> str:
    if not pose:
        return "缺失"
    x, y, angle, side = pose
    face = {"Top": "顶", "Bottom": "底"}.get(side, escape(side))
    return f"{x:.3f}, {y:.3f} · {angle:g}° {face}"


def _module(r: Row, actual: Row, idx: int, color: str) -> str:
    mapping = r.get("source_to_target") or {}
    src = r.get("source_board") or {}
    original = _parts(src)
    received = _parts(actual)
    review = footprint_review(src, received, mapping)
    src_poses = r.get("source_poses") or {}
    dst_poses = r.get("target_poses") or {}
    missing = not mapping
    rows = []
    for old, new in mapping.items():
        base = _pose(src_poses.get(old)) or _pose(original.get(old))
        plan, real = _pose(dst_poses.get(new)), _pose(received.get(new))
        # 只有来源坐标时保留器件中心，绝不复制目标板焊盘充作源板。
        if base and not _pose(original.get(old)):
            original[old] = dict(des=old, x=base[0], y=base[1], ang=base[2], side=base[3])
        gap = "缺失"
        if not (base and plan and real):
            missing = True
        if real and plan:
            distance = math.dist(real[:2], plan[:2])
            delta = (real[2] - plan[2] + 180) % 360 - 180
            face = "同面" if real[3] == plan[3] else "异面"
            gap = f"{distance:.4f} · {delta:+.4f}° · {face}"
        rows.append(
            f"<tr><th>{escape(old)} → {escape(new)}</th><td>{_fmt(base)}</td>"
            f"<td>{_fmt(plan)}</td><td>{_fmt(real)}</td><td>{gap}</td></tr>"
        )
    verdict = "资料不全" if missing else "位姿通过" if r.get("passed") is True else "未通过"
    style = "ok" if verdict == "位姿通过" else "warn"
    caption = "来源布局" if src.get("components") else "来源中心点 · 无原板焊盘"
    local = _pair(
        dict(components=list(original.values())),
        actual,
        dict.fromkeys(mapping, color),
        dict.fromkeys(mapping.values(), color),
        (caption, "目标板 · 独立重开"),
        False,
    )
    table = "".join(rows) or '<tr><td colspan="5">没有器件映射，无法对照</td></tr>'
    return (
        f'<section id="m{idx}"><h2><i style="background:{color}"></i>{_name(r.get("name"))}'
        f'<span class="{style}">{verdict}</span></h2><p>来源　{_name(r.get("source"))}</p>'
        f'{local}<div class="scroll"><table><thead><tr><th>器件映射</th><th>历史位姿</th>'
        f"<th>目标计划</th><th>重开实读</th><th>偏差 · XY / 角度 / 板面</th></tr></thead>"
        f"<tbody>{table}</tbody></table></div>{_footprint_table(review)}</section>"
    )


_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eef4fc;color:#17243a;font:15px/1.6
"Segoe UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1480px;margin:auto;padding:30px 3vw}header,section{background:white;
border-radius:18px;padding:22px 24px;margin-bottom:20px;box-shadow:0 4px 22px #264e8110}
h1,h2,p,figure{margin:0}h1{font-size:28px}h2{font-size:21px}p,small{color:#526985}
nav{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}a{color:#214c85;background:#edf5ff;
text-decoration:none;padding:6px 14px;border-radius:12px}a:hover{background:#d7e9ff}
i{display:inline-block;width:12px;height:12px;border-radius:4px;margin-right:8px}
h2 span{float:right;border-radius:20px;font-size:14px;padding:4px 12px}
.ok{background:#e6f6ee;color:#157348}.warn{background:#fff0e4;color:#9b4810}
.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin:14px 0}
figcaption{font-weight:600;padding:0 4px 7px}small{float:right;font-weight:400}
svg,.blank{width:100%;display:block;border-radius:12px;background:#10233a}
.blank{aspect-ratio:1.61;display:grid;place-items:center;color:#bed4f0}
svg text{paint-order:stroke;stroke-width:.16em;stroke:#0d2238;text-anchor:middle;
dominant-baseline:central;font-family:Consolas,monospace}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{text-align:left;padding:10px;white-space:nowrap;border-bottom:1px solid #e4edf7}
thead{background:#f2f7fe;color:#49617c}tbody tr:hover{background:#f7fbff}
@media(max-width:760px){.pair{grid-template-columns:1fr}section{padding:14px}}
@media print{section{break-inside:avoid}main{padding:0}table{font-size:10px}}
"""


def write_comparison(run: Path, board_after: Row, reports: list[Row]) -> Path:
    """只画历史输入与实际重开结果；不读取私有路径或以计划坐标替代实读。"""
    links = []
    modules = []
    sources: dict[str, tuple[Row, Row, Row]] = {}
    for i, r in enumerate(reports, start=1):
        color = _COLORS[(i - 1) % len(_COLORS)]
        src = r.get("source_board") or {}
        group = str(src.get("archive_sha256") or src.get("project_uuid") or r.get("source") or i)
        _, origins, destinations = sources.setdefault(group, (src, {}, {}))
        for old, new in (r.get("source_to_target") or {}).items():
            origins[old] = destinations[new] = color
        links.append(
            f'<a href="#m{i}"><i style="background:{color}"></i>{_name(r.get("name"))}</a>'
        )
        modules.append(_module(r, board_after, i, color))

    boards = []
    for src, origins, destinations in sources.values() or [({}, {}, {})]:
        before = _name(src.get("project_name")) if src else "缺少原板数据"
        after = _name(board_after.get("project_name"))
        pair = _pair(
            src,
            board_after,
            origins,
            destinations,
            (f"历史底板 · {before}", f"目标实读 · {after}"),
            True,
        )
        boards.append(
            "<section><h2>整板定位</h2><p>彩色框对应下方模块，其他器件淡显。"
            "只对照器件布局，不复用历史走线、过孔或铺铜。</p>"
            f"{pair}<p>橙红为顶层焊盘，浅蓝为底层，金色为通孔。白字按可见位号位置投影，"
            "灰色斜体仅作检索标识。焊盘和外框为几何示意，不能代替制造层检查。</p></section>"
        )
    html = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'\"><title>历史模块复用对照</title>"
        f"<style>{_STYLE}</style><main><header><h1>历史模块复用对照</h1>"
        "<p>同组左右等比例，均按顶视图。表格为 X、Y（mil）、角度和板面，偏差对比计划与实读。"
        "位姿结果不代表电气验证通过。</p>"
        f"<nav>{''.join(links) or '没有可核对的模块'}</nav></header>"
        + "".join(boards + modules)
        + "</main></html>"
    )
    path = run / "reuse-comparison.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path
