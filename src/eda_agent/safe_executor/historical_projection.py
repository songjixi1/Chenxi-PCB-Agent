"""历史归档的双侧端点证据。图页引脚与板上焊盘有各自独立的身份和网名。"""

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import contracts as c
from eda_agent.circuit_graph.contacts import Point, trace_page
from eda_agent.circuit_graph.evidence import Terminal, compare_connections
from eda_agent.eda_adapter.pcb import _pad_net
from eda_agent.eda_adapter.pin_geometry import locate_pins, native_pin
from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.symbols import bind_pins
from eda_agent.eda_adapter.wire_flags import flags_by_wire

from .archive_graph import _net_binding, _wires
from .projection import _STATES, _key, _networks, _point, _terminal


@dataclass
class EndpointEvidence:
    pins: dict[str, c.PinEntity] = field(default_factory=dict)
    pads: dict[str, c.PadEntity] = field(default_factory=dict)
    branches: dict[str, c.LocalWireBranch] = field(default_factory=dict)
    pages: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    issues: list[c.DiagnosticItem] = field(default_factory=list)
    wire_sources: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def counts(self) -> dict[c.EndpointMatchState, int]:
        return dict(Counter(p.match_state for p in self.pads.values()))

    @property
    def nets(self) -> dict[str, c.NetEntity]:
        return _networks(None, self.pins, self.pads)


def _unique_endpoint(point: Point, endpoints: set[Point]) -> Point:
    """图页转换仅校正相邻浮点表示。两个候选、已精确命中或间隔更大均不改。"""
    if point in endpoints:
        return point
    x, y = point
    hits = [
        (a, b)
        for a in (math.nextafter(x, -math.inf), x, math.nextafter(x, math.inf))
        for b in (math.nextafter(y, -math.inf), y, math.nextafter(y, math.inf))
        if (a, b) in endpoints
    ]
    return hits[0] if len(hits) == 1 else point


def _trace(
    snapshot: SchematicSnapshot,
    pages: frozenset[str],
    project_id: str,
    members: set[str],
    result: EndpointEvidence,
    warnings: list[str],
    layout_contacts: bool,
) -> dict[Terminal, str | None]:
    positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    for original in bind_pins(snapshot):
        binding = _net_binding(original)
        uid = binding.instance.uid
        if not uid or uid not in members or binding.page not in pages:
            continue
        result.pages[uid].add(binding.page)
        if binding.findings:
            warnings.append(f"原理图器件 {uid} 的符号绑定缺证")
            continue
        try:
            points = {
                p.pin_id: p.derived_mil
                for p in locate_pins(snapshot, project=project_id, binding=binding)
            }
            # 与重开核验使用同一镜像变换，保留原理图证据，不以焊盘反填脚位。
            if binding.instance.source.data.get("isMirror") is True:
                for pin in binding.pins:
                    x, y, _ = native_pin(binding.instance.source.data, pin.source.data)
                    points[pin.source.local_id] = (x * 10, -y * 10)
        except ValueError as exc:
            warnings.append(f"原理图器件 {uid} 位置缺证：{exc}")
            points = {}
        for pin in binding.pins:
            terminal = Terminal(binding.page, uid, pin.source.local_id)
            key = _terminal(terminal)
            if key in result.pins:
                raise ValueError(f"图页引脚身份重复：{key}")
            point = points.get(terminal.local_id)
            positions[binding.page].append((terminal, point))
            result.pins[key] = c.PinEntity(
                pin_key=key,
                doc_uuid=binding.page,
                component_unique_id=uid,
                pin_id=terminal.local_id,
                pin_number=pin.number,
                pin_name=pin.name,
                electrical_type=pin.pin_type,
                location_mil=_point(point) if point else None,
                location_source=c.DataSource.DERIVED if point else None,
            )

    wires = _wires(snapshot, pages, [])
    flags = flags_by_wire(snapshot)
    schematic: dict[Terminal, str | None] = {}
    for page in sorted(pages):
        groups = {w.group: w for w in wires if w.page == page}
        traced = trace_page(page, groups.values(), positions[page])
        # 保留原始推算坐标。已有交叉、多组或线段内部接触时不可通过吸附消除歧义。
        absent = {hit.terminal for hit in traced.contacts if hit.state.value == "NO_CONTACT"}
        if layout_contacts and absent:
            endpoints = {p for w in groups.values() for s in w.segments for p in (s.start, s.end)}
            corrected = [
                (t, _unique_endpoint(p, endpoints) if t in absent and p is not None else p)
                for t, p in positions[page]
            ]
            if corrected != positions[page]:
                traced = trace_page(page, groups.values(), corrected)
        # 原生归档可用单个零长度线段承载直接贴脚的网标。只接受同页唯一触点、
        # 经 wire_flags 核实的唯一网标，普通退化线段仍保留缺证状态。
        direct: dict[str, Terminal] = {}
        counts = Counter(group for hit in traced.contacts for group in hit.groups)
        for hit in traced.contacts:
            pk = _terminal(hit.terminal)
            state = c.ContactState(hit.state.value)
            if state == c.ContactState.GROUP_INCOMPLETE and len(hit.groups) == 1:
                group = hit.groups[0]
                lines = groups[group].segments
                marks = flags.get((page, group), ())
                if (
                    counts[group] == 1
                    and len(lines) == len(marks) == 1
                    and lines[0].start == lines[0].end == marks[0].point
                ):
                    direct[group] = hit.terminal
                    state = c.ContactState.ENDPOINT
            result.pins[pk] = result.pins[pk].model_copy(update={"contact_state": state})
            schematic[hit.terminal] = None
        for branch in traced.branches:
            pins = branch.pins
            if branch.wire in direct:
                pins = frozenset({direct[branch.wire]})
            if not pins:
                continue
            key = _key(page, branch.wire)
            labels = flags.get((page, branch.wire), ())
            raw = groups[branch.wire].net
            names = {f.name for f in labels}
            if raw:
                names.add(raw)
            name = next(iter(names)) if len(names) == 1 else None
            keys = sorted(_terminal(t) for t in pins)
            source = dict(
                branch_key=key,
                wire_net=raw,
                flags=[dict(name=f.name, primitive=f.primitive, ulp=f.ulp) for f in labels],
            )
            if len(names) > 1:
                result.issues.append(
                    c.DiagnosticItem(
                        code="WIRE_NET_CONFLICT",
                        message=f"线组 {key} 的网络名称不一致",
                        details=source,
                    )
                )
            for terminal in pins:
                schematic[terminal] = name
                pk = _terminal(terminal)
                result.wire_sources[pk] = source
                result.pins[pk] = result.pins[pk].model_copy(
                    update={"archive_net": name, "net_conflict": len(names) > 1}
                )
            result.branches[key] = c.LocalWireBranch(
                branch_key=key,
                page_doc_uuid=page,
                wire_id=branch.wire,
                line_group_id=branch.line_group,
                connected_pin_keys=keys,
                explicit_net_name=name,
            )
    return schematic


def project_endpoints(
    snapshot: SchematicSnapshot,
    board: dict[str, Any],
    pcb: Document,
    board_uuid: str,
    project_id: str,
    warnings: list[str],
    *,
    layout_contacts: bool = False,
) -> EndpointEvidence:
    """只在同一板、同一器件和同一脚号内建立候选关系，保留一脚多焊盘与多解。"""
    result = EndpointEvidence()
    members = {str(row.get("uid") or row.get("pid")) for row in board["components"]}
    pages = frozenset(o.page for o in snapshot.owners if o.board == board_uuid)
    schematic = _trace(snapshot, pages, project_id, members, result, warnings, layout_contacts)
    by_number: dict[tuple[str, str], list[Terminal]] = defaultdict(list)
    for pin in schematic:
        number = result.pins[_terminal(pin)].pin_number
        if number:
            by_number[pin.uid, number].append(pin)

    # 读取原始焊盘键，避免按脚号回填时把空网改成另一个同号焊盘的网。
    raw: dict[tuple[str, str, str], str | None] = {}
    for row in pcb.records:
        if row.kind != "PAD_NET":
            continue
        fact = _pad_net(row, [])
        identity = (fact.component_id, fact.number, fact.pad_id)
        if identity in raw:
            raise ValueError(f"焊盘网络身份重复：{identity}")
        raw[identity] = fact.net
    board_nets: dict[Terminal, str | None] = {}
    numbers: dict[Terminal, str] = {}
    links: list[tuple[Terminal, Terminal]] = []
    for component in board["components"]:
        uid = str(component.get("uid") or component.get("pid"))
        for pad in component.get("pads", []):
            terminal = Terminal(pcb.uuid, uid, str(pad.get("id") or ""))
            if terminal in numbers:
                raise ValueError(f"焊盘身份重复：{terminal}")
            number = str(pad.get("num") or "")
            numbers[terminal] = number
            board_nets[terminal] = raw.get((str(component["pid"]), number, terminal.local_id))
            links.extend((pin, terminal) for pin in by_number[uid, number])

    checks = compare_connections(schematic.items(), board_nets.items(), links)
    pcb_names: dict[str, set[str]] = defaultdict(set)
    for check in checks.checks:
        t = check.pad
        key = _terminal(t)
        state = _STATES[check.state]
        matches = [_terminal(p) for p in check.candidates]
        result.pads[key] = c.PadEntity(
            pad_key=key,
            doc_uuid=t.doc,
            component_unique_id=t.uid,
            pad_id=t.local_id,
            pad_number=numbers[t],
            pcb_net=check.pcb_net,
            matched_pin_keys=matches,
            match_state=state,
        )
        if len(matches) != 1:
            continue
        pk = matches[0]
        if check.pcb_net is not None:
            pcb_names[pk].add(check.pcb_net)
        if state == c.EndpointMatchState.CONFLICT:
            result.pins[pk] = result.pins[pk].model_copy(update={"net_conflict": True})
            result.issues.append(
                c.DiagnosticItem(
                    code="PIN_PAD_NET_CONFLICT",
                    message=f"{pk} 与 {key} 的网络不一致",
                    details=dict(
                        uid=t.uid,
                        pin_key=pk,
                        pad_key=key,
                        schematic=check.schematic_net,
                        pcb=check.pcb_net,
                        **result.wire_sources[pk],
                    ),
                )
            )
    for pk, entity in result.pins.items():
        # 保留板侧拓扑供历史分区。此值不会反填原理图原始网名或提升匹配等级。
        names = pcb_names[pk]
        result.pins[pk] = entity.model_copy(
            update={
                "net_conflict": entity.net_conflict or len(names) > 1,
                "resolved_net": next(iter(names)) if len(names) == 1 else entity.archive_net,
            }
        )
    warnings.append(f"历史工程局部导线派生 {len(result.branches)} 组，未执行实时读回")
    return result
