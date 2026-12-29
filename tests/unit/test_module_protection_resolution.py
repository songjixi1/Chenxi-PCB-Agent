"""离线验证模块标识、改版保护优先级和无效输入的拒绝行为。"""

from pathlib import Path

import pytest

from eda_agent.eco_engine import revision_workflow as workflow
from eda_agent.historical_assets.project_reader import read_graph
from eda_agent.module_engine.hierarchy import Topology, resolve_module_ref

_ARCHIVE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
_MODULE_FIELDS = ("keep_modules", "protected_modules", "remove_modules")
_COMPONENT_FIELDS = ("keep_components", "protected_components")


@pytest.fixture(scope="module")
def topology() -> Topology:
    return Topology(read_graph(_ARCHIVE), None, None)


@pytest.mark.parametrize("field", ["keep_modules", "protected_modules"])
@pytest.mark.parametrize("key", ["module_id", "module_uid", "anchor_designator"])
def test_protect_module_member(topology: Topology, field: str, key: str) -> None:
    module = topology.modules[0]
    assert module["module_id"] == "mod-001" and module["anchor_designator"] == "U1"
    plan = workflow.plan_eco_revision(_ARCHIVE, {field: [module[key]], "remove_components": ["R1"]})

    assert not plan["validated"] and not plan["ok"]
    assert any("R1" in msg and "保留" in msg for msg in plan["blockers"])
    assert "R1" in plan["keep_components"] and "R1" in plan["protected_parts"]
    assert not plan["remove_components"] and not plan["remove_uids"]


def test_remove_by_uid_and_protect_individual_parts(topology: Topology) -> None:
    uid = topology.modules[0]["module_uid"]
    plan = workflow.plan_eco_revision(_ARCHIVE, {"remove_modules": [uid]})
    assert plan["validated"] and not plan["blockers"]
    assert plan["remove_components"] == ["C1", "C2", "J1", "R1", "R2", "U1"]

    guarded = workflow.plan_eco_revision(
        _ARCHIVE,
        {"remove_modules": [uid], "keep_components": ["R1"], "protected_components": ["R2"]},
    )
    assert not guarded["validated"]
    assert guarded["keep_components"] == ["R1", "R2"]
    assert len(guarded["blockers"]) == 2


def test_unprotected_component_can_be_removed() -> None:
    plan = workflow.plan_eco_revision(
        _ARCHIVE,
        {"keep_components": ["U1"], "protected_components": [], "remove_components": ["R1"]},
    )
    assert plan["validated"] and not plan["blockers"]
    assert plan["remove_components"] == ["R1"]


def test_module_protection_aliases_combine(
    topology: Topology, monkeypatch: pytest.MonkeyPatch
) -> None:
    uids = {part.designator: uid for uid, part in topology.graph.components.items()}
    modules = [
        dict(module_id="a", module_uid="uid-a", sub_groups={"core": [uids["R1"]]}),
        dict(module_id="b", module_uid="uid-b", sub_groups={"core": [uids["R2"]]}),
    ]
    monkeypatch.setattr(workflow, "build_dynamic_context", lambda *a, **kw: {"modules": modules})
    plan = workflow.plan_eco_revision(
        _ARCHIVE,
        {
            "keep_modules": ["a", "uid-a"],
            "protected_modules": ["uid-b"],
            "remove_components": ["R1", "R2", "J1"],
        },
    )
    assert not plan["validated"] and len(plan["blockers"]) == 2
    assert plan["remove_components"] == ["J1"]


def test_empty_module_lists_leave_component_removal_intact() -> None:
    plan = workflow.plan_eco_revision(
        _ARCHIVE, {**{field: [] for field in _MODULE_FIELDS}, "remove_components": ["R1"]}
    )
    assert plan["validated"] and plan["remove_components"] == ["R1"]


@pytest.mark.parametrize("invalid", [None, 1, "", "  "])
def test_resolver_rejects_invalid_ref(topology: Topology, invalid: object) -> None:
    with pytest.raises(ValueError, match="非空字符串"):
        resolve_module_ref(topology.modules, invalid)


@pytest.mark.parametrize("field", _MODULE_FIELDS + _COMPONENT_FIELDS)
@pytest.mark.parametrize("invalid", ["U1", None, 1, {"U1": True}, [""], ["  "], [None], ["U1", 1]])
def test_invalid_ref_list_is_rejected(field: str, invalid: object) -> None:
    with pytest.raises(ValueError, match=field):
        workflow.plan_eco_revision(_ARCHIVE, {field: invalid, "remove_components": ["R1"]})


@pytest.mark.parametrize("field", _MODULE_FIELDS)
@pytest.mark.parametrize("unknown", ["mod-999", "nonexistent_uid"])
def test_unknown_module_is_rejected_even_after_valid_ref(field: str, unknown: str) -> None:
    with pytest.raises(ValueError, match=unknown):
        workflow.plan_eco_revision(_ARCHIVE, {field: ["U1", unknown], "remove_components": ["R1"]})


@pytest.mark.parametrize("field", _COMPONENT_FIELDS)
def test_unknown_protected_component_is_rejected(field: str) -> None:
    with pytest.raises(ValueError, match="R999"):
        workflow.plan_eco_revision(_ARCHIVE, {field: ["U1", "R999"], "remove_components": ["R1"]})


@pytest.mark.parametrize("field", _MODULE_FIELDS)
@pytest.mark.parametrize("collision", ["anchor_designator", "module_uid"])
def test_ambiguous_ref_is_rejected(
    monkeypatch: pytest.MonkeyPatch, topology: Topology, field: str, collision: str
) -> None:
    other = {"module_id": "mod-002", "module_uid": "uid-2", "anchor_designator": "U2"}
    other[collision] = "U1"
    modules = [*topology.modules, dict(other, sub_groups={})]
    monkeypatch.setattr(topology, "modules", modules)
    monkeypatch.setattr(workflow, "build_dynamic_context", lambda *a, **kw: {"modules": modules})
    with pytest.raises(ValueError, match="歧义|不唯一"):
        topology.focus("U1")
    with pytest.raises(ValueError, match="歧义|不唯一"):
        workflow.plan_eco_revision(_ARCHIVE, {field: ["U1"], "remove_components": ["R1"]})


def test_member_designator_cannot_expand_into_whole_module_removal() -> None:
    with pytest.raises(ValueError, match="R1"):
        workflow.plan_eco_revision(_ARCHIVE, {"remove_modules": ["R1"]})


@pytest.mark.parametrize("members", [[], ["missing-uid"]])
def test_unresolvable_module_members_block_the_plan(
    monkeypatch: pytest.MonkeyPatch, members: list[str]
) -> None:
    module = {"module_id": "mod-001", "sub_groups": {"core": members}}
    monkeypatch.setattr(workflow, "build_dynamic_context", lambda *a, **kw: {"modules": [module]})
    with pytest.raises(ValueError, match="成员"):
        workflow.plan_eco_revision(
            _ARCHIVE, {"keep_modules": ["mod-001"], "remove_components": ["R1"]}
        )


def test_focus_accepts_member_and_counts_each_module_once(topology: Topology) -> None:
    module = topology.modules[0]
    assert topology.focus(None) is None
    for ref in ("R1", "U1", module["module_id"], module["module_uid"]):
        assert topology.focus(ref) is module
    for invalid in (" ", "mod-999"):
        with pytest.raises(ValueError, match="模块"):
            topology.focus(invalid)
