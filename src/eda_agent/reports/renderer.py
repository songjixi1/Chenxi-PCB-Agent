"""单文件离线 HTML 与结构化 JSON 证据报告渲染器（只读契约原样展示，严格分离证据与 AI 建议）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jinja2 import Environment, select_autoescape
from markupsafe import Markup

from contracts import (
    SCHEMA_VERSION,
    AISuggestion,
    CBBReusePlan,
    ECOPlan,
    ExecutionPlan,
    ExecutionReceipt,
    GraphDiffReport,
    ModulePartitionResult,
    PCBOrganizePlan,
    PreflightReport,
    UnifiedCircuitGraph,
)

from .svg import render_pcb_layout_svg

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{{ title }}</title>
<style>
  body { font-family: "Microsoft YaHei", "Segoe UI", system-ui, sans-serif; margin: 0; padding: 24px; background: #f1f5f9; color: #0f172a; line-height: 1.5; }
  .container { max-width: 1120px; margin: 0 auto; }
  .card { background: #ffffff; border: 1px solid #cbd5e1; border-radius: 10px; padding: 18px 22px; margin-bottom: 18px; }
  h1 { margin: 0 0 8px 0; font-size: 22px; }
  h2 { margin: 0 0 12px 0; font-size: 16px; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; }
  .meta { color: #475569; font-size: 13px; }
  .badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; background: #e2e8f0; color: #0f172a; }
  .badge-COMPLETED { background: #dcfce7; color: #166534; }
  .badge-COMPENSATED { background: #fef9c3; color: #854d0e; }
  .badge-REJECTED, .badge-FAILED_SAFE, .badge-VERIFY_FAILED, .badge-PARTIAL_FAILURE, .badge-MANUAL_REVIEW, .badge-TIMEOUT_UNKNOWN { background: #fee2e2; color: #991b1b; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
  .kv { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 10px 12px; font-size: 13px; }
  .kv strong { display: block; color: #475569; font-size: 12px; margin-bottom: 2px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }
  th, td { border: 1px solid #e2e8f0; padding: 7px 10px; text-align: left; vertical-align: top; }
  th { background: #f8fafc; color: #334155; }
  .split { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; }
  .ai-panel { background: #fffbeb; border: 1px solid #fde68a; border-radius: 10px; padding: 16px; }
  .warn-box { background: #fefce8; border-left: 4px solid #eab308; padding: 10px 14px; font-size: 13px; margin: 8px 0; }
  .banner-mock { background: #fff7ed; border: 1px solid #fdba74; border-left: 5px solid #ea580c; color: #9a3412; border-radius: 8px; padding: 12px 16px; margin-bottom: 16px; font-size: 13px; }
  .banner-real { background: #f0fdf4; border: 1px solid #86efac; border-left: 5px solid #16a34a; color: #166534; border-radius: 8px; padding: 12px 16px; margin-bottom: 16px; font-size: 13px; }
  .svg-wrap { overflow-x: auto; text-align: center; }
  code { background: #f1f5f9; padding: 1px 4px; border-radius: 4px; font-size: 12px; }
</style>
</head>
<body>
<div class="container">
  <div class="card">
    <h1>{{ title }}</h1>
    <div class="meta">
      契约版本：<code>{{ schema_version }}</code> | 验证模式：<code>{{ verification_mode }}</code>
      {% if graph %} | 工程：<strong>{{ graph.project.project_name }}</strong> (<code>{{ graph.project.project_uuid }}</code>) | 角色：<code>{{ graph.project.project_role.value }}</code>{% endif %}
    </div>
  </div>

  {% if is_mock_verification %}
  <div class="banner-mock">
    <strong>离线模拟验证声明（MOCK_SIMULATION）：</strong>本报告由离线合成数据或 <code>MockSafeExecutor</code> 生成，仅用于算法、契约与状态机逻辑验证，<strong>不代表真实嘉立创 EDA 4.1.128 客户端已执行通过</strong>。
  </div>
  {% else %}
  <div class="banner-real">
    <strong>真实隔离副本验证（REAL_EDA_ISOLATED_COPY）：</strong>请结合下方安全执行器回执、重开读回差异与原生 DRC 证据独立核对。
  </div>
  {% endif %}

  {% if receipt %}
  <div class="card">
    <h2>一、安全执行器最终判定（原样展示，报告层不改判）</h2>
    <div class="grid">
      <div class="kv"><strong>回执 ID</strong><code>{{ receipt.receipt_id }}</code></div>
      <div class="kv"><strong>最终状态 (ExecutionStatus)</strong><span class="badge badge-{{ receipt.status.value }}">{{ receipt.status.value }}</span></div>
      <div class="kv"><strong>运行阶段 (ExecutionPhase)</strong><code>{{ receipt.phase.value }}</code></div>
      <div class="kv"><strong>源计划规范哈希</strong><code>{{ receipt.plan_hash[:16] }}…</code></div>
      {% if receipt.working_copy %}
      <div class="kv"><strong>工作副本 UUID / 身份验证</strong><code>{{ receipt.working_copy.copy_project_uuid or "无" }}</code> / <code>{{ receipt.working_copy.id_preservation.value }}</code></div>
      {% endif %}
      {% if receipt.origin_receipt_id %}
      <div class="kv"><strong>关联原失败回执（补偿）</strong><code>{{ receipt.origin_receipt_id }}</code></div>
      {% endif %}
    </div>
    {% if receipt.verification_verdict %}
    <table>
      <thead><tr><th>身份核验</th><th>映射完整</th><th>结果已知</th><th>证据完整</th><th>无非预期变化</th><th>无新增违规</th><th>预期全匹配</th><th>阻断项</th></tr></thead>
      <tbody>
        <tr>
          <td>{{ receipt.verification_verdict.identity_verified }}</td>
          <td>{{ receipt.verification_verdict.mapping_complete }}</td>
          <td>{{ receipt.verification_verdict.outcome_known }}</td>
          <td>{{ receipt.verification_verdict.evidence_complete }}</td>
          <td>{{ receipt.verification_verdict.no_unexpected_changes }}</td>
          <td>{{ receipt.verification_verdict.no_new_violations }}</td>
          <td>{{ receipt.verification_verdict.all_expectations_matched }}</td>
          <td>{{ receipt.verification_verdict.blockers | join(", ") if receipt.verification_verdict.blockers else "无" }}</td>
        </tr>
      </tbody>
    </table>
    {% endif %}
    {% if receipt.recovery_guidance %}
    <div class="warn-box"><strong>人工处置指引：</strong>{{ receipt.recovery_guidance }}</div>
    {% endif %}
  </div>
  {% endif %}

  {% if preflight %}
  <div class="card">
    <h2>二、只读预检结论</h2>
    <div class="grid">
      <div class="kv"><strong>预检通过</strong><code>{{ preflight.passed }}</code></div>
      <div class="kv"><strong>重算计划哈希</strong><code>{{ preflight.recomputed_plan_hash[:16] }}…</code></div>
      <div class="kv"><strong>身份 / 版本 / 覆盖 / 白名单</strong>{{ preflight.identity_ok }} / {{ preflight.version_ok }} / {{ preflight.coverage_ok }} / {{ preflight.whitelist_ok }}</div>
    </div>
    {% if preflight.blocking_errors %}
    <ul>
      {% for err in preflight.blocking_errors %}
      <li><code>{{ err.code }}</code>：{{ err.message }}</li>
      {% endfor %}
    </ul>
    {% endif %}
  </div>
  {% endif %}

  <div class="split">
    <div>
      {% if svg_markup %}
      <div class="card">
        <h2>三、PCB 分区与布局前后对比图（内联 SVG）</h2>
        <div class="svg-wrap">{{ svg_markup }}</div>
      </div>
      {% endif %}

      {% if partition %}
      <div class="card">
        <h2>四、模块划分与四集合守恒核验</h2>
        <div class="meta">
          图摘要：<code>{{ partition.graph_digest[:16] }}…</code> | 分区摘要：<code>{{ partition.partition_digest[:16] }}…</code> | 需人工确认：<code>{{ partition.requires_user_confirmation }}</code>
        </div>
        <table>
          <thead><tr><th>模块 ID</th><th>名称</th><th>角色</th><th>家族</th><th>成员器件</th><th>置信度</th></tr></thead>
          <tbody>
            {% for mod in partition.modules %}
            <tr>
              <td><code>{{ mod.module_id }}</code></td>
              <td>{{ mod.name }}</td>
              <td><code>{{ mod.module_role.value }}</code></td>
              <td><code>{{ mod.family_id or "-" }}</code></td>
              <td>{{ mod.member_component_ids | join(", ") }}</td>
              <td>{{ "%.2f" | format(mod.confidence) }}</td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
        <p class="meta">
          共享保护器件：{{ partition.shared_component_ids | join(", ") if partition.shared_component_ids else "无" }} |
          待裁定歧义数：{{ partition.ambiguous_components | length }} |
          未归类数：{{ partition.unassigned_component_ids | length }}
        </p>
      </div>
      {% endif %}

      {% if cbb_plan %}
      <div class="card">
        <h2>CBB 提取与多实例复用计划（<code>{{ cbb_plan.plan_id }}</code> · {{ cbb_plan.mode.value }}）</h2>
        <div class="grid">
          <div class="kv"><strong>规范计划哈希</strong><code>{{ cbb_plan.plan_hash[:16] }}…</code></div>
          <div class="kv"><strong>相对布局恢复</strong><code>{{ cbb_plan.restore_pcb_layout }}</code></div>
          <div class="kv"><strong>受限局部走线恢复</strong><code>{{ cbb_plan.restore_local_routing }}</code></div>
          <div class="kv"><strong>实例数 / 端口数</strong>{{ cbb_plan.instances | length }} / {{ cbb_plan.ports | length }}</div>
        </div>
        {% if cbb_plan.personal_lib_write_spec %}
        <div class="warn-box">
          <strong>个人库写入披露（须独立二次授权）：</strong>{{ cbb_plan.personal_lib_write_spec.impact_disclosure }}
        </div>
        {% endif %}
        {% if cbb_plan.ports %}
        <table>
          <thead><tr><th>源网络</th><th>四类分类</th><th>允许自动合并</th><th>已人工确认</th><th>目标域映射</th></tr></thead>
          <tbody>
            {% for port in cbb_plan.ports %}
            <tr>
              <td><code>{{ port.net_name }}</code></td>
              <td><code>{{ port.category.value }}</code></td>
              <td>{{ port.allow_auto_merge }}</td>
              <td>{{ port.user_confirmed }}</td>
              <td><code>{{ port.target_domain_mapping or "-" }}</code></td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
        {% endif %}
        {% if cbb_plan.instances %}
        <table>
          <thead><tr><th>实例 ID</th><th>命名空间</th><th>原点偏移 (mil)</th><th>端口网络映射</th></tr></thead>
          <tbody>
            {% for inst in cbb_plan.instances %}
            <tr>
              <td><code>{{ inst.instance_id }}</code></td>
              <td><code>{{ inst.namespace }}</code></td>
              <td>({{ inst.origin_offset_mil.x_mil }}, {{ inst.origin_offset_mil.y_mil }})</td>
              <td><code>{{ inst.port_net_mappings }}</code></td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
        {% endif %}
      </div>
      {% endif %}

      {% if eco_plan %}
      <div class="card">
        <h2>ECO 工程改版计划与影响分析（<code>{{ eco_plan.plan_id }}</code>）</h2>
        <p class="meta">改版需求：<strong>{{ eco_plan.user_intent }}</strong> | 规范哈希：<code>{{ eco_plan.plan_hash[:16] }}…</code></p>
        {% if eco_plan.blocking_ambiguities %}
        <div class="warn-box">
          <strong>存在未裁定歧义阻断项（禁止审批与执行）：</strong>
          <ul>
            {% for amb in eco_plan.blocking_ambiguities %}
            <li><code>{{ amb.component_unique_id }}</code> ({{ amb.designator }}) — <code>{{ amb.reason_code.value }}</code></li>
            {% endfor %}
          </ul>
        </div>
        {% endif %}
        <div class="grid">
          <div class="kv"><strong>直接影响器件</strong>{{ eco_plan.impact_analysis.direct_component_ids | join(", ") if eco_plan.impact_analysis.direct_component_ids else "无" }}</div>
          <div class="kv"><strong>计划移除器件</strong>{{ eco_plan.impact_analysis.removed_component_ids | join(", ") if eco_plan.impact_analysis.removed_component_ids else "无" }}</div>
          <div class="kv"><strong>共享保护资源</strong>{{ eco_plan.impact_analysis.protected_shared_resources | join(", ") if eco_plan.impact_analysis.protected_shared_resources else "无" }}</div>
          <div class="kv"><strong>悬空引脚披露</strong>{{ eco_plan.impact_analysis.dangling_pin_keys | join(", ") if eco_plan.impact_analysis.dangling_pin_keys else "无" }}</div>
        </div>
        {% if eco_plan.change_items %}
        <table>
          <thead><tr><th>变更 ID</th><th>动作</th><th>目标</th><th>执行模式</th><th>操作 ID</th><th>依据与电气裕量</th></tr></thead>
          <tbody>
            {% for item in eco_plan.change_items %}
            <tr>
              <td><code>{{ item.change_id }}</code></td>
              <td><code>{{ item.action }}</code></td>
              <td>{{ item.target_ids | join(", ") }}</td>
              <td><code>{{ item.execution_mode.value }}</code></td>
              <td>{{ item.operation_ids | join(", ") if item.operation_ids else "无 (ANALYSIS_ONLY)" }}</td>
              <td>{{ item.rationale }}</td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
        {% endif %}
        {% if eco_plan.preserved_constraints %}
        <p class="meta"><strong>保留约束与裕量核验：</strong></p>
        <ul>
          {% for c in eco_plan.preserved_constraints %}
          <li><code>{{ c }}</code></li>
          {% endfor %}
        </ul>
        {% endif %}
      </div>
      {% endif %}

      {% for report in diff_reports %}
      <div class="card">
        <h2>五、客观差异事实报告（<code>{{ report.diff_id }}</code> · {{ report.purpose.value }}）</h2>
        <p class="meta">仅列客观差异事实，不作执行成败判定。</p>
        <div class="grid">
          <div class="kv"><strong>预期变化数</strong>{{ report.expected_changes | length }}</div>
          <div class="kv"><strong>非预期变化数</strong>{{ report.unexpected_changes | length }}</div>
          <div class="kv"><strong>新增问题数</strong>{{ report.new_issues | length }}</div>
          <div class="kv"><strong>原工程既有问题（单列）</strong>{{ report.preexisting_issues | length }}</div>
          <div class="kv"><strong>关键数据缺失项</strong>{{ report.missing_data_items | length }}</div>
          <div class="kv"><strong>不可比项目</strong>{{ report.incomparable_items | length }}</div>
        </div>
        {% if report.preexisting_issues %}
        <div class="warn-box">
          <strong>原工程既有问题（严禁与本次变更混同或未经审批静默修复）：</strong>
          <ul>
            {% for issue in report.preexisting_issues %}
            <li><code>{{ issue.code }}</code>：{{ issue.message }}</li>
            {% endfor %}
          </ul>
        </div>
        {% endif %}
        {% if report.expected_vs_actual %}
        <table>
          <thead><tr><th>操作</th><th>字段</th><th>预期值</th><th>实测值</th><th>可比较</th><th>匹配</th></tr></thead>
          <tbody>
            {% for chk in report.expected_vs_actual %}
            <tr>
              <td><code>{{ chk.operation_id }}</code></td>
              <td><code>{{ chk.field_name }}</code></td>
              <td><code>{{ chk.expected_value }}</code></td>
              <td><code>{{ chk.actual_value }}</code></td>
              <td>{{ chk.comparable }}</td>
              <td>{{ chk.matches }}</td>
            </tr>
            {% endfor %}
          </tbody>
        </table>
        {% endif %}
      </div>
      {% endfor %}
    </div>

    <aside class="ai-panel">
      <h2>AI 结构化建议分栏（仅供参考，严禁直转操作）</h2>
      {% if ai_suggestions %}
      {% for item in ai_suggestions %}
      <div class="kv" style="margin-bottom: 10px;">
        <strong>{{ item.kind.value }} · 模型 <code>{{ item.model_ref }}</code></strong>
        <div>ID：<code>{{ item.suggestion_id }}</code></div>
        <div>Schema 校验：<code>{{ item.schema_valid }}</code> | 已采纳为参考：<code>{{ item.accepted }}</code></div>
        <div>内容：<code>{{ item.payload }}</code></div>
      </div>
      {% endfor %}
      {% else %}
      <p class="meta">本次流程未引入 AI 结构化建议，全部结论均来自确定性算法与实测读回。</p>
      {% endif %}
    </aside>
  </div>
</div>
</body>
</html>
"""

_JINJA_ENV = Environment(autoescape=select_autoescape(default=True, default_for_string=True))


@dataclass(frozen=True, slots=True)
class EvidenceReportInput:
    """离线证据报告的只读契约输入集合（默认保守标注为离线模拟验证，防误判为真实 EDA 成果）。"""

    title: str = "AI Hardware Agent 离线工程证据报告"
    graph: UnifiedCircuitGraph | None = None
    partition: ModulePartitionResult | None = None
    plan: ExecutionPlan | None = None
    preflight: PreflightReport | None = None
    receipt: ExecutionReceipt | None = None
    diff_reports: list[GraphDiffReport] = field(default_factory=list)
    ai_suggestions: list[AISuggestion] = field(default_factory=list)
    is_mock_verification: bool = True


@dataclass(frozen=True, slots=True)
class ReportArtifacts:
    """落盘后的双格式报告文件路径。"""

    html_path: Path
    json_path: Path


def render_html_report(data: EvidenceReportInput) -> str:
    """渲染单文件自包含离线 HTML 报告（自动转义防 XSS，原样呈现执行器判定）。"""
    organize_plan = data.plan if isinstance(data.plan, PCBOrganizePlan) else None
    cbb_plan = data.plan if isinstance(data.plan, CBBReusePlan) else None
    eco_plan = data.plan if isinstance(data.plan, ECOPlan) else None
    svg_html = (
        Markup(render_pcb_layout_svg(data.graph, organize_plan))
        if (data.graph is not None or organize_plan is not None)
        else None
    )
    verification_mode = "MOCK_SIMULATION" if data.is_mock_verification else "REAL_EDA_ISOLATED_COPY"
    template = _JINJA_ENV.from_string(_HTML_TEMPLATE)
    return template.render(
        title=data.title,
        schema_version=SCHEMA_VERSION,
        is_mock_verification=data.is_mock_verification,
        verification_mode=verification_mode,
        graph=data.graph,
        partition=data.partition,
        plan=data.plan,
        cbb_plan=cbb_plan,
        eco_plan=eco_plan,
        preflight=data.preflight,
        receipt=data.receipt,
        diff_reports=data.diff_reports,
        ai_suggestions=data.ai_suggestions,
        svg_markup=svg_html,
    )


def render_json_bundle(data: EvidenceReportInput) -> str:
    """导出可机器审计的结构化 JSON 证据包。"""
    bundle: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "title": data.title,
        "is_mock_verification": data.is_mock_verification,
        "verification_mode": (
            "MOCK_SIMULATION" if data.is_mock_verification else "REAL_EDA_ISOLATED_COPY"
        ),
        "graph": data.graph.model_dump(mode="json") if data.graph else None,
        "partition": data.partition.model_dump(mode="json") if data.partition else None,
        "plan": data.plan.model_dump(mode="json") if data.plan else None,
        "preflight": data.preflight.model_dump(mode="json") if data.preflight else None,
        "receipt": data.receipt.model_dump(mode="json") if data.receipt else None,
        "diff_reports": [r.model_dump(mode="json") for r in data.diff_reports],
        "ai_suggestions": [s.model_dump(mode="json") for s in data.ai_suggestions],
    }
    return json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True)


def write_report_bundle(
    output_dir: Path,
    stem: str,
    data: EvidenceReportInput,
) -> ReportArtifacts:
    """将单文件 HTML 与结构化 JSON 证据报告写入指定目录。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    html_path = output_dir / f"{stem}.html"
    json_path = output_dir / f"{stem}.json"
    html_path.write_text(render_html_report(data), encoding="utf-8")
    json_path.write_text(render_json_bundle(data), encoding="utf-8")
    return ReportArtifacts(html_path=html_path, json_path=json_path)
