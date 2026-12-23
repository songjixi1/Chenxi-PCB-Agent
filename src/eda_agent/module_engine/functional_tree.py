"""按功能组织导航，连接仍按原始网络保留。族标识只用于提名。"""

from collections import Counter, defaultdict
from typing import Any

from .hierarchy import Topology

Row = dict[str, Any]


def _pattern(
    t: Topology, m: Row, inputs: Row, excluded: set[str], pads: dict[str, Row]
) -> tuple[Any, list[str], list[str]]:
    """只接受能唯一对位的物料和脚表，按端点等价关系编号，保留供回网身份。"""

    def require(ok: Any, reason: str) -> None:
        if not ok:
            raise ValueError(reason)

    slots: dict[Any, tuple[str, list[str]]] = {}
    anchor = m["anchor_uid"]
    require(
        anchor and not m["function_evidence"].get("design", {}).get("pending"), "核心或归属待核"
    )
    group = {u for ids in m["sub_groups"].values() for u in ids}
    ports = {
        k: sorted(
            p.pin_number for p in t.pins[anchor] if t.pin_net.get(p.pin_key) == k and p.pin_number
        )
        for k in t.nets[anchor]
    }
    for role, ids in m["sub_groups"].items():
        for u in ids:
            part = t.parts.get(u, {})
            d = t.graph.components[u].designator
            require(u not in excluded and t.owner.get(u) == m["module_uid"], f"{d} 归属待核")
            require(
                d in inputs.get("parts", {})
                and part.get("fp_verified")
                and not part.get("fp_reference_conflict")
                and not part.get("local_mirror_pending")
                and not part.get("locked"),
                f"{d} 锁定或封装待核",
            )
            geom, mpn, val, _ = inputs["parts"][d]
            require((mpn or val) and part.get("fp_uuid"), f"{d} 物料待核")
            identity = tuple(
                tuple(sorted(part.get("part_identity", {}).get(k, [])))
                for k in ("Manufacturer", "Manufacturer Part", "Supplier Part")
            )
            require(all(len(values) <= 1 for values in identity), f"{d} 物料标注不唯一")
            nets: list[str] = []
            pins = []
            matched = set()
            require(part["pads"] and len(pads[u]) == len(part["pads"]), f"{d} 焊盘不全")
            for pad in part["pads"]:
                item = pads[u].get(pad["id"])
                if (
                    not item
                    or item.match_state.value != "MATCHED"
                    or len(item.matched_pin_keys) != 1
                ):
                    raise ValueError(f"{d} 焊盘对应待核")
                pk = item.matched_pin_keys[0]
                pin = t.graph.pins[pk]
                key = t.pin_net.get(pk, "")
                require(
                    key
                    and pk not in t.ambiguous_pins
                    and pin.component_unique_id == u
                    and pin.pin_number
                    and item.pad_number == pad["num"]
                    and item.pcb_net == pad.get("net") == pin.resolved_net == t.name(key),
                    f"{d} 图板接网待核",
                )
                matched.add(pk)
                nets.append(key)
                shape = tuple(
                    str(pad.get(k))
                    for k in (
                        "shape",
                        "pad_angle",
                        "layer_id",
                        "hole_type",
                        "hole_w",
                        "hole_h",
                    )
                )
                pins.append((pin.pin_number, pin.pin_name or "", tuple(ports.get(key, [])), shape))
            require(matched == {q.pin_key for q in t.pins[u]}, f"{d} 脚表不全")
            slot = (
                u != anchor,
                role,
                geom,
                mpn or "",
                val or "",
                identity,
                part["fp_uuid"],
                tuple(pins),
            )
            require(slot not in slots, "对称器件无法唯一对位")
            slots[slot] = d, nets
    order = sorted(slots)
    keys: dict[str, int] = {}
    wiring = []
    for slot in order:
        for key in slots[slot][1]:
            wiring.append(
                (
                    keys.setdefault(key, len(keys)),
                    key if key in t.power | t.ground else "",
                    bool(t.members[key] - group),
                )
            )
    return (tuple(order), tuple(wiring)), [slots[s][0] for s in order], list(keys)


def build_index(t: Topology, data: Row) -> Row:
    des = {u: comp.designator for u, comp in t.graph.components.items()}
    if not all(des.values()) or len(set(des.values())) != len(des):
        raise ValueError("功能树需要唯一位号，请先核对器件身份")
    families = {m.module_id: m.family_id for m in t.partition.modules}
    excluded = {r["uid"] for r in t.resources if r["ownership_status"] != "RESOLVED_TOPOLOGY"}
    pads: dict[str, Row] = defaultdict(dict)
    for pad in t.graph.pads.values():
        pads[pad.component_unique_id][pad.pad_id] = pad
    names = Counter(t.name(k) for k in t.members)
    labels = {k: t.name(k) if names[t.name(k)] == 1 else k for k in t.members}
    if len(set(labels.values())) != len(labels):
        labels = {k: k for k in t.members}
    owner = dict(des)
    nodes: Row = {}
    patterns: dict[Any, list[str]] = defaultdict(list)
    for m in data["modules"]:
        anchor = m["anchor_designator"] or m["module_id"]
        if anchor in nodes or (not m["anchor_designator"] and anchor in des.values()):
            raise ValueError("模块入口与板上其他位号重名")
        family = families[m["module_id"]]
        members = [u for ids in m["sub_groups"].values() for u in ids]
        owner.update(dict.fromkeys(members, anchor))
        node = nodes[anchor] = dict(
            module=m["module_id"], family=family, members=sorted(des[u] for u in members)
        )
        if family:
            try:
                pattern, slots, nets = _pattern(t, m, data.get("layout_inputs", {}), excluded, pads)
            except ValueError as exc:
                node["review"] = str(exc)
            else:
                patterns[family, pattern].append(anchor)
                node.update(slots=slots, nets=[labels[k] for k in nets])
    for peers in patterns.values():
        for d in peers:
            if len(peers) > 1:
                nodes[d]["peers"] = peers
            else:
                nodes[d]["review"] = "同族未找到逐脚一致实例"
    for u, d in des.items():
        if u not in t.owner:
            nodes[d] = dict(members=[d], kind=t.kind[u])
    edges: Row = {}
    for key, ends in sorted(t.members.items()):
        endpoints = sorted({owner[u] for u in ends})
        layer = "power" if key in t.power else "return" if key in t.ground else "signals"
        if len(endpoints) > 1 or layer != "signals":
            edges.setdefault(layer, []).append([labels[key], *endpoints])
    return dict(
        version=1,
        nodes=nodes,
        connections=edges,
        pinouts={
            d: [
                [
                    p.pin_number or p.pin_id,
                    p.pin_name,
                    labels.get(t.pin_net.get(p.pin_key, ""), p.resolved_net),
                ]
                for p in t.pins[u]
            ]
            for u, d in des.items()
        },
        poses={des[u]: [p["x"], p["y"], p["ang"]] for u, p in t.parts.items()},
        pending=sorted(des[u] for u in excluded),
    )
