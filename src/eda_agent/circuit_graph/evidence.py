"""单工程、单快照内部索引。各类引用只在独立校验过的作用域内使用。"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal


def require_snapshot(
    archive: Mapping[str, str], live: Mapping[str, str], *, archive_project: str, live_project: str
) -> None:
    """以归档文档版本为基线，实时补充允许只读其中一部分。"""
    if not archive_project.strip() or archive_project != live_project:
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    if not archive or any(
        not doc.strip() or not version.strip() for doc, version in archive.items()
    ):
        raise ValueError("缺少归档版本")
    if any(archive.get(doc) != version for doc, version in live.items()):
        raise ValueError("DOCUMENT_VERSION_CONFLICT")


@dataclass(frozen=True, order=True)
class Terminal:
    doc: str
    uid: str
    local_id: str

    def __post_init__(self) -> None:
        if not all(v.strip() for v in (self.doc, self.uid, self.local_id)):
            raise ValueError("端点作用域不完整")


@dataclass(frozen=True)
class Branch:
    page: str
    wire: str
    line_group: str
    pins: frozenset[Terminal]


def local_branches(
    contacts: Iterable[tuple[str, str, str, Terminal]], known_pins: frozenset[Terminal]
) -> tuple[Branch, ...]:
    """合并同一页同一导线分组的接触点，绝不按全局网名合并支路。"""
    groups: dict[tuple[str, str, str], set[Terminal]] = defaultdict(set)
    for page, wire, group, pin in contacts:
        if not wire.strip() or not group.strip() or pin.doc != page or pin not in known_pins:
            raise ValueError("局部分支引用不完整或跨页")
        groups[page, wire, group].add(pin)
    return tuple(Branch(*key, frozenset(groups[key])) for key in sorted(groups))


@dataclass(frozen=True)
class EndpointCheck:
    pad: Terminal
    candidates: tuple[Terminal, ...]
    schematic_net: str | None
    pcb_net: str | None
    state: Literal["无映射", "多解", "缺证", "冲突", "均空", "同网"]


@dataclass(frozen=True)
class Connectivity:
    checks: tuple[EndpointCheck, ...]
    unmatched_pins: tuple[Terminal, ...]


def _index(rows: Iterable[tuple[Terminal, str | None]]) -> dict[Terminal, str | None]:
    result: dict[Terminal, str | None] = {}
    for key, net in rows:
        if key in result:
            raise ValueError("端点键冲突，须保留原始记录并消歧")
        if net and not net.strip():
            raise ValueError("空白网名不能推断为空网")
        result[key] = net
    return result


def compare_connections(
    schematic: Iterable[tuple[Terminal, str | None]],
    pcb: Iterable[tuple[Terminal, str | None]],
    links: Iterable[tuple[Terminal, Terminal]],
) -> Connectivity:
    """只比较显式提供的引脚到焊盘映射。空字符串表示已知空网，None 表示缺证。"""
    pins, pads = _index(schematic), _index(pcb)
    by_pad: dict[Terminal, set[Terminal]] = defaultdict(set)
    for pin, pad in links:
        if pin not in pins or pad not in pads or pin.uid != pad.uid:
            raise ValueError("映射端点缺失或物理身份不符")
        by_pad[pad].add(pin)
    matched: set[Terminal] = set()
    checks: list[EndpointCheck] = []
    for pad in sorted(pads):
        candidates = tuple(sorted(by_pad[pad]))
        right = pads[pad]
        if len(candidates) != 1:
            checks.append(
                EndpointCheck(pad, candidates, None, right, "多解" if candidates else "无映射")
            )
            continue
        pin = candidates[0]
        matched.add(pin)
        left = pins[pin]
        if left is None or right is None:
            state: Literal["缺证", "冲突", "均空", "同网"] = "缺证"
        elif left != right:
            state = "冲突"
        else:
            state = "同网" if left else "均空"
        checks.append(EndpointCheck(pad, candidates, left, right, state))
    return Connectivity(tuple(checks), tuple(sorted(pins.keys() - matched)))
