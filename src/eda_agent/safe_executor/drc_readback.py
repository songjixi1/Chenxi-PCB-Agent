"""同一副本重开前后原生规则明细对账。只把已定位的焊盘视为可跟随器件移动。"""

import json
from collections import Counter
from typing import Any

import contracts as c

from .inspection import Inspection
from .pcb_evidence import pcb_evidence


def _key(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _index(data: Inspection) -> tuple[str, Counter[str]]:
    raw = data.evidence.supplement.get("pcb_check")
    if not isinstance(raw, dict):
        raise ValueError("缺少原生检查")
    # 先检查原生回执完整性、工程库焊盘全集和拼接键唯一性。
    graph = data.graph
    pcb_evidence(graph, raw)
    drc = raw["drc"]
    groups = drc.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("缺少原生检查覆盖范围")
    names = set()
    for item in groups:
        if (
            not isinstance(item, dict)
            or not isinstance(name := item.get("name"), str)
            or not name.strip()
            or name in names
            or type(item.get("count")) is not int
            or item["count"] < 0
        ):
            raise ValueError("原生检查分组异常")
        names.add(name)
    pads = {
        graph.pcb_placements[p.component_unique_id].primitive_id + p.pad_id: k
        for k, p in graph.pads.items()
    }
    # 分组数与明细数口径不同，不能把同一网络上的多个未连接焊盘折叠成一条。
    if bool(drc["violations"]) != any(item["count"] for item in groups):
        raise ValueError("原生分组与明细的有无不一致")
    scope = _key(
        [
            sorted(_key({k: v for k, v in entry.items() if k != "count"}) for entry in groups),
            sorted(_key(x) for x in raw["footprints"]),
        ]
    )
    violations: Counter[str] = Counter()
    for row in drc["violations"]:
        issue = {k: v for k, v in row.items() if k != "globalIndex"}
        if issue["errorType"] == "No Connection":
            issue["obj1"] = pads[issue["obj1"]]
            issue.pop("position", None)
        violations[_key(issue)] += 1
    return scope, violations


def _items(rows: Counter[str]) -> list[c.DiagnosticItem]:
    result = []
    for key in sorted(rows.elements()):
        info: dict[str, Any] = json.loads(key)
        result.append(
            c.DiagnosticItem(code="PCB_DRC", message="原生检查 " + info["errorType"], details=info)
        )
    return result


def compare_drc(left: Inspection, right: Inspection) -> c.RuleCheckComparison:
    """缺证单列为未知。同一错误类型或同一总数不能代替逐项匹配。"""
    scope = "同一工程、板卡、主 PCB 的原生 DRC"
    try:
        if (
            left.graph.project != right.graph.project
            or left.evidence.session == right.evidence.session
        ):
            raise ValueError("原生检查不属于同一工程的独立会话")
        a, old = _index(left)
        b, new = _index(right)
        if a != b:
            raise ValueError("原生规则覆盖范围或工程库封装几何变化")
    except (TypeError, ValueError) as exc:
        return c.RuleCheckComparison(
            coverage_scope=scope,
            unknown_violations=[c.DiagnosticItem(code="DRC_UNVERIFIED", message=str(exc))],
        )
    return c.RuleCheckComparison(
        coverage_scope=scope,
        new_violations=_items(new - old),
        persisted_violations=_items(old & new),
        resolved_violations=_items(old - new),
    )
