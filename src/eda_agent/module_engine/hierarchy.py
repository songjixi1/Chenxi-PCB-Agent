"""Read-only hierarchical projection. Hints never change partition membership."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

import contracts as c

from .clustering import component_kind, partition_modules, verify_partition_conservation
from .decision_history import net_members
from .net_classifier import net_classes_for_preview

Row = dict[str, Any]


def module_uid(anchors: Iterable[str], members: Iterable[str]) -> str:
    identity = json.dumps([sorted(anchors), sorted(members)], separators=(",", ":"))
    return "hmt-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def module_identities(partition: c.ModulePartitionResult) -> dict[str, str]:
    result = {
        m.module_id: module_uid(m.anchor_component_ids, m.member_component_ids)
        for m in partition.modules
    }
    if len(set(result.values())) != len(result) or result.keys() & set(result.values()):
        raise ValueError("模块身份冲突，请复核分区")
    return result


def resolve_module_ref(
    modules: Iterable[Row],
    ref: object,
    *,
    components_by_uid: Mapping[str, c.ComponentEntity] | None = None,
) -> Row:
    """按模块 ID、UID、锚点或给定的成员位号查找，多个字段命中同一模块只计一次。"""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("模块标识必须为非空字符串")
    hits = [
        module
        for module in modules
        if ref
        in (module.get("module_id"), module.get("module_uid"), module.get("anchor_designator"))
        or (
            components_by_uid is not None
            and any(
                components_by_uid[uid].designator == ref
                for group in module["sub_groups"].values()
                for uid in group
            )
        )
    ]
    if not hits:
        raise ValueError(f"模块标识 {ref!r} 不存在，请核对当前分区")
    if len(hits) != 1:
        raise ValueError(f"模块标识 {ref!r} 存在歧义，命中 {len(hits)} 个模块，请使用唯一标识")
    return hits[0]


class Topology:
    """Index by UID and scoped net key. Display names are never graph edges."""

    def __init__(
        self,
        graph: c.UnifiedCircuitGraph,
        partition: c.ModulePartitionResult | None,
        board: Row | None,
    ):
        self.graph = graph
        self.partition = partition if partition is not None else partition_modules(graph)
        if (
            self.partition.graph_digest != graph.graph_digest
            or not verify_partition_conservation(self.partition, graph)["passed"]
        ):
            raise ValueError("模块分区与图不一致")
        self.ids = module_identities(self.partition)
        self.owner = {
            u: self.ids[m.module_id] for m in self.partition.modules for u in m.member_component_ids
        }
        self.anchors = {
            a: self.ids[m.module_id] for m in self.partition.modules for a in m.anchor_component_ids
        }
        self.board = board or {}
        if (
            self.board.get("archive_sha256")
            and self.board["archive_sha256"] != graph.provenance.archive_sha256
        ):
            raise ValueError("几何与图来源摘要不一致")
        self.parts: dict[str, Row] = {}
        for part in self.board.get("components", []):
            uid = part.get("uid")
            if (
                uid not in graph.components
                or uid in self.parts
                or graph.components[uid].designator != part.get("des")
            ):
                raise ValueError("PCB 几何与图中器件身份不唯一或不一致")
            self.parts[uid] = part
        self.pins: dict[str, list[c.PinEntity]] = defaultdict(list)
        for pin in sorted(graph.pins.values(), key=lambda pin: pin.pin_key):
            self.pins[pin.component_unique_id].append(pin)
        self.kind = {
            u: component_kind(
                part, {(pin.pin_name or "").upper() for pin in self.pins[u]}, self.parts.get(u, {})
            )
            for u, part in graph.components.items()
        }
        self.members = net_members(graph)
        self.classes = net_classes_for_preview(graph)
        self.power = {k for k in self.members if self.classes[k] == c.NetClass.POWER}
        self.ground = {k for k in self.members if self.classes[k] == c.NetClass.GROUND}
        self.nets: dict[str, set[str]] = defaultdict(set)
        self.owners: dict[str, set[str]] = {}
        for k, ends in self.members.items():
            self.owners[k] = {self.owner[u] for u in ends if u in self.owner}
            for u in ends:
                self.nets[u].add(k)
        self.local: dict[str, set[str]] = defaultdict(set)
        # A common ground branch says nothing about the intended load.
        self.pin_net: dict[str, str] = {}
        self.ambiguous_pins: set[str] = set()
        for key in self.members:
            for pk in graph.nets[key].pin_keys:
                if pk in self.pin_net and self.pin_net[pk] != key:
                    self.ambiguous_pins.add(pk)
                self.pin_net[pk] = key
        for branch in graph.local_wires.values():
            keys = {self.pin_net.get(k) for k in branch.connected_pin_keys}
            if len(keys) != 1 or None in keys or not keys.isdisjoint(self.ground):
                continue
            peers = {graph.pins[k].component_unique_id for k in branch.connected_pin_keys}
            cores = peers & self.anchors.keys()
            for u in peers:
                self.local[u].update(cores - {u})
        self.modules = [self._module(m) for m in self.partition.modules]
        self.resources = self._resources()

    def name(self, key: str) -> str:
        return self.graph.nets[key].net_name

    def is_bypass(self, u: str) -> bool:
        nets = self.nets[u]
        return (
            self.kind[u] == "cap"
            and len(nets) == 2
            and bool(nets & self.power and nets & self.ground)
        )

    def _module(self, m: c.ModuleCandidate) -> Row:
        members = set(m.member_component_ids)
        anchors = sorted(m.anchor_component_ids)
        anchor = anchors[0] if len(anchors) == 1 else None
        mid = self.ids[m.module_id]
        private: set[str] = set()
        ports: dict[str, list[Row]] = {"POWER": [], "GROUND": [], "SIGNAL": []}
        for key in sorted({k for u in members for k in self.nets[u]}):
            net = self.graph.nets[key]
            if self.members[key] <= members:
                if max(len(net.pin_keys), len(net.pad_keys)) >= 2:
                    private.add(key)
                continue
            group = "POWER" if key in self.power else "GROUND" if key in self.ground else "SIGNAL"
            ports[group].append(
                dict(net=self.name(key), neighbors=sorted(self.owners[key] - {mid}))
            )
        direct = {k for u in anchors for k in self.nets[u]} & private - self.power - self.ground
        switch = {
            k
            for k in direct
            if any(self.kind[u] == "ind" and len(self.nets[u]) == 2 for u in self.members[k])
        }
        feedback = set()
        for k in direct:
            for pin_key in self.graph.nets[k].pin_keys:
                pin = self.graph.pins[pin_key]
                if pin.component_unique_id in anchors:
                    driver = self.graph.components[pin.component_unique_id].attributes.get(
                        "Role", ""
                    ).lower() in {"driver", "power driver", "gate driver"}
                    name = (pin.pin_name or "").upper()
                    if (
                        name in {"PH", "SW", "LX", "PHASE", "GATE", "DRV"}
                        or pin.electrical_type == "POWER_OUT"
                        or (driver and (pin.electrical_type == "OUTPUT" or name.startswith("OUT")))
                    ):
                        switch.add(k)
                    if name in {"FB", "SENSE", "VSENSE", "ISENSE", "ADJ", "COMP", "BIAS"}:
                        feedback.add(k)
            if sum(self.kind[u] == "res" for u in self.members[k]) >= 2:
                feedback.add(k)
        groups: dict[str, list[str]] = defaultdict(list)
        for u in sorted(members):
            nets, kind = self.nets[u], self.kind[u]
            if u in anchors:
                role = "core"
            elif m.member_roles.get(u) in {"双信号反馈外围", "信号偏置外围"}:
                role = "feedback_bias"
            elif kind == "connector":
                role = "interface"
            elif self.is_bypass(u):
                role = "decoupling"
            elif len(nets) == 2 and nets & switch:
                role = "power_loop"
            elif len(nets) == 2 and kind in {"res", "cap"} and nets & feedback:
                role = "feedback_bias"
            else:
                role = "peripheral"
            groups[role].append(u)
        return dict(
            module_uid=mid,
            module_id=m.module_id,
            category=(
                "INTERFACE"
                if anchor
                and self.kind[anchor] == "connector"
                and m.module_role == c.ModuleRole.SHARED_IO
                else m.module_role.value
            ),
            anchor_uid=anchor,
            anchor_designator=self.graph.components[anchor].designator if anchor else None,
            sub_groups=dict(groups),
            boundary_ports=ports,
            private_nets=sorted(map(self.name, private)),
        )

    def _distance(self, u: str, a: str) -> float | None:
        def xy(key: str) -> tuple[float, float] | None:
            part = self.parts.get(key)
            if part and "x" in part and "y" in part:
                return part["x"], part["y"]
            pose = self.graph.pcb_placements.get(key)
            return (pose.x_mil, pose.y_mil) if pose else None

        left, right = xy(u), xy(a)
        return math.dist(left, right) if left and right else None

    def _bypass_hints(self, uid: str, candidates: set[str]) -> Row:
        # Schematic coordinates are meaningful only within the same page.
        schematic = [
            (
                math.hypot(
                    p.location_mil.x_mil - q.location_mil.x_mil,
                    p.location_mil.y_mil - q.location_mil.y_mil,
                ),
                a,
            )
            for a in candidates
            for p in self.pins[uid]
            for q in self.pins[a]
            if p.doc_uuid == q.doc_uuid and p.location_mil and q.location_mil
        ]
        pcb = [(d, a) for a in candidates if (d := self._distance(uid, a)) is not None]
        facts: Row = dict(
            candidate_modules=sorted({self.anchors[a] for a in candidates}),
            candidate_anchors=sorted(candidates),
        )
        for label, rows in (("schematic", schematic), ("pcb", pcb)):
            if rows:
                distance, anchor = min(rows)
                facts[f"nearest_{label}_anchor"] = anchor
                facts[f"nearest_{label}_mil"] = round(distance, 3)
        return facts

    def _resources(self) -> list[Row]:
        rows = []
        pending = {a.component_unique_id: a for a in self.partition.ambiguous_components}
        attached = {
            u
            for m in self.partition.modules
            for u, role in m.member_roles.items()
            if role in {"信号偏置外围", "双信号反馈外围", "局部电源去耦外围"}
        }
        for u in sorted(self.graph.components.keys() - self.anchors.keys()):
            nets = self.nets[u]
            rails = nets & (self.power | self.ground)
            shared = {k for k in rails if len(self.owners[k]) > 1}
            if u in self.owner and not (
                shared
                and (
                    nets == rails or len({mid for k in nets - rails for mid in self.owners[k]}) > 1
                )
            ):
                continue
            candidates = {
                a
                for k in (nets & self.power or shared)
                for a in self.members[k]
                if a in self.anchors
            }
            local = {self.anchors[a] for a in self.local[u] if self.nets[a] & (nets - self.ground)}
            signal = {mid for k in nets - rails for mid in self.owners[k] if self.members[k] - {u}}
            evidence = local | signal
            status = "AMBIGUOUS_NEEDS_REVIEW"
            hint = None
            facts: Row = dict(
                rails=sorted(map(self.name, rails)),
                local_modules=sorted(local),
                signal_modules=sorted(signal),
            )
            if u in pending and self.is_bypass(u):
                mids = {self.ids[mid] for mid in pending[u].candidate_module_ids}
                candidates = {a for a, mid in self.anchors.items() if mid in mids}
                facts.update(self._bypass_hints(u, candidates))
            if any(self.graph.nets[k].has_conflict for k in nets):
                facts["reason"] = "NET_CONFLICT"
            elif u in pending:
                facts["reason"] = pending[u].reason_code.value
            elif u in attached and u in self.owner:
                status = "RESOLVED_TOPOLOGY"
                hint = self.owner[u]
            elif len(evidence) == 1 and (u not in self.owner or self.owner[u] in evidence):
                status = "RESOLVED_TOPOLOGY"
                hint = next(iter(evidence))
            elif not evidence and candidates and self.is_bypass(u):
                distances = sorted(
                    (d, a) for a in candidates if (d := self._distance(u, a)) is not None
                )
                if distances:
                    facts["nearest_mil"] = round(distances[0][0], 3)
                    facts["nearest_anchor"] = distances[0][1]
                if (
                    len(distances) == len(candidates)
                    and distances[0][0] <= 300
                    and (len(distances) == 1 or distances[1][0] - distances[0][0] >= 100)
                ):
                    near = self.anchors[distances[0][1]]
                    if self.owner.get(u, near) == near:
                        hint = near
                        status = "RESOLVED_PROXIMITY_HINT"
                    else:
                        facts["reason"] = "PARTITION_PROXIMITY_CONFLICT"
            rows.append(
                dict(
                    uid=u,
                    des=self.graph.components[u].designator,
                    ownership_status=status,
                    module_uid=hint,
                    partition_module_uid=self.owner.get(u),
                    evidence=facts,
                )
            )
        return rows

    def focus(self, ref: str | None) -> Row | None:
        if ref is None:
            return None
        return resolve_module_ref(self.modules, ref, components_by_uid=self.graph.components)

    def root(self) -> Row:
        return dict(
            graph_digest=self.graph.graph_digest,
            component_count=len(self.graph.components),
            net_count=len(self.graph.nets),
            power_rails=sorted(map(self.name, self.power)),
            ground_nets=sorted(map(self.name, self.ground)),
        )


def build_hierarchy(
    graph: c.UnifiedCircuitGraph,
    partition: c.ModulePartitionResult | None = None,
    board: Row | None = None,
) -> Row:
    topo = Topology(graph, partition, board)
    return dict(board=topo.root(), modules=topo.modules, shared_resources=topo.resources)
