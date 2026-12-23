"""从单次导出构建执行器内部的只读图证据，供公共图契约联合确认时对照。"""

import json
from collections import defaultdict
from dataclasses import dataclass, replace

from eda_agent.circuit_graph.assembly import Assembly, PinRead, assemble
from eda_agent.circuit_graph.contacts import PageContacts, Point, Wire, WireSegment, trace_page
from eda_agent.circuit_graph.evidence import Terminal, require_snapshot
from eda_agent.circuit_graph.identity import Endpoint, Part
from eda_agent.eda_adapter.offline import _unique
from eda_agent.eda_adapter.pcb import HostPcb, read_host_pcb
from eda_agent.eda_adapter.pin_geometry import GeometryReadback, PinPoint, locate_pins
from eda_agent.eda_adapter.routing import board_outline, inspect_routing
from eda_agent.eda_adapter.schematic import Finding, SchematicSnapshot, inspect_schematic
from eda_agent.eda_adapter.symbols import PinBinding, bind_pins, device_matches, symbol_roles


@dataclass(frozen=True, slots=True)
class LivePins:
    """已按图页和引脚身份定位的补充证据。禁止拿 PCB 网表填充原理图网络。"""

    project: str
    versions: tuple[tuple[str, str], ...]
    geometry: tuple[GeometryReadback, ...] = ()
    nets: tuple[tuple[Terminal, str], ...] = ()


@dataclass(frozen=True, slots=True)
class SymbolEvidence:
    page: str
    primitive: str
    symbol: str | None
    part: str | None
    role: str
    attributes: tuple[tuple[str, str], ...]
    pins: tuple[PinPoint, ...]


@dataclass(frozen=True, slots=True)
class GraphInspection:
    project: str
    archive_sha256: str
    design_digest: str
    versions: tuple[tuple[str, str], ...]
    live_versions: tuple[tuple[str, str], ...]
    symbols: tuple[SymbolEvidence, ...]
    wires: tuple[Wire, ...]
    host: HostPcb
    outline_mil: tuple[tuple[float, float], ...] | None
    tracks: int
    vias: int
    findings: tuple[Finding, ...]
    # 只用于核查归档几何推算，不参与已确认覆盖率与电气比对。
    candidate_contacts: tuple[tuple[str, PageContacts], ...]
    graph: Assembly


def _wires(
    snapshot: SchematicSnapshot, pages: frozenset[str], findings: list[Finding]
) -> tuple[Wire, ...]:
    values = []
    for sheet in snapshot.sheets:
        page = sheet.document.uuid
        if page not in pages:
            continue
        findings.extend(sheet.findings)
        for group in sheet.groups:
            if group.source.kind != "WIRE":
                findings.append(Finding("BUS_NOT_EXPANDED", (group.source.line,)))
                continue
            segments = tuple(
                WireSegment(s.source.local_id, s.start_mil, s.end_mil) for s in group.segments
            )
            values.append(Wire(page, group.source.local_id, segments, group.net))
    return tuple(sorted(values, key=lambda row: (row.page, row.group)))


def _symbol(
    snapshot: SchematicSnapshot,
    binding: PinBinding,
    project: str,
    role: str,
    geometry: GeometryReadback | None,
) -> SymbolEvidence:
    item = binding.instance
    attrs = tuple(
        sorted(
            (k, v)
            for attr in item.attributes
            if isinstance(k := attr.data.get("key"), str)
            and isinstance(v := attr.data.get("value"), str)
        )
    )
    points: tuple[PinPoint, ...] = ()
    if role == "PART" and not binding.findings:
        points = locate_pins(snapshot, project=project, binding=binding, readback=geometry)
    elif geometry is not None:
        raise ValueError("引脚读回对应的实体或符号未核实")
    return SymbolEvidence(
        binding.page, item.source.local_id, item.symbol, item.part, role, attrs, points
    )


def _net_binding(binding: PinBinding) -> PinBinding:
    """双侧网表复核时，空的可选电气类型保持未知，不代替脚号或网络。"""
    blanks = {
        (a.line,)
        for p in binding.pins
        for a in p.attributes
        if a.data.get("key") == "Pin Type" and a.data.get("value") == ""
    }
    return replace(
        binding,
        findings=tuple(
            f
            for f in binding.findings
            if not (f.code == "ATTRIBUTE_VALUE_UNKNOWN" and f.lines in blanks)
        ),
    )


def _instance_reference(binding: PinBinding, key: str) -> str | None:
    """只读解析实例的两种引用编码。禁止以显示名或对侧焊盘补猜身份。"""
    item = binding.instance
    values = [a.data.get("value") for a in item.attributes if a.data.get("key") == key]
    if len(values) > 1:
        raise ValueError("重复的实例库引用")
    direct = values[0] if values else None
    if direct is not None and not isinstance(direct, str):
        raise ValueError("实例库引用格式错误")
    attrs = item.source.data.get("attrs")
    raw = attrs.get(key + "Name") if isinstance(attrs, dict) else None
    if raw is None or raw == "":
        return direct or None
    if not isinstance(raw, str):
        raise ValueError("实例库引用描述格式错误")
    entry = json.loads(raw, object_pairs_hook=_unique)
    if entry == {}:
        return direct or None
    uid = entry.get("uuid") if isinstance(entry, dict) else None
    if not isinstance(uid, str) or not uid.strip() or uid.strip() != uid:
        raise ValueError("实例库引用缺少唯一标识")
    if direct and direct != uid:
        raise ValueError("实例库引用两种编码冲突")
    return uid


def _reference(symbol: SymbolEvidence, key: str) -> str | None:
    matches = [v for k, v in symbol.attributes if k == key]
    return matches[0] if len(matches) == 1 and matches[0].strip() else None


def _candidates(
    graph: Assembly, symbols: list[SymbolEvidence], wires: tuple[Wire, ...]
) -> tuple[tuple[str, PageContacts], ...]:
    bound = {(s.page, s.primitive): s for s in symbols}
    points: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    for item in graph.board.identities:
        if not item.matched or not item.uid:
            continue
        part = item.schematic[0]
        symbol = bound[part.document, part.primitive]
        for pin in symbol.pins:
            points[part.document].append(
                (Terminal(part.document, item.uid, pin.pin_id), pin.derived_mil)
            )
    return tuple(
        (page, trace_page(page, (w for w in wires if w.page == page), points[page]))
        for page, _ in graph.pages
    )


def inspect_graph(
    payload: bytes,
    *,
    max_bytes: int,
    project: str,
    board: str,
    primary: str,
    version: str,
    supplement: LivePins | None = None,
) -> GraphInspection:
    """归档在内存中只解码一次。推算的连接点留作候选，独立读回才参与导线接触判定。"""
    snapshot = inspect_schematic(payload, max_bytes=max_bytes)
    return inspect_snapshot(
        snapshot,
        project=project,
        board=board,
        primary=primary,
        version=version,
        supplement=supplement,
    )


def inspect_snapshot(
    snapshot: SchematicSnapshot,
    *,
    project: str,
    board: str,
    primary: str,
    version: str,
    supplement: LivePins | None = None,
    effective_footprints: dict[str, str] | None = None,
) -> GraphInspection:
    host = read_host_pcb(
        snapshot,
        board=board,
        primary_pcb=primary,
        expected_version=version,
        effective_footprints=effective_footprints,
    )
    versions = {doc.uuid: doc.version or "" for doc in snapshot.documents}
    live = supplement or LivePins(project, ())
    current = dict(live.versions)
    if len(current) != len(live.versions):
        raise ValueError("补充证据文档版本重复")
    require_snapshot(versions, current, archive_project=project, live_project=live.project)
    if any(o.findings for o in snapshot.owners):
        raise ValueError("存在无法核实归属的图页")
    pages = frozenset(o.page for o in snapshot.owners if o.board == board)
    readings = {(g.scope.page, g.scope.primitive): g for g in live.geometry}
    names = dict(live.nets)
    if len(readings) != len(live.geometry) or len(names) != len(live.nets):
        raise ValueError("补充证据作用域重复")
    if any(not isinstance(name, str) or (name and not name.strip()) for name in names.values()):
        raise ValueError("引脚网络补充值无效")
    routing = inspect_routing(host)
    findings = [*host.findings, *routing.findings]
    try:
        outline = board_outline(host)
    except ValueError:
        findings.append(Finding("OUTLINE_UNRESOLVED", (host.document.head.line,)))
        outline = None
    wires = _wires(snapshot, pages, findings)
    roles = symbol_roles(snapshot)
    docs = {doc.uuid: doc for doc in snapshot.documents}
    symbols = []
    sch = []
    reads = []
    for binding in bind_pins(snapshot):
        if binding.page not in pages:
            continue
        instance = binding.instance
        primitive = instance.source.local_id
        role = roles.get(instance.symbol or "", "UNKNOWN")
        if supplement is not None and effective_footprints is not None and role == "PART":
            binding = _net_binding(binding)
        reading = readings.pop((binding.page, primitive), None)
        if reading is not None and binding.page not in current:
            raise ValueError("缺少几何读回页版本")
        symbol = _symbol(snapshot, binding, project, role, reading)
        symbols.append(symbol)
        if role != "PART":
            if role not in ("NETFLAG", "NETPORT", "NONEELEC_SYMBOL", "SHEET_SYMBOL") or any(
                (key in ("Designator", "Footprint") and value.strip())
                or (
                    key == "Device"
                    and (effective_footprints is None or instance.uid in effective_footprints)
                )
                for key, value in symbol.attributes
            ):
                findings.append(Finding("ROLE_UNRESOLVED", (instance.source.line,)))
            continue
        findings.extend(binding.findings)
        device = _reference(symbol, "Device")
        footprint = _reference(symbol, "Footprint")
        # 只读图可用双侧独立网表复核实例覆盖值。不得回写库默认值或改变写入清单条件。
        if effective_footprints is not None and instance.uid:
            device = _instance_reference(binding, "Device")
            footprint = effective_footprints[instance.uid]
        verified = device_matches(docs.get(device or ""), symbol=symbol.symbol, footprint=footprint)
        if not verified:
            if effective_footprints is not None and instance.uid:
                findings.append(Finding("INSTANCE_LIBRARY_OVERRIDE", (instance.source.line,)))
            else:
                findings.append(Finding("DEVICE_REFERENCE_UNVERIFIED", (instance.source.line,)))
        sch.append(
            Part(
                project,
                board,
                binding.page,
                primitive,
                instance.uid,
                instance.designator,
                device,
                footprint,
                tuple(Endpoint(pin.source.local_id, pin.number, None) for pin in binding.pins),
                library_unverified=not verified and effective_footprints is None,
            )
        )
        if not instance.uid:
            if reading is not None:
                raise ValueError("引脚读回缺少物理实体身份")
            continue
        for point in symbol.pins:
            terminal = Terminal(binding.page, instance.uid, point.pin_id)
            if reading is not None or terminal in names:
                reads.append(
                    PinRead(
                        terminal,
                        point.confirmed_mil,
                        names.pop(terminal, None),
                        point.state == "CONFLICT",
                    )
                )
    if readings or names:
        raise ValueError("存在未匹配的补充证据")
    pcb = tuple(
        Part(
            project,
            board,
            primary,
            p.source.local_id,
            p.uid,
            p.designator,
            p.device,
            p.footprint,
            tuple(Endpoint(pad.pad_id, pad.number, pad.net) for pad in p.pad_nets),
        )
        for p in host.components
    )
    graph = assemble(
        project=project,
        board=board,
        host_pcb=primary,
        pages=pages,
        archive_versions=versions,
        schematic=tuple(sch),
        pcb=pcb,
        wires=wires,
        live_project=live.project,
        live_versions=current,
        reads=tuple(reads),
    )
    return GraphInspection(
        project,
        snapshot.archive_sha256,
        snapshot.design_digest,
        tuple(sorted(versions.items())),
        tuple(sorted(current.items())),
        tuple(sorted(symbols, key=lambda s: (s.page, s.primitive))),
        wires,
        host,
        outline,
        len(routing.tracks),
        len(routing.vias),
        tuple(findings),
        _candidates(graph, symbols, wires),
        graph,
    )
