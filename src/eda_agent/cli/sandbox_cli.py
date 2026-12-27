"""离线研究轨道受控 CLI 子命令组（`eda-agent sandbox ...`）。

双轨隔离边界：
- 仅提供纯只读工程发现、电路理解、网表冲突溯源、几何净距查询、假设检验、多策略搜索、
  CBB/ECO 分析、现场实验会话记录与可复现交互式演示台渲染。
- 严禁调用 SafeExecutor 写入接口、严禁触碰真实 EDA、严禁手写解析 `.epro2` 归档、严禁覆写只读采集包核心文件。
- 所有命令支持免 `--evidence` 自动发现默认研究数据包，自动配套加载 `bottom_pads.json` 与标准化 `prohibited_regions.json`。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
from math import dist
from pathlib import Path
from typing import Annotated, Any

import typer

from contracts import ModulePartitionResult, UnifiedCircuitGraph
from eda_agent.module_engine import partition_modules
from eda_agent.orchestrator.agent_tools import (
    HardwareAgentToolkit,
    candidate_to_dict,
    hypothesis_to_dict,
)
from eda_agent.orchestrator.sandbox_session import (
    SandboxSessionStore,
    bundles_to_dicts,
    context_matches,
    default_session_path,
    discover_evidence_bundles,
    load_standardized_prohibited_regions,
    resolve_evidence_dir,
    set_active_evidence_dir,
)
from eda_agent.pcb_organizer import (
    LayoutEvidence,
    load_layout_bundle,
    parse_layout_request,
    plan_layout_from_bundle,
)
from eda_agent.pcb_organizer.generic_board import (
    evaluate_generic_layout,
    export_generic_batch_move_plan,
)
from eda_agent.pcb_organizer.sandbox import (
    DEFAULT_STRATEGIES,
    LayoutStrategy,
    SandboxWorkspace,
)
from eda_agent.reports.sandbox_dashboard import (
    render_sandbox_dashboard,
    toolkit_research_context,
)

_PROTECTED_EVIDENCE_FILES = frozenset(
    {
        "graph.json",
        "capture.json",
        "baseline.epro2",
        "bottom_pads.json",
        "prohibited_regions.json",
        "partition.json",
    }
)


def _guard_writable_path(target: Path | None, evidence_dir: Path | None = None) -> None:
    """防止误将只读采集包内的核心证据文件当作 --output 或 --session 覆写。"""
    if target is None:
        return
    resolved = target.resolve()
    if resolved.name in _PROTECTED_EVIDENCE_FILES:
        if evidence_dir is None or resolved.parent == evidence_dir.resolve():
            raise typer.BadParameter(
                f"拒绝覆写受保护的只读采集证据文件：{resolved}；请输出到独立结果目录（如 .work/evidence/m4c_demo/）"
            )


def _load_toolkit(
    evidence_dir: Path | None,
    *,
    bottom_pads_file: Path | None = None,
    anchor_value: str | None = None,
) -> tuple[HardwareAgentToolkit, Path]:
    try:
        resolved_dir = resolve_evidence_dir(evidence_dir)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    graph_path = resolved_dir / "graph.json"
    capture_path = resolved_dir / "capture.json"
    if not graph_path.is_file() or not capture_path.is_file():
        raise typer.BadParameter(
            f"证据目录 {resolved_dir} 缺少 graph.json 或 capture.json，请指定有效采集包目录"
        )
    graph = UnifiedCircuitGraph.model_validate_json(graph_path.read_text(encoding="utf-8"))
    part_path = resolved_dir / "partition.json"
    if part_path.is_file():
        partition = ModulePartitionResult.model_validate_json(part_path.read_text(encoding="utf-8"))
    else:
        partition = partition_modules(graph)

    capture_raw = json.loads(capture_path.read_text(encoding="utf-8"))
    if (
        "supplement" in capture_raw
        and isinstance(capture_raw["supplement"], dict)
        and "pcb_check" in capture_raw["supplement"]
    ):
        pcb_check = capture_raw["supplement"]["pcb_check"]
    elif "pcb_check" in capture_raw:
        pcb_check = capture_raw["pcb_check"]
    else:
        pcb_check = capture_raw

    live_bottom_pads: dict[str, list[dict[str, Any]]] | None = None
    bp_path = bottom_pads_file
    if bp_path is None and (resolved_dir / "bottom_pads.json").is_file():
        bp_path = resolved_dir / "bottom_pads.json"
    if bp_path is not None and bp_path.is_file():
        bp_raw = json.loads(bp_path.read_text(encoding="utf-8"))
        live_bottom_pads = bp_raw.get("pads_by_component", bp_raw)

    # 融合 capture.json 中原理图与 PCB 补充器件元数据（确保 MPN/LCSC/电气参数不遗漏）
    comp_meta: dict[str, dict[str, Any]] = {}
    supp = capture_raw.get("supplement")
    if isinstance(supp, dict):
        for sec in ("sch", "pcb"):
            sec_raw = supp.get(sec)
            if isinstance(sec_raw, str):
                try:
                    sec_obj = json.loads(sec_raw)
                except json.JSONDecodeError:
                    continue
            elif isinstance(sec_raw, dict):
                sec_obj = sec_raw
            else:
                continue
            comps_map = sec_obj.get("components")
            if not isinstance(comps_map, dict):
                continue
            for uid_key, comp_entry in comps_map.items():
                if not isinstance(comp_entry, dict):
                    continue
                props = comp_entry.get("props")
                if not isinstance(props, dict):
                    continue
                target_bucket = comp_meta.setdefault(str(uid_key), {})
                for pk, pv in props.items():
                    if pv is not None and pv != "" and not target_bucket.get(pk):
                        target_bucket[pk] = pv

    prohibited = load_standardized_prohibited_regions(resolved_dir)
    ws = SandboxWorkspace(
        graph=graph,
        partition=partition,
        pcb_check=pcb_check,
        anchor_value=anchor_value,
        live_bottom_pads=live_bottom_pads,
        prohibited_regions=prohibited,
    )
    layout_board: dict[str, Any] | None = None
    layout_evidence: LayoutEvidence | None = None
    if (resolved_dir / "board.json").is_file() and (
        resolved_dir / "layout_evidence.json"
    ).is_file():
        try:
            layout_bundle = load_layout_bundle(resolved_dir)
        except (ValueError, OSError) as exc:
            raise typer.BadParameter(f"布局证据包无效：{exc}") from exc
        if layout_bundle.graph.graph_digest != graph.graph_digest:
            raise typer.BadParameter("布局证据包与当前统一图摘要不一致")
        layout_board = layout_bundle.board
        layout_evidence = layout_bundle.evidence
    return (
        HardwareAgentToolkit(
            ws,
            component_metadata=comp_meta,
            layout_board=layout_board,
            layout_evidence=layout_evidence,
        ),
        resolved_dir,
    )


def _emit_json(payload: Any, output: Path | None, evidence_dir: Path | None = None) -> None:
    _guard_writable_path(output, evidence_dir)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    typer.echo(text)


def _load_json_arg(raw_text: str) -> Any:
    if raw_text.startswith("@"):
        return json.loads(Path(raw_text[1:]).read_text(encoding="utf-8-sig"))
    return json.loads(raw_text)


def _parse_moves(
    tk: HardwareAgentToolkit,
    moves_json: str | None,
    delta_json: str | None,
) -> dict[str, tuple[float, float, float]]:
    if moves_json and delta_json:
        raise typer.BadParameter("--moves-json 与 --delta-json 不可同时指定")
    if moves_json:
        raw = _load_json_arg(moves_json)
        return {str(k): (float(v[0]), float(v[1]), float(v[2])) for k, v in raw.items()}
    if delta_json:
        raw = _load_json_arg(delta_json)
        moves: dict[str, tuple[float, float, float]] = {}
        for k, v in raw.items():
            uid = tk.ws._resolve_uid(str(k))
            bp = tk.ws.base_poses[uid]
            dx = float(v[0])
            dy = float(v[1])
            da = float(v[2]) if len(v) >= 3 else 0.0
            moves[str(k)] = (
                round(bp.x_mil + dx, 4),
                round(bp.y_mil + dy, 4),
                (bp.angle_deg + da) % 360,
            )
        return moves
    return {}


def _build_move_records(
    tk: HardwareAgentToolkit,
    moves: dict[str, tuple[float, float, float]],
    reason: str,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for key, (ax, ay, aa) in moves.items():
        uid = tk.ws._resolve_uid(key)
        comp = tk.ws.components[uid]
        bp = tk.ws.base_poses[uid]
        d = round(dist((bp.x_mil, bp.y_mil), (ax, ay)), 4)
        records.append(
            {
                "uid": uid,
                "designator": comp.designator,
                "group": tk.ws.owners.get(uid),
                "before": {"x_mil": bp.x_mil, "y_mil": bp.y_mil, "angle_deg": bp.angle_deg},
                "after": {"x_mil": ax, "y_mil": ay, "angle_deg": aa},
                "distance_mil": d,
                "rotated": bp.angle_deg != aa,
                "reason": reason,
            }
        )
    return records


def _should_record(record_flag: bool) -> bool:
    return record_flag or os.environ.get("EDA_AGENT_AUTO_RECORD", "").strip() in (
        "1",
        "true",
        "TRUE",
    )


def _parse_strategies(strategy_file: Path | None) -> tuple[LayoutStrategy, ...]:
    if strategy_file is None:
        return DEFAULT_STRATEGIES
    raw = json.loads(strategy_file.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else [raw]
    strategies: list[LayoutStrategy] = []
    for item in items:
        data = dict(item)
        if "extra_fixed_uids" in data:
            data["extra_fixed_uids"] = frozenset(data["extra_fixed_uids"])
        if "movable_uids" in data and data["movable_uids"] is not None:
            data["movable_uids"] = frozenset(data["movable_uids"])
        strategies.append(LayoutStrategy(**data))
    return tuple(strategies)


def create_sandbox_app() -> typer.Typer:
    """构建离线研究轨道受控子命令组。"""
    app = typer.Typer(
        name="sandbox",
        help="离线研究轨道受控工具集（工程自动发现、电路理解、假设检验、多策略搜索、会话记录与即时交互报告渲染）。",
        no_args_is_help=True,
    )

    @app.command("tools")
    def cmd_tools(
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """列出全部受控离线只读工具规格与参数说明。"""
        _emit_json([asdict(t) for t in HardwareAgentToolkit.list_tools()], output)

    @app.command("discover")
    def cmd_discover(
        select: Annotated[
            Path | None, typer.Option("--select", help="可选：将指定研究包设为当前默认活跃工程")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """自动发现工作区内全部标准离线研究包（含无布线基准、底层焊盘与标准化禁区状态）。"""
        if select is not None:
            try:
                set_active_evidence_dir(select)
            except ValueError as exc:
                raise typer.BadParameter(str(exc)) from exc
        bundles = discover_evidence_bundles()
        payload = {
            "active_default": bundles[0].evidence_dir if bundles else None,
            "bundles": bundles_to_dicts(bundles),
        }
        _emit_json(payload, output)

    @app.command("summary")
    def cmd_summary(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """读取整板摘要、焊盘口径等级、固定/可动件、同构通道配对与既有问题。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        data = tk.inspect_board_summary()
        data["evidence_dir"] = str(resolved)
        data["context"] = toolkit_research_context(tk)
        _emit_json(data, output, resolved)

    @app.command("topology")
    def cmd_topology(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        anchor: Annotated[
            str | None, typer.Option("--anchor", help="可选，按通道锚点位号过滤")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """读取通道拓扑、内部器件与焊盘级连接网络。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        _emit_json(tk.inspect_channel_topology(channel_anchor=anchor), output, resolved)

    @app.command("conflicts")
    def cmd_conflicts(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """动态溯源原理图与 PCB 网表不一致（返回局部导线分支与 PCB 实测网络证据）。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        _emit_json(tk.inspect_net_conflicts(), output, resolved)

    @app.command("inspect-parts")
    def cmd_inspect_parts(
        parts: Annotated[str, typer.Option("--parts", help="逗号分隔任意器件位号")],
        anchor: Annotated[
            str | None, typer.Option("--anchor", help="可选：相对坐标参考锚点位号")
        ] = None,
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """通用只读查询任意器件集合的完整属性、引脚网络、封装面积、内部私有网与边界网络。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        part_list = [x.strip() for x in parts.split(",") if x.strip()]
        try:
            data = tk.inspect_parts(part_list, anchor=anchor)
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        _emit_json(data, output, resolved)

    @app.command("view")
    def cmd_view(
        title: Annotated[
            str,
            typer.Option(
                "--title", help="高亮视图标题，如 电源系统CBB(14件) 或 修正版量产降本方案"
            ),
        ],
        summary: Annotated[
            str, typer.Option("--summary", help="一句话方案摘要或关键权衡说明")
        ] = "",
        focus: Annotated[str, typer.Option("--focus", help="逗号分隔聚焦/核心高亮位号（蓝）")] = "",
        delete: Annotated[str, typer.Option("--delete", help="逗号分隔拟删除位号（红）")] = "",
        replace: Annotated[
            str, typer.Option("--replace", help="逗号分隔拟替换/修改位号（黄）")
        ] = "",
        notes_json: Annotated[
            str | None, typer.Option("--notes-json", help="逐器件AI判定依据JSON或@file")
        ] = None,
        bars_json: Annotated[
            str | None, typer.Option("--bars-json", help="方案柱状图对比JSON或@file")
        ] = None,
        record: Annotated[
            bool, typer.Option("--record", help="是否写入本次现场实验会话以便刷入演示台")
        ] = False,
        intent: Annotated[str, typer.Option("--intent", help="自然语言意图说明")] = "",
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """将任意模块分析或降本方案校验核算并推送为交互式演示台 PCB 高亮视图。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        notes = _load_json_arg(notes_json) if notes_json else None
        bars = _load_json_arg(bars_json) if bars_json else None
        try:
            view_data = tk.build_highlight_view(
                title=title,
                summary=summary,
                focus=[x.strip() for x in focus.split(",") if x.strip()],
                delete=[x.strip() for x in delete.split(",") if x.strip()],
                replace=[x.strip() for x in replace.split(",") if x.strip()],
                notes=notes,
                bars=bars,
            )
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        if _should_record(record):
            sess_path = session or default_session_path()
            _guard_writable_path(sess_path, resolved)
            store = SandboxSessionStore(sess_path)
            st = view_data["stats"]
            summary_text = (
                summary
                or f"聚焦 {st['focus_count']} 件（{st['focus_full_bbox_area_mm2']} mm²）、"
                f"拟删 {st['delete_count']} 件（{st['delete_full_bbox_area_mm2']} mm² / -{st['delete_area_pct']}%）、"
                f"拟替 {st['replace_count']} 件"
            )
            store.append_experiment(
                kind="view",
                label=title,
                user_intent=intent or title,
                command=f'eda-agent sandbox view --title "{title}"'
                + (f' --focus "{focus}"' if focus else "")
                + (f' --delete "{delete}"' if delete else "")
                + (f' --replace "{replace}"' if replace else "")
                + " --record",
                evidence_dir=str(resolved),
                context=toolkit_research_context(tk),
                accepted=True,
                summary_text=summary_text,
                result=view_data,
            )
        _emit_json(view_data, output, resolved)

    @app.command("gaps")
    def cmd_gaps(
        pairs: Annotated[
            str, typer.Option("--pairs", help="逗号分隔器件对，每对格式为 位号甲:位号乙")
        ],
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        moves_json: Annotated[
            str | None, typer.Option("--moves-json", help="可选绝对位姿 JSON 或 @file")
        ] = None,
        delta_json: Annotated[
            str | None, typer.Option("--delta-json", help="可选相对位移 JSON 或 @file")
        ] = None,
        record: Annotated[
            bool, typer.Option("--record", help="是否记录到本次现场实验会话日志")
        ] = False,
        intent: Annotated[str, typer.Option("--intent", help="自然语言意图说明")] = "",
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """查询指定器件对的 fullBBox、bodyBBox 与焊盘最小净距（mil）。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        parsed_pairs: list[tuple[str, str]] = []
        for token in pairs.split(","):
            token = token.strip()
            if not token:
                continue
            parts = token.split(":")
            if len(parts) != 2:
                raise typer.BadParameter(f"器件对格式错误（应为 A:B）：{token}")
            parsed_pairs.append((parts[0].strip(), parts[1].strip()))
        moves = _parse_moves(tk, moves_json, delta_json)
        rows = tk.inspect_pair_gaps(parsed_pairs, moves or None)
        if _should_record(record):
            sess_path = session or default_session_path()
            _guard_writable_path(sess_path, resolved)
            store = SandboxSessionStore(sess_path)
            summary_line = "；".join(
                f"{r['pair']} full={r['full_bbox_gap_mil']} / pad={r['min_pad_gap_mil']} mil"
                for r in rows
            )
            store.append_experiment(
                kind="gaps",
                label=f"净距查询 ({pairs})",
                user_intent=intent or f"核验器件对 {pairs} 的包络与焊盘净距",
                command=f"eda-agent sandbox gaps --pairs {pairs}"
                + (f" --delta-json {delta_json}" if delta_json else ""),
                evidence_dir=str(resolved),
                context=toolkit_research_context(tk),
                accepted=None,
                summary_text=summary_line,
                result={"pairs": rows},
            )
        _emit_json(rows, output, resolved)

    @app.command("hypothesis")
    def cmd_hypothesis(
        label: Annotated[str, typer.Option("--label", help="本次布局假设名称或实验意图")],
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        moves_json: Annotated[
            str | None, typer.Option("--moves-json", help="绝对位姿 JSON 或 @file")
        ] = None,
        delta_json: Annotated[
            str | None, typer.Option("--delta-json", help="相对位移 JSON 或 @file")
        ] = None,
        record: Annotated[
            bool, typer.Option("--record", help="是否记录到本次现场实验会话日志")
        ] = False,
        intent: Annotated[str, typer.Option("--intent", help="自然语言需求/意图说明")] = "",
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """对大模型提出的单件/多件坐标或正交旋转假设执行确定性几何校验与焊盘级 HPWL 反馈。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        moves = _parse_moves(tk, moves_json, delta_json)
        if not moves:
            raise typer.BadParameter("必须通过 --moves-json 或 --delta-json 至少提供一件器件假设")
        res = tk.test_layout_hypothesis(label, moves)
        payload = hypothesis_to_dict(res)
        payload["context"] = toolkit_research_context(tk)
        if _should_record(record):
            sess_path = session or default_session_path()
            _guard_writable_path(sess_path, resolved)
            store = SandboxSessionStore(sess_path)
            arg_str = f"--delta-json {delta_json}" if delta_json else f"--moves-json {moves_json}"
            store.append_experiment(
                kind="hypothesis",
                label=label,
                user_intent=intent or label,
                command=f'eda-agent sandbox hypothesis --label "{label}" {arg_str}',
                evidence_dir=str(resolved),
                context=toolkit_research_context(tk),
                accepted=res.accepted,
                summary_text=res.engineering_feedback,
                result=payload,
                moves=_build_move_records(tk, moves, label),
            )
        _emit_json(payload, output, resolved)

    @app.command("optimize")
    def cmd_optimize(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        strategy_json: Annotated[
            Path | None, typer.Option("--strategy-json", help="可选自定义策略 JSON 文件")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """在真实基线上运行多套策略搜索（默认 4 套：含单网零恶化策略）并输出逐网对比矩阵。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        strategies = _parse_strategies(strategy_json)
        cands = tk.run_multi_strategy_layout(strategies)
        payload = {
            "context": toolkit_research_context(tk),
            "comparison": tk.compare_candidates(cands),
            "candidates": [candidate_to_dict(c) for c in cands],
        }
        _emit_json(payload, output, resolved)

    @app.command("cbb")
    def cmd_cbb(
        anchor: Annotated[str, typer.Option("--anchor", help="目标通道锚点位号")],
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        record: Annotated[
            bool, typer.Option("--record", help="是否记录到本次现场实验会话日志")
        ] = False,
        intent: Annotated[str, typer.Option("--intent", help="自然语言意图说明")] = "",
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """案例 B：生成指定功能通道的可复用 CBB 提取分析方案（含四级成熟度声明）。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        try:
            data = tk.plan_cbb_extraction(anchor)
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        if _should_record(record):
            sess_path = session or default_session_path()
            _guard_writable_path(sess_path, resolved)
            store = SandboxSessionStore(sess_path)
            store.append_experiment(
                kind="cbb",
                label=f"案例B·提取 {anchor} 通道 CBB",
                user_intent=intent or f"从当前工程提取 {anchor} 通道为可复用模块",
                command=f"eda-agent sandbox cbb --anchor {anchor}",
                evidence_dir=str(resolved),
                context=toolkit_research_context(tk),
                accepted=True,
                summary_text=(
                    f"提取 {data['cbb_name']}：核心 {data['core_component_count']} 件，"
                    f"私有网 {len(data['internal_private_nets'])} 条，外部端口 {len(data['external_signal_ports'])} 条"
                    "（提取方案已就绪，原生 CBB 尚未落地）"
                ),
                result=data,
            )
        _emit_json(data, output, resolved)

    @app.command("eco")
    def cmd_eco(
        keep: Annotated[str, typer.Option("--keep", help="逗号分隔需保留的通道锚点位号")],
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        record: Annotated[
            bool, typer.Option("--record", help="是否记录到本次现场实验会话日志")
        ] = False,
        intent: Annotated[str, typer.Option("--intent", help="自然语言意图说明")] = "",
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出 JSON 路径")
        ] = None,
    ) -> None:
        """案例 C：自然语言通道裁剪 ECO 影响面分析（严格校验通道锚点，零硬编码）。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        keep_list = [x.strip() for x in keep.split(",") if x.strip()]
        try:
            data = tk.plan_eco_channel_reduction(keep_list)
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        if _should_record(record):
            sess_path = session or default_session_path()
            _guard_writable_path(sess_path, resolved)
            store = SandboxSessionStore(sess_path)
            store.append_experiment(
                kind="eco",
                label=f"案例C·ECO 保留 {','.join(keep_list)}",
                user_intent=intent or f"通道裁剪改版：保留 {', '.join(keep_list)}",
                command=f"eda-agent sandbox eco --keep {keep}",
                evidence_dir=str(resolved),
                context=toolkit_research_context(tk),
                accepted=True,
                summary_text=(
                    f"保留 {data['kept_channels']}、移除 {data['removed_channels']}（共 {data['removed_component_count']} 件），"
                    f"候选退耦 {len(data['candidate_decoupling_for_review'])} 件，历史网表冲突 {len(data['preexisting_design_findings'])} 处"
                ),
                result=data,
            )
        _emit_json(data, output, resolved)

    @app.command("session")
    def cmd_session(
        clear: Annotated[bool, typer.Option("--clear", help="清空当前现场实验会话记录")] = False,
        session: Annotated[
            Path | None, typer.Option("--session", help="实验会话日志 JSON 路径")
        ] = None,
    ) -> None:
        """查看或清空本次现场 AI 自主实验会话日志。"""
        sess_path = session or default_session_path()
        _guard_writable_path(sess_path)
        store = SandboxSessionStore(sess_path)
        if clear:
            store.clear()
            _emit_json({"cleared": True, "session_path": str(store.path)}, None)
            return
        _emit_json({"session_path": str(store.path), "experiments": store.list_experiments()}, None)

    @app.command("render-demo")
    def cmd_render_demo(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        session: Annotated[
            Path | None, typer.Option("--session", help="现场实验会话日志 JSON 路径")
        ] = None,
        preset_json: Annotated[
            Path | None,
            typer.Option(
                "--preset-json", help="可选：复用同研究上下文的候选 JSON（口径不匹配自动拒绝混用）"
            ),
        ] = None,
        cbb_anchor: Annotated[
            str | None, typer.Option("--cbb-anchor", help="案例 B 显式指定展示通道")
        ] = None,
        eco_keep: Annotated[
            str | None, typer.Option("--eco-keep", help="案例 C 显式指定保留通道（逗号分隔）")
        ] = None,
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None,
            typer.Option(
                "--output",
                "-o",
                help="输出 HTML 路径（默认 .work/evidence/m4c_demo/dashboard.html）",
            ),
        ] = None,
    ) -> None:
        """一键渲染可复现单文件离线演示台（严格按当前研究上下文过滤实验并同步案例 B/C 现场结果）。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        current_ctx = toolkit_research_context(tk)
        store = SandboxSessionStore(session or default_session_path())
        preset_cands: list[dict[str, Any]] | None = None
        preset_rejected_reason: str | None = None
        if preset_json is not None and preset_json.is_file():
            raw_preset = json.loads(preset_json.read_text(encoding="utf-8"))
            if isinstance(raw_preset, dict) and isinstance(raw_preset.get("candidates"), list):
                if context_matches(raw_preset.get("context"), current_ctx):
                    preset_cands = raw_preset["candidates"]
                else:
                    preset_rejected_reason = "历史预设 JSON 缺少上下文指纹或与当前工程/焊盘口径不匹配，已拒绝混用并自动按当前口径重算"
        out_html = output or (Path.cwd() / ".work" / "evidence" / "m4c_demo" / "dashboard.html")
        _guard_writable_path(out_html, resolved)
        keep_list = [x.strip() for x in eco_keep.split(",") if x.strip()] if eco_keep else None

        # 纯只读加载已验证的真实 EDA 批量落盘回执（过滤仅构造杂乱基准的中间步骤）
        receipts: list[dict[str, Any]] = []
        m8_root = Path.cwd() / ".work" / "evidence" / "m8_batch"
        if m8_root.is_dir():
            for rec_file in sorted(m8_root.rglob("batch_execution_receipt.json")):
                try:
                    rec_raw = json.loads(rec_file.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if (
                    isinstance(rec_raw, dict)
                    and rec_raw.get("schema") == "m8_batch_execution_receipt_v1"
                    and rec_raw.get("scenario_kind") != "SCRAMBLE_BENCHMARK_SETUP"
                ):
                    receipts.append(rec_raw)
        receipts.sort(key=lambda r: str(r.get("executed_at") or ""), reverse=True)

        try:
            res = render_sandbox_dashboard(
                tk,
                out_html,
                session_experiments=store.list_experiments(),
                preset_candidates=preset_cands,
                cbb_anchor=cbb_anchor,
                eco_keep=keep_list,
                execution_receipts=receipts,
            )
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        _emit_json(
            {
                "html_path": str(res.html_path.resolve()),
                "evidence_dir": str(resolved),
                "context": res.context,
                "live_experiments_included": res.live_experiments_included,
                "skipped_mismatched_experiments": res.skipped_mismatched_experiments,
                "highlight_views_included": res.highlight_views_included,
                "execution_receipts_included": res.execution_receipts_included,
                "cbb_anchor_shown": res.cbb_anchor_shown,
                "eco_keep_shown": list(res.eco_keep_shown),
                "preset_used": preset_cands is not None,
                "preset_rejected_reason": preset_rejected_reason,
                "pad_metric_grade": tk.ws.pad_metric_grade,
            },
            None,
        )

    @app.command("export-batch-plan")
    def cmd_export_batch_plan(
        evidence: Annotated[
            Path | None, typer.Option("--evidence", help="采集包目录（省略则自动发现默认工程）")
        ] = None,
        preset_json: Annotated[
            Path | None, typer.Option("--preset-json", help="可选：从预设候选 JSON 导出指定策略")
        ] = None,
        strategy_id: Annotated[
            str | None,
            typer.Option(
                "--strategy-id", help="配合 --preset-json 使用的策略 ID（如 E_uniform_local_gap）"
            ),
        ] = None,
        delta_json: Annotated[
            str | None,
            typer.Option(
                "--delta-json", help="相对位移 JSON 或 @file.json，按位号提供横纵位移及旋转增量"
            ),
        ] = None,
        moves_json: Annotated[
            str | None,
            typer.Option(
                "--moves-json", help="绝对位姿 JSON 或 @file.json，按位号提供横纵坐标及角度"
            ),
        ] = None,
        plan_id: Annotated[str | None, typer.Option("--plan-id", help="自定义计划 ID")] = None,
        label: Annotated[
            str, typer.Option("--label", help="计划中文标题")
        ] = "离线方案批量落盘计划",
        scenario_kind: Annotated[
            str,
            typer.Option(
                "--scenario-kind", help="场景类型：LOCAL_OPTIMIZATION / SCRAMBLED_ZONE_ORGANIZE"
            ),
        ] = "LOCAL_OPTIMIZATION",
        notes: Annotated[str, typer.Option("--notes", help="补充工程说明")] = "",
        bottom_pads: Annotated[
            Path | None, typer.Option("--bottom-pads", help="可选底层焊盘回读 JSON")
        ] = None,
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="通道锚点器件值过滤，默认采用模块分区")
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出计划 JSON 路径")
        ] = None,
    ) -> None:
        """双轨桥接（纯只读）：将离线可行方案导出为供 SafeExecutor 消费的标准化批量移动计划 JSON。"""
        tk, resolved = _load_toolkit(
            evidence, bottom_pads_file=bottom_pads, anchor_value=anchor_value
        )
        by_des = {c.designator: uid for uid, c in tk.graph.components.items()}
        move_items: list[dict[str, Any]] = []

        if preset_json is not None:
            if not preset_json.is_file():
                raise typer.BadParameter(f"预设文件不存在：{preset_json}")
            raw_preset = json.loads(preset_json.read_text(encoding="utf-8"))
            cands = raw_preset.get("candidates", []) if isinstance(raw_preset, dict) else []

            def _cand_name(c: dict[str, Any]) -> str:
                st = c.get("strategy")
                if isinstance(st, dict) and st.get("name"):
                    return str(st["name"])
                return str(c.get("strategy_name") or c.get("strategy_id") or "")

            matched = [
                c
                for c in cands
                if not strategy_id
                or strategy_id == c.get("strategy_id")
                or strategy_id in _cand_name(c)
            ]
            if not matched:
                avail = [_cand_name(c) for c in cands]
                raise typer.BadParameter(
                    f"未在预设文件中找到策略 {strategy_id!r}，可用策略：{avail}"
                )
            cand = matched[0]
            if not label or label == "离线方案批量落盘计划":
                label = _cand_name(cand) or label
            for mv in cand.get("moves", []):
                uid = str(mv["uid"])
                comp = tk.graph.components[uid]
                place = tk.graph.pcb_placements[uid]
                before = mv["before"]
                after = mv["after"]
                move_items.append(
                    {
                        "unique_id": uid,
                        "primitive_id": place.primitive_id,
                        "designator": comp.designator,
                        "before_x_mil": round(float(before["x_mil"]), 4),
                        "before_y_mil": round(float(before["y_mil"]), 4),
                        "before_angle_deg": round(float(before["angle_deg"]), 4),
                        "target_x_mil": round(float(after["x_mil"]), 4),
                        "target_y_mil": round(float(after["y_mil"]), 4),
                        "target_angle_deg": round(float(after["angle_deg"]), 4),
                        "reason": str(mv.get("reason") or label),
                    }
                )
        elif delta_json or moves_json:
            raw_spec = _load_json_arg(delta_json or moves_json or "{}")
            if not isinstance(raw_spec, dict) or not raw_spec:
                raise typer.BadParameter("位姿映射必须为非空 JSON 对象")
            is_delta = bool(delta_json)
            for des, vec in raw_spec.items():
                if des not in by_des:
                    raise typer.BadParameter(f"未知器件位号：{des}")
                uid = by_des[des]
                place = tk.graph.pcb_placements[uid]
                if not isinstance(vec, list) or len(vec) not in (2, 3):
                    raise typer.BadParameter(f"器件 {des} 位姿向量格式应为 [x, y] 或 [x, y, angle]")
                dx_or_x = float(vec[0])
                dy_or_y = float(vec[1])
                da_or_a = (
                    float(vec[2])
                    if len(vec) == 3
                    else (0.0 if is_delta else float(place.angle_deg))
                )
                tx = place.x_mil + dx_or_x if is_delta else dx_or_x
                ty = place.y_mil + dy_or_y if is_delta else dy_or_y
                ta = (place.angle_deg + da_or_a) % 360.0 if is_delta else da_or_a
                move_items.append(
                    {
                        "unique_id": uid,
                        "primitive_id": place.primitive_id,
                        "designator": des,
                        "before_x_mil": round(float(place.x_mil), 4),
                        "before_y_mil": round(float(place.y_mil), 4),
                        "before_angle_deg": round(float(place.angle_deg), 4),
                        "target_x_mil": round(float(tx), 4),
                        "target_y_mil": round(float(ty), 4),
                        "target_angle_deg": round(float(ta), 4),
                        "reason": label,
                    }
                )
        else:
            raise typer.BadParameter("请指定 --preset-json、--delta-json 或 --moves-json 之一")

        if not move_items:
            raise typer.BadParameter("导出计划中移动件数为 0，拒绝生成空计划")

        canonical = {
            "plan_id": plan_id or f"m8-plan-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}",
            "label": label,
            "scenario_kind": scenario_kind,
            "source_project_uuid": tk.graph.project.project_uuid,
            "source_graph_digest": tk.graph.graph_digest,
            "moves": move_items,
            "notes": notes,
        }
        plan_digest = hashlib.sha256(
            json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        payload = {**canonical, "plan_digest": plan_digest, "move_count": len(move_items)}
        _emit_json(payload, output, resolved)

    @app.command("evaluate-layout")
    def cmd_evaluate_layout(
        board_file: Annotated[
            Path, typer.Option("--board", help="由 parse-archive 生成的标准化 board.json 路径")
        ],
        layout_json: Annotated[
            str | None,
            typer.Option(
                "--layout-json", help="布局草案 JSON 或 @file.json（省略则评估当前基线布局）"
            ),
        ] = None,
        min_clearance: Annotated[
            float, typer.Option("--min-clearance", help="封装最小净距警告阈值（mil）")
        ] = 20.0,
        board_margin: Annotated[
            float, typer.Option("--board-margin", help="距板框边缘安全净距（mil）")
        ] = 15.0,
        connector_max_edge_dist: Annotated[
            float,
            typer.Option("--connector-max-edge-dist", help="接插件距最近板边最大允许距离（mil）"),
        ] = 250.0,
        connector_edge_check: Annotated[
            bool,
            typer.Option(
                "--connector-edge-check/--no-connector-edge-check",
                help="是否强制检查接插件沿板边分布",
            ),
        ] = True,
        parallel_decoupling_check: Annotated[
            bool,
            typer.Option(
                "--parallel-decoupling-check/--no-parallel-decoupling-check",
                help="是否强制检查并联电容同侧并排（禁止头顶脚阻挡或反装交叉）",
            ),
        ] = True,
        auto_rotate: Annotated[
            bool, typer.Option("--auto-rotate", help="开启确定性正交旋转寻优（0/90/180/270°）")
        ] = False,
        fixed_rotation: Annotated[
            str | None, typer.Option("--fixed-rotation", help="禁止自动旋转的位号列表（逗号分隔）")
        ] = None,
        pin_pairs: Annotated[
            str | None,
            typer.Option("--pin-pairs", help="关键焊盘对测距清单，格式为 位号.引脚:位号.引脚"),
        ] = None,
        organize_silk: Annotated[
            bool,
            typer.Option(
                "--organize-silkscreen",
                help="运行独立自动丝印排版（统一 0°/90° 并消除重叠与压焊盘）",
            ),
        ] = False,
        export_plan: Annotated[
            Path | None,
            typer.Option(
                "--export-plan", help="可选：通过硬约束后导出标准 BatchMovePlan JSON 路径"
            ),
        ] = None,
        plan_id: Annotated[str | None, typer.Option("--plan-id", help="导出计划 ID")] = None,
        label: Annotated[
            str, typer.Option("--label", help="导出计划中文标题")
        ] = "AI通用布局与丝印整理计划",
        scenario_kind: Annotated[
            str, typer.Option("--scenario-kind", help="场景类型标识")
        ] = "BLIND_SCRATCH_LAYOUT",
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="可选：输出完整评估报告 JSON")
        ] = None,
    ) -> None:
        """通用陌生工程布局草案确定性评估：碰撞/越界检验、关键焊盘测距、美观对齐评分与独立丝印排版。"""
        if not board_file.is_file():
            raise typer.BadParameter(f"board.json 不存在：{board_file}")
        board = json.loads(board_file.read_text(encoding="utf-8"))
        draft: dict[str, Any] = {}
        if layout_json:
            parsed = _load_json_arg(layout_json)
            if not isinstance(parsed, dict):
                raise typer.BadParameter("布局草案必须为 JSON 对象 {designator: [x, y, angle]}")
            draft = parsed
        fixed_set = (
            {x.strip() for x in fixed_rotation.split(",") if x.strip()} if fixed_rotation else None
        )
        pair_list = [x.strip() for x in pin_pairs.split(",") if x.strip()] if pin_pairs else None
        try:
            ev = evaluate_generic_layout(
                board,
                draft,
                min_clearance_mil=min_clearance,
                board_margin_mil=board_margin,
                auto_rotate=auto_rotate,
                fixed_rotation_designators=fixed_set,
                run_silkscreen_cleanup=organize_silk,
                pin_distance_pairs=pair_list,
                enforce_connector_edge=connector_edge_check,
                connector_max_edge_dist_mil=connector_max_edge_dist,
                enforce_parallel_decoupling=parallel_decoupling_check,
            )
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc

        exported_digest: str | None = None
        if export_plan is not None:
            _guard_writable_path(export_plan)
            try:
                plan_payload = export_generic_batch_move_plan(
                    board,
                    ev,
                    plan_id=plan_id or f"m85-plan-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}",
                    label=label,
                    scenario_kind=scenario_kind,
                )
            except ValueError as exc:
                typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
                raise typer.Exit(code=1) from exc
            export_plan.parent.mkdir(parents=True, exist_ok=True)
            export_plan.write_text(
                json.dumps(plan_payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            exported_digest = str(plan_payload["plan_digest"])

        if output is not None:
            _guard_writable_path(output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(ev, ensure_ascii=False, indent=2), encoding="utf-8")

        compact = {
            "hard_passed": ev["hard_passed"],
            "hard_failure_reasons": ev["hard_failure_reasons"],
            "oob_count": ev["oob_count"],
            "oob_components": ev["oob_components"],
            "overlap_count": ev["overlap_count"],
            "overlaps": ev["overlaps"],
            "tight_count": ev["tight_count"],
            "tight_pairs": ev["tight_pairs"],
            "global_min_clearance_mil": ev["global_min_clearance_mil"],
            "global_min_clearance_pair": ev["global_min_clearance_pair"],
            "connector_edge_check": {
                "checked_count": ev["connector_edge_check"]["checked_count"],
                "max_allowed_mil": ev["connector_edge_check"]["max_allowed_mil"],
                "violation_count": ev["connector_edge_check"]["violation_count"],
                "passed": ev["connector_edge_check"]["passed"],
                "violations": ev["connector_edge_check"]["violations"],
            },
            "parallel_decoupling_check": ev["parallel_decoupling_check"],
            "hpwl_before_mil": ev["hpwl_before_mil"],
            "hpwl_after_mil": ev["hpwl_after_mil"],
            "hpwl_delta_mil": ev["hpwl_delta_mil"],
            "hpwl_reduction_pct": ev["hpwl_reduction_pct"],
            "worsened_net_count": ev["worsened_net_count"],
            "worsened_nets": ev["worsened_nets"],
            "pin_distances": ev["pin_distances"],
            "ratsnest_crossings_before": ev["ratsnest_crossings_before"],
            "ratsnest_crossings_after": ev["ratsnest_crossings_after"],
            "aesthetics": ev["aesthetics"],
            "silkscreen_before_cleanup": ev["silkscreen_before_cleanup"],
            "silkscreen_after_cleanup": (
                ev["silkscreen_cleanup"]["after_audit"] if ev.get("silkscreen_cleanup") else None
            ),
            "exported_plan_path": str(export_plan.resolve()) if export_plan else None,
            "exported_plan_digest": exported_digest,
        }
        _emit_json(compact, None)

    @app.command("plan-layout")
    def cmd_plan_layout(
        requirement: Annotated[str, typer.Argument(help="自然语言布局需求")],
        bundle: Annotated[
            Path,
            typer.Option(
                "--bundle",
                help="布局证据包目录（graph.json、board.json、layout_evidence.json，可选 partition.json）",
            ),
        ],
        anchor_value: Annotated[
            str | None, typer.Option("--anchor-value", help="可选：器件值锚点，覆盖自然语言解析")
        ] = None,
        interface_weight: Annotated[
            float | None, typer.Option("--interface-weight", help="接口信号网络焊盘级 HPWL 权重")
        ] = None,
        max_shift: Annotated[
            float | None, typer.Option("--max-shift", help="单件最大位移（mil）")
        ] = None,
        protect_all_nets: Annotated[
            bool,
            typer.Option(
                "--protect-all-nets/--no-protect-all-nets",
                help="是否保护全部可靠非公共信号网络的焊盘级 HPWL，默认开启",
            ),
        ] = True,
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="输出完整只读布局计划 JSON 路径")
        ] = None,
    ) -> None:
        """自然语言需求 → 只读布局计划；只读证据包，不执行真实 PCB 写入。"""
        if not bundle.is_dir():
            raise typer.BadParameter(f"布局证据包目录不存在：{bundle}")
        try:
            loaded = load_layout_bundle(bundle)
            request = parse_layout_request(
                requirement,
                loaded.graph,
                anchor_value=anchor_value,
                interface_weight=interface_weight,
                max_shift_mil=max_shift,
                protect_all_signal_nets=protect_all_nets,
            )
            outcome = plan_layout_from_bundle(loaded, request)
        except (ValueError, OSError) as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        if output is not None:
            _guard_writable_path(output, bundle)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        summary = outcome.summary()
        if output is not None:
            summary["full_plan_path"] = str(output.resolve())
        else:
            summary["full_plan_omitted"] = True
        _emit_json(summary, None)

    return app
