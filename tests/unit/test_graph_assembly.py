"""板卡离线构图与证据覆盖回归。"""

from dataclasses import replace

import pytest

from eda_agent.circuit_graph.assembly import Assembly, PinRead, assemble
from eda_agent.circuit_graph.contacts import ContactState, Wire, WireSegment
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.circuit_graph.identity import Endpoint, Part

SCH = Part("proj", "board", "page", "part", "uid", "U1", "dev", "fp", (Endpoint("pin", "1", None),))
PCB = replace(SCH, document="host", primitive="pcb-part", endpoints=(Endpoint("pad", "1", "N"),))
KEY = Terminal("page", "uid", "pin")
READ = PinRead(KEY, (0, 0), None)
WIRE = Wire("page", "wire", (WireSegment("line", (0, 0), (100, 0)),), "N")
VERSIONS = {"page": "1", "host": "2", "other": "3"}


def build(
    *,
    sch: tuple[Part, ...] = (SCH,),
    pcb: tuple[Part, ...] = (PCB,),
    reads: tuple[PinRead, ...] = (READ,),
    wires: tuple[Wire, ...] = (WIRE,),
    live: str = "proj",
    versions: dict[str, str] | None = None,
    baseline: dict[str, str] | None = None,
) -> Assembly:
    return assemble(
        project="proj",
        board="board",
        host_pcb="host",
        pages=frozenset({"page", "other"}),
        archive_versions=VERSIONS if baseline is None else baseline,
        schematic=sch,
        pcb=pcb,
        wires=wires,
        live_project=live,
        live_versions={"page": "1"} if versions is None else versions,
        reads=reads,
    )


def test_archive_without_live_does_not_guess_contacts() -> None:
    result = build(reads=(), versions={})
    assert result.coverage.located_pins == 0 and result.coverage.missing_networks == (KEY,)
    assert result.coverage.electrical_counts == (("缺证", 1),)
    assert result.pins[0].contact.state == ContactState.NOT_LOCATED
    assert not result.pages[1][1].branches[0].pins


def test_wire_contact_and_two_independent_pads() -> None:
    board = replace(PCB, endpoints=(*PCB.endpoints, Endpoint("pad2", "1", "M")))
    result = build(pcb=(board,))
    assert result.coverage.entities_matched == 1 and result.coverage.endpoint_contacts == 1
    assert result.pins[0].resolved_net == "N" and result.pins[0].archive_net is None
    assert result.coverage.electrical_counts == (("冲突", 1), ("同网", 1))
    assert not result.coverage.conflicts


@pytest.mark.parametrize("name", ["", "M"])
def test_live_conflict_never_overrides_archive(name: str) -> None:
    sch = replace(SCH, endpoints=(Endpoint("pin", "1", "N"),))
    result = build(sch=(sch,), reads=(replace(READ, net=name),))
    (pin,) = result.pins
    assert (pin.archive_net, pin.live_net, pin.contact.explicit_net) == ("N", name, "N")
    assert pin.resolved_net is None and result.coverage.conflicts == (KEY,)
    assert not result.coverage.missing_networks
    assert result.coverage.electrical_counts == (("缺证", 1),)


def test_empty_and_unnamed_are_distinct() -> None:
    wires = (replace(WIRE, net=""),)
    pcb = (replace(PCB, endpoints=(Endpoint("pad", "1", ""),)),)
    assert build(wires=wires, pcb=pcb).coverage.missing_networks == (KEY,)
    known = build(wires=wires, pcb=pcb, reads=(replace(READ, net=""),))
    assert known.coverage.electrical_counts == (("均空", 1),)


def test_geometry_conflict_and_local_ambiguity() -> None:
    result = build(reads=(PinRead(KEY, None, "N", True),))
    assert result.coverage.conflicts == (KEY,) and not result.coverage.located_pins
    assert result.pins[0].contact.explicit_net is None
    ambiguous = build(
        wires=(WIRE, Wire("page", "second", (WireSegment("a", (0, 0), (0, 100)),), "N"))
    )
    assert ambiguous.pins[0].contact.state == ContactState.MULTIPLE_GROUPS
    assert ambiguous.coverage.missing_networks == (KEY,)


def test_cross_page_same_name_and_local_ids() -> None:
    other_sch = replace(SCH, uid="other", document="other")
    other_pcb = replace(PCB, uid="other", primitive="second")
    other_read = replace(READ, terminal=Terminal("other", "other", "pin"))
    result = build(
        sch=(other_sch, SCH),
        pcb=(other_pcb, PCB),
        wires=(WIRE, replace(WIRE, page="other")),
        reads=(READ, other_read),
        versions=VERSIONS,
    )
    assert result.coverage.entities_matched == 2 and result.coverage.endpoint_contacts == 2
    assert [page.branches[0].pins for _, page in result.pages] == [{other_read.terminal}, {KEY}]


def test_unresolved_entity_counted_separately() -> None:
    duplicate = replace(SCH, document="other")
    result = build(sch=(SCH, duplicate), reads=())
    assert result.coverage.identities_unresolved == 1 and not result.coverage.entities_matched
    assert (result.coverage.pins_excluded, result.coverage.pads_excluded) == (2, 1)
    assert not result.pins
    with pytest.raises(ValueError, match="消歧"):
        build(sch=(SCH, duplicate))


@pytest.mark.parametrize(
    "reads",
    [
        (READ, READ),
        (replace(READ, geometry_conflict=True),),
        (replace(READ, terminal=Terminal("page", "bad", "pin")),),
        (replace(READ, net=" "),),
    ],
)
def test_invalid_readbacks(reads: tuple[PinRead, ...]) -> None:
    with pytest.raises(ValueError):
        build(reads=reads)


def test_scope_and_version_rejection() -> None:
    with pytest.raises(ValueError, match="IDENTITY"):
        build(live="copy")
    with pytest.raises(ValueError, match="VERSION"):
        build(versions={"page": "2"})
    with pytest.raises(ValueError, match="版本"):
        build(versions={})
    with pytest.raises(ValueError, match="版本"):
        build(baseline={"page": "1", "host": "2"})
    with pytest.raises(ValueError, match="导线"):
        build(wires=(replace(WIRE, page="unknown"),))


def test_unlabelled_branch_with_contradictory_endpoints() -> None:
    sch = replace(SCH, primitive="another", uid="second")
    pcb = replace(PCB, primitive="another", uid="second", endpoints=(Endpoint("pad", "1", "M"),))
    second = PinRead(Terminal("page", "second", "pin"), (100, 0), "M")
    observed = build(
        sch=(SCH, sch),
        pcb=(PCB, pcb),
        wires=(replace(WIRE, net=None),),
        reads=(replace(READ, net="N"), second),
    )
    assert set(observed.coverage.conflicts) == {KEY, second.terminal}
    assert observed.coverage.electrical_counts == (("缺证", 2),)
    assert {p.live_net for p in observed.pins} == {"M", "N"}
