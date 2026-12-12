from dataclasses import replace

import pytest

from eda_agent.circuit_graph.contacts import ContactState, Wire, WireSegment, trace_page
from eda_agent.circuit_graph.evidence import Terminal

A = Terminal("s", "u", "1")
B = Terminal("s", "v", "1")
C = Terminal("s", "v", "2")
FIRST = Wire(
    "s", "w1", (WireSegment("l1", (0, 0), (10, 0)), WireSegment("l2", (10, 0), (10, 10))), "SUPPLY"
)
SECOND = Wire("s", "w2", (WireSegment("l3", (20, 0), (30, 0)),), "SUPPLY")


def test_same_net_keeps_disjoint_branches() -> None:
    pins = [(A, (0.0, 0.0)), (B, (10.0, 0.0)), (C, (20.0, 0.0))]
    result = trace_page("s", [FIRST, SECOND], pins)
    assert result == trace_page("s", [SECOND, FIRST], reversed(pins))
    assert [b.pins for b in result.branches] == [{A, B}, {C}]
    assert [b.line_group for b in result.branches] == ["w1", "w2"]
    assert all(c.explicit_net == "SUPPLY" for c in result.contacts)


def test_crossing_never_joins_distinct_groups() -> None:
    across = Wire("s", "across", (WireSegment("cross", (5, -5), (5, 5)),), "OTHER")
    result = trace_page("s", [FIRST, across], [(A, (5, 0)), (B, (5, 1)), (C, (10, 0))])
    first, second, third = result.contacts
    assert first.groups == ("across", "w1") and first.state == ContactState.MULTIPLE_GROUPS
    assert second.state == ContactState.SEGMENT_INTERIOR
    assert first.explicit_net is None and second.explicit_net is None
    assert third.state == ContactState.ENDPOINT
    assert [b.pins for b in result.branches] == [set(), {C}]


def test_touching_groups_preserve_even_same_name_ambiguity() -> None:
    other = replace(SECOND, segments=(WireSegment("l3", (0, 0), (0, 5)),))
    result = trace_page("s", [FIRST, other], [(A, (0, 0))])
    assert result.contacts[0].state == ContactState.MULTIPLE_GROUPS
    assert not any(b.pins for b in result.branches)


@pytest.mark.parametrize("net", [None, ""])
def test_distinguish_unlabelled_from_explicit_empty(net: str | None) -> None:
    result = trace_page(
        "s", [replace(FIRST, net=net)], [(A, (0, 0)), (B, None), (C, (-0.00001, 0))]
    )
    assert result.contacts[0].explicit_net == net
    assert [item.state for item in result.contacts] == [
        ContactState.ENDPOINT,
        ContactState.NOT_LOCATED,
        ContactState.NO_CONTACT,
    ]
    assert result.branches[0].pins == {A}


def test_disconnected_and_degenerate_groups_are_exposed() -> None:
    pieces = replace(FIRST, segments=FIRST.segments + SECOND.segments)
    dot = Wire("s", "dot", (WireSegment("point", (7, 7), (7, 7)),), None)
    empty = Wire("s", "empty", (), None)
    report = trace_page("s", [pieces, dot, empty], [(A, (0, 0)), (B, (7, 7))])
    assert report.incomplete == ("dot", "empty", "w1")
    assert all(c.state == ContactState.GROUP_INCOMPLETE for c in report.contacts)
    assert not any(b.pins for b in report.branches)


def test_diagonal_interior_is_only_evidence() -> None:
    wire = Wire("s", "x", (WireSegment("d", (0.1, 0.1), (0.5, 0.9)),), "N")
    result = trace_page("s", [wire], [(A, (0.2, 0.3)), (B, (0.2, 0.300000001)), (C, (0.5, 0.9))])
    assert [c.state for c in result.contacts] == [
        ContactState.SEGMENT_INTERIOR,
        ContactState.NO_CONTACT,
        ContactState.ENDPOINT,
    ]


def test_wrong_scope_collisions_and_nonfinite_geometry() -> None:
    for wires in (
        [FIRST, FIRST],
        [replace(FIRST, page="other")],
        [replace(FIRST, net=" ")],
        [replace(FIRST, segments=(WireSegment("w1", (0, 0), (1, 1)),))],
        [replace(FIRST, segments=(WireSegment("bad", (0, 0), (float("inf"), 0)),))],
    ):
        with pytest.raises(ValueError):
            trace_page("s", wires, [])
    with pytest.raises(ValueError):
        trace_page("s", [FIRST], [(A, (0, 0)), (A, (0, 0))])
    with pytest.raises(ValueError):
        trace_page("s", [FIRST], [(replace(A, doc="other"), (0, 0))])
    with pytest.raises(ValueError):
        trace_page("s", [FIRST], [(A, (0, float("nan")))])
