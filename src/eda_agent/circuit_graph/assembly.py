"""同一块板的离线构图步骤。只消费已解码的事实，不访问工程或规定公共契约。"""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .contacts import Contact, ContactState, PageContacts, Point, Wire, trace_page
from .evidence import Terminal, require_snapshot
from .identity import BoardEvidence, Part, map_board


@dataclass(frozen=True, slots=True)
class PinRead:
    terminal: Terminal
    # 仅接收核实过的连接点。几何冲突不能降级为无接触或使用推算坐标。
    confirmed_mil: Point | None
    net: str | None
    geometry_conflict: bool = False


@dataclass(frozen=True, slots=True)
class PinEvidence:
    contact: Contact
    archive_net: str | None
    live_net: str | None
    resolved_net: str | None
    net_conflict: bool
    geometry_conflict: bool

    @property
    def terminal(self) -> Terminal:
        return self.contact.terminal


@dataclass(frozen=True, slots=True)
class Coverage:
    entities_matched: int
    identities_unresolved: int
    pins_excluded: int
    pads_excluded: int
    located_pins: int
    endpoint_contacts: int
    conflicts: tuple[Terminal, ...]
    missing_networks: tuple[Terminal, ...]
    electrical_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class Assembly:
    board: BoardEvidence
    pages: tuple[tuple[str, PageContacts], ...]
    pins: tuple[PinEvidence, ...]
    coverage: Coverage


def _pin_net(contact: Contact, archive: str | None, live: PinRead | None) -> PinEvidence:
    observed = live.net if live else None
    # 空字符串是已知空网，None 是缺证。无名导线本身无法证明引脚为空网。
    wire = contact.explicit_net or None
    names = {n for n in (archive, observed, wire) if n is not None}
    if any(not isinstance(n, str) or (n and not n.strip()) for n in names):
        raise ValueError("网名无效")
    resolved = next(iter(names)) if len(names) == 1 else None
    return PinEvidence(
        contact,
        archive,
        observed,
        resolved,
        len(names) > 1,
        live.geometry_conflict if live else False,
    )


def assemble(
    *,
    project: str,
    board: str,
    host_pcb: str,
    pages: frozenset[str],
    archive_versions: Mapping[str, str],
    schematic: tuple[Part, ...],
    pcb: tuple[Part, ...],
    wires: tuple[Wire, ...],
    live_project: str,
    live_versions: Mapping[str, str],
    reads: tuple[PinRead, ...],
) -> Assembly:
    """先消歧实体，再按图页核对连接点与网名，最后按同号焊盘逐个比对。"""
    require_snapshot(
        archive_versions, live_versions, archive_project=project, live_project=live_project
    )
    if not pages | {host_pcb} <= archive_versions.keys():
        raise ValueError("归档文档版本不完整")
    initial = map_board(
        project=project, board=board, host_pcb=host_pcb, pages=pages, schematic=schematic, pcb=pcb
    )
    archive: dict[Terminal, str | None] = {}
    for identity in initial.identities:
        if identity.matched and identity.uid is not None:
            part = identity.schematic[0]
            for pin in part.endpoints:
                archive[Terminal(part.document, identity.uid, pin.local_id)] = pin.net
    observed: dict[Terminal, PinRead] = {}
    for read in reads:
        terminal = read.terminal
        if terminal.doc not in live_versions or terminal not in archive or terminal in observed:
            raise ValueError("读回引脚未消歧、缺少版本或重复")
        if type(read.geometry_conflict) is not bool or (
            read.geometry_conflict and read.confirmed_mil is not None
        ):
            raise ValueError("几何冲突不得提供确认坐标")
        observed[terminal] = read
    grouped: dict[str, list[Wire]] = defaultdict(list)
    for wire in wires:
        if wire.page not in pages:
            raise ValueError("导线不属于当前板卡")
        grouped[wire.page].append(wire)
    positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    for key in sorted(archive):
        positions[key.doc].append((key, observed[key].confirmed_mil if key in observed else None))
    traces = tuple(
        (page, trace_page(page, grouped[page], positions[page])) for page in sorted(pages)
    )
    pins = tuple(
        _pin_net(contact, archive[contact.terminal], observed.get(contact.terminal))
        for _, trace in traces
        for contact in trace.contacts
    )
    # 同一条已确认的局部支路不能同时属于两个不同网络。缺证不沿线猜补。
    by_pin = {p.terminal: p for p in pins}
    incompatible: set[Terminal] = set()
    for _, trace in traces:
        for branch in trace.branches:
            names = {
                name
                for key in branch.pins
                for name in (
                    by_pin[key].archive_net,
                    by_pin[key].live_net,
                    by_pin[key].contact.explicit_net or None,
                )
                if name is not None
            }
            if len(names) > 1:
                incompatible.update(branch.pins)
    pins = tuple(
        replace(p, resolved_net=None, net_conflict=True) if p.terminal in incompatible else p
        for p in pins
    )
    nets = {p.terminal: p.resolved_net for p in pins}

    def resolved(part: Part) -> Part:
        if (
            not part.uid
            or not part.uid.strip()
            or any(not pin.local_id.strip() for pin in part.endpoints)
        ):
            return part
        return replace(
            part,
            endpoints=tuple(
                replace(pin, net=nets.get(Terminal(part.document, part.uid, pin.local_id), pin.net))
                for pin in part.endpoints
            ),
        )

    result = map_board(
        project=project,
        board=board,
        host_pcb=host_pcb,
        pages=pages,
        schematic=map(resolved, schematic),
        pcb=pcb,
    )
    counts = Counter(c.state for c in result.connections.checks)
    coverage = Coverage(
        result.matched_entities,
        len(result.identities) - result.matched_entities,
        result.excluded_pins,
        result.excluded_pads,
        sum(p.contact.state != ContactState.NOT_LOCATED for p in pins),
        sum(p.contact.state == ContactState.ENDPOINT for p in pins),
        tuple(p.terminal for p in pins if p.net_conflict or p.geometry_conflict),
        tuple(p.terminal for p in pins if p.resolved_net is None and not p.net_conflict),
        tuple(sorted(counts.items())),
    )
    return Assembly(result, traces, pins, coverage)
