"""原理图页内的局部导线接触证据。坐标须已换算到相同图页坐标系的 mil。"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from math import isfinite

from .evidence import Branch, Terminal

Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class WireSegment:
    local_id: str
    start: Point
    end: Point


@dataclass(frozen=True, slots=True)
class Wire:
    page: str
    group: str
    segments: tuple[WireSegment, ...]
    net: str | None


class ContactState(StrEnum):
    ENDPOINT = "ENDPOINT"
    NOT_LOCATED = "NOT_LOCATED"
    NO_CONTACT = "NO_CONTACT"
    SEGMENT_INTERIOR = "SEGMENT_INTERIOR"
    MULTIPLE_GROUPS = "MULTIPLE_GROUPS"
    GROUP_INCOMPLETE = "GROUP_INCOMPLETE"


@dataclass(frozen=True, slots=True)
class Contact:
    terminal: Terminal
    state: ContactState
    groups: tuple[str, ...]
    explicit_net: str | None = None


@dataclass(frozen=True, slots=True)
class PageContacts:
    branches: tuple[Branch, ...]
    contacts: tuple[Contact, ...]
    incomplete: tuple[str, ...]


def _valid(point: Point) -> bool:
    return len(point) == 2 and all(
        type(value) in (float, int) and isfinite(value) for value in point
    )


def _inside(point: Point, segment: WireSegment) -> bool:
    # 仅找出恰好共线的候选，禁止用 PCB 写后容差吸附原理图端点。
    x, y = point
    x1, y1 = segment.start
    x2, y2 = segment.end
    if not (min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)):
        return False
    if point == segment.start or point == segment.end:
        return False
    if x1 == x2 or y1 == y2:
        return True
    px, py, ax, ay, bx, by = (Fraction(str(v)) for v in (x, y, x1, y1, x2, y2))
    return (px - ax) * (by - ay) == (py - ay) * (bx - ax)


def _connected(adjacent: dict[Point, set[Point]]) -> bool:
    if not adjacent:
        return False
    stack = [next(iter(adjacent))]
    seen = set()
    while stack:
        vertex = stack.pop()
        if vertex not in seen:
            seen.add(vertex)
            stack.extend(adjacent[vertex] - seen)
    return len(seen) == len(adjacent)


def trace_page(
    page: str, wires: Iterable[Wire], positions: Iterable[tuple[Terminal, Point | None]]
) -> PageContacts:
    """只消费 WIRE 和已定位引脚。BUS 不在此处按普通线处理。保留无触点和不可判定组。"""
    if not page.strip():
        raise ValueError("缺少图页")
    groups: dict[str, Wire] = {}
    endpoints: dict[Point, set[str]] = defaultdict(set)
    incomplete: set[str] = set()
    primitives: set[str] = set()
    for wire in wires:
        if wire.page != page or not wire.group.strip() or wire.group in primitives:
            raise ValueError("导线作用域错误或重复")
        if wire.net and not wire.net.strip():
            raise ValueError("网名不能只含空白")
        primitives.add(wire.group)
        groups[wire.group] = wire
        adjacent: dict[Point, set[Point]] = defaultdict(set)
        for seg in wire.segments:
            if not seg.local_id.strip() or seg.local_id in primitives:
                raise ValueError("线段身份缺失或重复")
            primitives.add(seg.local_id)
            if not _valid(seg.start) or not _valid(seg.end):
                raise ValueError("线段坐标无效")
            if seg.start == seg.end:
                incomplete.add(wire.group)
            adjacent[seg.start].add(seg.end)
            adjacent[seg.end].add(seg.start)
            endpoints[seg.start].add(wire.group)
            endpoints[seg.end].add(wire.group)
        if not _connected(adjacent):
            incomplete.add(wire.group)
    membership: dict[str, set[Terminal]] = defaultdict(set)
    contacts: dict[Terminal, Contact] = {}
    for pin, point in positions:
        if pin.doc != page or pin in contacts:
            raise ValueError("引脚跨页或重复")
        if point is None:
            contacts[pin] = Contact(pin, ContactState.NOT_LOCATED, ())
            continue
        if not _valid(point):
            raise ValueError("引脚坐标无效")
        hits = endpoints.get(point, set())
        candidates = hits | {
            group
            for group, wire in groups.items()
            if group not in hits and any(_inside(point, s) for s in wire.segments)
        }
        if not candidates:
            state = ContactState.NO_CONTACT
        elif len(candidates) > 1:
            state = ContactState.MULTIPLE_GROUPS
        elif candidates & incomplete:
            state = ContactState.GROUP_INCOMPLETE
        elif not hits:
            state = ContactState.SEGMENT_INTERIOR
        else:
            state = ContactState.ENDPOINT
            membership[next(iter(hits))].add(pin)
        net = groups[next(iter(hits))].net if state == ContactState.ENDPOINT else None
        contacts[pin] = Contact(pin, state, tuple(sorted(candidates)), net)
    return PageContacts(
        tuple(Branch(page, key, key, frozenset(membership[key])) for key in sorted(groups)),
        tuple(contacts[pin] for pin in sorted(contacts)),
        tuple(sorted(incomplete)),
    )
