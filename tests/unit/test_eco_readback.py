"""独立检查 ECO 前后两份合成记录，不向执行器提交实际修改。"""

from collections.abc import Callable
from dataclasses import replace

import pytest

from eda_agent.eda_adapter.schematic import inspect_schematic
from eda_agent.safe_executor.eco_readback import (
    EcoExpectation,
    EcoFacts,
    ExpectedValue,
    eco_blockers,
    eco_expectations,
)
from eda_agent.safe_executor.readback import Observation

from .test_controlled_moves import FACTS, ONLINE
from .test_extraction import LIMIT, PAGE, pair_selection, pair_stream
from .test_schematic_records import archive, attribute, board_stream


def with_value(raw: bytes, value: str) -> bytes:
    index = raw.index(b'{"type":"DOCHEAD"', raw.index(b'"docType":"SCH_PAGE"'))
    return raw[:index] + attribute("ab" * 8, "2" * 16, "Value", value) + raw[index:]


ORIGINAL = with_value(b"".join(pair_stream().splitlines(keepends=True)[:-1]), "10k")
FINAL = with_value(board_stream(), "12k")
START = archive(ORIGINAL)
GEOMETRY = {
    uid: replace(g, scope=replace(g.scope, project="copy"))
    for uid, g in pair_selection(START)[1].items()
}
BASE = inspect_schematic(START, max_bytes=LIMIT)
WIRE = (PAGE, "14" * 8)
PLAN = EcoExpectation(
    "copy",
    "0" * 16,
    "10" * 8,
    BASE.design_digest,
    tuple((doc.uuid, doc.version or "") for doc in BASE.documents),
    frozenset({"unit-b"}),
    (ExpectedValue("unit-a", "10k", "12k"),),
    frozenset(),
    frozenset(),
    frozenset({WIRE}),
    frozenset(),
    frozenset({"known"}),
)


def evidence(payload: bytes, plan: EcoExpectation = PLAN) -> EcoFacts:
    keys = eco_expectations(START, plan, max_bytes=LIMIT, geometry=GEOMETRY)
    after = inspect_schematic(payload, max_bytes=LIMIT)
    return EcoFacts(
        "copy",
        "report",
        BASE.design_digest,
        after.design_digest,
        FACTS,
        ONLINE,
        tuple(Observation(k, True, True) for k in keys),
        frozenset(),
        frozenset({"known"}),
        frozenset(),
        True,
        frozenset(),
    )


def check(raw: bytes, plan: EcoExpectation = PLAN) -> frozenset[str]:
    data = archive(raw)
    return eco_blockers(
        START, data, geometry=GEOMETRY, max_bytes=LIMIT, plan=plan, facts=evidence(data, plan)
    )


def test_removed_parts_and_parameter_change() -> None:
    assert not check(FINAL)
    assert len(eco_expectations(START, PLAN, max_bytes=LIMIT, geometry=GEOMETRY)) == 5
    assert not check(FINAL.replace(b'"ticket":1', b'"ticket":17'))


def test_protected_member_and_unapproved_fix() -> None:
    plan = replace(PLAN, edits=(), untouched=frozenset({"unit-a"}), protected=frozenset({"unit-a"}))
    assert not check(with_value(board_stream(), "10k"), plan)
    assert "非目标对象、封装或网络漂移" in check(FINAL, plan)
    with pytest.raises(ValueError, match="保护"):
        check(FINAL, replace(PLAN, protected=plan.protected))


def test_value_only_leaves_all_networks_and_other_members_untouched() -> None:
    plan = replace(
        PLAN,
        removed=frozenset(),
        cleared_wires=frozenset(),
        untouched=frozenset({"unit-b"}),
        protected=frozenset({"unit-b"}),
    )
    changed = ORIGINAL.replace(b'"value":"10k"', b'"value":"12k"')
    assert not check(changed, plan)
    assert "计划外删除对象" in check(FINAL, plan)
    with pytest.raises(ValueError, match="改值"):
        check(changed, replace(plan, cleared_wires=PLAN.cleared_wires))


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b'"value":"12k"', b'"value":"13k"', "参数读回"),
        (b'"value":"12k"', b'"value":"12k","hidden":true', "参数读回"),
        (b'"padNet":"', b'"padNet":"OTHER-', "网络漂移"),
        (b'"x":101.125', b'"x":101.2', "漂移"),
        (b'"angle":-90', b'"angle":90', "漂移"),
        (b'"num":"1"', b'"num":"3"', "未核实"),
        (b'"value":"X1"', b'"value":"X2"', "漂移"),
    ],
)
def test_parameter_and_protection_mismatches(old: bytes, new: bytes, reason: str) -> None:
    raw = FINAL.replace(old, new, 1)
    assert raw != FINAL
    assert any(reason in e for e in check(raw))


def test_partial_removal_or_dead_wire_cannot_pass() -> None:
    changed = ORIGINAL.replace(b'"value":"10k"', b'"value":"12k"')
    assert "批准删除范围仍有残留" in check(changed)
    split = b'{"type":"DOCHEAD","ticket":1}||{"docType":"PCB"'
    schematic_only = FINAL[: FINAL.index(split)] + ORIGINAL[ORIGINAL.index(split) :]
    assert "重开后同步或身份未核实" in check(schematic_only)
    assert "批准删除范围仍有残留" in check(schematic_only)
    labels = b"".join(row for row in changed.splitlines(keepends=True) if WIRE[1].encode() in row)
    pos = FINAL.index(b'{"type":"DOCHEAD"', FINAL.index(b'"docType":"SCH_PAGE"'))
    assert "批准删除范围仍有残留" in check(FINAL[:pos] + labels + FINAL[pos:])


@pytest.mark.parametrize(
    "change",
    [
        lambda f: replace(f, project="source"),
        lambda f: replace(f, diff_id=""),
        lambda f: replace(f, left_design="stale"),
        lambda f: replace(f, right_design="another"),
        lambda f: replace(f, observations=f.observations[:-1]),
        lambda f: replace(f, observations=f.observations * 2),
        lambda f: replace(f, dangling=frozenset({("unit-a", "1")})),
        lambda f: replace(f, preexisting=frozenset()),
        lambda f: replace(f, resolved_without_approval=frozenset({"known"})),
        lambda f: replace(f, status=replace(FACTS, purpose="CROSS_VERSION")),
        lambda f: replace(f, status=replace(FACTS, mapping_complete=False)),
        lambda f: replace(f, status=replace(FACTS, new_violations=True)),
        lambda f: replace(f, online=replace(ONLINE, exported_in_new_session=False)),
        lambda f: replace(f, synchronized=False),
        lambda f: replace(f, residual_objects=frozenset({WIRE})),
    ],
)
def test_missing_or_contradictory_reports(change: Callable[[EcoFacts], EcoFacts]) -> None:
    payload = archive(FINAL)
    assert eco_blockers(
        START,
        payload,
        geometry=GEOMETRY,
        max_bytes=LIMIT,
        plan=PLAN,
        facts=change(evidence(payload)),
    )


@pytest.mark.parametrize(
    "plan",
    [
        replace(PLAN, versions=PLAN.versions[:-1]),
        replace(PLAN, baseline_design="stale"),
        replace(PLAN, edits=PLAN.edits * 2),
        replace(PLAN, edits=(ExpectedValue("unit-a", "5k", "12k"),)),
        replace(PLAN, cleared_wires=frozenset({("foreign", WIRE[1])})),
        replace(PLAN, removed=frozenset({"unit-a", "unit-b"})),
    ],
)
def test_untrusted_scope(plan: EcoExpectation) -> None:
    with pytest.raises(ValueError):
        eco_expectations(START, plan, max_bytes=LIMIT, geometry=GEOMETRY)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (b'"startX":8', b'"startX":5', "触及保留"),
        (b'"startX":8', b'"startX":4', "中部"),
        (b'"endX":10', b'"endX":11', "中部"),
        (b'"endX":10', b'"endX":9', "无可核实连接"),
        (b'"value":"OTHER"', b'"value":"BAD"', "焊盘网络不符"),
    ],
)
def test_wire_must_belong_to_removed_member(old: bytes, new: bytes, message: str) -> None:
    before = archive(ORIGINAL.replace(old, new))
    plan = replace(PLAN, baseline_design=inspect_schematic(before, max_bytes=LIMIT).design_digest)
    with pytest.raises(ValueError, match=message):
        eco_expectations(before, plan, max_bytes=LIMIT, geometry=GEOMETRY)


def test_incomplete_or_foreign_geometry_and_unplanned_additions() -> None:
    with pytest.raises(ValueError, match="缺少引脚读回"):
        eco_expectations(START, PLAN, max_bytes=LIMIT, geometry={"unit-b": GEOMETRY["unit-b"]})
    with pytest.raises(ValueError, match="身份或版本"):
        eco_expectations(START, PLAN, max_bytes=LIMIT, geometry=pair_selection(START)[1])
    assert "计划外新增对象" in check(FINAL + pair_stream().splitlines(keepends=True)[-1])
