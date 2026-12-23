"""校验同一工程首尾归档之间的原理图与主 PCB 证据。"""

import json
from typing import Any

from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.eda_adapter.offline import _finite, _unique
from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.pin_geometry import GeometryReadback, GeometryScope
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.symbols import bind_pins, symbol_roles

from .archive_graph import (
    GraphInspection,
    LivePins,
    _instance_reference,
    _net_binding,
    inspect_snapshot,
)


def _netlist(raw: object, project: str) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError("网表缺失")
    parsed = json.loads(raw, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    if (
        not isinstance(parsed, dict)
        or parsed.get("projectId") != project
        or parsed.get("version") != "2.0.0"
    ):
        raise ValueError("网表工程身份或格式不符")
    components = parsed.get("components")
    if not isinstance(components, dict) or not components:
        raise ValueError("网表器件缺失")
    for uid, component in components.items():
        if (
            not isinstance(component, dict)
            or not isinstance(component.get("props"), dict)
            or component["props"].get("Unique ID") != uid
        ):
            raise ValueError("网表实例身份不符")
        pins = component.get("pinInfoMap")
        if (
            not isinstance(pins, dict)
            or not pins
            or any(
                not isinstance(row, dict)
                or row.get("number") != num
                or not isinstance(row.get("net"), str)
                for num, row in pins.items()
            )
        ):
            raise ValueError("网表引脚缺证")
    return components


def _geometry(item: dict[str, Any], scope: GeometryScope) -> GeometryReadback:
    response = item.get("result")
    if (
        not isinstance(response, dict)
        or response.get("ok") is not True
        or not isinstance(response.get("value"), list)
    ):
        raise ValueError("引脚几何读回失败")
    rows = []
    prefix = scope.primitive + "-"
    for pin in response["value"]:
        if (
            not isinstance(pin, dict)
            or not isinstance(pin.get("pinId"), str)
            or not pin["pinId"].startswith(prefix)
        ):
            raise ValueError("引脚不属于当前实例")
        rows.append(dict(pin, pinId=pin["pinId"][len(prefix) :]))
    return GeometryReadback(scope, "10mil", "up", dict(ok=True, value=rows))


def with_supplement(
    snapshot: SchematicSnapshot,
    *,
    project: str,
    board: str,
    primary: str,
    version: str,
    live: dict[str, object],
) -> GraphInspection:
    sch = _netlist(live.get("sch"), project)
    pcb = _netlist(live.get("pcb"), project)
    if sch.keys() != pcb.keys():
        raise ValueError("原理图与主板网表实体集合不一致")
    docs = {d.uuid: d for d in snapshot.documents}
    owners = {o.page: o.schematic for o in snapshot.owners if o.board == board}
    roles = symbol_roles(snapshot)
    points = live.get("geometry")
    if not isinstance(points, list):
        raise ValueError("几何证据缺失")
    by_part = {(q["page"], q["primitiveId"]): q for q in points}
    if len(by_part) != len(points):
        raise ValueError("重复的图页实例几何证据")
    refs: dict[str, str] = {}
    nets = []
    geometry = []
    for b in bind_pins(snapshot):
        i = b.instance
        symbol = i.symbol or ""
        if b.page not in owners or roles.get(symbol) != "PART":
            continue
        uid = i.uid
        b = _net_binding(b)
        if not uid or uid not in sch or uid in refs or b.findings:
            raise ValueError("原理图实体缺失、重复或未绑定")
        left, right = sch[uid]["props"], pcb[uid]["props"]
        fp = left.get("Footprint")
        device = left.get("Device")
        if (
            not isinstance(fp, str)
            or fp not in docs
            or docs[fp].kind != "FOOTPRINT"
            or not isinstance(device, str)
            or device not in docs
            or docs[device].kind != "DEVICE"
            or any(left.get(k) != right.get(k) for k in ("Device", "Footprint", "Designator"))
            or left.get("Designator") != i.designator
            or left.get("Symbol") != symbol
        ):
            raise ValueError("实例库引用或位号冲突")
        for key in ("Device", "Footprint"):
            ref = _instance_reference(b, key)
            if ref != left[key] and (key == "Device" or ref is not None):
                raise ValueError("归档实例与网表不一致")
        refs[uid] = fp
        pins = sch[uid]["pinInfoMap"]
        if set(pins) != {p.number for p in b.pins}:
            raise ValueError("原理图引脚集合不符")
        for p in b.pins:
            nets.append((Terminal(b.page, uid, p.source.local_id), pins[p.number]["net"]))
        primitive = i.source.local_id
        point = by_part.pop((b.page, primitive), None)
        if point is None:
            raise ValueError("实例缺少几何读回")
        scope = GeometryScope(
            project,
            owners[b.page] or "",
            b.page,
            docs[b.page].version or "",
            primitive,
            symbol,
            docs[symbol].version or "",
        )
        geometry.append(_geometry(point, scope))
    if by_part or refs.keys() != pcb.keys():
        raise ValueError("归档与网表实例集合不符")
    host = read_host_pcb(
        snapshot,
        board=board,
        primary_pcb=primary,
        expected_version=version,
        effective_footprints=refs,
    )
    if (
        host.findings
        or len(host.components) != len(refs)
        or {c.uid for c in host.components} != refs.keys()
    ):
        raise ValueError("主板焊盘或封装证据不足")
    for c in host.components:
        actual = pcb[c.uid or ""]
        pads = actual["pinInfoMap"]
        if (
            c.device != actual["props"]["Device"]
            or c.designator != actual["props"]["Designator"]
            or {p.number for p in c.pad_nets} != pads.keys()
            or any(p.net != pads[p.number]["net"] for p in c.pad_nets)
        ):
            raise ValueError("主板归档与 PCB 网表冲突")
    versions = tuple((key, docs[key].version or "") for key in sorted(owners))
    supplement = LivePins(project, versions, tuple(geometry), tuple(nets))
    return inspect_snapshot(
        snapshot,
        project=project,
        board=board,
        primary=primary,
        version=version,
        supplement=supplement,
        effective_footprints=refs,
    )
