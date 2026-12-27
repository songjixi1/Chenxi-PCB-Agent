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
        r"^(?:请)?(?:帮我)?(?:沿用|复用|查找|找出|找一下)(?:上次的|之前的|原来的)?", "", text
    )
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
    if any(re.search(r"[左右]侧驱动|桥式驱动", s) for s in names):
        aliases.append("电机驱动")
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


def match(card: Row, tokens: list[str], **extra: Any) -> Row | None:
    """每个词都须在这一张卡命中。仅返回证据字段，不把整张卡塞给模型。"""
    if not tokens:
        return {}
    fields = _fields(card, extra)
    hits: dict[str, str] = {}
    for token in tokens:
        for label, words in fields.items():
            if any(_hit(token, w) for w in words):
                hits[token] = label
                break
        else:
            return None
    return dict(match_basis=tokens, match_fields=hits)


def rank(candidate: Row) -> tuple[int, int, int, int, int]:
    """先排除明确冲突，再优先原始证据，完整分区排在同源的拓扑片段之前。"""
    fields = candidate.get("match_fields", {}).values()
    indirect = sum(1 for f in fields if f in ("补料建议", "用途线索", "来源", "说明"))
    return (
        int(candidate["suitability"] == "INCOMPATIBLE"),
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
        except (ValueError, OSError, KeyError, TypeError) as exc:
            row["source_check"] = dict(status="BLOCKED", reason=str(exc)[:220])
            continue
        ports = checked["ports"]
        missing = sorted(
            {item["source_designator"] for item in checked["result"]["missing_material_bindings"]}
        )
        blockers = checked["blocking_missing"]
        status = "BLOCKED" if blockers else "NEEDS_MATERIALS" if missing else "SOURCE_READY"
        row["source_check"] = dict(
            status=status,
            missing_materials=missing,
            blockers=blockers,
            external_ports=sorted(k for k, v in ports.items() if v["kind"] == "EXTERNAL"),
            internal_net_count=sum(v["kind"] == "INTERNAL" for v in ports.values()),
            pin_count=sum(len(pins) for pins in checked["card"]["pin_details"].values()),
        )
        row["missing_materials"] = missing
