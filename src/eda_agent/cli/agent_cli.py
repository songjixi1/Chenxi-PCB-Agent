"""V2 工具目录。函数调用名与受控子命令共用参数模型、业务入口和错误格式。"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

import typer
from pydantic import Field, ValidationError

from eda_agent.local_api import PinSplit, PlacementLimit
from eda_agent.module_engine.manual_sources import Manual
from eda_agent.pcb_organizer.board_channels import SupplyDeclarations
from eda_agent.pcb_organizer.initial_layout import LayoutOptions
from eda_agent.pcb_organizer.mechanical_3d import MechanicalLimits

from .agent_eco import EcoRequest, run_eco
from .agent_module import (
    Instantiate,
    InstantiatePlan,
    ModuleCheck,
    ModuleLibrary,
    ModulePack,
    Request,
)
from .agent_project import (
    layout_apply,
    layout_apply_prepare,
    layout_check,
    layout_generate,
    layout_partition,
    project_check_3d,
    project_context,
    project_inspect,
    project_list,
    project_open_view,
    review_generated_layout,
)
from .agent_summary import SUMMARY_TOOLS, persist_full_evidence, summarize_tool_payload


def _parameters(model: type[Tool]) -> dict[str, Any]:
    """内联局部模型，去掉生成的英文标题和非标准路径格式，保留校验约束。"""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})
    schema.pop("description", None)

    def compact(node: Any) -> Any:
        if isinstance(node, list):
            return [compact(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            node = {**definitions[node["$ref"].split("/")[-1]], **node}
        return {
            key: compact(value)
            for key, value in node.items()
            # oneOf 的 kind 常量已唯一判别，OpenAPI mapping 内的 $defs 路径在内联后失效。
            if key not in ("$ref", "title", "discriminator")
            and not (key == "format" and value == "path")
        }

    return dict(compact(schema))


class Tools(Request):
    """导出受控工具。函数名可直接用作 eda-agent 子命令，参数以 JSON 文件提交。"""

    format: Literal["generic", "openai", "anthropic"] = "generic"

    def run(self) -> list[dict[str, Any]]:
        items = []
        for name, model in _TOOLS.items():
            entry: dict[str, Any] = {"name": name, "description": model.__doc__}
            entry["input_schema" if self.format == "anthropic" else "parameters"] = _parameters(
                model
            )
            if self.format == "openai":
                entry = {"type": "function", "function": entry}
            items.append(entry)
        return items


class Project(Request):
    """只读列出工程、查看摘要，或用独立可见窗口预览本地实验工程、副本和已验收的指定工程。"""

    action: Literal["list", "inspect", "open-view"]
    root: str | None = Field(None, min_length=1, description="仅 list 使用，默认当前目录")
    source: str | None = Field(
        None,
        min_length=1,
        description="inspect 接受归档或清单，open-view 仅限 .work/lab_projects 或 .work/copy_projects 下的 .eprj3",
    )

    def run(self) -> dict[str, Any]:
        if self.action == "list" and self.source is None:
            return project_list(self.root or ".")
        if self.action == "inspect" and self.source and self.root is None:
            return project_inspect(self.source)
        if self.action == "open-view" and self.source and self.root is None:
            return project_open_view(self.source)
        raise ValueError("list 只接受 root，inspect 和 open-view 只接受 source")


class ProjectContext(Request):
    """一次获取板框、锁定件、板面、封装、焊盘、网络、模块及风险。局部用 focus，单件查册用 manual_part。"""

    library_root: Path | None = Field(None, description="本地母版库，默认使用 module pack 的目录")
    reuse_history: bool = Field(True, description="查找仅布局复用候选，不导入任何电路")
    source: Path = Field(description="只读 .epro2、.eprj3 或统一图 JSON")
    supply_declarations: SupplyDeclarations | None = None
    focus: str | None = Field(
        None, min_length=1, description="module_id、module_uid 或唯一成员位号"
    )
    hop_limit: int = Field(1, ge=0, le=2)
    include_rules: bool = True
    manual_file: Path | None = Field(None, description="已核手册索引或上次完整上下文 JSON")
    manual_export: Path | None = Field(
        None, description="仅导出本次相关引文到新 JSON，不含工程和连线"
    )
    manual_entries: list[Manual] | None = Field(
        None,
        min_length=1,
        max_length=256,
        description="按原文补录的引文。仅作为参考，不能替代图板实接。完整结果可作为 manual_file 复用",
    )
    manual_part: str | None = Field(None, min_length=1, description="按位号或 UID 展开手册与脚表")
    manual_pdf: Path | None = Field(None, description="本地原文 PDF，须指定 manual_part")
    manual_pages: list[Annotated[int, Field(ge=1)]] | None = Field(
        None, min_length=1, max_length=8, description="从 1 开始的物理页码，默认首页"
    )
    max_top_height_mm: float | None = Field(None, ge=0, allow_inf_nan=False)
    expand: list[Annotated[str, Field(min_length=1)]] | None = Field(
        None, min_length=1, description="tree 批量展开模块、族或成员位号，包含手册、引脚和几何"
    )
    requirements: list[Annotated[str, Field(min_length=1)]] | None = Field(
        None, description="整板功能需求，作为用户声明单列"
    )
    tree_file: Path | None = Field(
        None, description="展开上次 tree 证据，本地工作工程已保存的变动自动刷新"
    )
    detail: Literal["summary", "full", "decision", "tree"] = Field(
        "summary", description="tree 按需展开，decision 全板决策，full 完整明细"
    )

    def run(self) -> dict[str, Any]:
        if self.manual_export:
            _check_output(self.manual_export)
        tree = self.detail == "tree"
        if not tree and (self.expand or self.tree_file or self.requirements):
            raise ValueError("展开功能树请使用 detail=tree")
        args = self.model_dump(
            exclude={"detail", "manual_export", "expand", "requirements", "tree_file"}
        )
        if tree:
            args.update(focus=None, functional_tree=True)
        result: dict[str, Any]
        if self.tree_file:
            if self.model_fields_set - {"detail", "source", "tree_file", "expand", "focus"}:
                raise ValueError("离线展开仅沿用既有引文与需求，变更输入请重新获取整板树")
            if self.tree_file.suffix.lower() != ".json":
                raise ValueError("离线展开需要完整功能树 JSON")
            result = json.loads(
                self.tree_file.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique
            )
            if (
                result.get("functional_tree", {}).get("version") != 1
                or result.get("tree_source") != str(self.source.resolve())
                or not result.get("ok")
            ):
                raise ValueError("功能树与所选来源不一致或证据不完整")
            result["offline_snapshot"] = True
            if result.get("manual_part"):
                raise ValueError("单件查册仅含该器件资料，展开其他模块请用整板功能树")
            if self.source.suffix.lower() == ".eprj3":
                from eda_agent.local_api import project_digest

                current = project_digest(self.source)
                if current != result["manual_review"]["summary"]["source_sha256"]:
                    # 缓存只供导航。手册与模块均从现有工程重算，不从旧 JSON 加载外部路径。
                    previous = result
                    result = project_context(**args)
                    if result["manual_review"]["summary"]["source_sha256"] != current:
                        raise ValueError("刷新期间现场再次变化，请重新读取工程")
                    result.update(
                        tree_source=str(self.source.resolve()),
                        requirements=previous["requirements"],
                        refreshed_from=previous["manual_review"]["summary"]["source_sha256"],
                    )

                    def membership(ctx: dict[str, Any]) -> dict[str, Any]:
                        return {
                            a: (n.get("module"), n.get("family"), n["members"])
                            for a, n in ctx["functional_tree"]["nodes"].items()
                        }

                    if membership(previous) != membership(result):
                        result["refresh_notice"] = "已按现场重新分区和查册，旧编号与额外声明需核对"
        else:
            result = project_context(**args)
        if tree:
            from .tree_view import select_nodes

            if not self.tree_file:
                result.update(
                    tree_source=str(self.source.resolve()), requirements=self.requirements or []
                )
            selectors = list(self.expand or [])
            if self.focus:
                selectors.append(self.focus)
            if self.manual_part:
                selectors.append(result["manual_review"]["instances"][0]["des"])
            if result.get("refresh_notice") and not result.get("offline_snapshot"):
                # 分区可能改变，旧编号不能默默指向另一组。保留可稳定解析的物理位号。
                current_parts = result["functional_tree"]["pinouts"]
                selectors = [s for s in selectors if s in current_parts]
            result["expanded"] = select_nodes(result, selectors)
        if self.manual_export:
            _save_json(self.manual_export, _encode(result["manual_index"]))
            result["manual_export"] = str(self.manual_export.absolute())
        return result


class ProjectCheck3D(MechanicalLimits):
    """只读审查双面限高、同面 3D 包围盒干涉与净距、插拔遮挡和局部限高。默认离线估算。"""

    source: Path = Field(description="工程 .epro2 或本地 .eprj3")
    obj_zip: Path | None = Field(
        None, description="同一工程的原生 OBJ 压缩包，与 use_live_obj 互斥"
    )
    use_live_obj: bool = Field(
        False, description="仅对 .work/lab_projects 或 .work/copy_projects 下的 .eprj3 只读采集 OBJ"
    )
    plan_file: Path | None = Field(
        None, description="可选候选布局 plan.json，审查新布局位姿的 3D 限高、同面净距与插拔走廊"
    )
    detail: Literal["summary", "full"] = Field(
        "summary", description="summary 返回摘要与本地证据路径，full 返回完整明细"
    )

    def run(self) -> dict[str, Any]:
        return project_check_3d(**self.model_dump(exclude={"detail"}))


class Partition(Request):
    """按原理图拓扑划分模块，列出共享保护和待人工裁定器件。"""

    source: str = Field(min_length=1, description="只读工程归档或统一电路图 JSON 路径")
    detail: Literal["summary", "full"] = Field(
        "summary", description="summary 返回摘要与本地证据路径，full 返回完整明细"
    )

    def run(self) -> dict[str, Any]:
        return layout_partition(self.source)


class SilkMove(Request):
    attr_id: str
    parent_pid: str
    designator: str
    before_x_mil: float
    before_y_mil: float
    before_angle_deg: float
    target_x_mil: float
    target_y_mil: float
    target_angle_deg: float
    font_size: float
    origin: str


class LayoutCheck(Request):
    """核验只读归档或叠加草案的碰撞、越界、净距、接口、并联去耦与丝印。"""

    source: str = Field(min_length=1, description="只读工程归档路径")
    supply_declarations: SupplyDeclarations | None = None
    manual_file: Path | None = Field(None, description="可选手册索引。完整计划使用已冻结的引文")
    draft_poses: dict[str, Annotated[list[float], Field(min_length=3, max_length=3)]] | None = (
        Field(None, description="位号到绝对 [x_mil, y_mil, angle_deg] 的映射，可只传变化项")
    )
    silk_moves: list[SilkMove] | None = Field(None, description="与草案位姿配套的位号移动清单")
    plan_file: Path | None = Field(None, description="生成的完整计划，不能另传草案或覆盖其约束")
    min_clearance_mil: float = Field(20.0, ge=0)
    board_margin_mil: float = Field(15.0, ge=0)
    detail: Literal["summary", "full"] = Field(
        "summary", description="summary 返回摘要与本地证据路径，full 返回完整明细"
    )

    def run(self) -> dict[str, Any]:
        if self.plan_file and self.model_fields_set - {"source", "plan_file", "detail"}:
            raise ValueError("检查完整计划时只接受 source 和 plan_file")
        return layout_check(**self.model_dump(exclude={"detail"}))


class LayoutGenerate(LayoutOptions):
    """只读生成初始 PCB 布局。核对 feasible、前后量化结果、位姿和丝印计划。"""

    library_root: Path | None = Field(None, description="本地母版库，默认使用 module pack 的目录")
    reuse_history: bool = Field(True, description="自动匹配本地母版，只复用现有器件相对位姿")
    history_only: bool = Field(
        False, description="仅调整已匹配模块，保持其余器件位姿，仍按整板整理丝印"
    )
    source: Path = Field(description="含完整图板的 .epro2 归档或本地 .eprj3 清单")
    repeat_placements: (
        dict[str, dict[str, Annotated[list[float], Field(min_length=3, max_length=3)]]] | None
    ) = Field(
        None,
        min_length=1,
        description="源核心位号到目标核心位号和绝对位姿的映射，须提交源模块完整草图",
    )
    manual_file: Path | None = Field(
        None, description="手册索引或完整上下文 JSON，按实际器件选择后随计划冻结"
    )
    plan_file: Path | None = Field(None, description="可选，另存完整计划到新 JSON 文件")
    checkpoint_file: Path | None = Field(
        None,
        description="独立重开通过的同步回执。按派生目标板面恢复，允许新增件草图、净距和板边余量",
    )
    base_plan_file: Path | None = Field(
        None,
        description="续改同源计划的输入草图。仅再传 source、变化的 draft_poses、可选 plan_file 和 detail，沿用全部约束与手册",
    )
    detail: Literal["summary", "full", "decision"] = Field(
        "summary", description="decision 合并当次布局复核与默认离线 3D 审查，full 返回完整计划"
    )

    def run(self) -> dict[str, Any]:
        if self.plan_file:
            _check_output(self.plan_file)
        if self.checkpoint_file:
            if self.model_fields_set - {
                "source",
                "checkpoint_file",
                "draft_poses",
                "plan_file",
                "detail",
                "min_clearance_mil",
                "board_margin_mil",
                "supply_declarations",
            }:
                raise ValueError("同步续接只允许新增件草图、净距、板边余量和供电声明")
        if self.base_plan_file:
            allowed = {"source", "base_plan_file", "draft_poses", "plan_file", "detail"}
            if not self.draft_poses or self.model_fields_set - allowed:
                raise ValueError("基于旧计划续改时仅可提交变化的 draft_poses，不能覆盖约束或手册")
        excluded = {"plan_file", "detail"}
        if "max_draft_shift_mil" not in self.model_fields_set:
            excluded.add("max_draft_shift_mil")
        report: dict[str, Any] = {}
        plan = layout_generate(
            history_report=report,
            **self.model_dump(
                exclude=excluded, exclude_unset=bool(self.base_plan_file or self.checkpoint_file)
            ),
        )
        extra = {"history_reuse": report} if report and self.detail != "full" else {}
        if self.detail == "decision":
            review = review_generated_layout(self.source, plan)
            path = None
            if plan["preflight"]["status"] == "READY":
                if self.plan_file:
                    _save_json(self.plan_file, _encode(plan))
                    path = str(self.plan_file.absolute())
                else:
                    path = persist_full_evidence("layout_plan", plan)
            return {**plan, "plan_file": path, "candidate_review": review, **extra}
        if self.plan_file and plan["preflight"]["status"] == "READY":
            _save_json(self.plan_file, _encode(plan))
            return {**plan, "plan_file": str(self.plan_file.absolute()), **extra}
        return {**plan, **extra}


class LayoutApplyPrepare(Request):
    """只读复核源归档和计划，为新副本、首次指定或已验收工作工程生成待签清单，交由受委托模型或工程师独立签批。"""

    source: Path = Field(description="原计划来源，支持 .epro2 或首次原位写回的同一 .eprj3")
    plan_file: Path = Field(description="layout generate 输出的完整计划")
    relayout: bool | None = Field(
        None, description="已登记本地工程纯布局默认核实现场位置更新，传 false 要求旧位置一致"
    )
    slug: str | None = Field(None, description="副本目录名，首次原位写回时可省略")
    friendly_name: str | None = Field(
        None, min_length=1, max_length=100, description="工程名，首次原位写回时可省略"
    )
    approval_channel: Literal["human", "model"] = Field(
        "human", description="模型受委托签发选 model，人工通道选 human。选择通道本身不授予写权限"
    )
    pin_sync: list[PinSplit] | None = Field(
        None,
        min_length=2,
        description="仅已登记工作工程现场续写。独立批准按当前原理图拆出支路，逐 UID、脚号、原网和新网限定",
    )
    writeback_target: Path | None = Field(
        None, description="首次原位写回的独立工作工程 .eprj3 绝对路径，须独立核实工程归属"
    )
    writeback_receipt: str | None = Field(
        None, pattern=r"^[a-f0-9]{64}$", description="原位写回最近验收的本地工作工程，传其回执编号"
    )
    readback_limits: dict[str, PlacementLimit] | None = Field(
        None, description="按移动件位号收紧位置和角度容差，可指定机械朝向"
    )

    def run(self) -> dict[str, Any]:
        args = self.model_dump()
        if self.relayout is None:
            args["relayout"] = bool(
                self.writeback_receipt
                and self.source.suffix.lower() == ".eprj3"
                and self.pin_sync is None
                and self.approval_channel == "human"
            )
        if self.writeback_target is not None or (
            self.writeback_receipt and self.source.suffix.lower() == ".eprj3"
        ):
            target = self.writeback_target or self.source
            if self.slug is None:
                args["slug"] = target.parent.parent.name
            if self.friendly_name is None:
                args["friendly_name"] = target.stem
        if not args["slug"] or not args["friendly_name"]:
            raise ValueError("新建副本或按回执续写须指定 slug 和 friendly_name")
        return layout_apply_prepare(**args)


class LayoutApply(Request):
    """凭独立一次性审批包布局本地副本或指定工作工程，保存后独立重开核验。禁止自动重试。"""

    approval_file: Path = Field(description="独立签发的一次性审批包 JSON")

    def run(self) -> dict[str, Any]:
        return layout_apply(self.approval_file)


class EcoAnalyze(EcoRequest):
    """只读推演补件、删模块、改值和换型，列出影响、保护、图板操作、BOM 差异与风险。"""

    def run(self) -> dict[str, Any]:
        return run_eco(self)


Tool = (
    Tools
    | Project
    | ProjectContext
    | ProjectCheck3D
    | Partition
    | LayoutCheck
    | LayoutGenerate
    | LayoutApplyPrepare
    | LayoutApply
    | ModuleCheck
    | ModulePack
    | ModuleLibrary
    | InstantiatePlan
    | Instantiate
    | EcoAnalyze
)
_TOOLS: dict[str, type[Tool]] = {
    "tools": Tools,
    "project": Project,
    "project_check_3d": ProjectCheck3D,
    "project_context": ProjectContext,
    "layout_partition": Partition,
    "layout_check": LayoutCheck,
    "layout_generate": LayoutGenerate,
    "layout_apply_prepare": LayoutApplyPrepare,
    "layout_apply": LayoutApply,
    "module_check": ModuleCheck,
    "module_pack": ModulePack,
    "module_library": ModuleLibrary,
    "module_instantiate_plan": InstantiatePlan,
    "module_instantiate": Instantiate,
    "eco_analyze": EcoAnalyze,
}

Input = Annotated[Path | None, typer.Option("--input-file", help="UTF-8 参数对象，可带 BOM")]
Output = Annotated[Path | None, typer.Option("--output-file", help="另存到新的 JSON 文件")]
JsonFlag = Annotated[bool, typer.Option("--json", help="使用 UTF-8 JSON（默认）")]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("输入含重复字段")
    return obj


def _encode(payload: object) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode()


def _error(code: str, message: str, detail: object) -> dict[str, Any]:
    return {"ok": False, "error_code": code, "message": message, "detail": detail}


def _validate_destination(path: Path) -> None:
    target = path.absolute()
    if (
        path.suffix.lower() != ".json"
        or path.is_reserved()
        or path.exists()
        or path.is_symlink()
        or path.resolve() != target
        or any(":" in part or part.endswith((".", " ")) for part in target.parts[1:])
    ):
        raise ValueError("请指定未占用且未重定向的 JSON 输出文件")
    work = Path(__file__).resolve().parents[3] / ".work"
    if (
        any(target.is_relative_to(work / name) for name in ("copy_projects", "lab_projects"))
        or any(
            p.parent == work / "evidence"
            and p.name.lower().startswith("layout_")
            and p.is_dir()
            and any(
                (p / name).exists() for name in ("manifest.json", "before.epro2", "receipt.json")
            )
            for p in target.parents
        )
        or any(p.is_dir() and any(p.glob("*.eprj3")) for p in target.parents)
    ):
        raise ValueError("计划与响应文件须放在工程和独立布局执行证据目录之外")


def _open_json(path: Path) -> BinaryIO:
    _validate_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _validate_destination(path)
    return path.open("xb")


def _save_json(path: Path, data: bytes) -> None:
    with _open_json(path) as stream:
        stream.write(data)


def _emit(
    payload: object,
    output: Path | BinaryIO | None = None,
    *,
    stdout_payload: object | None = None,
) -> None:
    data = _encode(payload) if output or stdout_payload is None else b""
    if output:
        try:
            with _open_json(output) if isinstance(output, Path) else output as stream:
                stream.write(data)
        except (OSError, ValueError, RuntimeError) as exc:
            payload = _error(
                "OUTPUT_ERROR",
                "另存失败，请先核对本次结果，禁止自动重试",
                {
                    "reason": str(exc),
                    "result": payload,
                },
            )
            stdout_payload = None
            data = _encode(payload)
    out_bytes = _encode(stdout_payload) if stdout_payload is not None else data
    # 绕开 Windows 管道的默认代码页，避免 Rich 对长行折行或插入控制符。
    sys.stdout.buffer.write(out_bytes)
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise typer.Exit(2)


def _check_output(path: Path, request: Tool | None = None) -> None:
    target = path.absolute()
    try:
        _validate_destination(path)
    except (OSError, ValueError, RuntimeError) as exc:
        _emit(_error("OUTPUT_ERROR", str(exc), str(path)))
    if isinstance(request, ProjectContext) and request.manual_export:
        dest = request.manual_export.absolute()
        if target.is_relative_to(dest) or dest.is_relative_to(target):
            _emit(_error("OUTPUT_ERROR", "手册索引和上下文响应文件不能重叠", str(path)))
    if isinstance(request, (LayoutGenerate, LayoutCheck, LayoutApplyPrepare, LayoutApply)):
        reserved = request.approval_file if isinstance(request, LayoutApply) else request.plan_file
        if reserved and (
            target.is_relative_to(reserved.absolute()) or reserved.absolute().is_relative_to(target)
        ):
            _emit(_error("OUTPUT_ERROR", "响应文件不能占用布局计划或审批包", str(path)))
    if isinstance(request, Project) and request.action == "open-view":
        _emit(_error("OUTPUT_ERROR", "只读预览仅返回标准输出，不接受响应文件", str(path)))
    if isinstance(request, InstantiatePlan):
        reserved = request.output_dir.resolve() / "cbb_instantiation_plan.json"
        if target == reserved:
            _emit(_error("OUTPUT_ERROR", "响应文件不能占用派生计划文件", str(path)))
    if isinstance(request, Instantiate):
        if request.manifest_file and target == request.manifest_file.resolve():
            _emit(_error("OUTPUT_ERROR", "响应文件不能占用待签清单", str(path)))
        if request.evidence_dir and target.is_relative_to(request.evidence_dir.resolve()):
            _emit(_error("OUTPUT_ERROR", "响应文件请放在独立执行证据目录之外", str(path)))


def _invoke(
    model: type[Tool],
    input_file: Path | None,
    output: Path | None,
    *,
    legacy: bool = False,
    **options: Any,
) -> None:
    receipt: BinaryIO | None = None
    try:
        if output:
            _check_output(output)
        data = (
            json.loads(input_file.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
            if input_file
            else {}
        )
        if not isinstance(data, dict):
            raise ValueError("工具输入必须是一个 JSON 对象")
        for key, value in options.items():
            if value is not None:
                if key == "supply_declarations" and isinstance(value, str):
                    value = json.loads(value, object_pairs_hook=_unique)
                    if not isinstance(value, list):
                        raise ValueError("供电声明必须为 JSON 数组")
                if key in data and data[key] != value:
                    raise ValueError(f"命令与输入文件中的 {key} 不一致")
                data[key] = value
        request = model.model_validate_json(_encode(data), strict=True)
        if output:
            _check_output(output, request)
            try:
                receipt = _open_json(output)
            except (OSError, ValueError, RuntimeError) as exc:
                _emit(_error("OUTPUT_ERROR", str(exc), str(output)))
                return
        result = request.run()
        if isinstance(result, dict) and not legacy:
            result = {"ok": True, **result}
        tool_name = next((n for n, m in _TOOLS.items() if m is model), "")
        stdout_result: object | None = None
        detail_mode = getattr(request, "detail", "full")
        if (
            isinstance(result, dict)
            and tool_name in SUMMARY_TOOLS
            and detail_mode in ("summary", "decision", "tree")
        ):
            if output and receipt:
                # 完整 JSON 先落盘到 output，stdout 仅发轻量摘要并指向同一证据文件。
                document = result
                if tool_name == "layout_generate" and detail_mode == "summary":
                    document = {k: v for k, v in result.items() if k != "history_reuse"}
                with receipt:
                    receipt.write(_encode(document))
                stdout_result = summarize_tool_payload(
                    tool_name, result, existing_evidence=output, mode=detail_mode
                )
                _emit(result, None, stdout_payload=stdout_result)
                return
            plan_path = getattr(request, "plan_file", None)
            stdout_result = summarize_tool_payload(
                tool_name,
                result,
                mode=detail_mode,
                existing_evidence=(
                    plan_path
                    if tool_name == "layout_generate"
                    and detail_mode == "summary"
                    and isinstance(plan_path, Path)
                    else getattr(request, "tree_file", None)
                    if result.get("offline_snapshot")
                    else None
                ),
            )
        _emit(result, receipt, stdout_payload=stdout_result)
    except typer.Exit:
        raise
    except ValidationError as exc:
        _emit(
            _error(
                "INVALID_ARGUMENT",
                "参数或契约校验失败",
                [{"field": e["loc"], "reason": e["type"]} for e in exc.errors(include_input=False)],
            ),
            receipt or output,
        )
    except Exception as exc:
        from eda_agent.local_api import diagnostic

        notes = getattr(exc, "__notes__", [])
        unknown = bool(notes) or "TIMEOUT_UNKNOWN" in str(exc)
        code = "TIMEOUT_UNKNOWN" if unknown else "REQUEST_REJECTED"
        message = "结果未知，冻结目标并只读对账" if unknown else "请求未完成"
        error = _error(
            code, message, {"reason": str(exc), "type": type(exc).__name__, "notes": notes}
        )
        if info := diagnostic(exc):
            error["diagnostic"] = info
        _emit(error, receipt or output)
    finally:
        if receipt is not None:
            receipt.close()


def _command(model: type[Tool], action: str | None = None) -> Callable[..., None]:
    def call(
        input_file: Input = None, output_file: Output = None, json_mode: JsonFlag = False
    ) -> None:
        _invoke(model, input_file, output_file, action=action)

    return call


def create_module_app() -> typer.Typer:
    app = typer.Typer(help="核验、封装、检索和实例化脱源母版", no_args_is_help=True)

    @app.command("check", help=ModuleCheck.__doc__)
    def check(
        source: Annotated[str | None, typer.Argument(help="只读源归档")] = None,
        library_root: Annotated[str | None, typer.Option("--library-root")] = None,
        module_id: Annotated[str | None, typer.Option()] = None,
        members: Annotated[list[str] | None, typer.Option("--member")] = None,
        anchor: Annotated[str | None, typer.Option()] = None,
        far_threshold_mil: Annotated[float | None, typer.Option()] = None,
        decisions: Annotated[str | None, typer.Option()] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(
            ModuleCheck,
            input_file,
            output_file,
            legacy=not (input_file or output_file or json_mode),
            source=source,
            library_root=library_root,
            module_id=module_id,
            members=members or None,
            anchor=anchor,
            far_threshold_mil=far_threshold_mil,
            decisions=decisions,
        )

    for action in (
        "list",
        "search",
        "show",
        "link-project",
        "document-prepare",
        "document-export",
        "detach-prepare",
        "register",
    ):
        app.command(action, help=ModuleLibrary.__doc__)(_command(ModuleLibrary, action))
    app.command("pack", help=ModulePack.__doc__)(_command(ModulePack))
    app.command("instantiate-plan", help=InstantiatePlan.__doc__)(_command(InstantiatePlan))

    @app.command("instantiate-prepare", help=Instantiate.__doc__)
    def prepare(
        plan_file: Annotated[str | None, typer.Option("--plan-file", help="待预检的计划")] = None,
        stage: Annotated[
            str | None, typer.Option("--stage", help="full 完整执行，sync 仅同步重开")
        ] = None,
        manifest_file: Annotated[
            str | None, typer.Option("--manifest-file", help=".work/evidence 下的新待签清单")
        ] = None,
        approval_mode: Annotated[
            str | None, typer.Option("--approval-mode", help="human（默认）或 lab（原实验委托）")
        ] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(
            Instantiate,
            input_file,
            output_file,
            action="prepare",
            plan_file=plan_file,
            manifest_file=manifest_file,
            approval_mode=approval_mode,
            stage=stage,
        )

    @app.command("instantiate-apply", help=Instantiate.__doc__)
    def apply_instances(
        stage: Annotated[str | None, typer.Option("--stage", help="须与待签阶段一致")] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(Instantiate, input_file, output_file, action="apply", stage=stage)

    return app


def register_agent_commands(app: typer.Typer) -> None:
    @app.command("tools", help=Tools.__doc__)
    def tools(
        style: Annotated[
            str | None, typer.Option("--format", help="generic / openai / anthropic")
        ] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(Tools, input_file, output_file, format=style)

    project = typer.Typer(
        help="只读工程清单、摘要、3D 机械审查与本地预览", invoke_without_command=True
    )

    @project.callback()
    def dispatch_project(
        ctx: typer.Context,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        if ctx.invoked_subcommand is None:
            _invoke(Project, input_file, output_file)
        elif input_file or output_file:
            _emit(_error("INVALID_ARGUMENT", "文件选项请放在子命令之后", None))

    for action in ("list", "inspect"):
        project.command(action, help=Project.__doc__)(_command(Project, action))

    @project.command("open-view", help="用独立可见窗口只读预览实验工程或工作副本")
    def open_view(
        source: Annotated[str | None, typer.Option("--source", help="本地 .eprj3 清单")] = None,
        input_file: Input = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(Project, input_file, None, action="open-view", source=source)

    @project.command("context", help=ProjectContext.__doc__)
    def context(
        library_root: Annotated[str | None, typer.Option("--library-root")] = None,
        reuse_history: Annotated[
            bool | None, typer.Option("--reuse-history/--no-reuse-history")
        ] = None,
        detail: Annotated[
            str | None, typer.Option("--detail", help="tree、decision、summary 或 full")
        ] = None,
        expand: Annotated[list[str] | None, typer.Option("--expand")] = None,
        requirements: Annotated[list[str] | None, typer.Option("--requirement")] = None,
        tree_file: Annotated[str | None, typer.Option("--tree-file")] = None,
        supply_declarations: Annotated[str | None, typer.Option(help="供电声明 JSON 数组")] = None,
        source: Annotated[str | None, typer.Option("--source")] = None,
        focus: Annotated[str | None, typer.Option("--focus")] = None,
        manual_file: Annotated[str | None, typer.Option("--manual-file")] = None,
        manual_part: Annotated[str | None, typer.Option("--manual-part")] = None,
        manual_export: Annotated[str | None, typer.Option("--manual-export")] = None,
        manual_pdf: Annotated[str | None, typer.Option("--manual-pdf")] = None,
        manual_pages: Annotated[list[int] | None, typer.Option("--manual-page")] = None,
        hop_limit: Annotated[int | None, typer.Option("--hop-limit")] = None,
        include_rules: Annotated[
            bool | None, typer.Option("--include-rules/--no-include-rules")
        ] = None,
        max_top_height_mm: Annotated[float | None, typer.Option("--max-top-height-mm")] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(
            ProjectContext,
            input_file,
            output_file,
            library_root=library_root,
            reuse_history=reuse_history,
            expand=expand or None,
            requirements=requirements or None,
            tree_file=tree_file,
            detail=detail,
            supply_declarations=supply_declarations,
            source=source,
            focus=focus,
            manual_file=manual_file,
            manual_part=manual_part,
            manual_export=manual_export,
            manual_pdf=manual_pdf,
            manual_pages=manual_pages or None,
            hop_limit=hop_limit,
            include_rules=include_rules,
            max_top_height_mm=max_top_height_mm,
        )

    @project.command("check-3d", help=ProjectCheck3D.__doc__)
    def check_3d(
        source: Annotated[str | None, typer.Option(help=".epro2 或本地 .eprj3")] = None,
        obj_zip: Annotated[str | None, typer.Option(help="同一工程的原生 OBJ 压缩包")] = None,
        live: Annotated[bool | None, typer.Option("--live", help="仅对白名单工程采集 OBJ")] = None,
        plan_file: Annotated[
            str | None, typer.Option("--plan-file", help="候选布局 plan.json（审查新布局位姿）")
        ] = None,
        max_top_height_mm: Annotated[float | None, typer.Option()] = None,
        max_bottom_height_mm: Annotated[float | None, typer.Option()] = None,
        enclosure_clearance_mm: Annotated[float | None, typer.Option()] = None,
        min_3d_clearance_mm: Annotated[float | None, typer.Option()] = None,
        plug_margin_mm: Annotated[float | None, typer.Option()] = None,
        keepout_zones: Annotated[str | None, typer.Option(help="局部限高区 JSON 数组")] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        zones = None
        if keepout_zones is not None:
            try:
                zones = json.loads(keepout_zones, object_pairs_hook=_unique)
                if not isinstance(zones, list):
                    raise ValueError("局部限高区必须为数组")
            except ValueError as exc:
                _emit(_error("INVALID_ARGUMENT", "--keepout-zones 格式无效", str(exc)), output_file)
        _invoke(
            ProjectCheck3D,
            input_file,
            output_file,
            source=source,
            obj_zip=obj_zip,
            use_live_obj=live,
            plan_file=plan_file,
            max_top_height_mm=max_top_height_mm,
            max_bottom_height_mm=max_bottom_height_mm,
            enclosure_clearance_mm=enclosure_clearance_mm,
            min_3d_clearance_mm=min_3d_clearance_mm,
            plug_margin_mm=plug_margin_mm,
            keepout_zones=zones,
        )

    layout = typer.Typer(help="模块分区、初始布局、检查与本地副本写回", no_args_is_help=True)
    layout.command("partition", help=Partition.__doc__)(_command(Partition))

    @layout.command("check", help=LayoutCheck.__doc__)
    def check_layout(
        supply_declarations: Annotated[str | None, typer.Option(help="供电声明 JSON 数组")] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(LayoutCheck, input_file, output_file, supply_declarations=supply_declarations)

    @layout.command("generate", help=LayoutGenerate.__doc__)
    def generate(
        history_only: Annotated[bool | None, typer.Option("--history-only")] = None,
        library_root: Annotated[str | None, typer.Option("--library-root")] = None,
        reuse_history: Annotated[
            bool | None, typer.Option("--reuse-history/--no-reuse-history")
        ] = None,
        detail: Annotated[
            str | None, typer.Option("--detail", help="decision 合并布局与离线 3D 复核")
        ] = None,
        design_policy: Annotated[
            str | None, typer.Option("--design-policy", help="advisory 或 strict")
        ] = None,
        supply_declarations: Annotated[str | None, typer.Option(help="供电声明 JSON 数组")] = None,
        source: Annotated[str | None, typer.Option("--source", help="只读源工程")] = None,
        plan_file: Annotated[str | None, typer.Option("--plan-file", help="新计划文件")] = None,
        checkpoint_file: Annotated[
            str | None, typer.Option("--checkpoint-file", help="同步检查点")
        ] = None,
        manual_file: Annotated[str | None, typer.Option("--manual-file")] = None,
        compact_outline: Annotated[
            bool | None, typer.Option("--compact-outline", help="启用自由板框紧凑面积压缩")
        ] = None,
        reserve_routing_channels: Annotated[
            bool | None,
            typer.Option(
                "--reserve-routing-channels/--no-reserve-routing-channels",
                help="按跨边界信号密度预留布线通道（默认开启）",
            ),
        ] = None,
        max_congestion_ratio: Annotated[
            float | None, typer.Option("--max-congestion-ratio", help="网格布线拥堵上限")
        ] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(
            LayoutGenerate,
            input_file,
            output_file,
            history_only=history_only,
            library_root=library_root,
            reuse_history=reuse_history,
            detail=detail,
            design_policy=design_policy,
            supply_declarations=supply_declarations,
            source=source,
            plan_file=plan_file,
            manual_file=manual_file,
            checkpoint_file=checkpoint_file,
            compact_outline=compact_outline,
            reserve_routing_channels=reserve_routing_channels,
            max_congestion_ratio=max_congestion_ratio,
        )

    @layout.command("apply-prepare", help=LayoutApplyPrepare.__doc__)
    def prepare_layout(
        source: Annotated[str | None, typer.Option("--source", help="只读源快照")] = None,
        plan_file: Annotated[str | None, typer.Option("--plan-file", help="待预检计划")] = None,
        slug: Annotated[str | None, typer.Option("--slug", help="专用目录名")] = None,
        approval_channel: Annotated[
            str | None, typer.Option("--approval-channel", help="受委托模型 model 或工程师 human")
        ] = None,
        writeback_target: Annotated[
            str | None,
            typer.Option("--writeback-target", help="首次原位指定独立工作工程清单绝对路径"),
        ] = None,
        writeback_receipt: Annotated[
            str | None, typer.Option("--writeback-receipt", help="原位写回所需的最近成功回执编号")
        ] = None,
        relayout: Annotated[
            bool | None, typer.Option("--relayout", help="从当前现场位姿重新布局")
        ] = None,
        friendly_name: Annotated[str | None, typer.Option("--friendly-name", help="副本名")] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(
            LayoutApplyPrepare,
            input_file,
            output_file,
            source=source,
            plan_file=plan_file,
            slug=slug,
            friendly_name=friendly_name,
            writeback_receipt=writeback_receipt,
            writeback_target=writeback_target,
            relayout=relayout,
            approval_channel=approval_channel,
        )

    @layout.command("apply", help=LayoutApply.__doc__)
    def apply_layout(
        approval_file: Annotated[
            str | None, typer.Option("--approval-file", help="已独立签署的审批包")
        ] = None,
        input_file: Input = None,
        output_file: Output = None,
        json_mode: JsonFlag = False,
    ) -> None:
        _invoke(LayoutApply, input_file, output_file, approval_file=approval_file)

    eco = typer.Typer(help="只读工程变更单", no_args_is_help=True)
    eco.command("analyze", help=EcoAnalyze.__doc__)(_command(EcoAnalyze))
    app.add_typer(project, name="project")
    app.add_typer(layout, name="layout")
    app.add_typer(create_module_app(), name="module")
    app.add_typer(eco, name="eco")

    # 外部调用方可以原样使用目录中的函数名，无须把 action 拼进命令行。
    for name, model in _TOOLS.items():
        if name not in ("tools", "project"):
            app.command(name, hidden=True, help=model.__doc__)(_command(model))


def run_cli(app: typer.Typer) -> None:
    """仅接管 V2 命令的参数解析错误。旧命令保留原有 Typer 输出和退出行为。"""
    if len(sys.argv) < 2 or (
        sys.argv[1] not in {*_TOOLS, "layout", "module", "eco"} and "--json" not in sys.argv
    ):
        app()
        return
    try:
        code = app(standalone_mode=False)
    except Exception as exc:
        sys.stdout.buffer.write(_encode(_error("INVALID_ARGUMENT", "命令行参数无效", str(exc))))
        raise SystemExit(2) from None
    raise SystemExit(code)
