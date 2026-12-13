"""由合成多文档归档验证执行器取证，不使用共享样本或真实编辑器。"""

from dataclasses import replace
from pathlib import Path

import pytest

from eda_agent.safe_executor.archive_inventory import inspect_inventory
from eda_agent.safe_executor.archive_moves import check_archive_moves
from eda_agent.safe_executor.binding import CopyFacts, Inventory
from eda_agent.safe_executor.geometry import FootprintBounds
from eda_agent.safe_executor.guards import Alignment
from eda_agent.safe_executor.move_digest import MoveScope, MoveStep, move_digest
from eda_agent.safe_executor.move_preflight import LiveState, Move, Placement
from eda_agent.safe_executor.recovery import Event
from eda_agent.safe_executor.step_log import Steps
from eda_agent.safe_executor.verdict import finish

from .test_controlled_moves import SAVED, SUCCESS, evidence
from .test_copy_binding import reserve
from .test_schematic_records import archive, atom, board_stream

BEFORE = Placement(101.125, -45.25, "Bottom", -90)
AFTER = replace(BEFORE, x_mil=150)
PROJECT = "source"
BOARD = "0" * 16
HOST = "10" * 8
LIVE = LiveState(BEFORE, False, False)


def read(payload: bytes, project: str = PROJECT, live: LiveState = LIVE) -> Inventory:
    return inspect_inventory(
        payload,
        max_bytes=100_000,
        project=project,
        board=BOARD,
        primary=HOST,
        version="1",
        current={"unit-a": live},
    )


def test_inventory_scope_and_archive_replay(tmp_path: Path) -> None:
    baseline = archive(board_stream())
    source = read(baseline)
    assert len(source.versions) == 7
    assert {
        "ATOM/PIN",
        "ATOM/PAD",
        "ATOM/PAD_NET",
        "ATOM/LINE",
        "ATOM/WIRE",
        "ATOM/ATTR",
        "INSTANCE",
        "UID",
        "COMPONENT",
        "DEVICE",
        "FOOTPRINT",
    } <= {item.kind for item in source.objects()}
    (member,) = source.members
    move = Move(member.uid, BEFORE, AFTER)
    plan = MoveScope(
        "internal",
        "plan",
        PROJECT,
        BOARD,
        HOST,
        source.versions,
        source.graph_digest,
        "partition",
        frozenset(),
        (MoveStep("op", "key", member.primitive, member.footprint, move),),
    )
    assert check_archive_moves(
        baseline,
        max_bytes=100_000,
        expected_sha256=source.archive_sha256,
        scope=plan,
        project=PROJECT,
        board=BOARD,
        primary=HOST,
        kind="HOST_PCB",
        version="1",
        current={member.uid: LIVE},
        planned=(move,),
        bounds={
            member.uid: FootprintBounds(BEFORE, 86.125, -60.25, 116.125, -30.25, "合成读回", True)
        },
        clearance_mil=1,
    ) == move_digest(plan)
    run, claim = reserve(tmp_path / "归档复验.db", plan)
    known = frozenset({PROJECT})
    run.begin_import(
        claim, scope=plan, source=source, known_projects=known, backup_readback=baseline
    )
    copy = read(archive(board_stream().replace(b'"ticket":1', b'"ticket":8')), "copy")
    assert copy.archive_sha256 != source.archive_sha256 and copy.graph_digest == source.graph_digest
    alignments = tuple(
        Alignment(key, replace(key, project=copy.project), True) for key in source.objects()
    )
    facts = CopyFacts(
        "diff",
        "COPY_VERIFICATION",
        source.graph_digest,
        copy.graph_digest,
        True,
        True,
        False,
        alignments,
    )
    binding = run.confirm_import(
        claim,
        scope=plan,
        source=source,
        known_projects=known,
        imported_project="copy",
        copy=copy,
        facts=facts,
    )
    assert binding.preservation == "VERIFIED_PRESERVED"
    steps = Steps(run.journal, plan, binding)
    steps.begin(claim, "move:key", before=copy, session="write")
    changed = board_stream().replace(b'"x":101.125', b'"x":150')
    moved = read(archive(changed), "copy", replace(LIVE, placement=AFTER))
    assert moved.graph_digest != source.graph_digest
    assert (
        steps.confirm(claim, "move:key", after=moved, session="write", result=SUCCESS)
        == Event.CONFIRMED
    )
    steps.begin(claim, "save", before=moved, session="write", barrier_ready=True)
    assert (
        steps.confirm(claim, "save", after=moved, session="write", result=SAVED) == Event.CONFIRMED
    )
    reopened = read(
        archive(changed.replace(b'"ticket":1', b'"ticket":12')),
        "copy",
        replace(LIVE, placement=AFTER),
    )
    actual = replace(
        evidence(steps),
        original_graph=source.graph_digest,
        before_graph=copy.graph_digest,
        after_graph=reopened.graph_digest,
    )
    assert finish(steps, claim.receipt_id, reopened=reopened, evidence=actual) == Event.COMPLETED


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'"docType":2', b'"docType":18'),
        (b'"docType":2', b'"docType":true'),
        (b'"docType":2', b'"docType":17'),
        (b'"docType":2', b'"docType":999'),
        (b'"key":"Designator","value":"X1"', b'"key":"Designator","value":"X2"'),
        (b'"key":"Pin Number","value":"1"', b'"key":"Pin Number","value":"2"'),
        (b'"attributes":{"Symbol":"d', b'"attributes":{"Symbol":"b'),
        (b'"key":"Device","value":"3', b'"key":"Device","value":"0'),
        (b'"key":"Footprint","value":"2', b'"key":"Footprint","value":"1'),
        (b'"key":"Unique ID","value":"unit-a"', b'"key":"Unique ID","value":"other"'),
        (b'"padNet":', b'"lostPadNet":'),
    ],
)
def test_identity_or_role_conflicts(old: bytes, new: bytes) -> None:
    raw = board_stream()
    assert old in raw
    with pytest.raises(ValueError):
        read(archive(raw.replace(old, new, 1)))


@pytest.mark.parametrize("role", [18, 19, 21])
def test_keep_nonphysical_symbol_records_without_extra_member(role: int) -> None:
    raw = board_stream()
    pos = raw.index(b'{"type":"DOCHEAD"', raw.index(b'"docType":"SCH_PAGE"'))
    extra_id = "9" * 16
    raw = (
        raw[:pos]
        + atom("COMPONENT", "flag", partId="-1")
        + atom("ATTR", "flag-symbol", key="Symbol", value=extra_id, parentId="flag")
        + raw[pos:]
    )
    raw += atom("DOCHEAD", "", docType="SYMBOL", uuid=extra_id, client="c" * 16, version="1")
    raw += atom("META", "META", docType=role)
    result = read(archive(raw))
    assert len(result.members) == 1 and len(result.versions) == 8
    assert any(key.local_id == "flag" for key in result.additional)


def test_preserved_ids_cannot_hide_net_change() -> None:
    from eda_agent.safe_executor.binding import bind_moves

    source = read(archive(board_stream()))
    other = read(archive(board_stream().replace(b'"padNet":"', b'"padNet":"changed-')), "copy")
    (member,) = source.members
    plan = MoveScope(
        "internal",
        "plan",
        PROJECT,
        BOARD,
        HOST,
        source.versions,
        source.graph_digest,
        "partition",
        frozenset(),
        (
            MoveStep(
                "op", "key", member.primitive, member.footprint, Move(member.uid, BEFORE, AFTER)
            ),
        ),
    )
    pairs = tuple(
        Alignment(key, replace(key, project=other.project), True) for key in source.objects()
    )
    assert {pair.copy for pair in pairs} == other.objects()
    assert source.graph_digest != other.graph_digest
    facts = CopyFacts(
        "diff",
        "COPY_VERIFICATION",
        source.graph_digest,
        other.graph_digest,
        True,
        True,
        False,
        pairs,
    )
    with pytest.raises(ValueError, match="WORKING_COPY_UNVERIFIED"):
        bind_moves(
            scope=plan,
            source=source,
            copy=other,
            facts=facts,
            known_projects=frozenset({PROJECT}),
            imported_project=other.project,
        )
