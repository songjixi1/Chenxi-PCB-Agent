"""在宿主现有器件中找唯一的历史布局映射。只生成布局建议，不导入母版。"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

import contracts as c
from eda_agent.material_values import equivalent_value
from eda_agent.module_engine.net_classifier import net_classes_for_preview

from .generic_board import _orient_bottom, plan_pose, rot_pt

Row = dict[str, Any]
Mapping = dict[str, str]
_SEARCH_LIMIT = 20000


def _layout(card: Row) -> tuple[str, dict[str, Row], dict[str, Row]]:
    layout = card["pcb_layout"]
    anchor = layout["anchor_designator"]
    parts = {p["designator"]: p for p in card["components"]}
    poses = {p["designator"]: p for p in layout["members"]}
    if (
        len(parts) < 2
        or len(parts) != len(card["components"])
        or len(poses) != len(layout["members"])
        or parts.keys() != poses.keys()
        or len({p["uid"] for p in parts.values()}) != len(parts)
        or parts[anchor]["uid"] != layout["anchor_uid"]
        or poses[anchor]["dx_mil"] != 0
        or poses[anchor]["dy_mil"] != 0
    ):
        raise ValueError("母版成员或核心身份不完整")
    for d, p in poses.items():
        if (
            not d
            or not p["uid"]
            or p["uid"] != parts[d]["uid"]
            or p["side"] not in ("Top", "Bottom")
            or not all(math.isfinite(p[k]) for k in ("dx_mil", "dy_mil", "angle_deg"))
        ):
            raise ValueError("母版位姿或板面无效")
    return anchor, parts, poses


def place_layout(card: Row, match: Row, pose: list[float]) -> dict[str, list[float]]:
    """围绕历史核心旋转整组，再平移至目标核心。两面均使用板上世界角度。"""
    anchor, parts, poses = _layout(card)
    mapping = match["mapping"]
    if (
        match["status"] != "MATCHED"
        or mapping.keys() != parts.keys()
        or len(set(mapping.values())) != len(parts)
        or not all(mapping.values())
        or mapping[anchor] != match["anchor"]
        or len(pose) != 3
        or not all(map(math.isfinite, pose))
    ):
        raise ValueError("仅可变换完整、唯一且已匹配的布局和有限目标位姿")
    x, y, angle = pose
    delta = angle - poses[anchor]["angle_deg"]
    result = {}
    for d, p in poses.items():
        if mapping[d] in match.get("separate", ()):
            continue
        dx, dy = rot_pt(p["dx_mil"], p["dy_mil"], delta)
        result[mapping[d]] = list(plan_pose((x + dx, y + dy, p["angle_deg"] + delta)))
    return result


def _geometry(part: Row) -> tuple[Any, ...]:
    """只比较原始局部几何，排除实例身份、外部网名和绝对位置。"""
    if (
        not part["bbox"]
        or not part["pads"]
        or any(pad["net"] != part["pin_nets"][pad["num"]] for pad in part["pads"])
    ):
        raise ValueError("封装几何或焊盘网络缺证")

    def shapes(key: str) -> list[Row]:
        return sorted(
            ({k: v for k, v in pad.items() if k not in ("id", "net")} for pad in part.get(key, [])),
            key=lambda p: (p.get("num", ""), p["x"], p["y"]),
        )

    return (
        part["bbox"],
        part.get("body_bbox"),
        part.get("pad_bbox"),
        shapes("pads"),
        shapes("holes"),
    )


def _package_geometry(part: Row) -> tuple[Any, ...]:
    """把已投影的底面实例还原到封装原坐标，母版和目标板使用同一基准。"""
    pending = part.get("local_mirror_pending")
    if pending is True and part["side"] != "Bottom":
        raise ValueError("封装投影状态与板面不符")
    if part["side"] == "Bottom" and pending is False:
        # 底面投影是关于局部 X 轴的镜像，其逆变换相同。只处理副本，保留图板实读。
        part = dict(
            part,
            pads=[dict(p) for p in part["pads"]],
            holes=[dict(h) for h in part.get("holes", [])],
        )
        _orient_bottom(part)
    return _geometry(part)


def _masters(card: Row, parts: dict[str, Row], poses: dict[str, Row]) -> dict[str, Row]:
    if "master_board" not in card:
        return {}
    board = card["master_board"]
    rows = {p["des"]: p for p in board["components"]}
    if (
        not card["master_cbb_sha256"]
        or board["archive_sha256"] != card["master_cbb_sha256"]
        or rows.keys() != parts.keys()
        or len(rows) != len(board["components"])
        or any(
            p["uid"] != parts[d]["uid"]
            or p["side"] != poses[d]["side"]
            or p["fp_uuid"] != parts[d]["footprint_uuid"]
            or not p["fp_verified"]
            or p.get("fp_reference_conflict")
            or p["pin_nets"] != parts[d]["pin_nets"]
            for d, p in rows.items()
        )
    ):
        raise ValueError("母版封装证据与卡片不符")
    return rows


def _material(source: Row, target: Row) -> bool:
    # 倍率前缀区分大小写，不将同封装或同器件系列视为同料。
    mpn, value = source.get("mpn"), source.get("value")
    return (
        bool(mpn or value)
        and (not mpn or mpn == target.get("mpn"))
        and equivalent_value(str(value or ""), str(target.get("val") or ""))
    )


class _Evidence:
    def __init__(self, board: Row, graph: c.UnifiedCircuitGraph):
        self.graph = graph
        self.rows = {p["des"]: p for p in board["components"]}
        if (
            board["archive_sha256"] != graph.provenance.archive_sha256
            or board["pcb_doc_uuid"] != graph.project.primary_pcb_doc_uuid
            or graph.provenance.source_conflicts
            or len(self.rows) != len(board["components"])
            or {p["uid"] for p in self.rows.values()} != graph.components.keys()
            or len(self.rows) != len(graph.components)
            or len({p["pid"] for p in self.rows.values()}) != len(self.rows)
        ):
            raise ValueError("图板基线、主板或器件身份不一致")
        self.pins: dict[str, list[c.PinEntity]] = defaultdict(list)
        self.pads: dict[str, list[c.PadEntity]] = defaultdict(list)
        self.owners: dict[str, set[str]] = defaultdict(set)
        self.branches: dict[str, list[set[str]]] = defaultdict(list)
        self.local: set[str] = set()
        self.bad: set[str] = set()
        for p in self.rows.values():
            for pad in p["pads"]:
                self.owners[pad["net"]].add(p["uid"])
        for pin in graph.pins.values():
            self.pins[pin.component_unique_id].append(pin)
            for name in (pin.resolved_net, pin.archive_net, pin.live_net):
                if name:
                    self.owners[name].add(pin.component_unique_id)
        for entity in graph.pads.values():
            self.pads[entity.component_unique_id].append(entity)
            if entity.pcb_net:
                self.owners[entity.pcb_net].add(entity.component_unique_id)
        classes = net_classes_for_preview(graph)
        self.nets = {net.net_name: net for net in graph.nets.values() if net.net_name}
        self.classes = {net.net_name: classes[k] for k, net in graph.nets.items() if net.net_name}
        self.conflicts = {net.net_name for net in graph.nets.values() if net.has_conflict}
        for name, net in self.nets.items():
            self.owners[name].update(graph.pins[k].component_unique_id for k in net.pin_keys)
            self.owners[name].update(graph.pads[k].component_unique_id for k in net.pad_keys)
        for wire in graph.local_wires.values():
            pins = [graph.pins[k] for k in wire.connected_pin_keys]
            names = {p.resolved_net for p in pins}
            if wire.explicit_net_name:
                names.add(wire.explicit_net_name)
            if len(names) != 1 or any(p.doc_uuid != wire.page_doc_uuid for p in pins):
                self.bad.update(wire.connected_pin_keys)
                continue
            name = names.pop()
            if (
                name
                and len(set(wire.connected_pin_keys)) > 1
                and all(p.contact_state == c.ContactState.ENDPOINT for p in pins)
            ):
                self.local.update(wire.connected_pin_keys)
                self.branches[name].append({p.component_unique_id for p in pins})

    def verified(self, row: Row) -> bool:
        uid = row["uid"]
        part = self.graph.components[uid]
        place = self.graph.pcb_placements.get(uid)
        nets = row["pin_nets"]
        pins = {pin.pin_number: pin for pin in self.pins[uid]}
        manufacturer = row.get("part_identity", {}).get("Manufacturer Part")
        if (
            not uid
            or not row["des"]
            or part.unique_id != uid
            or part.designator != row["des"]
            or part.pcb_primitive_id != row["pid"]
            or part.footprint_uuid != row["fp_uuid"]
            or not part.library_verified
            or not row["fp_verified"]
            or not row["fp_uuid"]
            or row.get("fp_reference_conflict")
            or (manufacturer and manufacturer != [row.get("mpn")])
            or ("layer" in row and row["layer"] != (1 if row["side"] == "Top" else 2))
            or row.get("locked")
            or not place
            or place.locked
            or place.component_unique_id != uid
            or place.primitive_id != row["pid"]
            or place.side != row["side"]
            or place.doc_uuid != self.graph.project.primary_pcb_doc_uuid
            or any(
                row[k] != value
                for k, value in (("x", place.x_mil), ("y", place.y_mil), ("ang", place.angle_deg))
                if k in row
            )
            or part.value != (row.get("val") or row.get("mpn") or None)
            or part.attributes.get("historical.mpn", "") != (row.get("mpn") or "")
            or not nets
            or pins.keys() != nets.keys()
            or len(pins) != len(self.pins[uid])
            or {pad["num"] for pad in row["pads"]} != nets.keys()
            or Counter((p["id"], p["num"], p["net"]) for p in row["pads"])
            != Counter((e.pad_id, e.pad_number, e.pcb_net) for e in self.pads[uid])
        ):
            return False
        for pad in self.pads[uid]:
            pin = pins[pad.pad_number]
            net = nets[pad.pad_number]
            if (
                not pad.pad_number
                or pad.doc_uuid != place.doc_uuid
                or pad.pcb_net != net
                or self.graph.pins.get(pin.pin_key) != pin
                or pin.doc_uuid not in part.schematic_doc_uuids
                or pad.matched_pin_keys != [pin.pin_key]
                or pin.pin_key in self.bad
                or pad.match_state in ("CONFLICT", "AMBIGUOUS", "UNMAPPED")
                or pin.net_conflict
                or pin.geometry_conflict
                or net in self.conflicts
                or pin.resolved_net != net
                or pin.archive_net not in (None, net)
                or pin.live_net not in (None, net)
            ):
                return False
            # 派生图会用焊盘网名填充 resolved_net。匿名网须另有同页导线佐证。
            if net:
                entity = self.nets.get(net)
                if (
                    entity is None
                    or pin.pin_key not in entity.pin_keys
                    or (entity.pad_keys and pad.pad_key not in entity.pad_keys)
                    or pin.contact_state != "ENDPOINT"
                    or pad.match_state == "BOTH_EMPTY"
                    or not (pin.archive_net or pin.live_net or pin.pin_key in self.local)
                    or (pad.match_state == "MISSING_EVIDENCE" and pin.pin_key not in self.local)
                ):
                    return False
            elif pin.contact_state != "NO_CONTACT":
                return False
        return True

    def reachable(self, selected: set[str], root: str, nets: set[str] | None = None) -> set[str]:
        """共享网只能用未合并的局部分支证明归属，地网不单独作证。"""
        groups = []
        for target in self.owners if nets is None else nets:
            if not target or self.classes.get(target) == c.NetClass.GROUND:
                continue
            owners = self.owners[target]
            if owners <= selected and self.classes.get(target) != c.NetClass.POWER:
                groups.append(owners)
            else:
                groups.extend(branch for branch in self.branches[target] if branch <= selected)
        found = {root}
        while True:
            size = len(found)
            for group in groups:
                if group & found:
                    found.update(group)
            if len(found) == size:
                return found


def _extend(
    source: Row, target: Row, nets: Mapping, ports: Mapping, evidence: _Evidence
) -> Mapping | None:
    result = nets.copy()
    for number, name in source["pin_nets"].items():
        other = target["pin_nets"][number]
        if not name:
            if other:
                return None
            continue
        if not other or (name in result and result[name] != other):
            return None
        if name not in result:
            if other in result.values():
                return None
            kind = evidence.classes.get(other)
            expected = ports.get(name)
            if kind in ("POWER", "GROUND") and expected != kind:
                return None
            if expected in ("POWER", "GROUND") and kind != expected:
                return None
            result[name] = other
    return result


def _review(anchor: str, reason: str) -> Row:
    return dict(anchor=anchor, mapping={}, status="REVIEW", reason=reason)


def _match(card: Row, board: Row, graph: c.UnifiedCircuitGraph, allow_separate: bool) -> list[Row]:
    from .layout_preview import _is_connector_part

    core, parts, poses = _layout(card)
    anchors = sorted(p["des"] for p in board["components"] if _material(parts[core], p))
    if not anchors:
        return []
    evidence = _Evidence(board, graph)
    masters = _masters(card, parts, poses)
    ports = {p["name"]: p["net_class"] for p in card["ports"]}
    private = set(card["private_nets"])
    used = {v for p in parts.values() for v in p["pin_nets"].values() if v}
    if used != private | ports.keys() or private & ports.keys() or len(ports) != len(card["ports"]):
        raise ValueError("母版网络边界不完整")

    domains: dict[str, list[str]] = {}
    targets = sorted(evidence.rows.items())
    for d, part in parts.items():
        geometry = _package_geometry(masters[d]) if masters else None
        domains[d] = [
            name
            for name, row in targets
            if _material(part, row)
            and row["pin_nets"].keys() == part["pin_nets"].keys()
            and (
                poses[d]["side"] == row["side"]
                or (
                    allow_separate
                    and d != core
                    and masters
                    and _is_connector_part(dict(masters[d], des=""))
                    and _is_connector_part(dict(row, des=""))
                )
            )
            and (
                geometry == _package_geometry(row)
                if masters
                else part["footprint_uuid"] == row["fp_uuid"]
            )
        ]
    others = sorted(parts.keys() - {core})
    rows = evidence.rows
    possible = {rows[name]["uid"] for d in others for name in domains[d]}
    results: list[Row] = []
    budget = _SEARCH_LIMIT

    def search(mapping: Mapping, nets: Mapping, solutions: list[Mapping]) -> None:
        nonlocal budget
        if len(mapping) == len(parts):
            selected = {rows[d]["uid"] for d in mapping.values()}
            if all(evidence.owners[nets[n]] <= selected for n in private) and (
                evidence.reachable(selected, rows[mapping[core]]["uid"], set(nets.values()))
                == selected
            ):
                solutions.append(mapping)
            return
        d = order[len(mapping) - 1]
        for name in choices[d]:
            budget -= 1
            if budget < 0 or len(solutions) > 1:
                return
            if name not in mapping.values():
                extended = _extend(parts[d], rows[name], nets, ports, evidence)
                if extended is not None:
                    search({**mapping, d: name}, extended, solutions)

    for anchor in anchors:
        if anchor not in domains[core] or not all(domains.values()):
            results.append(_review(anchor, "物料、封装、脚号或板面不符，缺少完整候选"))
            continue
        solutions: list[Mapping] = []
        nets = _extend(parts[core], rows[anchor], {}, ports, evidence)
        if nets is not None:
            # 先在全部可能外围件上求可达上界，排除其他通道，再对每个解核实私网与实际归属。
            uid = rows[anchor]["uid"]
            reachable = evidence.reachable(possible | {uid}, uid)
            choices = {
                d: [name for name in domains[d] if rows[name]["uid"] in reachable] for d in others
            }
            if all(choices.values()):
                order = sorted(others, key=lambda d: len(choices[d]))
                search({core: anchor}, nets, solutions)
        if budget < 0:
            return [_review(a, "候选组合过多，无法证明映射唯一") for a in anchors]
        if not solutions:
            results.append(_review(anchor, "引脚拓扑、网络边界或局部分支无法证明归属"))
        elif len(solutions) > 1:
            results.append(_review(anchor, "同一核心存在多组可行映射"))
        elif not all(evidence.verified(rows[d]) for d in solutions[0].values()):
            results.append(_review(anchor, "图板证据不全、冲突或成员已锁定"))
        else:
            separate = sorted(
                name for d, name in solutions[0].items() if poses[d]["side"] != rows[name]["side"]
            )
            if len(parts) - len(separate) < 2:
                results.append(_review(anchor, "同面成员不足，保留独立布局"))
                continue
            results.append(
                dict(
                    anchor=anchor,
                    mapping=solutions[0],
                    status="MATCHED",
                    reason=(
                        "逐脚拓扑一致，异面接口单独布局，保留目标板面"
                        if separate
                        else "封装、物料、板面与逐脚拓扑一致，模块归属唯一"
                    ),
                    **({"separate": separate} if separate else {}),
                )
            )
    counts = Counter(d for r in results for d in r["mapping"].values())
    return [
        _review(r["anchor"], "多个核心争用同一成员")
        if any(counts[d] > 1 for d in r["mapping"].values())
        else r
        for r in results
    ]


def match_layout(
    card: Row, board: Row, graph: c.UnifiedCircuitGraph, *, allow_separate: bool = False
) -> list[Row]:
    """输入已核验的独立母版卡，可附带同哈希的原始 master_board 以核对重编号封装。"""
    try:
        return _match(card, board, graph, allow_separate)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return [_review("", "母版或目标图板的身份、布局或网络证据不完整")]
