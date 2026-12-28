"""在核实过的正片铜层中，以同网有效重叠和贯穿孔构建连通分量。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import networkx as nx  # type: ignore[import-untyped]
import shapely as sh  # type: ignore[import-untyped]

Row = dict[str, Any]


def link_copper(
    shapes: Row, pads: list[Row], layers: dict[str, int], graphs: dict[str, Any]
) -> None:
    """只证明归档几何接触。焊盘取内切圆，跨层仅允许普通过孔和明确金属化通孔。"""
    objects: dict[tuple[str, int], list[tuple[Any, Any]]] = defaultdict(list)
    material = nx.Graph()
    ends = set()

    def add(net: str, layer: int, key: Any, shape: Any) -> None:
        if net in graphs and layer in layers.values() and shape.area > 0:
            objects[net, layer].append((key, shape))

    for i, item in enumerate(shapes["areas"]):
        add(item["net"], item["code"], ("铜片", i), item["shape"])
    for i, item in enumerate(shapes["tracks"]):
        add(
            item["net"],
            item["code"],
            ("线", i),
            sh.LineString(item["points"]).buffer(item["w"] / 2),
        )
    for i, item in enumerate(shapes["vias"]):
        pt = sh.Point(item["at"])
        ring = pt.buffer(item["d"] / 2).difference(pt.buffer(item["drill"] / 2))
        for layer in layers.values():
            if layer not in item["excluded"]:
                add(item["net"], layer, ("孔", i), ring)
    for pad in pads:
        net = pad.get("net")
        if net not in graphs or not pad["radius"] or not pad.get("key"):
            continue
        point = sh.Point(pad["xy"])
        disk = point.buffer(pad["radius"])
        if drill := pad.get("drill_radius"):
            disk = disk.difference(point.buffer(drill))
        names = list(layers) if pad.get("plated") else list(pad["layers"])
        if len(names) > 1 and not pad.get("plated"):
            continue
        for name in names:
            if name in layers and layers[name] not in pad.get("excluded", ()):
                key = ("盘", net, pad["key"])
                add(net, layers[name], key, disk)
                ends.add(key)
    for pack in objects.values():
        parts = [v for _, v in pack]
        tree = sh.STRtree(parts)
        left, right = tree.query(parts, predicate="intersects")
        for i, j in zip(left, right, strict=True):
            if i < j and parts[i].intersection(parts[j]).area > 1e-6:
                material.add_edge(pack[i][0], pack[j][0])
    for idx, group in enumerate(nx.connected_components(material)):
        for _, net, identity in group & ends:
            graphs[net].graph.setdefault("islands", {})[identity] = idx
