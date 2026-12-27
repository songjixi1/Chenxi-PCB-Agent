"""从新建子电路的已校验脚网、分组和位置规划原生非电气分区。"""

from __future__ import annotations

from collections import Counter
from itertools import pairwise
from typing import Any

from .schematic_frames import build_partition_frame_specs

Row = dict[str, Any]


def _line(text: object) -> str:
    return " ".join(str(text or "").split())


def _group(part: Row) -> str:
    for key in ("section", "module", "group", "channel"):
        value = part.get(key)
        if isinstance(value, dict):
            value = value.get("title") or value.get("name") or value.get("id")
        if isinstance(value, str | int) and str(value).strip():
            return _line(str(value))
    return ""


def _by_position(parts: list[Row]) -> list[list[Row]]:
    """仅在水平或垂直有明显留白时拆区，避免切开常规 160 单位的默认行列。"""
    pending = [parts]
    result: list[list[Row]] = []
    while pending:
        group = pending.pop()
        for axis in ("x_10mil", "y_10mil"):
            ordered = sorted(group, key=lambda p: p[axis])
            cut = next(
                (i for i, (a, b) in enumerate(pairwise(ordered), 1) if b[axis] - a[axis] >= 260),
                None,
            )
            if cut is not None:
                pending.extend((ordered[cut:], ordered[:cut]))
                break
        else:
            result.append(group)
    return result


def _note(parts: list[Row]) -> str:
    """优先展示实填参数和共同连接点，单件则直接列明引脚与网络。"""
    if len(parts) == 1:
        part = parts[0]
        pairs = [f"{pin}={net}" for pin, net in part["pins"].items()]
        if not pairs:
            detail = _line(part.get("value") or part.get("mpn")) or "未提供命名网络"
            return f"{part['designator']} {detail}"
        return " ".join([str(part["designator"]), *pairs[:4]]) + ("…" if len(pairs) > 4 else "")
    nets = Counter(net for p in parts for net in dict.fromkeys(p["pins"].values()))
    values = []
    for part in parts:
        value = _line(part.get("value") or part.get("mpn") or part.get("device_name"))
        if value:
            values.append(f"{part['designator']} {value}")
    shared = [net for net, count in nets.items() if count > 1]
    points = shared or list(nets)
    detail = " · ".join(values[:2] + points[: 3 - min(len(values), 2)])
    return detail or "、".join(str(p["designator"]) for p in parts[:5])


def build_synthesis_frames(blueprint: Row, frame_spec: Row | None = None) -> list[Row]:
    """原始输入仅提供框选项。器件、参数、网络和坐标全部取自预检结果。"""
    spec = {**blueprint, **(frame_spec or {})}
    if spec.get("draw_section_frames") is False:
        return []
    parts = {p["designator"]: p for p in blueprint["components"]}
    labels = {
        str(p.get("designator") or "").strip(): _group(p)
        for p in spec.get("components") or []
        if isinstance(p, dict)
    }
    groups: dict[str, list[Row]] = {}
    for des, part in parts.items():
        groups.setdefault(labels.get(des) or _group(part), []).append(part)

    sections: list[Row] = []
    if spec.get("sections") and not spec.get("frames"):
        for section in spec["sections"]:
            if not isinstance(section, dict) or not isinstance(section.get("members"), list):
                raise ValueError("新建图的每个分区需要用 members 列出位号")
            candidate_refs = dict.fromkeys(str(m).strip() for m in section["members"])
            members = [m for m in candidate_refs if m in parts]
            if members:
                sections.append({**section, "members": members})
    elif not spec.get("frames"):
        for label, group in groups.items():
            for sub in [group] if label else _by_position(group):
                sections.append(dict(title=label, members=[p["designator"] for p in sub]))

    name = _line(spec.get("frame_title") or blueprint.get("name"))
    if name == "新增子电路":
        name = ""

    def caption(section: Row, members: list[Row], single: bool) -> None:
        main = next((p for p in members if p.get("role")), members[0])
        default_title = _line(main.get("role")) or _line(
            f"{main['designator']} {main.get('value') or main.get('mpn') or ''}"
        )
        title = section.get("title") or section.get("id") or (single and name)
        section["title"] = _line(title or default_title)
        note = section.get("note") or section.get("description")
        if single and not note:
            note = spec.get("frame_note") or spec.get("note") or spec.get("description")
        section["note"] = _line(note or _note(members))

    for section in sections:
        caption(section, [parts[m] for m in section["members"]], len(sections) == 1)
    frames = build_partition_frame_specs(
        {**spec, "sections": sections}, title_blocks=spec.get("title_blocks")
    )
    for frame in frames:
        if frame["mode"] != "explicit":
            continue
        inside = [
            p
            for p in parts.values()
            if frame["x1"] <= p["x_10mil"] <= frame["x2"]
            and frame["y1"] <= p["y_10mil"] <= frame["y2"]
        ]
        if inside:
            # 显式框生成的内部编号不充当图面标题。
            view = dict(title=frame["title"], note=frame["note"])
            caption(view, inside, len(frames) == 1)
            frame.update(view)
    return frames


NATIVE_SYNTHESIS_SHEET_JS = """
// 激活目标页后才读取原生图纸，不套用其他图页的纸张大小和原点。
{
    const all = await eda.sch_PrimitiveComponent.getAll("sheet", false);
    const sheets = (all || []).filter(p=>!p.getState_Designator?.() &&
        (p.getState_ComponentType?.() ?? "sheet") === "sheet");
    const protectedIds = new Set(args.protectedTitleBlockIds || []);
    const boxes = [];
    for (const sheet of sheets || []) {
        const props = sheet.getState_OtherProperty?.() || {};
        const id = sheet.getState_PrimitiveId?.();
        if (id) protectedIds.add(String(id));
        const size = String(props["Page Size"] || props.Size || "").toUpperCase();
        const paper = {A4:[1170,825], A3:[1655,1170], A2:[2340,1655]}[size];
        const w = Number(props.Width) || paper?.[0];
        const h = Number(props.Height) || paper?.[1];
        const x = Number(sheet.getState_X?.() ?? NaN), y = Number(sheet.getState_Y?.() ?? NaN);
        const edge = Number(props["Blade Width"] ?? 10) + 15;
        if ([x,y,w,h,edge].every(Number.isFinite) && edge >= 15 && w > 2*edge && h > 2*edge) {
            boxes.push([x+edge, y+edge, x+w-edge, y+h-edge]);
        }
    }
    args.protectedTitleBlockIds = [...protectedIds];
    if (sheets.length === 1 && boxes.length === 1) {
        for (const fr of args.partitionFrames) fr.interior_box = boxes[0];
    } else if (sheets.length > 1 || (!all || sheets.length) && args.partitionFrames.some(f=>!f.interior_box)) {
        args.skippedSheetFrames = args.partitionFrames.map(f=>({id:f.id,reason:"目标页图框范围不明确"}));
        args.partitionFrames = [];
    }
}
"""
