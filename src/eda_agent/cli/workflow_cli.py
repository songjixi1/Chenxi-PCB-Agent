"""统一设计工作流受控 CLI（`eda-agent workflow ...`）。

该子命令只编排历史资产组合、质量门禁、只读初始布局与待审批评审包，
不调用真实 EDA 写入接口，也不签发 ApprovalRecord。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console

from eda_agent.circuit_composer import prepare_cbb_execution_plan
from eda_agent.cli.historical_cli import DEFAULT_LIBRARY
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.historical_assets.storage import atomic_write_json, atomic_write_text
from eda_agent.orchestrator.design_workflow import (
    DesignWorkflowResult,
    render_design_workflow_markdown,
    run_design_workflow,
)
from eda_agent.pcb_organizer import write_layout_bundle

console = Console()


def _write_workflow_outputs(
    output_dir: Path, result: DesignWorkflowResult, *, library_root: Path | None = None
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = result.summary()
    pending_plan = dict(result.pending_approval_plan)
    if pending_plan.get("status") == "AWAITING_HUMAN_APPROVAL":
        # 复用既有离线 CBB 准备入口：继续产出真正的 CbbInstantiationPlan，
        # 状态仍为 NOT_EXECUTED_AWAITING_HUMAN_APPROVAL，不签发审批。
        extraction = prepare_cbb_execution_plan(
            result.composition_plan,
            output_root=output_dir / "cbb_extractions",
            library_root=library_root,
        )
        plan_payload = json.loads(extraction.plan_path.read_text(encoding="utf-8"))
        cbb_plan = {
            "plan_path": str(extraction.plan_path.resolve()),
            "plan_id": plan_payload.get("plan_id"),
            "plan_digest": plan_payload.get("plan_digest"),
            "execution_status": plan_payload.get("execution_status"),
            "instance_count": plan_payload.get("instance_count"),
            "verification_verdict": extraction.verification_verdict,
            "verification_path": str(extraction.verification_path.resolve()),
            "cbb_plan_digest": extraction.cbb_plan_digest,
            "approved": False,
        }
        pending_plan["cbb_execution_plan"] = cbb_plan
        summary["pending_approval_plan"]["cbb_execution_plan"] = cbb_plan
    summary["output_dir"] = str(output_dir.resolve())
    if result.initial_layout is not None:
        summary["initial_layout_bundle"] = str((output_dir / "initial_layout_bundle").resolve())
    workflow_payload = result.to_dict()
    workflow_payload["pending_approval_plan"] = pending_plan
    atomic_write_json(output_dir / "workflow.json", workflow_payload)
    atomic_write_json(output_dir / "summary.json", summary)
    atomic_write_json(
        output_dir / "composition_plan.json",
        result.composition_plan.model_dump(mode="json"),
    )
    if result.layout_outcome is not None:
        atomic_write_json(output_dir / "layout_plan.json", result.layout_outcome.to_dict())
    atomic_write_json(output_dir / "pending_approval_plan.json", pending_plan)
    atomic_write_text(output_dir / "report.md", render_design_workflow_markdown(result))
    if result.initial_layout is not None:
        write_layout_bundle(
            output_dir / "initial_layout_bundle",
            graph=result.initial_layout.bundle.graph,
            board=result.initial_layout.bundle.board,
            evidence=result.initial_layout.bundle.evidence,
            partition=result.initial_layout.bundle.partition,
        )
    return summary


def create_workflow_app() -> typer.Typer:
    """构建统一设计工作流 CLI 子应用。"""
    app = typer.Typer(
        name="workflow",
        help="需求 → 历史资产 → 兼容性 → 组合 → 质量门禁 → 初始布局 → 待审批计划",
        no_args_is_help=True,
    )

    @app.command("run")
    def cmd_run(
        requirement: Annotated[str, typer.Argument(help="自然语言硬件设计需求")],
        library: Annotated[
            Path,
            typer.Option("--library", help="本地历史资产库目录"),
        ] = DEFAULT_LIBRARY,
        quality_report: Annotated[
            list[Path] | None,
            typer.Option(
                "--quality-report",
                help="历史资产复用质量报告 JSON 或目录，可重复",
            ),
        ] = None,
        preferred_asset: Annotated[
            list[str] | None,
            typer.Option(
                "--prefer-asset",
                help="操作者显式首选资产 ID，可重复；不跳过兼容性与质量门禁",
            ),
        ] = None,
        use_llm: Annotated[
            bool,
            typer.Option(
                "--use-llm",
                help="尝试使用环境变量配置的 OpenAI 兼容模型参与资产选择；无配置时自动回退并留审计",
            ),
        ] = False,
        layout_requirement: Annotated[
            str | None,
            typer.Option(
                "--layout-requirement",
                help="可选的布局需求文本；默认复用主需求进行只读布局解析",
            ),
        ] = None,
        output_dir: Annotated[
            Path | None,
            typer.Option("--output", "-o", help="输出评审包目录；省略时只打印摘要"),
        ] = None,
    ) -> None:
        """运行统一设计工作流并输出待审批评审包（零真实 EDA 写入、零代批）。"""
        if not (library / "asset_manifest.json").is_file():
            typer.echo(
                json.dumps(
                    {"error": f"历史资产库不存在或未构建：{library}"},
                    ensure_ascii=False,
                ),
                err=True,
            )
            raise typer.Exit(code=2)
        asset_library = AssetLibrary(library)
        try:
            result = run_design_workflow(
                requirement,
                asset_library,
                quality_report_paths=list(quality_report or ()),
                preferred_asset_ids=list(preferred_asset or ()),
                use_llm=use_llm,
                layout_requirement=layout_requirement,
            )
        except (ValueError, OSError) as exc:
            typer.echo(json.dumps({"error": str(exc)}, ensure_ascii=False), err=True)
            raise typer.Exit(code=1) from exc
        summary = result.summary()
        if output_dir is not None:
            try:
                summary = _write_workflow_outputs(output_dir, result, library_root=library)
            except (ValueError, OSError) as exc:
                typer.echo(
                    json.dumps(
                        {"error": f"评审包落盘或离线 CBB 准备失败：{exc}"},
                        ensure_ascii=False,
                    ),
                    err=True,
                )
                raise typer.Exit(code=1) from exc
        typer.echo(json.dumps(summary, ensure_ascii=False))
        if result.pending_approval_plan.get("status") == "BLOCKED":
            raise typer.Exit(code=1)

    return app
