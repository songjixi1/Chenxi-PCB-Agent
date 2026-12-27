"""工程摘要、初始布局与本地工作副本的受控工具入口。"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from eda_agent.circuit_composer.instantiation import open_local_project
from eda_agent.historical_assets.project_parser import (
    MinedProject,
    detect_project_candidate,
    parse_layout_board,
)
from eda_agent.historical_assets.project_reader import _READABLE
from eda_agent.historical_assets.project_reader import read_graph as read_graph
from eda_agent.historical_assets.project_reader import read_project as read_project
from eda_agent.historical_assets.scanner import ScanOptions, _iter_candidates
from eda_agent.module_engine import partition_modules
from eda_agent.module_engine.manual_review import layout_manual_notes
from eda_agent.module_engine.manual_sources import ManualIndex, load_manuals, read_manual_pages
from eda_agent.pcb_organizer.generic_board import (
    audit_silkscreen_state,
    evaluate_generic_layout,
    norm_angle,
)


def _ambiguous_package(attrs: dict[str, list[str]], key: tuple[str, ...]) -> bool:
    from eda_agent.module_engine.manual_sources import FIELDS

    values = [{v.strip().casefold() for v in attrs.get(field, []) if v.strip()} for field in FIELDS]
    return (
        len(values[2]) > 1
        and key[2] in values[2]
        and values[0] == {key[0]}
        and values[1] == {key[1]}
        and (values[3] or {""}) == {key[3]}
    )


def project_context(
    source: Path,
    focus: str | None = None,
    *,
    library_root: Path | None = None,
    reuse_history: bool = True,
    manual_file: Path | None = None,
    manual_part: str | None = None,
    manual_pdf: Path | None = None,
    manual_pages: list[int] | None = None,
    manual_entries: list[dict[str, Any]] | None = None,
    supply_declarations: list[dict[str, Any]] | None = None,
    **options: Any,
) -> dict[str, Any]:
    from eda_agent.module_engine.context_rules import build_dynamic_context
    from eda_agent.pcb_organizer.layout_preview import build_board_brief

    from .historical_cli import DEFAULT_LIBRARY

    if manual_pages is not None and not manual_pdf:
        raise ValueError("manual_pages 必须与 manual_pdf 一同使用")
    excerpt = read_manual_pages(manual_pdf, manual_pages) if manual_pdf else None
    ctx = build_dynamic_context(
        source,
        history_library=(library_root or DEFAULT_LIBRARY) if reuse_history else None,
        focus_module=focus,
        manual_index=load_manuals(manual_file, manual_entries),
        manual_part=manual_part,
        manual_pdf_hash=excerpt["sha256"] if excerpt else None,
        **options,
    )
    if excerpt:
        ctx["manual_excerpt"] = excerpt
    if manual_part:
        ctx["manual_part"] = manual_part
    if manual_entries:
        chosen = ManualIndex.model_validate(ctx["manual_index"])
        keys = {r.key for r in chosen.records}
        # 同一器件有多种封装标注时允许查阅候选资料，但不收入已核引文。
        pending = []
        for r in ManualIndex.model_validate(
            {"version": chosen.version, "records": manual_entries}
        ).records:
            if r.key in keys:
                continue
            matching = [
                item["des"]
                for item in ctx["manual_review"]["instances"]
                if _ambiguous_package(item["attributes"], r.key)
            ]
            if not matching:
                raise ValueError("补录手册与本次查询范围内的器件身份不匹配")
            pending.append(
                dict(
                    designators=matching,
                    mpn=r.mpn,
                    package=r.package,
                    reason="封装标注不唯一，未纳入已核引文",
                )
            )
        if pending:
            ctx["pending_manuals"] = pending
    if focus is None or supply_declarations is not None:
        brief = build_board_brief(
            source,
            supply_declarations=supply_declarations,
            manual_snapshot=ctx["manual_index"] if focus is None and not manual_part else None,
        )
        if brief is None and supply_declarations is not None:
            raise ValueError("供电声明需要可核实的主板归档")
        if brief is not None:
            if "preflight" in brief:
                report = brief.pop("preflight")
                original = ctx["manual_review"]["summary"]["source_sha256"]
                if report.get("source_sha256", original) != original:
                    raise ValueError("整板电路预检期间归档已改变")
                ctx["preflight"] = report
            ctx = {**ctx, "board_brief": brief}
    from eda_agent.module_engine.pcb_knowledge import select_engineering_knowledge

    ctx = {
        **ctx,
        "engineering_knowledge": select_engineering_knowledge(ctx, focused=focus is not None),
    }
    return ctx


def project_open_view(source: str) -> dict[str, str]:
    return open_local_project(Path(source))


def project_check_3d(source: Path, **options: Any) -> dict[str, Any]:
    from eda_agent.circuit_composer.layout import check_3d

    return check_3d(source, **options)


def _identity(project: MinedProject) -> dict[str, Any]:
    return {
        "project_id": project.project_id,
        "project_uuid": project.project_uuid,
        "name": project.name,
        "source": project.path,
        "format": project.format.value,
        "parse_status": "PARTIAL"
        if project.extras.get("skipped_sheets")
        else project.parse_status.value,
        "component_count": project.component_count,
        "net_count": project.net_count,
        "outline": project.extras.get("outline"),
        "outline_verified": project.extras.get("outline_verified", False),
        "preexisting_issue_count": (
            len(project.graph.coverage.preexisting_issues) if project.graph else None
        ),
    }


def project_list(root: str = ".") -> dict[str, Any]:
    """只复用候选枚举，跳过写索引、缓存和日志的扫描流程。"""
    base = Path(root).resolve(strict=True)
    if base.is_file():
        return {"projects": [_identity(read_project(base))], "skipped": []}
    candidates, skipped = _iter_candidates([base], ScanOptions(library_dir=base))
    projects = []
    for path in candidates:
        if detect_project_candidate(path) not in _READABLE:
            continue
        try:
            projects.append(_identity(read_project(path)))
        except (OSError, ValueError, BadZipFile, KeyError, TypeError) as exc:
            skipped.append(f"{path} 无法读取，{exc}")
    return {"projects": projects, "skipped": skipped}


def project_inspect(source: str) -> dict[str, Any]:
    project = read_project(source)
    graph = project.graph
    coverage = graph.coverage if graph else None
    issues = coverage.preexisting_issues if coverage else []
    return {
        **_identity(project),
        "sha256": project.sha256,
        "index_ids": project.extras.get("index_ids", []),
        "board_uuid": project.board_uuid,
        "pcb_doc_uuid": project.pcb_doc_uuid,
        "pcb_count": project.pcb_count,
        "schematic_count": project.schematic_count,
        "graph_digest": graph.graph_digest if graph else None,
        "capture_scope": graph.provenance.capture_scope if graph else "仅有清单或文档统计",
        "electrical_state_counts": coverage.electrical_state_counts if coverage else None,
        "preexisting_issue_counts": dict(Counter(i.code for i in issues)) if coverage else None,
        "preexisting_issues": [
            {
                "code": issue.code,
                "message": issue.message,
                **{
                    key: issue.details[key]
                    for key in ("uid", "schematic", "pcb")
                    if key in issue.details
                },
            }
            for issue in issues[:8]
        ],
        "warnings": list(project.warnings[:8]),
        "warning_count": len(project.warnings),
        "errors": list(project.errors),
    }


def layout_partition(source: str) -> dict[str, Any]:
    graph = read_graph(source)
    result = partition_modules(graph, use_placement=False).model_dump(mode="json")
    result["capture_scope"] = graph.provenance.capture_scope
    result["designators"] = {uid: comp.designator for uid, comp in graph.components.items()}
    return result


def _repeat_drafts(
    nodes: dict[str, Any],
    drafts: dict[str, list[float]],
    repeats: dict[str, dict[str, list[float]]],
    fixed: set[str],
) -> dict[str, list[float]]:
    """只复制模型明确提交的相对草图，保持目标实例的板面、位号和接网。"""
    from eda_agent.pcb_organizer.generic_board import plan_pose, rot_pt

    output = dict(drafts)
    for anchor, targets in repeats.items():
        node = nodes.get(anchor, {})
        if not targets or not node.get("peers") or anchor not in drafts:
            raise ValueError(f"{anchor} 无可复用的完整草图或同族实例，请独立布局")
        if not set(node["slots"]) <= drafts.keys():
            raise ValueError(f"{anchor} 模板缺少成员草图")
        x, y, angle = drafts[anchor]
        for target, (tx, ty, ta) in targets.items():
            if target == anchor or target not in node["peers"]:
                raise ValueError(f"{anchor} 到 {target} 未通过逐脚复用复核，请独立布局")
            slots = nodes[target]["slots"]
            if set(slots) & (output.keys() | fixed):
                raise ValueError(f"{target} 已有草图或固定件，不能覆盖")
            for old, new in zip(node["slots"], slots, strict=True):
                px, py, pa = drafts[old]
                dx, dy = rot_pt(px - x, py - y, ta - angle)
                output[new] = list(plan_pose((tx + dx, ty + dy, pa + ta - angle)))
    return output


def layout_generate(
    source: Path,
    *,
    library_root: Path | None = None,
    reuse_history: bool = True,
    history_report: dict[str, Any] | None = None,
    history_only: bool = False,
    manual_file: Path | None = None,
    base_plan_file: Path | None = None,
    checkpoint_file: Path | None = None,
    repeat_placements: dict[str, dict[str, list[float]]] | None = None,
    **options: Any,
) -> dict[str, Any]:
    from eda_agent.pcb_organizer.initial_layout import generate_initial_layout

    if repeat_placements and (checkpoint_file or base_plan_file):
        raise ValueError("重复模块仅用于新草图，续改请提交绝对位姿")
    if checkpoint_file is not None:
        from eda_agent.circuit_composer.layout import resume_layout

        return resume_layout(source, checkpoint_file, **options)
    if base_plan_file is not None:
        from eda_agent.circuit_composer.layout import load_layout_plan

        if manual_file is not None or set(options) != {"draft_poses"} or not options["draft_poses"]:
            raise ValueError("续改计划只接受草图增量")
        base = load_layout_plan(source, base_plan_file)
        # 继承模型输入，避免把上一轮合法化位移叠加到本轮的平移上限。
        settings = dict(base["options"])
        settings["draft_poses"] = {**(settings.get("draft_poses") or {}), **options["draft_poses"]}
        if "checkpoint_file" in settings:
            from eda_agent.circuit_composer.layout import resume_layout

            updated = resume_layout(source, Path(settings.pop("checkpoint_file")), **settings)
        else:
            settings.setdefault("ownership_policy", "bounded")
            updated = generate_initial_layout(source, **settings)
        if any(updated[k] != base[k] for k in ("archive_sha256", "pcb_doc_uuid")):
            raise ValueError("续改期间源归档或宿主 PCB 身份漂移")
        return updated
    index = load_manuals(manual_file)
    if repeat_placements:
        from eda_agent.module_engine.context_rules import build_dynamic_context

        # 始终从当前图板复算身份和端点，展示缓存不能决定规划。
        ctx = build_dynamic_context(
            source, functional_tree=True, include_rules=False, manual_index=index
        )
        options["draft_poses"] = _repeat_drafts(
            ctx["functional_tree"]["nodes"],
            options.get("draft_poses") or {},
            repeat_placements,
            set(options.get("fixed_designators") or []),
        )
    options.setdefault(
        "ownership_policy", "bounded" if "max_draft_shift_mil" in options else "exchange"
    )
    from .historical_cli import DEFAULT_LIBRARY

    root = library_root or DEFAULT_LIBRARY
    enabled = (
        reuse_history
        and (root / "standalone_modules").is_dir()
        and not options.get("compact_outline")
    )
    if history_only and not enabled:
        raise ValueError("仅复用布局需要可用母版库并保留原板框，未改排整板")
    if enabled:
        from eda_agent.pcb_organizer.history_layout import generate

        plan = generate(
            source,
            root,
            dict(options, manual_snapshot=index.model_dump()),
            history_report if history_report is not None else {},
            history_only=history_only,
        )
    else:
        plan = generate_initial_layout(source, manual_snapshot=index.model_dump(), **options)
    if repeat_placements and (
        ctx["manual_review"]["summary"]["source_sha256"] != plan["archive_sha256"]
        or ctx["layout_inputs"]["pcb_doc_uuid"] != plan["pcb_doc_uuid"]
    ):
        raise ValueError("重复模块校验期间工程或主板已改变")
    return plan


def layout_apply_prepare(
    source: Path,
    plan_file: Path,
    slug: str,
    friendly_name: str,
    readback_limits: dict[str, dict[str, Any]] | None = None,
    writeback_receipt: str | None = None,
    writeback_target: Path | None = None,
    approval_channel: str = "human",
    pin_sync: list[dict[str, str]] | None = None,
    relayout: bool = False,
) -> dict[str, Any]:
    from eda_agent.circuit_composer.layout import prepare_local_layout

    if relayout:
        return prepare_local_layout(
            source,
            plan_file,
            slug,
            friendly_name,
            readback_limits=readback_limits,
            writeback_receipt=writeback_receipt,
            writeback_target=writeback_target,
            approval_channel=approval_channel,
            pin_sync=pin_sync,
            relayout=True,
        )
    if pin_sync is not None:
        return prepare_local_layout(
            source,
            plan_file,
            slug,
            friendly_name,
            readback_limits=readback_limits,
            writeback_receipt=writeback_receipt,
            writeback_target=writeback_target,
            approval_channel=approval_channel,
            pin_sync=pin_sync,
        )
    if writeback_target is not None or approval_channel != "human":
        return prepare_local_layout(
            source,
            plan_file,
            slug,
            friendly_name,
            readback_limits=readback_limits,
            writeback_receipt=writeback_receipt,
            writeback_target=writeback_target,
            approval_channel=approval_channel,
        )
    if writeback_receipt is not None:
        return prepare_local_layout(
            source,
            plan_file,
            slug,
            friendly_name,
            readback_limits=readback_limits,
            writeback_receipt=writeback_receipt,
        )
    if readback_limits is not None:
        return prepare_local_layout(
            source, plan_file, slug, friendly_name, readback_limits=readback_limits
        )
    return prepare_local_layout(source, plan_file, slug, friendly_name)


def layout_apply(approval_file: Path) -> dict[str, Any]:
    from eda_agent.circuit_composer.layout import apply_local_layout

    receipt = apply_local_layout(approval_file)
    if receipt.get("ok") is True and receipt.get("verdict") in (
        "COMPLETED_VERIFIED_REOPENED",
        "COMPLETED_LAYOUT_VERIFIED_UNROUTED",
    ):
        return receipt
    return {
        "ok": False,
        "verdict": receipt.get("verdict"),
        "error_code": "EXECUTION_FAILED",
        "message": "执行器未确认独立重开通过",
        "detail": receipt,
        "diagnostic": (receipt.get("verification") or {}).get("diagnostic"),
        "next_action": "人工核对失败回执，禁止自动重试",
    }


def _audit_silk_moves(
    board: dict[str, Any], result: dict[str, Any], moves: list[dict[str, Any]]
) -> dict[str, Any]:
    """按归档中的可见位号、父件和字形重新计算，未指定的位号随器件移动。"""
    silk = {des: dict(pose) for des, pose in result["coupled_silk_poses"].items()}
    seen = set()
    for move in moves:
        des = move["designator"]
        if des in seen or des not in silk:
            raise ValueError(f"丝印草案包含重复或未知的可见位号 {des}")
        seen.add(des)
        pose = silk[des]
        if any(pose[key] != move[key] for key in ("attr_id", "parent_pid", "font_size", "origin")):
            raise ValueError(f"丝印草案中 {des} 的身份或字形与工程不符")
        for key, unit in (("x", "mil"), ("y", "mil"), ("angle", "deg")):
            if not math.isclose(pose[key], move[f"before_{key}_{unit}"], rel_tol=0, abs_tol=1e-9):
                raise ValueError(f"丝印草案中 {des} 的移动基线与器件位姿不符")
            pose[key] = move[f"target_{key}_{unit}"]
    return audit_silkscreen_state(board, result["final_poses"], silk)


def review_generated_layout(source: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """只读复核当次生成的完整候选，不能借此确认外部文件或授权写入。"""
    from eda_agent.local_api import check_candidate_3d

    if not plan.get("feasible") or not plan.get("draft_poses"):
        return {"status": "NO_CANDIDATE"}
    checked = _review_layout(str(source), plan)
    try:
        mechanical = check_candidate_3d(source, plan)
    except ValueError as exc:
        mechanical = dict(evidence_mode="UNKNOWN", reason=str(exc))
    return dict(status="OFFLINE", layout=checked, mechanical=mechanical)


def layout_check(
    source: str,
    draft_poses: dict[str, list[float]] | None = None,
    min_clearance_mil: float = 20.0,
    board_margin_mil: float = 15.0,
    silk_moves: list[dict[str, Any]] | None = None,
    plan_file: Path | None = None,
    manual_file: Path | None = None,
    supply_declarations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """审核归档、草案或完整计划。仅显式提供的丝印移动计入草案。"""
    plan = None
    if plan_file is not None:
        from eda_agent.circuit_composer.layout import load_layout_plan

        if any(
            value is not None
            for value in (draft_poses, silk_moves, manual_file, supply_declarations)
        ):
            raise ValueError("完整计划与局部草案不能混用")
        plan = load_layout_plan(Path(source), plan_file)
    return _review_layout(
        source,
        plan,
        draft_poses,
        min_clearance_mil,
        board_margin_mil,
        silk_moves,
        manual_file,
        supply_declarations,
    )


def _review_layout(
    source: str,
    plan: dict[str, Any] | None,
    draft_poses: dict[str, list[float]] | None = None,
    min_clearance_mil: float = 20.0,
    board_margin_mil: float = 15.0,
    silk_moves: list[dict[str, Any]] | None = None,
    manual_file: Path | None = None,
    supply_declarations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """仅在生成当次复用内存候选。外部计划仍从源工程完整重算。"""
    from eda_agent.pcb_organizer.board_channels import review_board_channels

    advisory = False
    if plan is not None:
        advisory = plan["options"].get("design_policy") == "advisory"
        if "continuation" in plan:
            return {
                **plan["after"],
                "continuation": plan["continuation"],
                "archive_sha256": plan["archive_sha256"],
                "pcb_doc_uuid": plan["pcb_doc_uuid"],
                "preflight": plan["preflight"],
                "layers_preserved": plan["layers_preserved"],
            }
        supply_declarations = plan["options"].get("supply_declarations")
        if not plan["feasible"]:
            raise ValueError("计划不可行，请先解决生成报告中的阻塞原因")
        draft_poses, silk_moves = plan["draft_poses"], plan["silk_moves"]
        min_clearance_mil = plan["options"]["min_clearance_mil"]
        board_margin_mil = plan["options"]["board_margin_mil"]
    fits = [r for r in plan["constraint_feedback"] if "fit" in r] if plan is not None else []
    poses = draft_poses or {}
    if any(not math.isfinite(v) or v < 0 for v in (min_clearance_mil, board_margin_mil)):
        raise ValueError("最小净距和板边余量必须为非负有限数")
    if any(not math.isfinite(value) for pose in poses.values() for value in pose):
        raise ValueError("布局草案坐标和角度必须为有限数")
    board = parse_layout_board(Path(source))
    if plan is not None and (
        board["archive_sha256"] != plan["archive_sha256"]
        or board["pcb_doc_uuid"] != plan["pcb_doc_uuid"]
    ):
        raise ValueError("复核期间工程摘要漂移")
    components = board["components"]
    if not components or len({part["des"] for part in components}) != len(components):
        raise ValueError("缺少器件或位号不唯一，无法按位号核验布局")
    result = evaluate_generic_layout(
        board,
        dict(poses),
        min_clearance_mil=min_clearance_mil,
        board_margin_mil=board_margin_mil,
        run_silkscreen_cleanup=True,
        preserve_input_precision=True,
        enforce_connector_edge=not advisory,
        enforce_parallel_decoupling=not advisory,
        metadata_only=True,
    )
    reasons = result["hard_failure_reasons"]
    # load_layout_plan 已从同版归档重建约束图并重算计划，复核不得另改成员位姿。
    for row in fits:
        if any(result["final_poses"][d] != poses[d] for d in row["members"]):
            reasons.append(f"模块适配复核位姿与完整计划冲突，约束序号 {row['index']}")
    if not board["outline_verified"]:
        reasons.append("未核实唯一闭合板框，无法确认越界与贴边净距")
    unverified = [part["des"] for part in components if not part["fp_verified"]]
    if unverified:
        reasons.append(f"封装几何或引用未核实，共 {len(unverified)} 件")
    moved_locked = [
        part["des"]
        for part in components
        if part["locked"]
        and part["des"] in poses
        and result["final_poses"][part["des"]] != [part["x"], part["y"], norm_angle(part["ang"])]
    ]
    if moved_locked:
        reasons.append(f"草案移动了 {len(moved_locked)} 件已锁定器件")
    if result["tight_count"]:
        reasons.append(f"封装最小净距不足 {min_clearance_mil:g} mil，共 {result['tight_count']} 对")
    silk = (
        _audit_silk_moves(board, result, silk_moves)
        if silk_moves
        else result["silkscreen_before_cleanup"]
    )
    for key, label in (
        ("inverted_count", "位号丝印方向异常"),
        ("silk_overlap_count", "位号与同层丝印或板级文字间距不足"),
        ("pad_overlap_count", "位号压焊盘"),
        ("body_occluded_count", "位号被器件遮挡"),
        ("oob_count", "位号超出板边余量"),
    ):
        if silk[key]:
            reasons.append(f"{label}，共 {silk[key]} 处")
    snapshot = plan["options"].get("manual_snapshot") if plan is not None else None
    index = (
        ManualIndex.model_validate(snapshot) if snapshot is not None else load_manuals(manual_file)
    )
    notes: dict[str, Any] = {"status": "UNKNOWN", "reason": "缺少同版图板证据"}
    from eda_agent.historical_assets.project_reader import read_layout_circuit
    from eda_agent.pcb_organizer.layout_ownership import review_ownership
    from eda_agent.pcb_organizer.layout_preflight import check_circuit
    from eda_agent.pcb_organizer.layout_preflight import reasons as circuit_reasons

    preflight: dict[str, Any] = {}
    ownership: dict[str, Any] = dict(status="UNKNOWN", conflicts=[])
    try:
        graph, members = read_layout_circuit(source)
        preflight, review, _, channel_plan = check_circuit(
            board, graph, members, index, supply_declarations=supply_declarations
        )
        reasons.extend(circuit_reasons(preflight))
        notes = layout_manual_notes(review, {})
        if channel_plan is None:
            raise ValueError("引脚存在网络冲突，请先核对原理图与 PCB")
        candidate = board
        if plan is not None and plan.get("recommended_outline"):
            candidate = dict(board, outline=plan["recommended_outline"])
        channels = review_board_channels(candidate, result["final_poses"], channel_plan)
        notes = layout_manual_notes(review, channels, candidate, result["final_poses"])
        ownership = review_ownership(graph, result["final_poses"])
    except ValueError as exc:
        # 旧归档可能只有 PCB。继续给出机械检查，不能把缺少图页当作电气通过。
        if supply_declarations is not None and not preflight:
            raise
        if not preflight:
            preflight = dict(status="BLOCKED", blockers=[dict(code="EVIDENCE", message=str(exc))])
            reasons.append(str(exc))
        channels = {"summary": {"status": "UNKNOWN", "reason": str(exc)}}
    return {
        "preflight": preflight,
        "ownership_review": ownership,
        "board_channels": channels,
        **({"module_fits": fits} if fits else {}),
        "manual_review": notes,
        "hard_passed": not reasons,
        "hard_failure_reasons": reasons,
        "archive_sha256": board["archive_sha256"],
        "pcb_doc_uuid": board["pcb_doc_uuid"],
        "outline": board["outline"],
        "outline_verified": board["outline_verified"],
        "min_clearance_mil": min_clearance_mil,
        "board_margin_mil": board_margin_mil,
        "board_string_count": len(board["board_strings"]),
        "silkscreen_audit": silk,
        "unverified_footprints": unverified,
        "moved_locked": moved_locked,
        "scope": "离线封装包围框与可见位号，接插件和并联电容仅按元数据识别。未检查走线与制造规则。",
        **{
            key: result[key]
            for key in (
                "oob_count",
                "oob_components",
                "overlap_count",
                "overlaps",
                "tight_count",
                "tight_pairs",
                "global_min_clearance_mil",
                "global_min_clearance_pair",
                "connector_edge_check",
                "parallel_decoupling_check",
                "silkscreen_before_cleanup",
            )
        },
        "silkscreen_cleanup": {
            "after_audit": result["silkscreen_cleanup"]["after_audit"],
            "silk_moves": result["silkscreen_cleanup"]["silk_moves"],
        },
    }
