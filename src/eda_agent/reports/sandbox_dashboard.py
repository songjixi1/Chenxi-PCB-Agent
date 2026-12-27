"""M6/P0 可复现交互式离线演示台生成器（支持实时展示布局实验、任意模块高亮、降本方案对比与点选检视）。

设计边界：
- 纯只读渲染：仅消费 HardwareAgentToolkit、标准研究包数据与 SandboxSessionStore 记录，
  严禁导入 eda_adapter/ 或 safe_executor/，绝不触发真实 EDA 写入。
- 严格校验研究上下文指纹，杜绝不同工程或不同指标口径的预设/实验混用。
- 案例 A 现场实验严格区分：🔴 约束拒绝 / 🟡 假设被证伪 / 🟢 计算可行（具体推荐由 AI 综合说明）。
- 新增「🔍 AI 模块高亮 & 降本方案可视化」：支持蓝(聚焦)/红(拟删)/黄(拟替) PCB 着色、柱状图与点击任意器件查看连接与判定依据。
"""

from __future__ import annotations

import html
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eda_agent.orchestrator.agent_tools import HardwareAgentToolkit, candidate_to_dict
from eda_agent.orchestrator.sandbox_session import build_research_context, context_matches


@dataclass(frozen=True)
class DashboardRenderResult:
    html_path: Path
    context: dict[str, Any]
    live_experiments_included: int
    skipped_mismatched_experiments: int
    highlight_views_included: int
    cbb_anchor_shown: str | None
    eco_keep_shown: tuple[str, ...]
    execution_receipts_included: int = 0


def toolkit_research_context(tk: HardwareAgentToolkit) -> dict[str, Any]:
    return build_research_context(
        project_uuid=tk.graph.project.project_uuid,
        graph_digest=tk.graph.graph_digest,
        pad_metric_grade=tk.ws.pad_metric_grade,
        verified_pad_count=tk.ws.verified_pad_count,
        prohibited_regions_count=len(tk.ws.prohibited_regions),
    )


def _build_component_nodes(tk: HardwareAgentToolkit) -> list[dict[str, Any]]:
    palette = ["#2563eb", "#059669", "#d97706", "#7c3aed", "#0891b2", "#db2777"]
    group_of_uid: dict[str, tuple[str, str]] = {}
    for idx, grp in enumerate(tk.topology.groups):
        anc_des = tk.graph.components[grp.anchor].designator
        for u in grp.members:
            group_of_uid[u] = (anc_des, palette[idx % len(palette)])
    shared_uids = set(tk.topology.external)

    pins_by_uid: dict[str, list[dict[str, str]]] = defaultdict(list)
    for pin in tk.graph.pins.values():
        net = pin.resolved_net or pin.live_net or pin.archive_net or ""
        pins_by_uid[pin.component_unique_id].append(
            {
                "num": str(pin.pin_number or "?"),
                "name": pin.pin_name or "",
                "net": net,
            }
        )

    nodes: list[dict[str, Any]] = []
    for uid, comp in sorted(tk.graph.components.items(), key=lambda kv: kv[1].designator):
        pl = tk.graph.pcb_placements[uid]
        props = tk._merged_props(uid)
        full_mm2, body_mm2 = tk._component_areas_mm2(uid)
        role = "other"
        color = "#64748b"
        grp_label = "其他外围"
        if uid in group_of_uid:
            anc_des, color = group_of_uid[uid]
            role = "channel"
            grp_label = f"通道 {anc_des}"
        elif uid in shared_uids:
            role = "shared"
            color = "#dc2626"
            grp_label = "共享锚点"
        pin_list = sorted(pins_by_uid[uid], key=lambda x: (len(x["num"]), x["num"]))
        nets = sorted({p["net"] for p in pin_list if p["net"]})
        nodes.append(
            {
                "uid": uid,
                "des": comp.designator,
                "val": comp.value or str(props.get("Value") or ""),
                "mpn": str(props.get("Manufacturer Part") or comp.value or ""),
                "lcsc": str(props.get("Supplier Part") or ""),
                "fp": str(props.get("Supplier Footprint") or props.get("3D Model Title") or ""),
                "cls": str(props.get("JLCPCB Part Class") or ""),
                "desc": str(props.get("Description") or props.get("LCSC Part Name") or ""),
                "full_mm2": full_mm2,
                "body_mm2": body_mm2,
                "x": float(pl.x_mil),
                "y": float(pl.y_mil),
                "ang": float(pl.angle_deg),
                "side": pl.side.value,
                "role": role,
                "group": grp_label,
                "color": color,
                "nets": nets,
                "pins": pin_list,
            }
        )
    return nodes


def _normalize_live_experiment_as_view(
    exp: dict[str, Any],
    summary: dict[str, Any],
) -> dict[str, Any] | None:
    """将一条带位姿假设的现场实验记录包装为演示台可点击切换的三态视图对象。"""
    if exp.get("kind") != "hypothesis":
        return None
    res = exp.get("result") or {}
    before = res.get("before") or {}
    after = res.get("after") or {}
    disclosure = res.get("disclosure") or {
        "excluded_collisions": [],
        "unverified_clearances": [],
        "write_eligibility": "OFFLINE_EXPLORATION_ONLY",
    }
    accepted = bool(exp.get("accepted"))
    violations = list(res.get("violations") or [])
    pad_delta = float(res.get("pad_hpwl_delta_mil", 0.0))
    org_delta = float(res.get("origin_hpwl_delta_mil", 0.0))
    worsened = int(res.get("worsened_nets_count", 0))
    resolved = list(res.get("resolved_top_overlaps") or [])
    net_deltas = {
        k: float(v.get("pad_delta", 0.0))
        for k, v in (res.get("net_deltas") or {}).items()
        if isinstance(v, dict)
    }

    if not accepted:
        verdict_kind = "REJECTED"
        verdict_label = "🔴 约束拒绝"
    elif pad_delta > 1e-4:
        verdict_kind = "FALSIFIED"
        verdict_label = "🟡 假设被证伪"
    else:
        verdict_kind = "FEASIBLE"
        verdict_label = "🟢 计算可行"

    pros: list[str] = []
    cons: list[str] = []
    if verdict_kind == "REJECTED":
        cons.append("硬约束否决：" + "；".join(violations))
    elif verdict_kind == "FALSIFIED":
        if org_delta < -1e-4:
            cons.append(
                f"焊盘级反例证伪：原点看似改善 {abs(org_delta):.2f} mil，实测焊盘反而恶化 +{pad_delta:.2f} mil"
            )
        else:
            cons.append(f"目标恶化：焊盘级总 HPWL 反而增加 +{pad_delta:.2f} mil（应撤销或调整）")
    else:
        if pad_delta < -1e-4:
            pros.append(
                f"焊盘总 HPWL 缩短 {abs(pad_delta):.2f} mil（恶化信号网 {worsened}/{summary['evaluated_signal_net_count']}）"
            )
        if resolved:
            pros.append(f"消除 {len(resolved)} 对既有顶层包络重叠（{'、'.join(resolved)}）")
        if worsened == 0:
            pros.append("全部评价信号网零恶化")
        else:
            cons.append(f"有 {worsened} 条评价信号网变长")

    if not pros:
        pros.append("本次实验用于证伪或探边，记录已留痕供模型下一轮修正")
    cons.append("现场 AI 自主实验记录（OFFLINE_EXPLORATION_ONLY）")

    return {
        "is_live": True,
        "exp_id": exp.get("id", "exp"),
        "timestamp": exp.get("timestamp", ""),
        "accepted": accepted,
        "verdict_kind": verdict_kind,
        "verdict_label": verdict_label,
        "user_intent": exp.get("user_intent", ""),
        "command": exp.get("command", ""),
        "strategy": {
            "name": f"⚡ {exp.get('id', 'exp')} · {exp.get('label', '现场实验')}",
            "description": f"用户意图：{exp.get('user_intent') or exp.get('label')} | 反馈：{res.get('engineering_feedback', '')}",
        },
        "status": verdict_kind,
        "before": before,
        "after": after,
        "moves": list(exp.get("moves") or []),
        "worsened_nets_count": worsened,
        "improved_nets_count": int(res.get("improved_nets_count", 0)),
        "net_pad_deltas": net_deltas,
        "resolved_top_overlaps": resolved,
        "disclosure": disclosure,
        "pros": pros,
        "cons": cons,
        "recommendation": res.get("engineering_feedback", exp.get("summary_text", "")),
    }


def render_sandbox_dashboard(
    tk: HardwareAgentToolkit,
    output_html: Path,
    *,
    session_experiments: list[dict[str, Any]] | None = None,
    preset_candidates: list[dict[str, Any]] | None = None,
    cbb_anchor: str | None = None,
    eco_keep: list[str] | None = None,
    execution_receipts: list[dict[str, Any]] | None = None,
) -> DashboardRenderResult:
    """生成单文件离线交互演示台，融合布局实验、任意模块高亮、降本方案对比与器件点选检视。"""
    current_ctx = toolkit_research_context(tk)
    summary = tk.inspect_board_summary()
    conflicts = tk.inspect_net_conflicts()

    if preset_candidates is None:
        raw_cands = tk.run_multi_strategy_layout()
        base_candidates = [candidate_to_dict(c) for c in raw_cands]
    else:
        base_candidates = [dict(item) for item in preset_candidates]
    for item in base_candidates:
        item.setdefault("is_live", False)
        item.setdefault("accepted", True)
        item.setdefault("verdict_kind", "FEASIBLE")
        item.setdefault("verdict_label", "预设候选")

    raw_exps = list(session_experiments or [])
    matched_exps: list[dict[str, Any]] = []
    skipped_exps = 0
    for exp in raw_exps:
        if context_matches(exp.get("context"), current_ctx):
            matched_exps.append(exp)
        else:
            skipped_exps += 1

    live_views = [
        v
        for exp in matched_exps
        if (v := _normalize_live_experiment_as_view(exp, summary)) is not None
    ]
    all_candidates = [*base_candidates, *live_views]

    highlight_views = [
        {
            "exp_id": exp.get("id", "view"),
            "timestamp": exp.get("timestamp", ""),
            "command": exp.get("command", ""),
            "user_intent": exp.get("user_intent", ""),
            **(exp.get("result") or {}),
        }
        for exp in matched_exps
        if exp.get("kind") == "view" and isinstance(exp.get("result"), dict)
    ]

    anchors = [tk.graph.components[g.anchor].designator for g in tk.topology.groups]
    cbb_data: dict[str, Any] | None = None
    cbb_anchor_shown: str | None = None
    if cbb_anchor is not None:
        if cbb_anchor not in anchors:
            raise ValueError(
                f"未识别的案例 B 通道锚点：{cbb_anchor}；当前工程可用通道锚点为：{', '.join(sorted(anchors))}"
            )
        cbb_data = tk.plan_cbb_extraction(cbb_anchor)
        cbb_anchor_shown = cbb_anchor
    else:
        latest_cbb = next(
            (
                e
                for e in reversed(matched_exps)
                if e.get("kind") == "cbb"
                and e.get("accepted")
                and isinstance(e.get("result"), dict)
            ),
            None,
        )
        if latest_cbb is not None:
            cbb_data = latest_cbb["result"]
            cbb_anchor_shown = str(cbb_data.get("anchor") or "")
        elif anchors:
            cbb_data = tk.plan_cbb_extraction(anchors[0])
            cbb_anchor_shown = anchors[0]

    eco_data: dict[str, Any] | None = None
    eco_keep_shown: tuple[str, ...] = ()
    if eco_keep is not None:
        eco_data = tk.plan_eco_channel_reduction(eco_keep)
        eco_keep_shown = tuple(eco_data["kept_channels"])
    else:
        latest_eco = next(
            (
                e
                for e in reversed(matched_exps)
                if e.get("kind") == "eco"
                and e.get("accepted")
                and isinstance(e.get("result"), dict)
            ),
            None,
        )
        if latest_eco is not None:
            eco_data = latest_eco["result"]
            eco_keep_shown = tuple(eco_data.get("kept_channels") or ())
        elif len(anchors) >= 2:
            default_keep = anchors[: max(1, len(anchors) // 2)]
            if len(default_keep) < len(anchors):
                eco_data = tk.plan_eco_channel_reduction(default_keep)
                eco_keep_shown = tuple(eco_data["kept_channels"])

    outline = [
        [float(p.x_mil), float(p.y_mil)] for p in tk.graph.pcb_routing_summary.board_outline_mil
    ]
    if outline:
        xs_o = [p[0] for p in outline]
        ys_o = [p[1] for p in outline]
        bounds = [min(xs_o), min(ys_o), max(xs_o), max(ys_o)]
    else:
        xs_c = [float(p.x_mil) for p in tk.graph.pcb_placements.values()]
        ys_c = [float(p.y_mil) for p in tk.graph.pcb_placements.values()]
        bounds = [min(xs_c), min(ys_c), max(xs_c), max(ys_c)]

    prohibited_boxes = [
        [box[0] / 10000.0, box[1] / 10000.0, box[2] / 10000.0, box[3] / 10000.0]
        for box in tk.ws.prohibited_regions
    ]

    valid_for_matrix = [c for c in all_candidates if c.get("verdict_kind") != "REJECTED"]
    changed_nets = sorted(
        {k for cand in valid_for_matrix for k in (cand.get("net_pad_deltas") or {}).keys()}
    )
    base_net_hpwl = tk.ws.base_metrics.net_pad_hpwl_mil
    net_matrix_rows = [
        {
            "net": nk,
            "base": base_net_hpwl.get(nk, 0.0),
            "deltas": [
                round(float((cand.get("net_pad_deltas") or {}).get(nk, 0.0)), 2)
                for cand in valid_for_matrix
            ],
        }
        for nk in changed_nets
    ]

    receipt_items = list(execution_receipts or [])
    payload = {
        "context": current_ctx,
        "summary": summary,
        "outline": outline,
        "bounds": bounds,
        "prohibited_boxes": prohibited_boxes,
        "components": _build_component_nodes(tk),
        "preset_count": len(base_candidates),
        "candidates": all_candidates,
        "highlight_views": highlight_views,
        "execution_receipts": receipt_items,
        "matrix_labels": [c["strategy"]["name"].split("·")[0].strip() for c in valid_for_matrix],
        "net_matrix": net_matrix_rows,
        "live_experiments": matched_exps,
        "skipped_mismatched_experiments": skipped_exps,
        "conflicts": conflicts,
        "cbb": cbb_data,
        "eco": eco_data,
    }

    title_proj = html.escape(str(summary["project_name"]))
    proj_uuid = html.escape(str(summary["project_uuid"]))
    grade_badge = (
        '<span class="badge b-good">焊盘口径：VERIFIED_ALL_PADS</span>'
        if summary["pad_metric_grade"] == "VERIFIED_ALL_PADS"
        else f'<span class="badge b-bad">⚠ 指标降级：{html.escape(str(summary["pad_metric_grade"]))}</span>'
    )
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AI Hardware Agent — 现场实验即时生成交互式报告 ({title_proj})</title>
<style>
  :root {{
    --bg: #0f172a; --panel: #1e293b; --card: #0b1324; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8;
    --good: #22c55e; --warn: #f59e0b; --bad: #ef4444; --live: #a855f7;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); line-height: 1.55; }}
  header {{ padding: 18px 24px; background: linear-gradient(135deg, #0b1324, #1e293b); border-bottom: 1px solid var(--border); }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  .badges {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .badge {{ font-size: 12px; padding: 3px 10px; border-radius: 999px; font-weight: 600; border: 1px solid; }}
  .b-info {{ background: rgba(56,189,248,.12); color: #7dd3fc; border-color: rgba(56,189,248,.4); }}
  .b-warn {{ background: rgba(245,158,11,.12); color: #fcd34d; border-color: rgba(245,158,11,.4); }}
  .b-good {{ background: rgba(34,197,94,.12); color: #86efac; border-color: rgba(34,197,94,.4); }}
  .b-bad {{ background: rgba(239,68,68,.15); color: #fca5a5; border-color: rgba(239,68,68,.45); }}
  .b-live {{ background: rgba(168,85,247,.16); color: #e9d5ff; border-color: rgba(168,85,247,.5); }}
  .tabs {{ display: flex; gap: 8px; padding: 12px 24px 0; border-bottom: 1px solid var(--border); background: #131c31; flex-wrap: wrap; }}
  .tab {{ padding: 9px 16px; cursor: pointer; border: 1px solid transparent; border-bottom: none; border-radius: 8px 8px 0 0; color: var(--muted); font-weight: 600; font-size: 13px; background: transparent; }}
  .tab.active {{ background: var(--bg); color: var(--accent); border-color: var(--border); }}
  main {{ padding: 20px 24px 40px; max-width: 1500px; margin: 0 auto; }}
  .section {{ display: none; }}
  .section.active {{ display: block; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }}
  .kpi .label {{ font-size: 12px; color: var(--muted); }}
  .kpi .val {{ font-size: 19px; font-weight: 700; margin-top: 2px; }}
  .kpi .sub {{ font-size: 11px; color: var(--muted); margin-top: 4px; }}
  .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 16px; }}
  .card h2 {{ margin: 0 0 12px; font-size: 16px; color: #f8fafc; }}
  .card h3 {{ margin: 12px 0 8px; font-size: 14px; color: #cbd5e1; }}
  .grid-2 {{ display: grid; grid-template-columns: 1.35fr 1fr; gap: 16px; }}
  @media (max-width: 1080px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
  .group-label {{ font-size: 11.5px; color: var(--muted); font-weight: 700; letter-spacing: .04em; margin: 8px 0 6px; text-transform: uppercase; }}
  .cand-btns {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 8px; }}
  .cand-btn {{ padding: 7px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--card); color: var(--text); cursor: pointer; font-size: 12px; font-weight: 600; }}
  .cand-btn.active {{ border-color: var(--accent); background: rgba(56,189,248,.18); color: #e0f2fe; }}
  .cand-btn.live {{ border-color: rgba(168,85,247,.45); }}
  .cand-btn.live.active {{ border-color: #c084fc; background: rgba(168,85,247,.22); color: #f3e8ff; }}
  .cand-btn.rejected {{ border-color: rgba(239,68,68,.45); color: #fca5a5; }}
  .cand-btn.falsified {{ border-color: rgba(245,158,11,.5); color: #fcd34d; }}
  svg.pcb {{ width: 100%; height: 520px; background: #070d19; border: 1px solid var(--border); border-radius: 10px; }}
  svg.pcb .clickable {{ cursor: pointer; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ padding: 7px 9px; border-bottom: 1px solid #263449; text-align: left; vertical-align: top; }}
  th {{ color: #94a3b8; font-weight: 600; background: #141f35; position: sticky; top: 0; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .good {{ color: #4ade80; font-weight: 600; }}
  .bad {{ color: #f87171; font-weight: 600; }}
  .warn {{ color: #fbbf24; font-weight: 600; }}
  .muted {{ color: var(--muted); }}
  ul {{ margin: 6px 0; padding-left: 18px; }}
  li {{ margin: 4px 0; font-size: 13px; }}
  .disclosure-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  .box-good {{ background: rgba(34,197,94,.07); border: 1px solid rgba(34,197,94,.3); border-radius: 8px; padding: 10px 12px; }}
  .box-warn {{ background: rgba(245,158,11,.07); border: 1px solid rgba(245,158,11,.35); border-radius: 8px; padding: 10px 12px; }}
  .box-bad {{ background: rgba(239,68,68,.09); border: 1px solid rgba(239,68,68,.4); border-radius: 8px; padding: 10px 12px; }}
  .box-info {{ background: rgba(56,189,248,.08); border: 1px solid rgba(56,189,248,.35); border-radius: 8px; padding: 10px 12px; }}
  .code {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; background: #091020; padding: 6px 9px; border-radius: 6px; border: 1px solid #263449; overflow-x: auto; white-space: pre-wrap; word-break: break-all; }}
  .scroll-table {{ max-height: 360px; overflow: auto; border: 1px solid #263449; border-radius: 8px; }}
  .exp-card {{ border-left: 3px solid var(--live); background: #131e33; padding: 12px 14px; border-radius: 0 8px 8px 0; margin-bottom: 12px; }}
  .exp-card.rejected {{ border-left-color: var(--bad); }}
  .exp-card.falsified {{ border-left-color: var(--warn); }}
  .exp-card.feasible {{ border-left-color: var(--good); }}
  .bar-row {{ margin: 8px 0; }}
  .bar-head {{ display: flex; justify-content: space-between; font-size: 12.5px; margin-bottom: 3px; }}
  .bar-track {{ height: 14px; background: #0b1324; border: 1px solid #263449; border-radius: 999px; overflow: hidden; }}
  .bar-fill {{ height: 100%; border-radius: 999px; }}
  .bar-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  @media (max-width: 900px) {{ .bar-grid {{ grid-template-columns: 1fr; }} }}
  .pill-list {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0; }}
  .part-pill {{ font-size: 11.5px; padding: 2px 8px; border-radius: 6px; cursor: pointer; border: 1px solid; font-weight: 600; }}
  .p-focus {{ background: rgba(56,189,248,.16); color: #7dd3fc; border-color: rgba(56,189,248,.45); }}
  .p-del {{ background: rgba(239,68,68,.16); color: #fca5a5; border-color: rgba(239,68,68,.5); text-decoration: line-through; }}
  .p-rep {{ background: rgba(245,158,11,.16); color: #fcd34d; border-color: rgba(245,158,11,.5); }}
</style>
</head>
<body>
<header>
  <h1>AI Hardware Agent — 现场实验即时生成交互式报告</h1>
  <div class="badges">
    <span class="badge b-info">REAL_EDA_READ_ONLY</span>
    <span class="badge b-warn">DERIVED_UNROUTED_BENCHMARK</span>
    <span class="badge b-warn">OFFLINE_EXPLORATION_ONLY</span>
    {grade_badge}
    <span class="badge b-good">工程：{title_proj} ({proj_uuid})</span>
  </div>
</header>

<div class="tabs">
  <button class="tab active" data-tab="ai-views">🔍 AI 模块高亮 &amp; 降本方案可视化</button>
  <button class="tab" data-tab="real-exec">✅ 真实 EDA 落盘验收（{len(receipt_items)}）</button>
  <button class="tab" data-tab="case-a">案例 A：布局优化 &amp; 现场假设实验</button>
  <button class="tab" data-tab="live-log">⚡ 可追溯 AI 工程实验记录</button>
  <button class="tab" data-tab="case-b">案例 B：单路 CBB 提取分析</button>
  <button class="tab" data-tab="case-c">案例 C：自然语言 ECO 改版与冲突溯源</button>
</div>

<main>
  <div class="kpi-grid" id="kpi-grid"></div>

  <!-- 新增 P0 核心面板：AI 任意模块高亮与降本方案可视化 -->
  <section class="section active" id="ai-views">
    <div class="card">
      <h2>🔍 AI 跨模块理解与量产降本交互视图（点击切换方案，点击 PCB 任意器件查看网络与 AI 判定依据）</h2>
      <div class="cand-btns" id="view-btns"></div>
      <div id="view-empty" class="muted" style="display:none;font-size:13px;">
        当前会话尚未推送高亮视图。可执行 <code>eda-agent sandbox view --title "..." --focus "..." --delete "..." --replace "..." --record</code> 后运行 <code>eda-agent sandbox render-demo</code>。
      </div>
      <div id="view-main" style="display:none;">
        <p id="view-summary" class="muted" style="font-size:13px;margin:6px 0 12px;"></p>
        <div class="kpi-grid" id="view-stats-grid"></div>
        <div class="grid-2">
          <div>
            <svg class="pcb" id="view-svg"></svg>
            <div class="muted" style="font-size:12px;margin-top:8px;">
              图例：🔵 蓝 = 核心/聚焦模块 | 🔴 红(×) = 拟删除器件 | 🟡 黄 = 拟替换/修改器件 | ⚪ 灰 = 保留器件 | 红虚线框 = 标准化 PROHIBIT 禁铜区（<b>点击任意圆点查看详情</b>）
            </div>
          </div>
          <div>
            <div class="box-info" id="part-inspector">
              <b>👆 点击左侧 PCB 上任意器件（或下方标签）查看型号、全部网络连接与 AI 判定依据</b>
            </div>
            <div id="view-groups-panel" style="margin-top:12px;"></div>
          </div>
        </div>
      </div>
    </div>
    <div class="card" id="view-bars-card" style="display:none;">
      <h2>📊 多方案量化对比柱状图（BOM 器件数 &amp; 器件封装占用面积 mm²）</h2>
      <div class="bar-grid" id="view-bars-grid"></div>
    </div>
  </section>

  <!-- 案例 A -->
  <section class="section" id="case-a">
    <div class="card">
      <h2>候选方案与现场实验总览（评价口径：通道相关 {summary["evaluated_signal_net_count"]} 条可靠非公共信号网、{summary["evaluated_signal_pad_count"]} 个焊盘端点）</h2>
      <p class="muted" style="font-size:12.5px;margin-top:-6px;">
        说明：HPWL 为焊盘级半周长线长估算，不等于实际 PCB 走线长度；状态严格区分 <b>🟢 计算可行</b>、<b>🟡 假设被证伪</b> 与 <b>🔴 约束拒绝</b>（最终推荐方案由 AI 结合工程目标说明）。
      </p>
      <div class="scroll-table">
        <table id="cand-summary-table"></table>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <h2>交互式 PCB 布局与位移轨迹对比（板框 + {summary["total_components"]} 件器件 + 标准化 PROHIBIT 禁区）</h2>
        <div class="group-label">基线预设候选</div>
        <div class="cand-btns" id="preset-btns"></div>
        <div class="group-label" id="live-group-label" style="display:none;">⚡ 本次 AI 现场自主实验（点击查看轨迹与三态反馈）</div>
        <div class="cand-btns" id="live-btns"></div>
        <svg class="pcb" id="pcb-svg"></svg>
        <div class="muted" style="font-size:12px;margin-top:8px;">
          图例：蓝/绿/橙/紫 = 同构驱动通道 | 红 = 共享锚点 | 虚线红框 = 标准化 PROHIBIT 禁区 | 虚线圆 = 原位 | 实心圆+箭头 = 目标位姿
        </div>
      </div>

      <div class="card">
        <h2 id="active-cand-title">方案详情</h2>
        <p id="active-cand-desc" class="muted" style="font-size:13px;"></p>
        <div id="active-live-cmd" style="display:none;margin-bottom:10px;"></div>
        <h3>优点与局限</h3>
        <div id="active-pros-cons"></div>
        <h3>强制透明三清单（100% 动态实时计算）</h3>
        <div class="disclosure-grid" id="active-disclosure"></div>
        <h3>器件移动明细</h3>
        <div class="scroll-table" style="max-height:220px;">
          <table id="active-moves-table"></table>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>逐信号网焊盘级 HPWL 变化矩阵（单位：mil；绿 = 缩短，红 = 变长）</h2>
      <div class="scroll-table">
        <table id="net-matrix-table"></table>
      </div>
    </div>
  </section>

  <!-- M8 真实嘉立创 EDA 落盘与独立重开验收面板 -->
  <section class="section" id="real-exec">
    <div class="card">
      <h2>✅ 真实嘉立创 EDA 批量落盘 &amp; 独立新会话重开全量验收</h2>
      <p class="muted" style="font-size:13px;margin:0 0 10px;">
        下方展示 SafeExecutor 对独立工作副本的批量写入回执。请核对保存、关闭会话及在<b>全新独立 CLI 会话</b>重开导出的验收证据。
      </p>
      <div class="cand-btns" id="receipt-btns"></div>
      <div id="receipt-empty" class="muted" style="display:none;font-size:13px;">暂未发现真实 EDA 批量落盘回执。</div>
      <div id="receipt-main" style="display:none;">
        <div class="kpi-grid" id="receipt-kpi-grid"></div>
        <div class="grid-2">
          <div>
            <h3>真实落盘轨迹总览（红空心 = 写前实读位置 → 绿实心 = 独立重开实读位置）</h3>
            <svg class="pcb" id="receipt-svg" style="height:460px;"></svg>
            <div class="muted" style="font-size:12px;margin-top:8px;">
              图例：灰点 = 非目标器件（0 漂移） | 红空心圆 = 写前实读起点 | 绿实心圆 + 虚线箭头 = 独立重开实读命中终点 | 蓝线 = PCB 板框
            </div>
          </div>
          <div>
            <h3>工程身份、人工审批与归档证据链</h3>
            <div id="receipt-meta"></div>
            <h3>目标器件独立重开实读明细</h3>
            <div class="scroll-table" style="max-height:270px;">
              <table id="receipt-moves-table"></table>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- 实时日志 -->
  <section class="section" id="live-log">
    <div class="card">
      <h2>⚡ 可追溯 AI 工程实验记录（已按当前研究上下文严格过滤）</h2>
      <div id="live-log-container"></div>
    </div>
  </section>

  <!-- 案例 B -->
  <section class="section" id="case-b">
    <div class="card" id="cbb-panel"></div>
  </section>

  <!-- 案例 C -->
  <section class="section" id="case-c">
    <div class="card" id="eco-panel"></div>
    <div class="card" id="conflicts-panel"></div>
  </section>
</main>

<script>
const DATA = {safe_json};
const COMP_BY_DES = {{}};
DATA.components.forEach(c => {{ COMP_BY_DES[c.des] = c; }});

function esc(v) {{
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}}
function fmt(n, d=2) {{ return typeof n === 'number' ? n.toFixed(d) : '-'; }}
function fmtSigned(n, d=2) {{
  if (typeof n !== 'number') return '-';
  return (n > 0 ? '+' : '') + n.toFixed(d);
}}
function clsDelta(n) {{
  if (n < -1e-4) return 'good';
  if (n > 1e-4) return 'bad';
  return 'muted';
}}

const s = DATA.summary;
const kpis = [
  ['器件 / 焊盘核验', `${{s.total_components}} 件 / ${{s.verified_pad_count}}/${{s.total_pads}}`, `口径等级：${{s.pad_metric_grade}}`],
  ['信号 HPWL 评价口径', `${{s.evaluated_signal_net_count}} 条信号网`, `${{s.evaluated_signal_pad_count}} 个焊盘端点（基线 ${{fmt(s.baseline_pad_total_hpwl_mil, 3)}} mil）`],
  ['既有 fullBBox 重叠', `顶层 ${{s.baseline_top_full_bbox_overlaps}} 对 / 含底层保守框 ${{s.baseline_full_bbox_overlaps_including_unprojected}} 对`, '双口径分列披露，严禁新增或恶化'],
  ['工艺边界 & 禁区判定', `Courtyard ${{s.courtyard_bbox_count}}/${{s.total_footprints}}`, `标准化 PROHIBIT 禁区 ${{s.prohibited_regions_count}} 条（已参与焊盘禁入检查）`],
  ['AI 现场记录 & 视觉视图', `${{DATA.live_experiments.length}} 条记录 / ${{DATA.highlight_views.length}} 个高亮视图`, `网表冲突 ${{DATA.conflicts.length}} 端点（动态溯源）`],
];
document.getElementById('kpi-grid').innerHTML = kpis.map(([l, v, sub]) =>
  `<div class="kpi"><div class="label">${{esc(l)}}</div><div class="val">${{esc(v)}}</div><div class="sub">${{esc(sub)}}</div></div>`
).join('');

// ================= P0: AI 模块高亮 & 降本方案可视化 =================
let activeViewIdx = 0;
let selectedPartDes = null;

function inspectPart(des) {{
  const comp = COMP_BY_DES[des];
  if (!comp) return;
  selectedPartDes = des;
  const view = DATA.highlight_views[activeViewIdx];
  let roleTag = '<span class="badge b-info">保留器件</span>';
  if (view) {{
    if ((view.focus || []).includes(des)) roleTag = '<span class="badge b-info">🔵 核心/聚焦成员</span>';
    else if ((view.delete || []).includes(des)) roleTag = '<span class="badge b-bad">🔴 拟删除器件</span>';
    else if ((view.replace || []).includes(des)) roleTag = '<span class="badge b-warn">🟡 拟替换/修改器件</span>';
  }}
  const aiNote = (view && view.notes && view.notes[des]) ? view.notes[des] : '当前视图未附加特殊说明（点击蓝色/红色/黄色器件查看重点 AI 判定依据）。';
  const pinsHtml = (comp.pins || []).map(p =>
    `<code>${{esc(p.num)}}(${{esc(p.name)}})→${{esc(p.net || 'NC')}}</code>`
  ).join('，');
  document.getElementById('part-inspector').innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <b style="font-size:15px;color:#f8fafc;">${{esc(comp.des)}} · ${{esc(comp.mpn || comp.val || '未标注型号')}}</b>
      ${{roleTag}}
    </div>
    <div class="muted" style="font-size:12px;margin:4px 0;">
      LCSC: <code>${{esc(comp.lcsc || '-')}}</code> | 封装: <code>${{esc(comp.fp || '-')}}</code> | 库分类: <code>${{esc(comp.cls || '-')}}</code> | fullBBox 面积: <b>${{fmt(comp.full_mm2, 2)}} mm²</b> | 位姿: (${{fmt(comp.x,1)}}, ${{fmt(comp.y,1)}}, ${{comp.ang}}°, ${{esc(comp.side)}})
    </div>
    <div style="font-size:12.5px;margin:6px 0;padding:6px 8px;background:#091020;border-radius:6px;border-left:3px solid #38bdf8;">
      <b>🤖 AI 判定依据：</b>${{esc(aiNote)}}
    </div>
    <div style="font-size:12px;margin-top:6px;max-height:110px;overflow:auto;">
      <b>引脚与网络（${{(comp.pins || []).length}} 脚）：</b>${{pinsHtml || '无'}}
    </div>`;
  if (view) renderHighlightSvg(view);
}}

function renderHighlightSvg(view) {{
  const [minX, minY, maxX, maxY] = DATA.bounds;
  const pad = 160;
  const w = (maxX - minX) + pad * 2;
  const h = (maxY - minY) + pad * 2;
  const tx = x => x - minX + pad;
  const ty = y => maxY - y + pad;

  const focusSet = new Set(view.focus || []);
  const delSet = new Set(view.delete || []);
  const repSet = new Set(view.replace || []);

  let parts = [];
  if (DATA.outline.length) {{
    const polyPts = DATA.outline.map(([x, y]) => `${{tx(x)}},${{ty(y)}}`).join(' ');
    parts.push(`<polygon points="${{polyPts}}" fill="#0d182d" stroke="#38bdf8" stroke-width="10" stroke-linejoin="round" opacity="0.95"/>`);
  }}
  (DATA.prohibited_boxes || []).forEach(([x0, y0, x1, y1]) => {{
    const rx = tx(x0), ry = ty(y1), rw = x1 - x0, rh = y1 - y0;
    parts.push(`<rect x="${{rx}}" y="${{ry}}" width="${{rw}}" height="${{rh}}" fill="rgba(239,68,68,0.16)" stroke="#ef4444" stroke-width="9" stroke-dasharray="18,10"><title>标准化 PROHIBIT 禁铜区: [${{x0}}, ${{y0}}, ${{x1}}, ${{y1}}]</title></rect>`);
  }});

  // 先绘背景灰件，再绘高亮件确保遮挡层级清晰
  const ordered = [...DATA.components].sort((a, b) => {{
    const score = c => (focusSet.has(c.des) || delSet.has(c.des) || repSet.has(c.des)) ? 1 : 0;
    return score(a) - score(b);
  }});

  ordered.forEach(comp => {{
    const x0 = tx(comp.x), y0 = ty(comp.y);
    const isSel = comp.des === selectedPartDes;
    const isFocus = focusSet.has(comp.des);
    const isDel = delSet.has(comp.des);
    const isRep = repSet.has(comp.des);
    const hi = isFocus || isDel || isRep;

    let fill = '#475569', stroke = '#0f172a', r = 16, op = 0.42, sw = 3, txtCol = '#94a3b8';
    if (isFocus) {{ fill = '#38bdf8'; stroke = '#e0f2fe'; r = 28; op = 0.96; sw = 6; txtCol = '#7dd3fc'; }}
    else if (isDel) {{ fill = '#ef4444'; stroke = '#fecaca'; r = 28; op = 0.96; sw = 6; txtCol = '#fca5a5'; }}
    else if (isRep) {{ fill = '#f59e0b'; stroke = '#fef3c7'; r = 28; op = 0.96; sw = 6; txtCol = '#fcd34d'; }}
    if (isSel) {{ stroke = '#ffffff'; sw = 10; r += 6; op = 1.0; }}

    const safeDes = esc(comp.des).replace(/'/g, "\\'");
    parts.push(`<g class="clickable" onclick="inspectPart('${{safeDes}}')">`);
    if (isSel) {{
      parts.push(`<circle cx="${{x0}}" cy="${{y0}}" r="${{r + 14}}" fill="none" stroke="#ffffff" stroke-width="6" stroke-dasharray="12,8"/>`);
    }}
    parts.push(`<circle cx="${{x0}}" cy="${{y0}}" r="${{r}}" fill="${{fill}}" opacity="${{op}}" stroke="${{stroke}}" stroke-width="${{sw}}"><title>${{esc(comp.des)}} (${{esc(comp.mpn || comp.val)}}) · ${{fmt(comp.full_mm2,2)}} mm² · 点击查看详情</title></circle>`);
    if (isDel) {{
      parts.push(`<line x1="${{x0-13}}" y1="${{y0-13}}" x2="${{x0+13}}" y2="${{y0+13}}" stroke="#ffffff" stroke-width="6"/>`);
      parts.push(`<line x1="${{x0+13}}" y1="${{y0-13}}" x2="${{x0-13}}" y2="${{y0+13}}" stroke="#ffffff" stroke-width="6"/>`);
    }}
    if (hi || isSel) {{
      parts.push(`<text x="${{x0}}" y="${{y0 - r - 10}}" fill="${{txtCol}}" font-size="38" text-anchor="middle" font-weight="700">${{esc(comp.des)}}</text>`);
    }}
    parts.push(`</g>`);
  }});

  const svg = document.getElementById('view-svg');
  svg.setAttribute('viewBox', `0 0 ${{w}} ${{h}}`);
  svg.innerHTML = parts.join('');
}}

function renderBars(bars) {{
  const card = document.getElementById('view-bars-card');
  if (!bars || !bars.length) {{
    card.style.display = 'none';
    return;
  }}
  card.style.display = 'block';
  const maxCnt = Math.max(...bars.map(b => Number(b.components || 0)), 1);
  const maxArea = Math.max(...bars.map(b => Number(b.area_mm2 || 0)), 1);
  const cntHtml = `<div><h3>BOM 器件总数对比（件）</h3>` + bars.map(b => {{
    const pct = Math.min(100, (Number(b.components || 0) / maxCnt) * 100);
    const col = b.highlight ? '#22c55e' : '#38bdf8';
    return `<div class="bar-row"><div class="bar-head"><span>${{esc(b.name)}}</span><b>${{b.components}} 件 ${{b.delta_count ? `(${{esc(b.delta_count)}})` : ''}}</b></div>
      <div class="bar-track"><div class="bar-fill" style="width:${{pct}}%;background:${{col}}"></div></div></div>`;
  }}).join('') + `</div>`;
  const areaHtml = `<div><h3>器件封装总面积对比（fullBBox mm²）</h3>` + bars.map(b => {{
    const pct = Math.min(100, (Number(b.area_mm2 || 0) / maxArea) * 100);
    const col = b.highlight ? '#a855f7' : '#f59e0b';
    return `<div class="bar-row"><div class="bar-head"><span>${{esc(b.name)}}</span><b>${{fmt(Number(b.area_mm2 || 0), 1)}} mm² ${{b.delta_area ? `(${{esc(b.delta_area)}})` : ''}}</b></div>
      <div class="bar-track"><div class="bar-fill" style="width:${{pct}}%;background:${{col}}"></div></div></div>`;
  }}).join('') + `</div>`;
  document.getElementById('view-bars-grid').innerHTML = cntHtml + areaHtml;
}}

function selectHighlightView(idx) {{
  activeViewIdx = idx;
  document.querySelectorAll('#view-btns .cand-btn').forEach((b, i) => b.classList.toggle('active', i === idx));
  const v = DATA.highlight_views[idx];
  const st = v.stats || {{}};
  document.getElementById('view-summary').textContent = v.summary || v.user_intent || '';
  const statCards = [
    ['🔵 核心/聚焦器件', `${{st.focus_count || 0}} 件`, `封装面积 ${{fmt(st.focus_full_bbox_area_mm2 || 0, 2)}} mm²`],
    ['🔴 拟删除器件', `${{st.delete_count || 0}} 件`, `删除封装面积 ${{fmt(st.delete_full_bbox_area_mm2 || 0, 2)}} mm² (-${{fmt(st.delete_area_pct || 0, 1)}}%)`],
    ['🟡 拟替换/修改器件', `${{st.replace_count || 0}} 件`, `原占面积 ${{fmt(st.replace_full_bbox_area_mm2 || 0, 2)}} mm²`],
    ['预计剩余器件总数', `${{st.remaining_components_after_delete || st.board_total_components || 0}} / ${{st.board_total_components || 0}} 件`, '全由确定性工具核验自洽'],
  ];
  document.getElementById('view-stats-grid').innerHTML = statCards.map(([l, val, sub]) =>
    `<div class="kpi"><div class="label">${{esc(l)}}</div><div class="val">${{esc(val)}}</div><div class="sub">${{esc(sub)}}</div></div>`
  ).join('');

  const mkPills = (arr, cls, title) => arr && arr.length
    ? `<div class="group-label">${{title}}（${{arr.length}} 件）</div><div class="pill-list">` +
      arr.map(d => `<span class="part-pill ${{cls}}" onclick="inspectPart('${{esc(d).replace(/'/g, "\\'")}}')">${{esc(d)}}</span>`).join('') + `</div>`
    : '';
  document.getElementById('view-groups-panel').innerHTML =
    mkPills(v.focus, 'p-focus', '🔵 核心 / 聚焦器件') +
    mkPills(v.delete, 'p-del', '🔴 拟删除器件') +
    mkPills(v.replace, 'p-rep', '🟡 拟替换 / 修改器件');

  renderBars(v.bars || []);
  const firstPart = (v.focus && v.focus[0]) || (v.delete && v.delete[0]) || (v.replace && v.replace[0]) || null;
  if (firstPart) inspectPart(firstPart);
  else renderHighlightSvg(v);
}}

if (DATA.highlight_views.length) {{
  document.getElementById('view-main').style.display = 'block';
  const vBtns = document.getElementById('view-btns');
  DATA.highlight_views.forEach((v, idx) => {{
    const b = document.createElement('button');
    b.className = 'cand-btn live';
    b.textContent = `🔍 ${{v.title}}`;
    b.onclick = () => selectHighlightView(idx);
    vBtns.appendChild(b);
  }});
  selectHighlightView(DATA.highlight_views.length - 1);
}} else {{
  document.getElementById('view-empty').style.display = 'block';
  // 若无高亮视图，默认激活案例 A
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === 'case-a'));
  document.querySelectorAll('.section').forEach(s => s.classList.toggle('active', s.id === 'case-a'));
}}

// ================= 案例 A: 预设与现场布局实验 =================
const baseHpwl = s.baseline_pad_total_hpwl_mil;
const baseCons = s.baseline_relative_consistency_dev_mil;
let sumHtml = `<thead><tr>
  <th>方案 / 现场实验</th><th class="num">焊盘总 HPWL (mil)</th><th class="num">相对改善</th>
  <th class="num">恶化信号网</th><th class="num">消除顶层重叠</th><th class="num">相对一致性偏差</th>
  <th class="num">移动 / 旋转 / 总位移</th><th>状态 / 写入资格</th>
</tr></thead><tbody>
<tr>
  <td><b>当前工程原始基线</b></td>
  <td class="num">${{fmt(baseHpwl, 3)}}</td><td class="num muted">—</td>
  <td class="num muted">—</td><td class="num muted">基线 ${{s.baseline_top_full_bbox_overlaps}} 对</td>
  <td class="num">${{fmt(baseCons, 2)}}</td><td class="num muted">0 / 0 / 0</td>
  <td><span class="badge b-info">READ_ONLY_BASELINE</span></td>
</tr>`;
DATA.candidates.forEach((c, idx) => {{
  const after = c.after || {{}};
  const hpwl = typeof after.pad_total_hpwl_mil === 'number' ? after.pad_total_hpwl_mil : baseHpwl;
  const d = hpwl - baseHpwl;
  const pct = baseHpwl ? (d / baseHpwl) * 100 : 0;
  const cons = typeof after.relative_consistency_dev_mil === 'number' ? after.relative_consistency_dev_mil : baseCons;
  const cDelta = cons - baseCons;
  let statusBadge = `<span class="badge b-warn">${{esc(c.disclosure.write_eligibility)}}</span>`;
  if (c.is_live) {{
    if (c.verdict_kind === 'REJECTED') statusBadge = '<span class="badge b-bad">🔴 约束拒绝</span>';
    else if (c.verdict_kind === 'FALSIFIED') statusBadge = '<span class="badge b-warn">🟡 假设被证伪</span>';
    else statusBadge = '<span class="badge b-good">🟢 计算可行</span>';
  }}
  sumHtml += `<tr style="cursor:pointer" onclick="selectCand(${{idx}})">
    <td><b>${{esc(c.strategy.name)}}</b></td>
    <td class="num">${{fmt(hpwl, 3)}}</td>
    <td class="num ${{clsDelta(d)}}">${{fmtSigned(d, 2)}} (${{fmtSigned(pct, 2)}}%)</td>
    <td class="num ${{c.worsened_nets_count === 0 ? 'good' : 'bad'}}">${{c.worsened_nets_count}} / ${{s.evaluated_signal_net_count}}</td>
    <td class="num ${{(c.resolved_top_overlaps || []).length ? 'good' : 'muted'}}">${{(c.resolved_top_overlaps || []).length}} 对</td>
    <td class="num ${{clsDelta(cDelta)}}">${{fmt(cons, 2)}} (${{fmtSigned(cDelta, 1)}})</td>
    <td class="num">${{after.moved_count || c.moves.length}} 件 / ${{after.rotated_count || 0}} 旋 / ${{fmt(after.total_movement_mil || 0, 1)}}</td>
    <td>${{statusBadge}}</td>
  </tr>`;
}});
sumHtml += '</tbody>';
document.getElementById('cand-summary-table').innerHTML = sumHtml;

let nmHtml = `<thead><tr><th>信号网</th><th class="num">基线 (mil)</th>` +
  DATA.matrix_labels.map(lbl => `<th class="num">${{esc(lbl)}}</th>`).join('') +
  `</tr></thead><tbody>`;
DATA.net_matrix.forEach(r => {{
  nmHtml += `<tr><td><code>${{esc(r.net)}}</code></td><td class="num">${{fmt(r.base, 2)}}</td>` +
    r.deltas.map(v => `<td class="num ${{clsDelta(v)}}">${{Math.abs(v) < 0.005 ? '0.00' : fmtSigned(v, 2)}}</td>`).join('') +
    `</tr>`;
}});
nmHtml += '</tbody>';
document.getElementById('net-matrix-table').innerHTML = nmHtml;

const presetBtns = document.getElementById('preset-btns');
const liveBtns = document.getElementById('live-btns');
const allBtns = [];
let hasLive = false;
DATA.candidates.forEach((c, idx) => {{
  const b = document.createElement('button');
  let extraCls = '';
  if (c.is_live) {{
    extraCls = ' live';
    if (c.verdict_kind === 'REJECTED') extraCls += ' rejected';
    else if (c.verdict_kind === 'FALSIFIED') extraCls += ' falsified';
  }}
  b.className = 'cand-btn' + extraCls;
  b.textContent = c.strategy.name;
  b.onclick = () => selectCand(idx);
  allBtns.push(b);
  if (c.is_live) {{
    hasLive = true;
    liveBtns.appendChild(b);
  }} else {{
    presetBtns.appendChild(b);
  }}
}});
if (hasLive) {{
  document.getElementById('live-group-label').style.display = 'block';
}}

function renderSvg(cand) {{
  const [minX, minY, maxX, maxY] = DATA.bounds;
  const pad = 160;
  const w = (maxX - minX) + pad * 2;
  const h = (maxY - minY) + pad * 2;
  const tx = x => x - minX + pad;
  const ty = y => maxY - y + pad;

  const moveByUid = {{}};
  (cand.moves || []).forEach(m => {{ moveByUid[m.uid] = m; }});
  const strokeCol = cand.verdict_kind === 'REJECTED' ? '#ef4444' : (cand.verdict_kind === 'FALSIFIED' ? '#f59e0b' : '#38bdf8');

  let parts = [];
  parts.push(`<defs><marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="${{strokeCol}}"/></marker></defs>`);
  if (DATA.outline.length) {{
    const polyPts = DATA.outline.map(([x, y]) => `${{tx(x)}},${{ty(y)}}`).join(' ');
    parts.push(`<polygon points="${{polyPts}}" fill="#0d182d" stroke="#38bdf8" stroke-width="10" stroke-linejoin="round" opacity="0.95"/>`);
  }}
  (DATA.prohibited_boxes || []).forEach(([x0, y0, x1, y1]) => {{
    const rx = tx(x0), ry = ty(y1), rw = x1 - x0, rh = y1 - y0;
    parts.push(`<rect x="${{rx}}" y="${{ry}}" width="${{rw}}" height="${{rh}}" fill="rgba(239,68,68,0.14)" stroke="#ef4444" stroke-width="8" stroke-dasharray="18,10"><title>标准化 PROHIBIT 禁区: [${{x0}}, ${{y0}}, ${{x1}}, ${{y1}}]</title></rect>`);
  }});

  DATA.components.forEach(comp => {{
    const m = moveByUid[comp.uid];
    const x0 = tx(comp.x), y0 = ty(comp.y);
    if (!m) {{
      const r = comp.role === 'shared' ? 32 : (comp.role === 'channel' ? 24 : 15);
      const op = comp.role === 'other' ? 0.45 : 0.88;
      parts.push(`<circle cx="${{x0}}" cy="${{y0}}" r="${{r}}" fill="${{comp.color}}" opacity="${{op}}" stroke="${{comp.side === 'Bottom' ? '#facc15' : '#0f172a'}}" stroke-width="${{comp.side === 'Bottom' ? 6 : 3}}"><title>${{esc(comp.des)}} (${{esc(comp.mpn || comp.val)}}) [${{esc(comp.side)}}] ${{esc(comp.group)}}</title></circle>`);
      if (comp.role !== 'other') {{
        parts.push(`<text x="${{x0}}" y="${{y0 - r - 8}}" fill="#cbd5e1" font-size="36" text-anchor="middle" font-weight="600">${{esc(comp.des)}}</text>`);
      }}
    }}
  }});

  (cand.moves || []).forEach(m => {{
    const comp = DATA.components.find(c => c.uid === m.uid) || {{color: '#38bdf8'}};
    const x0 = tx(m.before.x_mil), y0 = ty(m.before.y_mil);
    const x1 = tx(m.after.x_mil), y1 = ty(m.after.y_mil);
    parts.push(`<circle cx="${{x0}}" cy="${{y0}}" r="24" fill="none" stroke="${{comp.color}}" stroke-width="6" stroke-dasharray="10,6" opacity="0.8"/>`);
    parts.push(`<line x1="${{x0}}" y1="${{y0}}" x2="${{x1}}" y2="${{y1}}" stroke="${{strokeCol}}" stroke-width="8" marker-end="url(#arr)"/>`);
    parts.push(`<circle cx="${{x1}}" cy="${{y1}}" r="28" fill="${{comp.color}}" stroke="${{cand.verdict_kind === 'REJECTED' ? '#ef4444' : '#ffffff'}}" stroke-width="6"><title>${{esc(m.designator)}}: (${{m.before.x_mil}},${{m.before.y_mil}}) -> (${{m.after.x_mil}},${{m.after.y_mil}}), 位移 ${{m.distance_mil}} mil</title></circle>`);
    parts.push(`<text x="${{x1}}" y="${{y1 - 36}}" fill="${{strokeCol}}" font-size="40" text-anchor="middle" font-weight="700">${{esc(m.designator)}}</text>`);
  }});

  const svg = document.getElementById('pcb-svg');
  svg.setAttribute('viewBox', `0 0 ${{w}} ${{h}}`);
  svg.innerHTML = parts.join('');
}}

function selectCand(idx) {{
  allBtns.forEach((b, i) => b.classList.toggle('active', i === idx));
  const c = DATA.candidates[idx];
  renderSvg(c);
  document.getElementById('active-cand-title').textContent = c.strategy.name;
  document.getElementById('active-cand-desc').textContent = c.strategy.description + (c.recommendation ? ' — ' + c.recommendation : '');
  const cmdBox = document.getElementById('active-live-cmd');
  if (c.is_live && c.command) {{
    cmdBox.style.display = 'block';
    cmdBox.innerHTML = `<div class="code">$ ${{esc(c.command)}}</div>`;
  }} else {{
    cmdBox.style.display = 'none';
  }}
  document.getElementById('active-pros-cons').innerHTML = `
    <ul>${{(c.pros || []).map(p => `<li class="good">✓ ${{esc(p)}}</li>`).join('')}}</ul>
    <ul>${{(c.cons || []).map(x => `<li class="${{c.verdict_kind === 'REJECTED' ? 'bad' : 'warn'}}">△ ${{esc(x)}}</li>`).join('')}}</ul>`;
  const leftBoxCls = c.verdict_kind === 'REJECTED' ? 'box-bad' : 'box-good';
  const leftTitle = c.verdict_kind === 'REJECTED' ? '硬约束违规定位' : '已排除碰撞';
  document.getElementById('active-disclosure').innerHTML = `
    <div class="${{leftBoxCls}}"><b>${{leftTitle}}</b><ul>${{(c.disclosure.excluded_collisions || []).map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul></div>
    <div class="box-warn"><b>未验证净距（${{esc(c.disclosure.write_eligibility)}}）</b><ul>${{(c.disclosure.unverified_clearances || []).map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul></div>`;
  let mv = `<thead><tr><th>位号</th><th class="num">原始 (X, Y, 角)</th><th class="num">目标 (X, Y, 角)</th><th class="num">ΔX, ΔY</th><th class="num">位移 (mil)</th></tr></thead><tbody>`;
  (c.moves || []).forEach(m => {{
    const dx = m.after.x_mil - m.before.x_mil;
    const dy = m.after.y_mil - m.before.y_mil;
    mv += `<tr><td><b>${{esc(m.designator)}}</b></td>
      <td class="num">(${{fmt(m.before.x_mil,1)}}, ${{fmt(m.before.y_mil,1)}}, ${{m.before.angle_deg}}°)</td>
      <td class="num">(${{fmt(m.after.x_mil,1)}}, ${{fmt(m.after.y_mil,1)}}, ${{m.after.angle_deg}}°)</td>
      <td class="num">${{fmtSigned(dx,1)}}, ${{fmtSigned(dy,1)}}</td>
      <td class="num">${{fmt(m.distance_mil,2)}}</td></tr>`;
  }});
  mv += '</tbody>';
  document.getElementById('active-moves-table').innerHTML = mv;
}}
if (DATA.candidates.length) {{
  let defIdx = DATA.candidates.length - 1;
  for (let i = DATA.candidates.length - 1; i >= DATA.preset_count; i--) {{
    if (DATA.candidates[i].verdict_kind === 'FEASIBLE') {{ defIdx = i; break; }}
  }}
  selectCand(defIdx);
}}

// ================= 实时日志、案例 B、案例 C =================
const logContainer = document.getElementById('live-log-container');
if (!DATA.live_experiments.length) {{
  logContainer.innerHTML = `<p class="muted">当前研究上下文尚无匹配实验记录（已隔离不匹配记录 ${{DATA.skipped_mismatched_experiments}} 条）。</p>`;
}} else {{
  logContainer.innerHTML = DATA.live_experiments.map(exp => {{
    let cls = '';
    let badge = '<span class="badge b-info">分析查询</span>';
    if (exp.kind === 'hypothesis') {{
      const padD = exp.result && typeof exp.result.pad_hpwl_delta_mil === 'number' ? exp.result.pad_hpwl_delta_mil : 0;
      if (exp.accepted === false) {{ cls = 'rejected'; badge = '<span class="badge b-bad">🔴 约束拒绝</span>'; }}
      else if (padD > 1e-4) {{ cls = 'falsified'; badge = '<span class="badge b-warn">🟡 假设被证伪</span>'; }}
      else {{ cls = 'feasible'; badge = '<span class="badge b-good">🟢 计算可行</span>'; }}
    }} else if (exp.kind === 'view') {{
      cls = 'feasible'; badge = '<span class="badge b-live">🔍 可视化视图</span>';
    }} else if (exp.accepted === true) {{
      cls = 'feasible'; badge = '<span class="badge b-good">🟢 分析完成</span>';
    }}
    return `<div class="exp-card ${{cls}}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <h3 style="margin:0;color:#e9d5ff;">${{esc(exp.id)}} · [${{esc(exp.kind)}}] ${{esc(exp.label)}}</h3>
        <div>${{badge}} <span class="muted" style="font-size:11.5px;margin-left:6px;">${{esc(exp.timestamp)}}</span></div>
      </div>
      <p class="muted" style="font-size:13px;margin:6px 0;"><b>自然语言需求 / 意图：</b>${{esc(exp.user_intent || '-')}}</p>
      <div class="code">$ ${{esc(exp.command)}}</div>
      <p style="font-size:13px;margin:8px 0 0;"><b>确定性工具反馈：</b>${{esc(exp.summary_text)}}</p>
    </div>`;
  }}).join('');
}}

if (DATA.cbb) {{
  const cbb = DATA.cbb;
  const st = cbb.maturity_stages;
  document.getElementById('cbb-panel').innerHTML = `
    <h2>案例 B：${{esc(cbb.cbb_name)}}（当前展示通道：${{esc(cbb.anchor)}}）</h2>
    <div class="badges" style="margin-bottom:12px;">
      <span class="badge b-good">1. 模块自动识别：${{st.module_identified ? '已完成' : '未完成'}}</span>
      <span class="badge b-good">2. 提取分析方案：${{st.extraction_plan_ready ? '已就绪' : '未就绪'}}</span>
      <span class="badge b-warn">3. 原生 CBB 文件生成：${{st.native_cbb_generated ? '已完成' : '尚未落地'}}</span>
      <span class="badge b-warn">4. 目标工程复用复验：${{st.target_reuse_verified ? '已完成' : '尚未落地'}}</span>
    </div>
    <h3>核心成员与相对锚点位姿</h3>
    <table><thead><tr><th>位号</th><th>器件值</th><th>板面 / 通孔</th><th>角度</th><th>相对锚点 (X, Y) mil</th><th>角色</th></tr></thead><tbody>
      ${{cbb.core_components.map(m => `<tr><td><b>${{esc(m.designator)}}</b></td><td>${{esc(m.value || '-')}}</td><td>${{esc(m.side)}} / ${{m.through_hole ? '通孔' : '贴片'}}</td><td>${{m.angle_deg}}°</td><td>(${{m.relative_to_anchor_mil[0]}}, ${{m.relative_to_anchor_mil[1]}})</td><td>${{esc(m.role)}}</td></tr>`).join('')}}
    </tbody></table>
    <h3>端口分类</h3>
    <table><thead><tr><th>端口名</th><th>分类</th><th>模块内部端点</th><th>宿主外部端点 / 说明</th></tr></thead><tbody>
      ${{cbb.external_signal_ports.map(p => `<tr><td><code>${{esc(p.port_name)}}</code></td><td>外部信号端口</td><td>${{esc(p.internal_endpoints.join(', '))}}</td><td>${{esc(p.host_external_peers.join(', '))}}</td></tr>`).join('')}}
      ${{cbb.power_ground_ports.map(p => `<tr><td><code>${{esc(p.port_name)}}</code></td><td>共享电源/地</td><td>${{esc(p.internal_pins.join(', '))}}</td><td>${{esc(p.note)}}</td></tr>`).join('')}}
    </tbody></table>`;
}}

if (DATA.eco) {{
  const eco = DATA.eco;
  document.getElementById('eco-panel').innerHTML = `
    <h2>案例 C：${{esc(eco.eco_title)}}</h2>
    <p class="muted" style="font-size:13px;">保留通道：<b>${{esc(eco.kept_channels.join(', '))}}</b> | 待移除通道：<b>${{esc(eco.removed_channels.join(', '))}}</b>（共 ${{eco.removed_component_count}} 件） | <span class="badge b-warn">${{esc(eco.execution_status)}}</span></p>
    <h3>动态释放的共享器件引脚</h3>
    <table><thead><tr><th>共享器件</th><th>释放引脚明细</th></tr></thead><tbody>
      ${{Object.entries(eco.freed_host_pins).map(([h, pins]) => `<tr><td><b>${{esc(h)}}</b>（${{pins.length}} 引脚）</td><td>${{pins.map(p => `<code>${{esc(p.pin_number)}}(${{esc(p.pin_name)}}) ← ${{esc(p.net)}}</code>`).join('，')}}</td></tr>`).join('')}}
    </tbody></table>
    <h3>动态检出的周边候选电源退耦器件（400 mil 范围，零硬编码）</h3>
    <table><thead><tr><th>位号</th><th>器件值</th><th>挂载公共网络</th><th class="num">距被删通道锚点距离 (mil)</th></tr></thead><tbody>
      ${{eco.candidate_decoupling_for_review.map(d => `<tr><td><b>${{esc(d.designator)}}</b></td><td>${{esc(d.value || '-')}}</td><td>${{esc(d.nets.join(', '))}}</td><td class="num">${{fmt(d.min_distance_to_removed_anchor_mil, 2)}}</td></tr>`).join('')}}
    </tbody></table>`;
}}

document.getElementById('conflicts-panel').innerHTML = `
  <h2>历史网表不一致动态溯源（100% 图数据驱动）</h2>
  <table><thead><tr><th>端点</th><th>分类</th><th>原理图侧网络</th><th>PCB 侧网络与同网焊盘</th><th>原理图局部导线分支证据</th></tr></thead><tbody>
    ${{DATA.conflicts.map(f => `<tr>
      <td><b>${{esc(f.endpoint)}}</b></td><td><code>${{esc(f.classification)}}</code></td><td><code>${{esc(f.schematic_net)}}</code></td>
      <td><code>${{esc(f.pcb_net)}}</code>（${{esc((f.pcb_net_peers || []).join(', '))}}）</td>
      <td>${{(f.schematic_local_wires || []).map(w => `页 <code>${{esc(w.page_doc_uuid)}}</code> 导线 <code>${{esc(w.wire_id)}}</code> 连通：${{esc(w.connected_pins.join(', '))}}`).join('<br/>')}}</td>
    </tr>`).join('')}}
  </tbody></table>`;

// ================= M8: 真实 EDA 落盘与独立重开验收渲染 =================
let activeReceiptIdx = 0;

function drawReceiptSvg(rec) {{
  const svg = document.getElementById('receipt-svg');
  const v = rec.verification || {{}};
  const details = v.moved_details || [];
  const movedMap = {{}};
  details.forEach(d => {{ movedMap[d.unique_id] = d; }});

  let minX = DATA.bounds[0], minY = DATA.bounds[1], maxX = DATA.bounds[2], maxY = DATA.bounds[3];
  details.forEach(d => {{
    for (const pt of [d.before, d.reopened_actual]) {{
      if (pt && pt.length >= 2) {{
        minX = Math.min(minX, pt[0]); maxX = Math.max(maxX, pt[0]);
        minY = Math.min(minY, pt[1]); maxY = Math.max(maxY, pt[1]);
      }}
    }}
  }});
  const pad = 160;
  const x0 = minX - pad, x1 = maxX + pad, y0 = minY - pad, y1 = maxY + pad;
  const W = Math.max(100, x1 - x0), H = Math.max(100, y1 - y0);
  svg.setAttribute('viewBox', `0 0 ${{W}} ${{H}}`);
  const tx = x => x - x0;
  const ty = y => y1 - y;

  let parts = [];
  parts.push(`<defs><marker id="arr-real" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#22c55e"/></marker></defs>`);
  if (DATA.outline.length) {{
    const pts = DATA.outline.map(p => `${{tx(p[0]).toFixed(1)}},${{ty(p[1]).toFixed(1)}}`).join(' ');
    parts.push(`<polygon points="${{pts}}" fill="rgba(15,23,42,.55)" stroke="#38bdf8" stroke-width="10" stroke-linejoin="round"/>`);
  }}
  (DATA.prohibited_boxes || []).forEach(b => {{
    const rx = tx(b[0]), ry = ty(b[3]);
    parts.push(`<rect x="${{rx.toFixed(1)}}" y="${{ry.toFixed(1)}}" width="${{(b[2]-b[0]).toFixed(1)}}" height="${{(b[3]-b[1]).toFixed(1)}}" fill="rgba(239,68,68,.12)" stroke="#ef4444" stroke-width="6" stroke-dasharray="14 8"/>`);
  }});

  // 非目标器件（纹丝不动）
  DATA.components.forEach(c => {{
    if (movedMap[c.uid]) return;
    parts.push(`<circle cx="${{tx(c.x).toFixed(1)}}" cy="${{ty(c.y).toFixed(1)}}" r="15" fill="#475569" opacity="0.55"><title>${{esc(c.des)}} (非目标 · 0 漂移)</title></circle>`);
  }});

  // 目标器件轨迹：写前实读 -> 重开实读
  details.forEach(d => {{
    const bx = tx(d.before[0]), by = ty(d.before[1]);
    const ax = tx(d.reopened_actual[0]), ay = ty(d.reopened_actual[1]);
    parts.push(`<line x1="${{bx.toFixed(1)}}" y1="${{by.toFixed(1)}}" x2="${{ax.toFixed(1)}}" y2="${{ay.toFixed(1)}}" stroke="#22c55e" stroke-width="8" stroke-dasharray="18 10" opacity="0.82" marker-end="url(#arr-real)"/>`);
    parts.push(`<circle cx="${{bx.toFixed(1)}}" cy="${{by.toFixed(1)}}" r="22" fill="none" stroke="#ef4444" stroke-width="8" opacity="0.9"><title>${{esc(d.designator)}} 写前 (${{d.before[0]}}, ${{d.before[1]}})</title></circle>`);
    parts.push(`<circle cx="${{ax.toFixed(1)}}" cy="${{ay.toFixed(1)}}" r="26" fill="#22c55e" stroke="#ffffff" stroke-width="6"><title>${{esc(d.designator)}} 重开实读 (${{d.reopened_actual[0]}}, ${{d.reopened_actual[1]}}) 位移 ${{d.distance_mil}} mil</title></circle>`);
    parts.push(`<text x="${{(ax + 30).toFixed(1)}}" y="${{(ay - 22).toFixed(1)}}" fill="#dcfce7" font-size="42" font-weight="700">${{esc(d.designator)}}</text>`);
  }});
  svg.innerHTML = parts.join('');
}}

function renderRealReceipt(idx) {{
  const list = DATA.execution_receipts || [];
  if (!list.length) {{
    document.getElementById('receipt-empty').style.display = 'block';
    document.getElementById('receipt-main').style.display = 'none';
    return;
  }}
  activeReceiptIdx = idx;
  document.getElementById('receipt-empty').style.display = 'none';
  document.getElementById('receipt-main').style.display = 'block';

  document.getElementById('receipt-btns').innerHTML = list.map((r, i) => `
    <button class="cand-btn ${{i === idx ? 'active' : ''}}" onclick="renderRealReceipt(${{i}})">
      ✅ ${{esc(r.label || r.plan_id)}}（${{(r.verification || {{}}).target_hits || 0}} 件）
    </button>
  `).join('');

  const rec = list[idx];
  const v = rec.verification || {{}};
  const copy = rec.copy_ref || {{}};
  const apr = rec.approval || {{}};
  const ok = rec.verdict === 'COMPLETED_VERIFIED_REOPENED';

  document.getElementById('receipt-kpi-grid').innerHTML = [
    ['独立重开裁决', ok ? '✅ COMPLETED_VERIFIED_REOPENED' : rec.verdict, `执行时间：${{rec.executed_at || '-'}}`],
    ['目标器件命中', `${{v.target_hits}} / ${{v.target_count}}`, '独立新会话重开实读误差 ≤ 0.05 mil'],
    ['非目标器件零漂移', `${{v.non_target_checked}} / ${{v.non_target_checked}}`, `漂移件数：${{(v.non_target_drifts || []).length}}`],
    ['全板焊盘网络稳定', `${{v.pad_net_unchanged_count}} / ${{v.pad_count_reopened}}`, `网络变化：${{(v.pad_net_diffs || []).length}} 处`],
  ].map(([l, val, sub]) => `<div class="kpi"><div class="label">${{esc(l)}}</div><div class="val" style="font-size:16px;">${{esc(val)}}</div><div class="sub">${{esc(sub)}}</div></div>`).join('');

  document.getElementById('receipt-meta').innerHTML = `
    <div class="box-good" style="font-size:12.5px;line-height:1.7;margin-bottom:10px;">
      <div><b>独立副本名称：</b>${{esc(copy.friendly_name || '-')}}</div>
      <div><b>新副本 UUID：</b><code>${{esc(copy.project_uuid || '-')}}</code>（源工程 <code>${{esc(copy.source_project_uuid || '-')}}</code> 只读未触碰）</div>
      <div><b>场景口径：</b><code>${{esc(rec.scenario_kind || '-')}}</code> | <b>计划摘要：</b><code>${{esc((rec.plan_digest || '').slice(0, 20))}}…</code></div>
      <div><b>人工审批：</b><code>${{esc(apr.approver || '-')}}</code>（一次性令牌 <code>${{esc(apr.approval_id || '-')}}</code>）</div>
      <div><b>归档 SHA-256：</b>写前 <code>${{esc((rec.before_archive_sha256 || '').slice(0, 16))}}…</code> → 重开 <code>${{esc((rec.reopened_archive_sha256 || '').slice(0, 16))}}…</code></div>
    </div>`;

  const rows = (v.moved_details || []).map(d => `<tr>
    <td><b>${{esc(d.designator)}}</b></td>
    <td class="num">(${{fmt(d.before[0], 1)}}, ${{fmt(d.before[1], 1)}})</td>
    <td class="num">(${{fmt(d.reopened_actual[0], 1)}}, ${{fmt(d.reopened_actual[1], 1)}})</td>
    <td class="num">${{fmt(d.distance_mil, 2)}}</td>
    <td>${{d.hit ? '<span class="badge b-good">✅ 命中</span>' : '<span class="badge b-bad">❌ 未命中</span>'}}</td>
  </tr>`).join('');
  document.getElementById('receipt-moves-table').innerHTML = `<thead><tr><th>位号</th><th class="num">写前实读 (mil)</th><th class="num">重开实读 (mil)</th><th class="num">位移 (mil)</th><th>状态</th></tr></thead><tbody>${{rows}}</tbody>`;

  drawReceiptSvg(rec);
}}
renderRealReceipt(0);

document.querySelectorAll('.tab').forEach(btn => {{
  btn.onclick = () => {{
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.section').forEach(s => s.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById(btn.dataset.tab).classList.add('active');
  }};
}});
</script>
</body>
</html>
"""

    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html_doc, encoding="utf-8")
    return DashboardRenderResult(
        html_path=output_html,
        context=current_ctx,
        live_experiments_included=len(matched_exps),
        skipped_mismatched_experiments=skipped_exps,
        highlight_views_included=len(highlight_views),
        cbb_anchor_shown=cbb_anchor_shown,
        eco_keep_shown=eco_keep_shown,
        execution_receipts_included=len(receipt_items),
    )
