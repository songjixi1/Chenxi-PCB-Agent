"""按预先列出的步骤核对完整回执。仅离线读取，不操作工程，不改动锁。

python -m eda_agent.acceptance 清单.json
示例 {"steps":[{"name":"写入","expect":"reopened","receipt":"写入.json","rc":0}]}
expect 可选 ok（普通成功或预演）、inspect（非缓存实读）、reopened（实写重开）、
blocked（写前拒绝，contains 指定拦截理由关键字）、pending_material（待料）。
可选 source、run 用于约束工程与操作号。rc 由调用方记录真实进程退出码。
退出码 0 仅表示全部步骤符合其预期。预期拒绝、待料、原生 DRC 分开报告。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .material_values import equivalent_value

Row = dict[str, Any]


def _object(value: Any) -> Row:
    if not isinstance(value, dict):
        raise ValueError("应为 JSON 对象")
    return value


def _drc_matches(live: Row, drc: Row) -> bool:
    """实写报告中的 accepted 可包含纯未布线情形。原生通过仍要求完整且零违规。"""
    raw = live.get("reopened_drc")
    category = drc.get("classification")
    if category == "NOT_REQUESTED":
        return raw is None and drc.get("checked") is False and drc.get("passed") is None
    if not isinstance(raw, dict) or raw.get("complete") is not True:
        return False
    total = raw.get("total_items")
    return (
        type(total) is int
        and total >= 0
        and drc.get("checked") is True
        and raw.get("passed") is drc.get("passed") is (total == 0)
        and (
            category == ("PASSED" if total == 0 else "UNROUTED_ONLY")
            or (total > 0 and category == "FAILED_OTHER" and drc.get("accepted") is False)
        )
    )


def _value_edits_match(planned: list[Row], observed: list[Row], pending: bool) -> bool:
    """逐件核实目标与重开实值，不能只比较位号或信任顶层布尔结论。"""
    if (
        not isinstance(planned, list)
        or not isinstance(observed, list)
        or len(planned) != len(observed)
    ):
        return False
    for old, new in zip(planned, observed, strict=True):
        for key in ("designator", "before", "after"):
            value = _object(old).get(key)
            if not isinstance(value, str) or not value.strip() or _object(new).get(key) != value:
                return False
        if (
            new.get("electrical_passed", True) is not True
            or new.get("schematic_pcb_consistent", True) is not True
            or any(
                old.get(k) != new.get(k)
                for k in ("mpn", "supplier_part", "manufacturer", "replace_device")
            )
            or (not pending and new.get("material_confirmed", True) is not True)
            or (not pending and new.get("material_confirmation_required"))
            or (not pending and new.get("material_status") == "pending")
        ):
            return False
        for row, target in ((old, old["before"]), (new, new["after"])):
            values = row.get("schematic_values")
            if not isinstance(values, list) or not values:
                return False
            if not all(
                isinstance(v, str) and equivalent_value(v, target)
                for v in (row.get("pcb_value"), *values)
            ):
                return False
    return True


def _live_check(data: Row, live: Row, proof: Row, drc: Row, expect: str) -> bool:
    """实写只接受重开后的原始证据，不能用预演、摘要或进程成功替代。"""
    if (
        data.get("ok") is not True
        or data.get("executed", True) is not True
        or live.get("ok") is not True
        or not data.get("run")
        or not live.get("action")
        or not live.get("reopened_archive")
        or live.get("routes_verified") is not True
        or data.get("routes_verified", True) is not True
        or drc.get("accepted") is not True
        or (drc.get("classification") == "NOT_REQUESTED" and live["action"] in ("eco", "pcb_place"))
        or data.get("status", live.get("status")) != live.get("status")
    ):
        return False
    action = live["action"]
    if (
        action != "pcb_place"
        and _object(data.get("reopened_drawings", {})).get("verified") is not True
    ):
        return False
    if action == "eco":
        graph = _object(proof.get("graph_board", {}))
        native = _object(graph.get("native", {}))
        observed = proof.get("value_edits", [])
        if (
            graph.get("passed") is not True
            or graph.get("checked", True) is not True
            or native.get("passed") is not True
            or native.get("checked", True) is not True
            or native.get("affected_pins")
            or native.get("diffs")
            or proof.get("components_checked", True) is not True
            or proof.get("electrical_passed") is not True
            or proof.get("schematic_pcb_consistent") is not True
            or proof.get("untouched_passed") is not True
            or not _value_edits_match(
                data.get("value_edits", []), observed, expect == "pending_material"
            )
            or any(
                proof.get(key)
                for key in (
                    "kept_pin_diffs",
                    "added_pin_diffs",
                    "missing_removals",
                    "missing_additions",
                    "unexpected_additions",
                    "bidirectional_pcb_missing",
                    "graph_board_value_diffs",
                    "component_diffs",
                )
            )
        ):
            return False
        for edit in observed:
            if not edit.get("replace_device"):
                continue
            replacement = _object(proof.get("replacement", {}))
            actual = _object(replacement.get("actual", {}))
            if (
                replacement.get("passed") is not True
                or replacement.get("designator") != edit["designator"]
                or not actual.get("device_uuid")
                or actual.get("device_uuid")
                == _object(data.get("replacement", {})).get("device_before")
                or actual.get("device_value") != edit["after"]
                or actual.get("issues")
                or any(
                    actual.get(key) != edit.get(key)
                    for key in ("designator", "supplier_part", "mpn")
                )
            ):
                return False
        if expect == "pending_material":
            return (
                live.get("status") == "VERIFIED_PENDING_MATERIAL"
                and live.get("business_verified") is False
                and bool(observed)
                and proof.get("passed") is False
                and proof.get("verdict") == "ECO_VERIFIED_PENDING_MATERIAL"
                and proof.get("material_confirmation_required") is True
                and proof.get("material_confirmed") is False
                and proof.get("material_status") == "pending"
            )
        if (
            proof.get("verdict") != "ECO_VERIFIED"
            or proof.get("material_confirmed") is not True
            or proof.get("material_confirmation_required")
            or proof.get("material_status") == "pending"
        ):
            return False
    if (
        expect != "reopened"
        or live.get("status") != "VERIFIED"
        or live.get("business_verified") is not True
    ):
        return False
    if action in ("schematic", "schematic_rewire"):
        nets = _object(data.get("reopened_netlist_equivalence", {}))
        title = _object(data.get("title_block_preservation", {}))
        return nets.get("equivalent") is True and (
            action == "schematic_rewire" or title.get("preserved") is True
        )
    if action == "synthesize":
        wiring = _object(data.get("verification", {}))
        return (
            wiring.get("ok") is True
            and wiring.get("schematic_wiring_passed") is True
            and (
                drc.get("classification") == "NOT_REQUESTED"
                or wiring.get("pcb_sync_passed") is True
            )
        )
    if action == "pcb_place":
        if (
            proof.get("routes_verified", True) is not True
            or _object(proof.get("native", {})).get("passed", True) is not True
            or proof.get("netlist_preserved", True) is not True
            or proof.get("pose_errors")
            or proof.get("non_target_drift")
            or proof.get("commit_blockers")
            or data.get("can_commit", True) is not True
            or proof.get("can_commit", proof.get("hard_passed")) is not True
        ):
            return False
    return (
        action in ("eco", "pcb_place")
        and proof.get("passed") is True
        and proof.get("ok", True) is True
    )


def _evaluate(step: Row, data: Row, out: Row) -> bool:
    rc, expect = step.get("rc"), step.get("expect")
    live = _object(data.get("live_execution", {}))
    proof = _object(data.get("reopened_verification", {}))
    drc = _object(data.get("drc", live.get("drc", {})))
    run = data.get("run")
    source = live.get("source") or data.get("source")
    out.update(
        run=run,
        source=source,
        status=live.get("status") or data.get("status"),
        reopened_passed=proof.get("passed"),
        verdict=proof.get("verdict"),
        business_verified=live.get("business_verified"),
        drc=drc,
    )
    if live:
        out["reopened_drc"] = live.get("reopened_drc")
        out["drc_consistent"] = (
            live.get("drc") == drc
            and _drc_matches(live, drc)
            and proof.get("drc", drc) == drc
            and proof.get("drc_summary", live.get("reopened_drc")) == live.get("reopened_drc")
            and proof.get("drc_classification", drc.get("classification"))
            == drc.get("classification")
        )
    if "source" in step and (not source or Path(source) != Path(step["source"])):
        raise ValueError("目标工程不符")
    if "run" in step and (not run or Path(run).name != step["run"]):
        raise ValueError("操作号不符")
    if data.get("full_result") or data.get("output_warning"):
        raise ValueError("请提供原始完整回执")
    if (
        data.get("reconcile")
        or data.get("frozen")
        or data.get("phase") in ("writing", "post-save")
        or out["status"] in ("RECONCILE_REQUIRED", "PENDING_VERIFICATION", "TIMEOUT_UNKNOWN")
    ):
        raise ValueError(data.get("error") or "写入未完成核验")
    if out.get("drc_consistent") is False:
        raise ValueError("原生重开 DRC 缺失、不完整或与汇总矛盾")
    if type(rc) is not int:
        raise ValueError("缺少有效退出码")
    if expect == "blocked":
        keyword = step.get("contains")
        if not isinstance(keyword, str) or not keyword.strip():
            raise ValueError("预期拒绝须指定 contains 拦截依据")
        reasons = [data.get("error"), *data.get("blockers", [])]
        out["rejection"] = next((r for r in reasons if isinstance(r, str) and keyword in r), None)
        return (
            rc == 1
            and data.get("ok") is False
            and not live
            and not proof
            and not data.get("executed")
            and not data.get("script_file")
            and data.get("phase") in (None, "preflight")
            and data.get("validated", False) is False
            and out["rejection"] is not None
        )
    if (
        rc != 0
        or data.get("error")
        or data.get("blockers")
        or _object(data.get("preflight", {})).get("passed", True) is not True
        or any(data.get(k, True) is not True for k in ("ok", "passed", "validated"))
    ):
        return False
    if expect in ("reopened", "pending_material"):
        return _live_check(data, live, proof, drc, expect)
    if live or proof or data.get("executed") or data.get("status") == "VERIFIED_PENDING_MATERIAL":
        raise ValueError("实写回执须明确要求重开核验")
    if expect == "inspect" or (expect == "ok" and data.get("action") == "inspect"):
        return bool(
            data.get("action") == "inspect"
            and run
            and data.get("scan") == Path(run).name
            and (expect != "inspect" or not data.get("cached"))
        )
    return expect == "ok" and (data.get("ok") is True or data.get("passed") is True)


def summarize(steps: list[Row], base: Path = Path(".")) -> Row:
    """预期步骤逐一对照，缺项、重复凭证与不可读回执都不能算作符合预期。"""
    if not isinstance(steps, list) or not steps:
        raise ValueError("验收清单需要非空 steps 列表")
    rows: list[Row] = []
    names: set[str] = set()
    receipts: set[Path] = set()
    runs: set[str] = set()
    for step in steps:
        _object(step)
        row = {k: step.get(k) for k in ("name", "expect", "receipt", "rc")}
        rows.append(row)
        row["matched"] = False
        try:
            name = step["name"]
            if not isinstance(name, str) or not name.strip() or name in names:
                raise ValueError("步骤名称无效或重复")
            names.add(name)
            path = (base / step["receipt"]).resolve()
            if path in receipts:
                raise ValueError("重复回执路径")
            receipts.add(path)
            data = _object(json.loads(path.read_bytes()))
            if run := data.get("run"):
                number = Path(run).name
                if number in runs:
                    raise ValueError("重复操作号")
                runs.add(number)
            if not _evaluate(step, data, row):
                raise ValueError(data.get("error") or "退出码或业务证据与预期不符")
            row["matched"] = True
        except (OSError, KeyError, ValueError, TypeError) as exc:
            row["reason"] = str(exc)
    unmatched = [r["name"] for r in rows if not r["matched"]]
    checks = [r["drc"] for r in rows if r.get("drc")]
    drc_passed = all(r.get("drc_consistent", True) for r in rows) and all(
        c.get("checked", c.get("complete")) is True
        and c.get("passed") is True
        and c.get("classification", "PASSED") == "PASSED"
        and c.get("total_items", 0) == 0
        for c in checks
    )
    passed = (
        not unmatched
        and drc_passed
        and all(r["expect"] not in ("blocked", "pending_material") for r in rows)
    )
    return dict(
        matched=not unmatched,
        passed=passed,
        native_drc_passed=drc_passed if checks else None,
        unmatched=unmatched,
        steps=rows,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="按预期步骤复核完整验收回执，仅读取本地文件")
    parser.add_argument("manifest", type=Path, help="JSON 清单，回执路径相对于清单目录")
    path = parser.parse_args().manifest
    try:
        manifest = _object(json.loads(path.read_bytes()))
        result = summarize(manifest.get("steps", []), base=path.parent)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
