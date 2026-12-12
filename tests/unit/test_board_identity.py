"""实体身份与电气一致性的独立验收，全部数据合成。"""

from collections import Counter
from dataclasses import replace

import pytest

from eda_agent.circuit_graph.identity import BoardEvidence, Endpoint, Issue, Part, map_board

PIN = Endpoint("pin", "01", "SIG")
PAD = Endpoint("pad", "01", "SIG")
SCH = Part("project", "board", "page", "item", "uid", "U1", "dev", "fp", (PIN,))
PCB = replace(SCH, document="pcb", endpoints=(PAD,))


def compare(sch: tuple[Part, ...] = (SCH,), pcb: tuple[Part, ...] = (PCB,)) -> BoardEvidence:
    return map_board(
        project="project",
        board="board",
        pages=frozenset({"page", "other"}),
        host_pcb="pcb",
        schematic=sch,
        pcb=pcb,
    )


def test_multiple_physical_pads_with_distinct_network_evidence() -> None:
    right = replace(PCB, endpoints=(PAD, replace(PAD, local_id="second", net="sig")))
    result = compare(pcb=(right,))
    assert result.matched_entities == 1
    assert [item.state for item in result.connections.checks] == ["同网", "冲突"]
    assert result.excluded_pads == result.excluded_pins == 0


def test_coordinates_or_designators_never_substitute_for_identity() -> None:
    result = compare(pcb=(replace(PCB, uid="different"),))
    assert result.matched_entities == 0
    assert not result.connections.checks
    assert result.excluded_pins == result.excluded_pads == 1
    assert {item.issues for item in result.identities} == {
        (Issue.INSTANCE_MISSING,),
        (Issue.FOOTPRINT_MISSING,),
    }


def test_missing_uid_never_groups_unrelated_objects() -> None:
    result = compare(
        (replace(SCH, uid=None), replace(SCH, uid=None, document="other")),
        (replace(PCB, uid=None),),
    )
    assert len(result.identities) == 3
    assert all(item.issues == (Issue.UID_MISSING,) for item in result.identities)
    assert (result.excluded_pins, result.excluded_pads) == (2, 1)


def test_multipart_cross_page_and_same_page_duplicate_uid() -> None:
    other = replace(SCH, document="other")
    duplicate = replace(PCB, primitive="other")
    result = compare((SCH, other), (duplicate, PCB))
    assert result == compare((other, SCH), (PCB, duplicate))
    (one,) = result.identities
    assert one.issues == (Issue.MULTIPART_UNVERIFIED, Issue.PCB_UID_COLLISION)
    assert len(one.schematic) == len(one.pcb) == 2
    assert not result.connections.checks


@pytest.mark.parametrize(
    "part",
    [
        replace(PCB, project="copy"),
        replace(PCB, document="definition"),
        replace(PCB, board="board-2"),
        replace(PCB, primitive=""),
    ],
)
def test_wrong_scope(part: Part) -> None:
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        compare(pcb=(part,))


@pytest.mark.parametrize(
    ("part", "reason"),
    [
        (replace(PCB, device=None), Issue.REFERENCE_MISSING),
        (replace(PCB, designator="X1"), Issue.REFERENCE_CONFLICT),
        (replace(PCB, device="other"), Issue.REFERENCE_CONFLICT),
        (replace(PCB, footprint="other"), Issue.REFERENCE_CONFLICT),
        (replace(PCB, endpoints=(replace(PAD, number="1"),)), Issue.NUMBER_SET_MISMATCH),
        (replace(PCB, endpoints=(PAD, PAD)), Issue.ENDPOINT_INCOMPLETE),
        (replace(PCB, endpoints=(replace(PAD, local_id=""),)), Issue.ENDPOINT_INCOMPLETE),
        (replace(PCB, endpoints=()), Issue.ENDPOINT_INCOMPLETE),
    ],
)
def test_no_guessing_from_partial_match(part: Part, reason: Issue) -> None:
    result = compare(pcb=(part,))
    assert not result.connections.checks
    assert reason in result.identities[0].issues


def test_pin_number_not_unique() -> None:
    result = compare((replace(SCH, endpoints=(PIN, replace(PIN, local_id="different"))),))
    assert result.identities[0].issues == (Issue.PIN_NUMBER_AMBIGUOUS,)
    assert not result.connections.checks


def test_empty_or_repeated_primitive_rejected() -> None:
    with pytest.raises(ValueError):
        compare((), ())
    with pytest.raises(ValueError):
        compare((SCH, replace(SCH, uid="other")))


def test_synthetic_coverage_with_distinct_identities_and_shuffled_board() -> None:
    # 只复现计数口径，不使用真实器件或线路。41 个四脚件与 41 个三脚件合计 287。
    left, right = [], []
    index = 0
    for i in range(82):
        pins, pads = [], []
        for pos in range(3 + i % 2):
            net = "" if 277 <= index < 285 else f"n{index}"
            pins.append(Endpoint(f"pin{pos}", str(pos), net))
            pads.append(Endpoint(f"pad{pos}", str(pos), net if index < 285 else "changed"))
            index += 1
        common = replace(SCH, uid=f"u{i}", primitive=f"part{i}", designator=f"X{i}")
        left.append(replace(common, document="page" if i % 2 else "other", endpoints=tuple(pins)))
        right.append(
            replace(common, document="pcb", primitive=f"pcb{i}", endpoints=tuple(reversed(pads)))
        )
    facts = compare(tuple(left), tuple(reversed(right)))
    assert facts.matched_entities == 82
    assert facts.excluded_pads == facts.excluded_pins == 0
    assert Counter(item.state for item in facts.connections.checks) == {
        "同网": 277,
        "均空": 8,
        "冲突": 2,
    }
