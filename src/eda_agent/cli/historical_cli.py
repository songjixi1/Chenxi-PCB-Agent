"""历史资产智能受控 CLI 子命令组（`eda-agent history ...`）。

只读解析历史工程、构建本地资产库、生成设计规划，以及经用户主动调用的离线 CBB 提取。
本模块绝不调用嘉立创 EDA、真实 SafeExecutor 写入或个人库写入接口。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from eda_agent.circuit_composer import prepare_cbb_execution_plan
from eda_agent.historical_assets.asset_contract import (
    AssetContractStore,
    build_asset_contract,
    summarize_contract,
)
from eda_agent.historical_assets.composition import (
    plan_composition,
    render_composition_markdown,
)
from eda_agent.historical_assets.composition_models import CompositionPlan
from eda_agent.historical_assets.extraction import extract_asset_cbb, preview_partition_module
from eda_agent.historical_assets.library import AssetLibrary, library_statistics
from eda_agent.historical_assets.miner import mine_project
from eda_agent.historical_assets.models import (
    AssetCategory,
    DesignRequirement,
    MiningReport,
    OwnershipBinding,
    ProjectFormat,
    ProjectIndex,
    ProjectParseStatus,
)
from eda_agent.historical_assets.ownership import (
    OwnershipSubmission,
    read_indexed_source,
    review_ownership,
)
from eda_agent.historical_assets.planner import (
    build_design_plan,
    plan_design,
    render_plan_markdown,
)
from eda_agent.historical_assets.project_parser import MinedProject, parse_project_path
from eda_agent.historical_assets.scanner import (
    ScanOptions,
    load_project_index,
    save_scan_report,
    scan_roots,
)
from eda_agent.historical_assets.storage import atomic_write_json, atomic_write_text

DEFAULT_LIBRARY = Path(".work/historical_assets")
_SAFE_FILE = re.compile(r"[^A-Za-z0-9._-]+")


def _parse_category(value: str | None) -> AssetCategory | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    try:
        return AssetCategory(normalized)
    except ValueError:
        aliases = {
            "主控": AssetCategory.MCU,
            "单片机": AssetCategory.MCU,
            "电源": AssetCategory.POWER,
            "电机": AssetCategory.MOTOR_DRIVER,
            "电机驱动": AssetCategory.MOTOR_DRIVER,
            "通信": AssetCategory.COMMUNICATION,
            "采集": AssetCategory.SIGNAL_ACQUISITION,
            "保护": AssetCategory.PROTECTION,
            "模拟": AssetCategory.ANALOG,
            "逻辑": AssetCategory.LOGIC,
        }
        for key, category in aliases.items():
            if key in normalized:
                return category
    raise typer.BadParameter(f"未知资产类别：{value}")


def _safe_file_name(value: str) -> str:
    cleaned = _SAFE_FILE.sub("_", value).strip("_")
    return cleaned or "asset"


def _store_mined_project(
    library: AssetLibrary, parsed: MinedProject, *, expected: OwnershipBinding | None = None
) -> MiningReport:
    report = mine_project(parsed, library_root=library.root, expected_ownership=expected)
    stored = library.upsert_assets(report.assets)
    stored_report = report.model_copy(update={"assets": stored})
    report_path = library.paths["mining_reports"] / f"{parsed.project_id}.json"
    atomic_write_json(report_path, stored_report.model_dump(mode="json"))
    return stored_report


def _mine_projects(
    library: AssetLibrary,
    indices: list[ProjectIndex],
    *,
    include_duplicates: bool,
) -> tuple[int, int, int, list[str], list[str]]:
    """对已扫描工程执行模块发现并入库；返回工程数、资产数、跳过数、告警与成功摘要。"""
    warnings: list[str] = []
    summaries: list[str] = []
    project_count = asset_count = skipped = 0

    for index in indices:
        if not include_duplicates and index.duplicate_of is not None:
            skipped += 1
            warnings.append(f"跳过重复工程 {index.project_id}（重复于 {index.duplicate_of}）")
            continue
        if index.parse_status in (ProjectParseStatus.FAILED, ProjectParseStatus.UNSUPPORTED):
            skipped += 1
            warnings.append(f"跳过不可挖掘工程 {index.project_id}：{index.parse_status.value}")
            continue
        if index.format not in (ProjectFormat.EPRO2_ARCHIVE, ProjectFormat.EPRO2_BACKUP_ZIP):
            skipped += 1
            warnings.append(
                f"跳过格式 {index.format.value} 工程 {index.project_id}：尚未实现完整板级挖掘"
            )
            continue
        path = Path(index.path)
        try:
            parsed = parse_project_path(path, format_hint=index.format)
        except Exception as exc:  # noqa: BLE001 - 单工程失败必须可审计
            warnings.append(f"解析工程失败 {index.project_id}：{type(exc).__name__}: {exc}")
            skipped += 1
            continue
        if parsed.sha256 != index.sha256:
            warnings.append(
                f"工程内容较扫描索引发生变化 {index.project_id}；以本次读取内容为准，建议重新 scan"
            )
        try:
            report = _store_mined_project(library, parsed)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"模块挖掘失败 {index.project_id}：{type(exc).__name__}: {exc}")
            skipped += 1
            continue
        project_count += 1
        asset_count += len(report.assets)
        for message in report.summary.warnings:
            warnings.append(f"{index.project_id}: {message}")
        if report.assets:
            summaries.append(
                f"工程 {index.name}：发现 {len(report.assets)} 个资产，"
                f"类别 {report.summary.categories}"
            )
    return project_count, asset_count, skipped, warnings, summaries


console = Console()


def create_historical_app() -> typer.Typer:
    """构建历史资产智能 CLI 子应用。"""
    app = typer.Typer(
        name="history",
        help="历史工程挖掘、资产库管理与 AI 电路设计规划（默认只读历史工程）",
        no_args_is_help=True,
    )

    @app.command("preview-module")
    def cmd_preview_module(
        project_id: Annotated[str, typer.Argument(help="当前扫描索引中的工程 ID")],
        module_id: Annotated[str, typer.Argument(help="归属复核返回的分区模块 ID")],
        baseline: Annotated[Path, typer.Option("--baseline", help="本次 ownership 返回的 JSON")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
    ) -> None:
        """按指定版本在内存预览一个分区模块，只返回局部回读证据。"""
        try:
            data = json.loads(baseline.read_bytes())
            binding = OwnershipBinding.model_validate(data["binding"])
            result = preview_partition_module(library, project_id, module_id, binding)
        except Exception as exc:
            typer.echo(
                json.dumps({"error": "模块预览失败", "detail": str(exc)}, ensure_ascii=False)
            )
            raise typer.Exit(code=1) from exc
        typer.echo(json.dumps(result, ensure_ascii=False))

    @app.command("ownership")
    def cmd_ownership(
        project_id: Annotated[str, typer.Argument(help="扫描索引中的精确工程 ID")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        submit: Annotated[
            Path | None, typer.Option("--submit", help="人工裁定 JSON，包含 expected 和 decisions")
        ] = None,
        reviewer: Annotated[
            str | None, typer.Option("--reviewer", help="提交时提供复核人，不能代签或充当写许可")
        ] = None,
    ) -> None:
        """读取归属与局部阻断原因。提交后重放当前版本并刷新该项目资产。"""
        saved = False
        try:
            submission = (
                OwnershipSubmission.model_validate_json(submit.read_bytes())
                if submit is not None
                else None
            )
            result = review_ownership(library, project_id, submission=submission, reviewer=reviewer)
            if submission is not None:
                saved = True
                report = _store_mined_project(
                    AssetLibrary(library),
                    read_indexed_source(library, project_id),
                    expected=OwnershipBinding.model_validate(result["binding"]),
                )
                result["assets"] = [
                    {
                        "asset_id": a.asset_id,
                        "revision": a.revision,
                        "content_digest": a.content_digest,
                    }
                    for a in report.assets
                ]
                result["warnings"] = report.summary.warnings
        except Exception as exc:
            message = (
                "裁定已保存，刷新资产失败，请重新读取并执行 history mine"
                if saved
                else ("归属复核未完成，请重新读取当前版本")
            )
            typer.echo(json.dumps({"error": message, "detail": str(exc)}, ensure_ascii=False))
            raise typer.Exit(code=1) from exc
        typer.echo(json.dumps(result, ensure_ascii=False))

    @app.command("scan")
    def cmd_scan(
        roots: Annotated[
            list[Path],
            typer.Argument(
                help="一个或多个历史工程目录/文件（递归扫描 .epro2、epro2 备份 .zip、.eprj3）"
            ),
        ],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        exclude: Annotated[
            list[str] | None,
            typer.Option("--exclude", help="排除目录名或绝对路径，可重复"),
        ] = None,
        force: Annotated[bool, typer.Option("--force", help="忽略增量缓存重新哈希与解析")] = False,
        verify_hashes: Annotated[
            bool,
            typer.Option("--verify-hashes", help="增量缓存命中时额外重算文件哈希核对"),
        ] = False,
        mine: Annotated[
            bool, typer.Option("--mine", help="扫描后对非重复且支持格式的工程执行模块发现并入库")
        ] = False,
        include_duplicates: Annotated[
            bool, typer.Option("--include-duplicates", help="挖掘时也处理重复工程")
        ] = False,
    ) -> None:
        """递归扫描历史工程，生成工程索引、哈希、统计与解析状态报告（默认只读）。"""
        options = ScanOptions(
            library_dir=library,
            excludes=tuple(exclude or ()),
            force=force,
            verify_hashes=verify_hashes,
        )
        report = scan_roots(roots, options)
        report_path = save_scan_report(library, report)
        console.print(
            f"发现 {report.total} 个候选工程：解析 {report.parsed}（其中 PARTIAL {report.partial}），"
            f"失败 {report.failed}，不支持 {report.unsupported}，重复 {report.duplicates}，"
            f"缓存命中 {report.cached}，耗时 {report.duration_ms} ms"
        )
        for project in report.discovered:
            duplicate = f" 重复于 {project.duplicate_of}" if project.duplicate_of else ""
            console.print(
                f"- {project.name} [{project.format.value}] {project.parse_status.value} "
                f"器件 {project.component_count} 网络 {project.net_count} "
                f"原理图 {project.schematic_count} PCB {project.pcb_count} 封装 {project.footprint_count} "
                f"SHA256 {project.sha256[:12]}…{duplicate}"
            )
            for warning in project.warnings[:3]:
                console.print(f"    警告：{warning}")
            for error in project.errors[:3]:
                console.print(f"    错误：{error}")
        for warning in report.warnings:
            console.print(f"扫描告警：{warning}")
        console.print(f"扫描报告：{report_path}")
        if mine:
            asset_library = AssetLibrary(library)
            indices = [project for project in report.discovered]
            projects_mined, assets, skipped, warnings, summaries = _mine_projects(
                asset_library, indices, include_duplicates=include_duplicates
            )
            for summary in summaries:
                console.print(summary)
            for warning in warnings:
                console.print(f"告警：{warning}")
            console.print(
                f"模块发现完成：成功工程 {projects_mined}，资产 {assets}，跳过 {skipped}，"
                f"资产库总数 {len(asset_library.list_assets())}"
            )

    @app.command("mine")
    def cmd_mine(
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        project: Annotated[
            list[str] | None,
            typer.Option("--project", help="只挖掘指定 project_id 或工程名，可重复"),
        ] = None,
        include_duplicates: Annotated[
            bool, typer.Option("--include-duplicates", help="也处理重复工程")
        ] = False,
    ) -> None:
        """对扫描索引中的工程执行模块发现、资产入库与 MiningReport 审计。"""
        indices = load_project_index(library)
        if not indices:
            console.print("资产库中没有扫描索引；请先运行 history scan。")
            raise typer.Exit(code=1)
        selected = set(project or ())
        if selected:
            matched = [
                index for index in indices if index.project_id in selected or index.name in selected
            ]
            if not matched:
                console.print(f"未找到指定工程：{sorted(selected)}")
                raise typer.Exit(code=1)
            indices = matched
        asset_library = AssetLibrary(library)
        projects_mined, assets, skipped, warnings, summaries = _mine_projects(
            asset_library, indices, include_duplicates=include_duplicates
        )
        for summary in summaries:
            console.print(summary)
        for warning in warnings:
            console.print(f"告警：{warning}")
        console.print(
            f"模块发现完成：成功工程 {projects_mined}，资产 {assets}，跳过 {skipped}，"
            f"资产库总数 {len(asset_library.list_assets())}"
        )
        statistics = library_statistics(library)
        console.print(f"资产库统计：{json.dumps(statistics, ensure_ascii=False)}")

    @app.command("search")
    def cmd_search(
        query: Annotated[str, typer.Argument(help="检索关键词，如 电机驱动 / RS485 / 电源")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        category: Annotated[str | None, typer.Option("--category", help="按资产类别过滤")] = None,
        limit: Annotated[int, typer.Option("--limit", help="返回数量上限")] = 20,
        json_out: Annotated[
            Path | None, typer.Option("--json-out", help="导出检索结果 JSON")
        ] = None,
    ) -> None:
        """在本地资产库检索历史模块，输出匹配理由与已知问题。"""
        asset_library = AssetLibrary(library)
        result = asset_library.search(query, category=_parse_category(category), limit=limit)
        if json_out is not None:
            atomic_write_json(json_out, result.model_dump(mode="json"))
        console.print(f"命中 {result.total} 个资产（最多显示 {limit} 个）：")
        for match in result.matches:
            console.print(
                f"- {match.name} [{match.category.value}] 质量 {match.quality_level.value} "
                f"得分 {match.score} `{match.asset_id}`"
            )
            for reason in match.reasons[:2]:
                console.print(f"    理由：{reason}")
            for caveat in match.caveats[:3]:
                console.print(f"    注意：{caveat}")

    @app.command("list")
    def cmd_list(
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        category: Annotated[str | None, typer.Option("--category", help="按资产类别过滤")] = None,
        limit: Annotated[int, typer.Option("--limit", help="返回数量上限")] = 100,
    ) -> None:
        """列出本地资产库中的历史资产。"""
        asset_library = AssetLibrary(library)
        wanted = _parse_category(category)
        assets = [
            asset
            for asset in asset_library.list_assets()
            if wanted is None or asset.category == wanted
        ]
        console.print(f"资产总数 {len(assets)}：")
        for asset in sorted(assets, key=lambda item: (item.category.value, item.name))[:limit]:
            console.print(
                f"- `{asset.asset_id}` {asset.name} [{asset.category.value}/{asset.subcategory}] "
                f"质量 {asset.quality_level.value} 验证 {asset.validation_status.value} "
                f"来源 {asset.source_project_name} 修订 {asset.revision}"
            )

    @app.command("show")
    def cmd_show(
        asset_id: Annotated[str, typer.Argument(help="资产 ID")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        json_out: Annotated[
            Path | None, typer.Option("--json-out", help="导出完整资产 JSON")
        ] = None,
    ) -> None:
        """显示单个资产的来源、成员、端口、质量与已知问题。"""
        asset_library = AssetLibrary(library)
        asset = asset_library.get_asset(asset_id)
        if json_out is not None:
            atomic_write_json(json_out, asset.model_dump(mode="json"))
        console.print(asset.model_dump_json(indent=2))

    @app.command("review")
    def cmd_review(
        asset_id: Annotated[str, typer.Argument(help="资产 ID")],
        decision: Annotated[
            str,
            typer.Option(
                "--decision",
                help="REVIEWED / ELECTRICALLY_VERIFIED / BOARD_TESTED / REJECTED",
            ),
        ],
        reviewer: Annotated[str, typer.Option("--reviewer", help="真实工程师姓名/标识")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        note: Annotated[str, typer.Option("--note", help="审核说明")] = "",
        evidence: Annotated[
            list[str] | None,
            typer.Option("--evidence", help="电气/板级测试证据引用，可重复；高等级必填"),
        ] = None,
    ) -> None:
        """人工审核资产并记录质量等级；禁止 AI/Agent 标识代审。"""
        asset_library = AssetLibrary(library)
        updated = asset_library.review_asset(
            asset_id,
            decision=decision,
            reviewer=reviewer,
            note=note,
            evidence=list(evidence or []),
        )
        console.print(
            f"已记录人工审核：{updated.asset_id} 质量 {updated.quality_level.value}，"
            f"验证状态 {updated.validation_status.value}，审核人 {reviewer}"
        )

    @app.command("delete")
    def cmd_delete(
        asset_id: Annotated[str, typer.Argument(help="资产 ID")],
        confirm: Annotated[bool, typer.Option("--confirm", help="确认删除当前资产文件")] = False,
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
    ) -> None:
        """删除资产当前版本（历史版本保留在 asset_history 中）。"""
        if not confirm:
            console.print("拒绝删除：请显式传入 --confirm。")
            raise typer.Exit(code=1)
        AssetLibrary(library).delete_asset(asset_id)
        console.print(f"已删除资产当前版本：{asset_id}（历史版本仍保留）")

    @app.command("plan")
    def cmd_plan(
        requirement: Annotated[str, typer.Argument(help="自然语言硬件设计需求")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        use_llm: Annotated[
            bool,
            typer.Option(
                "--use-llm",
                help="尝试使用环境变量配置的 OpenAI 兼容模型；无配置时自动回退确定性解析",
            ),
        ] = False,
        output: Annotated[
            Path | None, typer.Option("--output", help="DesignPlan JSON 输出路径")
        ] = None,
        markdown: Annotated[
            Path | None, typer.Option("--markdown-out", help="可审查 Markdown 摘要输出路径")
        ] = None,
    ) -> None:
        """解析新设计需求，检索历史资产、裁决兼容性并生成 DesignPlan（不写 EDA）。"""
        asset_library = AssetLibrary(library)
        plan = plan_design(requirement, asset_library, use_llm=use_llm)
        plan_path = output or (asset_library.paths["plans"] / f"{plan.plan_id}.json")
        markdown_path = markdown or (asset_library.paths["plans"] / f"{plan.plan_id}.md")
        atomic_write_json(plan_path, plan.model_dump(mode="json"))
        atomic_write_text(markdown_path, render_plan_markdown(plan))
        if plan.llm_audit:
            audit_path = library / "llm_audit.jsonl"
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            with audit_path.open("a", encoding="utf-8", newline="\n") as handle:
                for record in plan.llm_audit:
                    handle.write(record.model_dump_json() + "\n")
        console.print(f"DesignPlan：{plan.plan_id}（{plan.status.value}）")
        console.print(f"JSON：{plan_path}")
        console.print(f"Markdown：{markdown_path}")
        console.print(
            f"选用资产 {len(plan.selected_assets)} 项，未覆盖/需重设计 {len(plan.redesign_items)} 项"
        )
        for selection in plan.selected_assets:
            console.print(
                f"- 选用 {selection.name} ×{selection.quantity}（{selection.compatibility_verdict.value}）"
            )
        for gap in plan.redesign_items:
            console.print(f"- 缺口 [{gap.category.value}] {gap.description}：{gap.reason}")
        console.print("注意：本命令仅生成规划，不执行真实 EDA 写入。")

    @app.command("extract")
    def cmd_extract(
        asset_id: Annotated[str, typer.Argument(help="要离线提取 CBB 的资产 ID")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        output_dir: Annotated[
            Path | None, typer.Option("--output", help="独立输出目录；默认库内 extractions/")
        ] = None,
        force: Annotated[
            bool, typer.Option("--force", help="允许在已存在同名目标目录时继续")
        ] = False,
    ) -> None:
        """使用既有离线 CBB 引擎从历史归档提取独立 CBB 文件（不写源工程/不实例化目标工程）。"""
        asset_library = AssetLibrary(library)
        asset = asset_library.get_asset(asset_id)
        root = output_dir or asset_library.paths["extractions"]
        try:
            result = extract_asset_cbb(asset, output_dir=root, library_root=library, force=force)
        except Exception as exc:  # noqa: BLE001
            console.print(f"离线 CBB 提取失败，未产生伪成功结果：{type(exc).__name__}: {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"离线 CBB 提取完成：{result.archive_path}")
        console.print(f"归档 SHA256：{result.archive_sha256}")
        console.print(f"清单：{result.manifest_path} | 审计：{result.audit_path}")
        console.print("未执行目标工程实例化；源工程只读、输出为独立副本。")

    @app.command("stats")
    def cmd_stats(
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
    ) -> None:
        """输出本地资产库统计信息。"""
        console.print(json.dumps(library_statistics(library), ensure_ascii=False, indent=2))

    @app.command("plan-from-json")
    def cmd_plan_from_json(
        requirement_json: Annotated[Path, typer.Argument(help="DesignRequirement JSON 文件")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        output: Annotated[
            Path | None, typer.Option("--output", help="DesignPlan JSON 输出路径")
        ] = None,
        markdown: Annotated[
            Path | None, typer.Option("--markdown-out", help="可审查 Markdown 摘要输出路径")
        ] = None,
    ) -> None:
        """从已审计的结构化需求 JSON 生成 DesignPlan（不调用模型）。"""
        raw = json.loads(requirement_json.read_text(encoding="utf-8"))
        requirement = DesignRequirement.model_validate(raw)
        asset_library = AssetLibrary(library)
        plan = build_design_plan(requirement, asset_library)
        plan_path = output or (asset_library.paths["plans"] / f"{plan.plan_id}.json")
        markdown_path = markdown or (asset_library.paths["plans"] / f"{plan.plan_id}.md")
        atomic_write_json(plan_path, plan.model_dump(mode="json"))
        atomic_write_text(markdown_path, render_plan_markdown(plan))
        console.print(f"DesignPlan：{plan.plan_id} | JSON：{plan_path} | Markdown：{markdown_path}")

    @app.command("contract")
    def cmd_contract(
        asset_id: Annotated[str, typer.Argument(help="资产 ID")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        save: Annotated[bool, typer.Option("--save", help="保存到库内 contracts/ 目录")] = False,
        json_out: Annotated[
            Path | None, typer.Option("--json-out", help="契约 JSON 输出路径")
        ] = None,
    ) -> None:
        """构建并显示单个历史资产的接口契约（不修改资产质量等级）。"""
        asset_library = AssetLibrary(library)
        asset = asset_library.get_asset(asset_id)
        contract = build_asset_contract(asset)
        if save:
            path = AssetContractStore(library).save(contract)
            console.print(f"契约已保存：{path}")
        if json_out is not None:
            atomic_write_json(json_out, contract.model_dump(mode="json"))
            console.print(f"契约 JSON：{json_out}")
        console.print(json.dumps(summarize_contract(contract), ensure_ascii=False, indent=2))
        for port in contract.ports:
            voltage = port.voltage_range
            current = port.current_range
            console.print(
                f"- {port.name} | {port.role.value}({port.role_status.value}) | "
                f"{port.electrical_type.value} | dir={port.direction.value} | "
                f"V={voltage.status.value}:{voltage.min_value}~{voltage.max_value} | "
                f"I={current.status.value}:{current.min_value}~{current.max_value} | "
                f"protocol={port.protocol}({port.protocol_status.value}) | "
                f"pins={port.pin_mapping_status.value}({len(port.pin_mapping)})"
            )
        if contract.unknown_fields:
            console.print(f"UNKNOWN/PARTIAL 字段数：{len(contract.unknown_fields)}")
        console.print("注意：契约只基于历史归档证据；UNKNOWN 不得自动视为兼容。")

    @app.command("contract-build")
    def cmd_contract_build(
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
    ) -> None:
        """为当前资产库全部资产生成并保存接口契约（不提升质量等级）。"""
        asset_library = AssetLibrary(library)
        assets = asset_library.list_assets()
        contracts = [build_asset_contract(asset) for asset in assets]
        store = AssetContractStore(library)
        store.save_all(contracts)
        unknown = sum(len(contract.unknown_fields) for contract in contracts)
        console.print(
            f"生成契约 {len(contracts)} 份，保存目录 {store.root}，"
            f"UNKNOWN/PARTIAL 字段总数 {unknown}"
        )
        console.print("契约生成不改写 assets/、不改写质量等级、不调用 EDA。")

    @app.command("compose")
    def cmd_compose(
        requirement: Annotated[str, typer.Argument(help="自然语言硬件设计需求")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        use_llm: Annotated[
            bool,
            typer.Option(
                "--use-llm",
                help="尝试使用环境变量配置的 OpenAI 兼容模型；无配置/失败自动回退确定性路径",
            ),
        ] = False,
        prefer_asset: Annotated[
            list[str] | None,
            typer.Option(
                "--prefer-asset",
                help="操作者显式首选资产 ID，可重复；仅缩小候选范围，不跳过兼容性与质量门禁",
            ),
        ] = None,
        output: Annotated[
            Path | None, typer.Option("--output", help="CompositionPlan JSON 输出路径")
        ] = None,
        markdown: Annotated[
            Path | None, typer.Option("--markdown-out", help="可审查 Markdown 输出路径")
        ] = None,
    ) -> None:
        """执行跨工程模块检索、契约兼容性分析与组合规划（不写 EDA）。"""
        asset_library = AssetLibrary(library)
        plan = plan_composition(
            requirement,
            asset_library,
            use_llm=use_llm,
            preferred_asset_ids=list(prefer_asset or ()),
        )
        plan_path = output or (asset_library.paths["plans"] / f"{plan.composition_id}.json")
        markdown_path = markdown or (asset_library.paths["plans"] / f"{plan.composition_id}.md")
        atomic_write_json(plan_path, plan.model_dump(mode="json"))
        atomic_write_text(markdown_path, render_composition_markdown(plan))
        if plan.llm_audit:
            audit_path = library / "llm_audit.jsonl"
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            with audit_path.open("a", encoding="utf-8", newline="\n") as handle:
                for record in plan.llm_audit:
                    handle.write(record.model_dump_json() + "\n")
        console.print(
            f"CompositionPlan：{plan.composition_id}（{plan.status.value}），"
            f"总体兼容性 {plan.overall_verdict.value}，跨工程来源 {plan.cross_project_source_count} 个"
        )
        console.print(f"JSON：{plan_path}")
        console.print(f"Markdown：{markdown_path}")
        for module in plan.modules:
            console.print(
                f"- {module.instance_id}：{module.asset_name}（{module.asset_id}，"
                f"{module.category.value}/{module.role}，来源 {module.source_project_name}，"
                f"质量 {module.quality_level.value}）"
            )
        for gap in plan.redesign_items:
            console.print(f"- 缺口 [{gap.category.value}] {gap.description}：{gap.reason}")
        if plan.execution_spec is not None:
            console.print(
                f"- 执行规格 {plan.execution_spec.execution_plan_id}："
                f"{plan.execution_spec.status}，CBB 实例 {len(plan.execution_spec.cbb_instances)} 个"
            )
        console.print("注意：本命令仅生成待人工确认的组合规划，不执行真实 EDA 写入。")

    @app.command("compose-plan")
    def cmd_compose_plan(
        composition_plan_json: Annotated[Path, typer.Argument(help="CompositionPlan JSON 文件")],
        library: Annotated[
            Path, typer.Option("--library", help="本地资产库目录")
        ] = DEFAULT_LIBRARY,
        output_root: Annotated[
            Path | None,
            typer.Option("--output-root", help="离线 CBB 提取独立输出根目录"),
        ] = None,
        force: Annotated[bool, typer.Option("--force", help="允许复用已存在的时间戳目录")] = False,
    ) -> None:
        """按 CompositionPlan 生成离线 CBB 提取与 SafeExecutor 待审批执行计划。"""
        try:
            plan = CompositionPlan.model_validate_json(
                composition_plan_json.read_text(encoding="utf-8")
            )
            asset_library = AssetLibrary(library)
            root = output_root or asset_library.paths["extractions"]
            result = prepare_cbb_execution_plan(
                plan, output_root=root, library_root=library, force=force
            )
        except Exception as exc:  # noqa: BLE001
            console.print(f"离线组合提取失败，未产生伪成功结果：{type(exc).__name__}: {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"离线组合提取目录：{result.output_dir}")
        console.print(f"SafeExecutor CBB 计划：{result.plan_path}")
        console.print(f"离线复核：{result.verification_path}（{result.verification_verdict}）")
        console.print(f"审计：{result.audit_path}")
        console.print(f"CBB 计划摘要：{result.cbb_plan_digest}")
        console.print(f"实例数：{result.instance_count}")
        console.print(
            "注意：本命令只做离线 CBB 提取与静态复核，未启动 EDA、未创建目标工程、"
            "未执行真实写入。真实写入必须使用真实人工审批令牌并通过 SafeExecutor。"
        )
        if result.verification_verdict != "OFFLINE_EXTRACTION_VERIFIED":
            raise typer.Exit(code=1)

    return app


def create_module_app() -> typer.Typer:
    """保留既有模块命令工厂导入路径。"""
    from .agent_cli import create_module_app as create_v2_app

    return create_v2_app()
