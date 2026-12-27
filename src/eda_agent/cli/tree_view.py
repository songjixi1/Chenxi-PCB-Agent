"""整板功能导航与局部证据投影，不改变分区、手册索引或布局计划。"""

from typing import Any

Row = dict[str, Any]


def select_nodes(data: Row, selectors: list[str]) -> list[str]:
    nodes = data["functional_tree"]["nodes"]
    hints = {m["module_id"]: m["function_evidence"]["hint"] for m in data["modules"]}
    selected: dict[str, None] = {}
    for key in selectors:
        hits = [a for a, n in nodes.items() if key in n["members"] or key == n.get("module")]
        family = [a for a, n in nodes.items() if key == n.get("family")]
        branch = [a for a, n in nodes.items() if key == hints.get(n.get("module", ""))]
        if sum(map(bool, (hits, family, branch))) != 1 or len(hits) > 1:
            raise ValueError(f"无法唯一展开 {key}，请使用整板树中的模块编号、族或位号")
        selected.update(dict.fromkeys(hits or family or branch))
    return list(selected)


def _manuals(review: Row, members: set[str]) -> Row:
    guides = []
    uncited = []
    for group in review["groups"]:
        targets = sorted(members.intersection(group["designators"]))
        if not targets:
            continue
        if not group["priority"] and not group["citations"]:
            uncited.extend(targets)
            continue
        entry = {
            k: group[k]
            for k in ("mpn", "package", "status", "issues", "missing_subjects")
            if group.get(k)
        }
        entry["designators"] = targets
        if group["citations"]:
            entry["citations"] = [
                {k: v for k, v in ref.items() if v is not None} for ref in group["citations"]
            ]
        elif group.get("lookup_hint"):
            entry["lookup_hint"] = group["lookup_hint"]
            links = {
                r["des"]: r["attributes"]["Datasheet"]
                for r in review["instances"]
                if r["des"] in targets and r.get("attributes", {}).get("Datasheet")
            }
            if links:
                entry["unverified_links"] = links
        guides.append(entry)
    return dict(
        guides=guides,
        uncited=sorted(uncited),
        outside_review=sorted(members - {r["des"] for r in review["instances"]}),
        conflicts=sorted(members.intersection(review["summary"]["conflicting_instances"])),
        pending=[
            r["des"]
            for r in review["instances"]
            if r["des"] in members and r["binding"] == "UNKNOWN"
        ],
    )


def _geometry(inputs: Row, members: set[str]) -> Row:
    parts = {d: p for d, p in inputs["parts"].items() if d in members}
    ids = sorted({p[0] for p in parts.values()})
    index = {key: i for i, key in enumerate(ids)}
    return dict(
        columns=inputs["columns"],
        geometry=[inputs["geometry"][i] for i in ids],
        parts={d: [index[p[0]], *p[1:]] for d, p in parts.items()},
        missing=sorted(members - parts.keys()),
    )


def _replace(value: Any, names: dict[str, str]) -> Any:
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, list):
        return [_replace(v, names) for v in value]
    if isinstance(value, dict):
        return {names.get(k, k): _replace(v, names) for k, v in value.items()}
    return value


def _details(selected: list[str], nodes: Row, evidence: Row) -> Row:
    details: Row = {}
    for d in selected:
        n = nodes[d]
        item = evidence.get(n.get("module"), {"kind": n.get("kind")})
        row = details[d] = dict(item)
        if "review" in n:
            row["reuse_review"] = n["review"]
        if "peers" not in n:
            continue
        template = next((q for q in details if q in n["peers"]), d)
        if template == d:
            row["reusable_with"] = [a for a in n["peers"] if a != d]
            continue
        origin = nodes[template]
        parts = dict(zip(origin["slots"], n["slots"], strict=True))
        nets = {k: v for k, v in zip(origin["nets"], n["nets"], strict=True) if k != v}
        # 仅在映射后逐字段相同的情况下折叠说明，保留每个实例的真实板网。
        base = evidence[origin["module"]]
        if not (parts.keys() & nets.keys()) and _replace(base, parts | nets) == item:
            details[d] = dict(template=template, parts=parts, nets=nets)
    return details


def tree_view(data: Row) -> Row:
    from .agent_summary import _preflight_brief

    tree = data["functional_tree"]
    nodes = tree["nodes"]
    selected = data["expanded"]
    members = {d for a in selected for d in nodes[a]["members"]}
    inputs = data.get("layout_inputs", {})
    brief = data.get("board_brief", {})
    channel = brief.get("channel_plan") or {}
    evidence = {m["module_id"]: m["function_evidence"] for m in data["modules"]}
    review = data["manual_review"]
    connections = dict(tree["connections"])
    cached = data.get("offline_snapshot", False)
    if cached and selected:
        connections["signals"] = [
            r for r in connections.get("signals", []) if set(selected).intersection(r[1:])
        ]
    out: Row = dict(
        ok=True,
        requirements=data["requirements"],
        offline_snapshot=cached,
        source_sha256=review["summary"]["source_sha256"],
        component_count=data["board"]["component_count"],
        connections=connections,
        supply={k: channel[k] for k in ("rails", "supply_gaps") if k in channel},
    )
    if inputs:
        out.update(
            {
                k: inputs[k]
                for k in ("bounds_mil", "outline_verified", "locked_poses", "height_review")
            }
        )
    if "preflight" in data:
        report = _preflight_brief(data["preflight"])
        if cached and selected:
            report["warnings"] = [
                r for r in report["warnings"] if not r.get("des") or r["des"] in members
            ]
        out["preflight"] = report
    if not (cached and selected):
        branches: Row = {}
        other = {}
        for a, n in nodes.items():
            if "module" in n:
                ev = evidence[n["module"]]
                branches.setdefault(ev["hint"], {})[a] = [
                    n["module"],
                    ev["anchor_part"],
                    n["members"],
                ]
            else:
                other[a] = inputs.get("parts", {}).get(a, [None, n["kind"]])[1]
        families: Row = {}
        for a, n in nodes.items():
            if n.get("family"):
                families.setdefault(n["family"], {})[a] = n.get("review") or n["peers"][0]
        out.update(
            functions=branches,
            shared_or_unassigned=other,
            pending=tree["pending"],
            families=families,
            mounting_parts=brief.get("mounting_parts", []),
            navigation="按核心位号、模块编号、族或成员用 expand 展开。族内相同核心标记可复用草图。",
        )
        if inputs:
            area = {}
            for a, n in nodes.items():
                if set(n["members"]) <= inputs["parts"].keys():
                    boxes = [inputs["geometry"][inputs["parts"][d][0]][1] for d in n["members"]]
                    area[a] = round(
                        sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in boxes) * 0.0254**2, 2
                    )
            out["bbox_sum_mm2"] = area
    out["connectors"] = [
        {k: v for k, v in r.items() if k != "device"}
        for r in brief.get("connectors", [])
        if not selected or r["des"] in members
    ]
    if selected:
        out.update(
            modules=_details(selected, nodes, evidence),
            manual_review=_manuals(review, members),
            pinouts={d: tree["pinouts"][d] for d in sorted(members)},
            current_poses={d: p for d, p in tree["poses"].items() if d in members},
        )
        if inputs:
            out["layout_inputs"] = _geometry(inputs, members)
        for key in ("manual_excerpt", "manual_part"):
            if key in data:
                out[key] = data[key]
    for key in ("manual_export", "pending_manuals", "refreshed_from", "refresh_notice"):
        if key in data:
            out[key] = data[key]
    return out
