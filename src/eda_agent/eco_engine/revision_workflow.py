"""T6 通用自然语言工程改版：影响分析、共享资源保护、三方端点核对与图板同步脚本。

复用已有图解析、模块划分、电气裕量与 T2 蓝图预检，补齐：
1. 明确标出删除、保留、共享与新增清单，自动保护共享电源与保留通道不被误删；
2. 追踪被删模块释放的主控引脚、供电余量、电平与串口/接口占用，继承已有预留区约束；
3. 改前 / 预期 / 实读三方端点按稳定 UID + 物理引脚 + 匿名网拓扑等价严格比对：
   - 仅显示排序或匿名网编号重排不误报；
   - 非目标引脚意外合网/错接（如历史案例 R8.1、LED2.2 意外转接 3V3）精准定位并拦截；
   - 核验新增器件在原理图与 PCB 双向可定位。
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from eda_agent.circuit_composer.circuit_synthesis import build_subcircuit_blueprint
from eda_agent.eda_adapter.device_resolution import RESOLVE_DEVICES_JS
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.module_engine.context_rules import build_dynamic_context
from eda_agent.module_engine.hierarchy import resolve_module_ref
from eda_agent.module_engine.manual_sources import ManualIndex

from .annotation import NATIVE_ECO_FRAMES_JS, archived_sheets, plan_added_frames
from .component_checks import (
    MATERIAL_KEYS,
    check_components,
    check_value_edits,
    protected_parts,
)

Row = dict[str, Any]
_ANON_NET_RE = re.compile(r"^\$\d+N\d+$")


def _is_anonymous(net: str) -> bool:
    return bool(_ANON_NET_RE.fullmatch(net.strip()))


def extract_board_endpoints(board: Row) -> dict[tuple[str, str], Row]:
    """从实读 PCB/归档提取按稳定 (uid, pin) 索引的端点表。"""
    endpoints: dict[tuple[str, str], Row] = {}
    for comp in board.get("components", []):
        uid = str(comp.get("uid") or comp.get("des"))
        des = str(comp.get("des") or "")
        pin_nets = comp.get("pin_nets") or {}
        if pin_nets:
            for pin, net in pin_nets.items():
                endpoints[(uid, str(pin))] = dict(
                    uid=uid,
                    designator=des,
                    pin=str(pin),
                    net=str(net or ""),
                    value=str(comp.get("val") or ""),
                    mpn=str(comp.get("mpn") or ""),
                )
        else:
            for pad in comp.get("pads", []):
                pin = str(pad.get("num") or pad.get("id") or "")
                if pin:
                    endpoints[(uid, pin)] = dict(
                        uid=uid,
                        designator=des,
                        pin=pin,
                        net=str(pad.get("net") or ""),
                        value=str(comp.get("val") or ""),
                        mpn=str(comp.get("mpn") or ""),
                    )
    return endpoints


def _references(spec: Row, field: str) -> Sequence[str]:
    refs = spec.get(field, ())
    if isinstance(refs, (str, bytes, bytearray)) or not isinstance(refs, Sequence):
        raise ValueError(f"{field} 必须是非空字符串组成的列表")
    for index, ref in enumerate(refs):
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"{field}[{index}] 必须为非空字符串")
    return refs


def plan_eco_revision(
    archive_path: Path,
    spec: Row,
    *,
    inherited_reserved_zones: list[Row] | None = None,
) -> Row:
    """分析改版影响，输出删除/保留/共享/新增清单、释放引脚、预期端点与原生执行脚本。"""
    resolved = archive_path.resolve(strict=True)
    board = parse_layout_board(resolved)
    ctx = build_dynamic_context(
        resolved,
        functional_tree=True,
        include_rules=False,
        manual_index=ManualIndex(version="eda-agent/manuals/v1", records=[]),
    )

    comps_by_des: dict[str, Row] = {str(c["des"]): c for c in board.get("components", [])}
    des_by_uid = {str(c["uid"]): str(c["des"]) for c in board.get("components", [])}
    power_rails = set(str(n) for n in (ctx.get("board", {}).get("power_rails") or []))
    ground_nets = set(str(n) for n in (ctx.get("board", {}).get("ground_nets") or []))
    shared_rail_names = power_rails | ground_nets

    # 1. 解析目标删除清单与显式保护清单
    requested_remove: set[str] = set(str(d) for d in (spec.get("remove_components") or []))
    explicit_keep: set[str] = set()
    for field in ("keep_components", "protected_components"):
        for des in _references(spec, field):
            if des not in comps_by_des:
                raise ValueError(f"{field} 指定的保护器件 {des!r} 在原工程中不存在")
            explicit_keep.add(des)

    for field, targets in (
        ("remove_modules", requested_remove),
        ("keep_modules", explicit_keep),
        ("protected_modules", explicit_keep),
    ):
        for ref in _references(spec, field):
            # 仅查询允许按普通成员位号定位，避免将单件误扩为整模块删除。
            module = resolve_module_ref(ctx.get("modules", []), ref)
            members = {uid for group in module.get("sub_groups", {}).values() for uid in group}
            if not members:
                raise ValueError(f"{field} 指定的模块 {ref!r} 缺少成员")
            for uid in members:
                if uid not in des_by_uid:
                    raise ValueError(f"{field} 指定的模块 {ref!r} 在原板上找不到成员 {uid!r}")
                targets.add(des_by_uid[uid])

    missing_targets = sorted(d for d in requested_remove if d not in comps_by_des)
    if missing_targets:
        raise ValueError(f"待删除器件在原工程中不存在：{', '.join(missing_targets)}")

    # 共享器件保护：在模块上下文中标为共享，或被显式要求保留的器件不得误删！
    shared_candidates = {
        str(item.get("des")) for item in (ctx.get("shared_resources") or []) if item.get("des")
    }
    protected_conflicts: list[str] = []
    final_remove: set[str] = set()
    for des in sorted(requested_remove):
        if des in explicit_keep:
            protected_conflicts.append(f"{des} 同时出现在删除与保留清单中，已按保护优先保留")
        elif des in shared_candidates and des not in set(spec.get("force_remove_shared") or []):
            protected_conflicts.append(f"{des} 属于跨模块共享器件，默认保留；如需删除请显式确认")
        else:
            final_remove.add(des)

    kept_des = sorted(set(comps_by_des) - final_remove)
    removed_des = sorted(final_remove)

    # 2. 追踪网络依赖：区分仍被保留模块使用的共享电源/信号 vs 被完全释放的私有网与主控闲置引脚
    kept_net_pins: dict[str, list[str]] = defaultdict(list)
    removed_net_pins: dict[str, list[str]] = defaultdict(list)
    for des in kept_des:
        for pin, net in (comps_by_des[des].get("pin_nets") or {}).items():
            if net:
                kept_net_pins[str(net)].append(f"{des}.{pin}")
    for des in removed_des:
        for pin, net in (comps_by_des[des].get("pin_nets") or {}).items():
            if net:
                removed_net_pins[str(net)].append(f"{des}.{pin}")

    shared_nets_preserved = sorted(
        net for net in (set(kept_net_pins) & set(removed_net_pins)) if net in shared_rail_names
    )
    freed_connections: list[Row] = []
    for net in sorted(set(kept_net_pins) & set(removed_net_pins)):
        if len(kept_net_pins[net]) > 1:
            if net not in shared_nets_preserved:
                shared_nets_preserved.append(net)
            continue
        if net in shared_rail_names:
            continue
        # 保留侧只剩单端（通常是主控的控制/采样引脚）-> 标记为已释放可用引脚
        freed_connections.append(
            dict(
                net=net,
                remaining_kept_pins=sorted(kept_net_pins[net]),
                removed_pins=sorted(removed_net_pins[net]),
                note="原连接模块已移除，保留侧引脚成为释放/闲置引脚，可供新模块复用或标 NC",
            )
        )
    fully_removed_nets = sorted(set(removed_net_pins) - set(kept_net_pins))

    # 3. 核验新增模块/电路（如蓝牙模块），基于删除后剩余的宿主器件与网络集合！
    add_blueprint: Row | None = None
    post_remove_comps = {d: comps_by_des[d] for d in kept_des}
    # 释放引脚从冲突判定中解除绑定，允许新模块复用被删通道释放的引脚！
    freed_pin_keys = {
        tuple(p.split(".", 1))
        for item in freed_connections
        for p in item["remaining_kept_pins"]
        if "." in p
    }
    adjusted_host_comps: dict[str, Row] = {}
    for d, comp in post_remove_comps.items():
        pin_map = {
            str(pin): ("" if (d, str(pin)) in freed_pin_keys else str(net or ""))
            for pin, net in (comp.get("pin_nets") or {}).items()
        }
        adjusted_host_comps[d] = dict(comp, pin_nets=pin_map)
    adjusted_host_nets = {
        net: pins
        for net, pins in kept_net_pins.items()
        if net not in {f["net"] for f in freed_connections}
    }

    add_blockers: list[str] = []
    add_warnings: list[str] = []
    raw_add_sub = spec.get("add_subcircuit") or spec.get("add_blueprint")
    if raw_add_sub:
        add_spec = dict(raw_add_sub)
        allowed = set(str(n) for n in (add_spec.get("allowed_host_nets") or []))
        allowed |= shared_rail_names
        add_spec["allowed_host_nets"] = sorted(allowed)
        add_blueprint = build_subcircuit_blueprint(
            add_spec,
            host_components=adjusted_host_comps,
            host_nets=adjusted_host_nets,
        )
        add_blockers.extend(add_blueprint.get("blockers") or [])
        # 检查新增模块供电轨与天线净空要求
        req_rail = str(add_spec.get("power_rail") or "").strip()
        if req_rail and req_rail not in kept_net_pins and req_rail not in shared_rail_names:
            add_blockers.append(f"新增模块所需供电轨 {req_rail} 在保留电路中不存在")
        if add_spec.get("requires_antenna_keepout") and not add_spec.get("antenna_keepout_zone"):
            add_warnings.append(
                "新增无线/蓝牙模块声明需要天线净空，请按原厂手册补充天线净空区域尺寸并放置在板边"
            )

    # 4. 继承已有 T5 预留区域并叠加新增区域（如蓝牙天线净空区）
    zones: list[Row] = list(inherited_reserved_zones or [])
    zones.extend(spec.get("inherited_reserved_zones") or [])
    if spec.get("reserved_zones"):
        zones.extend(spec["reserved_zones"])
    if raw_add_sub and isinstance(raw_add_sub.get("antenna_keepout_zone"), dict):
        zones.append(raw_add_sub["antenna_keepout_zone"])

    # 5. 构建预期改后完整端点表（用于改后独立重开三方核对）
    before_endpoints = extract_board_endpoints(board)
    expected_endpoints: dict[tuple[str, str], Row] = {}
    removed_uids = {str(comps_by_des[d]["uid"]) for d in removed_des}
    baseline = protected_parts(board, kept_des)
    value_edits: dict[str, Row] = {}
    replacement: Row | None = None
    for e in spec.get("value_edits") or []:
        des = str(e["designator"])
        after_v = str(e.get("after") if e.get("after") is not None else e.get("value") or "")
        before_v = str(
            e.get("before")
            if e.get("before") is not None
            else (comps_by_des.get(des, {}).get("val") or "")
        )
        if des not in post_remove_comps or des in value_edits or not after_v.strip():
            add_blockers.append(f"改值目标不存在、重复或改后值为空：{des}")
        edit: Row = dict(designator=des, before=before_v, after=after_v)
        for key in MATERIAL_KEYS:
            value = e.get(key)
            if value is not None and not isinstance(value, str):
                add_blockers.append(f"{des} 的 {key} 必须为字符串")
            elif value and value.strip():
                edit[key] = value.strip()
        if type(e.get("replace_device", False)) is not bool:
            add_blockers.append(f"{des} 的 replace_device 须为布尔值")
        elif e.get("replace_device") and des in comps_by_des:
            from .replacement import prepare_replacement

            edit["replace_device"] = True
            try:
                replacement = prepare_replacement(
                    resolved, edit, comps_by_des[des], spec, removed_des
                )
            except ValueError as exc:
                add_blockers.append(f"{des} 换料预检失败：{exc}")
        value_edits[des] = edit

    checks = check_value_edits(list(value_edits.values()), baseline, baseline, planning=True)
    for record in checks["value_edits"]:
        if not record["electrical_passed"]:
            add_blockers.append(
                f"改值前核对失败：{record['designator']} 当前值 {record['pcb_value']} "
                f"与预期原值 {record['before']} 不符"
            )
        if not record["schematic_pcb_consistent"]:
            add_blockers.append(f"{record['designator']} 改前图板参数不一致或缺失")

    for (uid, pin), row in before_endpoints.items():
        if uid in removed_uids:
            continue
        new_row = dict(row, state="KEPT")
        if row["designator"] in value_edits:
            edit = value_edits[row["designator"]]
            new_row["value"] = edit["after"]
            if "mpn" in edit:
                new_row["mpn"] = edit["mpn"]
            new_row["state"] = "MODIFIED"
        expected_endpoints[(uid, pin)] = new_row

    # 若声明了需要彻底清理的已释放废弃宿主引脚（如后两路已删除通道在 MCU 端的旧短线），一并纳入预期与脚本
    release_host_pins: list[Row] = []
    explicit_release = spec.get("release_host_pins") or []
    for item in explicit_release:
        if isinstance(item, dict) and item.get("designator") and item.get("pin"):
            release_host_pins.append(
                dict(designator=str(item["designator"]), pin=str(item["pin"]), net="")
            )
        elif isinstance(item, str) and "." in item:
            d_part, p_part = item.split(".", 1)
            release_host_pins.append(dict(designator=d_part.strip(), pin=p_part.strip(), net=""))

    for rlink in release_host_pins:
        h_des, h_pin = rlink["designator"], rlink["pin"]
        if (h_des, h_pin) not in freed_pin_keys:
            add_blockers.append(f"{h_des}.{h_pin} 未随此次删除释放，禁止清除原接线")
            continue
        if h_des in comps_by_des:
            h_uid = str(comps_by_des[h_des]["uid"])
            if (h_uid, h_pin) in expected_endpoints:
                expected_endpoints[(h_uid, h_pin)] = dict(
                    expected_endpoints[(h_uid, h_pin)], net="", state="MODIFIED"
                )

    # 若新增蓝图指定了宿主引脚连接（如接回已释放的 MCU 引脚），同步更新该宿主引脚的预期网络
    if add_blueprint and add_blueprint.get("validated"):
        for link in add_blueprint.get("host_pin_links") or []:
            h_des = str(link["designator"])
            h_pin = str(link["pin"])
            h_net = str(link["net"])
            if h_des in comps_by_des:
                h_uid = str(comps_by_des[h_des]["uid"])
                if (h_uid, h_pin) in expected_endpoints:
                    expected_endpoints[(h_uid, h_pin)] = dict(
                        expected_endpoints[(h_uid, h_pin)], net=h_net, state="MODIFIED"
                    )
        for comp_spec in add_blueprint.get("components") or []:
            des = str(comp_spec["designator"])
            uid_key = str(comp_spec.get("unique_id") or f"NEW:{des}")
            for pin, net in (comp_spec.get("pins") or {}).items():
                expected_endpoints[(uid_key, str(pin))] = dict(
                    uid=uid_key,
                    designator=des,
                    pin=str(pin),
                    net=str(net),
                    value=str(comp_spec.get("value") or ""),
                    mpn=str(comp_spec.get("mpn") or ""),
                    state="ADDED",
                )

    # 改值或换料不授权改网，只有删除和显式重接的端点可脱离原有分区。
    changed_pins = {
        (row["designator"], row["pin"])
        for key, row in before_endpoints.items()
        if key not in expected_endpoints or row["net"] != expected_endpoints[key]["net"]
    }
    preflight = eco_preflight(resolved, board, changed_pins)
    if not preflight["graph_board"]["passed"]:
        checks["schematic_pcb_consistent"] = False
        if preflight["graph_board"]["checked"] and not preflight["unplanned_pin_diffs"]:
            add_warnings.append("写前图板的网络差异仅涉及本次删除或明确重接的引脚，写后仍须复核")
    blockers = protected_conflicts + add_blockers + preflight["blockers"]
    return dict(
        ok=not blockers,
        validated=not blockers,
        intent=str(spec.get("intent") or "自然语言工程改版"),
        source_archive=str(resolved),
        archive_sha256=board["archive_sha256"],
        remove_components=removed_des,
        remove_uids=sorted(removed_uids),
        keep_components=kept_des,
        protected_parts=baseline,
        replacement=replacement,
        preflight=preflight,
        untouched_passed=None,
        shared_nets_preserved=shared_nets_preserved,
        freed_connections=freed_connections,
        fully_removed_nets=fully_removed_nets,
        **checks,
        release_host_pins=release_host_pins,
        add_blueprint=add_blueprint,
        partition_frames=plan_added_frames(add_blueprint, spec)
        if add_blueprint and not blockers
        else [],
        inherited_reserved_zones=zones,
        blockers=blockers,
        warnings=add_warnings,
        before_endpoint_count=len(before_endpoints),
        expected_endpoint_count=len(expected_endpoints),
        before_endpoints={f"{u}::{p}": v for (u, p), v in sorted(before_endpoints.items())},
        expected_endpoints={f"{u}::{p}": v for (u, p), v in sorted(expected_endpoints.items())},
    )


def _endpoint_partitions(
    endpoints: dict[tuple[str, str], Row],
) -> tuple[dict[tuple[str, str], str], dict[str, set[tuple[str, str]]]]:
    """返回每个端点的网络名以及每个网络包含的物理端点集合（不依赖显示顺序）。"""
    pin_net: dict[tuple[str, str], str] = {}
    net_members: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for key, row in endpoints.items():
        net = str(row.get("net") or "").strip()
        pin_net[key] = net
        if net:
            net_members[net].add(key)
    return pin_net, net_members


def verify_eco_three_way_endpoints(
    before_endpoints: dict[tuple[str, str], Row],
    expected_endpoints: dict[tuple[str, str], Row],
    actual_endpoints: dict[tuple[str, str], Row],
    *,
    actual_pcb_designators: set[str] | None = None,
) -> Row:
    """改前 / 预期 / 实读三方端点严格核对。

    - 显示顺序变化、匿名网号重排（如 $3N43 -> $9N12 且同组物理端点完全一致）不误报；
    - 保留器件非目标引脚意外改网或合网（如 R8.1、LED2.2 从 $3N43 意外转入 3V3）必须精准定位并失败；
    - 核验应删器件已消失、新增器件在原理图与 PCB 双向均存在。
    """
    exp_pin_net, exp_net_members = _endpoint_partitions(expected_endpoints)
    act_pin_net, act_net_members = _endpoint_partitions(actual_endpoints)

    # 支持新增器件按 designator 对齐（实际落图后编辑器会赋予新的真机 UID）
    actual_by_des_pin: dict[tuple[str, str], tuple[str, Row]] = {
        (str(row.get("designator") or ""), str(pin)): (uid, row)
        for (uid, pin), row in actual_endpoints.items()
    }
    key_remap: dict[tuple[str, str], tuple[str, str]] = {}
    for key, row in expected_endpoints.items():
        if key in actual_endpoints:
            key_remap[key] = key
        elif row.get("state") == "ADDED":
            hit = actual_by_des_pin.get((str(row.get("designator") or ""), key[1]))
            if hit is not None:
                key_remap[key] = (hit[0], key[1])

    missing_removals: list[Row] = []
    missing_additions: list[Row] = []
    unexpected_additions: list[Row] = []
    kept_pin_diffs: list[Row] = []
    added_pin_diffs: list[Row] = []
    bidirectional_pcb_missing: list[str] = []

    expected_actual_keys = set(key_remap.values())
    before_uids = {u for u, _ in before_endpoints}
    expected_uids = {u for (u, _), r in expected_endpoints.items() if r.get("state") != "ADDED"}
    added_des_set = {
        str(r.get("designator") or "")
        for r in expected_endpoints.values()
        if r.get("state") == "ADDED" and r.get("designator")
    }
    removed_uids = before_uids - expected_uids
    removed_designators = {
        str(row.get("designator") or "")
        for (uid, _), row in before_endpoints.items()
        if uid in removed_uids and row.get("designator")
    } - added_des_set

    # 1. 检查应删器件是否残留（兼容 4.1.128 回收末尾 gge<N> 编号给新增器件，及新增多脚 IC/模块的未连接空脚）
    for (uid, pin), row in sorted(actual_endpoints.items()):
        act_des = str(row.get("designator") or "")
        act_net = str(row.get("net") or "").strip()
        if act_des and act_des in added_des_set and (uid, pin) not in expected_actual_keys:
            if not act_net:
                # 新增多引脚器件（如蓝牙模块、MCU）的未连接 NC/空脚属于正常状态，不误报为残留或意外新增
                continue
            unexpected_additions.append(dict(uid=uid, designator=act_des, pin=pin, net=act_net))
            continue
        if (uid in removed_uids and (uid, pin) not in expected_actual_keys) or (
            act_des and act_des in removed_designators
        ):
            missing_removals.append(
                dict(uid=uid, designator=row.get("designator"), pin=pin, net=row.get("net"))
            )
        elif (uid, pin) not in expected_actual_keys:
            unexpected_additions.append(
                dict(uid=uid, designator=row.get("designator"), pin=pin, net=row.get("net"))
            )

    # 2. 逐物理引脚比对保留/修改/新增端点网络（对匿名网采用拓扑集合等价判定）
    mapped_members = {
        net: {key_remap.get(k, k) for k in members} for net, members in exp_net_members.items()
    }
    # 整网改大小写可接受，同名折叠造成的并网或拆网不可接受。
    topology: dict[tuple[str, str], bool] = {}

    def same_members(expected: str, actual: str) -> bool:
        pair = expected, actual
        if pair not in topology:
            topology[pair] = mapped_members[expected] == act_net_members[actual]
        return topology[pair]

    added_designators: set[str] = set()
    checked_parts: set[tuple[str, str]] = set()
    for exp_key, exp_row in sorted(expected_endpoints.items()):
        state = str(exp_row.get("state") or "KEPT")
        des = str(exp_row.get("designator") or "")
        if state == "ADDED":
            added_designators.add(des)
        act_key = key_remap.get(exp_key)
        if act_key is None or act_key not in actual_endpoints:
            if state == "ADDED":
                missing_additions.append(
                    dict(designator=des, pin=exp_key[1], expected_net=exp_row.get("net"))
                )
            else:
                kept_pin_diffs.append(
                    dict(
                        uid=exp_key[0],
                        designator=des,
                        pin=exp_key[1],
                        before_net=(before_endpoints.get(exp_key) or {}).get("net"),
                        expected_net=exp_row.get("net"),
                        actual_net=None,
                        issue="UNEXPECTED_PIN_MISSING",
                    )
                )
            continue

        actual = actual_endpoints[act_key]
        if des != actual.get("designator"):
            kept_pin_diffs.append(
                dict(
                    designator=des,
                    pin=exp_key[1],
                    issue="DESIGNATOR_MISMATCH",
                    actual=actual.get("designator"),
                )
            )
        # 参数在每个引脚中重复存储，每件只报告一次。新增时未指定的属性由库决定。
        identity = (exp_key[0], act_key[0])
        if identity not in checked_parts:
            checked_parts.add(identity)
            target = added_pin_diffs if state == "ADDED" else kept_pin_diffs
            for field in ("value", "mpn"):
                if field not in exp_row or (state == "ADDED" and not exp_row[field]):
                    continue
                if exp_row[field] != actual.get(field):
                    target.append(
                        dict(
                            designator=des,
                            pin=exp_key[1],
                            issue=f"{field.upper()}_MISMATCH",
                            expected=exp_row[field],
                            actual=actual.get(field),
                        )
                    )
        exp_net = exp_pin_net[exp_key]
        act_net = act_pin_net[act_key]
        before_net = str((before_endpoints.get(exp_key) or {}).get("net") or "")

        net_ok = False
        issue_kind = "NET_MISMATCH"
        if exp_net == act_net or (
            exp_net
            and act_net
            and not _is_anonymous(exp_net)
            and not _is_anonymous(act_net)
            and exp_net.casefold() == act_net.casefold()
        ):
            if not exp_net:
                net_ok = True
            elif _is_anonymous(exp_net):
                net_ok = same_members(exp_net, act_net)
                if not net_ok:
                    issue_kind = "ANONYMOUS_NET_TOPOLOGY_DRIFT"
            else:
                # 同名网由发生变化的端点报告差异，避免一只错脚连带误报整网。
                net_ok = exp_net == act_net or same_members(exp_net, act_net)
                if not net_ok:
                    issue_kind = "NAMED_NET_TOPOLOGY_DRIFT"
        elif _is_anonymous(exp_net) and _is_anonymous(act_net):
            # 匿名网仅编号变化（如 $3N43 -> $9N12）但物理端点集合完全一致：合法等价！
            if same_members(exp_net, act_net):
                net_ok = True
            else:
                issue_kind = "ANONYMOUS_NET_TOPOLOGY_DRIFT"
        elif _is_anonymous(exp_net) and act_net and not _is_anonymous(act_net):
            # 典型历史故障：匿名网意外合并入命名电源/信号网（如 R8.1/LED2.2 从 $3N43 转入 3V3）！
            issue_kind = "UNEXPECTED_MERGE_INTO_NAMED_NET"
        elif exp_net and not _is_anonymous(exp_net) and _is_anonymous(act_net):
            issue_kind = "NAMED_NET_LOST_TO_ANONYMOUS"

        if not net_ok:
            diff_entry = dict(
                uid=exp_key[0],
                designator=des,
                pin=exp_key[1],
                before_net=before_net,
                expected_net=exp_net,
                actual_net=act_net,
                issue=issue_kind,
            )
            if state == "ADDED":
                added_pin_diffs.append(diff_entry)
            else:
                kept_pin_diffs.append(diff_entry)

    # 3. 核验新增器件在 PCB 侧同样可双向定位
    if actual_pcb_designators is not None:
        bidirectional_pcb_missing = sorted(added_designators - actual_pcb_designators)

    passed = not any(
        (
            missing_removals,
            missing_additions,
            unexpected_additions,
            kept_pin_diffs,
            added_pin_diffs,
            bidirectional_pcb_missing,
        )
    )
    return dict(
        ok=True,
        passed=passed,
        verdict="ECO_VERIFIED" if passed else "ECO_SCOPE_OR_NET_MISMATCH",
        kept_pin_diffs=kept_pin_diffs,
        added_pin_diffs=added_pin_diffs,
        missing_removals=missing_removals,
        missing_additions=missing_additions,
        unexpected_additions=unexpected_additions,
        bidirectional_pcb_missing=bidirectional_pcb_missing,
        order_insensitive=True,
    )


def verify_graph_board(archive: Path, board: Row) -> Row:
    """从原理图重建连通分区，按物理引脚比对实际 PCB，保留空脚与匿名网。"""
    from eda_agent.eda_adapter.cbb_sch_layout import _circuit
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    # Vin 和 VIN 可能是两个独立网。先分别建立原始分区，端点一致后才允许整网改大小写。
    sch = _circuit(
        _load_snapshot(archive), allow_dangling_line_groups=True, case_sensitive_nets=True
    ).partitions()
    groups: dict[str, set[tuple[str, str]]] = defaultdict(set)
    pcb: dict[tuple[str, str], str] = {}
    diffs: list[Row] = []
    for c in board["components"]:
        for pad in c.get("pads", []):
            if (
                pad.get("mechanical_only")
                and not pad.get("net")
                and not pad.get("net_conflict")
                and not (c.get("pin_nets") or {}).get("")
            ):
                continue
            pin = str(pad.get("num") or "")
            if not pin:
                continue
            key = (str(c["des"]), pin)
            net = str(pad.get("net") or "")
            if key in pcb and pcb[key] != net:
                diffs.append(dict(pin=".".join(key), issue="同脚焊盘异网"))
            pcb[key] = net
            if net:
                groups[net].add(key)
    for key in sorted(pcb.keys() | sch.keys()):
        if key not in sch or key not in pcb:
            diffs.append(
                dict(pin=".".join(key), issue="原理图缺脚" if key not in sch else "PCB 缺脚")
            )
            continue
        net = pcb[key]
        peers, touched, names = sch[key]
        if net and touched and peers == groups[net]:
            if names and all(name.casefold() == net.casefold() for name in names):
                continue
            if not names and _is_anonymous(net):
                continue
        elif not net and not touched and not names:
            continue
        diffs.append(
            dict(
                pin=".".join(key),
                issue="网络名或连接端点不一致",
                pcb=net,
                schematic=names,
                peer_difference=sorted(peers ^ groups[net]),
            )
        )
    return dict(
        checked=bool(sch and pcb),
        passed=bool(sch and pcb) and not diffs,
        schematic_pins=len(sch),
        pcb_pins=len(pcb),
        diffs=diffs,
    )


def _unplanned_diffs(graph: Row, changed: set[tuple[str, str]]) -> list[Row]:
    """忽略预期变化的端点，优先指出直接改网的脚，保留完整分区差异供展开。"""
    direct: list[Row] = []
    indirect: list[Row] = []
    for row in graph["diffs"]:
        ref, _, pin = row["pin"].rpartition(".")
        # 缺脚或同脚异网无法证明映射唯一，不按计划中的重接放行。
        if "peer_difference" not in row:
            direct.append(row)
            continue
        if (ref, pin) in changed:
            continue
        net, names = row["pcb"], row["schematic"]
        same_name = (
            all(name.casefold() == net.casefold() for name in names)
            if names
            else _is_anonymous(net)
        )
        diff = dict(pin=row["pin"], issue=row["issue"], pcb=net, schematic=list(names))
        peers = row["peer_difference"]
        if not same_name or not peers:
            direct.append(diff)
        elif any((d, p) not in changed for d, p in peers):
            indirect.append(diff)
    # 同一电源轨可能有数百个同名受影响脚。若没有可定位的直接改网，仍须拦截拆网。
    return direct or indirect


def eco_preflight(archive: Path, board: Row, changed: set[tuple[str, str]]) -> Row:
    """共用预演与写入前的基线检查，阻止整板导入顺带改动计划外网络。"""
    from eda_agent.safe_executor.route_equivalence import route_evidence

    try:
        graph = verify_graph_board(archive, board)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        graph = dict(checked=False, passed=False, diffs=[], reason=str(exc))
    conflicts = _unplanned_diffs(graph, changed)
    routes = route_evidence(archive)
    blockers: list[str] = []
    if not graph["checked"]:
        blockers.append(f"无法核对写前图板连接：{graph.get('reason') or '缺少有效端点'}")
    elif conflicts:

        def describe(row: Row) -> str:
            if "pcb" not in row:
                return f"{row['pin']} {row['issue']}"
            before = row["pcb"] or "空脚"
            after = "/".join(row["schematic"]) or "匿名网或空脚"
            if before.casefold() == after.casefold():
                return f"{row['pin']} {before} 连接端点不同"
            return f"{row['pin']} {before} → {after}"

        sample = "、".join(describe(d) for d in conflicts[:6])
        blockers.append(f"写前图板冲突，存在计划外改网风险（PCB → 原理图）：{sample}")
    if not routes["passed"]:
        blockers.append(f"无法验证走线保持不变：{routes['reason']}")
    return dict(
        passed=not blockers,
        blockers=blockers,
        graph_board=graph,
        routes=routes,
        unplanned_pin_diffs=conflicts,
        planned_net_changes=sorted(changed),
    )


def verify_eco_archive(plan: Row, archive: Path) -> Row:
    """改后归档回放与真机重开共用同一组判据。"""
    board = parse_layout_board(archive)

    def endpoints(field: str) -> dict[tuple[str, str], Row]:
        return {
            (uid, pin): row for key, row in plan[field].items() for uid, pin in [key.split("::", 1)]
        }

    expected = endpoints("expected_endpoints")
    edited = {e["designator"] for e in plan.get("value_edits") or []}
    # 改值件按实例独立核查，避免逐脚字符串比较误报等值标注或合法换料。
    for key, row in expected.items():
        if row["designator"] in edited:
            expected[key] = {k: v for k, v in row.items() if k not in ("value", "mpn")}
    result = verify_eco_three_way_endpoints(
        endpoints("before_endpoints"),
        expected,
        extract_board_endpoints(board),
        actual_pcb_designators={c["des"] for c in board["components"]},
    )
    result.update(check_components(plan, board))
    if plan.get("replacement"):
        from .replacement import verify_replacement

        proof = verify_replacement(archive, board, plan["value_edits"][0], plan["replacement"])
        result["replacement"] = proof
        if not proof["passed"]:
            result["component_diffs"].append(dict(issue="REPLACEMENT_MISMATCH", **proof))
            result["material_confirmed"] = False
            result["material_status"] = "mismatch"
    graph = verify_graph_board(archive, board)
    graph["diffs"].extend(result["graph_board_value_diffs"])
    graph["passed"] = graph["passed"] and result["schematic_pcb_consistent"]
    result.update(graph_board=graph, schematic_pcb_consistent=graph["passed"])
    if not plan.get("validated") or plan.get("blockers"):
        result.update(passed=False, verdict="ECO_PLAN_INVALID", blockers=plan.get("blockers"))
    elif not result["graph_board"]["passed"]:
        result.update(passed=False, verdict="GRAPH_BOARD_MISMATCH")
    elif result["component_diffs"] and result["passed"]:
        result.update(passed=False, verdict="ECO_COMPONENT_MISMATCH")
    elif result["passed"] and not result["electrical_passed"]:
        result.update(passed=False, verdict="ECO_VALUE_MISMATCH")
    elif result["passed"] and not result["material_confirmed"]:
        result.update(passed=False, verdict="ECO_VERIFIED_PENDING_MATERIAL")
    result["ok"] = result["passed"]
    return result


def render_native_eco_script(
    plan: Row, *, page_uuid: str = "", page_name: str = "", sync_pcb: bool = True
) -> str:
    """将已核验的改版计划编译为嘉立创 4.1.128 官方 SCH_Source API 脚本（连带清线删除 + 精确引线新增 + 落盘同步）。"""
    if not plan.get("validated"):
        raise ValueError(f"改版计划存在阻塞项，禁止生成执行脚本：{plan.get('blockers')}")
    from eda_agent.eda_adapter.cbb_archive import schematic_pin_connections
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    replacement_js = ""
    if any(row.get("replace_device") for row in plan.get("value_edits", [])):
        from .replacement import REPLACE_JS

        if not sync_pcb or not plan.get("replacement"):
            raise ValueError("原生换料需要同步 PCB 和完整的原封装证据")
        replacement_js = REPLACE_JS
    add_comps = (plan.get("add_blueprint") or {}).get("components") or []
    frames = (plan.get("partition_frames") or []) if add_comps else []
    sch_pin_map: dict[tuple[str, str], Any] = {}
    snapshot = None
    src_arch_raw = plan.get("source_archive")
    if src_arch_raw and Path(str(src_arch_raw)).is_file():
        archive = Path(str(src_arch_raw)).read_bytes()
        sch_pin_map = schematic_pin_connections(archive)
        if frames or plan.get("remove_components"):
            snapshot = _load_snapshot(archive)

    def _wire_ids_for(des: str, pin: str) -> list[str]:
        entry = sch_pin_map.get((des, pin))
        if isinstance(entry, dict):
            return sorted({str(wg[1]) for wg in (entry.get("wire_groups") or []) if len(wg) >= 2})
        return []

    host_pin_links: list[Row] = []
    for item in plan.get("release_host_pins") or []:
        d, p = str(item["designator"]), str(item["pin"])
        host_pin_links.append(dict(designator=d, pin=p, net="", removeWireIds=_wire_ids_for(d, p)))
    for item in (plan.get("add_blueprint") or {}).get("host_pin_links") or []:
        d, p = str(item["designator"]), str(item["pin"])
        host_pin_links.append(
            dict(designator=d, pin=p, net=str(item["net"]), removeWireIds=_wire_ids_for(d, p))
        )
    # 共用拆线器识别目标私线和仅附着其上的网标，避免跨页删错或留下孤立电源符号。
    cleanup: list[Row] = []
    if plan.get("remove_components") and snapshot is not None:
        from eda_agent.eda_adapter.cbb_sch_layout import _pages
        from eda_agent.eda_adapter.schematic_rewire import plan_schematic_rewire

        for page in _pages(snapshot):
            targets = {
                i.designator: dict(x=i.source.data["x"], y=i.source.data["y"])
                for i in page.instances
                if i.designator in plan["remove_components"]
            }
            if not targets:
                continue
            det = plan_schematic_rewire(
                snapshot, dict(page_uuid=page.document.uuid, placements=targets)
            )
            if det["collateral_rewire"]:
                raise ValueError("待删线段仍连接保留器件，请先拆分共享导线")
            cleanup.append(
                dict(
                    page=det["page_uuid"],
                    wires=det["remove_wire_ids"],
                    flags=det["remove_flag_ids"],
                )
            )
    for link in host_pin_links:
        for key in sch_pin_map:
            if key == (link["designator"], link["pin"]) or key[0] in plan["remove_components"]:
                continue
            if set(link["removeWireIds"]) & set(_wire_ids_for(*key)):
                raise ValueError("宿主引脚使用共享线段，请先拆分导线")
    payload = dict(
        cleanup=cleanup,
        pageUuid=page_uuid,
        pageName=page_name,
        removeDesignators=plan.get("remove_components") or [],
        footprintSource=(plan.get("replacement") or {}).get("footprint_source"),
        valueEdits=[
            {
                k: e[k]
                for k in ("designator", "before", "after", "replace_device", *MATERIAL_KEYS)
                if k in e
            }
            for e in plan.get("value_edits") or []
        ],
        hostPinLinks=host_pin_links,
        addComponents=add_comps,
        partitionFrames=frames,
        archivedSheets=archived_sheets(snapshot) if frames and snapshot is not None else {},
        syncPcb=bool(sync_pcb),
    )
    return (
        "const args = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
        + """
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
const isPowerNet = n => /^(VCC|VDD|3V3|5V|12V|24V|VBAT|VM|VIN|VBUS|AVCC|DVCC)$/i.test(String(n || ""));
const isGroundNet = n => /^(GND|AGND|DGND|PGND|VSS)$/i.test(String(n || ""));

const info = await eda.dmt_Project.getCurrentProjectInfo();
check(info && info.itemType === "Project", "未打开有效嘉立创工程");
const projectId = info.uuid;
const boards = await eda.dmt_Board.getAllBoardsInfo();
check(Array.isArray(boards) && boards.length > 0, "工程缺少有效板卡");
const board = boards[0];
const schematicName = board.schematic.name || "Schematic1";
const allPages = board.schematic.page || [];
check(allPages.length > 0, "工程缺少原理图页");

const findCompPage = async (des) => {
    for (const pg of allPages) {
        const res = await eda.sch_SourcePrimitiveComponent.get({
            projectId, schematicName, pageName: pg.name, designator: des
        });
        if (res && res.ok && res.value?.primitiveId) {
            return { page: pg, detail: res.value };
        }
    }
    return null;
};

"""
        + RESOLVE_DEVICES_JS
        + """
// 删除、改值或改线之前核准本批全部新增料号。
const chosenDevices = await resolveDevices(args.addComponents);
// 1. 先清理私线及孤立网标，再移除器件。
for (const row of args.cleanup) {
    const pageName = allPages.find(p => p.uuid === row.page)?.name;
    check(pageName, "未找到删件图页");
    for (const primitiveId of row.wires) {
        const result = await eda.sch_SourcePrimitiveWire.remove({projectId,schematicName,pageName,primitiveId});
        check(result?.ok, "移除私线失败：" + primitiveId);
    }
    for (const primitiveId of row.flags) {
        const target = {projectId, schematicName, pageName, primitiveId};
        let result = await eda.sch_SourcePrimitiveComponent.removeNetFlag(target);
        // 4.1.128 的孤立 Netport-BI 需按普通图元删除。
        if (!result?.ok && result?.error?.code === "PRIMITIVE_TYPE_MISMATCH") {
            result = await eda.sch_SourcePrimitiveComponent.remove({...target, withWires: false});
        }
        check(result?.ok, "移除旧网标失败：" + primitiveId + " " + JSON.stringify(result?.error));
    }
}
const removed = [];
for (const des of args.removeDesignators) {
    const hit = await findCompPage(des);
    check(hit, "待删除器件未在任意图页找到：" + des);
    const delRes = await eda.sch_SourcePrimitiveComponent.remove({
        projectId,
        schematicName,
        pageName: hit.page.name,
        primitiveId: hit.detail.primitiveId,
        withWires: true,
    });
    check(delRes && delRes.ok, "删除器件失败：" + des + " -> " + JSON.stringify(delRes?.error || delRes));
    removed.push({ designator: des, pageName: hit.page.name, result: delRes.value });
}

// 2. 改值（按官方要求保留其他业务属性，不触碰结构保留键）
const RESERVED_KEYS = new Set([
    "Symbol", "SymbolName", "Device", "DeviceName", "Devices",
    "Footprint", "FootprintName", "Footprints", "Unique ID"
]);
const edited = [];
for (const e of args.valueEdits) {
    const hit = await findCompPage(e.designator);
    check(hit, "待改值器件未找到：" + e.designator);
"""
        + replacement_js
        + """
    const props = {};
    for (const [k, v] of Object.entries(hit.detail.properties || {})) {
        if (!RESERVED_KEYS.has(k) && v != null) props[k] = String(v);
    }
    props["Value"] = String(e.after);
    if (e.mpn) props["Manufacturer Part"] = e.mpn;
    if (e.supplier_part) props["Supplier Part"] = e.supplier_part;
    if (e.manufacturer) props["Manufacturer"] = e.manufacturer;
    const updRes = await eda.sch_SourcePrimitiveComponent.update({
        projectId,
        schematicName,
        pageName: hit.page.name,
        primitiveId: hit.detail.primitiveId,
        properties: props,
    });
    check(updRes && updRes.ok, "改值失败：" + e.designator + " -> " + JSON.stringify(updRes?.error || updRes));
    edited.push({ ...e, pageName: hit.page.name });
}

// 2.5 改写宿主器件指定引脚网络（支持将已释放的 MCU 引脚重绑至新模块，或彻底拆除废弃短线）
const relinked = [];
const touchedPageUuids = new Set();
for (const r of removed) {
    const pgObj = allPages.find(p => p.name === r.pageName);
    if (pgObj) touchedPageUuids.add(pgObj.uuid);
}
for (const e of edited) {
    const pgObj = allPages.find(p => p.name === e.pageName);
    if (pgObj) touchedPageUuids.add(pgObj.uuid);
}
if (Array.isArray(args.hostPinLinks) && args.hostPinLinks.length > 0) {
    for (const link of args.hostPinLinks) {
        const hit = await findCompPage(link.designator);
        check(hit, "待改网宿主器件未找到：" + link.designator);
        const pgName = hit.page.name;
        touchedPageUuids.add(hit.page.uuid);
        const geomRes = await eda.sch_SourcePin.getGeometry({
            projectId, schematicName, pageName: pgName, primitiveId: hit.detail.primitiveId
        });
        check(geomRes && geomRes.ok && Array.isArray(geomRes.value), "读取宿主引脚几何失败：" + link.designator);
        const pObj = geomRes.value.find(p => String(p.pinNumber) === String(link.pin));
        check(pObj, "宿主器件缺少引脚：" + link.designator + "." + link.pin);
        const px = Number(pObj.x);
        const py = Number(pObj.y);
        const side = String(pObj.side || "right").toLowerCase();

        // 拆除离线从原图归档精确定位到的旧导线 primitiveId（零 API 猜测）
        const removedWireIds = [];
        for (const wid of (link.removeWireIds || [])) {
            const rm = await eda.sch_SourcePrimitiveWire.remove({
                projectId, schematicName, pageName: pgName, primitiveId: String(wid)
            });
            check(rm?.ok, "移除宿主导线失败：" + wid);
            removedWireIds.push(String(wid));
        }
        // 若指定了新网络名，则沿引脚方向重新拉出规范短线
        const newNet = String(link.net || "").trim();
        if (newNet) {
            let ex = px, ey = py;
            if (side === "left") ex = px - 30;
            else if (side === "right") ex = px + 30;
            else if (side === "top") ey = py + 30;
            else if (side === "bottom") ey = py - 30;
            else ex = px + 30;
            const wAdd = await eda.sch_SourcePrimitiveWire.add({
                projectId, schematicName, pageName: pgName, line: [px, py, ex, ey], net: newNet
            });
            check(wAdd && wAdd.ok, "改写宿主引脚导线失败：" + link.designator + "." + link.pin + " -> " + newNet);
        }
        relinked.push({
            designator: link.designator, pin: String(link.pin), net: newNet, removedWires: removedWireIds.length
        });
    }
}

// 3. 补入新增电路（按 SCH_SourcePin.getGeometry 精确引线与自动挂电源/地 NetFlag）
const targetPage = args.pageName
    ? allPages.find(p => p.name === args.pageName)
    : (args.pageUuid ? allPages.find(p => p.uuid === args.pageUuid) : allPages[0]);
check(targetPage, "未找到新增器件目标图页");
const added = [];
const wired = [], flags = [];
if (args.addComponents.length > 0) {
    for (const spec of args.addComponents) {
        const {libUuid, devName} = chosenDevices.get(spec.designator);
        const addRes = await eda.sch_SourcePrimitiveComponent.add({
            projectId,
            schematicName,
            pageName: targetPage.name,
            libraryUuid: libUuid,
            name: devName,
            x: Number(spec.x_10mil),
            y: Number(spec.y_10mil),
            designator: String(spec.designator),
            rotation: Number(spec.rotation || 0),
            mirror: false,
            properties: spec.value ? { Value: String(spec.value) } : undefined,
        });
        check(addRes && addRes.ok && addRes.value?.primitiveId,
            "创建新增器件失败：" + spec.designator + " -> " + JSON.stringify(addRes?.error || addRes));
        const pid = addRes.value.primitiveId;
        const geomRes = await eda.sch_SourcePin.getGeometry({
            projectId, schematicName, pageName: targetPage.name, primitiveId: pid
        });
        check(geomRes && geomRes.ok && Array.isArray(geomRes.value), "读取新增器件引脚几何失败：" + spec.designator);
        for (const [pnum, netRaw] of Object.entries(spec.pins || {})) {
            const net = String(netRaw);
            const pObj = geomRes.value.find(p => String(p.pinNumber) === String(pnum));
            check(pObj, "新增器件缺少引脚：" + spec.designator + "." + pnum);
            const px = Number(pObj.x);
            const py = Number(pObj.y);
            const side = String(pObj.side || "right").toLowerCase();
            let ex = px, ey = py;
            if (side === "left") ex = px - 30;
            else if (side === "right") ex = px + 30;
            else if (side === "top") ey = py + 30;
            else if (side === "bottom") ey = py - 30;
            else ex = px + 30;
            const wRes = await eda.sch_SourcePrimitiveWire.add({
                projectId, schematicName, pageName: targetPage.name, line: [px, py, ex, ey], net
            });
            check(wRes && wRes.ok, "新增导线失败：" + spec.designator + "." + pnum);
            wired.push({designator:spec.designator, net, line:[px,py,ex,ey], primitiveId:wRes.value?.primitiveId});
            if (isGroundNet(net) || isPowerNet(net)) {
                const fType = isGroundNet(net) ? "Ground" : "Power";
                let flagRot = 0;
                if (fType === "Ground") {
                    if (side === "bottom") flagRot = 0;
                    else if (side === "top") flagRot = 180;
                    else if (side === "left") flagRot = 270;
                    else if (side === "right") flagRot = 90;
                } else {
                    if (side === "top") flagRot = 0;
                    else if (side === "bottom") flagRot = 180;
                    else if (side === "left") flagRot = 90;
                    else if (side === "right") flagRot = 270;
                }
                const flagResult = await eda.sch_SourcePrimitiveComponent.addNetFlag({
                    projectId, schematicName, pageName: targetPage.name, type: fType, net, x: ex, y: ey,
                    rotation: flagRot,
                });
                if (flagResult?.ok) flags.push({designator:spec.designator, net, x:ex, y:ey,
                    primitiveId:flagResult.value?.primitiveId});
            }
        }
        added.push({ designator: spec.designator, primitiveId: pid, pageName: targetPage.name, resolution:chosenDevices.get(spec.designator) });
    }
}

const persistPre = await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
check(persistPre && persistPre.ok !== false, "ECO 源数据落盘失败：" + JSON.stringify(persistPre));
let annotation = {drawn_frames:[], drawn_titles:[], skipped_frames:[]};
"""
        + (NATIVE_ECO_FRAMES_JS if frames else "")
        + """
touchedPageUuids.add(targetPage.uuid);
for (const pUuid of touchedPageUuids) {
    const tab = await eda.dmt_EditorControl.openDocument(pUuid);
    const annotate = pUuid === targetPage.uuid && args.partitionFrames.length > 0;
    if (annotate) check(tab, "无法打开新增模块目标图页");
    if (tab) {
        const ready = await eda.dmt_EditorControl.waitForDocumentReady(tab, 15000);
        if (annotate) check(ready === true, "新增模块目标图页未就绪");
        const active = await eda.dmt_EditorControl.activateDocument(tab);
        if (annotate) check(active === true, "新增模块目标图页激活失败");
        await eda.sch_Document.waitForAllDocsConsistent();
        await new Promise(r => setTimeout(r, 600));
        if (annotate) {
            annotation = await drawEcoFrames();
            await eda.sch_Document.waitForAllDocsConsistent();
        }
        check(await eda.sch_Document.save() === true, "原理图页保存失败：" + pUuid);
    }
}
await eda.sch_Document.waitForAllDocsConsistent();
try {
    await eda.sch_Netlist.getNetlist();
} catch {}
const persistSch = await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
check(persistSch && persistSch.ok !== false, "原理图落盘失败：" + JSON.stringify(persistSch));

let synced = false;
const emptyPcbPads = [];
if (args.syncPcb && board.pcb && board.pcb.uuid) {
    const pcbTab = await eda.dmt_EditorControl.openDocument(board.pcb.uuid);
    check(pcbTab && await eda.dmt_EditorControl.waitForDocumentReady(pcbTab, 15000), "PCB 打开超时");
    await eda.dmt_EditorControl.activateDocument(pcbTab);
    check(await eda.pcb_Document.importChanges(board.schematic.uuid, true) === true, "ECO 同步 PCB 失败");
    await new Promise(r => setTimeout(r, 800));
    check(await eda.pcb_Document.save() === true, "PCB 保存失败");
    await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 15000 });
    synced = true;
    try {
        const expectedDes = new Set(args.addComponents.map(c => String(c.designator)));
        const pcbComps = (await eda.pcb_PrimitiveComponent.getAll())
            .filter(c => expectedDes.has(String(c.getState_Designator())));
        for (const pc of pcbComps) {
            const des = String(pc.getState_Designator());
            const spec = args.addComponents.find(c => String(c.designator) === des);
            const pads = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pc.getState_PrimitiveId());
            for (const p of (pads || [])) {
                const pnum = String(p.getState_PadNumber());
                const pnet = String(p.getState_Net() || "");
                if (spec?.pins?.[pnum] && !pnet) {
                    emptyPcbPads.push({ designator: des, pin: pnum, expected: String(spec.pins[pnum]) });
                }
            }
        }
    } catch {}
}
return { ok: true, projectUuid: projectId, pageUuid: targetPage.uuid, removed, edited, relinked, added, synced,
    ...annotation, empty_pcb_pads: emptyPcbPads };
"""
    )
