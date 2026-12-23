"""从执行器已核实的单板证据投影公共图，不把缺证当空网或未布线。"""

import json
from collections import defaultdict
from datetime import UTC, datetime
from hashlib import sha256

import contracts as c
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.circuit_graph.identity import Part
from eda_agent.eda_adapter.pcb import _number
from eda_agent.eda_adapter.records import Document, required_text
from eda_agent.eda_adapter.routing import (
    archive_top_pad_boxes,
    component_routing,
    copper_details,
    inspect_routing,
)
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.symbols import bind_pins

from .archive_graph import GraphInspection

_STATES = {
    "无映射": c.EndpointMatchState.UNMAPPED,
    "多解": c.EndpointMatchState.AMBIGUOUS,
    "缺证": c.EndpointMatchState.MISSING_EVIDENCE,
    "冲突": c.EndpointMatchState.CONFLICT,
    "均空": c.EndpointMatchState.BOTH_EMPTY,
    "同网": c.EndpointMatchState.MATCHED,
}


def _key(*parts: str) -> str:
    if any(not p.strip() or "::" in p or p.startswith(":") or p.endswith(":") for p in parts):
        raise ValueError("局部身份键有歧义")
    return "::".join(parts)


def _terminal(t: Terminal) -> str:
    return _key(t.doc, t.uid, t.local_id)


def _ref(parts: tuple[Part, ...]) -> c.ScopedObjectRef | None:
    if len(parts) != 1:
        return None
    p = parts[0]
    return c.ScopedObjectRef(
        project_uuid=p.project, doc_uuid=p.document, object_type="COMPONENT", local_id=p.primitive
    )


def _document(d: Document, project: c.ProjectIdentity, kind: c.DocType) -> c.DocumentRef:
    (meta,) = (r for r in d.records if r.kind == "META")
    return c.DocumentRef(
        project_uuid=project.project_uuid,
        board_uuid=project.board_uuid,
        doc_uuid=d.uuid,
        doc_type=kind,
        doc_name=required_text(meta.data, "title", meta.line),
        doc_version=d.version or "",
    )


def _point(xy: tuple[float, float]) -> c.Point2DMil:
    return c.Point2DMil(x_mil=xy[0], y_mil=xy[1])


def _routing(view: GraphInspection) -> list[c.PcbRoutingPrimitive]:
    routing = inspect_routing(view.host)
    result = []
    for r in (*routing.tracks, *routing.vias):
        via = r.kind == "VIA"
        net = r.data.get("netName")
        result.append(
            c.PcbRoutingPrimitive(
                primitive_id=r.local_id,
                kind=r.kind,
                layer="MULTI" if via else str(r.data["layerId"]),
                net_name=net if isinstance(net, str) else None,
                width_mil=_number(r, "viaDiameter" if via else "width"),
                points_mil=[
                    _point((_number(r, prefix + "X"), _number(r, prefix + "Y")))
                    for prefix in (("center",) if via else ("start", "end"))
                ],
            )
        )
    for r in routing.teardrops:
        layer = r.data.get("layerId")
        net = r.data.get("netName")
        result.append(
            c.PcbRoutingPrimitive(
                primitive_id=r.local_id,
                kind=r.kind,
                layer=str(layer) if type(layer) is int else "UNKNOWN",
                net_name=net if isinstance(net, str) else None,
            )
        )
    if len({p.primitive_id for p in result}) != len(result):
        raise ValueError("布线图元身份冲突")
    return sorted(result, key=lambda x: x.primitive_id)


def _networks(
    view: GraphInspection | None, pins: dict[str, c.PinEntity], pads: dict[str, c.PadEntity]
) -> dict[str, c.NetEntity]:
    # 空网是单个端点的状态，不能把互不连接的器件聚成一个模块。
    nets: dict[str, c.NetEntity] = {}

    def ensure(name: str, endpoint: str) -> c.NetEntity:
        key = name or "@empty:" + endpoint
        if key in nets and nets[key].net_name != name:
            raise ValueError("网络身份键冲突")
        if key not in nets:
            nets[key] = c.NetEntity(net_key=key, net_name=name, is_explicit_empty=name == "")
        return nets[key]

    for key, pin in pins.items():
        if pin.resolved_net is not None:
            ensure(pin.resolved_net, key).pin_keys.append(key)
    for key, pad in pads.items():
        if pad.pcb_net is not None:
            ensure(pad.pcb_net, key).pad_keys.append(key)
    for sym in view.symbols if view is not None else ():
        if sym.role != "NETFLAG":
            continue
        names = [v for k, v in sym.attributes if k == "Global Net Name" and v.strip()]
        if len(names) != 1 or names[0] not in nets:
            continue
        net = nets[names[0]]
        if names[0] not in net.power_symbol_names:
            net.power_symbol_names.append(names[0])
        net.net_class_evidence.append(
            c.EvidenceItem(
                source=c.EvidenceSource.POWER_SYMBOL,
                summary="原理图电源符号的全局网名",
                details=dict(page=sym.page, primitive=sym.primitive, name=names[0]),
            )
        )
    conflicted_pins = {
        p
        for pad in pads.values()
        if pad.match_state == c.EndpointMatchState.CONFLICT
        for p in pad.matched_pin_keys
    }
    for k, n in nets.items():
        states = {pads[p].match_state for p in n.pad_keys}
        conflict = c.EndpointMatchState.CONFLICT in states or any(
            pins[p].net_conflict or p in conflicted_pins for p in n.pin_keys
        )
        missing = bool(
            states
            & {
                c.EndpointMatchState.UNMAPPED,
                c.EndpointMatchState.AMBIGUOUS,
                c.EndpointMatchState.MISSING_EVIDENCE,
            }
        )
        nets[k] = n.model_copy(update={"has_conflict": conflict, "has_missing_evidence": missing})
    return nets


def project_graph(
    snapshot: SchematicSnapshot,
    view: GraphInspection,
    project: c.ProjectIdentity,
    *,
    include_routing: bool,
) -> c.UnifiedCircuitGraph:
    host = view.host
    if (project.project_uuid, project.board_uuid, project.primary_pcb_doc_uuid) != (
        view.project,
        host.board,
        host.document.uuid,
    ) or view.archive_sha256 != snapshot.archive_sha256:
        raise ValueError("统一图作用域不一致")
    pages = {p for p, _ in view.graph.pages}
    documents = [
        _document(d, project, c.DocType.SCHEMATIC_PAGE)
        for d in snapshot.documents
        if d.uuid in pages
    ]
    documents.append(_document(host.document, project, c.DocType.HOST_PCB))
    symbols = {(s.page, s.primitive): s for s in view.symbols}
    bindings = {(b.page, b.instance.source.local_id): b for b in bind_pins(snapshot)}
    footprints = {p.source.local_id: p for p in host.components}
    routing = inspect_routing(host)
    states = component_routing(
        host, routing, pad_boxes=archive_top_pad_boxes(snapshot, host, routing)
    )
    identities = []
    components = {}
    placements = {}
    pins = {}
    pads = {}
    preexisting = []
    missing = []
    by_pin = {p.terminal: p for p in view.graph.pins}
    overrides = {f.lines[0] for f in view.findings if f.code == "INSTANCE_LIBRARY_OVERRIDE"}
    for item in view.graph.board.identities:
        uid = item.uid
        left, right = _ref(item.schematic), _ref(item.pcb)
        part = (item.schematic or item.pcb)[0]
        identities.append(
            c.IdentityMappingRecord(
                component_unique_id=uid,
                schematic_ref=left,
                pcb_ref=right,
                device_uuid=part.device,
                footprint_uuid=part.footprint,
                matched=item.matched,
                issues=[i.value for i in item.issues],
            )
        )
        if not item.matched or not uid or not part.designator:
            missing.append(
                c.DiagnosticItem(
                    code="IDENTITY_UNRESOLVED",
                    message="实体身份未核实",
                    target=left or right,
                    details={"uid": uid, "issues": identities[-1].issues},
                )
            )
            continue
        sym = symbols[part.document, part.primitive]
        b = bindings[part.document, part.primitive]
        fp = footprints[item.pcb[0].primitive]
        attrs = dict(sym.attributes)
        components[uid] = c.ComponentEntity(
            unique_id=uid,
            designator=part.designator,
            value=attrs.get("Value") or attrs.get("Manufacturer Part"),
            device_uuid=part.device,
            symbol_uuid=sym.symbol,
            footprint_uuid=part.footprint,
            schematic_doc_uuids=[part.document],
            pcb_primitive_id=fp.source.local_id,
            attributes=attrs,
            library_verified=b.instance.source.line not in overrides,
        )
        if fp.side:
            placements[uid] = c.PcbPlacement(
                component_unique_id=uid,
                doc_uuid=host.document.uuid,
                primitive_id=fp.source.local_id,
                x_mil=fp.x_mil,
                y_mil=fp.y_mil,
                side=c.BoardSide(fp.side),
                angle_deg=fp.angle,
                locked=fp.locked,
                routed=states[fp.source.local_id].routed,
            )
        else:
            missing.append(
                c.DiagnosticItem(code="PLACEMENT_SIDE_UNKNOWN", message="板面未知", target=right)
            )
        geometry = {p.pin_id: p for p in sym.pins}
        for p in b.pins:
            t = Terminal(part.document, uid, p.source.local_id)
            key = _terminal(t)
            evidence = by_pin[t]
            xy = geometry[t.local_id].confirmed_mil
            pins[key] = c.PinEntity(
                pin_key=key,
                doc_uuid=t.doc,
                component_unique_id=uid,
                pin_id=t.local_id,
                pin_number=p.number,
                pin_name=p.name,
                electrical_type=p.pin_type,
                contact_state=c.ContactState(evidence.contact.state.value),
                archive_net=evidence.archive_net,
                live_net=evidence.live_net,
                resolved_net=evidence.resolved_net,
                net_conflict=evidence.net_conflict,
                geometry_conflict=evidence.geometry_conflict,
                location_mil=_point(xy) if xy else None,
                location_source=c.DataSource.LIVE_API if xy else None,
            )
            if xy is None or evidence.resolved_net is None:
                missing.append(
                    c.DiagnosticItem(
                        code="PIN_INCOMPLETE",
                        message="引脚位置或网络未核实",
                        target=left,
                        details={"pin_key": key},
                    )
                )
    numbers = {(p.uid, pad.pad_id): pad.number for p in host.components for pad in p.pad_nets}
    for check in view.graph.board.connections.checks:
        t = check.pad
        key = _terminal(t)
        state = _STATES[check.state]
        pads[key] = c.PadEntity(
            pad_key=key,
            doc_uuid=t.doc,
            component_unique_id=t.uid,
            pad_id=t.local_id,
            pad_number=numbers[t.uid, t.local_id],
            pcb_net=check.pcb_net,
            matched_pin_keys=[_terminal(p) for p in check.candidates],
            match_state=state,
        )
        if state == c.EndpointMatchState.CONFLICT:
            preexisting.append(
                c.DiagnosticItem(
                    code="PIN_PAD_NET_CONFLICT",
                    message=f"{components[t.uid].designator}.{numbers[t.uid, t.local_id]} 原理图与 PCB 网络不一致",
                    target=c.ScopedObjectRef(
                        project_uuid=view.project, doc_uuid=t.doc, object_type="PAD", local_id=key
                    ),
                    details=dict(schematic=check.schematic_net, pcb=check.pcb_net),
                )
            )
        elif state not in (c.EndpointMatchState.MATCHED, c.EndpointMatchState.BOTH_EMPTY):
            missing.append(
                c.DiagnosticItem(
                    code=state.value, message="焊盘网络未核实", details={"pad_key": key}
                )
            )
    wire_names = {(w.page, w.group): w.net for w in view.wires}
    wires = {}
    for page, trace in view.graph.pages:
        for branch in trace.branches:
            key = _key(page, branch.wire)
            wires[key] = c.LocalWireBranch(
                branch_key=key,
                page_doc_uuid=page,
                wire_id=branch.wire,
                line_group_id=branch.line_group,
                connected_pin_keys=sorted(_terminal(t) for t in branch.pins),
                explicit_net_name=wire_names[page, branch.wire],
            )
        if trace.incomplete:
            missing.append(
                c.DiagnosticItem(
                    code="WIRE_INCOMPLETE",
                    message="零长度或不连续的导线组不推断接触",
                    details={"page": page, "groups": list(trace.incomplete)},
                )
            )
    findings: dict[str, list[int]] = defaultdict(list)
    for f in view.findings:
        findings[f.code].extend(f.lines)
    warnings = [
        c.DiagnosticItem(
            code=k,
            message="归档诊断，详见原始行号",
            severity=c.DiagnosticSeverity.WARNING,
            details={"lines": sorted(lines)},
        )
        for k, lines in sorted(findings.items())
    ]
    # 契约无弧角、泪滴路径或铺铜子对象字段。保留归档定位和内容摘要，禁止按空列表解释。
    detailed = [
        *routing.tracks,
        *routing.vias,
        *routing.teardrops,
        *routing.copper,
        *routing.regions,
    ]
    if detailed or any(v.routed is None for v in states.values()):
        warnings.append(
            c.DiagnosticItem(
                code="ROUTING_EVIDENCE",
                severity=c.DiagnosticSeverity.WARNING,
                message="逐件布线判定及复杂图元归档索引，铺铜不计入线段数",
                details={
                    "states": {k: v.value for k, v in states.items()},
                    "layers": {str(k): v for k, v in routing.layers.items()},
                    "copper": copper_details(routing),
                    "records": [
                        [
                            r.line,
                            r.kind,
                            r.local_id,
                            r.data.get("layerId"),
                            r.data.get("angle"),
                            r.data.get("refs"),
                            sha256(json.dumps(dict(r.data), sort_keys=True).encode()).hexdigest(),
                        ]
                        for r in detailed
                    ],
                },
            )
        )
    for field in ("bbox_mil", "locked", "routed"):
        absent = sorted(uid for uid, v in placements.items() if getattr(v, field) is None)
        if absent:
            missing.append(
                c.DiagnosticItem(
                    code="PLACEMENT_INCOMPLETE",
                    message=f"封装缺少 {field} 证据",
                    details=dict(field=field, uids=absent),
                )
            )
    if not view.outline_mil:
        missing.append(
            c.DiagnosticItem(code="OUTLINE_UNRESOLVED", message="缺少已核验的单一折线板框")
        )
    coverage = view.graph.coverage
    sources = {
        "components": c.DataSource.ARCHIVE,
        "pcb_placements": c.DataSource.ARCHIVE,
        "pads": c.DataSource.ARCHIVE,
        "local_wires": c.DataSource.DERIVED,
    }
    if view.live_versions:
        sources.update(
            {
                "pins.live_net": c.DataSource.LIVE_API,
                "pins.location_mil": c.DataSource.LIVE_API,
                "components.footprint_uuid": c.DataSource.DERIVED,
            }
        )
    graph = c.UnifiedCircuitGraph(
        graph_digest="待计算",
        captured_at=datetime.now(UTC),
        project=project,
        documents=sorted(documents, key=lambda d: d.doc_uuid),
        components=components,
        pins=pins,
        pads=pads,
        pcb_placements=placements,
        nets=_networks(view, pins, pads),
        local_wires=wires,
        cross_doc_identity=identities,
        pcb_routing_summary=c.PcbRoutingSummary(
            host_pcb_doc_uuid=host.document.uuid,
            track_count=view.tracks,
            via_count=view.vias,
            board_outline_mil=[_point(xy) for xy in view.outline_mil or ()],
            outline_verified=bool(view.outline_mil),
        ),
        pcb_routing_primitives=_routing(view) if include_routing else None,
        provenance=c.DataProvenance(
            archive_sha256=view.archive_sha256,
            capture_scope="单板只读归档与同快照网表、引脚几何"
            if view.live_versions
            else "单板只读归档",
            field_sources=sources,
        ),
        coverage=c.CoverageReport(
            entities_total=len(identities),
            entities_matched=coverage.entities_matched,
            identities_unresolved=coverage.identities_unresolved,
            pins_excluded=coverage.pins_excluded,
            pads_excluded=coverage.pads_excluded,
            electrical_state_counts={_STATES[k]: v for k, v in coverage.electrical_counts},
            preexisting_issues=preexisting,
            missing_items=missing,
            warnings=warnings,
        ),
    )
    return graph.model_copy(update={"graph_digest": c.canonical_digest(graph)})
