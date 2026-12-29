"""历史检索的词项、证据和排序。搜索命中不能替代电气或目标板核验。"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

Row = dict[str, Any]
# 支持同一语义的中文说法与常用单位。不要将 LF、U1 或网名猜成器件功能。
_UNITS = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s+(mv|ma|v|a|nf|uf|pf|mhz|khz)\b", re.ASCII)
_SEPARATOR = re.compile(r"[\s,，;；/|+、·]+")
_ALNUM = re.compile(r"[a-z0-9_]+(?:[.-][a-z0-9_]+)*")
_DIRECTION = re.compile(r"([左右])(?:路|侧|边)(?=电机驱动|驱动|电机|$)")
_ORDER = {
    "EXACT_MATCH": 0,
    "PARTIAL_ADJUST": 1,
    "INSUFFICIENT_EVIDENCE": 2,
    "REFERENCE_ONLY": 3,
    "INCOMPATIBLE": 4,
}


def normalize(value: object) -> str:
    s = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return _UNITS.sub(r"\1\2", s)


def terms(query: str) -> list[str]:
    """按同一来源求交集。保留料号、网名中的下划线和小数点。"""
    text = normalize(query).strip(" 。？！?!")
    text = re.sub(
        r"^(?:请)?(?:帮我)?(?:沿用|复用|查找|找出|找一下|用(?=上次|以前|之前|原来))"
        r"\s*(?:上次的?|以前的?|之前的?|原来的?)?",
        "",
        text,
    ).strip()
    # 只拆分检索词。不得靠这些词判定电路功能或连接关系。
    text = re.sub(r"(?<=[a-z0-9])(?=[\u4e00-\u9fff])", " ", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff])(?=[a-z]+\d)", " ", text)
    text = re.sub(r"(?:(?<=[\u4e00-\u9fff]{2})|(?<=\s))(?:电路|模块)(?=$|\s)", "", text)
    text = re.sub(r"(按键|复位)(?=复位|按键)", r"\1 ", text)
    text = re.sub(r"([左右][前后])(?=电机驱动|驱动|电机)", r"\1 ", text)
    text = _DIRECTION.sub(r"\1侧 ", text)
    return list(dict.fromkeys(t for t in _SEPARATOR.split(text) if t))


def _words(value: Any) -> list[str]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple | set):
        return [s for item in value for s in _words(item)]
    return [normalize(value)] if value else []


def _fields(card: Row, extra: Row) -> dict[str, list[str]]:
    pins = card.get("pin_details") or {}
    signals = [
        p.get(k) for rows in pins.values() for p in rows for k in ("net", "board_net", "name")
    ]
    names = _words([card.get(k) for k in ("title", "original_title", "name")])
    if card.get("frame_count") == len(card.get("members", [])):
        names.extend(_words(card.get("frame_title")))
    names.extend(_DIRECTION.sub(r"\1侧", n) for n in names.copy())
    hint = (card.get("model_inference") or {}).get("hint")
    aliases: list[str] = []
    if hint == "桥式驱动候选" or (card.get("model_inference") or {}).get("category") in (
        "motor_encoder_connectors",
        "motor_connectors",
    ):
        aliases.extend(("电机驱动", "motor driver"))
    if any(re.search(r"[左右][侧前后]驱动|桥式驱动", s) for s in names):
        aliases.extend(("电机驱动", "motor driver"))
    if any("电机驱动" in s for s in names):
        aliases.append("motor driver")
    if card.get("sheet") == "电机驱动" and card.get("frame_count") == len(card.get("members", [])):
        names.append("电机驱动")
    proposed = [
        p.get(k)
        for p in (card.get("material_proposals") or {}).values()
        for k in ("supplier_part", "mpn", "package", "value")
    ]
    return {
        "位号": _words(card.get("members")),
        "物料": _words([card.get(k) for k in ("mpns", "supplier_parts", "packages", "materials")]),
        "名称": names + _words(extra.get("titles")),
        "网络": _words([card.get("ports"), card.get("nets"), signals, card.get("signal_names")]),
        "说明": _words(
            [card.get("description"), card.get("applicable_conditions"), extra.get("notes")]
        ),
        "来源": _words([card.get(k) for k in ("source_name", "module_id", "id")]),
        "用途线索": _words([hint, aliases]),
        "补料建议": _words(proposed),
    }


def _hit(token: str, word: str) -> bool:
    # 显式星号才允许查系列。限制在标识符的开头，不把 U1 变成 U10。
    if token.endswith("*") and _ALNUM.fullmatch(token[:-1]):
        return bool(re.search(r"(?<![a-z0-9_.-])" + re.escape(token[:-1]), word))
    if token not in word:
        return False
    if _ALNUM.fullmatch(token) and any(c.isdigit() for c in token):
        # 位号和有数字的型号不作前缀猜测，U1 不命中 U10、R_U1 或 U1A。
        return bool(re.search(r"(?<![a-z0-9_.-])" + re.escape(token) + r"(?![a-z0-9_.-])", word))
    return True


def match(
    card: Row, tokens: list[str], *, material_reference: bool = False, **extra: Any
) -> Row | None:
    """默认全部词须命中同一来源。检索列表可暂收完整物料命中的参考，最后统一择优。"""
    if not tokens:
        return {}
    fields = _fields(card, extra)
    hits: dict[str, str] = {}
    for token in tokens:
        for label, words in fields.items():
            if any(_hit(token, w) for w in words):
                hits[token] = label
                break
    unmatched = [token for token in tokens if token not in hits]
    if not unmatched:
        return dict(match_basis=tokens, match_fields=hits)
    # 只宽容中文描述词。位号、网名、数值、通配、版本等不能静默丢弃。
    if not material_reference or any(
        not re.fullmatch(r"[\u4e00-\u9fff]+", word) or re.search("版|代|修订|批次", word)
        for word in unmatched
    ):
        return None
    # 卡名、补料建议和网名都不构成实物料证据，必须逐字等于型号或供应商编号。
    actual = {word.strip() for word in _words([card.get("mpns"), card.get("supplier_parts")])}
    if not any(
        token in actual
        and len(token) >= 4
        and re.search("[a-z]", token)
        and re.search("[0-9]", token)
        for token in hits
    ):
        return None
    return dict(
        match_kind="MATERIAL_REFERENCE",
        match_basis=list(hits),
        match_fields=hits,
        unmatched_terms=unmatched,
    )


def prefer_complete(rows: list[Row]) -> tuple[list[Row], Row]:
    """有完整命中时不混入参考项，只有参考项时标注仍需核实的词和原有工况冲突。"""
    complete = [r for r in rows if r.get("match_kind") != "MATERIAL_REFERENCE"]
    if complete or not rows:
        return complete, {}
    for row in rows:
        if row["suitability"] != "INCOMPATIBLE":
            row["suitability"] = "REFERENCE_ONLY"
        note = "请核实未匹配的描述词 " + "、".join(row["unmatched_terms"])
        row["differences"] = [note, *row.get("differences", [])]
    info: Row = dict(
        match_kind="MATERIAL_REFERENCE",
        reason="没有完整命中。以下仅按完整型号或 C 号提供参考，核实未匹配词和工况后再选择。",
    )
    if all(r["unmatched_terms"] == rows[0]["unmatched_terms"] for r in rows):
        info["unmatched_terms"] = rows[0]["unmatched_terms"]
    return rows, info


_INTERFACE = re.compile(r"插座|插头|接口|排针|排母|接插件|连接器|socket|header|connector", re.I)


def rank(candidate: Row) -> tuple[int, ...]:
    """先排除明确冲突，再优先原始证据，完整分区排在同源的拓扑片段之前。"""
    from .connector_groups import _connector

    hits = candidate.get("match_fields") or {}
    fields = hits.values()
    # 外接模块名也可能出现在插座标题。仅对用途检索的参考项调整排序，保留全部命中。
    mpns = candidate.get("mpns") or []
    interface_hint = (
        candidate.get("suitability") == "REFERENCE_ONLY"
        and bool(hits)
        and set(fields) <= {"名称", "用途线索"}
        and not any(_INTERFACE.search(token) for token in hits)
        and bool(_INTERFACE.search(str(candidate.get("title") or "")))
        and bool(mpns)
        and all(_connector({"mpn": name}) for name in mpns)
    )
    indirect = sum(1 for f in fields if f in ("补料建议", "用途线索", "来源", "说明"))
    return (
        int(candidate["suitability"] == "INCOMPATIBLE"),
        len(candidate.get("unmatched_terms", [])),
        int(interface_hint),
        indirect,
        int(bool(candidate.get("missing_materials"))),
        int(
            bool(candidate.get("frame_count"))
            and candidate["frame_count"] != len(candidate["members"])
        ),
        _ORDER.get(candidate["suitability"], 5),
    )


def group_options(mod: Row, cards: list[Row]) -> list[tuple[Row, Row]]:
    """原生页分组只用自己的器件和网络。整页备注、工况与跨组网络不能相互借用。"""
    refs = sorted(p["des"] for p in mod["parts"])
    current = next((c for c in cards if c["members"] == refs), {})
    sub = mod.get("subcircuits", [])
    if current or (not sub and not cards):
        return [(mod, current)]
    options = []
    # 一个或多个原生组以及未分组成员分别展示，保留每个来源自己的身份。
    lookup = {tuple(g["designators"]): g for g in sub}
    for card in cards:
        key = tuple(card["members"])
        if not key or not set(key).issubset(refs):
            continue
        group = lookup.pop(key, {})
        options.append((_portion(mod, group, card), card))
    for group in lookup.values():
        options.append((_portion(mod, group, {}), {}))
    return options


def _portion(mod: Row, group: Row, card: Row) -> Row:
    refs = set(card.get("members") or group["designators"])
    title = card.get("title") or group["title"]
    return dict(
        mod,
        title=title,
        parts=[p for p in mod["parts"] if p["des"] in refs],
        subcircuits=[group] if group else [],
        groups=[title],
        nets=[],
        usage=None,
        experience={},
        question=None,
        scope_id=card.get("id") or group["subcircuit_id"],
        parent_title=mod["title"],
    )


def _source_endpoints(checked: Row) -> list[Row]:
    """展示可映射的原图网名及选中范围内引脚。单接点并不说明必须外接。"""
    evidence = {
        str(entry.get("board_net") or name).casefold(): (name, entry)
        for name, entry in checked["result"].get("port_evidence", {}).items()
    }
    rows = []
    for net, port in sorted(checked["ports"].items()):
        source, proof = evidence.get(net.casefold(), (net, {}))
        pins = port.get("inside_pins") or []
        outside = port.get("outside_pins") or []
        pads = proof.get("standalone_pads") or []
        verified = bool(
            port.get("graph_board_verified") and proof.get("graph_board_verified", True)
        )
        external = bool(verified and (outside or pads))
        if len(pins) != 1 and not external:
            continue
        row: Row = dict(
            net=net,
            pins=pins,
            outside=outside,
            graph_board_verified=verified,
            kind="EXTERNAL" if external else "SINGLE_PIN",
        )
        if source.casefold() != net.casefold():
            row["source_net"] = source
        if pads:
            row["standalone_pads"] = pads
        rows.append(row)
    return rows


def _source_blockers(checked: Row, notes: list[str]) -> list[str]:
    """只在检索摘要中区分单接点提示。收藏、派生和落图仍核验未经改写的原蓝图。"""
    from eda_agent.circuit_composer.circuit_synthesis import build_subcircuit_blueprint

    if not notes:
        return list(checked["blocking_missing"])
    result = checked["result"]
    spec = result["synthesize_blueprint"]
    bp = result["blueprint"]
    issues = []
    for evidence in (checked["ports"], result.get("port_evidence") or {}):
        for net, proof in evidence.items():
            if proof.get("graph_board_verified") is not True:
                issues.append(f"网络 {net} 的原理图与 PCB 端点未核实")
    # 原卡无缺料时，工作台还会附上蓝图的同一条单脚提示。通过只读对照定位它，
    # 保留另有位号、接线、图板冲突的来源。对照结果不回填到候选或实际派生参数。
    original = build_subcircuit_blueprint(spec)
    if bp != original:
        issues.extend(["预检蓝图与原始器件及接线不一致", *bp["wiring_issues"]])
    singles = {n for ch in result["channels"] for n in ch["unresolved_nets"]}
    comparison = build_subcircuit_blueprint(
        dict(spec, external_ports=[*spec["external_ports"], *singles])
    )
    duplicates = set(original["wiring_issues"]) - set(comparison["wiring_issues"])
    issues.extend(v for v in checked["blocking_missing"] if v not in notes and v not in duplicates)
    issues.extend(comparison["designator_conflicts"])
    issues.extend(comparison["net_conflicts"])
    if len(comparison["wiring_issues"]) > len(comparison["missing_material_bindings"]):
        issues.extend(comparison["wiring_issues"])
    return list(dict.fromkeys(issues))


def check_sources(home: Path, rows: list[Row], limit: int) -> None:
    """沿用工作台的只读预检，不实例化、不改来源，不将来源就绪当成目标适配。"""
    from eda_agent.workbench.module_extract import preview

    from .catalog_notes import require_active

    for row in rows[:limit]:
        if row["suitability"] == "INCOMPATIBLE":
            row["source_check"] = dict(status="SKIPPED", reason="本次工况已冲突")
            continue
        if row["source_type"] == "STANDALONE_MASTER":
            row["source_check"] = dict(status="SKIPPED", reason="独立母版需用 instances 逐实例核对")
            continue
        if not row.get("source_sha256") or not row.get("members"):
            row["source_check"] = dict(status="SKIPPED", reason="来源版本或成员不完整")
            continue
        try:
            require_active(home, row)
            probe = dict(row, anchor=row.get("anchor") or row["members"][0])
            checked = preview(home, Path(row["source_project"]), probe, row["title"])
            notes = checked.get("port_notes") or []
            blockers = _source_blockers(checked, notes)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            row["source_check"] = dict(status="BLOCKED", reason=str(exc)[:220])
            continue
        ports = checked["ports"]
        endpoints = _source_endpoints(checked)
        external = {k for k, v in ports.items() if v["kind"] == "EXTERNAL"}
        external.update(item["net"] for item in endpoints if item["kind"] == "EXTERNAL")
        missing = sorted(
            {item["source_designator"] for item in checked["result"]["missing_material_bindings"]}
        )
        status = "CHECK_PORTS" if notes else "SOURCE_READY"
        if blockers or missing:
            status = "BLOCKED" if blockers else "NEEDS_MATERIALS"
        row["source_check"] = dict(
            status=status,
            missing_materials=missing,
            blockers=blockers,
            endpoints=endpoints,
            external_ports=sorted(external),
            internal_net_count=sum(
                v["kind"] == "INTERNAL" and k not in external for k, v in ports.items()
            ),
            pin_count=sum(len(pins) for pins in checked["card"]["pin_details"].values()),
        )
        if notes:
            row["source_check"]["port_notes"] = notes
        if missing:
            row["source_check"]["material_inputs"] = [
                {
                    k: item[k]
                    for k in ("source_designator", "value", "package", "source_pins")
                    if k in item
                }
                for item in checked["result"]["missing_material_bindings"]
            ]
        row["missing_materials"] = missing
