"""完整回执先落盘，按需读取工程证据，避免展示重复的图元与候选。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

Row = dict[str, Any]
_LAYOUT_ACTIONS = {"place", "inspect", "review", "mechanical"}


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
            "electrical_passed schematic_pcb_consistent untouched_passed material_status "
            "material_confirmed material_confirmation_required material_warnings value_edits "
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


def _eco_summary(result: Row) -> Row:
    """计划只描述写前读数。重开后使用同一批实读值和物料结论，保留 CLI 自身的 ok。"""
    live = result.get("live_execution") or {}
    proof = result.get("reopened_verification")
    if proof is not None or "live_execution" in result:
        actual = _eco_check(proof or {})
        actual.pop("ok", None)
        if actual.get("passed") is not None:
            actual["passed"] = actual["passed"] is True and result.get("ok") is True
        source = "reopened_verification" if actual.get("value_edits") is not None else "unverified"
        if result.get("value_edits") and not actual.get("value_edits"):
            actual["planned_value_edits"] = _sample(result["value_edits"])
            actual["passed"] = False
            source = "unverified"
    else:
        actual = _eco_check(result)
        source = "archive_verification" if "verdict" in result else "plan"
    if result.get("value_edits") or actual.get("value_edits"):
        actual["value_edits_source"] = source
    if check := result.get("preflight"):
        actual["preflight"] = {
            key: _sample(value)
            for key, value in _pick(check, "passed routes unplanned_pin_diffs").items()
        }
    if live.get("drc"):
        actual["drc"] = live["drc"]
    if "routes_verified" in result:
        actual["routes_verified"] = result["routes_verified"]
    return actual


def _mechanical(row: Row) -> Row:
    fields = _pick(
        row,
        (
            "evidence_mode collisions_3d missing_height_designators unmodeled_designators "
            "height_violations keepout_violations component_count error"
        ),
    )
    out = {k: _sample(v) for k, v in fields.items()}
    access = row.get("connector_access")
    if isinstance(access, list):
        # 先显示受阻，再显示未知，避免正常接口占满首屏。
        def priority(item: Row) -> int:
            if (
                item.get("blockers")
                or item.get("crosses_corner")
                or item.get("risk")
                or item.get("corridor_clear") is False
            ):
                return 0
            return 2 if item.get("corridor_clear") is True else 1

        out["connector_access"] = [
            {k: _sample(v) for k, v in item.items()} for item in sorted(access, key=priority)[:3]
        ]
        if len(access) > 3:
            out["connector_count"] = len(access)
            out["blocked_count"] = sum(priority(item) == 0 for item in access)
    elif access is not None:
        out["connector_access"] = access
    return out


def _top_conflicts(audit: Row) -> list[Row]:
    """每类先取最小净距，避免多个焊盘挤掉其他类型的冲突。"""
    from heapq import nsmallest

    samples: list[Row] = []
    extra: list[Row] = []
    for kind in (
        "body_overlaps",
        "pad_overlaps",
        "pad_body_overlaps",
        "oob_components",
        "package_clearances",
        "envelope_overlaps",
    ):
        hits = audit.get(kind) or []
        if not hits:
            continue
        details = (h if isinstance(h, dict) else {"designator": h} for h in hits)
        worst = nsmallest(3, details, key=lambda h: h.get("gap_mil") or 0)
        samples.append(dict(worst[0], kind=kind))
        extra.extend(dict(h, kind=kind) for h in worst[1:])
        if len(samples) == 3:
            return samples
    for issue in audit.get("commit_blockers") or []:
        if isinstance(issue, dict) and issue.get("kind") not in {s["kind"] for s in samples}:
            samples.append(issue)
            if len(samples) == 3:
                break
    return (samples + sorted(extra, key=lambda h: h.get("gap_mil") or 0))[:3]


def _unverified_checks(row: Row) -> list[str]:
    """接口检查只覆盖最近板边的二维通道，无法确认实际配对件的插拔。"""
    pending = list(row.get("unverified") or row.get("gaps") or [])
    coverage = row.get("coverage") or {}
    mech = row.get("mechanical_3d") or row
    if (
        mech.get("collisions_3d", mech.get("collisions")) is None
        or mech.get("evidence_mode", mech.get("evidence")) == "TRANSFORM_ESTIMATE"
    ):
        pending.append("原生 3D 模型未验证")
    if (
        mech.get("missing_height_designators")
        or mech.get("unmodeled_designators")
        or mech.get("missing")
    ):
        pending.append("部分器件缺少模型或高度")
    if row.get("gerber_silk_clear") is None and coverage.get("silk") is not False:
        pending.append("Gerber 丝印未验证")
    if (not row.get("drc_summary") and coverage.get("drc") is not False) or row.get(
        "drc_classification"
    ) in ("MISSING", "INCOMPLETE", "NOT_REQUESTED"):
        pending.append("真机 DRC 未核实")
    pending.append("最近板边仅供估算，实际插拔方向与净空未验证，3D 无碰撞不代表可插拔")
    return list(dict.fromkeys(pending))


def _decision(row: Row, *, layout: bool = True) -> Row:
    geo = row.get("geometry")
    if not isinstance(geo, dict):
        geo = {}
    data = {**geo, **row}
    if geo:
        if bounds := geo.get("bounds"):
            data.setdefault("oob_count", bounds.get("count"))
            data.setdefault("oob_components", bounds.get("out_of_bounds"))
        if "silk_defects" in geo:
            data.setdefault("silkscreen_defects", geo["silk_defects"])
        data.setdefault("connector_edge_check", geo.get("connector_edge_as_fact"))
    for key in ("pad_body_overlap", "envelope_overlap"):
        if isinstance(data.get(key + "s"), list):
            data.setdefault(key + "_count", len(data[key + "s"]))
    fields = _pick(
        data,
        (
            "passed hard_passed hard_failure_reasons can_commit commit_blockers pending "
            "oob_count body_overlap_count pad_overlap_count pad_body_overlap_count envelope_overlap_count "
            "package_clearance_count silkscreen_defects connector_edge_passed gerber_silk_clear "
            "drc_classification drc_summary verification_errors routes_verified"
        ),
    )
    out = {k: _sample(v) for k, v in fields.items()}
    if edge := data.get("connector_edge_check"):
        out["connector_edge_check"] = {k: _sample(v) for k, v in edge.items()}
        if edge.get("violations"):
            out["connector_violations"] = _sample(edge["violations"])
    if "mechanical_3d" in data:
        out["mechanical_3d"] = _mechanical(data["mechanical_3d"]) if data["mechanical_3d"] else None
    if "connector_access" in data or "collisions_3d" in data:
        out.update(_mechanical(data))
    if isinstance(data.get("top_conflicts"), list):
        out["top_conflicts"] = data["top_conflicts"][:3]
    elif conflicts := _top_conflicts(data):
        out["top_conflicts"] = conflicts
    if layout:
        out["unverified"] = data.get("unverified") or _unverified_checks(data)
    return out


def brief(action: str, result: Row, path: Path) -> Row:
    """精简展示不改变执行、失败退出码或原始证据。缺失的检查不能推断为通过。"""
    if action in {"continue", "collaborate"} and result.get("ok"):
        from .draft_summary import draft_brief

        return draft_brief(result, path)
    if action not in _LAYOUT_ACTIONS | {
        "schematic",
        "explore",
        "index",
        "reuse",
        "synthesize",
        "eco",
    }:
        return result
    out: Row = dict(action=action, full_result=str(path))
    keys = (
        "ok run scan cached phase status error reconcile frozen receipt source library target_selected executed "
        "runtime_version scope base_revision revision count target_count name page_name mode preserved verified_append "
        "module confirmation expires members catalog_position card card_error source_priority "
        "source_library source_members verified_net_aliases missing_material_bindings material_warnings "
        "copper_free_verified conditions_note warnings blockers conflicts drc questions "
        "routing_advice search actual_svg planned_svg notice can_commit based_on host_context "
        "reconciled_after_timeout write_retried settlement_blockers"
    )
    out.update({k: _sample(v) for k, v in _pick(result, keys).items()})
    if result.get("reconciled_after_timeout") and result.get("frozen") is False:
        out["notice"] = "原布局保存后已独立核验，未重发写入。后续调整用 inspect 读取新基线。"
    if materials := result.get("materials"):
        out["materials"] = {k: _sample(v, 6) for k, v in materials.items() if k != "parts"}
        out["materials"]["parts"] = _sample(
            [_pick(v, "designator supplier_part mpn") for v in materials.get("parts", [])], 12
        )
    if ports := result.get("ports"):
        out["ports"] = _pick(ports, "stage host_checked pcb_checked status count note")
        out["ports"]["unconnected"] = _sample(ports.get("unconnected") or [], 12)
        out["ports"]["endpoints"] = _sample(
            [
                _pick(r, "channel pin net kind status")
                | {
                    k: _sample(r[k], 6 if k == "pins" else 4)
                    for k in ("pins", "outside", "missing", "unexpected")
                    if k in r
                }
                for r in ports.get("endpoints", [])
            ],
            8,
        )
    if action == "mechanical":
        legacy = _pick(result, "project evidence missing collisions unchanged")
        out.update({k: _sample(v) for k, v in legacy.items()})
        out.update(_decision(result))
    elif action in ("place", "inspect", "review"):
        if any(
            k in result
            for k in (
                "mechanical_3d",
                "connector_access",
                "connector_edge_check",
                "hard_passed",
                "geometry",
                "top_conflicts",
                "envelope_overlap_count",
            )
        ):
            out.update(_decision(result))
        else:
            decision = _pick(result, "passed can_commit commit_blockers unverified pending")
            out.update({k: _sample(v) for k, v in decision.items()})
    if result.get("reconcile") or result.get("phase") in ("writing", "post-save"):
        out["notice"] = "写入结果待核实，停止写入。先按原回执只读对账，禁止重发。"
    if action == "eco":
        out.update(_eco_summary(result))
        plan_fields = _pick(
            result,
            (
                "validated source_archive archive_sha256 remove_components keep_components "
                "shared_nets_preserved freed_connections fully_removed_nets release_host_pins "
                "before_endpoint_count expected_endpoint_count script_file fix_hint"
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
    audit = result.get("audit")
    facts = result.get("facts")
    if action in ("review", "inspect") and isinstance(facts, dict):
        audit = dict(
            audit or {},
            geometry=facts.get("geometry"),
            mechanical_3d=facts.get("mechanical"),
            gerber_silk_clear=(facts.get("silk") or {}).get("clear"),
            drc_summary=facts.get("drc"),
            gaps=facts.get("gaps", []),
            coverage=facts.get("coverage"),
        )
    if isinstance(audit, dict):
        out["audit"] = _pick(
            audit, "expected checked blockers categories detail pending hard_passed"
        )
        if action in _LAYOUT_ACTIONS:
            out["audit"].update(_decision(audit))
    if "live_execution" in result:
        out["live_execution"] = _pick(
            result["live_execution"] or {},
            "ok status source backup_dir reopened_archive business_verified reopened_drc",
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
                    "max_xy_err_mil pose_errors non_target_drift netlist_preserved net_mismatches native "
                    "exposed_copper_clear electrical_passed electrical_summary electrical_findings "
                    "oob_details gerber_silk_clear gerber_silk_defects"
                ),
            )
            out[name] = {k: _sample(v) for k, v in check.items()}
            out[name].update(_decision(row, layout=action in _LAYOUT_ACTIONS))
            if ink := row.get("fixed_text_delta"):
                out[name]["fixed_text_delta"] = {k: _sample(v) for k, v in ink.items() if v}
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
    if placement := result.get("placement"):
        out["placement"] = _pick(placement, "based_on fit")
        poses = placement.get("poses") or {}
        out["placement"]["poses"] = dict(list(poses.items())[:12])
        if len(poses) > 12:
            out["placement"]["total"] = len(poses)
        if "resume" in result:
            out["resume"] = result["resume"]
    if result.get("history_reuse"):
        history = result["history_reuse"]
        out["history_reuse"] = _pick(
            history,
            "passed pose_passed footprint_passed applied module_count verified_targets comparison render_error",
        )
        for group in history.get("modules", []):
            out["history_reuse"].setdefault("modules", []).append(
                _pick(
                    group,
                    "run name passed pose_passed source_to_target case_normalizations "
                    "inherited_targets overridden_targets",
                )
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
        out.update(
            _pick(
                result, "reason fallback standalone_count personal_count match_kind unmatched_terms"
            )
        )
    if isinstance(result.get("candidates"), list):
        rows = result["candidates"]
        out["candidate_count"] = len(rows)

        # 对话先读各个来源的命中证据和待核项，整页明细、补料表仍保留在源回执中。
        def index_item(c: Row, keys: str) -> Row:
            v = _pick(c, keys)
            if action != "index":
                return v
            v.update(
                _pick(
                    c,
                    "match_fields match_kind unmatched_terms catalog_status frame_title frame_count anchor",
                )
            )
            for field in ("mpns", "ports", "supplier_parts"):
                if c.get(field):
                    if isinstance(c[field], dict) and len(c[field]) > 8:
                        v[field] = dict(list(c[field].items())[:8])
                        v[field + "_total"] = len(c[field])
                    else:
                        v[field] = _sample(c[field], 4 if field == "mpns" else 8)
            if type(c.get("revision")) is int:
                v["revision"] = c["revision"]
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
                "reuse 传 index_run=本次 run 和来源的 candidate_number。图页用 channels，母版用 instances。核对端口与工况。"
            )
            if any(c.get("missing_materials") for c in rows):
                out["selection"] += " 缺料按来源位号填 material_bindings 对象，note 记选用依据。"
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
    if action in ("reuse", "synthesize") and result.get("blueprint"):
        bp = result["blueprint"]
        out["blueprint"] = _pick(bp, "validated host_checked allowed_host_nets")
        out["blueprint"]["blockers"] = _sample(bp.get("blockers", []))
    if action == "reuse":
        out["pcb_target_poses"] = result.get("pcb_target_poses")
        out.update(_pick(result, "channel_count copied_segments source_board"))
        if result.get("ok") and result.get("synthesize_blueprint") and result.get("run"):
            out["selection"] = (
                "synthesize 传 reuse_run，可追加 components。修改选料传 reuse_run 和变动项，移位直接用 place。"
            )
        elif result.get("missing_material_bindings"):
            out["selection"] = (
                "reuse 传本次 run 为 reuse_run，只补 material_bindings，沿用原来的位号和接网。"
            )
        if (result.get("layout_evidence") or {}).get("missing"):
            out["layout_missing"] = _sample(result["layout_evidence"]["missing"])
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
