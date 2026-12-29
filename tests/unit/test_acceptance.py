"""使用原始回执结构离线复核，不打开工程。"""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eda_agent.acceptance import main, summarize
from eda_agent.cli.brief import brief

Row = dict[str, Any]


def _receipt(*, pending: bool = False) -> Row:
    change = dict(designator="R1", before="10k", after="4.7k")
    status = "VERIFIED_PENDING_MATERIAL" if pending else "VERIFIED"
    verdict = "ECO_VERIFIED_PENDING_MATERIAL" if pending else "ECO_VERIFIED"
    drc = dict(
        accepted=True,
        checked=True,
        passed=not pending,
        classification="UNROUTED_ONLY" if pending else "PASSED",
    )
    return dict(
        ok=True,
        validated=True,
        run="write",
        drc=drc,
        routes_verified=True,
        reopened_drawings=dict(verified=True),
        material_status="pending",
        value_edits=[dict(change, pcb_value="10k", schematic_values=["10k"])],
        live_execution=dict(
            ok=True,
            status=status,
            action="eco",
            business_verified=not pending,
            drc=drc,
            source="board.eprj3",
            reopened_archive="write/reopened/board.epro2",
            routes_verified=True,
            reopened_drc=dict(complete=True, passed=not pending, total_items=20 if pending else 0),
        ),
        reopened_verification=dict(
            ok=not pending,
            passed=not pending,
            verdict=verdict,
            value_edits=[dict(change, pcb_value="4.7k", schematic_values=["4.7k"])],
            material_status="pending" if pending else "matched",
            material_confirmed=not pending,
            material_confirmation_required=pending,
            electrical_passed=True,
            schematic_pcb_consistent=True,
            untouched_passed=True,
            graph_board=dict(passed=True, native=dict(passed=True)),
        ),
    )


def _step(root: Path, name: str, data: Row, expect: str, rc: int = 0, **other: Any) -> Row:
    path = root / (name + ".json")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return dict(name=name, expect=expect, receipt=path.name, rc=rc, **other)


@pytest.mark.parametrize("pending", [False, True])
def test_eco_brief_reports_actual_edits_without_mutating_receipt(pending: bool) -> None:
    data = _receipt(pending=pending)
    original = deepcopy(data)
    out = brief("eco", data, Path("完整.json"))
    proof = data["reopened_verification"]
    assert data == original
    assert out["ok"] is True and out["passed"] is (not pending)
    assert out["value_edits_source"] == "reopened_verification"
    assert out["value_edits"] == proof["value_edits"] == out["reopened_verification"]["value_edits"]
    assert out["material_status"] == proof["material_status"]
    assert out["verdict"] == proof["verdict"]
    assert out["live_execution"]["business_verified"] is (not pending)
    assert out["drc"]["passed"] is (not pending)
    assert out["live_execution"]["reopened_drc"]["total_items"] == (20 if pending else 0)


def test_eco_no_stale_read_when_reopen_missing_or_preview() -> None:
    data = _receipt()
    del data["reopened_verification"]
    data.update(ok=False, status="RECONCILE_REQUIRED", reconcile=True)
    short = brief("eco", data, Path("result.json"))
    assert short["passed"] is False and short["value_edits_source"] == "unverified"
    assert "value_edits" not in short and "material_status" not in short
    assert short["planned_value_edits"] == data["value_edits"]
    preflight = dict(
        passed=False,
        routes=dict(checked=False, passed=False, reason="无效走线"),
        unplanned_pin_diffs=[dict(pin="R8.1", pcb="$3N43", schematic=["3V3"])],
    )
    plan = dict(ok=False, validated=False, preflight=preflight, value_edits=data["value_edits"])
    preview = brief("eco", plan, Path("plan.json"))
    assert preview["value_edits_source"] == "plan"
    assert preview["preflight"] == preflight
    assert preview["value_edits"][0]["pcb_value"] == "10k"


def test_failed_live_write_and_missing_refresh_are_not_success(tmp_path: Path) -> None:
    rejected = dict(ok=False, validated=False, blockers=["保护 C40"])
    failed = _receipt()
    failed.update(ok=False, reconcile=True, status="RECONCILE_REQUIRED", phase="post-save")
    failed["reopened_verification"].update(passed=False, verdict="ECO_SCOPE_OR_NET_MISMATCH")
    steps = [
        _step(tmp_path, "保护", rejected, "blocked", 1, contains="C40"),
        _step(tmp_path, "删除", failed, "reopened", 1),
        dict(name="独立刷新", receipt="missing.json", expect="inspect"),
    ]
    report = summarize(steps, tmp_path)
    assert not report["passed"] and not report["matched"]
    assert report["unmatched"] == ["删除", "独立刷新"]
    assert report["steps"][1]["verdict"] == "ECO_SCOPE_OR_NET_MISMATCH"
    failed.update(error="保护 C40")
    step = _step(tmp_path, "意外保存", failed, "blocked", 1, contains="C40")
    assert not summarize([step], tmp_path)["matched"]


def test_expected_block_must_match_the_reason(tmp_path: Path) -> None:
    step = _step(
        tmp_path, "拒绝", dict(ok=False, error="模块不存在"), "blocked", 1, contains="不存在"
    )
    result = summarize([step], tmp_path)
    assert result["matched"] and not result["passed"]
    assert not summarize([dict(step, contains="缺料")], tmp_path)["matched"]
    assert not summarize([dict(step, rc=2)], tmp_path)["matched"]
    assert not summarize([dict(step, contains="")], tmp_path)["matched"]


def test_g1_pending_material_is_distinct_from_approval(tmp_path: Path) -> None:
    data = _receipt(pending=True)
    step = _step(tmp_path, "待料", data, "pending_material")
    report = summarize([step], tmp_path)
    assert report["matched"] and not report["passed"]
    assert report["native_drc_passed"] is False
    assert report["steps"][0]["business_verified"] is False
    for expect in ("ok", "reopened"):
        assert not summarize([dict(step, expect=expect)], tmp_path)["matched"]
    data["reopened_verification"]["electrical_passed"] = False
    step = _step(tmp_path, "冲突", data, "pending_material")
    assert not summarize([step], tmp_path)["matched"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("rc", False),
        ("rc", 1),
        ("rc", None),
        ("source", "other.eprj3"),
        ("run", "another"),
        ("expect", "ok"),
    ],
)
def test_wrong_step_cannot_pass(tmp_path: Path, key: str, value: object) -> None:
    step = _step(tmp_path, "写入", _receipt(), "reopened")
    step[key] = value
    assert not summarize([step], tmp_path)["matched"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("live_execution.business_verified", False),
        ("live_execution.routes_verified", False),
        ("live_execution.reopened_archive", None),
        ("reopened_verification.passed", False),
        ("reopened_verification.value_edits", []),
        ("reopened_verification.kept_pin_diffs", [{"pin": "R8.1"}]),
        ("reopened_verification.graph_board", {"passed": False}),
        ("reopened_verification.material_confirmed", False),
        ("reopened_verification.drc_summary", {"passed": False, "total_items": 3}),
        ("reopened_verification.drc_classification", "FAILED_OTHER"),
        ("reopened_verification.verdict", "ECO_SCOPE_OR_NET_MISMATCH"),
    ],
)
def test_process_success_cannot_override_failed_business_checks(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    data = _receipt()
    section, key = field.split(".")
    data[section][key] = value
    step = _step(tmp_path, "不合格", data, "reopened")
    assert not summarize([step], tmp_path)["matched"]


def test_mixed_accepted_and_unrouted_drc_do_not_claim_full_pass(tmp_path: Path) -> None:
    data = _receipt()
    data["drc"].update(passed=False, classification="UNROUTED_ONLY")
    data["live_execution"]["reopened_drc"].update(passed=False, total_items=20)
    step = _step(tmp_path, "保存", data, "reopened")
    result = summarize([step], tmp_path)
    assert result["matched"] and result["native_drc_passed"] is False and not result["passed"]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"passed": False, "total_items": 5},
        {"complete": True, "passed": False, "total_items": 5},
        {"complete": True, "passed": True, "total_items": 5},
        {"complete": True, "passed": True, "total_items": False},
        {"complete": False, "passed": True, "total_items": 0},
    ],
)
def test_native_drc_evidence_must_support_summary(tmp_path: Path, raw: object) -> None:
    data = _receipt()
    data["live_execution"]["reopened_drc"] = raw
    report = summarize([_step(tmp_path, "矛盾", data, "reopened")], tmp_path)
    assert not report["matched"] and not report["passed"] and not report["native_drc_passed"]
    assert report["steps"][0]["drc_consistent"] is False


@pytest.mark.parametrize(
    "change",
    [
        dict(after="1k"),
        dict(supplier_part="C9999999"),
        dict(mpn="OTHER"),
        dict(pcb_value="10k"),
        dict(schematic_values=[]),
        dict(schematic_values=["4.7k", "4.7M"]),
        dict(electrical_passed=False),
        dict(schematic_pcb_consistent=False),
    ],
)
@pytest.mark.parametrize("pending", [False, True])
def test_reopened_edit_must_match_target_and_both_readbacks(
    tmp_path: Path, change: Row, pending: bool
) -> None:
    data = _receipt(pending=pending)
    data["reopened_verification"]["value_edits"][0].update(change)
    step = _step(tmp_path, "读回", data, "pending_material" if pending else "reopened")
    assert not summarize([step], tmp_path)["matched"]


def test_equivalent_readback_values_are_accepted(tmp_path: Path) -> None:
    data = _receipt()
    data["reopened_verification"]["value_edits"][0].update(
        pcb_value="4K7", schematic_values=["4700Ω", "4.7kΩ"]
    )
    assert summarize([_step(tmp_path, "等值", data, "reopened")], tmp_path)["passed"]


def test_blocked_or_failed_preflight_cannot_be_masked(tmp_path: Path) -> None:
    data = dict(ok=True, preflight=dict(passed=False))
    assert not summarize([_step(tmp_path, "预演", data, "ok")], tmp_path)["matched"]
    blocked = dict(ok=False, error="保护器件", script_file="write.js")
    step = _step(tmp_path, "冲突", blocked, "blocked", rc=1, contains="保护")
    assert not summarize([step], tmp_path)["matched"]


def test_layout_commit_blocker_overrides_passed(tmp_path: Path) -> None:
    data = _receipt()
    data["live_execution"]["action"] = "pcb_place"
    proof: Row = dict(passed=True, can_commit=True, netlist_preserved=True)
    data["reopened_verification"] = proof
    step = _step(tmp_path, "布局", data, "reopened")
    assert summarize([step], tmp_path)["passed"]
    proof["commit_blockers"] = ["新增重叠"]
    step = _step(tmp_path, "布局", data, "reopened")
    assert not summarize([step], tmp_path)["matched"]


def test_fresh_inspect_and_manifest_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = _step(tmp_path, "写入", _receipt(), "reopened", source="board.eprj3", run="write")
    inspect = dict(action="inspect", run="runs/scan1", scan="scan1", source="board.eprj3")
    read = _step(tmp_path, "重读", inspect, "inspect", source="board.eprj3")
    manifest = tmp_path / "清单.json"
    manifest.write_text(json.dumps(dict(steps=[live, read])), encoding="utf-8-sig")
    monkeypatch.setattr(sys, "argv", ["acceptance", str(manifest)])
    assert main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] and result["native_drc_passed"]
    _step(tmp_path, "重读", dict(inspect, cached=True), "inspect")
    assert main() == 1
    assert json.loads(capsys.readouterr().out)["unmatched"] == ["重读"]
    assert summarize([dict(read, expect="ok")], tmp_path)["matched"]


def test_invalid_or_duplicated_receipts_are_reported(tmp_path: Path) -> None:
    step = _step(tmp_path, "正例", _receipt(), "reopened")
    with pytest.raises(ValueError, match="非空"):
        summarize([])
    copy = _step(tmp_path, "同次操作", _receipt(), "reopened")
    short = _step(tmp_path, "摘要", dict(ok=True, full_result="a.json"), "ok")
    (tmp_path / "error.json").write_text("broken", encoding="utf-8")
    result = summarize(
        [
            step,
            copy,
            dict(step, name="重复路径"),
            short,
            dict(step, name="损坏", receipt="error.json"),
        ],
        tmp_path,
    )
    assert result["unmatched"] == ["同次操作", "重复路径", "摘要", "损坏"]


def test_replacement_requires_actual_device_and_matching_target(tmp_path: Path) -> None:
    data = _receipt()
    data["replacement"] = dict(device_before="old")
    proof = data["reopened_verification"]
    for value in (data["value_edits"][0], proof["value_edits"][0]):
        value.update(replace_device=True, supplier_part="C23162", mpn="0603WAF4701T5E")
    step = dict(name="换料", expect="reopened", receipt="result.json", rc=0)

    def check() -> bool:
        (tmp_path / "result.json").write_text(json.dumps(data), encoding="utf-8")
        return bool(summarize([step], base=tmp_path)["matched"])

    assert not check()
    actual = dict(
        designator="R1",
        supplier_part="C23162",
        mpn="0603WAF4701T5E",
        device_value="4.7k",
        device_uuid="new",
    )
    proof["replacement"] = dict(passed=True, designator="R1", actual=actual)
    assert check()
    actual["device_uuid"] = "old"
    assert not check()
    actual.update(device_uuid="new", supplier_part="C25804")
    assert not check()
