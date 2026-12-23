"""仅以同页局部导线和主板逐脚实证复核待定成员，保留原始分区及人工裁定。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import contracts as c
from eda_agent.circuit_graph.source_guard import source_conflicts

from .clustering import verify_partition_conservation
from .decision_history import _refresh_boundaries
from .net_classifier import net_classes_for_preview

_ROLE = "双支路图板复核归属器件"
_RAILS = {c.NetClass.POWER, c.NetClass.GROUND}


class _Evidence:
    """只从同一个基线取证，避免前一项的推断成为后一项的依据。"""

    def __init__(self, graph: c.UnifiedCircuitGraph, base: c.ModulePartitionResult) -> None:
        self.g = graph
        self.classes = net_classes_for_preview(graph)
        # 电源、地的全网缺证只在能定位到支路外的缺证焊盘时隔离。
        # 支路自身的每个焊盘仍须一一匹配，信号网和无法定位的缺证不放行。
        self.localized_gaps = {
            k
            for k, net in graph.nets.items()
            if net.has_missing_evidence
            and self.classes[k] in _RAILS
            and any(
                dk in graph.pads
                and graph.pads[dk].match_state == c.EndpointMatchState.MISSING_EVIDENCE
                for dk in net.pad_keys
            )
        }
        board = graph.project.board_uuid
        self.pages = {
            doc.doc_uuid
            for doc in graph.documents
            if board
            and doc.board_uuid == board
            and doc.doc_type == c.DocType.SCHEMATIC_PAGE
            and doc.project_uuid == graph.project.project_uuid
        }
        hosts = [doc for doc in graph.documents if doc.doc_type == c.DocType.HOST_PCB]
        if (
            len(hosts) != 1
            or hosts[0].doc_uuid != graph.project.primary_pcb_doc_uuid
            or hosts[0].project_uuid != graph.project.project_uuid
            or hosts[0].board_uuid != board
        ):
            self.pages.clear()
        self.owners = {
            u: m.module_id
            for m in base.modules
            for u in m.member_component_ids
            if m.member_roles.get(u) != _ROLE
        }
        self.bad_identities = {
            r.component_unique_id for r in graph.cross_doc_identity if not r.matched or r.issues
        }
        self.shared = set(base.shared_component_ids)
        self.pending = {a.component_unique_id: a for a in base.ambiguous_components}
        self.pins: dict[str, list[str]] = defaultdict(list)
        self.pads: dict[str, list[str]] = defaultdict(list)
        self.matches: dict[str, list[str]] = defaultdict(list)
        self.wires: dict[str, list[str]] = defaultdict(list)
        self.pin_nets: dict[str, list[str]] = defaultdict(list)
        self.pad_nets: dict[str, list[str]] = defaultdict(list)
        self.number_counts: dict[tuple[str, str | None], int] = defaultdict(int)
        for k, pin in graph.pins.items():
            self.pins[pin.component_unique_id].append(k)
        for k, pad in graph.pads.items():
            self.pads[pad.component_unique_id].append(k)
            self.number_counts[pad.component_unique_id, pad.pad_number] += 1
            for pk in pad.matched_pin_keys:
                self.matches[pk].append(k)
        for k, branch in graph.local_wires.items():
            for pk in branch.connected_pin_keys:
                self.wires[pk].append(k)
        for k, net in graph.nets.items():
            for pk in net.pin_keys:
                self.pin_nets[pk].append(k)
            for dk in net.pad_keys:
                self.pad_nets[dk].append(k)

    def _verified(self, pk: str, branch: c.LocalWireBranch) -> bool:
        g = self.g
        pin = g.pins.get(pk)
        if pin is None or len(self.matches[pk]) != 1 or len(self.pin_nets[pk]) != 1:
            return False
        dk = self.matches[pk][0]
        pad = g.pads[dk]
        key = self.pin_nets[pk][0]
        net = g.nets[key]
        name = net.net_name
        uid = pin.component_unique_id
        return bool(
            name.strip()
            and not net.is_explicit_empty
            and net.net_key == key
            and (not net.has_missing_evidence or key in self.localized_gaps)
            and self.wires[pk] == [branch.branch_key]
            and branch.explicit_net_name == name
            and pin.doc_uuid == branch.page_doc_uuid
            and pin.pin_key == pk
            and uid in g.components
            and g.components[uid].unique_id == uid
            and pin.doc_uuid in self.pages
            and pin.doc_uuid in g.components[uid].schematic_doc_uuids
            and self.number_counts[uid, pin.pin_number] == 1
            and pin.contact_state == c.ContactState.ENDPOINT
            and pin.resolved_net == name
            and name in (pin.live_net, pin.archive_net)
            and pad.pad_key == dk
            and pad.component_unique_id == uid
            and pad.doc_uuid == g.project.primary_pcb_doc_uuid
            and pin.pin_number
            and pin.pin_number == pad.pad_number
            and pad.match_state == c.EndpointMatchState.MATCHED
            and pad.matched_pin_keys == [pk]
            and pad.pcb_net == name
            and self.pad_nets[dk] == [key]
        )

    def _pair(self, uid: str) -> list[str]:
        """只处理完整的两脚两支路，不能用同一条网重复作证。"""
        g = self.g
        pins = self.pins[uid]
        if len(pins) != 2 or len(self.pads[uid]) != 2 or g.components[uid].is_multipart:
            return []
        if any(len(self.wires[pk]) != 1 for pk in pins):
            return []
        keys = sorted(self.wires[pk][0] for pk in pins)
        if (
            len({g.pins[pk].doc_uuid for pk in pins}) != 1
            or len({g.pins[pk].pin_number for pk in pins}) != 2
        ):
            return []
        if (
            len({g.local_wires[key].explicit_net_name for key in keys}) != 2
            or len({g.local_wires[key].line_group_id for key in keys}) != 2
        ):
            return []
        for key in keys:
            branch = g.local_wires[key]
            if branch.branch_key != key or not all(
                self._verified(pk, branch) for pk in branch.connected_pin_keys
            ):
                return []
            if len({g.pins[pk].component_unique_id for pk in branch.connected_pin_keys}) != len(
                branch.connected_pin_keys
            ):
                return []
        return keys

    def review(self, item: c.AmbiguousComponent) -> dict[str, Any]:
        uid = item.component_unique_id
        g = self.g
        direct = {
            k: {
                g.pins[pk].component_unique_id
                for pk in g.local_wires[k].connected_pin_keys
                if pk in g.pins
            }
            - {uid}
            for pin in self.pins[uid]
            for k in self.wires[pin]
        }
        peers = set().union(*direct.values())

        def result(status: str, proof: str, owner: str | None = None) -> dict[str, Any]:
            return {"status": status, "owner": owner, "proof": proof, "peers": sorted(peers)}

        if item.reason_code == c.AmbiguityReasonCode.SCH_PCB_CONFLICT:
            return result("conflict", "原理图和板上位置指向不同分区，需要核对。")
        if self.bad_identities & (peers | {uid}):
            return result("conflict", "器件的图板身份对应存在问题，需要核对。")
        if source_conflicts(g, [uid]):
            return result("conflict", "引脚、导线或焊盘的来源记录不一致，需要核对。")
        if item.reason_code == c.AmbiguityReasonCode.MULTI_MODULE_BRIDGE:
            return result("uncertain", "器件连接多个分区，需要确认接口归属。")
        nets = [g.pins[k].resolved_net for k in self.pins[uid]]
        if len(nets) > 2 and len(set(nets) - {None, ""}) > 1:
            return result("uncertain", "多脚器件可能跨区，不能只凭相同网名判断归属。")
        if not peers or any(not group for group in direct.values()):
            return result("missing", "局部导线缺少直接相连的另一端，不能只凭网名归组。")
        if len(nets) == 2 and nets[0] and nets[0] == nets[1]:
            return result("uncertain", "两脚接到同一个网络，无法独立验证两条支路。")
        keys = self._pair(uid)
        if not keys:
            return result("missing", "两条支路缺少可逐脚对应的原理图和主板焊盘证据。")
        owners = {self.owners.get(u) for u in peers}
        if len(owners) == 1 and None not in owners and all(len(direct[k]) == 1 for k in keys):
            owner = next(iter(owners))
            if owner in item.candidate_module_ids:
                return result(
                    "assigned", "两脚各自直连同一分区的器件，原理图与主板焊盘逐脚一致。", owner
                )
            return result("uncertain", "直连分区不在原候选范围内，需要核对。")
        # 同一共享核心两端的并联件必须成组核实，不能互相作为归属依据。
        parallel = (peers - self.shared) | {uid}
        if (
            direct[keys[0]] == direct[keys[1]]
            and len(peers & self.shared) == 1
            and {self.classes[self.pin_nets[pk][0]] for pk in self.pins[uid]} == _RAILS
            and all(
                u in self.pending
                and self.pending[u].reason_code == c.AmbiguityReasonCode.SHARED_POWER_BRANCH
                and self._pair(u) == keys
                and not source_conflicts(g, [u])
                for u in parallel
            )
        ):
            return result("shared", "电源与地两条支路均直连同一共享器件，逐脚一致，保留共享。")
        return result("uncertain", "两条支路未指向唯一分区，需要确认归属。")


def reviewed_partition(
    graph: c.UnifiedCircuitGraph,
    base: c.ModulePartitionResult,
    *,
    report: dict[str, dict[str, Any]] | None = None,
) -> c.ModulePartitionResult:
    """二次复核只产生新的分区结果，绝不签发人工裁定、审核或写许可。"""
    if (
        graph.graph_digest != c.canonical_digest(graph)
        or graph.graph_digest != base.graph_digest
        or base.partition_digest != c.canonical_digest(base)
    ):
        raise ValueError("复核图与原分区摘要不一致")
    if not verify_partition_conservation(base, graph)["passed"]:
        raise ValueError("原分区不满足器件守恒")
    evidence = _Evidence(graph, base)
    facts = {a.component_unique_id: evidence.review(a) for a in base.ambiguous_components}
    by_owner: dict[str, list[str]] = defaultdict(list)
    shared = set(base.shared_component_ids)
    for uid, fact in facts.items():
        if fact["status"] == "assigned":
            by_owner[fact["owner"]].append(uid)
        elif fact["status"] == "shared":
            shared.add(uid)
    if report is not None:
        report.clear()
        report.update(facts)
    if not by_owner and len(shared) == len(base.shared_component_ids):
        return base
    modules = [
        m.model_copy(
            update={
                "member_component_ids": sorted(m.member_component_ids + by_owner[m.module_id]),
                "member_roles": {**m.member_roles, **dict.fromkeys(by_owner[m.module_id], _ROLE)},
            }
        )
        if m.module_id in by_owner
        else m
        for m in base.modules
    ]
    remaining = [
        a
        for a in base.ambiguous_components
        if facts[a.component_unique_id]["status"] not in ("shared", "assigned")
    ]
    coverage = base.coverage_check.model_copy(
        update={
            "exclusive_count": sum(len(m.member_component_ids) for m in modules),
            "shared_count": len(shared),
            "ambiguous_count": len(remaining),
        }
    )
    draft = c.ModulePartitionResult(
        partition_digest="pending",
        graph_digest=graph.graph_digest,
        modules=modules,
        shared_component_ids=sorted(shared),
        ambiguous_components=remaining,
        resolved_ambiguity_history=base.resolved_ambiguity_history,
        unassigned_component_ids=base.unassigned_component_ids,
        coverage_check=coverage,
        requires_user_confirmation=bool(remaining),
    )
    reviewed = _refresh_boundaries(graph, draft, set(by_owner))
    if not verify_partition_conservation(reviewed, graph)["passed"]:
        raise ValueError("复核后器件不守恒")
    return reviewed
