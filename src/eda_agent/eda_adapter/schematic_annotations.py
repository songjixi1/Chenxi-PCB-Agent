"""整理原理图时复用新建与改版的分区说明，并核对原生回读。"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from .cbb_sch_layout import _circuit, _meta
from .schematic import SchematicSnapshot, Sheet
from .schematic_frames import extract_sheet_title_blocks, partition_frames
from .synthesis_frames import build_synthesis_frames

Row = dict[str, Any]


def page_frames(
    snapshot: SchematicSnapshot, page: Sheet, spec: Row, regions: list[Row] | None = None
) -> list[Row]:
    """优先采用明确的分区和说明。无指定时沿用原组，按实际位置留白分隔。"""
    if spec.get("draw_section_frames") is False:
        return []
    existing = [] if spec.get("clear_existing_frames") else partition_frames(page)
    if spec.get("frames") or regions or spec.get("sections"):
        existing = []
    groups = {
        r.local_id: str(r.data.get("title") or "")
        for r in page.document.records
        if r.kind == "GROUP"
    }
    pins: dict[str, dict[str, str]] = defaultdict(dict)
    partitions = _circuit(snapshot, allow_dangling_line_groups=True).partitions()
    for (des, pin), (_, connected, names) in sorted(partitions.items()):
        if connected and len(names) == 1:
            pins[des][str(pin)] = str(next(iter(names)))
    parts: list[Row] = []
    for inst in page.instances:
        ref = inst.designator
        if not ref:
            continue
        data: Row = dict(inst.source.data)
        pose = (spec.get("placements") or {}).get(ref) or {}
        x = float(pose.get("x", data.get("x")) or 0)
        y = float(
            pose.get("y", data.get("y", 0) * (1 if data.get("yAxisDirection") == "up" else -1))
        )
        if any(f["x1"] <= x <= f["x2"] and f["y1"] <= y <= f["y2"] for f in existing):
            continue
        fields = {a.data.get("key"): a.data.get("value") for a in inst.attributes}
        value = fields.get("Value") or fields.get("Manufacturer Part")
        parts.append(
            dict(
                designator=ref,
                pins=pins[ref],
                x_10mil=x,
                y_10mil=y,
                group=groups.get(str(data.get("groupId") or "")),
                value=value,
                role=f"{ref}  {value}" if value else ref,
            )
        )
    opts = {**spec, "components": parts, "title_blocks": extract_sheet_title_blocks(page)}
    if regions:
        original = {tuple(sorted(s.get("members", []))): s for s in spec.get("sections") or []}
        opts["sections"] = [{**r, **original.get(tuple(sorted(r["members"])), {})} for r in regions]
        by_ref = {p["designator"]: p for p in parts}
        for section in opts["sections"]:
            if section.get("role") == "AUTO_CLUSTER":
                refs = [d for d in section["members"] if d in by_ref]
                if refs:
                    main = max(refs, key=lambda d: len(by_ref[d]["pins"]))
                    section["title"] = by_ref[main]["role"]
    result = build_synthesis_frames(
        dict(components=parts, name=str(_meta(page.document).get("title") or "")), opts
    )
    if spec.get("preserve_partition_layout"):
        by_id = {f["id"]: f for f in result}
        return [
            {**by_id[frame["id"]], **frame, "mode": "explicit", "annotate_existing": True}
            for frame in partition_frames(page)
            if frame["id"] in by_id and not frame.get("note")
        ]
    return result


def verify_drawings(receipt: Row) -> Row:
    """逐一按原生 ID、几何与正文核对本次绘制结果，区分避让跳过和重开丢失。"""
    from .schematic_organizer import _load_snapshot

    reply = receipt["invoke_reply"]
    frames = reply.get("drawnFrames") or reply.get("drawn_frames") or []
    titles = reply.get("drawnTitles") or reply.get("drawn_titles") or []
    skipped = reply.get("skippedFrames") or reply.get("skipped_frames") or []
    drift: list[str] = []
    if frames or titles:
        snap = _load_snapshot(Path(receipt["reopened_archive"]))
        records = {
            (r.kind, str(r.local_id)): r.data
            for sheet in snap.sheets
            for r in sheet.document.records
            if r.kind in ("TEXT", "RECT")
        }
        for item in [*frames, *titles]:
            kind = "TEXT" if "fontSize" in item else "RECT"
            data: Row = dict(records.get((kind, str(item["primitiveId"])), {}))
            sign = 1 if data.get("yAxisDirection") == "up" else -1
            if kind == "TEXT":
                actual = [data.get("x", 0), sign * data.get("y", 0)]
                target = [item["x"], item["y"]]
                matched = data.get("value") == item["title"]
            else:
                actual = [
                    *sorted([data.get("dotX1", 0), data.get("dotX2", 0)]),
                    *sorted([sign * data.get("dotY1", 0), sign * data.get("dotY2", 0)]),
                ]
                target = [item[k] for k in ("x1", "x2", "y1", "y2")]
                matched = bool(data)
            if not matched or any(abs(a - b) > 0.1 for a, b in zip(actual, target, strict=True)):
                drift.append(item["id"])
    return dict(
        verified=not drift,
        complete=not skipped and not drift,
        frames=len(frames),
        texts=len(titles),
        skipped=skipped,
        missing_or_changed=drift,
    )
