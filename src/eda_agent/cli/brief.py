"""完整回执先落盘，按需读取工程证据，避免展示重复的图元与候选。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

Row = dict[str, Any]


def select_fields(result: Row, paths: list[str]) -> Row:
    """仅走已有 JSON 键或从零开始的数组序号，没有表达式执行。"""
    out: Row = {}
    for path in paths:
        item: Any = result
        for key in path.split("."):
            if isinstance(item, dict) and key in item:
                item = item[key]
            elif isinstance(item, list) and key.isdecimal() and int(key) < len(item):
                item = item[int(key)]
            else:
                raise ValueError(f"回执没有字段 {path}，请检查字段名或数组下标")
        out[path] = item
    return out


def _pick(row: Row, keys: str) -> Row:
    return {k: row[k] for k in keys.split() if k in row}


def _sample(value: Any, limit: int = 3) -> Any:
    if isinstance(value, list) and len(value) > limit:
        return dict(total=len(value), first=value[:limit], omitted=len(value) - limit)
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…（详见完整回执）"
    return value


def _eco_check(result: Row) -> Row:
    fields = _pick(
        result,
        (
            "ok passed verdict components_checked kept_checked specified_supplier_count "
            "component_diffs kept_pin_diffs added_pin_diffs missing_additions missing_removals "
            "unexpected_additions bidirectional_pcb_missing"
        ),
    )
    if graph := result.get("graph_board"):
        fields["graph_board"] = {
            key: _sample(value)
            for key, value in _pick(
                graph, "checked passed schematic_pins pcb_pins diffs native"
            ).items()
        }
    return {key: _sample(value) for key, value in fields.items()}


def brief(action: str, result: Row, path: Path) -> Row:
    """精简展示不改变执行、失败退出码或原始证据。缺失的检查不能推断为通过。"""
    if action in {"continue", "collaborate"} and result.get("ok"):
        from .draft_summary import draft_brief

        return draft_brief(result, path)
    if action not in {
        "inspect",
        "review",
        "schematic",
        "explore",
        "index",
        "reuse",
        "place",
        "synthesize",
        "eco",
    }:
        return result
    out: Row = dict(action=action, full_result=str(path))
    keys = (
        "ok run scan cached phase status error reconcile frozen receipt source library target_selected executed "
        "runtime_version scope base_revision revision count target_count name page_name mode preserved verified_append "
        "module confirmation expires members catalog_position card card_error source_priority "
        "source_library source_members verified_net_aliases missing_material_bindings "
        "copper_free_verified conditions_note warnings blockers conflicts drc questions "
        "routing_advice search actual_svg planned_svg"
    )
    out.update({k: _sample(v) for k, v in _pick(result, keys).items()})
    if result.get("reconcile") or result.get("phase") in ("writing", "post-save"):
        out["notice"] = "写入结果待核实，停止写入。先按原回执只读对账，禁止重发。"
    if action == "eco":
        out.update(_eco_check(result))
        plan_fields = _pick(
            result,
            (
                "validated source_archive archive_sha256 remove_components keep_components "
                "shared_nets_preserved freed_connections fully_removed_nets release_host_pins "
                "value_edits before_endpoint_count expected_endpoint_count script_file fix_hint"
            ),
        )
        out.update({k: _sample(v) for k, v in plan_fields.items()})
        if blueprint := result.get("add_blueprint"):
            out["added"] = _sample(
                [
                    _pick(part, "designator mpn supplier_part")
                    for part in blueprint.get("components", [])
                ]
            )
    if action == "inspect":
        questions = result.get("questions")
        if isinstance(questions, list) and all(isinstance(q, str) for q in questions):
            unique = list(dict.fromkeys(questions))
            if len(unique) < len(questions):
                out["questions"] = _sample(unique)
                out["question_count_before_grouping"] = len(questions)
        summary = (result.get("circuit") or result).get("summary") or {}
        if isinstance(summary, dict) and summary.get("board"):
            out["board"] = summary["board"]
    if isinstance(result.get("audit"), dict):
        out["audit"] = _pick(
            result["audit"], "expected checked pending blockers categories detail hard_passed"
        )
    if "live_execution" in result:
        out["live_execution"] = _pick(
            result["live_execution"] or {}, "ok source backup_dir reopened_archive"
        )
    if result.get("reopened_drawings"):
        out["reopened_drawings"] = {
            key: _sample(value) for key, value in result["reopened_drawings"].items()
        }
    for name in ("planned_audit", "reopened_verification"):
        row = result.get(name) or {}
        if row:
            check = _pick(
                row,
                (
                    "passed hard_passed hard_failure_reasons max_xy_err_mil pose_errors non_target_drift "
                    "netlist_preserved net_mismatches native oob_count body_overlap_count pad_overlap_count "
                    "silkscreen_defects gerber_silk_clear exposed_copper_clear connector_edge_passed "
                    "electrical_passed electrical_summary electrical_findings mechanical_3d drc_classification drc_summary"
                ),
            )
            if row.get("connector_edge_check", {}).get("violations"):
                check["connector_violations"] = row["connector_edge_check"]["violations"]
            out[name] = {k: _sample(v) for k, v in check.items()}
            if action == "eco":
                out[name].update(_eco_check(row))
    for key in ("planned_electrical_audit", "planned_zones", "reopened_zones"):
        if result.get(key):
            out[key] = {k: _sample(v) for k, v in result[key].items()}
    for name in ("verification", "reopened_netlist_equivalence", "netlist_equivalence"):
        if result.get(name):
            out[name] = {k: _sample(v) for k, v in result[name].items()}
    if result.get("visual_lint"):
        lint = result["visual_lint"]
        out["visual_lint"] = _pick(lint.get("after", lint), "passed critical_count warning_count")
    if result.get("history_reuse"):
        history = result["history_reuse"]
        out["history_reuse"] = _pick(
            history, "passed applied module_count verified_targets comparison render_error"
        )
        for group in history.get("modules", []):
            out["history_reuse"].setdefault("modules", []).append(
                _pick(group, "run name passed source_to_target case_normalizations")
            )
        reviews = history.get("footprint_reviews") or [
            m.get("footprint_review") for m in history.get("modules", [])
        ]
        if reviews:
            out["history_reuse"]["footprint_reviews"] = [
                _pick(review, "blockers warnings") if review else None for review in reviews
            ]
    actual = result.get("reopened_verification") or {}
    paths = (
        actual.get("return_paths")
        or result.get("return_paths")
        or result.get("planned_return_paths")
    )
    if paths:
        out["return_paths"] = _pick(
            paths,
            (
                "stage status traced_leg_count copper_contact_leg_count evaluated_leg_count power_domain_count bridge_pair_count "
                "current_capacity reference_plane warnings detail"
            ),
        )
        out["return_paths"]["domains"] = [
            _pick(item, "rail connector protection branch_count")
            for item in paths.get("power_domains", [])
        ]
    if action == "index":
        out.update(_pick(result, "reason fallback standalone_count personal_count"))
    if isinstance(result.get("candidates"), list):
        rows = result["candidates"]
        out["candidate_count"] = len(rows)

        # 对话先读各个来源的命中证据和待核项，整页明细、补料表仍保留在源回执中。
        def index_item(c: Row, keys: str) -> Row:
            v = _pick(c, keys)
            if action != "index":
                return v
            v.update(_pick(c, "match_fields catalog_status frame_title frame_count anchor"))
            if check := c.get("source_check"):
                v["source_check"] = {key: _sample(value, 8) for key, value in check.items()}
                if "missing_materials" in check:
                    v.pop("missing_materials", None)
            if c.get("members"):
                v["member_count"] = len(c["members"])
            for k in ("members", "missing_materials", "differences"):
                if k in v:
                    v[k] = _sample(v[k], 12 if k == "members" else 6)
            if "material_proposals" in v:
                v["proposed_refs"] = _sample(sorted(v.pop("material_proposals") or {}), 8)
            if c.get("suitability") == "INCOMPATIBLE":
                v["evaluation_reasons"] = _sample(c.get("evaluation_reasons", []), 3)
            return v

        if rows and all(c.get("display_group") for c in rows):
            groups: dict[str, Row] = {}
            for c in rows:
                group = groups.setdefault(
                    c["display_group"],
                    dict(
                        title=c.get("title"),
                        members=_sample(c.get("members"), 12),
                        sources=[],
                    ),
                )
                group["sources"].append(
                    index_item(
                        c,
                        "candidate_number candidate_id source_type suitability "
                        "missing_materials material_proposals",
                    )
                )
            out["groups"] = list(groups.values())[:5]
            for group in out["groups"]:
                if len(group["sources"]) > 4:
                    group["omitted_sources"] = len(group["sources"]) - 4
                    group["sources"] = group["sources"][:4]
            out["omitted_groups"] = max(0, len(groups) - 5)
            out["selection"] = (
                "按来源编号选择。图页或归档用 channels，独立母版用 instances。展开差异并核对逐脚与工况。"
            )
        else:
            out["candidates"] = [
                index_item(
                    c,
                    "candidate_number candidate_id module_id source_type title members suitability "
                    "differences label conflicts probe_status missing_materials material_proposals",
                )
                for c in rows[:5]
            ]
            out["omitted_candidates"] = max(0, len(rows) - 5)
    if result.get("layout_evidence"):
        out["layout_status"] = result["layout_evidence"].get("status")
    if action == "reuse":
        out["pcb_target_poses"] = result.get("pcb_target_poses")
        out.update(
            _pick(
                result,
                "material_proposals_saved applied_materials reuse_constraints_saved constraints_stale",
            )
        )
        for key in ("shared_net_review", "reuse_constraints"):
            if isinstance(result.get(key), dict):
                out[key] = {k: _sample(v) for k, v in result[key].items()}
        checks = [
            c["constraints"]
            for c in result.get("channels", [])
            if isinstance(c, dict) and c.get("constraints")
        ]
        if checks:
            out["channel_checks"] = _sample(
                [_pick(v, "rail_checks protection_nets verified") for v in checks]
            )
    out["fields"] = [k for k in result if k not in out and k != "llm_guidance"]
    out["expand"] = (
        "show --input-file <完整回执> --field 字段.子字段（数组从0开始）。摘要未列出的检查不可视为通过。"
    )
    return out
