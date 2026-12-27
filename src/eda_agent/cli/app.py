"""受控 CLI 主入口。V2 工具目录只发布精简接口，旧命令继续兼容。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter
from rich.console import Console

from contracts import (
    ApprovalPurpose,
    ApprovalRecord,
    CbbReuseMode,
    CBBReusePlan,
    CompensationPlan,
    ECOPlan,
    ExecutionPlan,
    ExecutionReceipt,
    GraphDiffReport,
    ModulePartitionResult,
    PCBOrganizePlan,
    PortClassification,
    PreflightReport,
    ResolutionStatus,
    SafeExecutorProtocol,
    UnifiedCircuitGraph,
)
from eda_agent.cbb_engine import build_cbb_reuse_plan, classify_module_ports
from eda_agent.cli.agent_cli import register_agent_commands, run_cli
from eda_agent.cli.historical_cli import create_historical_app
from eda_agent.cli.sandbox_cli import create_sandbox_app
from eda_agent.cli.workflow_cli import create_workflow_app
from eda_agent.eco_planner import EcoPlanningOptions, build_eco_plan
from eda_agent.module_engine import apply_ambiguity_resolution, partition_modules
from eda_agent.orchestrator import WorkflowOrchestrator, issue_human_approval
from eda_agent.pcb_organizer import OrganizeOptions, build_pcb_organize_plan
from eda_agent.reports import EvidenceReportInput, write_report_bundle

_EXECUTION_PLAN_ADAPTER: TypeAdapter[ExecutionPlan] = TypeAdapter(ExecutionPlan)


def _load_plan(path: Path) -> ExecutionPlan:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        if "zones" in raw and "placements" in raw:
            return PCBOrganizePlan.model_validate(raw)
        if "mode" in raw and "ports" in raw:
            return CBBReusePlan.model_validate(raw)
        if "user_intent" in raw and "impact_analysis" in raw:
            return ECOPlan.model_validate(raw)
    return _EXECUTION_PLAN_ADAPTER.validate_python(raw)


def _default_unavailable_executor() -> SafeExecutorProtocol:
    raise RuntimeError(
        "当前离线构建尚未绑定真实嘉立创 SafeExecutor 后端；"
        "请完成真机 SafeExecutor 联调注入后再执行真实工程操作，离线验证请使用测试 Mock 注入。"
    )


def create_cli_app(
    executor_factory: Callable[[], SafeExecutorProtocol] | None = None,
) -> typer.Typer:
    """构建受控 CLI 应用（支持测试注入 MockSafeExecutor，禁止任何绕过执行器的旁路）。"""
    factory = executor_factory or _default_unavailable_executor
    console = Console()
    app = typer.Typer(
        name="eda-agent",
        help="AI Hardware Agent 受控入口。运行 eda-agent tools 查看 V2 工具及参数。工程写入须独立审批与重开验证。",
        no_args_is_help=True,
    )

    def _orchestrator() -> WorkflowOrchestrator:
        try:
            return WorkflowOrchestrator(factory())
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]安全执行器未就绪：{exc}[/red]")
            raise typer.Exit(code=2) from exc

    # 1. 读取（inspect）
    @app.command("inspect")
    def cmd_inspect(
        project_ref: Annotated[str, typer.Argument(help="工程标识或授权隔离副本引用")],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="导出统一图 JSON 路径")
        ] = None,
    ) -> None:
        """只读加载工程统一电路图并输出身份与覆盖率摘要。"""
        orch = _orchestrator()
        graph = orch.inspect_project(project_ref)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(graph.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"工程：{graph.project.project_name} ({graph.project.project_uuid}) | "
            f"实体数：{len(graph.components)} | 网络数：{len(graph.nets)} | "
            f"图摘要：{graph.graph_digest[:16]}…"
        )

    # 2. 分析与人工裁定（analyze / resolve）
    @app.command("analyze")
    def cmd_analyze(
        graph_file: Annotated[Path, typer.Argument(help="统一电路图 JSON 文件路径")],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="输出模块分区 JSON 路径")
        ] = None,
    ) -> None:
        """执行通用功能模块识别，显式列出重复通道、共享保护器件与待裁定歧义。"""
        graph = UnifiedCircuitGraph.model_validate_json(graph_file.read_text(encoding="utf-8"))
        partition = partition_modules(graph)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(partition.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"识别模块数：{len(partition.modules)} | 共享器件：{len(partition.shared_component_ids)} | "
            f"待裁定歧义：{len(partition.ambiguous_components)} | "
            f"需人工确认：{partition.requires_user_confirmation}"
        )

    @app.command("resolve")
    def cmd_resolve(
        partition_file: Annotated[Path, typer.Argument(help="模块分区 JSON 文件路径")],
        component_uid: Annotated[str, typer.Option("--uid", help="待裁定器件 unique_id")],
        decision: Annotated[
            ResolutionStatus,
            typer.Option("--decision", help="人工裁定结果：RESOLVED_BY_USER 或 DEFERRED_TO_SHARED"),
        ],
        module_id: Annotated[
            str | None, typer.Option("--module-id", help="归属目标模块 ID")
        ] = None,
        reviewer: Annotated[
            str, typer.Option("--reviewer", help="人工裁定工程师标识")
        ] = "lead-engineer",
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="保存裁定后分区 JSON 路径")
        ] = None,
    ) -> None:
        """将工程师对歧义器件的人工裁定写入分区结果并保留裁定历史。"""
        partition = ModulePartitionResult.model_validate_json(
            partition_file.read_text(encoding="utf-8")
        )
        updated = apply_ambiguity_resolution(
            partition,
            component_unique_id=component_uid,
            resolution_status=decision,
            resolved_module_id=module_id,
            reviewer=reviewer,
        )
        target_path = output or partition_file
        target_path.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"已裁定 {component_uid} -> {decision.value} | 剩余待裁定：{len(updated.ambiguous_components)} | "
            f"新分区摘要：{updated.partition_digest[:16]}…"
        )

    # 3. 计划（plan-organize / plan-cbb）
    @app.command("plan-organize")
    def cmd_plan_organize(
        graph_file: Annotated[Path, typer.Argument(help="统一电路图 JSON 文件路径")],
        partition_file: Annotated[Path, typer.Argument(help="已裁定模块分区 JSON 文件路径")],
        output: Annotated[
            Path, typer.Option("--output", "-o", help="输出 PCBOrganizePlan JSON 路径")
        ],
    ) -> None:
        """案例 A：根据已裁定模块分区生成 PCBOrganizePlan（纯离线规划，零副作用）。"""
        graph = UnifiedCircuitGraph.model_validate_json(graph_file.read_text(encoding="utf-8"))
        partition = ModulePartitionResult.model_validate_json(
            partition_file.read_text(encoding="utf-8")
        )
        plan = build_pcb_organize_plan(graph, partition, options=OrganizeOptions())
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"已生成整理计划 {plan.plan_id} | 操作数：{len(plan.operations)} | "
            f"保护集：{len(plan.untouched_component_ids)} | 规范哈希：{plan.plan_hash[:16]}…"
        )

    @app.command("plan-cbb")
    def cmd_plan_cbb(
        graph_file: Annotated[Path, typer.Argument(help="只读历史来源图 JSON 路径")],
        partition_file: Annotated[Path, typer.Argument(help="已裁定来源模块分区 JSON 路径")],
        module_id: Annotated[str, typer.Option("--module-id", help="拟提取模块 ID")],
        output: Annotated[
            Path, typer.Option("--output", "-o", help="输出 EXTRACT_ONLY CBBReusePlan JSON 路径")
        ],
    ) -> None:
        """案例 B（仅提取模式）：生成声明式 CBB 提取规范与四类端口分类草案。"""
        graph = UnifiedCircuitGraph.model_validate_json(graph_file.read_text(encoding="utf-8"))
        partition = ModulePartitionResult.model_validate_json(
            partition_file.read_text(encoding="utf-8")
        )
        ports: list[PortClassification] = classify_module_ports(graph, partition, module_id)
        plan = build_cbb_reuse_plan(
            mode=CbbReuseMode.EXTRACT_ONLY,
            ports=ports,
            source_graph=graph,
            source_partition=partition,
            source_module_id=module_id,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"已生成 CBB 提取计划 {plan.plan_id} | 边界端口数：{len(plan.ports)} | "
            f"规范哈希：{plan.plan_hash[:16]}…"
        )

    @app.command("plan-eco")
    def cmd_plan_eco(
        graph_file: Annotated[Path, typer.Argument(help="基线统一电路图 JSON 路径")],
        partition_file: Annotated[Path, typer.Argument(help="模块分区 JSON 路径")],
        intent: Annotated[str, typer.Option("--intent", help="自然语言工程改版需求")],
        output: Annotated[Path, typer.Option("--output", "-o", help="输出 ECOPlan JSON 路径")],
    ) -> None:
        """案例 C：纯离线生成六要素 ECOPlan（未实测原语严守 ANALYSIS_ONLY，零写副作用）。"""
        graph = UnifiedCircuitGraph.model_validate_json(graph_file.read_text(encoding="utf-8"))
        partition = ModulePartitionResult.model_validate_json(
            partition_file.read_text(encoding="utf-8")
        )
        result = build_eco_plan(graph, partition, intent, options=EcoPlanningOptions())
        plan = result.plan
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"已生成 ECO 计划 {plan.plan_id} | 变更项：{len(plan.change_items)} | "
            f"可执行操作：{len(plan.operations)} | 阻断歧义：{len(plan.blocking_ambiguities)} | "
            f"规范哈希：{plan.plan_hash[:16]}…"
        )

    # 4. 预检（preflight）
    @app.command("preflight")
    def cmd_preflight(
        plan_file: Annotated[Path, typer.Argument(help="待预检计划 JSON 文件路径")],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="保存预检报告 JSON 路径")
        ] = None,
    ) -> None:
        """调用安全执行器执行纯只读预检并独立重算规范计划哈希。"""
        orch = _orchestrator()
        plan = _load_plan(plan_file)
        report = orch.preflight(plan)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"预检结果：{'通过' if report.passed else '阻断'} | "
            f"重算哈希：{report.recomputed_plan_hash[:16]}… | 阻断项：{len(report.blocking_errors)}"
        )
        if not report.passed:
            raise typer.Exit(code=1)

    # 5. 人工签批门控（approve）与提交已获批计划（execute）
    approvals = typer.Typer(
        help="仅限真人在交互终端或 Windows 弹窗中确认", no_args_is_help=True, add_completion=False
    )

    @app.command(
        "approve",
        add_help_option=False,
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )
    def approve(ctx: typer.Context) -> None:
        """真人审批。init 登记公钥，dialog 弹窗签发，sign 终端签发。"""
        # 保留旧入口 approve <计划> --preflight ...，两种审批各自解析参数。
        args = ctx.args
        if args and args[0] not in {"init", "sign", "dialog", "--help"}:
            args = ["legacy", *args]
        status = approvals(args=args, prog_name=ctx.command_path, standalone_mode=False)
        if status:
            raise typer.Exit(status)

    @approvals.command("init")
    def init_signer() -> None:
        """首次创建个人签名密钥并登记公钥，拒绝覆盖。"""
        from eda_agent.circuit_composer.instantiation import init_human_signer

        try:
            trust = init_human_signer()
        except (OSError, ValueError, RuntimeError, EOFError) as exc:
            typer.echo(f"未完成签名初始化。{exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"公钥已登记，SHA-256 指纹为 {trust['key_sha256']}")

    @approvals.command("dialog", help="在 Windows 弹窗中核对清单，点【是】签发一次性审批包。")
    @approvals.command("sign", help="在交互终端核对清单并输入确认码，签发一次性审批包。")
    def sign_manifest(
        ctx: typer.Context,
        manifest: Annotated[Path, typer.Option("--manifest", help="预检生成的待签清单")],
        out: Annotated[Path, typer.Option("--out", help="新的审批包 JSON 路径")],
    ) -> None:
        from eda_agent.circuit_composer.instantiation import (
            sign_manifest_dialog,
            sign_manifest_interactive,
        )

        signer = sign_manifest_dialog if ctx.info_name == "dialog" else sign_manifest_interactive
        try:
            record = signer(manifest, out)
        except (OSError, ValueError, RuntimeError, EOFError) as exc:
            typer.echo(f"未完成审批签发。{exc}", err=True)
            raise typer.Exit(2) from exc
        expires = datetime.fromtimestamp(record["expires_at"]).astimezone()
        typer.echo(f"一次性审批包已写入 {out}，有效期至 {expires.isoformat()}")

    @approvals.command("legacy", hidden=True)
    def cmd_approve(
        plan_file: Annotated[Path, typer.Argument(help="待签批计划 JSON 文件路径")],
        preflight_file: Annotated[
            Path, typer.Option("--preflight", help="对应的只读预检报告 JSON 路径")
        ],
        approver: Annotated[
            str, typer.Option("--approver", help="真实人工审批人标识（严禁 AI 代填）")
        ],
        output: Annotated[
            Path, typer.Option("--output", "-o", help="输出一次性 ApprovalRecord JSON 路径")
        ],
        ttl_minutes: Annotated[int, typer.Option("--ttl", help="审批有效期（分钟）")] = 15,
    ) -> None:
        """交互式人工审批门控：须人工输入 CONFIRM 后方签发限时一次性 ApprovalRecord。"""
        plan = _load_plan(plan_file)
        preflight = PreflightReport.model_validate_json(preflight_file.read_text(encoding="utf-8"))
        confirmation = typer.prompt(
            f"请确认由人工 [{approver}] 批准计划 {plan.plan_id} (哈希 {preflight.recomputed_plan_hash[:16]}…)，"
            "输入 CONFIRM 继续"
        )
        if confirmation.strip() != "CONFIRM":
            console.print("[yellow]人工未确认，已取消审批签发。[/yellow]")
            raise typer.Exit(code=1)

        if isinstance(plan, CBBReusePlan):
            if plan.target_project is not None:
                source_uuid = plan.target_project.project_uuid
            elif plan.source_project is not None:
                source_uuid = plan.source_project.project_uuid
            else:
                console.print("[red]CBB 计划缺少源或目标工程身份[/red]")
                raise typer.Exit(code=1)
        else:
            source_uuid = plan.project.project_uuid
        try:
            record = issue_human_approval(
                plan=plan,
                approver=approver,
                purpose=ApprovalPurpose.PLAN_EXECUTION,
                source_project_uuid=source_uuid,
                target_scope={"plan_id": plan.plan_id, "project_uuid": source_uuid},
                preflight=preflight,
                ttl_minutes=ttl_minutes,
            )
        except ValueError as exc:
            console.print(f"[red]审批签发被安全规则阻断：{exc}[/red]")
            raise typer.Exit(code=1) from exc

        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(record.model_dump_json(indent=2), encoding="utf-8")
        console.print(f"已签发一次性人工审批：{record.approval_id}（有效期 {ttl_minutes} 分钟）")

    @app.command("execute")
    def cmd_execute(
        plan_file: Annotated[Path, typer.Argument(help="计划 JSON 文件路径")],
        approval_file: Annotated[
            Path, typer.Option("--approval", help="已由人工签发的 ApprovalRecord JSON 路径")
        ],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="保存执行回执 JSON 路径")
        ] = None,
    ) -> None:
        """向安全执行器提交已获人工审批的计划（禁止无审批或 AI 代批执行）。"""
        orch = _orchestrator()
        plan = _load_plan(plan_file)
        approval = ApprovalRecord.model_validate_json(approval_file.read_text(encoding="utf-8"))
        receipt = orch.execute_approved(plan, approval)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(receipt.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"回执：{receipt.receipt_id} | 状态：{receipt.status.value} | 阶段：{receipt.phase.value}"
        )
        if receipt.status.value != "COMPLETED":
            raise typer.Exit(code=1)

    # 6. 回执对账与二次审批补偿（reconcile / compensate）
    @app.command("reconcile")
    def cmd_reconcile(
        receipt_id: Annotated[str, typer.Argument(help="需只读对账的回执 ID")],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="保存对账后回执 JSON 路径")
        ] = None,
    ) -> None:
        """针对 TIMEOUT_UNKNOWN 或断连异常执行纯只读对账（绝不自动重试或盲目补偿）。"""
        orch = _orchestrator()
        receipt = orch.reconcile(receipt_id)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(receipt.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"对账回执：{receipt.receipt_id} | 当前状态：{receipt.status.value} | "
            f"对账记录数：{len(receipt.reconciliation_records)}"
        )

    @app.command("compensate")
    def cmd_compensate(
        compensation_plan_file: Annotated[
            Path, typer.Argument(help="独立 CompensationPlan JSON 路径")
        ],
        approval_file: Annotated[
            Path, typer.Option("--approval", help="独立二次审批 ApprovalRecord JSON 路径")
        ],
        output: Annotated[
            Path | None, typer.Option("--output", "-o", help="保存补偿回执 JSON 路径")
        ] = None,
    ) -> None:
        """提交经独立二次审批的补偿计划（恢复成功记 COMPENSATED，绝不记 COMPLETED）。"""
        orch = _orchestrator()
        comp_plan = CompensationPlan.model_validate_json(
            compensation_plan_file.read_text(encoding="utf-8")
        )
        approval = ApprovalRecord.model_validate_json(approval_file.read_text(encoding="utf-8"))
        receipt = orch.compensate_approved(comp_plan, approval)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(receipt.model_dump_json(indent=2), encoding="utf-8")
        console.print(
            f"补偿回执：{receipt.receipt_id} | 状态：{receipt.status.value} | "
            f"原失败回执：{receipt.origin_receipt_id}"
        )

    # 7. 报告（report）
    @app.command("report")
    def cmd_report(
        output_dir: Annotated[Path, typer.Option("--out-dir", help="证据报告输出目录")],
        stem: Annotated[str, typer.Option("--stem", help="输出文件名前缀")] = "evidence-report",
        graph_file: Annotated[Path | None, typer.Option("--graph", help="统一图 JSON 路径")] = None,
        partition_file: Annotated[
            Path | None, typer.Option("--partition", help="模块分区 JSON 路径")
        ] = None,
        plan_file: Annotated[Path | None, typer.Option("--plan", help="计划 JSON 路径")] = None,
        preflight_file: Annotated[
            Path | None, typer.Option("--preflight", help="预检报告 JSON 路径")
        ] = None,
        receipt_file: Annotated[
            Path | None, typer.Option("--receipt", help="执行回执 JSON 路径")
        ] = None,
        diff_file: Annotated[
            Path | None, typer.Option("--diff", help="客观差异报告 JSON 路径")
        ] = None,
        real_eda: Annotated[
            bool,
            typer.Option(
                "--real-eda",
                help="仅当数据来自真实隔离副本 EDA 读回时显式开启；默认标注为离线模拟验证",
            ),
        ] = False,
    ) -> None:
        """从只读契约文件渲染单文件离线 HTML + 结构化 JSON 证据报告。"""
        data = EvidenceReportInput(
            graph=UnifiedCircuitGraph.model_validate_json(graph_file.read_text(encoding="utf-8"))
            if graph_file
            else None,
            partition=ModulePartitionResult.model_validate_json(
                partition_file.read_text(encoding="utf-8")
            )
            if partition_file
            else None,
            plan=_load_plan(plan_file) if plan_file else None,
            preflight=PreflightReport.model_validate_json(
                preflight_file.read_text(encoding="utf-8")
            )
            if preflight_file
            else None,
            receipt=ExecutionReceipt.model_validate_json(receipt_file.read_text(encoding="utf-8"))
            if receipt_file
            else None,
            diff_reports=[
                GraphDiffReport.model_validate_json(diff_file.read_text(encoding="utf-8"))
            ]
            if diff_file
            else [],
            is_mock_verification=not real_eda,
        )
        artifacts = write_report_bundle(output_dir, stem, data)
        console.print(f"已生成离线报告：{artifacts.html_path} | {artifacts.json_path}")

    # 8. 离线研究轨道受控只读工具集（sandbox）
    app.add_typer(create_sandbox_app(), name="sandbox")

    # 9. 历史资产智能：扫描、模块发现、资产库、设计规划与离线 CBB 提取
    app.add_typer(create_historical_app(), name="history")

    # 10. 统一设计工作流：需求到待审批评审包的只读串联入口
    app.add_typer(create_workflow_app(), name="workflow")

    for command in app.registered_commands:
        command.rich_help_panel = "兼容命令"
    for group in app.registered_groups:
        group.rich_help_panel = "兼容命令"
    register_agent_commands(app)
    return app


def main() -> None:
    """命令行脚本入口。"""
    run_cli(create_cli_app())
