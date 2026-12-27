"""按实际料号复用原厂引文，逐一重建当前工程的物理端点，不改变归属或电气等级。"""

from __future__ import annotations

from collections import defaultdict
from math import dist

import contracts as c
from eda_agent.pcb_organizer import generic_board as geo

from .clustering import component_kind
from .manual_sources import FIELDS, Manual, ManualIndex, Row, identity


def _facts(comp: c.ComponentEntity, part: Row) -> tuple[list[str], list[str], Row]:
    issues = []
    labels = []
    facts = {k: list(vals) for k, vals in part.get("part_identity", {}).items()}
    for field in FIELDS:
        vals = list(facts.get(field, []))
        if value := comp.attributes.get(field):
            vals.append(value)
        known = {
            v.strip().casefold(): v.strip()
            for v in vals
            if v.strip().upper() not in ("", "-", "UNKNOWN", "N/A", "NONE", "未知")
        }
        if len(known) > 1:
            issues.append(f"{field} 不一致")
            if field == "Supplier Footprint":
                issues.append(
                    "核对本体尺寸与含脚跨度，布局按实测封装几何。标注为 "
                    + " / ".join(sorted(known.values()))
                )
        if not known and field != "Variant":
            issues.append(f"缺 {field}")
        labels.append(next(iter(known.values())) if len(known) == 1 else "")
        if vals:
            facts[field] = sorted(set(vals))
    if part.get("fp_reference_conflict") or part.get("fp_verified") is not True:
        issues.append("封装引用待核")
    if labels[1] and (
        other := comp.attributes.get("Manufacturer Part") or comp.attributes.get("historical.mpn")
    ):
        if other.casefold() != labels[1].casefold() and other != comp.attributes.get(
            "historical.device_name"
        ):
            issues.append("图板料号不符")
    return labels, issues, facts


def _pins(
    pins: list[c.PinEntity],
    pads: list[c.PadEntity],
    record: Manual | None,
    nets: dict[str, list[str]],
    conflicts: set[str],
) -> tuple[list[Row], list[str]]:
    """保留一对多与缺证。管脚名只作交叉校验，不能用数字标号冒充功能名。"""
    expected: dict[str, set[str]] = defaultdict(set)
    for citation in record.references if record else []:
        if citation.subject == "pins":
            for number, label in citation.pins.items():
                expected[number].add(label)
    findings = []
    rows = []
    for pin in pins:
        number = pin.pin_number or ""
        same = [p for p in pads if pin.pin_key in p.matched_pin_keys]
        names = sorted(expected.get(number, ()))
        scope = nets.get(pin.pin_key, [])
        bad = (
            pin.net_conflict
            or pin.geometry_conflict
            or any(
                p.match_state == c.EndpointMatchState.CONFLICT
                or (p.pcb_net and pin.archive_net and p.pcb_net != pin.archive_net)
                for p in same
            )
            or bool(conflicts.intersection(scope))
        )
        if bad:
            status = "CONFLICT"
            findings.append(f"{number} 脚图板冲突")
        elif (
            not names
            or not same
            or len(scope) != 1
            or not pin.archive_net
            or any(
                p.match_state != c.EndpointMatchState.MATCHED
                or len(p.matched_pin_keys) != 1
                or not p.pcb_net
                or p.pcb_net != pin.archive_net
                for p in same
            )
        ):
            status = "UNKNOWN"
        else:
            status = "MATCHED"
        name = (pin.pin_name or "").strip()
        if len(names) > 1:
            findings.append(f"{number} 脚不同引文间存在分歧")
        elif names and name and name != number and names[0].casefold() != name.casefold():
            findings.append(f"{number} 脚功能名需核对")
        if any(p.pad_number and p.pad_number != number for p in same):
            findings.append(f"{number} 脚与焊盘编号不同，核对封装映射")
            if not bad:
                status = "UNKNOWN"
        if len(names) != 1 or not name or name == number or names[0].casefold() != name.casefold():
            if not bad:
                status = "UNKNOWN"
        rows.append(
            dict(
                number=number,
                pin_key=pin.pin_key,
                name=name,
                expected=names,
                schematic_net=pin.archive_net,
                resolved_net=pin.resolved_net,
                net_keys=scope,
                status=status,
                pads=[
                    dict(
                        id=p.pad_id,
                        number=p.pad_number,
                        pcb_net=p.pcb_net,
                        state=p.match_state.value,
                    )
                    for p in same
                ],
            )
        )
    missing = sorted(set(expected) - {p.pin_number for p in pins})
    if any(p.match_state == c.EndpointMatchState.CONFLICT for p in pads):
        findings.append("物理焊盘存在图板冲突")
    known_keys = {pin.pin_key for pin in pins}
    if any(not known_keys.intersection(p.matched_pin_keys) for p in pads):
        findings.append("存在未对应到原理图引脚的焊盘")
    if missing:
        findings.append("原图缺手册脚号 " + ",".join(missing))
    if not pins:
        findings.append("缺引脚")
    return rows, findings


def review_manuals(
    graph: c.UnifiedCircuitGraph,
    board: Row | None,
    index: ManualIndex,
    *,
    scope: set[str] | None = None,
    requested: str | None = None,
    pdf_hash: str | None = None,
    include_links: bool = False,
) -> tuple[Row, ManualIndex]:
    """清单在当前工程内按物理 UID 核实。跨工程只传递不包含器件归属的文献。"""
    if board and (
        board.get("archive_sha256") != graph.provenance.archive_sha256
        or board.get("pcb_doc_uuid") != graph.project.primary_pcb_doc_uuid
    ):
        raise ValueError("手册核对期间工程摘要或主板身份不符")
    parts = {p["uid"]: p for p in (board or {}).get("components", [])}
    if board and (
        len(parts) != len(board["components"])
        or {k: v["des"] for k, v in parts.items()}
        != {u: v.designator for u, v in graph.components.items()}
    ):
        raise ValueError("手册核对的器件身份与图不符")
    wanted = set(graph.components) if scope is None else scope
    if requested:
        wanted = {u for u in wanted if requested in (u, graph.components[u].designator)}
        if len(wanted) != 1:
            raise ValueError("请指定当前范围内唯一的手册查询位号或 UID")
    if pdf_hash and not requested:
        raise ValueError("本地手册须同时指定 manual_part，不按文件名猜型号")
    by_key = {r.key: r for r in index.records}
    by_pin: dict[str, list[c.PinEntity]] = defaultdict(list)
    by_pad: dict[str, list[c.PadEntity]] = defaultdict(list)
    nets: dict[str, list[str]] = defaultdict(list)
    for p in sorted(graph.pins.values(), key=lambda x: x.pin_key):
        by_pin[p.component_unique_id].append(p)
    for pad in sorted(graph.pads.values(), key=lambda x: x.pad_key):
        if pad.doc_uuid == graph.project.primary_pcb_doc_uuid:
            by_pad[pad.component_unique_id].append(pad)
    for k, net in sorted(graph.nets.items()):
        for pk in net.pin_keys:
            nets[pk].append(k)
    conflicts = {k for k, n in graph.nets.items() if n.has_conflict}
    groups: dict[tuple[str, ...], Row] = {}
    selected = {}
    instances: list[Row] = []
    covered: set[str] = set()
    for uid in sorted(wanted):
        comp = graph.components[uid]
        part = parts.get(uid, {})
        labels, issues, facts = _facts(comp, part)
        key = identity(labels)
        record = by_key.get(key)
        mpn = labels[1] or comp.attributes.get("historical.mpn") or comp.value
        group_id = (
            *key,
            str(mpn) if issues else "",
            str(sorted(facts.items())) if issues else "",
            str(issues),
        )
        if record:
            if pdf_hash:
                record = record.model_copy(update={"expected_sha256": pdf_hash})
            selected[key] = record
            if record.expected_sha256 and any(
                ref.sha256 != record.expected_sha256 for ref in record.references
            ):
                issues.append("PDF 摘要不符或缺少同版本原文摘要，须重核")
        if not record:
            issues.append("无相同厂商、完整料号、封装和变体的引文")
        applicable = record if not issues else None
        references = applicable.references if applicable else []
        if any(r.revision.upper() in ("UNKNOWN", "未知", "?", "-") for r in references):
            issues.append("修订版本待核")
        if len({(r.document, r.revision) for r in references}) > 1:
            issues.append("涉及多份文档或修订，逐条核对适用范围")
        topics = sorted({r.subject for r in references})
        missing = sorted({"pins", "application", "function", "layout"} - set(topics))
        pins = by_pin[uid]
        kind = component_kind(comp, {(p.pin_name or "").upper() for p in pins}, part)
        rows, findings = _pins(pins, by_pad[uid], applicable, nets, conflicts)
        # 所有器件均保留，优先级只控制摘要展示，不用于猜测功能、端口或成员。
        priority = bool(record or requested or kind == "other" and len(pins) >= 3)
        entry = groups.setdefault(
            group_id,
            dict(
                manufacturer=labels[0] or None,
                mpn=labels[1] or None,
                package=labels[2] or None,
                variant=labels[3],
                lookup_hint=mpn,
                designators=[],
                priority=priority,
                status="CITED"
                if references and not issues
                else "PARTIAL"
                if references
                else "UNKNOWN",
                issues=issues,
                subjects=topics,
                missing_subjects=missing,
                next_step=(
                    "仅在影响功能、边界或工况时核对规格"
                    if not priority
                    else "核对具体料号、封装与版本"
                    if not all(key[:3]) or issues and record
                    else "按公开料号查厂商原文，补缺项"
                    if missing
                    else "按当前实例逐脚核图并核实工作方式"
                ),
                citations=[
                    dict(
                        document=r.document,
                        revision=r.revision,
                        location=r.location,
                        subject=r.subject,
                        finding=r.finding,
                        pins=r.pins,
                        near_kind=r.near_kind,
                        max_distance_mm=r.max_distance_mm,
                        **({"url": r.url, "source": r.source} if include_links else {}),
                    )
                    for r in references
                ],
                pending_instances=[],
            ),
        )
        entry["designators"].append(comp.designator)
        entry["priority"] |= priority
        if references:
            covered.add(uid)
        state = (
            "CONFLICT"
            if any(r["status"] == "CONFLICT" for r in rows)
            or any(pad.match_state == c.EndpointMatchState.CONFLICT for pad in by_pad[uid])
            else "UNKNOWN"
            if not rows or findings or any(r["status"] != "MATCHED" for r in rows)
            else "MATCHED"
        )
        if state != "MATCHED":
            entry["pending_instances"].append(comp.designator)
        instances.append(
            dict(
                uid=uid,
                des=comp.designator,
                kind=kind,
                attributes=facts,
                binding=state,
                pins=rows,
                issues=findings,
            )
        )
    # 每张网只保存一次真实对端表。公共网也不可截断或把不同作用域的同名网拼起来。
    used = {k for item in instances for pin in item["pins"] for k in pin["net_keys"]}
    ends = {
        k: [
            dict(uid=graph.pins[pk].component_unique_id, pin=graph.pins[pk].pin_number, key=pk)
            for pk in graph.nets[k].pin_keys
            if pk in graph.pins
        ]
        for k in sorted(used)
    }
    extracted = ManualIndex(version=index.version, records=[selected[k] for k in sorted(selected)])
    ordered = sorted(
        groups.values(),
        key=lambda g: (
            not bool(g["citations"]),
            not g["priority"],
            not bool(g["mpn"]),
            g["mpn"] or "",
            g["designators"][0],
        ),
    )
    for g in ordered:
        g["designators"].sort()
        g["pending_instances"].sort()
    summary = dict(
        source_sha256=graph.provenance.archive_sha256,
        index_sha256=extracted.digest(),
        group_count=len(groups),
        instance_count=len(wanted),
        cited_instances=len(covered),
        cited_groups=sum(bool(g["citations"]) for g in ordered),
        layout_groups=sum("layout" in g["subjects"] for g in ordered),
        pending_groups=sum(
            bool(g["issues"] or g["missing_subjects"] or g["pending_instances"]) for g in ordered
        ),
        conflicting_instances=[x["des"] for x in instances if x["binding"] == "CONFLICT"],
        scope="引文只支持列出的判断。缺证、工作方式和图板实接需另核，不能据此判电气或布局通过。",
    )
    return dict(summary=summary, groups=ordered, instances=instances, net_endpoints=ends), extracted


def manual_brief(review: Row) -> Row:
    """默认省略重复网络与引脚长表，保留可执行的查阅事项与定位。"""
    groups = review["groups"]
    tasks = []
    for g in groups[:10]:
        tasks.append(
            {
                k: g[k]
                for k in (
                    "manufacturer",
                    "mpn",
                    "package",
                    "variant",
                    "status",
                    "next_step",
                    "priority",
                    "issues",
                    "missing_subjects",
                    "designators",
                    "pending_instances",
                )
            }
            | {
                "references": [
                    {
                        k: r[k]
                        for k in (
                            "document",
                            "revision",
                            "location",
                            "subject",
                            "finding",
                            "source",
                            "url",
                        )
                        if k in r
                    }
                    for r in g["citations"]
                ]
            }
        )
    return {**review["summary"], "tasks": tasks, "remaining_groups": len(groups) - len(tasks)}


def _proximity(
    ref: Row, owner: Row, instances: dict[str, Row], parts: dict[str, Row], poses: Row
) -> Row:
    """只比较同一候选件到所有指定脚的同网距离。并联、跨面和证据缺口均不能自动判通过。"""
    result: Row = dict(
        status="UNKNOWN",
        candidates=[],
        unresolved=[],
        scope="同面焊盘中心与包络边缘的几何试算，需核归属、封装、实际走线及原文测距口径",
    )
    des = owner["des"]
    if not poses or owner["binding"] == "CONFLICT" or des not in parts:
        return result

    def center(pad: Row, name: str) -> tuple[float, float]:
        x, y, a = poses[name]
        dx, dy = geo.rot_pt(pad["x"], pad["y"], a)
        return x + dx, y + dy

    primary = parts[des]
    anchors = []
    for number, label in ref["pins"].items():
        pins = [p for p in owner["pins"] if p["number"] == number]
        if len(pins) != 1 or (pins[0]["name"] or "").casefold() != label.casefold():
            return result
        ends = pins[0]["pads"]
        if len(ends) != 1 or not ends[0]["pcb_net"] or ends[0]["number"] != number:
            return result
        pads = [
            p
            for p in primary["pads"]
            if p.get("id") == ends[0]["id"] and p["net"] == ends[0]["pcb_net"]
        ]
        if len(pads) != 1:
            return result
        anchors.append(pads[0])
    for name, comp in instances.items():
        if name == des or comp["kind"] != ref["near_kind"]:
            continue
        peer = parts.get(name)
        if not peer or not {a["net"] for a in anchors}.issubset(
            {p.get("net") for p in peer["pads"]}
        ):
            continue
        if (
            not peer["fp_verified"]
            or name not in poses
            or des not in poses
            or comp["binding"] == "CONFLICT"
        ):
            result["unresolved"].append(dict(des=name, reason="封装、位姿或图板证据不充分"))
            continue
        distances = []
        for a in anchors:
            matches = [
                p
                for p in peer["pads"]
                if p.get("net") == a["net"]
                and set(geo.copper_layers(peer, p)).intersection(geo.copper_layers(primary, a))
            ]
            if not matches:
                result["unresolved"].append(dict(des=name, reason="无共同铜层，需核换层和回流"))
                break
            b = min(matches, key=lambda p: dist(center(a, des), center(p, name)))
            edge = geo.box_gap(
                geo.pad_world_bbox(a, *poses[des]), geo.pad_world_bbox(b, *poses[name])
            )
            distances.append(
                dict(
                    pin=a["num"],
                    pad=b["num"],
                    net=a["net"],
                    center_mm=round(dist(center(a, des), center(b, name)) * 0.0254, 4),
                    envelope_gap_mm=round(edge * 0.0254, 4),
                )
            )
        else:
            result["candidates"].append(
                dict(
                    des=name,
                    uid=comp["uid"],
                    distances=distances,
                    max_center_mm=max(d["center_mm"] for d in distances),
                    max_envelope_gap_mm=max(d["envelope_gap_mm"] for d in distances),
                )
            )
    if result["candidates"]:
        result["candidates"].sort(key=lambda item: (item["max_center_mm"], item["des"]))
        result["status"] = "REVIEW"
        result["all_measured_candidates_exceed_limit"] = all(
            item["max_envelope_gap_mm"] > ref["max_distance_mm"] for item in result["candidates"]
        )
    return result


def layout_manual_notes(
    review: Row, channels: Row, board: Row | None = None, poses: Row | None = None
) -> Row:
    """把版图引文对照到本次真实焊盘与通道，不从定性建议推导距离阈值。"""
    instances = {r["des"]: r for r in review["instances"]}
    parts = {p["des"]: p for p in (board or {}).get("components", [])}
    checks = []
    for group in review["groups"]:
        for ref in group["citations"]:
            if ref["subject"] != "layout":
                continue
            for des in group["designators"]:
                component = instances[des]
                targets = [
                    pin
                    for pin in component["pins"]
                    if not ref["pins"] or pin["number"] in ref["pins"]
                ]
                keys = {(des, pad["id"]) for pin in targets for pad in pin["pads"]}
                paths = [
                    p
                    for p in channels.get("paths", [])
                    if tuple(p["start"]) in keys or tuple(p["end"]) in keys
                ]
                checks.append(
                    dict(
                        des=des,
                        uid=component["uid"],
                        **ref,
                        binding=component["binding"],
                        risk_paths=[p["role"] for p in paths if p["status"] == "RISK"],
                        unknown_paths=[p["role"] for p in paths if p["status"] == "UNKNOWN"],
                        path_count=len(paths),
                        proximity=_proximity(ref, component, instances, parts, poses or {})
                        if ref.get("near_kind")
                        else None,
                        verdict="REVIEW" if paths else "UNKNOWN",
                    )
                )
    return {**review["summary"], "layout_checks": checks}
