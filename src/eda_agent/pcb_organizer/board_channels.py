"""整板供回支路规划。清单只由电气事实决定，候选坐标只参与几何复核。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

import contracts as c
from eda_agent.module_engine.net_classifier import (
    _GROUND_PATTERNS,
    _POWER_PATTERNS,
    _match_any,
    classify_nets,
)

from . import generic_board as geo
from .power_paths import Key, Path, Pose, Row, _pad_key, is_series_element

# 只对物理焊盘已经映射的引脚使用功能名。匿名网络也保留原名与作用域。
_SWITCH = re.compile(r"(?:SW|LX|PH|PHASE|GATE|GH|GL|BST|BOOT|SWITCH|DRV)[_ABC\d]*")
_PHASE = re.compile(r"(?:SW|LX|PH|PHASE|SWITCH)[_ABC\d]*")
_BRIDGE_OUT = re.compile(r"(?:OUT[12]|MOT[AB\d]*|M[12][+-]|H_?OUT\d*)")
_BRIDGE_SENSE = re.compile(r"(?:ISEN|ISENSE|CS[PN]?|SHUNT|VM|VMOT|PVIN)")
_SENSITIVE = re.compile(
    r"(?:FB|VFB|VSENSE|SENSE|ISENSE|CS[PN]|SHUNT|VREF|REF|OSC_IN|OSC_OUT|XTAL|CLK|"
    r"USB_D|CANH|CANL|ADC_IN)[_PN+\-\d]*|D[+\-]"
)
_SUPPLY = re.compile(
    r"(?:VCC|VDD|VDDA|AVDD|DVDD|PVDD|AVCC|DVCC|VBAT|VBUS|VIN|VM|VMOT|PVIN|VOUT)\d*"
)
_REF = re.compile(r"(?:[PADES]?GND|VSS|AVSS|DVSS|GNDA|GNDD)\d*")

_TIER_ORDER = {
    "critical_local_loop": 0,
    "power_backbone": 1,
    "reference_and_return": 2,
}


def _classify_tier(
    kind: str,
    basis: str,
    start_des: str,
    end_des: str,
    high_di_dt: set[str],
    caps: set[str],
) -> str:
    """将通道客观分为三层：关键局部回路、整板供电骨架、参考面与回流。

    绝不将所有 GND 回流统一降级：局部旁路回流以及连接开关电源/电机换流驱动器件的
    高瞬态回流路径一律留在 critical_local_loop。
    """
    if kind == "critical" or basis in ("局部旁路候选", "旁路回流候选"):
        return "critical_local_loop"
    pair = {start_des, end_des}
    if kind == "return":
        if pair & high_di_dt:
            return "critical_local_loop"
        return "reference_and_return"
    if kind == "supply":
        if (pair & high_di_dt) and (pair & caps):
            return "critical_local_loop"
        return "power_backbone"
    return "reference_and_return"


class PortDirection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    net: str = Field(min_length=1)
    source_designator: str = Field(min_length=1)
    role: Literal["input", "output"]


class PendingEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    net: str = Field(min_length=1)
    planned_entry_edge: Literal["left", "right", "top", "bottom"]
    status: Literal["PENDING_MODULE"]


SupplyDeclarations = list[PortDirection | PendingEntry]
_DECLARATIONS = TypeAdapter(SupplyDeclarations)


def _supply_gaps(rails: list[Row]) -> list[Row]:
    dependencies: dict[str, list[str]] = defaultdict(list)
    for rail in rails:
        if rail["source_kind"] == "转换级":
            for upstream in rail["input_nets"]:
                dependencies[upstream].append(rail["net"])
    gaps = []
    for rail in rails:
        net = rail["net"]
        ports = rail["candidate_ports"]
        downstream = dependencies[net]
        if rail["source_kind"] == "串联边界":
            kind = "SERIES_BOUNDARY_UNKNOWN"
            via = sorted({key[0] for key in rail["source_candidates"]})
            question = (
                f"{'、'.join(rail['input_nets'])}经{'、'.join(via)}到{net}，通断条件和供电方向？"
            )
        elif rail["source_kind"] == "未定位":
            kind = "MISSING_SOURCE"
            loads = f"（{'、'.join(downstream)} 的上游）" if downstream else ""
            question = f"{net}{loads} 未找到带回流的入口。要从历史或标准库补入入口模块，还是先预留哪条板边？"
        elif rail["source_kind"] == "外部端口" and len(ports) > 1:
            kind = "AMBIGUOUS_PORT_DIRECTION"
            question = f"{net} 的 {'、'.join(ports)} 中哪个是输入，哪些是输出或级联？"
        else:
            continue
        gaps.append(
            dict(
                net=net,
                kind=kind,
                dependent_rails=downstream,
                endpoint_count=len(rail["endpoints"]),
                candidate_ports=ports,
                question=question,
            )
        )
    return gaps


@dataclass(frozen=True)
class ChannelPlan:
    """路径 ID 与物理端点冻结，不以模块所有权、历史坐标或候选得分为依据。"""

    identity: str
    digest: str
    paths: tuple[Path, ...]
    details: dict[str, Row]
    rails: tuple[Row, ...]
    unresolved: tuple[Row, ...]
    unverified: tuple[Key, ...]
    numbers: dict[Key, str]
    domains: dict[str, tuple[Key, ...]]
    width_mm: float
    gap_mm: float
    high_di_dt_devices: tuple[str, ...] = ()
    capacitor_devices: tuple[str, ...] = ()
    legacy: bool = False
    supply_gaps: list[Row] | None = None

    unknown_reason: str = ""

    @classmethod
    def unavailable(cls, board: Row) -> ChannelPlan:
        """只支持几何预览，空路径不代表零风险。"""
        return cls(
            _identity(board),
            "",
            (),
            {},
            (),
            (),
            (),
            {},
            {},
            0.4,
            0.15,
            unknown_reason="电路预检有冲突，通道未计算",
        )

    def brief(self, *, compact: bool = False) -> Row:
        if self.unknown_reason:
            return dict(status="UNKNOWN", reason=self.unknown_reason)
        return {
            **({"supply_gaps": self.supply_gaps} if self.supply_gaps is not None else {}),
            "plan_digest": self.digest,
            "path_count": len(self.paths),
            "by_kind": dict(Counter(d["kind"] for d in self.details.values())),
            "rails": [
                {
                    k: r[k]
                    for k in (
                        "net",
                        "reference_nets",
                        "source_candidates",
                        "direction",
                        "source_kind",
                        "source_basis",
                        "port_evidence",
                        "planned_entry_edge",
                        "status",
                        "input_nets",
                        "missing_evidence",
                    )
                    if k in r
                    and not (compact and r["source_candidates"] and k == "missing_evidence")
                }
                for r in (self.rails[:12] if self.legacy else self.rails)
            ],
            "rail_count": len(self.rails),
            "unresolved_count": len(self.unresolved),
            "unverified_pad_count": len(self.unverified),
        }


def _digest(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _identity(board: Row) -> str:
    """不绑定待变换的位置与板框。绝不复用焊盘被替换、换网或换面的清单。"""
    return _digest(
        [
            board.get("archive_sha256"),
            board.get("pcb_doc_uuid"),
            sorted(
                (
                    part["des"],
                    part.get("uid"),
                    part.get("side"),
                    part.get("fp_uuid"),
                    sorted(
                        (
                            _pad_key(part, i),
                            pad.get("net"),
                            pad.get("num"),
                            geo.copper_layers(part, pad),
                        )
                        for i, pad in enumerate(part["pads"])
                    ),
                )
                for part in board["components"]
            ),
        ]
    )


def _signals(
    board: Row, graph: c.UnifiedCircuitGraph | None, pads: dict[Key, Row], *, legacy: bool = False
) -> tuple[dict[Key, str], set[Key], set[str], set[str]]:
    labels: dict[Key, str] = {}
    unresolved: set[Key] = set()
    supply: set[str] = set()
    ground: set[str] = set()
    if graph is not None:
        names = {p["uid"]: p["des"] for p in board["components"]}
        if (
            graph.provenance.archive_sha256 != board.get("archive_sha256")
            or graph.project.primary_pcb_doc_uuid != board.get("pcb_doc_uuid")
            or names != {u: p.designator for u, p in graph.components.items()}
        ):
            raise ValueError("整板通道规划的工程、主板或器件身份不一致")
        if any(pin.net_conflict for pin in graph.pins.values()) or any(
            n.has_conflict for n in graph.nets.values()
        ):
            raise ValueError("引脚存在网络冲突，请先核对原理图与 PCB")
        for ident, net_class in classify_nets(graph).items():
            name = graph.nets[ident].net_name
            if net_class.net_class == c.NetClass.POWER:
                supply.add(name)
            if net_class.net_class == c.NetClass.GROUND:
                ground.add(name)
        bindings = {
            (names[a.component_unique_id], a.pad_id): a
            for a in graph.pads.values()
            if a.component_unique_id in names and a.doc_uuid == board["pcb_doc_uuid"]
        }
    for k, pad in pads.items():
        net = pad.get("net")
        if not net:
            continue
        label, pin_type = str(pad.get("pin_name") or ""), str(pad.get("electrical_type") or "")
        if graph is not None:
            binding = bindings.get(k)
            if binding is not None and (
                binding.match_state == c.EndpointMatchState.CONFLICT
                or (binding.pcb_net or "") != net
            ):
                raise ValueError(f"图板通道焊盘网络冲突 {k}")
            if not binding or binding.match_state != c.EndpointMatchState.MATCHED:
                unresolved.add(k)
            if (
                not binding
                or len(binding.matched_pin_keys) != 1
                or binding.match_state
                in (
                    c.EndpointMatchState.AMBIGUOUS,
                    c.EndpointMatchState.UNMAPPED,
                )
            ):
                unresolved.add(k)
                continue
            pin = graph.pins[binding.matched_pin_keys[0]]
            if pin.component_unique_id != binding.component_unique_id or (
                pin.archive_net and pin.archive_net != net
            ):
                raise ValueError(f"图板通道引脚网络冲突 {k}")
            label, pin_type = pin.pin_name or "", pin.electrical_type or ""
        else:
            unresolved.add(k)
        label, pin_type = label.strip().upper(), pin_type.upper()
        if pin_type == "POWER_OUT" and not legacy:
            supply.add(net)
            if not _REF.fullmatch(label):
                label = "VOUT"
        labels[k] = "VOUT" if pin_type == "POWER_OUT" and not label else label
        if _REF.fullmatch(label) or pin_type in ("GROUND", "GND", "VSS"):
            ground.add(net)
        if _SUPPLY.fullmatch(label) or pin_type in ("POWER_IN", "VCC", "VDD"):
            supply.add(net)
    return labels, unresolved, supply, ground


def plan_board_channels(
    board: Row,
    graph: c.UnifiedCircuitGraph | None = None,
    *,
    width_mm: float = 0.4,
    gap_mm: float = 0.15,
    legacy: bool = False,
    intake: bool = True,
    bridge_paths: bool = True,
    supply_declarations: list[Row] | None = None,
) -> ChannelPlan:
    """试算线宽与间距仅作对照。外部端口方向、并联件归属和跨网作用不得猜定。"""
    if not (math.isfinite(width_mm) and math.isfinite(gap_mm) and width_mm > 0 and gap_mm >= 0):
        raise ValueError("整板通道的试算线宽或净距无效")
    parts = {p["des"]: p for p in board["components"]}
    if len(parts) != len(board["components"]) or not all(parts):
        raise ValueError("整板通道需要唯一位号")
    pads: dict[Key, Row] = {}
    nets: dict[str, list[Key]] = defaultdict(list)
    by_part: dict[str, list[Key]] = defaultdict(list)
    for d, part in sorted(parts.items()):
        for i, pad in enumerate(part["pads"]):
            key = _pad_key(part, i)
            if key in pads:
                raise ValueError(f"物理焊盘重复 {key}")
            pads[key] = pad
            if pad.get("net"):
                nets[pad["net"]].append(key)
                by_part[d].append(key)
    labels, unverified, supply, ground = _signals(board, graph, pads, legacy=legacy)
    supply.update(n for n in nets if _match_any(_POWER_PATTERNS, n))
    ground.update(n for n in nets if _match_any(_GROUND_PATTERNS, n))
    supply.intersection_update(nets)
    ground.intersection_update(nets)
    issues: list[Row] = []
    conflicts = supply & ground
    for name in sorted(conflicts):
        issues.append(dict(net=name, reason="供电与回流证据矛盾，未合并网络"))
    supply -= conflicts
    ground -= conflicts
    ports = {
        d
        for d, p in parts.items()
        if p.get("kind") == "connector" or geo._is_connector_component(dict(p, des=""))
    }
    caps = {
        d
        for d, p in parts.items()
        if p.get("kind") == "capacitor" or geo._is_two_pin_capacitor(dict(p, des=""))
    }
    series = {d for d, p in parts.items() if is_series_element(p)}
    refs = {d: [k for k in by_part[d] if pads[k]["net"] in ground] for d in parts}
    intake = intake and not legacy
    declared: dict[str, dict[str, str]] = defaultdict(dict)
    pending_edges: dict[str, str] = {}

    def physical(key: Key) -> bool:
        return all(
            isinstance(value, (int, float)) and math.isfinite(value) and value > 0
            for value in (pads[key].get("w"), pads[key].get("h"))
        )

    if supply_declarations is not None:
        for item in _DECLARATIONS.validate_python(supply_declarations, strict=True):
            net = item.net
            if not intake or net in pending_edges or not net.strip():
                raise ValueError(f"供电声明重复、冲突或版本不支持：{net}")
            if isinstance(item, PendingEntry):
                if declared[net]:
                    raise ValueError("预留入口与端口声明不能混用")
                pending_edges[net] = item.planned_entry_edge
                continue
            port = item.source_designator
            load_refs = {
                pads[ref]["net"]
                for device, _ in nets.get(net, ())
                if device not in ports
                for ref in refs[device]
            }
            if (
                port not in ports
                or parts[port].get("fp_verified") is False
                or not any(pads[key]["net"] == net and physical(key) for key in by_part[port])
                or not any(
                    physical(key) and (not load_refs or pads[key]["net"] in load_refs)
                    for key in refs[port]
                )
            ):
                raise ValueError(f"{port} 不是具有 {net} 实接焊盘和参考地焊盘的已定位端口")
            if port in declared[net] or (
                item.role == "input" and "input" in declared[net].values()
            ):
                raise ValueError(f"{net} 端口声明重复或存在多个输入")
            declared[net][port] = item.role

    def possible_input(net: str, port: str) -> bool:
        roles = declared.get(net, {})
        return (
            bool(refs[port])
            and roles.get(port) != "output"
            and ("input" not in roles.values() or roles.get(port) == "input")
        )

    switch = {k for k, v in labels.items() if _SWITCH.fullmatch(v) and k[0] not in ports}
    sensitive = {k for k, v in labels.items() if _SENSITIVE.fullmatch(v)}
    if not legacy:
        sensitive.update(k for k, label in labels.items() if re.fullmatch(r"ISEN\d*", label))
    # 识别含开关节点或电机换流桥臂的高瞬态器件（绝不靠位号前缀或型号硬编码）
    high_di_dt: set[str] = {k[0] for k in switch}
    for d in parts:
        if d in ports:
            continue
        pin_lbls = [labels.get(k, "") for k in by_part[d]]
        has_bridge_out = any(_BRIDGE_OUT.fullmatch(lbl) for lbl in pin_lbls)
        has_bridge_sense = any(_BRIDGE_SENSE.fullmatch(lbl) for lbl in pin_lbls)
        if has_bridge_out and has_bridge_sense:
            high_di_dt.add(d)
            # 桥臂大电流输出常为匿名网络。按引脚与采样/电源证据纳入逐端点检查，
            # 包括外接负载端和跨输出电容，不把普通双输出器件当成电机桥。
            if bridge_paths and intake and not legacy:
                outputs = [k for k in by_part[d] if _BRIDGE_OUT.fullmatch(labels.get(k, ""))]
                if len({pads[k]["net"] for k in outputs}) >= 2:
                    sensitive.update(outputs)
    # 两端网络独立保留，跨器件仅传递供电候选关系，绝不短接或改网。
    feeds: dict[str, dict[Key, set[str]]] = defaultdict(dict)
    boundary: dict[str, dict[Key, set[str]]] = defaultdict(dict)
    # 由所有带回流的外部口同时向内追踪，仅穿过有证据的串联器件。
    # 未标识的两端件只作一次边界假设，不沿普通阻容向逻辑网扩散。
    links: dict[str, list[tuple[str, Key, bool]]] = defaultdict(list)
    for d, keys in sorted(by_part.items()):
        if len(keys) != 2 or d in caps or d in ports:
            continue
        for a, b in (keys, keys[::-1]):
            upstream, downstream = pads[a]["net"], pads[b]["net"]
            if {upstream, downstream} & (ground | conflicts) or upstream == downstream:
                continue
            switching_devices = {
                key[0]
                for key in nets[upstream]
                if key in switch and (legacy or _PHASE.fullmatch(labels[key]))
            }
            if switching_devices:
                if d in series and downstream in supply:
                    feeds[downstream][b] = switching_devices
                continue
            if not legacy and any(key in switch for key in nets[upstream]):
                continue
            if any(k in switch or k in sensitive for k in nets[downstream]):
                continue
            explicit = d in series or parts[d].get("kind") in ("switch", "fuse", "jumper")
            uncertain = (
                downstream in supply
                and len(nets[upstream]) == 2
                and parts[d].get("has_through_hole")
                and not parts[d].get("kind")
            )
            if explicit or uncertain:
                links[upstream].append((downstream, b, explicit))
    for root in sorted(links):
        inputs = {k[0] for k in nets[root] if k[0] in ports and possible_input(root, k[0])}
        if not legacy:
            inputs.update(
                key[0]
                for key in nets[root]
                if key[0] not in ports and re.fullmatch(r"VOUT\d*", labels.get(key, ""))
            )
            inputs.update(device for devices in feeds[root].values() for device in devices)
        if not inputs:
            continue
        queue = deque([root])
        previous: dict[str, tuple[str, Key]] = {}
        while queue:
            here = queue.popleft()
            for dest, pad, explicit in links[here]:
                if dest == root or dest in previous or (not explicit and here != root):
                    continue
                previous[dest] = (here, pad)
                if dest not in supply:
                    queue.append(dest)
                    continue
                # 只有确实抵达已有供电域才保留中间段。每一段保持原网名。
                while dest != root:
                    prev, pad = previous[dest]
                    boundary[dest].setdefault(pad, set()).update(inputs)
                    dest = prev
    for downstream, entries_by_pad in sorted(boundary.items()):
        for b in sorted(entries_by_pad):
            upstream = next(pads[q]["net"] for q in by_part[b[0]] if q != b)
            supply.update((upstream, downstream))
            issues.append(
                dict(
                    net=downstream,
                    via=b[0],
                    upstream=upstream,
                    reason="跨网串联候选，需核对用途、导通状态和方向",
                )
            )
    if (declared.keys() | pending_edges.keys()) - supply:
        raise ValueError("声明的网络不是当前归档的供电轨")
    channels: list[Path] = []
    details: dict[str, Row] = {}
    seen: dict[tuple[Key, Key], str] = {}

    def add(a: Key, b: Key, kind: str, why: str) -> str:
        if a[0] == b[0] or pads[a]["net"] != pads[b]["net"]:
            raise ValueError("通道必须连接同网的不同器件")
        pair = (min(a, b), max(a, b))
        if pair in seen:
            return seen[pair]
        role = f"{kind}-{len(channels) + 1}"
        seen[pair] = role
        channels.append(Path(role, a, b, pads[a]["net"], width_mm, gap_mm))
        details[role] = dict(kind=kind, basis=why)
        return role

    rails: list[Row] = []
    for net, endpoints in sorted(nets.items()):
        keys = sorted(endpoints)
        if net in ground or net in conflicts:
            continue
        if net not in supply:
            # 有明确功能引脚或串联储能元件连接有源级，网络名可以完全匿名。
            anchors = [k for k in keys if k in switch | sensitive]
            if not anchors and any(k[0] in series for k in keys):
                anchors = [k for k in keys if len(by_part[k[0]]) > 2 and refs[k[0]]]
            for anchor in anchors:
                for k in keys:
                    if k[0] != anchor[0]:
                        role = add(
                            anchor, k, "critical", labels.get(anchor) or "串联元件连接有源级"
                        )
                        if not legacy:
                            details[role]["local_return_pairs"] = [
                                (left, right)
                                for left in refs[anchor[0]]
                                for right in refs[k[0]]
                                if pads[left]["net"] == pads[right]["net"]
                            ]
            if anchors and len({k[0] for k in keys}) == 1:
                issues.append(dict(net=net, reason="关键引脚缺少对端"))
            continue
        drivers = {
            k: {k[0]}
            for k in keys
            if re.fullmatch(r"VOUT\d*", labels.get(k, "")) and k[0] not in ports
        }
        drivers.update(feeds[net])
        entries = {k: {k[0]} for k in keys if k[0] in ports}
        # 外部口无方向时保留全部假设，不按位号或焊盘数挑一个“电源入口”。
        roles = declared.get(net, {})
        confirmed = "input" in roles.values()
        if confirmed and (drivers or boundary[net]):
            raise ValueError(f"{net} 有转换级或串联边界，不能用端口声明覆盖")
        candidates = {
            key: devices for key, devices in entries.items() if possible_input(net, key[0])
        }
        sources = drivers or boundary[net] or (candidates if intake else entries)
        if net in pending_edges and sources:
            raise ValueError(f"{net} 已有候选来源，不能预留缺失入口")
        origins = {d for ds in sources.values() for d in ds}
        known = bool(drivers and len(origins) == 1 and not boundary[net])
        references = sorted(
            {pads[q]["net"] for k in keys for q in refs[k[0]]}
            | {pads[q]["net"] for d in origins for q in refs[d]}
        )
        direction = "USER_CONFIRMED" if confirmed else "CANDIDATE" if known else "UNKNOWN"
        rails.append(
            dict(
                net=net,
                endpoints=keys,
                reference_nets=references,
                source_candidates=sorted(sources),
                via_devices=sorted(origins),
                external_ports=sorted(entries),
                direction=direction,
            )
        )
        if intake:
            rails[-1]["candidate_ports"] = sorted(
                {key[0] for key in candidates}
                | {name for devices in boundary[net].values() for name in devices if name in ports}
            )
            if roles:
                rails[-1]["port_evidence"] = [
                    dict(
                        source_designator=port,
                        role=roles[port],
                        supply_pads=[key for key in entries if key[0] == port],
                        reference_pads=sorted(refs[port]),
                        basis="USER_DECLARED",
                    )
                    for port in sorted(roles)
                ]
            if confirmed:
                rails[-1]["source_basis"] = "USER_DECLARED"
            if net in pending_edges:
                rails[-1].update(planned_entry_edge=pending_edges[net], status="PENDING_MODULE")
        if not known and not confirmed:
            issues.append(dict(net=net, reason="供电来源、回供方向或工作状态待核实"))
        if not legacy:
            upstream_nets = {
                pads[pin]["net"]
                for device in origins
                for pin in by_part[device]
                if drivers
                and re.fullmatch(r"(?:VIN|PVIN|VBAT|VBUS)\d*", labels.get(pin, ""))
                and pads[pin]["net"] in supply
                and pads[pin]["net"] != net
            }
            upstream_nets.update(
                pads[pin]["net"] for key in boundary[net] for pin in by_part[key[0]] if key != pin
            )
            rails[-1].update(
                input_nets=sorted(upstream_nets),
                source_kind="转换级"
                if drivers
                else "串联边界"
                if boundary[net]
                else "外部端口"
                if sources
                else "未定位",
                missing_evidence="未定位供电入口，缺少来源与方向证据"
                if not sources
                else "方向来自用户声明，未核实工作状态或回流连续性"
                if confirmed
                else "端口方向、导通或回供状态未核实"
                if not known
                else "转换级仅为候选，工作状态未核实",
            )
        if not sources or len({k[0] for k in keys}) < 2:
            issues.append(dict(net=net, reason="没有已定位的供电端或负载端", endpoints=keys))
        # 有多个可能源时，直连为备选探针，不将其解释为实际供电树。
        for src, devices in sorted(sources.items()):
            for k in keys:
                if k[0] == src[0]:
                    continue
                role = add(
                    src,
                    k,
                    "supply",
                    "转换级" if drivers else "串联边界" if boundary[net] else "外部端口",
                )
                details[role]["direction"] = direction
                if confirmed:
                    details[role]["source_basis"] = "USER_DECLARED"
                left = [q for d in sorted(devices) for q in refs[d]]
                right = refs[k[0]]
                pairs = [
                    (q, r)
                    for q in left
                    for r in right
                    if q[0] != r[0] and pads[q]["net"] == pads[r]["net"]
                ]
                returns = [add(r, q, "return", "供电两端的同域参考脚") for q, r in pairs]
                details[role]["returns"] = sorted(set(returns))
                if not returns:
                    details[role]["return_state"] = "UNKNOWN"
        # 仅在能锁定唯一受电器件时建立局部旁路候选，多个核心共享时不分配所有权。
        pins = [
            k
            for k in keys
            if k[0] not in ports
            and k not in drivers
            and _SUPPLY.fullmatch(labels.get(k, ""))
            and refs[k[0]]
        ]
        bypass = [k for k in keys if k[0] in caps and refs[k[0]]]
        if pins and bypass:
            if len({k[0] for k in pins}) > 1:
                issues.append(
                    dict(net=net, reason="共享去耦归属待核实", pins=pins, candidates=bypass)
                )
            else:
                for pin in pins:
                    for cap in bypass:
                        if pin[0] == cap[0]:
                            continue
                        pairs = [
                            (q, r)
                            for q in refs[pin[0]]
                            for r in refs[cap[0]]
                            if pads[q]["net"] == pads[r]["net"]
                        ]
                        if pairs:
                            link = add(pin, cap, "supply", "局部旁路候选")
                            details[link]["returns"] = sorted(
                                add(r, q, "return", "旁路回流候选") for q, r in pairs
                            )
    used = {k for p in channels for k in (p.start, p.end)}
    pending = [k for net in sorted(ground) for k in sorted(nets[net]) if k not in used]
    if pending:
        issues.append(dict(reason="回流脚未形成同域配对", endpoints=pending))
    domains = {n: tuple(sorted(nets[n])) for n in sorted(supply | ground)}
    identity = _identity(board)
    digest = _digest(
        [
            identity,
            domains,
            rails,
            [(p.role, p.start, p.end, p.net) for p in channels],
            width_mm,
            gap_mm,
            details,
            issues,
            sorted(unverified),
        ]
    )
    return ChannelPlan(
        identity,
        digest,
        tuple(channels),
        details,
        tuple(rails),
        tuple(issues),
        tuple(sorted(unverified)),
        {k: str(p.get("num") or k[1]) for k, p in pads.items()},
        domains,
        width_mm,
        gap_mm,
        tuple(sorted(high_di_dt)),
        tuple(sorted(caps)),
        legacy,
        _supply_gaps(rails) if intake else None,
    )


def corridor_changes(before: Row, after: Row) -> Row:
    """按物理端点比较争用，公共通道树改变后路径序号不再可比。"""
    if before["summary"]["plan_digest"] != after["summary"]["plan_digest"]:
        raise ValueError("不能跨整板清单比较草图")

    def clashes(report: Row) -> dict[tuple[Any, ...], list[Row]]:
        rows = {r["role"]: r for r in report["corridors"]}
        pairs = {}
        for row in rows.values():
            for peer in row["conflicts"]:
                if peer <= row["role"]:
                    continue
                group = (row, rows[peer])
                key = tuple(
                    sorted((p["net"], *sorted((tuple(p["start"]), tuple(p["end"])))) for p in group)
                )
                pairs[key] = [dict(net=p["net"], pins=p["pins"]) for p in group]
        return pairs

    old, new = clashes(before), clashes(after)
    return dict(
        before=len(old),
        after=len(new),
        added=[new[k] for k in sorted(new.keys() - old.keys())],
        removed=[old[k] for k in sorted(old.keys() - new.keys())],
    )


def _counts(rows: list[Row]) -> Row:
    counts = Counter(row["status"] for row in rows)
    return dict(
        total=len(rows), risk=counts["RISK"], unknown=counts["UNKNOWN"], clear=counts["CLEAR"]
    )


def _breakdown(rows: list[Row]) -> Row:
    return {
        kind: _counts([row for row in rows if row["kind"] == kind])
        for kind in ("critical", "supply", "return")
    }


def review_board_channels(board: Row, poses: Mapping[str, Pose], plan: ChannelPlan) -> Row:
    """输出规划清单、几何风险、未核实项。无走线、铺铜与层叠证据时不推断实际回流。"""
    from .channel_geometry import review_geometry

    if _identity(board) != plan.identity:
        raise ValueError("整板通道端点、网络或作用域漂移，请重新规划")
    if plan.unknown_reason:
        return {"summary": plan.brief()}
    # 直连探针含供电方向和旁路归属的备选项，不能假设它们全部同时占用铜层。
    geometry = review_geometry(board, poses, plan.paths, simultaneous=False)
    from .channel_floorplan import shared_corridors

    corridors = shared_corridors(board, poses, plan)
    active = review_geometry(board, poses, corridors)
    high_di_dt = set(plan.high_di_dt_devices)
    cap_devices = set(plan.capacitor_devices)
    trunks = []
    for p in corridors:
        kind = p.role.split("-")[0]
        basis = str((plan.details.get(p.role) or {}).get("basis") or "")
        tier = _classify_tier(kind, basis, p.start[0], p.end[0], high_di_dt, cap_devices)
        trunks.append(
            dict(
                role=p.role,
                net=p.net,
                start=list(p.start),
                end=list(p.end),
                pins=[f"{k[0]}.{plan.numbers[k]}" for k in (p.start, p.end)],
                kind=kind,
                tier=tier,
                **active[p.role],
            )
        )
    for p in corridors:
        if p.role in geometry:
            geometry[p.role] = active[p.role]
    pending = set(plan.unverified)
    rows: list[Row] = []
    for path in plan.paths:
        detail = plan.details[path.role]
        tier = _classify_tier(
            str(detail.get("kind") or ""),
            str(detail.get("basis") or ""),
            path.start[0],
            path.end[0],
            high_di_dt,
            cap_devices,
        )
        row = dict(
            role=path.role,
            net=path.net,
            start=list(path.start),
            end=list(path.end),
            pins=[f"{k[0]}.{plan.numbers[k]}" for k in (path.start, path.end)],
            width_mm=path.width_mm,
            gap_mm=path.gap_mm,
            pin_evidence="PARTIAL" if pending.intersection((path.start, path.end)) else "MATCHED",
            tier=tier,
            **detail,
            **geometry[path.role],
        )
        rows.append(row)
    count = Counter(r["status"] for r in rows)
    missing = sum(r.get("return_state") == "UNKNOWN" for r in rows)
    risks = [r for r in trunks if r["status"] != "CLEAR"]
    risks.sort(
        key=lambda r: (
            _TIER_ORDER.get(str(r.get("tier") or ""), 2),
            r["kind"] != "critical",
            r["status"] != "RISK",
            -len(r["obstacles"]) - len(r["conflicts"]),
            -(r["span_mm"] or 0),
        )
    )
    crit_rows = [r for r in rows if r["tier"] == "critical_local_loop"]
    backbone_rows = [r for r in rows if r["tier"] == "power_backbone"]
    ref_rows = [r for r in rows if r["tier"] == "reference_and_return"]
    risk_tiers = {
        "critical_local_loop": {
            "label": "关键局部回路",
            "path_count": len(crit_rows),
            "risk_count": sum(r["status"] == "RISK" for r in crit_rows),
            "corridor_risk_count": sum(
                t["tier"] == "critical_local_loop" and t["status"] == "RISK" for t in trunks
            ),
            "high_di_dt_return_risk_count": sum(
                r["kind"] == "return" and r["status"] == "RISK" for r in crit_rows
            ),
            "note": "含开关/自举/旁路/采样/反馈及高瞬态开关与换流回流回路，不可降级。",
        },
        "power_backbone": {
            "label": "整板供电骨架",
            "path_count": len(backbone_rows),
            "risk_count": sum(r["status"] == "RISK" for r in backbone_rows),
            "corridor_risk_count": sum(
                t["tier"] == "power_backbone" and t["status"] == "RISK" for t in trunks
            ),
            "note": "入口、保护、转换、分配与负载主干供电路径，关注供电方向与通道争用。",
        },
        "reference_and_return": {
            "label": "参考面与回流",
            "path_count": len(ref_rows),
            "direct_projection_risk_count": sum(r["status"] == "RISK" for r in ref_rows),
            "corridor_risk_count": sum(
                t["tier"] == "reference_and_return" and t["status"] == "RISK" for t in trunks
            ),
            "plane_continuity": "UNKNOWN",
            "note": "仅反映一般参考地同层直连投影风险；实际铜面与过孔连续性缺证时保留待核。",
        },
    }
    summary = dict(
        plan_digest=plan.digest,
        path_count=len(rows),
        checked_count=len(rows) - count["UNKNOWN"],
        clear_count=count["CLEAR"],
        unknown_count=count["UNKNOWN"],
        risk_count=count["RISK"],
        by_kind=dict(Counter(r["kind"] for r in rows)),
        critical_risk_count=sum(r["kind"] == "critical" and r["status"] == "RISK" for r in rows),
        risk_tiers=risk_tiers,
        unpaired_supply_count=missing,
        unresolved_count=len(plan.unresolved),
        unverified_pad_count=len(pending),
        return_continuity="UNKNOWN",
        corridor_count=len(trunks),
        corridor_risk_count=sum(r["status"] == "RISK" for r in trunks),
        corridor_unknown_count=sum(r["status"] == "UNKNOWN" for r in trunks),
        conflict_count=sum(r["role"] < other for r in trunks for other in r["conflicts"]),
        critical_span_mm=round(
            sum(r["span_mm"] or 0 for r in trunks if r["kind"] == "critical"), 4
        ),
        corridor_span_mm=round(sum(r["span_mm"] or 0 for r in trunks), 4),
        status="RISK"
        if count["RISK"] or any(r["status"] == "RISK" for r in trunks)
        else "UNKNOWN"
        if not rows or count["UNKNOWN"] or missing or plan.unresolved or pending or risks
        else "GEOMETRY_ONLY",
        scope="仅同层直连几何试算，不能证明实际布通、载流或回流连续。",
        priorities=[
            {k: r[k] for k in ("tier", "kind", "pins", "net", "status", "reason")}
            | dict(
                span_mm=round(r["span_mm"], 4) if r["span_mm"] is not None else None,
                obstacles=r["obstacles"][:3],
                conflicts=r["conflicts"][:3],
                action="核对层叠、换层与端点"
                if r["status"] == "UNKNOWN"
                else "优先核对焊盘朝向，移动可动件并复查整板通道",
            )
            for r in risks[:3]
        ],
    )
    if plan.supply_gaps is not None:
        summary["supply_gaps"] = plan.supply_gaps
    if not plan.legacy:
        summary.update(
            paths_by_kind=_breakdown(rows),
            corridors_by_kind=_breakdown(trunks),
            return_by_net={
                net: _counts([row for row in trunks if row["net"] == net])
                for net in sorted(plan.domains.keys() - {rail["net"] for rail in plan.rails})
            },
            by_rail={
                rail["net"]: {
                    **{
                        key: rail[key]
                        for key in (
                            "direction",
                            "source_kind",
                            "missing_evidence",
                            "input_nets",
                            "reference_nets",
                            "source_basis",
                            "port_evidence",
                            "planned_entry_edge",
                            "status",
                        )
                        if key in rail
                    },
                    "endpoint_count": len(rail["endpoints"]),
                    "source_candidate_count": len(rail["source_candidates"]),
                    "external_pad_count": len(rail["external_ports"]),
                    "paths": _counts([row for row in rows if row["net"] == rail["net"]]),
                    "corridors": _counts([row for row in trunks if row["net"] == rail["net"]]),
                }
                for rail in plan.rails
            },
            scope="直连试算 paths 含备选支路，关键段计入树内争用；通道树 corridors 覆盖供回域，按异网对计冲突。零直连不代表无风险，不能证明实际布通、载流或回流连续。",
        )
    return dict(
        summary=summary,
        **({"supply_gaps": plan.supply_gaps} if plan.supply_gaps is not None else {}),
        rails=plan.rails,
        unresolved=plan.unresolved,
        unverified_pads=plan.unverified,
        paths=rows,
        corridors=trunks,
    )
