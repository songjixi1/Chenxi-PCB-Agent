"""按真实引脚、板网和模块建立核查范围，逐实例复算设计证据。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from eda_agent.module_engine.manual_sources import ManualIndex, read_manual_pages
from eda_agent.pcb_organizer.generic_board import rot_pt

from .local_design import has_model, manual_proof, poses, record
from .local_judgment import evaluate, mounting_hole
from .local_skill import Row, get, put
from .stage1_ledger import digest

SUPPLY = {"VCC", "VDD", "VCORE", "VIN", "AVDD", "DVDD", "VM", "VBAT", "VDDIO", "VDDA", "PVDD"}
GROUND = {"VSS", "GND", "AGND", "DGND", "PGND", "VSSA"}
CRITICAL = (
    SUPPLY
    | GROUND
    | {
        "EP",
        "POWERPAD",
        "BOOT",
        "ISEN",
        "VREF",
        "VSENSE",
        "SW",
        "FB",
        "PH",
        "OUT1",
        "OUT2",
        "VOUT",
        "NRST",
        "RESET",
    }
)
# 仅收录能直接核对的原厂域名。镜像需有同版原厂文件佐证。
SOURCES = {
    "ti.com": {"ti", "texas instruments", "德州仪器", "ti(德州仪器)"},
    "st.com": {"st", "stmicroelectronics", "意法半导体"},
    "analog.com": {"adi", "analog devices"},
    "microchip.com": {"microchip", "microchip technology"},
    "nxp.com": {"nxp", "恩智浦"},
    "infineon.com": {"infineon", "英飞凌"},
    "onsemi.com": {"onsemi", "on semiconductor"},
    "diodes.com": {"diodes", "diodes incorporated"},
    "kyocera-avx.com": {"kyocera avx", "avx"},
}


def native_pins(ctx: Row, live: Row) -> Row:
    """仅用同一会话双网表补足归档缺失的网络名，保留原始缺口。"""
    views = [live[x] for x in ("schematic_netlist", "pcb_netlist")]
    items = ctx["manual_review"]["instances"]
    if any(
        v["projectId"] != live["project_uuid"] or set(v["components"]) != {p["uid"] for p in items}
        for v in views
    ):
        raise ValueError("双网表身份或实例集合不一致")
    supplement = []
    for item in items:
        maps = [v["components"][item["uid"]]["pinInfoMap"] for v in views]
        for pin in item["pins"]:
            n, net = pin["number"], pin["resolved_net"]
            if (
                any(n not in m or m[n]["number"] != n or m[n]["net"] != net for m in maps)
                or maps[0][n]["name"] != pin["name"]
                or pin["schematic_net"] not in ("", None, net)
            ):
                pin["status"] = "CONFLICT"
                continue
            if not net or pin["schematic_net"] or len(pin["pads"]) != 1:
                continue
            pad = pin["pads"][0]
            if pad["state"] == "MISSING_EVIDENCE" and pad["number"] == n and pad["pcb_net"] == net:
                supplement.append(dict(des=item["des"], number=n, net=net, pad=pad["id"]))
                pin["schematic_net"] = net
                pad["state"] = "MATCHED"
    ctx["native_supplement"] = sorted(supplement, key=lambda p: (p["des"], p["number"]))
    return ctx


def context(path: Path, live: Row | None = None, *, board: Row | None = None) -> Row:
    """复用同次实读的布局，图网络和现场补证仍单独核对。"""
    from eda_agent.module_engine.context_rules import build_dynamic_context

    ctx = build_dynamic_context(
        path,
        board=board,
        functional_tree=True,
        include_rules=False,
        manual_index=ManualIndex(version="eda-agent/manuals/v1", records=[]),
    )
    return native_pins(ctx, live) if live is not None else ctx


def inventory(board: Row, ctx: Row, data: Row) -> Row:
    parts = {p["des"]: p for p in board["components"]}
    instances = {i["des"]: i for i in ctx["manual_review"]["instances"]}
    if (
        not parts
        or len(parts) != len(board["components"])
        or set(parts) != set(instances)
        or len(parts) != len(ctx["manual_review"]["instances"])
        or any(p["uid"] != instances[d]["uid"] for d, p in parts.items())
    ):
        raise ValueError("原理图和主板实例未一一对应")
    groups = {d: g for g in ctx["manual_review"]["groups"] for d in g["designators"]}
    modules = []
    by_uid = {p["uid"]: d for d, p in parts.items()}
    for mod in ctx["modules"]:
        modules.append(
            {by_uid[u] for members in mod["sub_groups"].values() for u in members if u in by_uid}
        )
    nets = {d: {q["net"] for q in p["pads"] if q["net"]} for d, p in parts.items()}
    targets = set(data.get("poses") or data.get("targets") or [])
    extra = set(data.get("critical", [])) | set(data.get("checks") or {})
    if (targets | extra) - parts.keys():
        raise ValueError("范围内存在未知位号")
    local = bool(targets and not data.get("board_sections"))
    affected = set(targets) if local else set(parts)
    branch = set().union(*(nets[d] for d in targets))
    returns = {
        q["resolved_net"]
        for i in instances.values()
        for q in i["pins"]
        if q["name"].upper() in GROUND and q["resolved_net"]
    }
    affected.update(d for d, n in nets.items() if (n & branch) - returns)
    for m in modules:
        if m & targets:
            affected.update(m)
    affected.update(extra)
    required = []
    excluded = {}
    unknown = []
    for d, i in sorted(instances.items()):
        names = {str(p["name"]).upper() for p in i["pins"]}
        if (
            not groups[d]["mpn"]
            or not groups[d]["package"]
            or i["kind"] == "other"
            and not names & CRITICAL
        ):
            unknown.append(d)
        if d not in affected:
            excluded[d] = "未涉及目标网络或所在模块，仍做全板基础扫描"
        elif d in extra or (names & CRITICAL and len(i["pins"]) >= 3) or groups[d]["priority"]:
            required.append(d)
        else:
            excluded[d] = f"{i['kind']}，{len(i['pins'])} 脚，未触发关键件规则，仍核实相关外围"
    return dict(
        required=required,
        unknown=unknown,
        excluded=excluded,
        affected=sorted(affected),
        scope="目标关联支路" if local else "整板",
        total=len(parts),
        targets=sorted(targets),
    )


def point(part: Row, number: str, at: Row) -> tuple[float, float]:
    (pad,) = [p for p in part["pads"] if str(p["num"]) == number]
    x, y, a = at[part["des"]]
    dx, dy = rot_pt(pad["x"], pad["y"], a)
    return x + dx, y + dy


def check_pair(parts: Row, pins: Row, d: str, rule: Row, before: Row, at: Row) -> Row:
    num = rule["pin"]
    other, n = rule["to"].rsplit(".", 1)
    if other == d or other not in parts:
        raise ValueError("外围件不存在或指向自身")
    net = rule["net"]
    for des, k in ((d, num), (other, n)):
        q = pins[des][k]
        (pad,) = q["pads"]
        (actual,) = [v for v in parts[des]["pads"] if str(v["num"]) == k]
        if (
            not net
            or q["schematic_net"] != net
            or q["resolved_net"] != net
            or pad["state"] != "MATCHED"
            or pad["pcb_net"] != net
            or pad["number"] != k
            or actual["net"] != net
            or actual["id"] != pad["id"]
        ):
            raise ValueError(f"{des}.{k} 实际引脚、网络或焊盘不匹配")

    def distance(pos: Row) -> float:
        return math.dist(point(parts[d], num, pos), point(parts[other], n, pos)) * 0.0254

    value = distance(at)
    quote = rule["quote"]
    limit = rule.get("max_mm")
    conclusion = "待布线或实测"
    if limit is not None:
        match = re.search(
            r"(?:at most|no more than|≤|不超过|不得超过|最大)\s*(\d+(?:\.\d+)?)\s*mm\b", quote, re.I
        )
        if (
            not match
            or float(match[1]) != limit
            or not 0 < limit < math.inf
            or not re.search(r"中心距|center.to.center", quote, re.I)
        ):
            raise ValueError("原文未支持该焊盘中心距上限及单位")
        conclusion = (
            "满足" if value <= limit else "违反" if rule["level"] == "硬要求" else "建议偏离"
        )
    elif re.search(r"\d\s*mm\b", quote, re.I):
        if rule["level"] == "硬要求" or re.search(r"中心距|center.to.center", quote, re.I):
            raise ValueError("含量化尺寸，须核实测量定义及限值")
        conclusion = "测量定义待核，保守报告中心距，不判达标"
    if rule["level"] == "硬要求" and limit is None:
        raise ValueError("未支持该硬要求的客观核验方法")
    if rule["level"] not in ("硬要求", "建议", "示例") or any(
        len(rule[k].strip()) < 6 for k in ("condition", "decision", "tradeoff")
    ):
        raise ValueError("缺适用条件、布置理由或替代位置与取舍")
    return dict(
        pair=f"{d}.{num}:{other}.{n}",
        net=net,
        method="同网焊盘中心距",
        unit="mm",
        baseline=distance(before),
        draft=value,
        reopened=None,
        conclusion=conclusion,
        rule=rule,
    )


def original(home: Path, key: str, cache: Row) -> Row:
    if key not in cache:
        folder = record(home, key)
        proof = manual_proof(home, key)
        req = get(folder / "request.json")
        if req["action"] != "manual" or req["arguments"].get("url", proof["url"]) != proof["url"]:
            raise ValueError("原文来源记录不一致")
        pages = read_manual_pages(folder / "manual.pdf", proof["pages"])
        if pages != get(folder / "result.json")["excerpt"]:
            raise ValueError("引文与当前 PDF 实读内容不一致")
        if not get(folder / "result.json").get("image_sha256"):
            raise ValueError("缺原始渲染摘要，须重新读取原页")
        from hashlib import sha256

        from eda_agent.module_engine.local_manual import render_page

        for n in proof["pages"]:
            if (
                proof["images"].get(f"page-{n}.png")
                != sha256(render_page(folder / "manual.pdf", n)).hexdigest()
            ):
                raise ValueError("指定图页与 PDF 原页重新渲染的结果不符")
        cache[key] = dict(proof=proof, text={p["page"]: p["text"] for p in pages["pages"]})
    return dict(cache[key])


def verify_instance(
    home: Path, d: str, spec: Row, parts: Row, pins: Row, cache: Row, at: Row, before: Row
) -> Row:
    part = parts[d]
    attrs = part["part_identity"]
    for field, k in (
        ("Manufacturer", "manufacturer"),
        ("Manufacturer Part", "mpn"),
        ("Supplier Footprint", "package"),
        ("Variant", "variant"),
    ):
        if attrs.get(field, [""] if k == "variant" else []) != [spec.get(k, "")]:
            raise ValueError(f"{field} 缺失或变体不一致")
    if not part["fp_verified"] or part["fp_reference_conflict"] or part["mpn"] != spec["mpn"]:
        raise ValueError("封装或完整订货号不符")
    docs = {}

    def cite(item: Row) -> str:
        key = item["manual"]
        source = original(home, key, cache)
        docs[key] = source["proof"]
        parsed = urlsplit(docs[key]["url"])
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not any(
            (host == domain or host.endswith("." + domain))
            and spec["manufacturer"].casefold() in brands
            for domain, brands in SOURCES.items()
        ):
            raise ValueError("原厂与来源域名关联未核实，镜像仅作线索")
        text = source["text"][item["page"]]
        if len(item["quote"].strip()) < 8 or item["quote"] not in text:
            raise ValueError("物理页或逐字引文不匹配")
        return str(text)

    if len({(v["page"], v["quote"]) for v in spec["sources"].values()}) < 4:
        raise ValueError("核查主题未分别定位原文")
    for topic in ("identity", "conditions", "pins", "application", "layout", "thermal"):
        loc = spec["sources"][topic]
        cite(loc)
        if loc["manual"] != spec["manual"]:
            raise ValueError("主件核查须引用同版文档")
    identity = spec["sources"]["identity"]["quote"]
    if not all(
        has_model(identity, k)
        for k in [spec["mpn"], spec["package"], spec.get("variant") or spec["mpn"]]
    ):
        raise ValueError("原厂订货表缺完整变体或封装")
    raw = " ".join(original(home, spec["manual"], cache)["text"].values())
    if not all(has_model(raw, spec[k]) for k in ("document", "revision")):
        raise ValueError("文档编号或修订不符")
    fig = spec["figure"]
    if fig["status"] != "已核实推荐布局图":
        raise ValueError("推荐布局图待核：" + fig["status"])
    page = cite(fig)
    if (
        not has_model(fig["quote"], fig["number"])
        or fig["title"] not in fig["quote"]
        or not re.search(r"布局|layout|placement", fig["title"], re.I)
        or fig["package"] != spec["package"]
        or not fig["layer"].strip()
        or any(len(fig[k].strip()) < 8 for k in ("relation", "loop", "adoption", "deviation"))
    ):
        raise ValueError("图题、封装、板层、位置关系或本板取舍不完整")
    if fig["manual"] != spec["manual"] and not all(
        has_model(page, k) for k in [spec["mpn"], spec["package"]]
    ):
        raise ValueError("补充图页未核实准确料号和封装")
    if (
        docs[fig["manual"]]["images"].get(f"page-{fig['page']}.png") != fig["image_sha256"]
        or not fig["image_sha256"]
    ):
        raise ValueError("未读取指定原图或图页发生改变")
    actual = pins[d]
    if not actual or len(actual) != len(part["pads"]):
        raise ValueError("脚位不唯一或缺失")
    if set(actual) != set(spec["pin_map"]) or set(actual) != {str(p["num"]) for p in part["pads"]}:
        raise ValueError("脚位覆盖不完整")
    for k, p in actual.items():
        name = p["name"]
        if p["resolved_net"] and (
            len(p["pads"]) != 1
            or p["pads"][0]["state"] != "MATCHED"
            or p["schematic_net"] != p["resolved_net"]
        ):
            raise ValueError(f"{k} 脚实际接网未核实")
        if (
            not name
            or spec["pin_map"][k] != name
            or not has_model(spec["sources"]["pins"]["quote"], name)
            or not has_model(spec["sources"]["pins"]["quote"], k)
        ):
            raise ValueError(f"{k} 脚功能未核实")
    required = {k for k, p in actual.items() if p["name"].upper() in CRITICAL and p["resolved_net"]}
    rules = spec["rules"]
    if (
        not rules
        or not required <= {r["pin"] for r in rules}
        or not set(fig["pairs"])
        or set(fig["pairs"]) != {r["to"] for r in rules}
    ):
        raise ValueError("关键引脚或图示外围测量漏项")
    rows = []
    for rule in rules:
        cite(rule)
        if rule["level"] != "硬要求" and re.search(r"\bmust\b|不得超过|必须", rule["quote"], re.I):
            raise ValueError("不能把硬要求降级为示例或建议")
        if rule["manual"] not in (spec["manual"], fig["manual"]) or not has_model(
            rule["quote"], actual[rule["pin"]]["name"]
        ):
            raise ValueError("测量引文与实际脚位不符")
        rows.append(check_pair(parts, pins, d, rule, before, at))
    return dict(
        documents=docs, measurements=rows, figure=fig, review="图意与工程取舍须对照原页人工复核"
    )


def audit(
    home: Path,
    board: Row,
    ctx: Row,
    data: Row,
    at: Row,
    history: Row,
    mechanical: Row,
    physical: Row,
) -> Row:
    scope = inventory(board, ctx, data)
    parts = {p["des"]: p for p in board["components"]}
    instances = {i["des"]: i for i in ctx["manual_review"]["instances"]}
    pins = {d: {p["number"]: p for p in i["pins"]} for d, i in instances.items()}
    before = poses(board)
    findings: dict[str, list[Row]] = defaultdict(list)
    blockers = []
    reviews = {}
    cache: Row = {}
    affected = set(scope["affected"])
    judgments = data.get("judgments", {})
    if not isinstance(judgments, dict) or set(judgments) - {p["mpn"] for p in parts.values()}:
        raise ValueError("工程判断必须按本板实际完整料号分组")
    decisions = {}

    def note(
        code: str,
        d: str,
        fact: str,
        impact: str,
        action: str,
        *,
        hard: bool = False,
        major: bool = False,
        kind: str = "疑似风险",
    ) -> None:
        if hard or major:
            blockers.append(f"{d} {fact}")
        findings[code].append(
            dict(
                des=d,
                fact=fact,
                impact=impact,
                action=action,
                evidence="context.json、geometry.json 或原厂引文",
                confidence="几何实算"
                if code == "几何"
                else "证据不足"
                if kind == "缺少条件"
                else "实读事实，影响待核",
                kind=kind,
                level="禁止执行"
                if hard
                else "重大风险"
                if major
                else "常规设计"
                if code in ("回流待验", "已核实悬空", "机械安装孔")
                else "工程判断",
                blocking=hard or major,
                in_scope=d in affected,
                authorized_move=d in data.get("poses", {}),
                state="待复核",
            )
        )

    modules = {
        m["anchor_designator"]: {u for ids in m["sub_groups"].values() for u in ids}
        for m in ctx["modules"]
        if m.get("anchor_designator")
    }
    for d in scope["required"]:
        decision = judgments.get(parts[d]["mpn"])
        strict = d in data.get("checks", {})
        try:
            if strict:
                review = verify_instance(home, d, data["checks"][d], parts, pins, cache, at, before)
            elif decision is not None:
                review = evaluate(
                    home, d, decision, parts, pins, cache, before, at, data, mechanical
                )
            else:
                raise ValueError("缺原厂核查或工程判断及实际依据")
            for r in review["measurements"]:
                peripheral = r["rule"]["to"].rsplit(".", 1)[0]
                if (
                    d in modules
                    and parts[peripheral]["uid"] not in modules[d]
                    and any(
                        other != d
                        and other in parts
                        and parts[other]["mpn"] == parts[d]["mpn"]
                        and parts[peripheral]["uid"] in members
                        for other, members in modules.items()
                    )
                ):
                    raise ValueError(f"{peripheral} 属于另一同型支路，须复核共享关系")
                if r["conclusion"] in ("违反", "建议偏离"):
                    hard = r["conclusion"] == "违反"
                    note(
                        "距离上限",
                        d,
                        f"{r['pair']} {r['draft']} mm，{r['conclusion']}",
                        "可能影响回路",
                        "调整草案并复测",
                        hard=hard,
                        kind=r["conclusion"],
                    )
            if not strict:
                decisions[d] = review["basis"]
                note(
                    "设计取舍",
                    d,
                    review["basis"] + "，" + review["decision"],
                    review["limitation"],
                    "核对实测与已列限制，不推定原厂符合性",
                )
            reviews[d] = review
        except (ValueError, KeyError, TypeError, OSError, IndexError, AttributeError) as exc:
            note(
                "资料缺口",
                d,
                str(exc),
                "无法确认布局依据",
                "核对实接和资料，无法取得图时说明检索、适配与风险",
                hard=strict or decision is not None,
                major=not strict and decision is None,
                kind="缺少条件",
            )
    for ref in data.get("parameter_examples", []):
        d = ref["des"]
        try:
            src = original(home, ref["manual"], cache)
            text = src["text"][ref["page"]]
            link = ref["pin"].split(".")
            net = pins[link[0]][link[1]]["resolved_net"]
            if (
                not net
                or not any(p["resolved_net"] == net for p in pins[d].values())
                or ref["quote"] not in text
                or not ref["example"].strip()
                or ref["example"] not in ref["quote"]
                or len(ref["quote"].strip()) < 8
                or not has_model(" ".join(src["text"].values()), parts[link[0]]["mpn"])
            ):
                raise ValueError("原文或支路不符")
            if ref["example"] != parts[d]["val"]:
                note(
                    "示例差异",
                    d,
                    f"{ref['pin']} 在 {net} 上实读 {parts[d]['val']}，资料 {ref['manual']} 第 {ref['page']} 页示例 {ref['example']}",
                    "标称值或单位可能不同，示例不足以判违规",
                    "复核单位、工况与设计意图，未改 BOM",
                )
        except (ValueError, KeyError, OSError, IndexError):
            note(
                "参数引文",
                d,
                "示例与支路或资料不匹配",
                "无法判断参数差异",
                "复核器件、页码和实接",
                hard=True,
            )
    cap_nets = {
        d: {q["resolved_net"] for q in pins[d].values() if q["resolved_net"]}
        for d, i in instances.items()
        if i["kind"] == "cap"
    }
    peers: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(dict)
    for d, pp in pins.items():
        ground = {
            p["resolved_net"]
            for p in pp.values()
            if p["name"].upper() in GROUND and p["resolved_net"]
        }
        for k, p in pp.items():
            net = p["resolved_net"]
            name = p["name"].upper()
            if p["status"] == "CONFLICT" or any(
                q["state"] == "CONFLICT" or net and q["pcb_net"] != net for q in p["pads"]
            ):
                note(
                    "图板冲突",
                    d,
                    f"{k} 脚 {net} 与 {p['pads']} 不一致",
                    "可能接错网络",
                    "先核图板，禁止自动改网",
                    hard=True,
                    kind="实读冲突",
                )
            if not net and name not in ("NC", "DNC"):
                if mounting_hole(parts[d]):
                    note(
                        "机械安装孔",
                        d,
                        "单孔无网，已识别安装件",
                        "不判电气悬空",
                        "核实紧固件与结构间隙",
                    )
                    continue
                if f"{k}:{name}" in reviews.get(d, {}).get("allowed_open", []):
                    note(
                        "已核实悬空",
                        d,
                        f"{name} {k} 脚原厂允许悬空",
                        "保留图板实接",
                        "变更资料后复核",
                    )
                    continue
                note(
                    "悬空",
                    d,
                    f"{k} 脚 {name} 未见接网",
                    "启动、使能或散热可能受影响",
                    "核实未用脚处理和内部偏置",
                    major=name in SUPPLY | GROUND and d in affected,
                )
            if net and name in SUPPLY:
                caps = sorted(e for e, nets in cap_nets.items() if net in nets and ground & nets)
                if not caps:
                    note(
                        "旁路待查",
                        d,
                        f"{k} 脚 {name} 在 {net} 未找到至本件已识别地的电容",
                        "电源瞬态或参考地未核实",
                        "核对地脚、支路去耦和实际回流，勿擅自加件",
                        major=d in affected and bool(ground),
                    )
                else:
                    near = []
                    for e in caps:
                        for num, q in pins[e].items():
                            if q["resolved_net"] == net:
                                near.append(
                                    (
                                        math.dist(point(parts[d], k, at), point(parts[e], num, at))
                                        * 0.0254,
                                        e,
                                        num,
                                    )
                                )
                    if near:
                        mm, e, num = min(near)
                        note(
                            "回流待验",
                            d,
                            f"{d}.{k} 至 {e}.{num} 同网 {net} 最近候选 {mm:.4f} mm",
                            "中心距不能证明回流或有效容量",
                            "核实支路、容差和布线后回路",
                            kind="待布线或实测",
                        )
            if not net or d not in scope["required"]:
                continue
            if name in GROUND | SUPPLY:
                continue
            nearby = {
                e: parts[e]["val"] or parts[e]["mpn"]
                for e, i in instances.items()
                if i["kind"] in ("cap", "res", "ind")
                and any(q["resolved_net"] == net for q in pins[e].values())
            }
            if name in (
                "NRST",
                "RESET",
                "RST",
                "FB",
                "VSENSE",
                "ISEN",
                "VREF",
                "EN",
                "ENA",
                "BOOT",
            ):
                note(
                    "参数复核",
                    d,
                    f"{k} 脚 {name} 网络 {net}，外围 {nearby}",
                    "偏置、采样或启动条件可能不同",
                    "逐件比对原厂典型值和实际工况，保持原值",
                    kind="待核参数",
                )
            if parts[d]["mpn"]:
                peers[parts[d]["mpn"], k][d] = sorted(nearby.values())
    for (mpn, k), entries in peers.items():
        if len(set(map(tuple, entries.values()))) > 1:
            for d, values in entries.items():
                note(
                    "通道差异",
                    d,
                    f"{mpn} {k} 脚外围 {values}",
                    "同型支路存在差异，可能是有意设计",
                    "核对各路负载和用途，不按多数改值",
                )
    for d in mechanical.get("missing_height_designators", []):
        note(
            "缺模型", d, "未获得模型高度", "装配间隙未知", "补齐模型或复核实物尺寸", kind="缺少条件"
        )
    for reason in physical.get("hard_failure_reasons", []):
        note(
            "几何",
            "全板",
            str(reason),
            "几何或丝印不满足",
            "定位图元，修改草案",
            hard=True,
            kind="几何冲突",
        )
    if history.get("status") == "UNAVAILABLE" and data.get("history_channels"):
        blockers.append("历史母版当前不可访问，无法确认适用性")
    for d, p in before.items():
        if list(at[d]) != list(p) and (
            d not in data.get("poses", {}) or parts[d]["locked"] or d in data.get("fixed", [])
        ):
            blockers.append(f"{d} 超范围位姿变化")
    coverage = {}
    for category, codes, detail in (
        ("电路与引脚", ["图板冲突", "悬空"], "逐脚图板及悬空，电压域、极性和接口方向需复核"),
        (
            "器件与参数",
            ["参数复核", "资料缺口", "示例差异", "参数引文"],
            "额定值、功耗、有效容量和 ESR 待核",
        ),
        ("供电与功率", ["旁路待查", "回流待验"], "供电脚至同网电容，负载、铜厚、回流及热待验"),
        ("信号与功能", ["通道差异"], "同型逐脚外围差异，晶振、保护与串扰待核"),
        ("机械与制造", ["缺模型", "几何"], "板框、本体、焊盘和位号，外壳与可焊性待核"),
        ("历史复用", [], str(history.get("status", "未读取")) + "，实际工况、用途、经验另核"),
    ):
        status = (
            "发现问题"
            if any(r["level"] != "常规设计" for k in codes for r in findings.get(k, []))
            else "已检查"
        )
        if category == "历史复用" and history.get("status") in (None, "UNAVAILABLE"):
            status = "缺少条件"
        if category == "机械与制造" and not mechanical:
            status = "缺少条件"
        coverage[category] = dict(status=status, detail=detail)
    return dict(
        inventory=scope,
        native_supplement=ctx.get("native_supplement", []),
        summary=dict(
            expected=len(scope["required"]),
            checked=len(reviews),
            pending=sorted(set(scope["required"]) - reviews.keys()),
            blockers=len(blockers),
        ),
        coverage=coverage,
        judgments=decisions,
        risk_counts={
            level: sum(r["level"] == level for rows in findings.values() for r in rows)
            for level in ("禁止执行", "重大风险", "工程判断", "常规设计")
        },
        findings=dict(findings),
        instances=reviews,
        blockers=blockers,
        geometry=physical,
        history=history.get("status"),
        revision=board["archive_sha256"],
        sources={key: doc["proof"] for key, doc in cache.items()},
        poses=digest(at),
    )


def distance_delta(old: Row, new: Row) -> list[Row]:
    old_values = {
        r["pair"]: r["draft"] for v in old.get("instances", {}).values() for r in v["measurements"]
    }
    return [
        dict(
            pair=r["pair"],
            old=old_values[r["pair"]],
            new=r["draft"],
            unit="mm",
            change="缩短" if r["draft"] < old_values[r["pair"]] else "增大",
        )
        for v in new.get("instances", {}).values()
        for r in v["measurements"]
        if r["pair"] in old_values and r["draft"] != old_values[r["pair"]]
    ]


def changes(old: Row, new: Row) -> Row:
    def keyed(report: Row) -> Row:
        return {
            digest([k, r["des"], r["fact"]]): r
            for k, rows in report["findings"].items()
            for r in rows
        }

    a, b = keyed(old), keyed(new)
    return dict(
        新增=[b[k] for k in sorted(b.keys() - a.keys())],
        消除=[a[k] for k in sorted(a.keys() - b.keys())],
        仍待核=len(a.keys() & b.keys()),
        距离变化=distance_delta(old, new),
    )


def baseline(home: Path, run: Path, board: Row, ctx: Row, data: Row, history: Row) -> Row:
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout

    from .mechanical_check import check_3d

    geo = audit_initial_layout(board, min_clearance_mil=0, board_margin_mil=0, advisory=True)
    try:
        mechanical = check_3d(run / "before/board.epro2")
    except Exception as exc:
        mechanical = {}
        put(run / "mechanical-error.json", dict(error=str(exc), checked=False))
        put(run / "mechanical.json", dict(error=str(exc), checked=False))
    else:
        put(run / "mechanical.json", mechanical)
    live = get(run / "before/live.json")
    report = audit(
        home, board, native_pins(ctx, live), data, poses(board), history, mechanical, geo
    )
    report["ink"] = get(run / "ink.json")
    if not report["ink"]["clear"]:
        report["blockers"].append("基线存在位号缺陷，详见 ink.json")
        report["summary"]["blockers"] = len(report["blockers"])
    report["native_drc"] = dict(summary=live["drc_summary"], detail="before/live.json")
    report["source"] = "客户端实读"
    put(run / "audit.json", report)
    return dict(
        **report["summary"], categories=list(report["findings"]), detail=str(run / "audit.json")
    )


def return_path_review(run: Path, board: Row, stage: str, archive: Path | None = None) -> Row:
    """完整路径留在本轮证据目录，默认只展开每个供电口的首要支路。"""
    from eda_agent.safe_executor.return_review import audit_return_paths

    if (stage == "planned") != (archive is None):
        raise ValueError("预检仅可使用规划位姿，实测必须指向对应归档")
    detail = run / f"{stage}-return-paths.json"
    report = audit_return_paths(board, archive)
    if not archive:
        report["warnings"].insert(0, "布局预检只查规划端点，不沿用旧铜线")
    report.update(
        stage=stage,
        archive=str(archive) if archive else None,
        archive_sha256=board.get("archive_sha256") if archive else None,
    )
    put(detail, report)
    domains = report.pop("power_domains")
    bridges = report.pop("bridge_pairs")
    report.pop("copper")
    report["scope"] += " 摘要仅展示前 8 个接口各首个支路、前 4 组桥输出，其余见 detail。"
    return dict(
        **report,
        detail=str(detail),
        power_domain_count=len(domains),
        power_domains=[dict(d, branches=d["branches"][:1]) for d in domains[:8]],
        bridge_pair_count=len(bridges),
        bridge_pairs=bridges[:4],
    )


def archive_review(home: Path, run: Path, data: Row) -> Row:
    """可重复的归档只读审查，不登记工作目标，不提供写入计划。"""
    from hashlib import sha256

    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.pcb_organizer.generic_board import layout_geometry
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout
    from eda_agent.pcb_organizer.layout_preview import render_layout_preview_svg

    from .local_design import search
    from .mechanical_check import check_3d

    path = Path(data["source"]).resolve(strict=True)
    board = layout_geometry(parse_layout_board(path))
    ctx = context(path, board=board)
    put(run / "context.json", ctx)
    put(run / "geometry.json", board)
    history, _ = search(home, run, path, board)
    geo = audit_initial_layout(board, min_clearance_mil=0, board_margin_mil=0, advisory=True)
    mechanical_error = None
    try:
        mechanical = check_3d(path)
    except Exception as exc:
        mechanical = {}
        mechanical_error = str(exc)
        put(run / "mechanical-error.json", dict(error=mechanical_error, checked=False))
    put(run / "mechanical.json", mechanical or dict(error=mechanical_error, checked=False))
    render_layout_preview_svg(board, poses(board), run / "before.svg")
    report = audit(
        home,
        board,
        ctx,
        {
            k: data[k]
            for k in ("targets", "critical", "checks", "parameter_examples", "judgments", "pairs")
            if k in data
        },
        poses(board),
        history,
        mechanical,
        geo,
    )
    paths = return_path_review(run, board, "archive", path)
    if sha256(path.read_bytes()).hexdigest() != board["archive_sha256"]:
        raise ValueError("审查期间归档变化")
    report["source"] = "离线归档，未读取客户端 DRC、制版图层或原生模型"
    put(run / "audit.json", report)
    from .circuit_info import build_index, query_index
    from .fact_check import build_facts

    circuit = build_index(board, ctx, history, path)
    result = dict(
        run=run.name,
        source=str(path),
        action="archive_review",
        return_paths=paths,
        history=history["status"],
        status=report["source"],
        total=len(board["components"]),
        unchanged=True,
        circuit=query_index(circuit, data),
        facts=build_facts(
            board,
            data=data,
            ink=None,
            mechanical=mechanical or None,
            layers=None,
            three_d_attempted=True,
            three_d_error=mechanical_error,
        ),
    )
    if mechanical_error:
        result["mechanical_error"] = mechanical_error
    put(run / "result.json", result)
    return result
