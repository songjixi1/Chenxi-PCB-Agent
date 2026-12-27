"""原理图图框（Title Block）保护与原生功能分区黑色隔离框线/标题规划工具。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .schematic import Instance, SchematicSnapshot, Sheet

Row = dict[str, Any]

_TITLE_BLOCK_ATTR_KEYS = frozenset(
    {
        "Page Size",
        "Border",
        "Title Block",
        "Title Block Position",
        "@Schematic Name",
        "@Page Name",
        "@Project Name",
    }
)


def _num(val: object, default: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    try:
        return float(str(val))
    except (TypeError, ValueError):
        return default


def is_title_block_instance(inst: Instance) -> bool:
    """判断无位号图元是否为原理图图框/标题栏（Drawing Symbol），严禁误删或误拖移。"""
    if inst.designator:
        return False
    sym = str(inst.symbol or "")
    if sym.endswith("_sheet"):
        return True
    keys = {str(a.data.get("key") or "") for a in inst.attributes}
    if keys & _TITLE_BLOCK_ATTR_KEYS:
        return True
    return False


def extract_sheet_title_blocks(sheet: Sheet) -> list[Row]:
    """提取图页上全部原生图框/标题栏信息与内框安全坐标范围（10mil 坐标单位）。"""
    out: list[Row] = []
    for inst in sheet.instances:
        if not is_title_block_instance(inst):
            continue
        attrs = {str(a.data.get("key") or ""): a.data.get("value") for a in inst.attributes}
        x = _num(inst.source.data.get("x"), 0.0)
        y = _num(inst.source.data.get("y"), 0.0)
        if inst.source.data.get("yAxisDirection") == "down":
            y = -y
        w = _num(attrs.get("Width"), 0.0)
        h = _num(attrs.get("Height"), 0.0)
        blade = _num(attrs.get("Blade Width"), 10.0)
        size = str(attrs.get("Page Size") or attrs.get("Size") or "")
        if w <= 0 or h <= 0:
            size_defaults = {"A4": (1170.0, 825.0), "A3": (1655.0, 1170.0), "A2": (2340.0, 1655.0)}
            w, h = size_defaults.get(size.upper(), (1170.0, 825.0))
        out.append(
            dict(
                primitive_id=inst.source.local_id,
                symbol=inst.symbol or "",
                x=round(x, 4),
                y=round(y, 4),
                width=round(w, 4),
                height=round(h, 4),
                blade_width=round(blade, 4),
                page_size=size,
                interior_box=[
                    round(x + blade + 15.0, 2),
                    round(y + blade + 15.0, 2),
                    round(x + w - blade - 15.0, 2),
                    round(y + h - blade - 15.0, 2),
                ],
            )
        )
    return out


def verify_title_blocks_preserved(
    before_snap: SchematicSnapshot, after_snap: SchematicSnapshot
) -> Row:
    """独立重开核对：改前存在的每一张原理图图框（板框/标题栏）改后必须 100% 完好存在且未漂移。"""
    before_by_page: dict[str, list[Row]] = {}
    after_by_page: dict[str, list[Row]] = {}
    for sh in before_snap.sheets:
        before_by_page[sh.document.uuid] = extract_sheet_title_blocks(sh)
    for sh in after_snap.sheets:
        after_by_page[sh.document.uuid] = extract_sheet_title_blocks(sh)

    missing_pages: list[Row] = []
    drifted_pages: list[Row] = []
    for page_uuid, b_blocks in before_by_page.items():
        if not b_blocks:
            continue
        a_blocks = after_by_page.get(page_uuid, [])
        if len(a_blocks) < len(b_blocks):
            missing_pages.append(
                dict(page_uuid=page_uuid, before_count=len(b_blocks), after_count=len(a_blocks))
            )
            continue
        for bb in b_blocks:
            matched = [
                ab
                for ab in a_blocks
                if all(
                    ab[k] == bb[k]
                    for k in (
                        "primitive_id",
                        "symbol",
                        "x",
                        "y",
                        "width",
                        "height",
                        "blade_width",
                        "page_size",
                    )
                )
            ]
            if not matched:
                drifted_pages.append(dict(page_uuid=page_uuid, before=bb, after=a_blocks))
    preserved = not missing_pages and not drifted_pages
    return dict(
        preserved=preserved,
        before_total=sum(len(v) for v in before_by_page.values()),
        after_total=sum(len(v) for v in after_by_page.values()),
        missing_pages=missing_pages,
        drifted_pages=drifted_pages,
    )


def partition_frames(sheet: Sheet, prefixes: Sequence[str] = ()) -> list[Row]:
    """只识别原有分区框及配套标题。颜色相同的用户备注和手绘图形必须保留。"""
    records = sheet.document.records
    texts = [r for r in records if r.kind == "TEXT" and not r.data.get("locked")]
    found: list[Row] = []
    for rect in records:
        d = rect.data
        if rect.kind != "RECT" or d.get("locked"):
            continue
        if str(d.get("strokeColor")).lower() not in ("#000000", "#000", "black"):
            continue
        left, right = sorted((_num(d.get("dotX1")), _num(d.get("dotX2"))))
        sign = 1 if d.get("yAxisDirection") == "up" else -1
        bottom, top = sorted((sign * _num(d.get("dotY1")), sign * _num(d.get("dotY2"))))
        for item in texts:
            t = item.data
            x = _num(t.get("x"))
            y = _num(t.get("y")) * (1 if t.get("yAxisDirection") == "up" else -1)
            if (
                not left < x < right
                or abs(top - y - max(16, round(_num(t.get("fontSize")) * 1.1))) > 1
            ):
                continue
            known = str(t.get("color")).lower() == "#c00000" and t.get("fontWeight")
            if not known and not any(str(t.get("value")).startswith(p) for p in prefixes if p):
                continue
            ids = [item.local_id, rect.local_id]
            found.append(
                dict(
                    id=rect.local_id,
                    title=t.get("value"),
                    primitive_ids=ids,
                    title_x=x,
                    title_y=y,
                    title_id=item.local_id,
                    x1=left,
                    y1=bottom,
                    x2=right,
                    y2=top,
                )
            )
            for note in texts:
                n = note.data
                ny = _num(n.get("y")) * (1 if n.get("yAxisDirection") == "up" else -1)
                if (
                    str(n.get("color")).lower() == "#444444"
                    and left < _num(n.get("x")) < right
                    and (
                        abs(y - ny - max(13, round(_num(n.get("fontSize")) * 1.3))) <= 1
                        or (abs(y - ny - 20) <= 1 and ny > bottom)
                    )
                ):
                    ids.append(note.local_id)
                    found[-1]["note"] = n.get("value")
            break
    return found


def partition_primitive_ids(sheet: Sheet, prefixes: Sequence[str]) -> list[str]:
    return sorted(
        {pid for frame in partition_frames(sheet, prefixes) for pid in frame["primitive_ids"]}
    )


def build_partition_frame_specs(
    spec: Mapping[str, Any],
    *,
    fallback_sections: Sequence[Mapping[str, Any]] | None = None,
    title_blocks: Sequence[Mapping[str, Any]] | None = None,
) -> list[Row]:
    """根据用户/模型传入的 frames 或 sections 生成原生黑色分区隔离框线与标题绘制指令。

    - 若显式传入 `frames`：直接按给定矩形 `[x1, y1, x2, y2]` 与 `title` 绘制；
    - 若传入 `sections`（且 `draw_section_frames` 不为 False）：在真机脚本中按重摆后
      成员器件的真实画布包围盒动态计算精确矩形，自动外扩安全留白并裁切在图框内部。
    """
    if spec.get("draw_section_frames") is False:
        return []
    line_type_raw = str(spec.get("frame_line_type") or "solid").strip().lower()
    default_line_type = 1 if line_type_raw in ("dashed", "dash", "1") else 0
    default_color = str(spec.get("frame_color") or "#000000")
    default_width = float(spec.get("frame_line_width") or 2)
    default_padding = float(spec.get("frame_padding") or 45.0)
    # 0 表示按模块框宽高自适应字号（11~18），避免小模块标题过大顶框
    raw_default_fs = spec.get("frame_title_size")
    default_font_size = float(raw_default_fs) if raw_default_fs is not None else 0.0

    interior: list[float] | None = None
    if title_blocks:
        box = title_blocks[0].get("interior_box")
        if isinstance(box, list) and len(box) == 4:
            interior = [float(v) for v in box]

    frames_out: list[Row] = []
    explicit_frames = spec.get("frames")
    if isinstance(explicit_frames, list) and explicit_frames:
        for idx, fr in enumerate(explicit_frames):
            if not isinstance(fr, Mapping):
                continue
            if fr.get("x1") is None and fr.get("x") is not None and fr.get("width") is not None:
                x1 = _num(fr.get("x"))
                y1 = _num(fr.get("y"))
                x2 = x1 + _num(fr.get("width"))
                y2 = y1 + _num(fr.get("height"))
            else:
                x1 = _num(fr.get("x1", fr.get("min_x", fr.get("left"))))
                y1 = _num(fr.get("y1", fr.get("min_y", fr.get("bottom"))))
                x2 = _num(fr.get("x2", fr.get("max_x", fr.get("right"))))
                y2 = _num(fr.get("y2", fr.get("max_y", fr.get("top"))))
            if abs(x2 - x1) < 10.0 or abs(y2 - y1) < 10.0:
                continue
            lt = str(fr.get("line_type") or line_type_raw).strip().lower()
            frames_out.append(
                dict(
                    id=str(fr.get("id") or f"frame_{idx + 1}"),
                    title=str(fr.get("title") or "").strip(),
                    note=str(fr.get("note") or fr.get("description") or "").strip(),
                    notes=[str(n).strip() for n in fr.get("notes", []) if str(n).strip()]
                    if isinstance(fr.get("notes"), list)
                    else [],
                    mode="explicit",
                    x1=round(min(x1, x2), 2),
                    y1=round(min(y1, y2), 2),
                    x2=round(max(x1, x2), 2),
                    y2=round(max(y1, y2), 2),
                    color=str(fr.get("color") or default_color),
                    line_width=float(fr.get("line_width") or default_width),
                    line_type=1 if lt in ("dashed", "dash", "1") else 0,
                    title_size=float(fr["title_size"])
                    if fr.get("title_size") is not None
                    else default_font_size,
                    title_color=str(
                        fr.get("title_color") or spec.get("frame_title_color") or "#C00000"
                    ),
                    title_align=str(
                        fr.get("title_align") or spec.get("frame_title_align") or "center"
                    ),
                    interior_box=interior,
                )
            )
        return frames_out

    raw_sections = (
        spec.get("sections") if isinstance(spec.get("sections"), list) else fallback_sections
    )
    if not raw_sections:
        return []
    for idx, sec in enumerate(raw_sections):
        if not isinstance(sec, Mapping):
            continue
        members = [str(m).strip() for m in (sec.get("members") or []) if str(m).strip()]
        if not members:
            continue
        lt = str(sec.get("line_type") or line_type_raw).strip().lower()
        frames_out.append(
            dict(
                id=str(sec.get("id") or f"sec_{idx + 1}"),
                title=str(sec.get("title") or sec.get("id") or f"分区{idx + 1}").strip(),
                note=str(sec.get("note") or sec.get("description") or "").strip(),
                notes=[str(n).strip() for n in sec.get("notes", []) if str(n).strip()]
                if isinstance(sec.get("notes"), list)
                else [],
                mode="by_members",
                members=members,
                padding=float(sec.get("padding") or default_padding),
                color=str(sec.get("color") or default_color),
                line_width=float(sec.get("line_width") or default_width),
                line_type=1 if lt in ("dashed", "dash", "1") else default_line_type,
                title_size=float(sec["title_size"])
                if sec.get("title_size") is not None
                else default_font_size,
                title_color=str(
                    sec.get("title_color") or spec.get("frame_title_color") or "#C00000"
                ),
                title_align=str(
                    sec.get("title_align") or spec.get("frame_title_align") or "center"
                ),
                interior_box=interior,
            )
        )
    return frames_out


NATIVE_DRAW_FRAMES_JS = """
// 绘制原生功能分区黑色隔离框线与分区标题（纯非电气图形，绝不触碰图框与电气网表）
const drawnFrames = [];
const drawnTitles = [];
const skippedFrames = [];
const frameSpecs = Array.isArray(args.partitionFrames) ? args.partitionFrames : [];
if (args.clearExistingFrames && args.clearPrimitiveIds?.length) {
    const selected = new Set(args.clearPrimitiveIds);
    for (const api of [eda.sch_PrimitiveRectangle, eda.sch_PrimitiveText]) {
        for (const item of await api.getAll() || []) {
            const id = item.getState_PrimitiveId();
            if (!selected.has(String(id))) continue;
            check(!item.getState_PrimitiveLock?.(), "原分区标注明确锁定：" + id);
            check(await api.delete(id) !== false, "旧分区标注未能清理：" + id);
        }
    }
}
if (frameSpecs.length && (!eda.sch_PrimitiveRectangle?.create || !eda.sch_PrimitiveText?.create)) {
    skippedFrames.push(...frameSpecs.map(fr => ({id:fr.id,reason:"原生绘图接口不可用"})));
} else if (frameSpecs.length > 0) {
    // 保留用户矩形与前次原生分区，同一位置再次整理时不能叠画。
    const reserved = [];
    for (const shape of await eda.sch_PrimitiveRectangle.getAll?.() || []) {
        const x = Number(shape.getState_TopLeftX?.()), y = Number(shape.getState_TopLeftY?.());
        const w = Number(shape.getState_Width?.()), h = Number(shape.getState_Height?.());
        if (![x, y, w, h].every(Number.isFinite)) continue;
        const a = Number(shape.getState_Rotation?.() || 0) * Math.PI / 180;
        const corners = [[0,0],[w,0],[0,-h],[w,-h]];
        const xx = corners.map(([u,v])=>x+u*Math.cos(a)-v*Math.sin(a));
        const yy = corners.map(([u,v])=>y+u*Math.sin(a)+v*Math.cos(a));
        reserved.push({id:String(shape.getState_PrimitiveId?.() || ""),
            x1:Math.min(...xx), y1:Math.min(...yy), x2:Math.max(...xx), y2:Math.max(...yy)});
    }
    // 收集画布当前全部器件及其精确引脚范围，用于按成员自动计算外扩分区框
    const existingText = [];
    for (const t of await eda.sch_PrimitiveText.getAll?.() || []) {
        const x = Number(t.getState_X?.()), y = Number(t.getState_Y?.());
        if (Number.isFinite(x) && Number.isFinite(y)) existingText.push({x,y,id:String(t.getState_PrimitiveId?.() || "")});
    }
    const compBounds = new Map();
    const needPins = new Set(frameSpecs.flatMap(fr => fr.members || []));
    const liveAllComps = await eda.sch_PrimitiveComponent.getAll();
    for (const c of liveAllComps || []) {
        const des = String(c.getState_Designator?.() || "");
        if (!des) continue;
        const cx = Number(c.getState_X?.() ?? 0);
        const cy = Number(c.getState_Y?.() ?? 0);
        let minX = cx - 35, maxX = cx + 35, minY = cy - 30, maxY = cy + 30;
        if (!needPins.has(des)) {
            compBounds.set(des, { minX, maxX, minY, maxY });
            continue;
        }
        try {
            const cInfo = await eda.sch_SourcePrimitiveComponent.get({ projectId, schematicName, pageName, designator: des });
            if (cInfo && cInfo.ok && cInfo.value?.primitiveId) {
                const gRes = await eda.sch_SourcePin.getGeometry({ projectId, schematicName, pageName, primitiveId: cInfo.value.primitiveId });
                if (gRes && gRes.ok && Array.isArray(gRes.value) && gRes.value.length > 0) {
                    for (const p of gRes.value) {
                        const px = Number(p.x), py = Number(p.y);
                        if (Number.isFinite(px) && Number.isFinite(py)) {
                            minX = Math.min(minX, px - 25);
                            maxX = Math.max(maxX, px + 25);
                            minY = Math.min(minY, py - 25);
                            maxY = Math.max(maxY, py + 25);
                        }
                    }
                }
            }
        } catch {}
        compBounds.set(des, { minX, maxX, minY, maxY });
    }

    // 融合本轮绘出的直连导线与电源/地符号实际范围，使黑框完整包裹并避让连线与 NetFlag
    const compWirePad = new Map();
    const _expandComp = (des, px, py, m = 18) => {
        if (!des || !Number.isFinite(px) || !Number.isFinite(py)) return;
        const cur = compWirePad.get(des) || { minX: Infinity, maxX: -Infinity, minY: Infinity, maxY: -Infinity };
        cur.minX = Math.min(cur.minX, px - m);
        cur.maxX = Math.max(cur.maxX, px + m);
        cur.minY = Math.min(cur.minY, py - m);
        cur.maxY = Math.max(cur.maxY, py + m);
        compWirePad.set(des, cur);
    };
    if (typeof memberBoxes !== "undefined") for (const b of memberBoxes) {
        _expandComp(b.des,b.x1,b.y1,0);
        _expandComp(b.des,b.x2,b.y2,0);
    }
    if (typeof wired !== "undefined" && Array.isArray(wired)) {
        for (const w of wired) {
            const pts = Array.isArray(w.line) ? w.line : [];
            for (let k = 0; k + 1 < pts.length; k += 2) _expandComp(w.designator, Number(pts[k]), Number(pts[k + 1]), 16);
        }
    }
    if (typeof flags !== "undefined" && Array.isArray(flags)) {
        for (const f of flags) _expandComp(f.designator, Number(f.x), Number(f.y), 24);
    }
    // 仅统计本分区内部导线（起止两点均属同分区）的范围，避免跨区直连导线把两个相邻分区黑框拉扯重叠
    const directWiresSafe = (typeof directWiredList !== "undefined" && Array.isArray(directWiredList)) ? directWiredList : [];

    // 先计算全部待绘黑框候选，再执行标题栏避让与相邻黑框防重叠消解
    const resolvedFrames = [];
    for (const fr of frameSpecs) {
        let x1, y1, x2, y2, innerX1, innerY1, innerX2, innerY2;
        if (fr.mode === "explicit") {
            x1 = Number(fr.x1); y1 = Number(fr.y1);
            x2 = Number(fr.x2); y2 = Number(fr.y2);
            innerX1 = x1 + 10; innerY1 = y1 + 10; innerX2 = x2 - 10; innerY2 = y2 - 10;
        } else {
            const pad = Number(fr.padding || 28);
            const memberSet = new Set((fr.members || []).map(String));
            let bx1 = Infinity, by1 = Infinity, bx2 = -Infinity, by2 = -Infinity;
            for (const m of memberSet) {
                const b = compBounds.get(m);
                if (b) {
                    bx1 = Math.min(bx1, b.minX);
                    by1 = Math.min(by1, b.minY);
                    bx2 = Math.max(bx2, b.maxX);
                    by2 = Math.max(by2, b.maxY);
                }
                const wb = compWirePad.get(m);
                if (wb) {
                    bx1 = Math.min(bx1, wb.minX);
                    by1 = Math.min(by1, wb.minY);
                    bx2 = Math.max(bx2, wb.maxX);
                    by2 = Math.max(by2, wb.maxY);
                }
            }
            for (const dw of directWiresSafe) {
                const dFrom = String(dw.from || "").split(".")[0];
                const dTo = String(dw.to || "").split(".")[0];
                if (memberSet.has(dFrom) && memberSet.has(dTo)) {
                    const pts = Array.isArray(dw.points) ? dw.points : [];
                    for (let k = 0; k + 1 < pts.length; k += 2) {
                        const px = Number(pts[k]), py = Number(pts[k + 1]);
                        if (Number.isFinite(px) && Number.isFinite(py)) {
                            bx1 = Math.min(bx1, px - 10);
                            by1 = Math.min(by1, py - 10);
                            bx2 = Math.max(bx2, px + 10);
                            by2 = Math.max(by2, py + 10);
                        }
                    }
                }
            }
            if (!Number.isFinite(bx1)) {
                skippedFrames.push({id:fr.id, reason:"本页未找到分区成员"});
                continue;
            }
            innerX1 = bx1; innerY1 = by1; innerX2 = bx2; innerY2 = by2;
            x1 = Math.round((bx1 - pad) / 5) * 5;
            y1 = Math.round((by1 - pad) / 5) * 5;
            x2 = Math.round((bx2 + pad) / 5) * 5;
            y2 = Math.round((by2 + pad + 22) / 5) * 5; // 顶部预留分区标题清晰留白
        }
        // 严格裁切在原理图原生图框内框以内，并自动避让右下角标题栏禁区
        if (Array.isArray(fr.interior_box) && fr.interior_box.length === 4) {
            const [ix1, iy1, ix2, iy2] = fr.interior_box.map(Number);
            x1 = Math.max(ix1, Math.min(ix2 - 40, x1));
            x2 = Math.max(x1 + 40, Math.min(ix2, x2));
            y1 = Math.max(iy1, Math.min(iy2 - 40, y1));
            y2 = Math.max(y1 + 40, Math.min(iy2, y2));
            // 默认图纸实测标题栏宽约 700、高 180，按内框另留间距。
            const tbLeft = ix2 - 710;
            const tbTop = iy1 + 180;
            if (x2 > tbLeft && y1 < tbTop) {
                const trimTopY = tbTop + 5;
                const trimRightX = tbLeft - 5;
                if (y2 - trimTopY >= 80 && innerY1 >= trimTopY) {
                    y1 = Math.max(y1, trimTopY);
                } else if (trimRightX - x1 >= 80) {
                    x2 = Math.min(x2, trimRightX);
                } else {
                    y1 = Math.max(y1, trimTopY);
                }
            }
        }
        resolvedFrames.push({ fr, x1, y1, x2, y2, innerX1, innerY1, innerX2, innerY2 });
    }

    // 仅对 by_members 动态框执行防重叠退让（explicit 网格铺满框允许共享边框线，与专业网格分区图一致！）
    const frameGap = 12;
    for (let i = 0; i < resolvedFrames.length; i++) {
        for (let j = i + 1; j < resolvedFrames.length; j++) {
            const A = resolvedFrames[i], B = resolvedFrames[j];
            if (A.fr.mode === "explicit" && B.fr.mode === "explicit") continue;
            const ox = Math.min(A.x2, B.x2) - Math.max(A.x1, B.x1);
            const oy = Math.min(A.y2, B.y2) - Math.max(A.y1, B.y1);
            if (ox > -frameGap && oy > -frameGap) {
                const acx = (A.innerX1 + A.innerX2) / 2, bcx = (B.innerX1 + B.innerX2) / 2;
                const acy = (A.innerY1 + A.innerY2) / 2, bcy = (B.innerY1 + B.innerY2) / 2;
                if (ox <= oy) {
                    const left = acx <= bcx ? A : B;
                    const right = acx <= bcx ? B : A;
                    const mid = Math.round(((left.innerX2 + right.innerX1) / 2) / 5) * 5;
                    if (left.innerX2 < right.innerX1) {
                        left.x2 = Math.min(left.x2, Math.max(left.innerX2 + 4, mid - frameGap / 2));
                        right.x1 = Math.max(right.x1, Math.min(right.innerX1 - 4, mid + frameGap / 2));
                    }
                } else {
                    const low = acy <= bcy ? A : B;
                    const high = acy <= bcy ? B : A;
                    const mid = Math.round(((low.innerY2 + high.innerY1) / 2) / 5) * 5;
                    if (low.innerY2 < high.innerY1) {
                        low.y2 = Math.min(low.y2, Math.max(low.innerY2 + 4, mid - frameGap / 2));
                        high.y1 = Math.max(high.y1, Math.min(high.innerY1 - 4, mid + frameGap / 2));
                    }
                }
            }
        }
    }

    for (const item of resolvedFrames) {
        const { fr, x1, y1, x2, y2 } = item;
        const width = x2 - x1, height = y2 - y1;
        const noteLines = [fr.note, ...(fr.notes || [])].map(n => String(n || "").trim()).filter(Boolean);
        const header = fr.title ? 26 + 18 * noteLines.length : 0;
        if (width < 32 || height < header + 10 || (fr.mode !== "explicit" &&
            (x1 > item.innerX1 || x2 < item.innerX2 || y1 > item.innerY1 || y2 - header < item.innerY2))) {
            skippedFrames.push({id:fr.id, reason:"图框安全范围不足以容纳成员与标题说明"});
            continue;
        }
        if (fr.annotate_existing) {
            // 仅补缺失说明。旧框与标题保留原 ID，位置与可用空间必须仍与实读匹配。
            const same = reserved.some(b => b.id === fr.id &&
                [x1-b.x1,y1-b.y1,x2-b.x2,y2-b.y2].every(d=>Math.abs(d)<0.1));
            const textOk = existingText.some(p => p.id === fr.title_id &&
                Math.abs(p.x-fr.title_x)<0.1 && Math.abs(p.y-fr.title_y)<0.1);
            const ny = fr.title_y-20;
            const occupied = existingText.some(p => p.id !== fr.title_id && p.x>=x1 && p.x<=x2 && Math.abs(p.y-ny)<15)
                || [...compBounds.values(),...compWirePad.values()].some(b =>
                    b.maxX>x1 && b.minX<x2 && b.maxY>ny-10 && b.minY<ny+15);
            const units = Array.from(fr.note).reduce((u,c)=>u+(c.charCodeAt(0)>127?1:0.6),0);
            const size = Math.min(11,Math.floor((width-24)/Math.max(1,units)));
            if (!same || !textOk || occupied || ny-y1<10 || size<9 || !fr.note) {
                skippedFrames.push({id:fr.id,reason:"旧分区已变化或没有安全的说明位置"});
                continue;
            }
            const nx = x1+10;
            const label = await eda.sch_PrimitiveText.create(nx,ny,fr.note,0,"#444444",null,size,false,false,false);
            check(label,"旧分区补充说明失败：" + fr.id);
            drawnTitles.push({id:fr.id+"_note", title:fr.note, primitiveId:String(label.getState_PrimitiveId?.() || ""),
                x:nx,y:ny,fontSize:size,color:"#444444"});
            continue;
        }
        if (reserved.some(b => x1 < b.x2 && x2 > b.x1 && y1 < b.y2 && y2 > b.y1)) {
            skippedFrames.push({id:fr.id, reason:"已有图形或其他分区占用该位置"});
            continue;
        }
        if (existingText.some(p => p.x >= x1-4 && p.x <= x2+4 && p.y >= y1-6 && p.y <= y2+6)) {
            skippedFrames.push({id:fr.id, reason:"已有文字占用该位置"});
            continue;
        }
        if (fr.mode === "by_members" && [...compBounds].some(([ref,b]) =>
            !fr.members.includes(ref) && b.minX < x2 && b.maxX > x1 && b.minY < y2 && b.maxY > y1)) {
            skippedFrames.push({id:fr.id, reason:"分区内有其他器件"});
            continue;
        }
        if (typeof validateFramePlacement === "function" && !validateFramePlacement(fr, {x1,y1,x2,y2}, compBounds)) continue;
        reserved.push({x1,y1,x2,y2});
        const color = String(fr.color || "#000000");
        const lineWidth = Number(fr.line_width || 1.5);
        const lineType = Number(fr.line_type ?? 0);
        const rectObj = await eda.sch_PrimitiveRectangle.create(
            x1, y2, width, height, 0, 0, color, null, lineWidth, lineType, "None"
        );
        check(rectObj, "图页分区框创建失败：" + fr.id);
        if (rectObj) {
            drawnFrames.push({
                id: fr.id,
                title: fr.title || "",
                primitiveId: String(rectObj.getState_PrimitiveId?.() || ""),
                x1, y1, x2, y2, width, height, color, lineWidth, lineType
            });
        }
        if (fr.title) {
            let titleStr = String(fr.title);
            // 中文按 1.0 宽、ASCII 按 0.58 宽估算标题宽度，默认按模块框大小自适应字号（11~18）
            let charUnits = 0;
            for (const ch of titleStr) charUnits += (ch.charCodeAt(0) > 127 ? 1.0 : 0.58);
            const rawFs = Number(fr.title_size || 0);
            const autoFs = Math.max(11, Math.min(18, Math.floor(Math.min((width - 24) / Math.max(charUnits * 1.15, 6), height * 0.085))));
            const fontSize = rawFs > 0 ? Math.min(rawFs, Math.max(11, Math.floor((width - 20) / Math.max(charUnits * 1.05, 5)))) : autoFs;
            if (charUnits * fontSize > width - 20) {
                const full = titleStr;
                titleStr = "";
                charUnits = 1;
                for (const ch of full) {
                    const units = ch.charCodeAt(0) > 127 ? 1.0 : 0.58;
                    if ((charUnits + units) * fontSize > width - 20) break;
                    titleStr += ch;
                    charUnits += units;
                }
                titleStr += "…";
            }
            const titleColor = String(fr.title_color || "#C00000");
            const align = String(fr.title_align || "center");
            const estW = Math.min(width - 16, charUnits * fontSize * 0.95);
            const tx = align === "left" ? (x1 + 10) : Math.max(x1 + 8, Math.round(x1 + (width - estW) / 2));
            const ty = y2 - Math.max(16, Math.round(fontSize * 1.1));
            const txtObj = await eda.sch_PrimitiveText.create(
                tx, ty, titleStr, 0, titleColor, null, fontSize, true, false, false
            );
            check(txtObj, "分区标题创建失败：" + fr.id);
            if (txtObj) {
                drawnTitles.push({
                    id: fr.id,
                    title: titleStr,
                    primitiveId: String(txtObj.getState_PrimitiveId?.() || ""),
                    x: tx, y: ty, fontSize, color: titleColor
                });
            }
            // 可选模块功能注释（紧贴标题下方，灰黑色细体小字，清晰交代设计功能与参数）
            for (let i = 0; i < noteLines.length; i++) {
                let noteStr = noteLines[i];
                let noteUnits = 0;
                for (const ch of noteStr) noteUnits += (ch.charCodeAt(0) > 127 ? 1.0 : 0.56);
                const noteFs = Math.max(9, Math.min(12, Math.floor(Math.min(fontSize * 0.65, (width - 24) / Math.max(noteUnits * 1.05, 8)))));
                if (noteUnits * noteFs * 1.05 > width - 20) {
                    const full = noteStr;
                    noteStr = "";
                    noteUnits = 1;
                    for (const ch of full) {
                        const units = ch.charCodeAt(0) > 127 ? 1.0 : 0.56;
                        if ((noteUnits + units) * noteFs * 1.05 > width - 20) break;
                        noteStr += ch;
                        noteUnits += units;
                    }
                    noteStr += "…";
                }
                const estNoteW = Math.min(width - 16, noteUnits * noteFs * 0.92);
                const nx = align === "left" ? (x1 + 10) : Math.max(x1 + 8, Math.round(x1 + (width - estNoteW) / 2));
                const ny = ty - 20 - 18 * i;
                const noteObj = await eda.sch_PrimitiveText.create(
                    nx, ny, noteStr, 0, "#444444", null, noteFs, false, false, false
                );
                check(noteObj, "分区说明创建失败：" + fr.id);
                if (noteObj) {
                    drawnTitles.push({
                        id: fr.id + "_note" + (i || ""),
                        title: noteStr,
                        primitiveId: String(noteObj.getState_PrimitiveId?.() || ""),
                        x: nx, y: ny, fontSize: noteFs, color: "#444444"
                    });
                }
            }
        }
    }
}

// 强核验：确认所有原有原理图图框/标题栏完整保留、未被误删
const protectedTbIds = new Set((args.protectedTitleBlockIds || []).map(String));
let titleBlockPreserved = true;
if (protectedTbIds.size > 0) {
    const finalAll = await eda.sch_PrimitiveComponent.getAll();
    const presentIds = new Set((finalAll || []).map(p => String(p.getState_PrimitiveId?.() || "")));
    for (const tbId of protectedTbIds) {
        if (!presentIds.has(tbId)) {
            titleBlockPreserved = false;
            break;
        }
    }
}
"""
