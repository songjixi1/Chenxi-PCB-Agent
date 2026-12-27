"""面向大模型的受控离线只读工程工具集（覆盖案例 A 布局实验闭环、案例 B CBB 提取、案例 C ECO 改版）。

所有工具仅读取 UnifiedCircuitGraph / ModulePartitionResult / SandboxWorkspace，
绝不绕过 SafeExecutor 操作真实 EDA，也不生成未核验写授权；
全部诊断、冲突溯源、通道一致性和安全三清单均由真实图与几何数据动态计算，零工程位号/导线硬编码。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from math import dist
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.circuit_graph.source_guard import require_consistent_source
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.orchestrator.design_workflow import run_design_workflow
from eda_agent.pcb_organizer import (
    LayoutEvidence,
    load_layout_bundle,
    parse_layout_request,
    plan_layout,
)
from eda_agent.pcb_organizer.sandbox import (
    DEFAULT_STRATEGIES,
    HypothesisResult,
    LayoutStrategy,
    Pose,
    SandboxCandidate,
    SandboxWorkspace,
)


def _schematic_net(graph: c.UnifiedCircuitGraph, pin: c.PinEntity) -> str | None:
    """图侧缺证时，不把板侧派生值回显成原理图的独立证据。"""
    if graph.provenance.field_sources.get("pins.resolved_net") != c.DataSource.DERIVED:
        if pin.resolved_net is not None:
            return pin.resolved_net
    return pin.archive_net if pin.archive_net is not None else pin.live_net


@dataclass(frozen=True)
class AgentToolSpec:
    name: str
    case: str
    description: str
    parameters: dict[str, str]


class HardwareAgentToolkit:
    """将拓扑、几何、焊盘级 HPWL、冲突溯源、通用器件查询、CBB 与 ECO 能力封装为大模型可调用的确定性工具。"""

    def __init__(
        self,
        workspace: SandboxWorkspace,
        *,
        component_metadata: dict[str, dict[str, Any]] | None = None,
        layout_board: dict[str, Any] | None = None,
        layout_evidence: LayoutEvidence | None = None,
    ) -> None:
        self.ws = workspace
        self.graph = workspace.graph
        self.partition = workspace.partition
        self.topology = workspace.topology
        self.component_metadata: dict[str, dict[str, Any]] = component_metadata or {}
        self.layout_board = layout_board
        self.layout_evidence = layout_evidence

    @staticmethod
    def list_tools() -> tuple[AgentToolSpec, ...]:
        return (
            AgentToolSpec(
                name="inspect_board_summary",
                case="通用",
                description="读取整板功能摘要、电源/地资源、同构通道识别、固定锚点、可动器件、焊盘口径与既有历史问题",
                parameters={},
            ),
            AgentToolSpec(
                name="inspect_parts",
                case="通用",
                description="通用查询任意器件集合的完整属性（含补充采集的型号/LCSC/数据手册/电气参数）、引脚网络、封装面积、相对坐标、内部网络与边界网络",
                parameters={
                    "designators": "器件位号列表",
                    "anchor": "可选，相对坐标参考锚点位号",
                },
            ),
            AgentToolSpec(
                name="build_highlight_view",
                case="通用",
                description="将任意模块分析或降本方案校验并封装为可直接在交互式演示台 PCB 上高亮着色的结构化视图（支持红/黄/蓝分组、逐器件判定依据与柱状图对比）",
                parameters={
                    "title": "视图标题",
                    "focus": "聚焦/高亮器件列表（蓝）",
                    "delete": "拟删除器件列表（红）",
                    "replace": "拟替换/修改器件列表（黄）",
                },
            ),
            AgentToolSpec(
                name="inspect_channel_topology",
                case="案例A",
                description="查看驱动通道内部器件、焊盘级连接网及共享外部锚点关系",
                parameters={"channel_anchor": "可选，指定锚点位号"},
            ),
            AgentToolSpec(
                name="inspect_net_conflicts",
                case="通用",
                description="动态溯源工程中全部原理图与 PCB 网表不一致，返回真实局部导线分支 ID、同分支连通引脚与 PCB 实测网络",
                parameters={},
            ),
            AgentToolSpec(
                name="inspect_pair_gaps",
                case="案例A",
                description="查询指定器件对在基线或给定假设位姿下的 fullBBox、bodyBBox 与焊盘最小净距（mil）",
                parameters={
                    "pairs": "由两个位号组成的器件对列表",
                    "moves": "可选假设位姿 {位号: (x_mil, y_mil, angle_deg)}",
                },
            ),
            AgentToolSpec(
                name="test_layout_hypothesis",
                case="案例A",
                description="检验大模型提出的单件/多件坐标或正交旋转假设，返回硬约束校验、逐网焊盘级 HPWL 变化与工程反馈",
                parameters={"label": "假设说明", "moves": "{位号: (x_mil, y_mil, angle_deg)}"},
            ),
            AgentToolSpec(
                name="run_multi_strategy_layout",
                case="案例A",
                description="在真实原始布局基线上运行多套策略搜索并输出动态三清单（已排除碰撞/未验证净距/写入资格）与优缺点对照",
                parameters={
                    "strategies": "可选自定义策略列表，默认运行 4 套差异化策略（含单网零恶化策略）"
                },
            ),
            AgentToolSpec(
                name="run_unified_design_workflow",
                case="通用",
                description=(
                    "从自然语言需求串联历史资产检索、兼容性检查、跨工程组合、分栏质量门禁、"
                    "离线 PCB 初始布局优化与待审批评审包；严格区分整板质量通过与既有缺陷不恶化"
                ),
                parameters={
                    "requirement": "自然语言硬件设计需求",
                    "library_dir": "历史资产库目录，默认 .work/historical_assets",
                    "quality_report_paths": "可选：历史资产复用质量报告 JSON 或目录列表",
                    "prefer_asset_ids": "可选：操作者首选资产 ID 列表，不跳过兼容性与质量门禁",
                    "use_llm": "可选：是否尝试使用环境变量配置的 LLM 参与资产选择，默认否",
                },
            ),
            AgentToolSpec(
                name="plan_layout_optimization",
                case="案例A",
                description=(
                    "从自然语言布局需求生成只读布局计划：解析锚点/接口网络权重/位移上限，"
                    "保护全部可靠非公共信号网络不退化，并返回质量门禁与前后指标；"
                    "支持直接读取布局证据包目录，不写入真实 PCB"
                ),
                parameters={
                    "requirement": "自然语言布局需求",
                    "bundle_dir": "可选：布局证据包目录（graph.json、board.json、layout_evidence.json）",
                    "include_full_plan": "可选：是否同时返回完整 82/40 件计划对象，默认仅摘要",
                },
            ),
            AgentToolSpec(
                name="compare_candidates",
                case="案例A",
                description="汇总多套候选布局的综合指标对比与逐信号网 HPWL 变化矩阵，暴露局部网络恶化以便大模型发起下一轮调优",
                parameters={"candidates": "SandboxCandidate 列表"},
            ),
            AgentToolSpec(
                name="plan_cbb_extraction",
                case="案例B",
                description="从历史工程提取指定功能通道的可复用 CBB 提取分析方案（含四级成熟度声明与端口/依赖检查）",
                parameters={"anchor_designator": "目标通道锚点位号"},
            ),
            AgentToolSpec(
                name="plan_eco_channel_reduction",
                case="案例C",
                description="执行自然语言改版裁剪分析（如保留指定通道），动态计算待删件、释放共享引脚、候选电源退耦件与历史网表冲突",
                parameters={"keep_anchors": "需保留的通道锚点位号列表"},
            ),
        )

    def inspect_board_summary(self) -> dict[str, Any]:
        g = self.graph
        power_nets = sorted(
            k
            for k, net in g.nets.items()
            if net.power_symbol_names or net.net_class in (c.NetClass.POWER, c.NetClass.GROUND)
        )
        movable = sorted(
            comp.designator
            for u, comp in self.ws.components.items()
            if not comp.default_fixed and u in self.ws.owners
        )
        fixed_in_channels = sorted(
            comp.designator
            for u, comp in self.ws.components.items()
            if comp.default_fixed and u in self.ws.owners
        )
        m = self.ws.base_metrics
        return {
            "project_name": g.project.project_name,
            "project_uuid": g.project.project_uuid,
            "total_components": len(g.components),
            "total_pads": len(g.pads),
            "verified_pad_count": self.ws.verified_pad_count,
            "pad_metric_grade": self.ws.pad_metric_grade,
            "missing_pad_components": list(self.ws.missing_pad_components),
            "courtyard_bbox_count": self.ws.courtyard_count,
            "total_footprints": len(self.ws.shapes),
            "prohibited_regions_count": len(self.ws.prohibited_regions),
            "routing_tracks": g.pcb_routing_summary.track_count,
            "routing_vias": g.pcb_routing_summary.via_count,
            "board_area_mil2": round(self.ws.board_area_mil2, 3),
            "power_and_ground_nets": power_nets,
            "channels_detected": len(self.topology.groups),
            "isomorphic_channel_pairs": [list(p) for p in self.ws.consistency_pairs],
            "channel_movable_components": movable,
            "channel_fixed_components": fixed_in_channels,
            "unprojected_components": list(self.ws.unprojected_components),
            "shared_external_anchors": sorted(
                g.components[u].designator for u in self.topology.external
            ),
            "evaluated_signal_net_count": m.evaluated_signal_net_count,
            "evaluated_signal_pad_count": m.evaluated_signal_pad_count,
            "baseline_pad_internal_hpwl_mil": m.pad_internal_hpwl_mil,
            "baseline_pad_boundary_hpwl_mil": m.pad_boundary_hpwl_mil,
            "baseline_pad_total_hpwl_mil": m.pad_total_hpwl_mil,
            "baseline_origin_total_hpwl_mil": m.origin_total_hpwl_mil,
            "baseline_relative_consistency_dev_mil": m.relative_consistency_dev_mil,
            "baseline_top_full_bbox_overlaps": len(self.ws.base_top_full_overlaps),
            "baseline_full_bbox_overlaps_including_unprojected": len(self.ws.base_full_overlaps),
            "preexisting_issues": [
                {"code": i.code, "message": i.message, "details": i.details}
                for i in g.coverage.preexisting_issues
            ],
        }

    def _merged_props(self, uid: str) -> dict[str, Any]:
        comp = self.graph.components[uid]
        merged: dict[str, Any] = dict(comp.attributes)
        extra = (
            self.component_metadata.get(uid) or self.component_metadata.get(comp.designator) or {}
        )
        for k, v in extra.items():
            if v is not None and v != "" and not merged.get(k):
                merged[k] = v
        return merged

    def _component_areas_mm2(self, uid: str) -> tuple[float, float]:
        mil2_to_mm2 = 0.0254 * 0.0254
        comp_geom = self.ws.components[uid]
        full_area = 0.0
        body_area = 0.0
        if comp_geom.local_full is not None:
            x0, y0, x1, y1 = comp_geom.local_full
            full_area = round(abs(x1 - x0) * abs(y1 - y0) * mil2_to_mm2, 2)
        if comp_geom.local_body is not None:
            x0, y0, x1, y1 = comp_geom.local_body
            body_area = round(abs(x1 - x0) * abs(y1 - y0) * mil2_to_mm2, 2)
        return full_area, body_area

    def inspect_parts(
        self,
        designators: list[str] | tuple[str, ...],
        *,
        anchor: str | None = None,
    ) -> dict[str, Any]:
        """通用只读工程事实查询：支持任意器件集合的完整属性、引脚网络、封装面积、内部/边界网络与相对坐标。"""
        if not designators:
            raise ValueError("必须至少提供一个器件位号")
        uids: list[str] = []
        seen: set[str] = set()
        for raw_key in designators:
            key = raw_key.strip()
            if not key:
                continue
            uid = self.ws._resolve_uid(key)
            if uid not in seen:
                seen.add(uid)
                uids.append(uid)
        if not uids:
            raise ValueError("未解析出任何有效器件位号")

        anchor_uid = self.ws._resolve_uid(anchor.strip()) if anchor and anchor.strip() else uids[0]
        anchor_pose = self.ws.base_poses[anchor_uid]
        anchor_des = self.graph.components[anchor_uid].designator

        uid_set = set(uids)
        pins_by_uid: dict[str, list[c.PinEntity]] = defaultdict(list)
        for pin in self.graph.pins.values():
            if pin.component_unique_id in uid_set:
                pins_by_uid[pin.component_unique_id].append(pin)
        pads_by_pin: dict[str, list[c.PadEntity]] = defaultdict(list)
        for pad in self.graph.pads.values():
            if pad.component_unique_id in uid_set:
                for pk in pad.matched_pin_keys:
                    pads_by_pin[pk].append(pad)

        power_net_keys = {
            k
            for k, net in self.graph.nets.items()
            if net.power_symbol_names or net.net_class in (c.NetClass.POWER, c.NetClass.GROUND)
        }

        part_rows: list[dict[str, Any]] = []
        total_full = 0.0
        total_body = 0.0
        for uid in uids:
            comp = self.graph.components[uid]
            geom = self.ws.components[uid]
            pose = self.ws.base_poses[uid]
            props = self._merged_props(uid)
            full_mm2, body_mm2 = self._component_areas_mm2(uid)
            total_full += full_mm2
            total_body += body_mm2

            meta_skip_keys = {
                "3D Model",
                "3D Model Title",
                "3D Model Transform",
                "Add into BOM",
                "Channel ID",
                "Convert to PCB",
                "Datasheet",
                "Description",
                "Designator",
                "Device",
                "DeviceName",
                "Footprint",
                "FootprintName",
                "Group ID",
                "JLCPCB Part Class",
                "LCSC Part Name",
                "Manufacturer",
                "Manufacturer Part",
                "Name",
                "PCB Layer",
                "Reuse Block",
                "Supplier",
                "Supplier Footprint",
                "Supplier Part",
                "Symbol",
                "Unique ID",
                "Value",
            }
            extra_elec = {
                str(k): str(v)
                for k, v in sorted(props.items())
                if k not in meta_skip_keys and str(v).strip() not in ("", "-", "None")
            }
            pin_rows = []
            for pin in sorted(
                pins_by_uid[uid],
                key=lambda x: (len(str(x.pin_number or "")), str(x.pin_number or "")),
            ):
                pnum = str(pin.pin_number or "?")
                sch_net = _schematic_net(self.graph, pin)
                matched = pads_by_pin[pin.pin_key]
                pcb_nets = {p.pcb_net for p in matched}
                pcb_net = next(iter(pcb_nets)) if len(pcb_nets) == 1 else None
                pin_rows.append(
                    {
                        "pin_number": pnum,
                        "pin_name": pin.pin_name or "",
                        "schematic_net": sch_net,
                        "pcb_net": pcb_net,
                        "contact_state": pin.contact_state.value,
                        "pads": [p.model_dump(mode="json") for p in matched],
                        "net_conflict": pin.net_conflict
                        or any(p.match_state == c.EndpointMatchState.CONFLICT for p in matched),
                    }
                )

            part_rows.append(
                {
                    "designator": comp.designator,
                    "uid": uid,
                    "value": comp.value or props.get("Value"),
                    "manufacturer_part": props.get("Manufacturer Part"),
                    "manufacturer": props.get("Manufacturer"),
                    "supplier_part": props.get("Supplier Part"),
                    "footprint": props.get("Supplier Footprint") or props.get("3D Model Title"),
                    "jlcpcb_part_class": props.get("JLCPCB Part Class"),
                    "datasheet": props.get("Datasheet"),
                    "description": props.get("Description") or props.get("LCSC Part Name"),
                    "electrical_specs": extra_elec,
                    "side": geom.side,
                    "through_hole": geom.through_hole,
                    "angle_deg": pose.angle_deg,
                    "origin_mil": [pose.x_mil, pose.y_mil],
                    "relative_to_anchor_mil": [
                        round(pose.x_mil - anchor_pose.x_mil, 3),
                        round(pose.y_mil - anchor_pose.y_mil, 3),
                    ],
                    "full_bbox_area_mm2": full_mm2,
                    "body_bbox_area_mm2": body_mm2,
                    "pins": pin_rows,
                }
            )

        # 计算该器件集合的内部私有网络与对外边界网络
        internal_nets: list[dict[str, Any]] = []
        boundary_nets: list[dict[str, Any]] = []
        for net_key, net in sorted(self.graph.nets.items()):
            if net.is_explicit_empty or not net.pin_keys:
                continue
            in_eps: list[str] = []
            out_eps: list[str] = []
            for pk in net.pin_keys:
                net_pin = self.graph.pins.get(pk)
                if net_pin is None or net_pin.component_unique_id not in self.graph.components:
                    continue
                des = self.graph.components[net_pin.component_unique_id].designator
                lbl = f"{des}.{net_pin.pin_number or '?'}"
                if net_pin.component_unique_id in uid_set:
                    in_eps.append(lbl)
                else:
                    out_eps.append(lbl)
            if not in_eps:
                continue
            in_sorted = sorted(set(in_eps))
            out_sorted = sorted(set(out_eps))
            if not out_sorted:
                internal_nets.append({"net": net_key, "endpoints": in_sorted})
            else:
                boundary_nets.append(
                    {
                        "net": net_key,
                        "is_power_or_ground": net_key in power_net_keys,
                        "internal_endpoints": in_sorted,
                        "external_endpoint_count": len(out_sorted),
                        "external_endpoints_sample": out_sorted[:12],
                    }
                )

        return {
            "component_count": len(part_rows),
            "anchor": anchor_des,
            "total_full_bbox_area_mm2": round(total_full, 2),
            "total_body_bbox_area_mm2": round(total_body, 2),
            "parts": part_rows,
            "internal_nets": internal_nets,
            "boundary_nets": boundary_nets,
        }

    def build_highlight_view(
        self,
        *,
        title: str,
        summary: str = "",
        focus: list[str] | tuple[str, ...] = (),
        delete: list[str] | tuple[str, ...] = (),
        replace: list[str] | tuple[str, ...] = (),
        notes: dict[str, str] | None = None,
        bars: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """校验任意模块高亮/降本方案分组并自动核算精确件数与封装面积（杜绝人工数错）。"""

        def _resolve_list(items: list[str] | tuple[str, ...]) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            for raw in items:
                k = raw.strip()
                if not k:
                    continue
                uid = self.ws._resolve_uid(k)
                des = self.graph.components[uid].designator
                if des not in seen:
                    seen.add(des)
                    out.append(des)
            return out

        focus_list = _resolve_list(focus)
        delete_list = _resolve_list(delete)
        replace_list = _resolve_list(replace)

        overlap = (
            (set(focus_list) & set(delete_list))
            | (set(focus_list) & set(replace_list))
            | (set(delete_list) & set(replace_list))
        )
        if overlap:
            raise ValueError(f"同一器件不能同时属于多个高亮分组：{', '.join(sorted(overlap))}")

        total_board_parts = len(self.graph.components)
        total_board_full_mm2 = round(
            sum(self._component_areas_mm2(u)[0] for u in self.graph.components), 2
        )

        def _group_area(des_list: list[str]) -> float:
            return round(
                sum(self._component_areas_mm2(self.ws._resolve_uid(d))[0] for d in des_list), 2
            )

        focus_area = _group_area(focus_list)
        delete_area = _group_area(delete_list)
        replace_area = _group_area(replace_list)
        kept_count = total_board_parts - len(delete_list)
        resolved_notes: dict[str, str] = {}
        for k, v in (notes or {}).items():
            uid = self.ws._resolve_uid(k)
            resolved_notes[self.graph.components[uid].designator] = str(v)

        return {
            "title": title,
            "summary": summary,
            "focus": focus_list,
            "delete": delete_list,
            "replace": replace_list,
            "notes": resolved_notes,
            "bars": list(bars or []),
            "stats": {
                "board_total_components": total_board_parts,
                "board_total_full_bbox_area_mm2": total_board_full_mm2,
                "focus_count": len(focus_list),
                "focus_full_bbox_area_mm2": focus_area,
                "delete_count": len(delete_list),
                "delete_full_bbox_area_mm2": delete_area,
                "delete_area_pct": round(delete_area / total_board_full_mm2 * 100.0, 1)
                if total_board_full_mm2
                else 0.0,
                "replace_count": len(replace_list),
                "replace_full_bbox_area_mm2": replace_area,
                "remaining_components_after_delete": kept_count,
            },
        }

    def inspect_channel_topology(self, channel_anchor: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for grp in self.topology.groups:
            anchor_des = self.graph.components[grp.anchor].designator
            if channel_anchor and anchor_des != channel_anchor:
                continue
            members_detail = []
            for u in grp.members:
                comp = self.ws.components[u]
                members_detail.append(
                    {
                        "designator": comp.designator,
                        "uid": u,
                        "value": comp.value,
                        "side": comp.side,
                        "angle_deg": comp.angle_deg,
                        "origin": list(comp.origin),
                        "fixed": comp.default_fixed,
                        "fixed_reasons": list(comp.fixed_reasons),
                        "pads": [{"pad": p.pad_number, "net": p.net_name} for p in comp.pads],
                    }
                )
            internal_nets = []
            external_nets = []
            for link in self.ws.reliable_links:
                if link.resource:
                    continue
                touch = [u for u in link.endpoints if u in grp.members]
                if not touch:
                    continue
                entry = {
                    "net": link.key,
                    "endpoints": [self.graph.components[u].designator for u in link.endpoints],
                    "pad_hpwl_mil": self.ws.base_metrics.net_pad_hpwl_mil[link.key],
                    "origin_hpwl_mil": self.ws.base_metrics.net_origin_hpwl_mil[link.key],
                }
                if len(touch) == len(link.endpoints):
                    internal_nets.append(entry)
                else:
                    external_nets.append(entry)
            rows.append(
                {
                    "group_key": grp.key,
                    "anchor": anchor_des,
                    "mean_radius_mil": self.ws.base_metrics.mean_radius_mil[grp.key],
                    "members": members_detail,
                    "internal_signal_nets": internal_nets,
                    "external_signal_nets": external_nets,
                }
            )
        return rows

    def inspect_net_conflicts(self) -> list[dict[str, Any]]:
        """动态从图谱的 pins / pads / local_wires 中溯源全部原理图与 PCB 网表不一致（零硬编码）。"""
        g = self.graph
        # 索引：pin_key -> 触及该引脚的局部导线分支
        branches_by_pin: dict[str, list[c.LocalWireBranch]] = defaultdict(list)
        for br in g.local_wires.values():
            for pk in br.connected_pin_keys:
                branches_by_pin[pk].append(br)

        def _pin_label(pk: str) -> str:
            pin = g.pins.get(pk)
            if pin is None:
                return pk
            comp = g.components.get(pin.component_unique_id)
            des = comp.designator if comp else pin.component_unique_id
            return f"{des}.{pin.pin_number or '?'}"

        findings: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()

        # 优先扫描标记了 net_conflict 的引脚或与匹配焊盘网络不一致的焊盘
        for pad in sorted(g.pads.values(), key=lambda p: p.pad_key):
            comp = g.components.get(pad.component_unique_id)
            des = comp.designator if comp else pad.component_unique_id
            for pk in pad.matched_pin_keys:
                pin = g.pins.get(pk)
                if pin is None:
                    continue
                sch_net = _schematic_net(g, pin)
                pcb_net = pad.pcb_net
                if (
                    not pin.net_conflict
                    and pad.match_state != c.EndpointMatchState.CONFLICT
                    and (sch_net == pcb_net or sch_net is None or pcb_net is None)
                ):
                    continue
                key = (pad.pad_key, pk)
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                wire_evidence = []
                for br in branches_by_pin.get(pk, ()):
                    wire_evidence.append(
                        {
                            "page_doc_uuid": br.page_doc_uuid,
                            "wire_id": br.wire_id,
                            "line_group_id": br.line_group_id,
                            "explicit_net_name": br.explicit_net_name,
                            "connected_pins": sorted(_pin_label(x) for x in br.connected_pin_keys),
                        }
                    )
                pcb_peers = sorted(
                    {
                        f"{g.components[p2.component_unique_id].designator}.{p2.pad_number or '?'}"
                        for p2 in g.pads.values()
                        if pcb_net
                        and p2.pcb_net == pcb_net
                        and p2.component_unique_id in g.components
                    }
                )
                findings.append(
                    {
                        "endpoint": f"{des}.{pad.pad_number or pin.pin_number or '?'}",
                        "pad_key": pad.pad_key,
                        "pin_key": pk,
                        "schematic_net": sch_net,
                        "pcb_net": pcb_net,
                        "archive_net": pin.archive_net,
                        "live_net": pin.live_net,
                        "resolved_net": pin.resolved_net,
                        "pcb_net_peers": pcb_peers,
                        "schematic_local_wires": wire_evidence,
                        "classification": "SCHEMATIC_PCB_NETLIST_MISMATCH",
                        "objective_note": (
                            f"端点 {des}.{pad.pad_number or '?'} 在原理图侧归属网络 {sch_net}，"
                            f"在 PCB 侧归属网络 {pcb_net}（同网焊盘：{', '.join(pcb_peers) or '无'}）；"
                            "该证据仅表明原理图与 PCB 网表不一致，需由工程师结合设计意图核定正确连接。"
                        ),
                    }
                )

        # 补充 coverage.preexisting_issues 中未覆盖的其他冲突项
        for issue in g.coverage.preexisting_issues:
            already = any(
                (
                    issue.details.get("pin_key") is not None
                    and f.get("pin_key") == issue.details["pin_key"]
                    and f.get("pad_key") == issue.details.get("pad_key", f.get("pad_key"))
                )
                or (issue.target is not None and f.get("pad_key") == issue.target.local_id)
                for f in findings
            )
            if not already:
                findings.append(
                    {
                        "endpoint": str(issue.details.get("designator") or issue.code),
                        "code": issue.code,
                        "message": issue.message,
                        "details": issue.details,
                        "classification": "PREEXISTING_DIAGNOSTIC",
                        "objective_note": issue.message,
                    }
                )
        return findings

    def inspect_pair_gaps(
        self,
        pairs: list[tuple[str, str]],
        moves: dict[str, tuple[float, float, float]] | None = None,
    ) -> list[dict[str, Any]]:
        """查询任意器件对在基线或假设位姿下的 fullBBox / bodyBBox / 最小焊盘间距（mil）。"""
        poses = dict(self.ws.base_poses)
        if moves:
            for k, v in moves.items():
                uid = self.ws._resolve_uid(k)
                poses[uid] = Pose(v[0], v[1], v[2])
        return self.ws.inspect_pair_gaps(pairs, poses)

    def test_layout_hypothesis(
        self,
        label: str,
        moves: dict[str, tuple[float, float, float]],
        *,
        strategy: LayoutStrategy | None = None,
    ) -> HypothesisResult:
        pose_map = {k: Pose(v[0], v[1], v[2]) for k, v in moves.items()}
        return self.ws.evaluate_hypothesis(label, pose_map, strategy=strategy)

    def run_multi_strategy_layout(
        self, strategies: tuple[LayoutStrategy, ...] = DEFAULT_STRATEGIES
    ) -> list[SandboxCandidate]:
        return [self.ws.optimize_strategy(s) for s in strategies]

    def run_unified_design_workflow(
        self,
        requirement: str,
        library_dir: str | None = None,
        quality_report_paths: list[str] | None = None,
        prefer_asset_ids: list[str] | None = None,
        use_llm: bool = False,
        layout_requirement: str | None = None,
    ) -> dict[str, Any]:
        """需求 → 历史资产组合 → 分栏质量门禁 → 初始布局 → 待审批评审包。"""
        library_path = Path(library_dir or ".work/historical_assets")
        if not (library_path / "asset_manifest.json").is_file():
            return {
                "status": "ERROR",
                "error": f"历史资产库不存在或未构建：{library_path}",
            }
        try:
            result = run_design_workflow(
                requirement,
                AssetLibrary(library_path),
                quality_report_paths=[Path(item) for item in (quality_report_paths or ())],
                preferred_asset_ids=list(prefer_asset_ids or ()),
                use_llm=use_llm,
                layout_requirement=layout_requirement,
            )
            return result.summary()
        except (ValueError, OSError) as exc:
            return {"status": "ERROR", "error": str(exc)}

    def plan_layout_optimization(
        self,
        requirement: str,
        bundle_dir: str | None = None,
        include_full_plan: bool = False,
    ) -> dict[str, Any]:
        """自然语言需求 → 只读布局计划；不产生写授权。"""
        try:
            if bundle_dir:
                bundle = load_layout_bundle(Path(bundle_dir))
                graph = bundle.graph
                board = bundle.board
                evidence = bundle.evidence
                partition = bundle.partition
            else:
                if self.layout_board is None or self.layout_evidence is None:
                    return {
                        "status": "ERROR",
                        "error": "当前工具会话未加载布局证据包；请提供 bundle_dir",
                    }
                graph = self.graph
                board = self.layout_board
                evidence = self.layout_evidence
                partition = self.partition
            request = parse_layout_request(requirement, graph)
            outcome = plan_layout(
                graph,
                evidence=evidence,
                board=board,
                request=request,
                partition=partition,
            )
            summary = outcome.summary()
            if include_full_plan:
                summary["full_plan"] = outcome.to_dict()
            return summary
        except (ValueError, OSError) as exc:
            return {"status": "ERROR", "error": str(exc)}

    def compare_candidates(self, candidates: list[SandboxCandidate]) -> dict[str, Any]:
        """生成多套候选方案的综合指标对比与逐信号网变化矩阵，供大模型自主发现局部退化并迭代。"""
        base = self.ws.base_metrics
        summary_rows = []
        changed_nets: set[str] = set()
        for cand in candidates:
            after = cand.after
            hpwl_delta = round(after.pad_total_hpwl_mil - base.pad_total_hpwl_mil, 4)
            pct = (
                round(hpwl_delta / base.pad_total_hpwl_mil * 100.0, 2)
                if base.pad_total_hpwl_mil
                else 0.0
            )
            changed_nets.update(cand.net_pad_deltas.keys())
            summary_rows.append(
                {
                    "strategy_name": cand.strategy.name,
                    "status": cand.status,
                    "pad_total_hpwl_mil": after.pad_total_hpwl_mil,
                    "pad_hpwl_delta_mil": hpwl_delta,
                    "pad_hpwl_delta_pct": pct,
                    "pad_internal_delta_mil": round(
                        after.pad_internal_hpwl_mil - base.pad_internal_hpwl_mil, 4
                    ),
                    "pad_boundary_delta_mil": round(
                        after.pad_boundary_hpwl_mil - base.pad_boundary_hpwl_mil, 4
                    ),
                    "relative_consistency_dev_mil": after.relative_consistency_dev_mil,
                    "avg_mean_radius_mil": after.avg_mean_radius_mil,
                    "moved_count": after.moved_count,
                    "rotated_count": after.rotated_count,
                    "total_movement_mil": after.total_movement_mil,
                    "worsened_nets_count": cand.worsened_nets_count,
                    "improved_nets_count": cand.improved_nets_count,
                    "resolved_top_overlaps": list(cand.resolved_top_overlaps),
                    "write_eligibility": cand.disclosure.write_eligibility,
                }
            )

        per_net_matrix = []
        for net_key in sorted(changed_nets):
            row: dict[str, Any] = {
                "net": net_key,
                "baseline_pad_hpwl_mil": base.net_pad_hpwl_mil.get(net_key, 0.0),
                "deltas_mil": {
                    cand.strategy.name: cand.net_pad_deltas.get(net_key, 0.0) for cand in candidates
                },
            }
            per_net_matrix.append(row)

        return {
            "metric_scope": (
                f"通道相关 {base.evaluated_signal_net_count} 条可靠非公共信号网、"
                f"{base.evaluated_signal_pad_count} 个焊盘端点（全板共 {len(self.graph.pads)} 焊盘）"
            ),
            "baseline": {
                "pad_total_hpwl_mil": base.pad_total_hpwl_mil,
                "pad_internal_hpwl_mil": base.pad_internal_hpwl_mil,
                "pad_boundary_hpwl_mil": base.pad_boundary_hpwl_mil,
                "relative_consistency_dev_mil": base.relative_consistency_dev_mil,
                "avg_mean_radius_mil": base.avg_mean_radius_mil,
                "top_full_bbox_overlaps": len(self.ws.base_top_full_overlaps),
                "full_bbox_overlaps_including_unprojected": len(self.ws.base_full_overlaps),
            },
            "candidates_summary": summary_rows,
            "per_signal_net_deltas": per_net_matrix,
        }

    def plan_cbb_extraction(self, anchor_designator: str) -> dict[str, Any]:
        """案例 B：从历史工程提取指定通道的可复用 CBB 提取分析方案（无固定端口数硬编码）。"""
        grp = next(
            (
                g
                for g in self.topology.groups
                if self.graph.components[g.anchor].designator == anchor_designator
            ),
            None,
        )
        if grp is None:
            raise ValueError(f"未找到锚点为 {anchor_designator} 的功能通道")

        anchor_pose = self.ws.base_poses[grp.anchor]
        member_set = set(grp.members)

        core_members = []
        has_bottom_or_th = False
        for u in grp.members:
            comp = self.ws.components[u]
            pose = self.ws.base_poses[u]
            if comp.side != "Top" or comp.through_hole:
                has_bottom_or_th = True
            role = (
                "通道主锚点器件"
                if u == grp.anchor
                else (
                    f"{comp.side}面通孔/接口器件"
                    if comp.side != "Top" or comp.through_hole
                    else "通道私有外围器件"
                )
            )
            core_members.append(
                {
                    "designator": comp.designator,
                    "uid": u,
                    "value": comp.value,
                    "footprint_uuid": self.graph.components[u].footprint_uuid,
                    "side": comp.side,
                    "through_hole": comp.through_hole,
                    "angle_deg": comp.angle_deg,
                    "relative_to_anchor_mil": [
                        round(pose.x_mil - anchor_pose.x_mil, 3),
                        round(pose.y_mil - anchor_pose.y_mil, 3),
                    ],
                    "role": role,
                }
            )

        internal_nets: list[dict[str, Any]] = []
        external_ports: list[dict[str, Any]] = []
        power_ports: list[dict[str, Any]] = []
        unreliable_signal_nets: list[str] = []
        for link in self.topology.links:
            inside = [u for u in link.endpoints if u in member_set]
            if not inside:
                continue
            outside = [u for u in link.endpoints if u not in member_set]
            if link.resource:
                note = "共享电源/地轨，复用时映射到目标工程对应电源网络"
                if not link.reliable:
                    note += "（原工程该公共网存在无关端点网表不一致，当前模块内部端点正常）"
                power_ports.append(
                    {
                        "port_name": link.key,
                        "category": "POWER_OR_GROUND",
                        "internal_pins": [self.graph.components[u].designator for u in inside],
                        "reliable": link.reliable,
                        "note": note,
                    }
                )
            elif not outside:
                if not link.reliable:
                    unreliable_signal_nets.append(link.key)
                internal_nets.append(
                    {
                        "net_name": link.key,
                        "reliable": link.reliable,
                        "endpoints": [self.graph.components[u].designator for u in inside],
                        "pad_hpwl_mil": self.ws.base_metrics.net_pad_hpwl_mil.get(link.key),
                    }
                )
            else:
                if not link.reliable:
                    unreliable_signal_nets.append(link.key)
                external_ports.append(
                    {
                        "port_name": link.key,
                        "category": "EXTERNAL_SIGNAL_PORT",
                        "reliable": link.reliable,
                        "internal_endpoints": [self.graph.components[u].designator for u in inside],
                        "host_external_peers": [
                            self.graph.components[u].designator for u in outside
                        ],
                    }
                )

        sch_branches = [
            bk
            for bk, br in self.graph.local_wires.items()
            if any(
                self.graph.pins[pk].component_unique_id in member_set
                for pk in br.connected_pin_keys
            )
        ]

        caveats: list[str] = []
        if has_bottom_or_th:
            caveats.append("模块包含非顶层贴片或通孔器件，复用到目标工程时需结合机械接口朝向确认")
        if power_ports:
            caveats.append(
                "模块依赖共享电源/地网络，父工程公共电源退耦电容未自动并入私有 CBB，需在目标工程按需配置"
            )
        caveats.append(
            "当前交付为结构化提取分析方案，尚未生成可导入的原生 CBB 工程文档或完成跨工程落地复验"
        )

        blockers: list[str] = []
        try:
            require_consistent_source(self.graph, member_set, self.partition)
        except ValueError as exc:
            blockers.append(str(exc))
            caveats.extend(blockers)
        topology_clean = (
            not blockers
            and len(core_members) >= 2
            and len(internal_nets) >= 1
            and len(external_ports) >= 1
            and not unreliable_signal_nets
        )

        anchor_val = self.graph.components[grp.anchor].value or "Module"
        return {
            "cbb_name": f"{anchor_val}_Channel_from_{anchor_designator}",
            "source_project": self.graph.project.project_name,
            "source_group_key": grp.key,
            "anchor": anchor_designator,
            "core_component_count": len(core_members),
            "core_components": core_members,
            "internal_private_nets": internal_nets,
            "external_signal_ports": external_ports,
            "power_ground_ports": power_ports,
            "schematic_wire_branches_touched": len(sch_branches),
            "maturity_stages": {
                "module_identified": True,
                "extraction_plan_ready": not blockers,
                "native_cbb_generated": False,
                "target_reuse_verified": False,
            },
            "reuse_readiness": {
                "topology_clean": topology_clean,
                "source_blockers": blockers,
                "unreliable_signal_nets": unreliable_signal_nets,
                "shared_host_components_excluded": sorted(
                    self.graph.components[u].designator for u in self.topology.external
                ),
                "caveats": caveats,
            },
        }

    def _find_nearby_power_decoupling(
        self,
        removed_groups: list[Any],
        all_channel_uids: set[str],
        resource_net_keys: set[str],
        radius_mil: float = 400.0,
    ) -> list[dict[str, Any]]:
        """动态查找位于被移除通道附近、且全部焊盘均挂载在公共电源/地网上的 2 端候选退耦器件（零位号硬编码）。"""
        removed_anchors = [self.ws.base_poses[g.anchor] for g in removed_groups]
        candidates: list[dict[str, Any]] = []
        for u, comp in sorted(self.ws.components.items(), key=lambda kv: kv[1].designator):
            if u in all_channel_uids or u in self.topology.external:
                continue
            if len(comp.pads) != 2:
                continue
            pad_nets = {p.net_name for p in comp.pads if p.net_name}
            if not pad_nets or not pad_nets.issubset(resource_net_keys):
                continue
            min_d = min(
                dist((comp.origin[0], comp.origin[1]), (ap.x_mil, ap.y_mil))
                for ap in removed_anchors
            )
            if min_d <= radius_mil:
                candidates.append(
                    {
                        "designator": comp.designator,
                        "value": comp.value,
                        "nets": sorted(pad_nets),
                        "min_distance_to_removed_anchor_mil": round(min_d, 2),
                    }
                )
        return sorted(candidates, key=lambda x: x["min_distance_to_removed_anchor_mil"])

    def plan_eco_channel_reduction(
        self, keep_anchors: list[str] | tuple[str, ...]
    ) -> dict[str, Any]:
        """案例 C：AI 辅助自然语言 ECO 通道裁剪影响面分析（100% 图数据驱动，零位号/导线硬编码）。"""
        keep_set = {a.strip() for a in keep_anchors if a.strip()}
        valid_anchors = {
            self.graph.components[grp.anchor].designator for grp in self.topology.groups
        }
        unknown_anchors = sorted(keep_set - valid_anchors)
        if unknown_anchors:
            raise ValueError(
                f"未识别的通道锚点：{', '.join(unknown_anchors)}；"
                f"当前工程可用通道锚点为：{', '.join(sorted(valid_anchors))}"
            )
        kept_groups = []
        removed_groups = []
        removed_uids: set[str] = set()
        kept_uids: set[str] = set()

        for grp in self.topology.groups:
            des = self.graph.components[grp.anchor].designator
            if des in keep_set:
                kept_groups.append(grp)
                kept_uids.update(grp.members)
            else:
                removed_groups.append(grp)
                removed_uids.update(grp.members)

        if not kept_groups or not removed_groups:
            raise ValueError("保留与移除通道均不能为空")

        removed_components = [
            {
                "designator": self.graph.components[u].designator,
                "uid": u,
                "value": self.graph.components[u].value,
                "group": self.ws.owners[u],
                "side": self.ws.components[u].side,
                "position": list(self.ws.components[u].origin),
            }
            for u in sorted(removed_uids, key=lambda x: self.graph.components[x].designator)
        ]

        removed_private_nets: list[str] = []
        severed_external_nets: list[dict[str, Any]] = []
        freed_host_pins: dict[str, list[dict[str, str]]] = defaultdict(list)
        retained_power_nets: list[str] = []
        resource_net_keys = {link.key for link in self.topology.links if link.resource}

        for link in self.topology.links:
            touch_rem = [u for u in link.endpoints if u in removed_uids]
            if not touch_rem:
                continue
            remaining = [u for u in link.endpoints if u not in removed_uids]
            if link.resource:
                retained_power_nets.append(link.key)
            elif not remaining:
                removed_private_nets.append(link.key)
            else:
                net = self.graph.nets[link.key]
                peers = []
                for pk in net.pin_keys:
                    pin = self.graph.pins[pk]
                    if pin.component_unique_id not in removed_uids:
                        host_des = self.graph.components[pin.component_unique_id].designator
                        peers.append(f"{host_des}.{pin.pin_number}({pin.pin_name or ''})")
                        freed_host_pins[host_des].append(
                            {
                                "pin_number": pin.pin_number or "?",
                                "pin_name": pin.pin_name or "",
                                "net": link.key,
                            }
                        )
                severed_external_nets.append(
                    {
                        "net": link.key,
                        "removed_endpoints": [
                            self.graph.components[u].designator for u in touch_rem
                        ],
                        "freed_host_pins": peers,
                    }
                )

        all_channel_uids = kept_uids | removed_uids
        nearby_decoupling = self._find_nearby_power_decoupling(
            removed_groups, all_channel_uids, resource_net_keys
        )
        conflict_findings = self.inspect_net_conflicts()

        freed_summary = "、".join(
            f"{host} 释放 {len(pins)} 个引脚" for host, pins in sorted(freed_host_pins.items())
        )
        retained_pwr_sorted = sorted(set(retained_power_nets))
        risk_checks: list[str] = []
        if freed_summary:
            risk_checks.append(
                f"移除 {len(removed_components)} 件后将导致共享器件引脚释放（{freed_summary}），需在原理图与固件侧确认悬空或上/下拉处理"
            )
        if retained_pwr_sorted:
            risk_checks.append(
                f"被移除通道挂载的公共电源/地网络（{', '.join(retained_pwr_sorted)}）仍为其余电路共享，严禁删除对应供电电路"
            )
        if nearby_decoupling:
            des_list = ", ".join(item["designator"] for item in nearby_decoupling[:8])
            risk_checks.append(
                f"在被删通道 400 mil 范围内检测到 {len(nearby_decoupling)} 件仅接公共电源/地的候选退耦器件（{des_list}），需由工程师二次确认是否随通道精简"
            )

        return {
            "eco_title": (
                f"通道裁剪 ECO（{len(self.topology.groups)} 路 → {len(kept_groups)} 路，"
                f"保留 {', '.join(sorted(keep_set))}）"
            ),
            "kept_channels": [self.graph.components[g.anchor].designator for g in kept_groups],
            "removed_channels": [
                self.graph.components[g.anchor].designator for g in removed_groups
            ],
            "removed_component_count": len(removed_components),
            "removed_components": removed_components,
            "removed_private_nets": sorted(removed_private_nets),
            "severed_external_nets": sorted(severed_external_nets, key=lambda x: x["net"]),
            "freed_host_pins": {
                k: sorted(v, key=lambda x: x["net"]) for k, v in sorted(freed_host_pins.items())
            },
            "retained_shared_resources": {
                "shared_anchors": sorted(
                    self.graph.components[u].designator for u in self.topology.external
                ),
                "power_ground_nets": retained_pwr_sorted,
                "kept_channel_components": sorted(
                    self.graph.components[u].designator for u in kept_uids
                ),
            },
            "candidate_decoupling_for_review": nearby_decoupling,
            "risk_and_checks": risk_checks,
            "preexisting_design_findings": conflict_findings,
            "execution_status": "PLAN_ONLY_REQUIRES_ENGINEER_APPROVAL",
        }


def _jsonify(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, dict):
        return {k: _jsonify(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonify(v) for v in obj]
    return obj


def candidate_to_dict(candidate: SandboxCandidate) -> dict[str, Any]:
    """将 SandboxCandidate 序列化为 JSON 友好字典。"""
    result = _jsonify(asdict(candidate))
    assert isinstance(result, dict)
    return result


def hypothesis_to_dict(result: HypothesisResult) -> dict[str, Any]:
    """将 HypothesisResult 序列化为 JSON 友好字典。"""
    data = _jsonify(asdict(result))
    assert isinstance(data, dict)
    return data
