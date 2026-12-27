"""ECO 只为本轮新增器件画分区。既有图元只读，无法确认净空时保留原图。"""

from __future__ import annotations

from typing import Any

from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.schematic_frames import (
    NATIVE_DRAW_FRAMES_JS,
    extract_sheet_title_blocks,
)
from eda_agent.eda_adapter.synthesis_frames import (
    NATIVE_SYNTHESIS_SHEET_JS,
    build_synthesis_frames,
)

Row = dict[str, Any]


def plan_added_frames(blueprint: Row, spec: Row) -> list[Row]:
    """沿用新建电路的分组和标注。显式框也必须含有新增件。"""
    if not blueprint.get("components") or spec.get("draw_section_frames") is False:
        return []
    add = spec.get("add_subcircuit") or spec.get("add_blueprint") or {}
    # 不接受用户给定的图纸边界，优先读活动页，必要时取同页归档。
    options = {
        k: v for k, v in spec.items() if k.startswith("frame_") or k in ("sections", "frames")
    }
    frames = build_synthesis_frames(blueprint, {**options, **add, "title_blocks": []})
    for frame in frames:
        if frame["mode"] == "explicit":
            frame["members"] = [
                c["designator"]
                for c in blueprint["components"]
                if frame["x1"] <= c["x_10mil"] <= frame["x2"]
                and frame["y1"] <= c["y_10mil"] <= frame["y2"]
            ]
    return [frame for frame in frames if frame.get("members")]


def archived_sheets(source: SchematicSnapshot) -> dict[str, Row]:
    """按原生页 ID 匹配，避免多页工程借用其他图纸的内框或网标。"""
    result: dict[str, Row] = {}
    for sheet in source.sheets:
        blocks = extract_sheet_title_blocks(sheet)
        result[sheet.document.uuid] = dict(
            interior=blocks[0]["interior_box"] if len(blocks) == 1 else None,
            titleIds=[block["primitive_id"] for block in blocks],
            existingIds=[
                r.local_id for r in sheet.document.records if r.kind in ("COMPONENT", "WIRE")
            ],
        )
    return result


_READ_ECO_GEOMETRY_JS = """
// 在源数据同步、目标页激活后按现场图元判定净空。只读取已有对象，绝不清框。
const drawEcoFrames = async () => {
    const pageName = targetPage.name;
    const skip = reason => ({
        drawn_frames:[], drawn_titles:[],
        skipped_frames:args.partitionFrames.map(fr=>({id:fr.id,reason}))
    });
    const verifyPage = async () => {
        const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
        check(doc?.uuid === targetPage.uuid && doc.documentType === 1 &&
              doc.parentProjectUuid === projectId, "ECO 分区目标页身份已改变");
    };
    await verifyPage();
    const source = args.archivedSheets[targetPage.uuid];
    if (!source) return skip("改前归档中找不到目标图页");
    if (source.titleIds.length > 1) return skip("同页图框不唯一");
    if (!eda.sch_PrimitiveComponent?.getAll || !eda.sch_PrimitiveRectangle?.getAll ||
        !eda.sch_PrimitiveRectangle?.create || !eda.sch_PrimitiveText?.create ||
        !eda.sch_PrimitiveText?.getAll || !eda.sch_PrimitiveAttribute?.getAll ||
        !eda.sch_PrimitiveWire?.getAll || !eda.sch_Primitive?.getPrimitivesBBox) {
        return skip("缺少原生图元读图或绘图接口");
    }
    args.protectedTitleBlockIds = source.titleIds;
    for (const fr of args.partitionFrames) fr.interior_box = source.interior;
    const boxes = [], memberBoxes = [];
    const existing = new Set(source.existingIds);
    const owner = new Map();
    for (const item of [...added, ...wired, ...flags]) {
        if (item.primitiveId && !existing.has(item.primitiveId)) owner.set(item.primitiveId, item.designator);
    }
    const box = (kind, des, x1, y1, x2, y2) => {
        if (![x1,y1,x2,y2].every(Number.isFinite)) throw new Error("图元坐标不完整");
        const bounds = {kind,des, x1:Math.min(x1,x2), y1:Math.min(y1,y2),
            x2:Math.max(x1,x2), y2:Math.max(y1,y2)};
        boxes.push(bounds);
        if (des) memberBoxes.push(bounds);
    };
    try {
        __SHEET__
        if (args.skippedSheetFrames?.length) return {drawn_frames:[],drawn_titles:[],
            skipped_frames:args.skippedSheetFrames};
        const sheetIds = new Set(args.protectedTitleBlockIds);
        const seen = new Set();
        for (const c of await eda.sch_PrimitiveComponent.getAll()) {
            const id = c.getState_PrimitiveId();
            if (sheetIds.has(id)) {seen.add(id); continue;}
            // 部分版本只返回新增网标的位置，须同时满足归档中不存在且网名、坐标相同。
            if (!existing.has(id) && !owner.has(id) && c.getState_ComponentType() === "netflag") {
                const f = flags.find(f=>f.x === c.getState_X() && f.y === c.getState_Y() &&
                    f.net === c.getState_Net());
                if (f) owner.set(id, f.designator);
            }
            const b = await eda.sch_Primitive.getPrimitivesBBox([id]);
            if (!b) return skip("无法读取器件边界");
            box("器件或网标",owner.get(id),b.minX,b.minY,b.maxX,b.maxY);
            if (owner.has(id) && owner.get(id) === c.getState_Designator()) seen.add(id);
        }
        if ([...sheetIds].some(id=>!seen.has(id)) || added.some(c=>!seen.has(c.primitiveId)))
            return skip("图框或新增器件与目标页不符");
        for (const w of await eda.sch_PrimitiveWire.getAll()) {
            const id = w.getState_PrimitiveId();
            const raw = w.getState_Line();
            const lines = raw.every(pt=>Array.isArray(pt) && pt.length===2) ? [raw.flat()] :
                Array.isArray(raw[0]) ? raw : [raw];
            if (!existing.has(id) && !owner.has(id) && lines.length === 1) {
                const addedWire = wired.find(t=>t.net === w.getState_Net() &&
                    lines[0].length === t.line.length && t.line.every((n,i)=>n === lines[0][i]));
                if (addedWire) owner.set(id,addedWire.designator);
            }
            for (const line of lines) {
                if (line.length < 4 || line.length % 2) return skip("原有导线坐标不完整");
                for (let k=0; k+3<line.length; k+=2)
                    box("导线",owner.get(id),line[k],line[k+1],line[k+2],line[k+3]);
            }
        }
        // 文本锚点对齐方式可变，按旋转角向两侧留足字宽。无锚点时必须读到原生边界。
        const textBox = async (obj,des,text) => {
            const x = obj.getState_X(), y = obj.getState_Y();
            if (![x,y].every(Number.isFinite)) {
                const b = await eda.sch_Primitive.getPrimitivesBBox([obj.getState_PrimitiveId()]);
                box("文字或标注",des,b.minX,b.minY,b.maxX,b.maxY);
                return;
            }
            const font = Number(obj.getState_FontSize() || 10);
            const lines = String(text).split(/\\r?\\n/);
            const w = Math.max(...lines.map(s=>[...s].reduce((a,ch)=>a+(ch.charCodeAt(0)>127?1:.75),0)),1)*font;
            const h = lines.length * font * 1.25;
            const rad = Number(obj.getState_Rotation() || 0)*Math.PI/180;
            const dx = w*Math.abs(Math.cos(rad)) + h*Math.abs(Math.sin(rad));
            const dy = h*Math.abs(Math.cos(rad)) + w*Math.abs(Math.sin(rad));
            box("文字或标注", des, x-dx, y-dy, x+dx, y+dy);
        };
        for (const t of await eda.sch_PrimitiveText.getAll()) await textBox(t,null,t.getState_Content());
        for (const a of await eda.sch_PrimitiveAttribute.getAll()) {
            const parent = a.getState_ParentPrimitiveId();
            const text = (a.getState_KeyVisible()?a.getState_Key():"") +
                (a.getState_ValueVisible()?a.getState_Value():"");
            if (text) await textBox(a,owner.get(parent),text);
        }
    } catch {
        return skip("无法确认现场图元范围");
    }
    // 公共绘图器在 padding 之外给标题留 22 单位，按 5 单位取整。
    // 多行说明先补足标题高度，显式框仅验算，不改动用户指定边界。
    const header = fr => fr.title ? Math.max(36, Number(fr.title_size || 0)*2)
        + 18*[fr.note,...(fr.notes || [])].filter(Boolean).length : 0;
    for (const fr of args.partitionFrames) {
        if (fr.mode === "by_members") fr.padding = Math.max(fr.padding, header(fr) - 22 + 3);
    }
    // 按公共绘图器最终裁切和退让后的实际矩形验算，防止标题压住新增器件。
    const validateFramePlacement = (fr, r) => {
        const reject = reason => {skippedFrames.push({id:fr.id,reason}); return false;};
        const members = new Set(fr.members);
        const inset = 4 + Number(fr.line_width || 2)/2;
        const top = Math.max(inset, header(fr));
        for (const b of boxes) {
            if (members.has(b.des)) {
                if (b.x1<r.x1+inset || b.x2>r.x2-inset || b.y1<r.y1+inset || b.y2>r.y2-top)
                    return reject("可用区域不足以容纳新增件及说明");
            } else if (b.x1<=r.x2+inset && b.x2>=r.x1-inset && b.y1<=r.y2+inset && b.y2>=r.y1-inset) {
                return reject("分区与其他" + b.kind + "重叠");
            }
        }
        return true;
    };
    await verifyPage();
    __DRAW__
    await verifyPage();
    check(titleBlockPreserved, "原生图框未能保留");
    return {drawn_frames:drawnFrames, drawn_titles:drawnTitles, skipped_frames:skippedFrames,
        title_block_preserved:titleBlockPreserved};
};
"""

NATIVE_ECO_FRAMES_JS = _READ_ECO_GEOMETRY_JS.replace(
    "__SHEET__", NATIVE_SYNTHESIS_SHEET_JS
).replace("__DRAW__", NATIVE_DRAW_FRAMES_JS)
