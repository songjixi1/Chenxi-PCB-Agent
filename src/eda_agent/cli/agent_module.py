"""母版核验、封装、检索和实例化的工具参数。所有声明也用于导出工具规格。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from eda_agent.circuit_composer.instantiation import (
    apply_standalone_cbb,
    prepare_standalone_cbb,
    publish_plan,
)
from eda_agent.eco_planner.additions import EcoBinding
from eda_agent.historical_assets.extraction import pack_standalone_module, review_standalone_module
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.historical_assets.module_check import (
    DEFAULT_NEIGHBOR_MIL,
    EquivalenceRebindDecision,
    check_module,
)
from eda_agent.historical_assets.module_review import review_summary

from .historical_cli import DEFAULT_LIBRARY


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class LibraryRequest(Request):
    library_root: Path = Field(DEFAULT_LIBRARY, description="本地脱源母版库根目录")


class ModuleCheck(LibraryRequest):
    """按 module_id 或 members 与 anchor 核验图归属、空间、电气冲突和等价候选。"""

    source: Path = Field(description="只读工程归档")
    module_id: str | None = None
    members: list[str] | None = Field(None, description="位号或 UID，显式选择时须指定锚点")
    anchor: str | None = None
    far_threshold_mil: float = Field(DEFAULT_NEIGHBOR_MIL, gt=0)
    decisions: Path | None = Field(None, description="工程师已裁定的绑定决策文件，禁止代填")

    def run(self) -> dict[str, Any]:
        rows = (
            TypeAdapter(list[EquivalenceRebindDecision]).validate_json(
                self.decisions.read_text(encoding="utf-8-sig")
            )
            if self.decisions
            else []
        )
        return check_module(**self.model_dump(exclude={"decisions"}), rebind_decisions=rows)


def _summary(
    card: dict[str, Any], review: dict[str, Any], *, detail: bool = False
) -> dict[str, Any]:
    keys = (
        "module_id",
        "revision",
        "name",
        "summary",
        "applicable_conditions",
        "private_nets",
        "maturity",
        "electrically_verified",
        "master_cbb_sha256",
        "card_digest",
    )
    result = {key: card[key] for key in keys}
    result.update(
        ports=[
            {key: p[key] for key in ("name", "net_class", "direction", "power_domain")}
            for p in card["ports"]
        ],
        bbox_mil=card["pcb_layout"]["bbox_mil"],
        component_count=len(card["components"]),
        integrity_verified=True,
        function_completeness=review if detail else review_summary(review),
    )
    if detail:
        result["components"] = [
            {key: part[key] for key in ("designator", "value", "mpn", "role")}
            for part in card["components"]
        ]
    return result


class ModulePack(LibraryRequest):
    """重算四维报告并离线发布独立母版。禁止覆盖版本，不提升电气验证等级。"""

    source: Path
    check_file: Path = Field(description="module check 输出的完整 JSON 文件")
    name: str
    summary: str
    applicable_conditions: list[str]
    port_aliases: dict[str, str] | None = None
    revision: int = Field(1, ge=1)

    def run(self) -> dict[str, Any]:
        report = json.loads(self.check_file.read_text(encoding="utf-8-sig"))
        if not isinstance(report, dict) or report.pop("ok", True) is not True:
            raise ValueError("需要成功核验的完整报告")
        card = pack_standalone_module(check=report, **self.model_dump(exclude={"check_file"}))
        saved = AssetLibrary(self.library_root).load_standalone_module(
            card["module_id"], card["revision"]
        )
        if saved["card_digest"] != card["card_digest"]:
            raise ValueError("已发布母版与核验卡片不一致")
        return _summary(saved, saved["function_completeness"])


class ModuleLibrary(LibraryRequest):
    """逐版本验包。list 列表，search 检索，show 查看，link-project 关联并登记工程库，register 核查或补登记，document-prepare 准备图注，document-export 导出单板，detach-prepare 原位解除引用和删除定义板预检。"""

    action: Literal[
        "list",
        "search",
        "show",
        "link-project",
        "document-prepare",
        "document-export",
        "detach-prepare",
        "register",
    ]
    source: Path | None = Field(None, description="标注专用的已验收重开归档")
    documentation: dict[str, Any] | None = Field(
        None, description="展示板名、功能、器件作用、端口、注意事项和出处"
    )
    receipt_id: str | None = Field(None, description="仅关联已验收本地工程库的回执编号")
    instance_id: str | None = Field(None, description="工程库中绑定当前版本的实例编号")
    query: str | None = Field(None, description="仅 search 需要，支持多个关键词")
    module_id: str | None = Field(None, description="show 与 link-project 需要")
    revision: int | None = Field(None, ge=1, description="show 默认最新版本，关联工程必须明确版本")
    require_complete: bool = Field(False, description="仅返回当前规则下结构完整且来源无缺口的版本")

    def _entry(
        self, card: dict[str, Any], review: dict[str, Any], *, detail: bool = False
    ) -> dict[str, Any]:
        from eda_agent.local_api import registered_notes

        entry = _summary(card, review, detail=detail)
        try:
            notes = registered_notes(self.library_root, card)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            entry["documentation_warning"] = "不能核实展示工程，以下为旧母版信息"
            return entry
        if notes:
            entry.update(
                summary=notes["function"],
                port_definitions=notes["ports"],
                documentation_receipt=notes["receipt_id"],
            )
            if detail:
                entry["documentation"] = notes
        return entry

    def run(self) -> dict[str, Any]:
        library = AssetLibrary(self.library_root)
        if self.action == "register":
            from eda_agent.local_api import register

            if (
                not self.module_id
                or not self.revision
                or self.model_fields_set - {"action", "library_root", "module_id", "revision"}
            ):
                raise ValueError("登记仅接受已关联的模块编号和版本")
            return register(self.library_root, self.module_id, self.revision)
        if self.action == "detach-prepare":
            from eda_agent.local_api import catalog_plan

            if (
                not self.receipt_id
                or not self.source
                or self.model_fields_set - {"action", "source", "receipt_id"}
            ):
                raise ValueError("分离仅接受标注成功的回执及重开归档")
            return catalog_plan(self.source, self.receipt_id)
        if self.action in ("document-prepare", "document-export"):
            from eda_agent.local_api import catalog_plan

            if (
                not self.receipt_id
                or not self.source
                or not self.documentation
                or self.model_fields_set - {"action", "source", "receipt_id", "documentation"}
            ):
                raise ValueError("模块标注需要单模块工程的回执、归档与说明")
            return catalog_plan(
                self.source,
                self.receipt_id,
                self.documentation,
                export=self.action == "document-export",
            )
        if self.documentation is not None or self.source is not None:
            raise ValueError("仅模块标注允许传入说明和来源")
        if self.action == "link-project":
            from eda_agent.local_api import link_project

            if (
                not self.module_id
                or not self.revision
                or not self.receipt_id
                or not self.instance_id
                or self.query is not None
                or self.require_complete
            ):
                raise ValueError("关联工程仅接受母版编号、版本、回执编号和实例编号")
            return link_project(
                self.library_root, self.module_id, self.revision, self.receipt_id, self.instance_id
            )
        if self.receipt_id is not None or self.instance_id is not None:
            raise ValueError("仅关联工程时可指定回执和实例")
        if self.action == "show":
            if not self.module_id or self.query is not None:
                raise ValueError("show 需要 module_id，不能指定 query")
            card = library.load_standalone_module(self.module_id, self.revision)
            review = review_standalone_module(self.library_root, card)
            if self.require_complete and not review["complete_for_reuse"]:
                raise ValueError("该版本缺少完整功能证据，请查看未筛选的 show 报告")
            return self._entry(card, review, detail=True)
        if self.module_id is not None or self.revision is not None:
            raise ValueError("仅 show 支持指定母版版本和身份")
        if self.action == "search":
            if not self.query or not self.query.strip():
                raise ValueError("search 需要非空 query")
            cards = library.search_standalone_modules(self.query)
        elif self.query is not None:
            raise ValueError("list 不接受 query")
        else:
            cards = library.list_standalone_modules()
        results = []
        for card in cards:
            review = review_standalone_module(self.library_root, card)
            if not self.require_complete or review["complete_for_reuse"]:
                results.append(self._entry(card, review))
        return {"modules": results, "count": len(results)}


class Instance(Request):
    module_id: str
    revision: int = Field(ge=1)
    instance_id: str
    eco: EcoBinding | None = Field(None, description="沿用补件分析返回的声明及核验摘要")
    target_designator: str | None = Field(None, description="仅单件可指定，重开必须保留此位号")
    port_net_map: dict[str, str | None] = Field(description="逐端口指定目标网络，null 表示保留原名")
    pcb_anchor_x_mil: float
    pcb_anchor_y_mil: float
    schematic_x_10mil: float | None = Field(None, description="可选，省略时自动排布原理图位置")
    schematic_y_10mil: float | None = Field(None, description="可选，省略时自动排布原理图位置")
    group_rotation_deg: float = Field(
        0, ge=0, le=270, multiple_of=90, json_schema_extra={"enum": [0, 90, 180, 270]}
    )
    material_bindings: dict[str, str] | None = Field(None, description="改值位号到已核验物料目录键")
    value_overrides: dict[str, Annotated[list[str], Field(min_length=2, max_length=2)]] | None = (
        Field(None, description="双端件位号到 [原值, 新值] 的映射")
    )


class InstantiatePlan(LibraryRequest):
    """按板宽高或 host_baseline 预检并发布派生实例及待审批计划，不改工程。"""

    instances_spec: list[Instance] = Field(min_length=1)
    require_complete: bool = Field(
        False, description="复用完整功能时设为 true，逐实例阻断缺件、未知、归属缺证及改值"
    )
    output_dir: Path = Field(description="未占用的独立派生目录")
    plan_id: str
    receiver_friendly_name: str
    board_width_mil: float | None = Field(None, gt=0)
    board_height_mil: float | None = Field(None, gt=0)
    host_baseline: Path | None = Field(None, description="只读非空宿主归档")
    host_connections: dict[str, Literal["SIGNAL", "POWER", "GROUND"]] | None = Field(
        None, description="明确允许接入的宿主网名及角色，必须与实际接入集合完全一致"
    )
    local_path: Path | None = Field(None, description="本地实验或工作副本的绝对接收路径")
    local_mode: Literal["", "ONLINE", "HALF_OFFLINE", "OFFLINE"] = ""
    label: str = "脱源母版实例化"
    description: str = ""
    arrange_silkscreen: bool = True
    auto_schematic_layout: bool = False

    def run(self) -> dict[str, Any]:
        return publish_plan(**self.model_dump())


class Instantiate(Request):
    """prepare 生成独立待签清单。apply 仅提交已签审批包，由执行器判定重开结果。"""

    action: Literal["prepare", "apply"]
    stage: Literal["full", "sync"] = Field("full", description="完整流程或仅同步并独立重开")
    plan_file: Path = Field(description="带摘要的 cbb_instantiation_plan.json")
    approval_mode: Literal["human", "lab"] = Field(
        "human", description="仅 prepare 使用，默认真人签名，lab 仅限原有本地实验委托"
    )
    manifest_file: Path | None = Field(None, description="prepare 专用，.work/evidence 下的新 JSON")
    account_uuid: str | None = Field(None, description="仅在线 prepare 需要工程师核对的目标账号")
    approval_file: Path | None = Field(None, description="apply 必须提供独立签署的审批包")
    evidence_dir: Path | None = Field(None, description="apply 必须提供独立空证据目录")

    def run(self) -> dict[str, Any]:
        if self.action == "prepare":
            if (
                self.manifest_file is None
                or self.approval_file is not None
                or self.evidence_dir is not None
            ):
                raise ValueError("预检只接受计划、待签清单路径及适用的目标账号")
            return prepare_standalone_cbb(
                self.plan_file,
                self.manifest_file,
                self.account_uuid,
                approval_mode=self.approval_mode,
                stage=self.stage,
            )
        if (
            self.manifest_file is not None
            or self.account_uuid is not None
            or "approval_mode" in self.model_fields_set
        ):
            raise ValueError("执行不得传入待签清单、自报账号或指定审批通道")
        if not self.approval_file or not self.evidence_dir:
            raise ValueError("执行必须提交独立签署的审批包和证据目录")
        args = self.plan_file, self.approval_file, self.evidence_dir
        receipt = (
            apply_standalone_cbb(*args, stage="sync")
            if self.stage == "sync"
            else apply_standalone_cbb(*args)
        )
        verdict = receipt.get("verdict")
        unrouted = verdict == "COMPLETED_LAYOUT_VERIFIED_UNROUTED"
        sync = self.stage == "sync" and verdict == "COMPLETED_SYNC_VERIFIED_REOPENED"
        ok = sync or (
            self.stage == "full" and (unrouted or verdict == "COMPLETED_VERIFIED_REOPENED")
        )
        if sync:
            return {
                k: receipt[k]
                for k in (
                    "verdict",
                    "checkpoint_file",
                    "archive_file",
                    "plan_digest",
                    "stage",
                    "reopened_archive_sha256",
                    "layout_verified",
                    "production_reuse_allowed",
                    "source_plan_digest",
                )
            } | dict(ok=True, next_action="以检查点离线复核布局，写新副本须另批")
        audit = (receipt.get("verification") or {}).get("pcb_quality_audit") or {}
        drc = audit.get("drc_analysis") or {}
        gate = receipt.get("quality_gate") or {}
        summary = {
            "ok": ok,
            "verdict": verdict,
            "drc_passed": drc.get("passed") is True,
            "drc_classification": drc.get("classification", gate.get("drc_classification")),
            "production_reuse_allowed": gate.get("production_reuse_allowed") is True,
        }
        if not ok:
            return {
                **summary,
                "error_code": "EXECUTION_FAILED",
                "message": "执行器未确认独立重开通过",
                "detail": receipt,
                "diagnostic": (receipt.get("verification") or {}).get("diagnostic"),
                "next_action": "人工核对失败回执，禁止自动重试",
            }
        return {
            **receipt,
            **summary,
            "next_action": "人工布线并复验 DRC" if unrouted else "人工审图并核对复用限制",
        }
