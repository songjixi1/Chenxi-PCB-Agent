"""从嘉立创导出的毫米制六层或其他层数制版图复核铜面、钻孔和取样路径。

按实际绘制次序合成正负极性。独立做几何检查，不能代替客户端 DRC 或硬件测量。
"""

from __future__ import annotations

import re
import warnings
import zipfile
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path
from typing import Any

import networkx as nx  # type: ignore[import-untyped]
import shapely as sh  # type: ignore[import-untyped]
from shapely.affinity import rotate, scale  # type: ignore[import-untyped]

from .generic_board import copper_layers, layout_geometry, pad_world_bbox
from .printed_silk import primitives, shape

Row = dict[str, Any]
MM = 0.0254
# 仅用于制版图坐标取整与圆周离散的对齐，不用于放宽设计间距。
ALIGN = 0.003


def _paint(text: str) -> Any:
    if any(tag in text for tag in ("%IPNEG", "%LM", "%SR", "%OF", "%SF")):
        raise ValueError("负片、镜像、阵列或偏移的制版图需要先核实坐标系")
    image = sh.Polygon()
    with warnings.catch_warnings(record=True) as notes:
        warnings.simplefilter("always")
        for dark, batch in groupby(primitives(text), key=lambda obj: obj.polarity_dark):
            pieces = []
            for obj in batch:
                if type(obj).__name__ == "Rectangle":
                    a, b = obj.w / 2, obj.h / 2
                    geom = sh.box(obj.x - a, obj.y - b, obj.x + a, obj.y + b)
                    if obj.rotation:
                        geom = rotate(geom, -obj.rotation, use_radians=True)
                else:
                    geom = shape(obj)
                pieces.append(geom)
            merged = sh.union_all(pieces)
            image = image.union(merged) if dark else image.difference(merged)
    if notes:
        raise ValueError(f"Gerber 解析出现警告，请核对导出设置：{notes[0].message}")
    if image.is_empty or not image.is_valid:
        raise ValueError("铜层为空或无法形成有效几何")
    return image


def _drill(text: str) -> list[Any]:
    """读取合并的 PTH 表与 NPTH 表，不重复叠加过孔分表。"""
    if not all(flag in text for flag in ("METRIC,LZ,0000.00000", "G90", "M30")):
        raise ValueError("暂需嘉立创毫米制绝对坐标钻孔表")
    holes: list[Any] = []
    tools: dict[int, float] = {}
    size = 0.0
    xy = r"X(-?\d+\.\d+)Y(-?\d+\.\d+)"
    for line in text.splitlines():
        line = line.strip()
        if (
            not line
            or line.startswith(";")
            or line in {"M48", "%", "G05", "M30", "G90", "METRIC,LZ,0000.00000"}
        ):
            continue
        if m := re.fullmatch(r"T(\d+)C([0-9.]+)", line):
            tools[int(m[1])] = float(m[2])
        elif m := re.fullmatch(r"T(\d+)", line):
            size = tools[int(m[1])]
        elif size > 0 and (m := re.fullmatch(xy + "(?:G85" + xy + ")?", line)):
            a = float(m[1]), float(m[2])
            center = sh.LineString([a, (float(m[3]), float(m[4]))]) if m[3] else sh.Point(*a)
            holes.append(center.buffer(size / 2, quad_segs=64))
        else:
            raise ValueError(f"暂不支持钻孔指令 {line[:48]}")
    return holes


def _read_package(file: Path, layers: list[int]) -> tuple[dict[int, str], list[Any], list[Any]]:
    images: dict[int, str] = {}
    drills: dict[str, list[Any]] = {}
    ext = {".GTL": 1, ".GBL": 2}
    ext.update({f".G{i}": k for i, k in enumerate(layers[1:-1], 1)})
    with zipfile.ZipFile(file) as z:
        if sum(v.file_size for v in z.infolist()) > 256 * 1024**2:
            raise ValueError("制造包过大，请仅导出本板的层文件")
        for info in z.infolist():
            name = Path(info.filename).name.upper()
            suffix = Path(name).suffix
            if suffix in ext:
                layer = ext[suffix]
                if layer in images:
                    raise ValueError(f"制造包铜层重复，层号 {layer}")
                images[layer] = z.read(info).decode("utf-8-sig")
            elif re.fullmatch(r"\.G\d+", suffix):
                raise ValueError(f"制造包包含额外的内层 {suffix}")
            elif suffix == ".DRL":
                if name == "DRILL_PTH_THROUGH_VIA.DRL":
                    continue
                if (
                    name not in ("DRILL_PTH_THROUGH.DRL", "DRILL_NPTH_THROUGH.DRL")
                    or name in drills
                ):
                    raise ValueError(f"未核实的钻孔表 {name}，无法确认镀通范围")
                drills[name] = _drill(z.read(info).decode("utf-8-sig"))
    if set(images) != set(layers):
        raise ValueError(f"制造包与归档层序不符，缺失层号 {sorted(set(layers) - set(images))}")
    return images, drills.get("DRILL_PTH_THROUGH.DRL", []), drills.get("DRILL_NPTH_THROUGH.DRL", [])


def _anchors(board: Row, rows: list[tuple[str, Row]]) -> list[Row]:
    """每个实体铜盘独立定位，即使共享逻辑脚号也不折叠。"""
    out: list[Row] = []
    for part in layout_geometry(board)["components"]:
        for pad in part["pads"]:
            surfaces = copper_layers(part, pad)
            if not surfaces or (
                not pad.get("net")
                and len(surfaces) == 2
                and abs(pad["hole_w"] - pad["copper_w"]) < 0.001
            ):
                continue
            bounds = [MM * x for x in pad_world_bbox(pad, part["x"], part["y"], part["ang"])]
            center = sh.box(*bounds).centroid
            out.append(
                dict(
                    label=f"{part['des']}.{pad['num']}",
                    ref=part["des"],
                    net=pad.get("net") or f"@NC{len(out)}",
                    point=center,
                    bounds=bounds,
                    rect=pad.get("shape") == "RECT"
                    and abs((part["ang"] + pad.get("pad_angle", 0)) % 90) < 1e-5,
                    layer=12 if len(surfaces) == 2 else (1 if surfaces[0] == "Top" else 2),
                )
            )
    for i, (kind, d) in enumerate(rows):
        if kind not in ("PAD", "VIA") or not d.get("netName"):
            continue
        if kind == "VIA" and (
            d.get("viaType") not in (None, "NORMAL") or d.get("unusedInnerLayers")
        ):
            raise ValueError("存在特殊镀孔或内层焊盘移除，需单独确认镀通与连接范围")
        center = sh.Point(MM * d["centerX"], MM * d["centerY"])
        out.append(
            dict(
                label=f"{kind}#{i}",
                net=d["netName"],
                point=center,
                rect=False,
                layer=d["layerId"] if kind == "PAD" else 12,
                diameter=d.get("holeDiameter"),
            )
        )
    return out


def _sense(
    pairs: list[Row], anchors: list[Row], by_net: dict[tuple[int, str], list[Any]]
) -> list[Row]:
    """去掉分流器指定端子的铜，检测输入支路是否还连到同网别的端子或孔。"""
    checks = []
    by_pin: dict[str, list[Row]] = defaultdict(list)
    for item in anchors:
        by_pin[item["label"]].append(item)
    for pair in pairs:
        for side in ("positive", "negative"):
            end = pair[side]
            a, b = by_pin[end["source"]], by_pin[end["target"]]
            row = dict(side=side, **end, status="UNKNOWN")
            checks.append(row)
            if len(a) != 1 or len(b) != 1 or not a[0]["rect"]:
                row["reason"] = "端点歧义或取样盘不是轴对齐矩形"
                continue
            start, finish = a[0], b[0]
            layer, net = start["layer"], end["net"]
            if (
                layer not in (1, 2)
                or layer != finish["layer"]
                or start["net"] != net
                or finish["net"] != net
            ):
                row["reason"] = "端点换层或接网不符"
                continue
            copper = [g for g in by_net.get((layer, net), []) if g.covers(finish["point"])]
            if len(copper) != 1 or not copper[0].covers(start["point"]):
                row["reason"] = "未确认同层直达分流端，请复核"
                continue
            cut = copper[0].difference(sh.box(*start["bounds"]).buffer(ALIGN))
            path = next((g for g in sh.get_parts(cut) if g.covers(finish["point"])), None)
            if path is None:
                row["reason"] = "取样范围重叠"
                continue
            others = [
                x["label"]
                for x in anchors
                if x["net"] == net
                and x["layer"] in (layer, 12)
                and x is not start
                and x is not finish
                and path.intersects(x.get("ring", x["point"]))
            ]
            row.update(
                status="REVIEW" if others else "ISOLATED",
                other_contacts=others[:10],
                other_contact_count=len(others),
                branch_area_mm2=round(path.area, 4),
            )
    return checks


def inspect_copper(
    path: Path,
    board: Row,
    rows: list[tuple[str, Row]],
    layers: list[int],
    pairs: list[Row],
    archive: Row,
) -> Row:
    """制版层归属按几何独立推导，缺接点时不靠网络名称猜测。"""
    images, plated, mechanical = _read_package(path, layers)
    anchors = _anchors(board, rows)
    count = Counter(k for k, _ in rows)
    all_holes = sh.union_all(plated + mechanical)
    drills = sh.STRtree(plated)
    issues: list[Row] = []
    issues.extend(dict(type="归档几何须复核", detail=msg) for msg in archive["issues"])
    matched = set()
    for item in anchors:
        if item["layer"] != 12:
            continue
        point = item["point"]
        idx = drills.nearest(point) if plated else None
        if idx is None or point.distance(plated[idx].centroid) > ALIGN:
            issues.append(dict(type="未对上镀孔", contact=item["label"]))
            continue
        matched.add(int(idx))
        hole = plated[idx]
        if (
            item.get("diameter")
            and abs(hole.bounds[2] - hole.bounds[0] - item["diameter"] * MM) > ALIGN
        ):
            issues.append(dict(type="过孔孔径不符", contact=item["label"]))
        item["ring"] = hole.buffer(0.015).difference(hole)
    if len(matched) != len(plated):
        issues.append(dict(type="未映射镀孔", count=len(plated) - len(matched)))
    graph = nx.Graph()
    physical: dict[tuple[int, str], list[Any]] = defaultdict(list)
    summary: list[Row] = []
    degenerate = 0
    # 只比较同一物理层的线。用中心线而非单个端点筛查漏出图。
    traces: dict[int, list[tuple[str, Any]]] = defaultdict(list)
    for kind, row in rows:
        if kind == "LINE" and row.get("layerId") in layers and row.get("netName"):
            a = MM * row["startX"], MM * row["startY"]
            b = MM * row["endX"], MM * row["endY"]
            traces[row["layerId"]].append((row["netName"], sh.LineString([a, b])))
    for layer in layers:
        pre = _paint(images[layer])
        if traces[layer]:
            sh.prepare(pre)
            for net, trace in traces[layer]:
                if pre.covers(trace):
                    continue
                missing = trace.difference(pre)
                if missing.length > 0.01:
                    issues.append(
                        dict(
                            type="走线未覆铜",
                            layer=layer,
                            net=net,
                            length_mm=round(missing.length, 4),
                            bounds_mm=missing.bounds,
                        )
                    )
        # 先用未钻孔的图形核对出图。原图圆弧折线化后在边界内收 5 微米。
        sh.prepare(pre)
        for rec in archive["areas"] + archive["tracks"]:
            if rec["code"] != layer:
                continue
            if "shape" in rec:
                expected = scale(rec["shape"], MM, MM, origin=(0, 0)).buffer(-0.005)
            else:
                radius = rec["w"] * MM / 2 - 0.005
                if radius <= 0:
                    issues.append(dict(type="极细线须复核", layer=layer, id=rec["id"]))
                    continue
                expected = sh.LineString([(x * MM, y * MM) for x, y in rec["points"]]).buffer(
                    radius
                )
            if expected.is_empty and rec["shape"].area * MM**2 < 1e-12:
                # 相切边界多边形化可能生成远小于 1 nm² 的浮点碎片。单列数量。
                degenerate += 1
            elif expected.is_empty:
                issues.append(dict(type="微小铜片须复核", layer=layer, id=rec["id"]))
            elif not pre.covers(expected):
                missing = expected.difference(pre)
                if missing.area > 0.0001:
                    issues.append(
                        dict(
                            type="制版缺铜待查",
                            layer=layer,
                            net=rec["net"],
                            id=rec["id"],
                            kind=rec["kind"],
                            area_mm2=round(missing.area, 6),
                            bounds_mm=missing.bounds,
                        )
                    )
        actual = pre.difference(all_holes)
        use = [i for i, p in enumerate(anchors) if p["layer"] in (12, layer)]
        heads = [anchors[i].get("ring", anchors[i]["point"]) for i in use]
        tree = sh.STRtree(heads)
        seen = set()
        unassigned = 0.0
        areas: dict[str, float] = defaultdict(float)
        for g in sh.get_parts(actual):
            if g.area < 0.0001:
                continue
            ids = [use[m] for m in tree.query(g, predicate="intersects")]
            seen.update(ids)
            nets = sorted({anchors[i]["net"] for i in ids})
            if not nets:
                unassigned += g.area
                continue
            if len(nets) > 1:
                issues.append(dict(type="同层异网同铜", nets=nets, layer=layer, bounds_mm=g.bounds))
                continue
            net = nets[0]
            areas["@未接网焊盘" if net.startswith("@NC") else net] += g.area
            physical[layer, net].append(g)
            graph.add_node(ids[0])
            graph.add_edges_from((ids[0], i) for i in ids[1:])
        for i in set(use) - seen:
            pt = anchors[i]
            issues.append(
                dict(
                    type="铜盘或孔环未映射",
                    layer=layer,
                    contact=pt["label"],
                    net=pt["net"],
                    xy_mm=[pt["point"].x, pt["point"].y],
                )
            )
        if unassigned > 0.01:
            issues.append(dict(type="未归属铜面待查", layer=layer, area_mm2=round(unassigned, 5)))
        summary.append(
            dict(
                layer=layer,
                area_mm2=round(actual.area, 4),
                unmapped_mm2=round(unassigned, 5),
                contacts=len(seen),
                per_net_mm2={k: round(v, 4) for k, v in sorted(areas.items())},
            )
        )
    islands: dict[str, list[str]] = defaultdict(list)
    for group in nx.connected_components(graph):
        first = anchors[min(group)]
        islands[first["net"]].append(first["label"])
    for net, groups in islands.items():
        if len(groups) > 1:
            issues.append(
                dict(
                    type="同网多连通区待查", net=net, representatives=groups[:12], count=len(groups)
                )
            )
    sense = _sense(pairs, anchors, physical)
    for check in sense:
        if check["status"] != "ISOLATED":
            issues.append(dict(type="取样连通需复核", check=check))
    return dict(
        status="REVIEW" if issues else "CHECKED",
        layers=summary,
        issues=issues,
        kelvin=sense,
        net_contacts=len(anchors),
        plated_holes=len(plated),
        mechanical_holes=len(mechanical),
        sub_nm2_fragments=degenerate,
        line_count=sum(map(len, traces.values())),
        arc_records=count["ARC"],
        scope="毫米制 Gerber 实铜与合并钻孔表。按原坐标检查接点、镀孔、网间连通及直线中心；"
        "按内收 5 µm 的线宽、弧线折线和实铺轮廓筛查缺铜。取样检查仅判断指定端截断后的同层旁路，不能证明精度、载流或 EMC。",
    )
