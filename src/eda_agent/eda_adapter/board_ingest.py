"""通用陌生工程 `.epro2` 只读导出与标准板级研究包提取（零芯片型号硬编码）。

复用 `eda_adapter.schematic.inspect_export` 无损解析 `.epro2` / `.epru` 容器：
- 仅用于只读采集，绝不修改任何源工程；
- 提取板框、全部库封装真实焊盘偏移与 fullBBox、全部器件位姿与属性、全部焊盘网表、
  既有走线/铺铜摘要，以及全部可见位号丝印（Designator ATTR）位姿与字号。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .board_copper import board_copper, logical_pins
from .capture import _read
from .client import Client, _blank_session, _scratch
from .schematic import SchematicSnapshot, inspect_export

_EXPORT_ONLY_JS = """
try {
    for (let i = 0; i < 24; i++) {
        try {
            const u = await eda.sys_Environment.getUserInfo();
            const ts = await eda.dmt_Team.getAllTeamsInfo();
            if (u?.uuid && ts?.some(t => t.uuid === u.uuid)) break;
        } catch {}
        await new Promise(r => setTimeout(r, 300));
    }
    const opened = await eda.dmt_Project.openProject(args.projectUuid);
    if (opened !== true) return { ok: false, stage: "打开工程失败" };
    if (await eda.dmt_Project.waitForReady(args.projectUuid, 15000) !== true) {
        return { ok: false, stage: "工程就绪超时" };
    }
    const info = await eda.dmt_Project.getCurrentProjectInfo();
    const file = await eda.sys_FileManager.getProjectFileByProjectUuid(
        args.projectUuid, undefined, undefined, "epro2"
    );
    if (!file || !file.size) return { ok: false, stage: "归档导出失败" };
    const bytes = new Uint8Array(await file.arrayBuffer());
    let encoded = "";
    for (let i = 0; i < bytes.length; i += 24576) {
        encoded += btoa(String.fromCharCode(...bytes.subarray(i, i + 24576)));
    }
    return {
        ok: true,
        name: info?.friendlyName || args.projectUuid,
        size: file.size,
        encoded
    };
} catch (e) {
    return { ok: false, stage: String(e) };
}
"""


def _rot_pt(x: float, y: float, ang_deg: float) -> tuple[float, float]:
    rad = math.radians(ang_deg)
    c, s = math.cos(rad), math.sin(rad)
    return (x * c - y * s, x * s + y * c)


def _norm_angle(deg: float) -> float:
    r = ((float(deg) % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-6 else round(r, 4)


def export_project_epro2(
    client: Client,
    root: Path,
    *,
    project_uuid: str,
    output_epro2: Path,
) -> tuple[Path, str]:
    """在隔离会话中只读导出指定工程的 `.epro2` 归档（不打开 PCB 文档，减少窗口锁冲突）。"""
    with (
        TemporaryDirectory(dir=_scratch(root), prefix="只读入库-") as td,
        _blank_session(client) as sess,
    ):
        res = _read(
            client,
            sess,
            Path(td) / "export_only.js",
            _EXPORT_ONLY_JS,
            {"projectUuid": project_uuid},
        )
    raw = base64.b64decode(str(res["encoded"]), validate=True)
    output_epro2.parent.mkdir(parents=True, exist_ok=True)
    output_epro2.write_bytes(raw)
    return output_epro2, str(res.get("name") or project_uuid)


def _pad_path_points(
    path: Any,
) -> tuple[list[tuple[float, float]], list[tuple[float, float, float]]]:
    """按路径命令解析图元，返回点和圆；禁止把 ARC 角度或半径当作坐标。

    EasyEDA 的 POLY/PATH 把命令与数值混排，例如 ``[x0, y0, "ARC", 90, x1, y1]``。
    旧实现过滤出全部数值后两两配对，会把 ARC 的角度 90 误当成 X 坐标，导致封装包围框
    被显著放大。这里保留命令语义：L 后是端点，ARC 后是角度再端点，CIRCLE 是圆心和半径。
    """
    points: list[tuple[float, float]] = []
    circles: list[tuple[float, float, float]] = []
    if not isinstance(path, list) or not path:
        return points, circles
    if all(isinstance(item, list) for item in path):
        for sub in path:
            sub_points, sub_circles = _pad_path_points(sub)
            points.extend(sub_points)
            circles.extend(sub_circles)
        return points, circles

    head = path[0]
    if head == "CIRCLE":
        nums = [float(v) for v in path[1:] if isinstance(v, (int, float))]
        if len(nums) >= 3:
            circles.append((nums[0], nums[1], nums[2]))
        return points, circles
    if head == "R":
        nums = [float(v) for v in path[1:] if isinstance(v, (int, float))]
        if len(nums) >= 4:
            x, y, width, height = nums[:4]
            points.extend([(x, y), (x + width, y), (x, y - height), (x + width, y - height)])
        return points, circles

    index = 0
    while index < len(path):
        token = path[index]
        if isinstance(token, (int, float)):
            if index + 1 < len(path) and isinstance(path[index + 1], (int, float)):
                points.append((float(token), float(path[index + 1])))
                index += 2
                continue
            index += 1
            continue
        if token == "ARC":
            # 角度只决定弧的扫向；包围盒按起止点计算，不把角度当成坐标。
            index += 2
            continue
        index += 1
    return points, circles


def _bounds_from_records(
    records: Any,
    *,
    kinds: set[str],
    layers: set[int] | None = None,
) -> tuple[list[float], list[float]]:
    xs: list[float] = []
    ys: list[float] = []
    for r in records:
        if r.deleted or r.kind not in kinds:
            continue
        d = r.data
        layer = int(d.get("layerId", 0) or 0)
        if layers is not None and layer not in layers:
            continue
        width = 0.0
        try:
            width = abs(float(d.get("width", d.get("strokeWidth", 0.0)) or 0.0))
        except Exception:
            width = 0.0
        half = width / 2.0
        for kx, ky in (("startX", "startY"), ("endX", "endY"), ("x", "y"), ("cx", "cy")):
            if kx in d and ky in d:
                try:
                    vx, vy = float(d[kx]), float(d[ky])
                    rad = abs(float(d.get("r", 0.0) or 0.0))
                    xs.extend([vx - rad - half, vx + rad + half])
                    ys.extend([vy - rad - half, vy + rad + half])
                except Exception:
                    pass
        path = d.get("path")
        points, circles = _pad_path_points(path)
        for vx, vy in points:
            xs.extend([vx - half, vx + half])
            ys.extend([vy - half, vy + half])
        for vx, vy, radius in circles:
            rad = abs(radius) + half
            xs.extend([vx - rad, vx + rad])
            ys.extend([vy - rad, vy + rad])
    return xs, ys


def _rotated_bounds(width: float, height: float, angle: float) -> tuple[float, float]:
    """绕中心旋转的矩形在封装坐标系中的投影尺寸。"""
    if angle % 90 == 0:
        return (height, width) if angle % 180 else (width, height)
    t = math.radians(angle)
    c, s = abs(math.cos(t)), abs(math.sin(t))
    return width * c + height * s, width * s + height * c


def _drill(data: Mapping[str, Any], mechanical: bool) -> tuple[float, float, str]:
    for hole in (data.get("slot"), data.get("hole"), data if mechanical else None):
        if not isinstance(hole, Mapping):
            continue
        diameter = float(hole.get("diameter") or 0) or 2 * float(
            hole.get("radius") or hole.get("r") or 0
        )
        w = float(hole.get("width") or diameter)
        h = float(hole.get("height") or diameter)
        if w > 0 or h > 0:
            return (
                max(0.0, w),
                max(0.0, h),
                str(hole.get("holeType") or ("SLOT" if hole is data.get("slot") else "ROUND")),
            )
    return 0.0, 0.0, ""


def _extract_fp_geom(fdoc: Any) -> dict[str, Any]:
    xs: list[float] = []
    ys: list[float] = []
    pad_xs: list[float] = []
    pad_ys: list[float] = []
    pads: list[dict[str, Any]] = []
    holes: list[dict[str, Any]] = []
    planar = True
    for r in fdoc.records:
        if r.deleted:
            continue
        d = r.data
        if r.kind in ("PAD", "HOLE"):
            mechanical = r.kind == "HOLE"
            px = float(d.get("centerX", d.get("x", d.get("cx"))) or 0)
            py = float(d.get("centerY", d.get("y", d.get("cy"))) or 0)
            # 经嘉立创 4.1.128 真实 Gerber GTL 核验：defaultPad.width/height 已按封装局部朝向定义，
            # 仅叠加 padAngle，不得再叠加 relativeAngle（否则会将大量 LCSC 焊盘错误多转 90°）。
            angle = float(d.get("padAngle", d.get("angle")) or 0)
            hw, hh, drill_type = _drill(d, mechanical)
            dw, dh = _rotated_bounds(hw or hh, hh or hw, angle)
            item = dict(
                id=r.local_id,
                x=px,
                y=py,
                hole_w=hw,
                hole_h=hh,
                hole_type=drill_type,
                pad_angle=angle,
            )
            if mechanical:
                if not (hw or hh):
                    continue
                planar = False
                holes.append(dict(item, through_hole=True, copper_layers=("Top", "Bottom")))
                pw, ph = dw, dh
            else:
                layer = int(d.get("layerId") or 1)
                through = layer == 12 or hw > 0 or hh > 0
                planar &= layer in (1, 2) and not through
                dp = d.get("defaultPad") or {}
                pad_type = str(dp.get("padType") or "RECT")
                if pad_type == "POLYGON" and isinstance(dp.get("path"), list):
                    poly_nums = [float(v) for v in dp["path"] if isinstance(v, (int, float))]
                    if len(poly_nums) >= 6:
                        poly_xs = poly_nums[0::2]
                        poly_ys = poly_nums[1::2]
                        px = (min(poly_xs) + max(poly_xs)) / 2.0
                        py = (min(poly_ys) + max(poly_ys)) / 2.0
                        w = max(1.0, max(poly_xs) - min(poly_xs))
                        h = max(1.0, max(poly_ys) - min(poly_ys))
                        item["x"] = px
                        item["y"] = py
                        item["pad_angle"] = 0.0
                        angle = 0.0
                    else:
                        w, h = float(dp.get("width") or 30), float(dp.get("height") or 30)
                else:
                    w, h = float(dp.get("width") or 30), float(dp.get("height") or 30)
                pw, ph = _rotated_bounds(w, h, angle)
                pw, ph = max(pw, dw), max(ph, dh)
                # 无编号圆形非金属化安装孔仍保留几何，图板比对时不能把回填的实体 ID 当脚号。
                if (
                    d.get("num") == ""
                    and d.get("plated") is False
                    and layer == 12
                    and not d.get("netName")
                    and not d.get("specialPad")
                    and not d.get("padOffsetX")
                    and not d.get("padOffsetY")
                    and drill_type == "ROUND"
                    and pad_type == "ELLIPSE"
                    and hw > 0
                    and hw == hh == dp.get("width") == dp.get("height")
                ):
                    item["mechanical_only"] = True
                # w/h 保持封装局部投影语义；世界坐标从未投影铜尺寸一次旋转。
                pads.append(
                    dict(
                        item,
                        num=str(d.get("num") or r.local_id),
                        plated=d.get("plated") is True,
                        unused_inner_layers=d.get("unusedInnerLayers") or [],
                        special_copper=bool(d.get("specialPad") or pad_type == "POLYGON"),
                        layer_id=layer,
                        through_hole=through,
                        shape="RECT" if pad_type == "POLYGON" else pad_type,
                        copper_w=w,
                        copper_h=h,
                        w=round(pw, 2),
                        h=round(ph, 2),
                    )
                )
                pad_xs.extend([px - pw / 2, px + pw / 2])
                pad_ys.extend([py - ph / 2, py + ph / 2])
            xs.extend([px - pw / 2, px + pw / 2])
            ys.extend([py - ph / 2, py + ph / 2])
        elif r.kind in ("LINE", "ARC", "POLY", "FILL", "RECT", "CIRCLE"):
            rec_xs, rec_ys = _bounds_from_records([r], kinds={r.kind})
            xs.extend(rec_xs)
            ys.extend(rec_ys)

    if not xs:
        bbox = [-50.0, -50.0, 50.0, 50.0]
    else:
        bbox = [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]
    # 物理本体以 COMPONENT_SHAPE 图层为准；缺失时只能退回完整封装图形，质量门禁必须如实标记。
    body_xs, body_ys = _bounds_from_records(
        fdoc.records,
        kinds={"LINE", "ARC", "POLY", "FILL", "RECT", "CIRCLE"},
        layers={48},
    )
    body_source = "COMPONENT_SHAPE"
    if not body_xs or not body_ys:
        body_bbox = list(bbox)
        body_source = "FULL_BBOX_FALLBACK"
    else:
        body_bbox = [
            round(min(body_xs), 2),
            round(min(body_ys), 2),
            round(max(body_xs), 2),
            round(max(body_ys), 2),
        ]
    pad_bbox = (
        [round(min(pad_xs), 2), round(min(pad_ys), 2), round(max(pad_xs), 2), round(max(pad_ys), 2)]
        if pad_xs and pad_ys
        else None
    )
    return {
        "bbox": bbox,
        "has_geometry": bool(xs and ys),
        "planar": bool(pads) and planar,
        "w": round(bbox[2] - bbox[0], 2),
        "h": round(bbox[3] - bbox[1], 2),
        "body_bbox": body_bbox,
        "body_bbox_source": body_source,
        "pad_bbox": pad_bbox,
        "pads": pads,
        "holes": holes,
    }


def extract_generic_board_from_epro2(
    epro2_path: Path,
    *,
    project_uuid: str = "",
    project_name: str = "",
    target_pcb_uuid: str | None = None,
) -> dict[str, Any]:
    """将任意 `.epro2` 归档解析为标准 `generic_board_v1` JSON（含真实封装/焊盘/网表/丝印）。"""
    raw = epro2_path.read_bytes()
    return extract_generic_board_from_snapshot(
        inspect_export(raw, max_bytes=64 << 20),
        archive_sha256=hashlib.sha256(raw).hexdigest(),
        project_uuid=project_uuid,
        project_name=project_name or epro2_path.stem,
        target_pcb_uuid=target_pcb_uuid,
    )


def _geometry_signature(geometry: dict[str, Any]) -> tuple[Any, ...]:
    """排除归档内的局部焊盘 ID 和记录顺序，保留编号、位置、尺寸与本体边界。"""
    pads = sorted(
        (
            p["num"],
            p["x"],
            p["y"],
            p["copper_w"],
            p["copper_h"],
            p["layer_id"],
            p["shape"],
            p["pad_angle"],
            p["hole_w"],
            p["hole_h"],
            p["hole_type"],
        )
        for p in geometry["pads"]
    )
    holes = sorted(
        (h["x"], h["y"], h["hole_w"], h["hole_h"], h["hole_type"], h["pad_angle"])
        for h in geometry["holes"]
    )
    return geometry["bbox"], geometry["body_bbox"], geometry["planar"], pads, holes


_PART_FIELDS = (
    "Manufacturer",
    "Manufacturer Part",
    "Supplier Footprint",
    "Supplier Part",
    "Datasheet",
    "Variant",
)


def _schematic_references(
    snap: SchematicSnapshot,
    board_uuid: str | None,
) -> tuple[dict[str, str], set[str], dict[str, set[str]], dict[str, dict[str, set[str]]]]:
    # 只取实例属性。多子部重复声明须一致，不能按图页读取顺序覆盖。
    footprints: dict[str, set[str]] = defaultdict(set)
    devices: dict[str, set[str]] = defaultdict(set)
    identity: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    # 内嵌子板可重复使用主板 UID。只能用目标板的图页证明实例覆盖。
    pages = {owner.page for owner in snap.owners if owner.board == board_uuid}
    multiple_boards = (
        sum(d.kind == "PCB" for d in snap.documents) > 1
        or len({owner.board for owner in snap.owners if owner.board}) > 1
    )
    for sheet in snap.sheets:
        if multiple_boards and (not board_uuid or sheet.document.uuid not in pages):
            continue
        for inst in sheet.instances:
            if not inst.uid or inst.source.deleted:
                continue
            for attr in inst.attributes:
                value = attr.data.get("value")
                if attr.deleted or not isinstance(value, str) or not value.strip():
                    continue
                if attr.data.get("key") == "Footprint":
                    footprints[inst.uid].add(value)
                elif attr.data.get("key") == "Device":
                    devices[inst.uid].add(value)
                elif attr.data.get("key") == "Value" or attr.data.get("key") in _PART_FIELDS:
                    identity[inst.uid][str(attr.data["key"])].add(value.strip())
    return (
        {u: next(iter(values)) for u, values in footprints.items() if len(values) == 1},
        {u for u, values in footprints.items() if len(values) > 1},
        devices,
        identity,
    )


def extract_generic_board_from_snapshot(
    snap: SchematicSnapshot,
    *,
    archive_sha256: str,
    project_uuid: str = "",
    project_name: str = "",
    target_pcb_uuid: str | None = None,
    include_3d: bool = False,
) -> dict[str, Any]:
    """由已解码的只读快照提取标准板级研究包；历史挖掘可复用容错解码器。

    不访问 EDA、不写归档，仅把快照中的 PCB/封装/器件文档投影为 `generic_board_v1`。
    """
    archive_sha = archive_sha256

    pcb_docs = [d for d in snap.documents if d.kind == "PCB"]
    if not pcb_docs:
        raise ValueError("归档中未找到 PCB 文档")
    if target_pcb_uuid is not None:
        matched_pcb = [d for d in pcb_docs if d.uuid == target_pcb_uuid]
        if not target_pcb_uuid.strip() or len(matched_pcb) != 1:
            raise ValueError("归档中未唯一匹配指定的宿主 PCB")
        pcb_doc = matched_pcb[0]
    else:
        pcb_doc = max(pcb_docs, key=lambda d: len(d.records))
    fp_geom = {d.uuid: _extract_fp_geom(d) for d in snap.documents if d.kind == "FOOTPRINT"}
    pcb_meta = [r for r in pcb_doc.records if r.kind == "META" and not r.deleted]
    board_uuid = str(pcb_meta[0].data.get("board") or "") if len(pcb_meta) == 1 else None
    sch_fp_by_uid, sch_fp_conflicts, sch_devices, sch_identity = _schematic_references(
        snap, board_uuid
    )
    fp_sources: dict[str, str] = {}
    fp_titles: dict[str, str] = {}
    pad_numbers: dict[str, set[str]] = {}

    dev_attrs_by_uuid: dict[str, dict[str, Any]] = {}
    for doc in snap.documents:
        if doc.kind == "FOOTPRINT":
            # 几何提取会为无编号焊盘填充局部 ID，该 ID 不能作为引脚覆盖证据。
            pad_numbers[doc.uuid] = {
                str(r.data["num"])
                for r in doc.records
                if not r.deleted and r.kind == "PAD" and r.data.get("num") is not None
            }
            metas = [r for r in doc.records if not r.deleted and r.kind == "META"]
            if len(metas) == 1:
                source = metas[0].data.get("source")
                if isinstance(source, str) and source.strip():
                    fp_sources[doc.uuid] = source
                title = metas[0].data.get("title")
                if isinstance(title, str) and title.strip():
                    fp_titles[doc.uuid] = title
        elif doc.kind == "DEVICE":
            # 只认唯一的器件元数据，后续其它记录不得覆盖库引用。
            metas = [r for r in doc.records if not r.deleted and r.kind == "META"]
            if len(metas) == 1 and metas[0].local_id == "META":
                attrs = metas[0].data.get("attributes")
                if isinstance(attrs, dict):
                    dev_attrs_by_uuid[doc.uuid] = dict(attrs)

    attrs_by_comp: dict[str, dict[str, Any]] = defaultdict(dict)
    part_fields: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    designator_attrs: dict[str, dict[str, Any]] = {}
    pad_nets_by_comp: dict[str, dict[str, str]] = defaultdict(dict)
    pad_net_by_local: dict[tuple[str, str], str] = {}
    pin_evidence: dict[tuple[str, str], set[str]] = defaultdict(set)
    routing_counts, copper_summary, standalone_pads = board_copper(pcb_doc)
    board_strings: list[dict[str, Any]] = []

    for r in pcb_doc.records:
        if r.deleted:
            continue
        rec: dict[str, Any] = dict(r.data)
        if r.kind == "ATTR":
            parent_pid = str(rec.get("parentId") or "")
            key = str(rec.get("key") or "")
            val = rec.get("value")
            if parent_pid and key:
                if key in _PART_FIELDS and isinstance(val, str) and val.strip():
                    part_fields[parent_pid][key].add(val.strip())
                if (
                    include_3d
                    and key in ("3D Model Title", "3D Model Transform")
                    and key in attrs_by_comp[parent_pid]
                    and attrs_by_comp[parent_pid][key] != val
                ):
                    val = None  # 互相冲突的实例属性不提供尺寸证据。
                attrs_by_comp[parent_pid][key] = val
            if key == "Designator" and parent_pid:
                designator_attrs[parent_pid] = {
                    "attr_id": r.local_id,
                    "parent_pid": parent_pid,
                    "text": str(val or ""),
                    "x": round(float(rec.get("x", 0.0) or 0.0), 4),
                    "y": round(float(rec.get("y", 0.0) or 0.0), 4),
                    "angle": round(float(rec.get("angle", 0.0) or 0.0), 4),
                    "layer": int(rec.get("layerId", 3) or 3),
                    "visible": bool(rec.get("valueVisible", True)),
                    "font_size": float(rec.get("fontSize", 45.0) or 45.0),
                    "stroke_width": float(rec.get("strokeWidth", 6.0) or 6.0),
                    "origin": str(rec.get("origin") or "LEFT_BOTTOM"),
                }
        elif r.kind == "PAD_NET":
            net = str(rec.get("padNet") or "")
            try:
                key_arr = json.loads(r.local_id)
                if isinstance(key_arr, list) and len(key_arr) >= 4:
                    cid, pnum, plid = str(key_arr[1]), str(key_arr[2]), str(key_arr[3])
                    pin_evidence[cid, pnum].add(net)
                    pad_nets_by_comp[cid][pnum] = net if len(pin_evidence[cid, pnum]) == 1 else ""
                    pad_net_by_local[(cid, plid)] = net
            except Exception:
                pass
        elif r.kind in ("STRING", "TEXT"):
            lid = int(rec.get("layerId", 3) or 3)
            txt = str(rec.get("text") or "").strip()
            if txt and lid in (3, 4):
                board_strings.append(
                    {
                        "id": r.local_id,
                        "text": txt,
                        "layer": lid,
                        "x": round(float(rec.get("x", 0.0) or 0.0), 4),
                        "y": round(float(rec.get("y", 0.0) or 0.0), 4),
                        "angle": round(float(rec.get("angle", 0.0) or 0.0), 4),
                        "font_size": float(rec.get("fontSize", 40.0) or 40.0),
                        "stroke_width": float(rec.get("strokeWidth", 6.0) or 6.0),
                        "origin": str(rec.get("origin") or "LEFT_BOTTOM"),
                    }
                )

    components: list[dict[str, Any]] = []
    for r in pcb_doc.records:
        if r.deleted or r.kind != "COMPONENT":
            continue
        rec = dict(r.data)
        pid = r.local_id
        cx = round(float(rec.get("x", 0.0)), 4)
        cy = round(float(rec.get("y", 0.0)), 4)
        ang = round(float(rec.get("angle", rec.get("rotation", 0.0))), 4)
        layer_id = int(rec.get("layerId", rec.get("layer", 1)) or 1)
        locked = bool(rec.get("locked", False))

        raw_attrs = dict(rec.get("attrs") or {})
        raw_attrs.update(attrs_by_comp.get(pid, {}))
        des = str(raw_attrs.get("Designator") or designator_attrs.get(pid, {}).get("text") or pid)
        uid = str(raw_attrs.get("Unique ID") or pid)
        dev_raw = raw_attrs.get("DeviceName") or ""
        dev_uuid, dev_name = "", ""
        if isinstance(dev_raw, str) and dev_raw.startswith("{"):
            try:
                dj = json.loads(dev_raw)
                dev_uuid = str(dj.get("uuid") or "")
                dev_name = str(dj.get("name") or "")
            except Exception:
                pass
        device_id = str(raw_attrs.get("Device") or "")
        dev_attrs = dev_attrs_by_uuid.get(device_id or dev_uuid, {})
        p_nets = dict(pad_nets_by_comp.get(pid, {}))

        # 不能根据位号、封装尺寸或焊盘数目认定身份。
        explicit = str(raw_attrs.get("Footprint") or "")
        library = str(dev_attrs.get("Footprint") or "")
        fp_uuid = explicit or library
        # 库差异与核验冲突分开记录。同源信息只作审计标签，不能替代图板证据。
        identity_conflict = bool(device_id and dev_uuid and device_id != dev_uuid)
        library_override = bool(explicit and library and explicit != library)
        override_status = None
        if library_override:
            identity_conflict |= bool(sch_devices.get(uid, set()) - {device_id or dev_uuid})
            if (
                not identity_conflict
                and raw_attrs.get("Unique ID")
                and sch_fp_by_uid.get(uid) == explicit
                and explicit in fp_geom
                and fp_geom[explicit]["pads"]
                and {n for n in p_nets if n.strip()} <= pad_numbers[explicit]
            ):
                if explicit in fp_sources and library in fp_sources:
                    same_source = fp_sources[explicit] == fp_sources[library]
                else:
                    # 无来源时仅接受标题和完整解析几何都相同的副本。
                    same_source = (
                        explicit in fp_titles
                        and fp_titles[explicit] == fp_titles.get(library)
                        and _geometry_signature(fp_geom[explicit])
                        == _geometry_signature(fp_geom[library])
                    )
                override_status = "SAME_SOURCE_COPY" if same_source else "SYNCED_SCH_PCB_OVERRIDE"
        reference_conflict = (
            identity_conflict
            or uid in sch_fp_conflicts
            or (library_override and override_status is None)
        )
        if identity_conflict:
            fp_uuid = ""

        fg = fp_geom.get(
            fp_uuid,
            {
                "bbox": [-60.0, -60.0, 60.0, 60.0],
                "w": 120.0,
                "h": 120.0,
                "body_bbox": [-60.0, -60.0, 60.0, 60.0],
                "body_bbox_source": "FULL_BBOX_FALLBACK",
                "pad_bbox": None,
                "pads": [],
            },
        )
        pads_enriched = []
        numbers = Counter(pad["num"] for pad in fg["pads"])
        for pad in fg["pads"]:
            number = pad["num"]
            direct = pad_net_by_local.get((pid, pad["id"]))
            net = direct if direct is not None else (p_nets.get(number) or "")
            conflict = len(pin_evidence[pid, number]) > 1
            if numbers[number] > 1 and direct is None:
                # 同脚号不能拿另一个铜盘的网名冒充本盘连接证据。
                conflict = bool(pin_evidence[pid, number])
                net = ""
            if conflict:
                p_nets[number] = ""
            bottom = (layer_id == 2) != (pad["layer_id"] == 2)
            layers = ("Top", "Bottom") if pad["through_hole"] else ("Bottom" if bottom else "Top",)
            enriched = {**pad, "net": net, "copper_layers": layers}
            if conflict:
                enriched["net_conflict"] = True
            pads_enriched.append(enriched)
        holes = [dict(h) for h in fg.get("holes", [])]

        silk = designator_attrs.get(pid)
        silk_rel: dict[str, Any] | None = None
        if silk is not None:
            dx, dy = silk["x"] - cx, silk["y"] - cy
            lx, ly = _rot_pt(dx, dy, -ang)
            silk_rel = {
                **silk,
                "local_dx": round(lx, 4),
                "local_dy": round(ly, 4),
                "local_angle_offset": round(_norm_angle(silk["angle"] - ang), 4),
            }

        # 保存同一主板上各来源的候选值。实例、库和 PCB 不符时不以最后读到的值覆盖。
        identity_values = {}
        for key in _PART_FIELDS:
            values = set(sch_identity.get(uid, {}).get(key, set()))
            values.update(part_fields.get(pid, {}).get(key, set()))
            for source_attrs in (dev_attrs, rec.get("attrs") or {}):
                value = source_attrs.get(key)
                if isinstance(value, str) and value.strip():
                    values.add(value.strip())
            if values:
                identity_values[key] = sorted(values)
        components.append(
            {
                "pid": pid,
                "uid": uid,
                "des": des,
                "part_identity": identity_values,
                # ECO 需独立核对图页实值，不能用 PCB 参数或库默认值代替。
                "schematic_values": sorted(sch_identity.get(uid, {}).get("Value", set())),
                "dev_name": dev_name,
                "mpn": str(dev_attrs.get("Manufacturer Part") or dev_name),
                "val": str(raw_attrs.get("Value") or dev_attrs.get("Value") or ""),
                "fp_uuid": fp_uuid,
                "fp_verified": fp_uuid in fp_geom and not reference_conflict,
                "fp_library_override": library_override,
                "fp_override_status": override_status,
                "fp_library_uuid": library,
                "fp_instance_uuid": explicit,
                "fp_reference_conflict": reference_conflict,
                "x": cx,
                "y": cy,
                "ang": ang,
                "layer": layer_id,
                "side": "Bottom" if layer_id == 2 else "Top",
                "local_mirror_pending": layer_id == 2,
                "locked": locked,
                "bbox": list(fg["bbox"]),
                "body_bbox": list(fg["body_bbox"]),
                "body_bbox_source": fg["body_bbox_source"],
                "pad_bbox": list(fg["pad_bbox"]) if fg.get("pad_bbox") is not None else None,
                "w": fg["w"],
                "h": fg["h"],
                "pads": pads_enriched,
                "holes": holes,
                "has_through_hole": bool(holes) or any(p["through_hole"] for p in pads_enriched),
                "pin_nets": p_nets,
                "silkscreen": silk_rel,
            }
        )
        if include_3d:
            if (
                not raw_attrs.get("Designator")
                or rec.get("layerId", rec.get("layer")) not in (1, 2)
                or not all(type(rec.get(axis)) in (int, float) for axis in ("x", "y"))
            ):
                raise ValueError("机械审查需要明确的位号、安装面和位置")
            # ATTR 覆盖 COMPONENT.attrs；实例换模时不能继承旧模型的尺寸。
            replaced = "3D Model" in raw_attrs and raw_attrs["3D Model"] != dev_attrs.get(
                "3D Model"
            )
            attrs = raw_attrs if replaced or identity_conflict else {**dev_attrs, **raw_attrs}
            title = attrs.get("3D Model Title")
            components[-1].update(
                model_title=title if isinstance(title, str) else None,
                model_transform=attrs.get("3D Model Transform"),
                has_geometry=bool(fg.get("has_geometry")),
                planar=bool(fg.get("planar")),
            )

    from eda_agent.pcb_organizer.board_outline import (
        MissingOutline,
        extract_verified_outline_polygon,
        unverified_outline,
    )

    try:
        outline = extract_verified_outline_polygon(pcb_doc).as_dict()
    except ValueError as exc:
        outline = unverified_outline()
        outline["missing"] = isinstance(exc, MissingOutline)

    net_index: dict[str, list[str]] = defaultdict(list)
    for c in components:
        for pnum, net in c["pin_nets"].items():
            if net:
                net_index[net].append(f"{c['des']}.{pnum}")
    for terminal in standalone_pads:
        if terminal["net"]:
            net_index[terminal["net"]].append(terminal["pin"])

    return {
        "schema": "generic_board_v1",
        "project_uuid": project_uuid,
        "project_name": project_name,
        "pcb_doc_uuid": pcb_doc.uuid,
        "archive_sha256": archive_sha,
        "outline": outline,
        "outline_verified": "polygon_mil" in outline,
        "routing_summary": routing_counts,
        "copper_summary": copper_summary,
        "standalone_pads": standalone_pads,
        "logical_pins": logical_pins(components),
        "component_count": len(components),
        "footprint_count": len(fp_geom),
        "verified_footprint_components": sum(1 for c in components if c["fp_verified"]),
        "visible_silkscreen_count": sum(
            1 for c in components if c["silkscreen"] and c["silkscreen"]["visible"]
        ),
        "board_strings": board_strings,
        "net_count": len(net_index),
        "nets": {k: sorted(v) for k, v in sorted(net_index.items())},
        "components": sorted(components, key=lambda c: c["des"]),
    }
