"""四路裁成两路，并修改保留通道的参数。图、分区和建议均为本文件的合成输入。"""

from dataclasses import replace

import pytest

from eda_agent.eco_engine.impact import Ownership
from eda_agent.eco_engine.review import (
    Circuit,
    Hint,
    Request,
    Review,
    ValueChange,
    intent_digest,
    review_changes,
)

NAMES = ("甲", "乙", "丙", "丁")
PARTITION = Ownership(
    "graph",
    "partition",
    {name: ("单元" + name,) for name in NAMES},
    ("共用",),
    (),
    ("未归属",),
    False,
)
NETS = {
    "跨页": (("单元甲", "页一.1"), ("单元丙", "页二.1")),
    "内部": (("单元丙", "页二.2"), ("单元丁", "页二.1")),
    "共用网络": (("共用", "页一.1"), ("单元丁", "页二.2"), ("单元乙", "页一.1")),
    "保留网络": (("单元甲", "页一.2"), ("未归属", "页三.1")),
    "原有单端": (("共用", "页一.2"),),
}
PINS = {pin: net for net, ends in NETS.items() for pin in ends}
PINS["单元乙", "页一.2"] = ""
CIRCUIT = Circuit(
    "project", "graph", "partition", frozenset(uid for uid, _ in PINS), PINS, NETS, True
)
CHANGE = ValueChange("单元甲", "10k", "12k")
REQUEST = Request("裁掉丙丁两路，将甲的值改为12k", ("丙", "丁"), (CHANGE,))
PAYLOAD = {
    "remove_modules": ["丙", "丁"],
    "values": [{"uid": "单元甲", "before": "10k", "after": "12k"}],
}
HINT = Hint("hint", "ECO_INTENT", intent_digest(CIRCUIT, REQUEST.intent), True, PAYLOAD)


def review(
    request: Request = REQUEST,
    *,
    circuit: Circuit = CIRCUIT,
    partition: Ownership = PARTITION,
    hints: tuple[Hint, ...] = (),
    values: tuple[str, ...] = ("10k",),
) -> Review:
    return review_changes(
        circuit=circuit,
        ownership=partition,
        request=request,
        observed_values={"单元甲": values},
        hints=hints,
    )


def test_combined_changes() -> None:
    analysis = review(hints=(HINT,))
    assert analysis.status == "ANALYSIS_ONLY" and analysis.matched_hints == ("hint",)
    assert analysis.removal.removed == {"单元丙", "单元丁"}
    assert analysis.removal.protected_shared == {"共用"}
    assert analysis.removal.isolated_pins == {("单元甲", "页一.1")}
    assert analysis.removal.boundary_nets == {"跨页", "共用网络"}
    assert analysis.removal.internal_nets == {"内部"}
    assert analysis.direct == {"单元甲", "单元丙", "单元丁"}
    assert analysis.untouched == {"共用", "单元乙", "未归属"}
    effects = {effect.net: effect for effect in analysis.nets}
    assert set(effects) == set(NETS) - {"原有单端"}
    assert effects["跨页"].retained == effects["跨页"].changed_values == (("单元甲", "页一.1"),)
    assert effects["跨页"].removed == (("单元丙", "页二.1"),)
    assert not effects["内部"].retained
    assert not effects["保留网络"].removed
    assert ("共用", "页一.1") in effects["共用网络"].retained


def test_removal_only_and_parameter_only() -> None:
    edit = review(Request("仅修改参数", (), (CHANGE,)))
    assert not edit.removal.removed
    assert edit.direct == {CHANGE.uid}
    assert {net.net for net in edit.nets} == {"跨页", "保留网络"}
    removal = review(Request("只移除丙", ("丙",), ()))
    assert removal.removal.isolated_pins == {("单元甲", "页一.1"), ("单元丁", "页二.1")}
    assert removal.direct == {"单元丙"}


@pytest.mark.parametrize(
    "hints",
    [
        (replace(HINT, kind="MODULE_LABEL"),),
        (replace(HINT, input_digest="other"),),
        (replace(HINT, schema_valid=False),),
        (HINT, HINT),
        (replace(HINT, payload={**PAYLOAD, "operations": ["不允许"]}),),
        (replace(HINT, payload={**PAYLOAD, "remove_modules": ["甲"]}),),
        (replace(HINT, payload={"accepted": True}),),
    ],
)
def test_hint_cannot_expand_scope_or_bypass_validation(hints: tuple[Hint, ...]) -> None:
    assert review(hints=hints) == review()


def test_stale_suggestion_and_permutation() -> None:
    other = replace(CIRCUIT, project="another")
    assert not review(circuit=other, hints=(HINT,)).matched_hints
    assert not review(replace(REQUEST, intent="其他需求"), hints=(HINT,)).matched_hints
    nets = {name: ends[::-1] for name, ends in reversed(list(NETS.items()))}
    assert review(circuit=replace(CIRCUIT, nets=nets)) == review()


@pytest.mark.parametrize(
    "request_data",
    [
        Request("", ("甲",), ()),
        Request("空", (), ()),
        Request("重复", ("甲", "甲"), ()),
        Request("未知", ("其他",), ()),
        replace(REQUEST, values=(CHANGE, CHANGE)),
        *(
            replace(REQUEST, values=(replace(CHANGE, uid=uid),))
            for uid in ("共用", "未归属", "单元丙", "不存在")
        ),
        *(replace(REQUEST, values=(replace(CHANGE, after=value),)) for value in ("10k", " ")),
    ],
)
def test_conflicting_or_protected_targets(request_data: Request) -> None:
    with pytest.raises(ValueError):
        review(request_data, hints=(HINT,))


@pytest.mark.parametrize("values", [(), ("10k", "10k"), ("1k",)])
def test_attribute_baseline(values: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="参数值"):
        review(values=values)


@pytest.mark.parametrize(
    "circuit",
    [
        replace(CIRCUIT, coverage_complete=False),
        replace(CIRCUIT, partition_digest="stale"),
        replace(CIRCUIT, pins={}),
        replace(CIRCUIT, nets={}),
        replace(CIRCUIT, pins={**PINS, ("单元乙", "页一.2"): None}),
        replace(CIRCUIT, pins={**PINS, ("单元甲", "页一.1"): "其他"}),
        replace(CIRCUIT, nets={**NETS, "跨页": (("单元丙", "页二.1"),)}),
    ],
)
def test_incomplete_inputs(circuit: Circuit) -> None:
    with pytest.raises(ValueError):
        review(circuit=circuit)


def test_ambiguity_blocks_even_when_model_agrees() -> None:
    with pytest.raises(ValueError, match="待裁定"):
        review(partition=replace(PARTITION, pending=("未归属",), unassigned=()), hints=(HINT,))


def test_missing_component_cannot_hide_in_consistent_empty_maps() -> None:
    with pytest.raises(ValueError, match="无引脚"):
        review(circuit=replace(CIRCUIT, pins={}, nets={}))
    with pytest.raises(ValueError, match="证据冲突"):
        review(circuit=replace(CIRCUIT, verified_pinless=frozenset({"单元甲"})))
    mechanical = replace(
        CIRCUIT, entities=CIRCUIT.entities | {"支架"}, verified_pinless=frozenset({"支架"})
    )
    observed = review(
        circuit=mechanical, partition=replace(PARTITION, unassigned=("未归属", "支架"))
    )
    assert "支架" in observed.untouched
