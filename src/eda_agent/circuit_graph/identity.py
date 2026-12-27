"""单快照内连接原理图实例和 PCB 封装。只处理已选板卡的内部数据，不接触工程文件。"""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from .evidence import Connectivity, Terminal, compare_connections


@dataclass(frozen=True, slots=True)
class Endpoint:
    local_id: str
    number: str | None
    net: str | None


@dataclass(frozen=True, slots=True)
class Part:
    project: str
    board: str
    document: str
    primitive: str
    uid: str | None
    designator: str | None
    device: str | None
    footprint: str | None
    endpoints: tuple[Endpoint, ...]
    library_unverified: bool = False


class Issue(StrEnum):
    UID_MISSING = "UID_MISSING"
    INSTANCE_MISSING = "INSTANCE_MISSING"
    FOOTPRINT_MISSING = "FOOTPRINT_MISSING"
    MULTIPART_UNVERIFIED = "MULTIPART_UNVERIFIED"
    PCB_UID_COLLISION = "PCB_UID_COLLISION"
    LIBRARY_UNVERIFIED = "LIBRARY_UNVERIFIED"
    REFERENCE_MISSING = "REFERENCE_MISSING"
    REFERENCE_CONFLICT = "REFERENCE_CONFLICT"
    ENDPOINT_INCOMPLETE = "ENDPOINT_INCOMPLETE"
    PIN_NUMBER_AMBIGUOUS = "PIN_NUMBER_AMBIGUOUS"
    NUMBER_SET_MISMATCH = "NUMBER_SET_MISMATCH"


@dataclass(frozen=True, slots=True)
class Identity:
    uid: str | None
    schematic: tuple[Part, ...]
    pcb: tuple[Part, ...]
    issues: tuple[Issue, ...]

    @property
    def matched(self) -> bool:
        return not self.issues


@dataclass(frozen=True, slots=True)
class BoardEvidence:
    identities: tuple[Identity, ...]
    # 电气比对仅覆盖身份已消歧的实体，未纳入的端点数量必须另报。
    connections: Connectivity
    excluded_pins: int
    excluded_pads: int

    @property
    def matched_entities(self) -> int:
        return sum(item.matched for item in self.identities)


def _present(text: str | None) -> bool:
    return isinstance(text, str) and bool(text.strip())


def _inspect(uid: str, sch: tuple[Part, ...], pcb: tuple[Part, ...]) -> Identity:
    issues = []
    if not sch:
        issues.append(Issue.INSTANCE_MISSING)
    elif len(sch) > 1:
        issues.append(Issue.MULTIPART_UNVERIFIED)
    if not pcb:
        issues.append(Issue.FOOTPRINT_MISSING)
    elif len(pcb) > 1:
        issues.append(Issue.PCB_UID_COLLISION)
    if issues:
        return Identity(uid, sch, pcb, tuple(issues))
    left, right = sch[0], pcb[0]
    if left.library_unverified or right.library_unverified:
        issues.append(Issue.LIBRARY_UNVERIFIED)
    refs = (
        (left.device, right.device),
        (left.footprint, right.footprint),
        (left.designator, right.designator),
    )
    if any(not _present(a) or not _present(b) for a, b in refs):
        issues.append(Issue.REFERENCE_MISSING)
    if any(a != b and _present(a) and _present(b) for a, b in refs):
        issues.append(Issue.REFERENCE_CONFLICT)
    pins, pads = left.endpoints, right.endpoints
    if any(
        not group
        or len({e.local_id for e in group}) != len(group)
        or any(not _present(e.local_id) or not _present(e.number) for e in group)
        for group in (pins, pads)
    ):
        issues.append(Issue.ENDPOINT_INCOMPLETE)
    pin_numbers = Counter(pin.number for pin in pins)
    if any(count > 1 for count in pin_numbers.values()):
        issues.append(Issue.PIN_NUMBER_AMBIGUOUS)
    if set(pin_numbers) != {pad.number for pad in pads}:
        issues.append(Issue.NUMBER_SET_MISMATCH)
    return Identity(uid, sch, pcb, tuple(issues))


def map_board(
    *,
    project: str,
    board: str,
    pages: frozenset[str],
    host_pcb: str,
    schematic: Iterable[Part],
    pcb: Iterable[Part],
) -> BoardEvidence:
    """只用物理 UID 生成候选，双端引用和端点编号复核。逐对象保留缺证和多解。"""
    if (
        not pages
        or host_pcb in pages
        or not all(_present(k) for k in (project, board, host_pcb, *pages))
    ):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    by_sch: dict[str, list[Part]] = defaultdict(list)
    by_pcb: dict[str, list[Part]] = defaultdict(list)
    missing: list[Identity] = []
    seen: set[tuple[str, str]] = set()
    for rows, documents, index in (
        (schematic, pages, by_sch),
        (pcb, frozenset({host_pcb}), by_pcb),
    ):
        for part in rows:
            if (
                part.project != project
                or part.board != board
                or part.document not in documents
                or not _present(part.primitive)
            ):
                raise ValueError("PROJECT_IDENTITY_MISMATCH")
            key = (part.document, part.primitive)
            if key in seen:
                raise ValueError("同一文档图元身份重复")
            seen.add(key)
            if part.uid is None or not part.uid.strip():
                missing.append(
                    Identity(
                        None,
                        (part,) if index is by_sch else (),
                        (part,) if index is by_pcb else (),
                        (Issue.UID_MISSING,),
                    )
                )
            else:
                index[part.uid].append(part)
    if not seen:
        raise ValueError("缺少实体证据")

    def ordered(items: list[Part]) -> tuple[Part, ...]:
        return tuple(sorted(items, key=lambda p: (p.document, p.primitive)))

    identities = [
        _inspect(uid, ordered(by_sch[uid]), ordered(by_pcb[uid]))
        for uid in sorted(by_sch.keys() | by_pcb.keys())
    ]
    identities.extend(
        sorted(
            missing,
            key=lambda item: (
                (item.schematic or item.pcb)[0].document,
                (item.schematic or item.pcb)[0].primitive,
            ),
        )
    )
    pins: list[tuple[Terminal, str | None]] = []
    pads: list[tuple[Terminal, str | None]] = []
    links: list[tuple[Terminal, Terminal]] = []
    excluded_pins = excluded_pads = 0
    for match in identities:
        if not match.matched or match.uid is None:
            excluded_pins += sum(len(p.endpoints) for p in match.schematic)
            excluded_pads += sum(len(p.endpoints) for p in match.pcb)
            continue
        left, right = match.schematic[0], match.pcb[0]
        by_number = {}
        for pin in left.endpoints:
            source = Terminal(left.document, match.uid, pin.local_id)
            by_number[pin.number] = source
            pins.append((source, pin.net))
        for pad in right.endpoints:
            dest = Terminal(right.document, match.uid, pad.local_id)
            links.append((by_number[pad.number], dest))
            pads.append((dest, pad.net))
    return BoardEvidence(
        tuple(identities), compare_connections(pins, pads, links), excluded_pins, excluded_pads
    )
