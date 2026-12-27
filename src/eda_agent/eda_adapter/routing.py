"""离线收集宿主 PCB 的布线证据。只区分图元用途，不推断物理层叠或焊盘连通性。"""

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from math import isfinite

from .pcb import HostPcb
from .records import Atom
from .schematic import Finding, SchematicSnapshot

_FIXED = {
    1: "TOP",
    2: "BOTTOM",
    3: "TOP_SILK",
    4: "BOT_SILK",
    5: "TOP_SOLDER_MASK",
    6: "BOT_SOLDER_MASK",
    7: "TOP_PASTE_MASK",
    8: "BOT_PASTE_MASK",
    9: "TOP_ASSEMBLY",
    10: "BOT_ASSEMBLY",
    11: "OUTLINE",
    12: "MULTI",
    13: "DOCUMENT",
    14: "MECHANICAL",
    47: "HOLE",
    48: "COMPONENT_SHAPE",
    49: "COMPONENT_MARKING",
    50: "PIN_SOLDERING",
    51: "PIN_FLOATING",
    52: "COMPONENT_MODEL",
    53: "3D_SHELL_OUTLINE",
    54: "3D_SHELL_TOP",
    55: "3D_SHELL_BOTTOM",
    56: "DRILL_DRAWING",
    57: "OTHER",
    361: "SUBSTRATE",
    362: "SUBSTRATE",
    363: "SUBSTRATE",
    58: "TOP_STIFFENER",
    59: "BOTTOM_STIFFENER",
}
_COPPER = {"TOP", "BOTTOM", "SIGNAL", "PLANE"}
_NON_ROUTING = frozenset(
    {
        "META",
        "CANVAS",
        "COMPONENT",
        "ATTR",
        "PAD_NET",
        "LAYER",
        "BOARD",
        "NET",
        "LAYER_PHYS",
        "RULE_SELECTOR",
        "RULE",
        "RULE_TEMPLATE",
        "PREFERENCE",
        "ACTIVE_LAYER",
        "GROUP",
        "SILK_OPTS",
        "D3_ATTRIBUTE",
    }
)


@dataclass(frozen=True, slots=True)
class RoutingEvidence:
    # 保留原图元及行号，空网名、不可见、锁定均不排除已有布线。
    tracks: tuple[Atom, ...]
    vias: tuple[Atom, ...]
    findings: tuple[Finding, ...]
    teardrops: tuple[Atom, ...]
    copper: tuple[Atom, ...]
    regions: tuple[Atom, ...]
    layers: dict[int, str]


class RoutingState(StrEnum):
    CONFIRMED_UNROUTED = "CONFIRMED_UNROUTED"
    CONFIRMED_ROUTED = "CONFIRMED_ROUTED"
    INCOMPLETE_DATA = "INCOMPLETE_DATA"
    UNKNOWN = "UNKNOWN"

    @property
    def routed(self) -> bool | None:
        if self == RoutingState.CONFIRMED_ROUTED:
            return True
        if self == RoutingState.CONFIRMED_UNROUTED:
            return False
        return None


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if isfinite(val) else None


def _point_in_box(x: float, y: float, box: tuple[float, float, float, float]) -> bool:
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def archive_top_pad_boxes(
    snapshot: SchematicSnapshot, host: HostPcb, evidence: RoutingEvidence
) -> dict[str, tuple[tuple[float, float, float, float], frozenset[int]]]:
    """仅从同归档 FOOTPRINT 记录提取顶层正交器件的绝对焊盘包围盒与铜层集合。"""
    copper_layers = frozenset(k for k, v in evidence.layers.items() if v in _COPPER)
    footprints = {d.uuid: d for d in snapshot.documents if d.kind == "FOOTPRINT"}
    result: dict[str, tuple[tuple[float, float, float, float], frozenset[int]]] = {}
    for fp in host.components:
        if fp.side != "Top" or fp.angle % 90 or not fp.footprint:
            continue
        doc = footprints.get(fp.footprint)
        if doc is None:
            continue
        turns = int(fp.angle % 360 / 90)
        for row in doc.records:
            if row.kind != "PAD":
                continue
            default_pad = row.data.get("defaultPad")
            if not isinstance(default_pad, dict):
                continue
            cx = _finite_float(row.data.get("centerX"))
            cy = _finite_float(row.data.get("centerY"))
            w = _finite_float(default_pad.get("width"))
            h = _finite_float(default_pad.get("height"))
            rot = _finite_float(row.data.get("padAngle", 0))
            layer = row.data.get("layerId")
            if (
                cx is None
                or cy is None
                or w is None
                or h is None
                or rot is None
                or type(layer) is not int
                or min(w, h) <= 0
            ):
                continue
            if layer == 1:
                layers = frozenset({1})
            elif layer == 12:
                layers = copper_layers
            else:
                continue
            lx, ly = cx, cy
            for _ in range(turns):
                lx, ly = -ly, lx
            gx = round(fp.x_mil + lx, 10)
            gy = round(fp.y_mil + ly, 10)
            rad = math.radians((fp.angle + rot) % 360)
            ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
            hw = (w * ca + h * sa) / 2.0
            hh = (w * sa + h * ca) / 2.0
            token = fp.source.local_id + row.local_id
            result[token] = (
                (round(gx - hw, 10), round(gy - hh, 10), round(gx + hw, 10), round(gy + hh, 10)),
                layers,
            )
    return result


def component_routing(
    host: HostPcb,
    evidence: RoutingEvidence,
    *,
    pad_boxes: Mapping[str, tuple[tuple[float, float, float, float], frozenset[int]]] | None = None,
) -> dict[str, RoutingState]:
    """接受泪滴引用及已核实焊盘内的同层同网走线端点或同网过孔；共网本身不能证明接触。"""
    pads: dict[str, list[tuple[str, str | None]]] = {}
    states = {}
    occupied = bool(evidence.tracks or evidence.vias or evidence.teardrops or evidence.copper)
    for fp in host.components:
        key = fp.source.local_id
        for pad in fp.pad_nets:
            pads.setdefault(key + pad.pad_id, []).append((key, pad.net))
        if (
            evidence.findings
            or host.findings
            or not fp.pad_nets
            or any(p.net is None for p in fp.pad_nets)
        ):
            states[key] = RoutingState.INCOMPLETE_DATA
        elif occupied:
            states[key] = RoutingState.UNKNOWN
        else:
            states[key] = RoutingState.CONFIRMED_UNROUTED
    traces = {r.local_id: r for r in evidence.tracks}
    ids = {r.local_id for r in host.document.records}
    for tear in evidence.teardrops:
        refs = tear.data.get("refs")
        net = tear.data.get("netName")
        if (
            not isinstance(refs, list)
            or not all(isinstance(k, str) for k in refs)
            or not isinstance(net, str)
            or not net.strip()
        ):
            continue
        if not any(
            k in traces
            and traces[k].data.get("netName") == net
            and traces[k].data.get("layerId") == tear.data.get("layerId")
            for k in refs
        ):
            continue
        for ref in refs:
            if ref not in ids and len(pads.get(ref, [])) == 1:
                key, name = pads[ref][0]
                if name == net:
                    states[key] = RoutingState.CONFIRMED_ROUTED
    if pad_boxes:
        by_net_pads: dict[
            str, list[tuple[str, tuple[float, float, float, float], frozenset[int]]]
        ] = {}
        for token, (box, layers) in pad_boxes.items():
            if token in ids or len(pads.get(token, [])) != 1:
                continue
            comp_key, net_name = pads[token][0]
            if net_name and net_name.strip():
                by_net_pads.setdefault(net_name, []).append((comp_key, box, layers))
        for tr in evidence.tracks:
            net = tr.data.get("netName")
            layer = tr.data.get("layerId")
            if not isinstance(net, str) or not net.strip() or type(layer) is not int:
                continue
            candidates = by_net_pads.get(net)
            if not candidates:
                continue
            pts = []
            for prefix in ("start", "end"):
                px = _finite_float(tr.data.get(prefix + "X"))
                py = _finite_float(tr.data.get(prefix + "Y"))
                if px is not None and py is not None:
                    pts.append((px, py))
            for px, py in pts:
                for comp_key, box, layers in candidates:
                    if layer in layers and _point_in_box(px, py, box):
                        states[comp_key] = RoutingState.CONFIRMED_ROUTED
        for via in evidence.vias:
            net = via.data.get("netName")
            cx = _finite_float(via.data.get("centerX"))
            cy = _finite_float(via.data.get("centerY"))
            if not isinstance(net, str) or not net.strip() or cx is None or cy is None:
                continue
            for comp_key, box, _ in by_net_pads.get(net, ()):
                if _point_in_box(cx, cy, box):
                    states[comp_key] = RoutingState.CONFIRMED_ROUTED
    return states


def copper_details(evidence: RoutingEvidence) -> dict[str, dict[str, object]]:
    """铺铜结果按键回查定义，内层填充按外层键查层，冲突一律不猜。"""
    pours = {r.local_id: r for r in evidence.copper if r.kind == "POUR"}
    details: dict[str, dict[str, object]] = {}
    for row in evidence.copper:
        layer = row.data.get("layerId")
        children: object = None
        if row.kind in ("LAYER_FILL", "POURED"):
            try:
                key = json.loads(row.local_id)
            except (ValueError, RecursionError):
                key = None
            owner = (
                key[1] if isinstance(key, list) and len(key) == 2 and key[0] == row.kind else None
            )
            if row.kind == "LAYER_FILL":
                layer = owner
                children = row.data.get("fill")
            else:
                parent = pours.get(owner) if isinstance(owner, str) else None
                layer = parent.data.get("layerId") if parent else None
                children = row.data.get("pourFill")
            if not isinstance(children, list) or any(
                not isinstance(c, dict)
                or type(c.get("layerId", layer)) is not int
                or c.get("layerId", layer) != layer
                for c in children
            ):
                layer = None
        verified = type(layer) is int and evidence.layers.get(layer) in _COPPER
        details[str(row.line)] = {
            "layer": layer if verified else None,
            "children": len(children) if isinstance(children, list) else None,
        }
    return details


def _layer_number(row: Atom) -> int | None:
    try:
        key = json.loads(row.local_id)
    except (ValueError, RecursionError):
        return None
    if not isinstance(key, list) or len(key) != 2 or key[0] != "LAYER":
        return None
    number = key[1]
    payload = row.data.get("layerId", number)
    if type(number) is not int or type(payload) is not int or number != payload:
        return None
    return number


def inspect_routing(host: HostPcb) -> RoutingEvidence:
    """仅在已核验宿主的记录范围内收集。未识别的图元不能作为未布线证据。"""
    layers: dict[int, str] = {}
    seen: dict[int, int] = {}
    findings: list[Finding] = []
    tracks: list[Atom] = []
    vias: list[Atom] = []
    tears: list[Atom] = []
    copper: list[Atom] = []
    regions: list[Atom] = []
    for row in host.document.records:
        if row.kind != "LAYER":
            continue
        number = _layer_number(row)
        if number is None:
            findings.append(Finding("LAYER_KEY_INVALID", (row.line,)))
            continue
        if number in seen:
            layers.pop(number, None)
            findings.append(Finding("LAYER_AMBIGUOUS", (seen[number], row.line)))
            continue
        seen[number] = row.line
        kind = row.data.get("layerType")
        if not isinstance(kind, str) or (
            _FIXED.get(number) != kind and not (15 <= number <= 46 and kind in ("SIGNAL", "PLANE"))
        ):
            findings.append(Finding("LAYER_UNRESOLVED", (row.line,)))
            continue
        layers[number] = kind
    if not {1, 2}.issubset(layers):
        findings.append(Finding("OUTER_LAYERS_INCOMPLETE", (host.document.head.line,)))

    for row in host.document.records:
        if row.kind == "VIA":
            # 过孔按规则跨层，无需也不能依赖单一 layerId 判定。
            vias.append(row)
        elif row.kind in ("LINE", "ARC"):
            layer = row.data.get("layerId")
            if type(layer) is not int or layer not in layers:
                findings.append(Finding("TRACK_LAYER_UNKNOWN", (row.line,)))
            elif layers[layer] in _COPPER:
                tracks.append(row)
            elif not (3 <= layer <= 11 or layer in (13, 14)):
                findings.append(Finding("TRACK_LAYER_UNSUPPORTED", (row.line,)))
        elif row.kind == "TEARDROP":
            tears.append(row)
            layer = row.data.get("layerId")
            if (
                type(layer) is not int
                or layers.get(layer) not in _COPPER
                or not row.data.get("path")
            ):
                findings.append(Finding("ROUTING_NOT_ASSESSED", (row.line,)))
        elif row.kind in ("POUR", "POURED", "LAYER_FILL", "FILL"):
            copper.append(row)
            findings.append(Finding("ROUTING_NOT_ASSESSED", (row.line,)))
        elif row.kind in ("REGION", "PROHIBIT"):
            regions.append(row)
            if row.data.get("regionType") != "PROHIBIT" or not row.data.get("path"):
                findings.append(Finding("REGION_UNRESOLVED", (row.line,)))
        elif row.kind in ("POLY", "STRING", "DIMENSION"):
            layer = row.data.get("layerId")
            if (
                type(layer) is not int
                or layer not in layers
                or layer not in (3, 4, 9, 10, 11, 13, 14)
            ):
                findings.append(Finding("ROUTING_NOT_ASSESSED", (row.line,)))
        elif row.kind == "PRIMITIVE" and set(row.data) <= {
            "color",
            "display",
            "pick",
            "transparency",
            "viewMode",
        }:
            continue
        elif row.kind == "ELE_PLACEHOLDER" and set(row.data) == {"dataType", "max"}:
            continue
        elif row.kind == "PANELIZE" and row.data.get("on") is False:
            continue
        elif row.kind not in _NON_ROUTING:
            findings.append(Finding("ROUTING_NOT_ASSESSED", (row.line,)))
    return RoutingEvidence(
        tuple(tracks),
        tuple(vias),
        tuple(findings),
        tuple(tears),
        tuple(copper),
        tuple(regions),
        layers,
    )


def rectangle(path: object, *, inner: bool) -> tuple[tuple[float, float], ...]:
    """左上角起算。圆角板框用内接弦保守缩小，禁止区用外矩形扩大。"""
    if (
        not isinstance(path, list)
        or len(path) != 7
        or path[0] != "R"
        or any(type(n) not in (float, int) or not isfinite(n) for n in path[1:])
    ):
        raise ValueError("板框或禁止区矩形无效")
    x, y, w, h, rotation, r = (Decimal(str(n)) for n in path[1:])
    if rotation or min(w, h) <= 0 or r < 0 or 2 * r > min(w, h):
        raise ValueError("板框或禁止区几何未支持")
    a, b = x + w, y - h
    points = [(x, y), (a, y), (a, b), (x, b)]
    if r and inner:
        points = [
            (x + r, y),
            (a - r, y),
            (a, y - r),
            (a, b + r),
            (a - r, b),
            (x + r, b),
            (x, b + r),
            (x, y - r),
        ]
    return tuple((float(i), float(j)) for i, j in dict.fromkeys(points))


def prohibited_boxes(host: HostPcb) -> tuple[tuple[float, float, float, float], ...]:
    boxes = []
    for row in inspect_routing(host).regions:
        paths = row.data.get("path")
        if row.data.get("regionType") != "PROHIBIT" or not isinstance(paths, list) or not paths:
            raise ValueError("禁止区域未核实")
        for path in paths:
            points = rectangle(path, inner=False)
            boxes.append((points[0][0], points[2][1], points[2][0], points[0][1]))
    return tuple(boxes)


def board_outline(host: HostPcb) -> tuple[tuple[float, float], ...]:
    """读取单一折线板框，保留凹角。带内洞或曲线时不以外接矩形替代。"""
    records = [row for row in host.document.records if row.kind == "BOARD"]
    edges = [
        r
        for r in host.document.records
        if (r.kind in ("LINE", "ARC", "POLY") and r.data.get("layerId") == 11)
        or r.data.get("polyType") == "BOARD_OUTLINE"
    ]
    if edges:
        r = edges[0]
        path_value = r.data.get("path")
        if (
            records
            or len(edges) != 1
            or r.kind != "POLY"
            or r.data.get("layerId") != 11
            or (
                r.data.get("polyType") != "BOARD_OUTLINE"
                and not (
                    r.data.get("polyType") == "NORMAL"
                    and r.data.get("netName") == ""
                    and isinstance(path_value, list)
                    and path_value[:1] == ["R"]
                )
            )
            or inspect_routing(host).layers.get(11) != "OUTLINE"
        ):
            raise ValueError("板框图元不唯一或层号未核实")
        poly = r.data.get("path")
        if isinstance(poly, list) and poly[:1] == ["R"]:
            return rectangle(poly, inner=True)
        path: object = [poly]
    elif len(records) != 1 or records[0].local_id != "BOARD":
        raise ValueError("板框缺失或冲突")
    else:
        path = records[0].data.get("path")
    if not isinstance(path, list) or len(path) != 1 or not isinstance(path[0], list):
        raise ValueError("板框路径不唯一")
    ring = path[0]
    if len(ring) < 7 or ring[2] != "L":
        raise ValueError("板框路径不支持")
    points = []
    i = 0
    while i < len(ring):
        if i and ring[i] == "L":
            i += 1
        if i + 1 >= len(ring) or any(type(n) not in (int, float) for n in ring[i : i + 2]):
            raise ValueError("板框路径不支持")
        points.append((ring[i], ring[i + 1]))
        i += 2
    if points[-1] == points[0]:
        points.pop()
    return tuple(points)
