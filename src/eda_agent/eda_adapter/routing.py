"""离线收集宿主 PCB 的布线证据。只区分图元用途，不推断物理层叠或焊盘连通性。"""

import json
from dataclasses import dataclass

from .pcb import HostPcb
from .records import Atom
from .schematic import Finding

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
        "LAYER_FILL",
        "SILK_OPTS",
    }
)


@dataclass(frozen=True, slots=True)
class RoutingEvidence:
    # 保留原图元及行号，空网名、不可见、锁定均不排除已有布线。
    tracks: tuple[Atom, ...]
    vias: tuple[Atom, ...]
    findings: tuple[Finding, ...]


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
        elif row.kind not in _NON_ROUTING:
            findings.append(Finding("ROUTING_NOT_ASSESSED", (row.line,)))
    return RoutingEvidence(tuple(tracks), tuple(vias), tuple(findings))


def board_outline(host: HostPcb) -> tuple[tuple[float, float], ...]:
    """读取单一折线板框，保留凹角。带内洞或曲线时不以外接矩形替代。"""
    records = [row for row in host.document.records if row.kind == "BOARD"]
    if len(records) != 1 or records[0].local_id != "BOARD":
        raise ValueError("板框缺失或冲突")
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
