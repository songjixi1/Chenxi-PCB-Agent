"""P5.2 工具轻量摘要与完整本地证据落盘。

设计原则：
1. 完整原始 JSON 永远保存在本地文件（`--output-file`、`plan_file` 或 `.work/temp/agent_evidence/`）；
2. 默认摘要合并重复的问题与引文，保留判定、待核项、定位标识与本地证据路径。
3. 显式传 `detail="full"` 时原样返回完整 JSON，零牺牲任何安全与验收完整性。
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eda_agent.module_engine.manual_review import manual_brief

Row = dict[str, Any]

SUMMARY_TOOLS = frozenset(
    {
        "project_context",
        "project_check_3d",
        "layout_partition",
        "layout_generate",
        "layout_check",
    }
)


def _evidence_dir() -> Path:
    root = Path(__file__).resolve().parents[3] / ".work" / "temp" / "agent_evidence"
    root.mkdir(parents=True, exist_ok=True)
    return root


def persist_full_evidence(
    tool_name: str, full_payload: Row, existing_path: Path | None = None
) -> str:
    """将完整工具输出持久化至本地 JSON 文件并返回绝对路径。"""
    if existing_path is not None and existing_path.is_file():
        return str(existing_path.absolute())
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = _evidence_dir() / f"{tool_name}_{ts}_{secrets.token_hex(4)}.json"
    raw = (
        json.dumps(full_payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    with dest.open("xb") as fh:
        fh.write(raw)
    return str(dest.absolute())


def _compact_outline(outline: Any) -> Any:
    if not isinstance(outline, dict):
        return outline
    return {k: v for k, v in outline.items() if k not in ("polygon_mil", "holes_mil")} | {
        "polygon_vertex_count": len(outline.get("polygon_mil") or []),
        "hole_count": len(outline.get("holes_mil") or []),
    }


def _sample(rows: Row, field: str, limit: int) -> None:
    """只在摘要副本上截取明细，明确列出原始条数。"""
    items = rows.get(field)
    if isinstance(items, list) and len(items) > limit:
        rows[field + "_total"] = len(items)
        if limit:
            rows[field] = items[:limit]
        else:
            del rows[field]


def _compact_silk(audit: Row, *, baseline: bool = False) -> Row:
    result = dict(audit)
    for key, value in audit.items():
        if isinstance(value, list):
            _sample(result, key, 0 if baseline else 6)
    return result


def _compact_audit(audit: Any, *, baseline: bool = False) -> Any:
    if not isinstance(audit, dict):
        return audit
    keep = (
        "hard_passed",
        "hard_failure_reasons",
        "unverified_footprints",
        "moved_locked",
        "global_min_clearance_mil",
        "outline_verified",
        "oob_count",
        "oob_components",
        "overlap_count",
        "tight_count",
        "body_overlap_count",
        "pad_overlap_count",
        "pad_body_overlap_count",
        "cross_side_th_violation_count",
        "cross_side_th_violations",
        "connector_edge_check",
        "parallel_decoupling_check",
        "parallel_decoupling_violation_count",
        "global_min_physical_clearance_mil",
        "signal_hpwl_mil",
        "ratsnest_crossings",
        "board_margin_mil",
        "min_clearance_mil",
        "silkscreen_defect_count",
        "silkscreen_defects",
        "silkscreen_audit",
        "silkscreen_before_cleanup",
        "silkscreen_cleanup",
    )
    out = {k: audit[k] for k in keep if k in audit}
    for key in ("cross_side_th_violations", "oob_components"):
        _sample(out, key, 10)
    # 只压缩原板问题。当前方案的失败原因、阻断与通道反馈逐条保留。
    if baseline:
        _sample(out, "hard_failure_reasons", 4)
    for key in ("connector_edge_check", "parallel_decoupling_check"):
        if isinstance(check := out.get(key), dict):
            brief = dict(check)
            if "checked_count" in check and isinstance(check.get("violations"), list):
                brief.pop("checked_connectors", None)
            if baseline:
                _sample(brief, "violations", 1)
            out[key] = brief
    for key in ("silkscreen_audit", "silkscreen_before_cleanup"):
        if isinstance(silk := out.get(key), dict):
            out[key] = _compact_silk(silk, baseline=baseline or key == "silkscreen_before_cleanup")
    if isinstance(cleanup := out.get("silkscreen_cleanup"), dict):
        brief = dict(cleanup)
        if isinstance(moves := brief.get("silk_moves"), list):
            brief["silk_move_count"] = len(moves)
            del brief["silk_moves"]
        if isinstance(after := brief.get("after_audit"), dict):
            brief["after_audit"] = _compact_silk(after)
        out["silkscreen_cleanup"] = brief
    return out


def _rule_digest(items: list[Row]) -> Row:
    """按结论和原因合并相同修复提示。原始数值、限值、逐项证据仍在完整记录。"""
    groups: dict[str, dict[str, set[str]]] = {}
    for item in items:
        level = item.get("status", "UNKNOWN")
        if level == "PASS":
            continue
        code = item.get("code") or item.get("reason") or "UNKNOWN"
        targets = (item.get("fix_hint") or {}).get("targets") or item.get("pair") or []
        label = (
            "/".join(map(str, targets)) or item.get("des") or (item.get("details") or {}).get("uid")
        )
        if item.get("net"):
            label = f"{label} · {item['net']}" if label else item["net"]
        bucket = groups.setdefault(level, {}).setdefault(code, set())
        if label:
            bucket.add(label)
    return {
        "counts": dict(Counter(item.get("status", "UNKNOWN") for item in items)),
        "affected": {
            status: {key: sorted(v) for key, v in codes.items()} for status, codes in groups.items()
        },
    }


def _compact_rules(rules: Any, *, focused: bool = False) -> Any:
    if not isinstance(rules, dict):
        return rules
    compact: Row = {}
    for rk, rv in rules.items():
        if isinstance(rv, dict):
            entry = {k: v for k, v in rv.items() if k != "items"}
            for key in ("findings", "preexisting_issues"):
                if isinstance(entry.get(key), list):
                    entry[key] = _rule_digest(entry[key])
            if focused:
                entry = {
                    k: v
                    for k, v in entry.items()
                    if k in ("status", "findings", "preexisting_issues", "minimum_gap_mil")
                }
            items = rv.get("items")
            if isinstance(items, list):
                non_pass = [
                    it for it in items if isinstance(it, dict) and it.get("status") != "PASS"
                ]
                entry["item_total"] = len(items)
                entry["non_pass_items"] = non_pass[:10]
            compact[rk] = entry
        else:
            compact[rk] = rv
    return compact


def _layout_guides(references: list[Row]) -> list[Row]:
    """按原文版本归并布局引文。章节、图号和结论逐条对应，不拼接不同来源。"""
    guides: dict[tuple[str, ...], Row] = {}
    fields = ("document", "revision", "source", "url")
    for ref in references:
        if ref["subject"] != "layout":
            continue
        key = tuple(ref.get(k, "") for k in fields)
        guide = guides.setdefault(key, {k: ref[k] for k in fields if k in ref})
        entry = {"location": ref["location"], "finding": ref["finding"]}
        items = guide.setdefault("items", [])
        if entry not in items:
            items.append(entry)
    return list(guides.values())


def _focus_manuals(review: Row, members: set[str]) -> Row:
    """局部视图只传当前成员的引文定位、布局数值和未决项，不重发整篇说明。"""
    tasks = []
    unverified = []
    count = 0
    for g in review["groups"]:
        selected = [des for des in g["designators"] if des in members]
        if not selected:
            continue
        count += 1
        if not g["priority"] and not g["citations"]:
            unverified.extend(selected)
            continue
        task: Row = dict(
            designators=selected,
            mpn=g["mpn"],
            status=g["status"],
            missing_subjects=g["missing_subjects"],
        )
        if g["issues"]:
            task["issues"] = g["issues"]
        sources: dict[str, list[str]] = {}
        for ref in g["citations"]:
            tag = ref["document"] + " " + ref["revision"]
            sources.setdefault(tag, [])
            if ref["subject"] == "layout":
                task.setdefault("layout", []).append(ref["finding"])
                if ref["location"] not in sources[tag]:
                    sources[tag].append(ref["location"])
        if sources:
            task["sources"] = sources
        if links := list(
            dict.fromkeys(
                r["url"] for r in g["citations"] if r["subject"] == "layout" and r.get("url")
            )
        ):
            task["layout_urls"] = links
        tasks.append(task)
    return dict(
        tasks=tasks,
        group_count=count,
        instance_count=len(members),
        uncited=sorted(unverified),
        pending=[
            r["des"]
            for r in review["instances"]
            if r["des"] in members and r["binding"] == "UNKNOWN"
        ],
        conflicting_instances=sorted(
            members.intersection(review["summary"]["conflicting_instances"])
        ),
    )


def _summarize_project_context(data: Row) -> Row:
    out: Row = {}
    if "preflight" in data:
        out["preflight"] = _preflight_brief(data["preflight"])
    focused = isinstance(data.get("components"), list) and "neighbors" in data
    if "manual_review" in data:
        review = data["manual_review"]
        if focused and not data.get("manual_part"):
            out["manual_review"] = _focus_manuals(review, {c["des"] for c in data["components"]})
        else:
            out["manual_review"] = manual_brief(review)
        if len(review["instances"]) == 1 and (not focused or data.get("manual_part")):
            out["manual_review"]["instance"] = review["instances"][0]
            out["manual_index"] = data["manual_index"]
    if "manual_excerpt" in data:
        out["manual_excerpt"] = data["manual_excerpt"]
    for k in (
        "ok",
        "mode",
        "project",
        "board",
        "board_brief",
        "layout_inputs",
        "engineering_knowledge",
        "manual_export",
        "pending_manuals",
        "outline",
        "focus",
        "focus_module",
        "context_stats",
        "conservation",
        "preexisting_issues",
        "rule_summary",
    ):
        if k in data:
            out[k] = _compact_outline(data[k]) if k == "outline" else data[k]
    if "layout_inputs" in out and not data.get("manual_part"):
        manual = out.get("manual_review", {})
        if "tasks" in manual:
            tasks = []
            for task in manual["tasks"]:
                if not task["priority"]:
                    continue
                brief = {
                    k: v
                    for k, v in task.items()
                    if v
                    and k
                    in (
                        "manufacturer",
                        "mpn",
                        "package",
                        "variant",
                        "status",
                        "issues",
                        "designators",
                        "next_step",
                    )
                }
                brief["layout_guides"] = _layout_guides(task["references"])
                if not brief["layout_guides"]:
                    brief["next_step"] += "，查布局指南及示例图"
                tasks.append(brief)
            # 常规任务以外也保留布局引文，避免静默截掉关键件。
            remaining = [
                dict(designators=g["designators"], mpn=g["mpn"], layout_guides=guides)
                for g in review["groups"][len(manual["tasks"]) :]
                if (guides := _layout_guides(g["citations"]))
            ]
            if remaining:
                manual["remaining_layout_guides"] = remaining
            manual["tasks"] = tasks
            manual["remaining_groups"] = manual["group_count"] - len(tasks)
        if knowledge := out.get("engineering_knowledge"):
            out["engineering_knowledge"] = dict(
                knowledge,
                selected_docs=[
                    {"path": item["path"], "reason": item["reason"]}
                    for item in knowledge["selected_docs"]
                ],
            )
    channels = (out.get("board_brief") or {}).get("channel_plan") or {}
    if channels.get("supply_gaps") and channels.get("rails"):
        brief = {
            key: value for key, value in channels.items() if key not in ("by_kind", "rail_count")
        }
        rails = [dict(rail) for rail in channels["rails"]]
        if all(rail.get("reference_nets") == rails[0].get("reference_nets") for rail in rails):
            brief["reference_nets"] = rails[0].get("reference_nets", [])
            for rail in rails:
                rail.pop("reference_nets", None)
        for rail in rails:
            if not rail.get("input_nets"):
                rail.pop("input_nets", None)
        out["board_brief"] = dict(out["board_brief"], channel_plan=dict(brief, rails=rails))
    if "rules" in data:
        out["rules"] = _compact_rules(data["rules"], focused=focused)
    if isinstance(data.get("modules"), list):
        out["module_count"] = len(data["modules"])
        out["modules"] = [
            {
                k: m[k]
                for k in (
                    "module_uid",
                    "module_id",
                    "category",
                    "anchor_designator",
                    "function_evidence",
                    "member_count",
                    "family_id",
                )
                if k in m
            }
            | (
                {"member_count": len(m.get("members") or [])}
                if "member_count" not in m and isinstance(m.get("members"), list)
                else {}
            )
            for m in data["modules"]
        ]
    if isinstance(data.get("shared_resources"), list):
        ambig = [
            r for r in data["shared_resources"] if r.get("ownership_status") != "RESOLVED_TOPOLOGY"
        ]
        out["shared_resource_total"] = len(data["shared_resources"])
        out["ambiguous_count"] = len(ambig)
        out["ambiguous_resources"] = [
            {
                "des": r.get("designator") or r.get("des"),
                "status": r.get("ownership_status"),
                "reason": (r.get("evidence") or {}).get("reason"),
                "rails": (r.get("evidence") or {}).get("rails"),
            }
            for r in ambig[:15]
        ]
    if isinstance(data.get("ambiguous_components"), list):
        out["ambiguous_count"] = len(data["ambiguous_components"])
        out["ambiguous_components"] = data["ambiguous_components"][:15]
    if isinstance(data.get("rule_checks"), list):
        non_pass = [r for r in data["rule_checks"] if r.get("status") != "PASS"]
        out["rule_checks_total"] = len(data["rule_checks"])
        out["rule_checks_non_pass"] = non_pass[:20]
    if isinstance(data.get("neighbors"), list):
        out["neighbors"] = [
            {k: n[k] for k in ("module_id", "hop", "via") if k in n} for n in data["neighbors"][:12]
        ]
        if len(data["neighbors"]) > 12:
            out["neighbor_count"] = len(data["neighbors"])
    if focused:
        # 让模型直接获得真实逐脚连接，避免为读取局部子图切换成全量输出。
        out["components"] = [
            {k: part[k] for k in ("des", "uid", "value", "side", "pins") if k in part}
            for part in data["components"]
        ]
        out.pop("context_stats", None)
    return out


def _summarize_check_3d(data: Row) -> Row:
    # 仅移除体积最大的逐件 3D 矩阵列表 `components` 与超长缺高度清单，保留所有其余字段与诊断。
    out: Row = {}
    for k, val in data.items():
        if k == "components":
            continue
        if k == "missing_height_designators" and isinstance(val, list) and len(val) > 12:
            out["missing_height_count"] = len(val)
            out["missing_height_sample"] = val[:12]
        else:
            out[k] = val
    if "missing_height_count" not in out and isinstance(
        data.get("missing_height_designators"), list
    ):
        out["missing_height_count"] = len(data["missing_height_designators"])
    return out


def _summarize_partition(data: Row) -> Row:
    out: Row = {
        k: data[k]
        for k in (
            "ok",
            "project",
            "conservation",
            "coverage_check",
            "channel_families",
            "shared_components",
            "unassigned_components",
            "requires_user_confirmation",
        )
        if k in data
    }
    if isinstance(data.get("modules"), list):
        out["module_count"] = len(data["modules"])
        out["modules"] = [
            {
                k: m[k]
                for k in (
                    "module_id",
                    "module_uid",
                    "module_role",
                    "anchor_designator",
                    "family_id",
                )
                if k in m
            }
            | {"member_count": len(m.get("members") or m.get("member_component_ids") or [])}
            for m in data["modules"]
        ]
    if isinstance(data.get("ambiguous_components"), list):
        out["ambiguous_count"] = len(data["ambiguous_components"])
        out["ambiguous_components"] = data["ambiguous_components"][:15]
    return out


def _fit_briefs(rows: list[Row]) -> list[Row]:
    result = []
    for row in rows:
        if "fit" not in row:
            continue
        fit = row["fit"]
        spans = fit.get("spans", [])
        shifts = fit.get("relative_shifts_mil", {})
        result.append(
            dict(
                index=row["index"],
                status=row["status"],
                mode=fit["mode"],
                anchor=fit["anchor"],
                member_count=len(row["members"]),
                adjusted=sorted(shifts),
                max_shift_mil=max(shifts.values(), default=0.0),
                span_count=len(spans),
                graph_digest=fit["graph_digest"],
            )
        )
    return result


def _preflight_brief(report: Row) -> Row:
    blocks = report["blockers"]
    return dict(
        status=report["status"],
        core_count=len(report.get("cores", [])),
        warning_count=len(report.get("warnings", [])),
        warnings=[
            {k: r[k] for k in ("code", "des", "net", "message", "issues") if k in r}
            for r in report.get("warnings", [])[:10]
        ],
        channel_status=report.get("channel_status", "UNKNOWN"),
        blocker_count=len(blocks),
        pcb_only_pin_count=report.get("pcb_only_pin_count"),
        blockers=[
            {k: r[k] for k in ("code", "des", "net", "message") if k in r} for r in blocks[:12]
        ],
        scope=report.get("scope"),
    )


def _ownership_brief(review: Row) -> Row:
    rows = review.get("conflicts", [])
    changes = review.get("corrections", [])
    return dict(
        status=review["status"],
        conflict_count=len(rows),
        corrected_count=len(changes),
        ambiguous_count=len(review.get("ambiguous", [])),
        conflicts=[[r["des"], r["expected"], r["nearest"]] for r in rows[:8]],
        corrected=[[r["des"], r["expected"]] for r in changes[:8]],
        **({"reason": review["reason"]} if "reason" in review else {}),
    )


def _summarize_layout_generate(data: Row) -> Row:
    out: Row = {}
    if "ownership_review" in data:
        out["ownership_review"] = _ownership_brief(data["ownership_review"])
    if "preflight" in data:
        out["preflight"] = _preflight_brief(data["preflight"])
    if data.get("draft_feedback"):
        out["draft_feedback"] = data["draft_feedback"]
    if "constraint_feedback" in data:
        out["constraint_feedback"] = [
            {k: v for k, v in row.items() if k != "fit"}
            for row in data["constraint_feedback"]
            if row["status"] != "satisfied"
        ]
        if fits := _fit_briefs(data["constraint_feedback"]):
            out["module_fits"] = fits
    for k in (
        "ok",
        "hard_passed",
        "constraint_summary",
        "layout_quality_feedback",
        "continuation",
        "layers_preserved",
        "feasible",
        "blocking_reasons",
        "archive_sha256",
        "pcb_doc_uuid",
        "options",
        "ai_suggestion",
        "plan_file",
        "recommended_outline",
        "compaction",
        "congestion",
        "power_path_score",
        "new_violations",
    ):
        if k in data:
            out[k] = _compact_outline(data[k]) if k == "recommended_outline" else data[k]
    metrics = data.get("metrics") or {}
    for name in ("power_path_score", "floorplan_comparison"):
        if name in metrics:
            out[name] = metrics[name]
    if "board_channels" in metrics:
        out["board_channels"] = metrics["board_channels"]["summary"]
    elif "channel_plan" in metrics:
        out["channel_plan"] = metrics["channel_plan"]
    if "outline" in data:
        out["outline"] = _compact_outline(data["outline"])
    # 不向模型回送两份输入。保留标量门限、固定件、建议摘要和实际约束反馈。
    if isinstance(options := data.get("options"), dict):
        brief = dict(options)
        brief.pop("manual_snapshot", None)
        for key in ("draft_poses", "layout_constraints", "zone_hints", "edge_preferences"):
            if items := brief.pop(key, None):
                brief[key + "_count"] = len(items)
        out["options"] = brief
    if data.get("ai_suggestion"):
        out["ai_suggestion"] = {k: v for k, v in data["ai_suggestion"].items() if k != "payload"}
    if "manual_review" in data:
        out["manual_review"] = _compact_manual_notes(data["manual_review"])
    if "before" in data:
        out["before"] = _compact_audit(data["before"], baseline=True)
    if "after" in data:
        out["after"] = _compact_audit(data["after"])
    if isinstance(data.get("modules"), list):
        out["module_count"] = len(data["modules"])
    if isinstance(data.get("draft_poses"), dict):
        out["draft_pose_count"] = len(data["draft_poses"])
    if isinstance(data.get("silk_moves"), list):
        out["silk_move_count"] = len(data["silk_moves"])
    return out


def _compact_manual_notes(notes: Row) -> Row:
    checks = notes.get("layout_checks", [])
    # 多实例不能挤掉其他手册。先展开距离超限的引文，再优先展示不同章节。
    ordered = checks
    if len(checks) > 4:

        def priority(check: Row) -> int:
            info = check.get("proximity") or {}
            if info.get("all_measured_candidates_exceed_limit"):
                return 0
            return 1 if info else 2

        distinct: dict[tuple[str, ...], Row] = {}
        repeats = []
        for check in sorted(checks, key=priority):
            key = tuple(check.get(k, "") for k in ("document", "revision", "location", "finding"))
            if key in distinct:
                repeats.append(check)
            else:
                distinct[key] = check
        ordered = [*distinct.values(), *repeats]
    shown = []
    for check in ordered[:4]:
        row = dict(check)
        if info := check.get("proximity"):
            row["proximity"] = {
                **info,
                "candidate_count": len(info["candidates"]),
                "candidates": info["candidates"][:2],
                "unresolved_count": len(info["unresolved"]),
                "unresolved": info["unresolved"][:3],
            }
        shown.append(row)
    result = {**notes, "layout_check_count": len(checks), "layout_checks": shown}
    if len(ordered) > 4:
        # 未展开的检查仍给出查阅位置，不能用一个实例的结论代表同型号的其他实例。
        omitted: dict[tuple[str, ...], list[str]] = {}
        for check in ordered[4:]:
            key = (check["document"], check["revision"], check["location"], check["finding"])
            omitted.setdefault(key, []).append(check["des"])
        result["remaining_layout_checks"] = [
            dict(
                document=doc,
                revision=rev,
                location=loc,
                finding=finding,
                designators=sorted(set(names)),
            )
            for (doc, rev, loc, finding), names in omitted.items()
        ]
    return result


def _summarize_layout_check(data: Row) -> Row:
    out: Row = dict(_compact_audit(data))
    if "ownership_review" in data:
        out["ownership_review"] = _ownership_brief(data["ownership_review"])
    if "preflight" in data:
        out["preflight"] = _preflight_brief(data["preflight"])
    if "module_fits" in data:
        out["module_fits"] = _fit_briefs(data["module_fits"])
    if "manual_review" in data:
        out["manual_review"] = _compact_manual_notes(data["manual_review"])
    if "board_channels" in data:
        out["board_channels"] = data["board_channels"]["summary"]
    for k in (
        "ok",
        "archive_sha256",
        "pcb_doc_uuid",
        "plan_file",
        "component_count",
        "continuation",
        "layers_preserved",
    ):
        if k in data:
            out[k] = data[k]
    if "outline" in data:
        out["outline"] = _compact_outline(data["outline"])
    return out


def _decision_context(data: Row) -> Row:
    out = _summarize_project_context(data)
    if "layout_inputs" not in out or data.get("manual_part"):
        return out
    # 保留原精度几何、逐焊盘网络和手册定位。型号、板面与尺寸已在布局输入中。
    out.pop("context_stats", None)
    if knowledge := out.get("engineering_knowledge"):
        out["engineering_knowledge"] = {
            "paths": [r["path"] for r in knowledge.get("selected_docs", [])]
        }
    if "modules" in out:
        out["modules"] = [
            {k: m[k] for k in ("module_id", "category", "anchor_designator") if k in m}
            | {
                k: v
                for k, v in m.get("function_evidence", {}).items()
                if v and k in ("roles", "hint", "rails", "references")
            }
            for m in out["modules"]
        ]
        for entry, module in zip(out["modules"], data["modules"], strict=True):
            if design := module.get("function_evidence", {}).get("design"):
                # 同一模块的回路共享引脚表。纯数字脚号已有逐焊盘板网，不重复发送。
                entry["design"] = {k: v for k, v in design.items() if k != "priorities"}
                if paths := design.get("priorities"):
                    entry["design"]["priorities"] = [[r["action"], *r["parts"]] for r in paths]
                    if labels := {
                        k: v for r in paths for k, v in r["pins"].items() if not k.isdigit()
                    }:
                        entry["design"]["pins"] = {**design.get("pins", {}), **labels}
    if "board_brief" in out:
        board = dict(out["board_brief"])
        board["repeated_groups"] = [r["designators"] for r in board.get("repeated_groups", [])]
        board["connectors"] = [
            {k: v for k, v in r.items() if k not in ("device", "side", "w_mm", "h_mm")}
            for r in board.get("connectors", [])
        ]
        out["board_brief"] = board
    if isinstance(out.get("rules"), dict):
        out["rules"] = {
            k: r
            for k, r in out["rules"].items()
            if not isinstance(r, dict) or r.get("status") != "PASS"
        }
    return out


def _decision_manual(notes: Row) -> Row:
    """章节在整板上下文只发一次，复核保留全部数值试算及定性引文定位。"""
    measured = []
    locations: dict[tuple[str, str, str], list[str]] = {}
    for check in notes.get("layout_checks", []):
        key = (check["document"], check["revision"], check["location"])
        locations.setdefault(key, []).append(check["des"])
        if info := check.get("proximity"):
            candidates = info.get("candidates", [])
            measured.append(
                dict(
                    des=check["des"],
                    binding=check["binding"],
                    pins=check["pins"],
                    limit_mm=check["max_distance_mm"],
                    status=info["status"],
                    all_measured_exceed=info.get("all_measured_candidates_exceed_limit"),
                    nearest=candidates[0] if candidates else None,
                    candidates=len(candidates),
                    unresolved=len(info.get("unresolved", [])),
                )
            )
    return dict(
        measurements=measured,
        locations=[
            [doc, rev, loc, sorted(set(names))] for (doc, rev, loc), names in locations.items()
        ],
    )


def _decision_layout(data: Row) -> Row:
    """同次候选只返回一份事实，设计警告不影响独立写入前的重算和审批。"""
    review = data["candidate_review"]
    checked = review.get("layout", {})
    after = data.get("after") or {}
    out: Row = {
        k: data[k]
        for k in (
            "ok",
            "plan_file",
            "archive_sha256",
            "pcb_doc_uuid",
            "feasible",
            "hard_passed",
            "blocking_reasons",
            "draft_feedback",
            "constraint_summary",
            "recommended_outline",
            "compaction_skipped_reason",
            "layers_preserved",
            "continuation",
        )
        if k in data
    }
    out["preflight"] = _preflight_brief(data["preflight"])
    out["design_policy"] = data["options"].get("design_policy", "strict")
    out["offline_review"] = dict(
        status=review["status"],
        hard_passed=checked.get("hard_passed"),
        reasons=checked.get("hard_failure_reasons", []),
    )
    if draft := out.get("draft_feedback"):
        # 整板精修时变化明细可能比布局本身更长，保留数量与样例，全文留在同次证据。
        brief = dict(draft)
        if len(changes := draft.get("changes", [])) > 6:
            brief.update(changes=changes[:6], change_count=len(changes))
        if corridors := draft.get("corridor_changes"):
            compact = dict(corridors)
            for k in ("added", "removed"):
                if len(corridors[k]) > 3:
                    compact[k + "_count"] = len(corridors[k])
                    compact[k] = corridors[k][:3]
            brief["corridor_changes"] = compact
        out["draft_feedback"] = brief
    out["draft_pose_count"] = len(data.get("draft_poses") or {})
    out["silk_move_count"] = len(data.get("silk_moves") or [])
    out["after"] = {
        k: after[k]
        for k in (
            "component_count",
            "oob_count",
            "body_overlap_count",
            "pad_overlap_count",
            "cross_side_th_violations",
            "global_min_physical_clearance_mil",
            "silkscreen_defects",
            "hpwl_mil",
            "signal_hpwl_mil",
            "ratsnest_crossings",
        )
        if k in after
    }
    out["design_findings"] = {
        k: after[k]["violations"]
        for k in ("connector_edge_check", "parallel_decoupling_check")
        if after.get(k, {}).get("violations")
    }
    if feedback := data.get("constraint_feedback"):
        out["constraint_feedback"] = [
            {k: v for k, v in row.items() if k != "fit"}
            for row in feedback
            if row["status"] != "satisfied"
        ]
        out["module_fits"] = _fit_briefs(feedback)
    if ownership := data.get("ownership_review"):
        out["ownership_review"] = _ownership_brief(ownership)
        out["ownership_review"]["ambiguous"] = ownership.get("ambiguous", [])
    if notes := data.get("manual_review"):
        out["manual_review"] = _decision_manual(notes)
    channels = data.get("metrics", {}).get("board_channels", {}).get("summary", {})
    out["board_channels"] = {
        k: channels[k]
        for k in (
            "status",
            "paths_by_kind",
            "corridors_by_kind",
            "return_continuity",
            "conflict_count",
            "unresolved_count",
            "unverified_pad_count",
            "unpaired_supply_count",
            "supply_gaps",
        )
        if k in channels
    } or {"status": "UNKNOWN"}
    if rails := channels.get("by_rail"):
        out["board_channels"]["by_rail"] = {
            name: {k: rail[k] for k in ("direction", "paths", "corridors") if k in rail}
            for name, rail in rails.items()
        }
    out["board_channels"]["priorities"] = [
        {k: r[k] for k in ("pins", "net", "reason", "obstacles", "span_mm") if k in r}
        for r in channels.get("priorities", [])
    ]
    if mechanical := review.get("mechanical"):
        brief = _summarize_check_3d(mechanical)
        out["mechanical"] = {
            k: brief[k]
            for k in (
                "evidence_mode",
                "reason",
                "component_count",
                "oob_count",
                "oob_components",
                "missing_height_count",
                "missing_height_sample",
                "missing_footprint_designators",
                "collisions_3d",
                "height_violations",
                "keepout_violations",
                "min_clearance_3d_mm",
            )
            if k in brief
        }
        out["mechanical"]["connector_access"] = [
            {k: r[k] for k in ("designator", "edge", "corridor_clear", "blockers") if k in r}
            for r in brief.get("connector_access", [])
        ]
    return out


def _has_heavy_fields(tool_name: str, data: Row) -> bool:
    if tool_name == "project_check_3d":
        return "components" in data or "evidence_mode" in data
    if tool_name == "project_context":
        return "modules" in data or "rule_checks" in data or "shared_resources" in data
    if tool_name == "layout_partition":
        return "modules" in data
    if tool_name == "layout_generate":
        return "draft_poses" in data or "outline" in data
    if tool_name == "layout_check":
        return "hard_passed" in data
    return False


def summarize_tool_payload(
    tool_name: str,
    full_payload: Row,
    *,
    existing_evidence: Path | None = None,
    mode: str = "summary",
) -> Row:
    """将指定高体积工具输出压缩为轻量摘要，并附加完整本地证据文件路径。"""
    if tool_name not in SUMMARY_TOOLS or full_payload.get("ok") is False:
        return full_payload
    if not _has_heavy_fields(tool_name, full_payload):
        return full_payload
    document = full_payload
    if tool_name == "layout_generate" and mode == "summary" and "history_reuse" in full_payload:
        document = {k: v for k, v in full_payload.items() if k != "history_reuse"}
    evidence_file = persist_full_evidence(tool_name, document, existing_evidence)
    if tool_name == "project_context":
        if mode == "tree":
            from .tree_view import tree_view

            summary = tree_view(full_payload)
        else:
            summary = (
                _decision_context(full_payload)
                if mode == "decision"
                else _summarize_project_context(full_payload)
            )
    elif tool_name == "project_check_3d":
        summary = _summarize_check_3d(full_payload)
    elif tool_name == "layout_partition":
        summary = _summarize_partition(full_payload)
    elif tool_name == "layout_generate":
        summary = (
            _decision_layout(full_payload)
            if mode == "decision"
            else _summarize_layout_generate(full_payload)
        )
    elif tool_name == "layout_check":
        summary = _summarize_layout_check(full_payload)
    else:
        return full_payload
    if full_payload.get("history_reuse"):
        from eda_agent.pcb_organizer.history_layout import brief

        summary["history_reuse"] = brief(full_payload["history_reuse"])
    summary["detail_mode"] = mode
    summary["evidence_file"] = evidence_file
    return summary
