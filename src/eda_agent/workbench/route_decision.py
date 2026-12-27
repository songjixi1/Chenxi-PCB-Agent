"""比较同组试布回执中的原稿与候选。只提供判断依据，不接受提案或改板。"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from eda_agent.pcb_organizer.trial_run import difference

from .route_diagnostic import comparison_diagnostic

Row = dict[str, Any]
_PARALLEL = {
    "HEAD_TO_TAIL_BLOCKING": "首尾串列",
    "END_TO_END_BLOCKING": "背靠背串列",
    "ANTIPARALLEL_CROSSING": "反向交叉",
}


def _layout_risks(layout: Row) -> Counter[str]:
    """保留问题涉及的位号、焊盘和种类，避免把总数相等当成同一批旧问题。"""
    risks: Counter[str] = Counter()
    parallel = layout.get("parallel_decoupling_check", {})
    issues = parallel.get("violations", [])
    if parallel.get("violation_count", len(issues)) != len(issues):
        raise ValueError("并联去耦问题明细不全")
    for pair in issues:
        a, b = sorted((pair["a"], pair["b"]))
        nets = "/".join(sorted(pair.get("nets", [])))
        kind = pair.get("kind", "")
        risks[f"并联去耦 {a} 与 {b} {nets} {_PARALLEL.get(kind, kind)}".strip()] += 1

    silk = layout.get("silkscreen_audit", {})
    defects: Counter[str] = Counter()
    for item in silk.get("inverted_items", []):
        defects[f"丝印倒置 {item['designator']}"] += 1
    for ref in silk.get("oob_items", []):
        defects[f"丝印越界 {ref}"] += 1
    for item in silk.get("silk_overlaps", []):
        a, b = sorted((item["a"], item["b"]))
        defects[f"丝印相压 {a} 与 {b}"] += 1
    for item in silk.get("pad_overlaps", []):
        defects[f"丝印 {item['designator']} 压焊盘 {item['pad']}"] += 1
    for item in silk.get("body_occluded", []):
        defects[f"丝印 {item['designator']} 被 {item['occluded_by']} 遮挡"] += 1
    if layout.get("silkscreen_defects", defects.total()) != defects.total():
        raise ValueError("丝印问题明细不全")
    risks.update(defects)
    for item in layout["hard_failure_reasons"]:
        # 已按问题对象核对的两类汇总会随修复数目变化，不能把数量下降误报为新增。
        if (issues and item.startswith("并联去耦布局违规：")) or (
            defects and item.startswith("位号丝印缺陷：")
        ):
            continue
        risks[item] += 1
    for ref in layout.get("body_geometry_fallback_designators", []):
        risks[f"本体边界待核 {ref}"] += 1
    return risks


def _pour_spec(case: Row) -> Row | None:
    if "pour" not in case:
        return None
    p = case["pour"]
    # 同一试布文件的基础规则共享。每案单列的铺铜参数须相同，铺铜面积等为结果。
    stats = {
        "vias",
        "areas_mm2",
        "board_mm2",
        "removed_islands",
        "pad_groups",
        "islands",
        "reference_gaps",
    }
    if not p.get("net") or not p.get("min_width_mil"):
        raise ValueError("双面试铺参数不全")
    return {k: v for k, v in p.items() if k not in stats}


def _gap_risks(base: Row, candidate: Row, watch: set[str], changes: list[Row]) -> list[str]:
    """对已连通的同一重点网，对照正对面未覆盖的中心线投影，沿用长度退化容差。"""
    before, after = base.get("pour", {}), candidate.get("pour", {})
    if not before or not ("reference_gaps" in before or "reference_gaps" in after):
        return []
    old = {row["net"]: row["outside_mm"] for row in before.get("reference_gaps", [])}
    new = {row["net"]: row["outside_mm"] for row in after.get("reference_gaps", [])}
    risks = []
    for net in sorted(watch - {before["net"]}):
        a, b = base["report"]["per_net"][net], candidate["report"]["per_net"][net]
        if not a["connected"] or not b["connected"]:
            continue
        if net in old and net not in new and b["length_mm"]:
            risks.append(f"{net} 缺少开窗投影复核")
            continue
        if net not in old and a["length_mm"]:
            continue  # 原案有几何冲突时可能未测量投影，不把未知长度当作零。
        delta = round(new.get(net, 0) - old.get(net, 0), 3)
        if not delta:
            continue
        row = next((c for c in changes if c["net"] == net), None)
        if row is None:
            row = dict(net=net, mm=0.0, vias=0, both=True)
            changes.append(row)
        row["outside_mm"] = delta
        if delta > 0.2:
            risks.append(f"{net} 开窗投影增加 {delta:g} mm")
    return risks


def _layout_concerns(
    base: Row, candidate: Row, regressions: list[str]
) -> tuple[list[str], Counter[str]]:
    old, new = _layout_risks(base["layout"]), _layout_risks(candidate["layout"])
    concerns = list(regressions)
    old_silk = base["layout"].get("silkscreen_audit", {})
    new_silk = candidate["layout"].get("silkscreen_audit", {})
    if old_silk.get("visible_count", 0) > new_silk.get("visible_count", 0):
        concerns.append("可见丝印位号减少")
    if added := (new - old):
        concerns.append("新增布局风险 " + "、".join(list(added)[:3]))
    return concerns, new


def decide(base: Row, candidate: Row, watch: set[str], regressions: list[str]) -> Row:
    """增量均为候选减原稿。未通时总长仅表示已有铜线，不作为节省量。"""
    result: Row = dict(eligible=False, delta_mm=0.0, delta_vias=0, delta_connected=0, changes=[])
    comparable = False

    def finish(reason: str, eligible: bool = False) -> Row:
        diagnostic = comparison_diagnostic(base, candidate, watch, comparable=comparable)
        if diagnostic["preview_only"]:
            # 未通稿也给出与正式选稿相同的风险提示，不改变选稿理由或生成提案。
            try:
                concerns, _ = _layout_concerns(base, candidate, regressions)
                concerns.extend(
                    _gap_risks(base, candidate, watch or set(base["report"]["per_net"]), [])
                )
                diagnostic["notes"].extend(concerns)
                diagnostic["notes"].append("仅供预览，不生成可采纳提案")
            except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
                diagnostic["preview_only"] = False
                diagnostic["notes"].append(f"预览复核依据不足 {exc}")
        return dict(result, eligible=eligible, reason=reason, diagnostic=diagnostic)

    try:
        a, b = base["report"], candidate["report"]
        for report in (a, b):
            if not math.isfinite(report["length_mm"]) or report["length_mm"] < 0:
                return finish("试布长度不可用，请复核回执")
        dl = round(float(b["length_mm"] - a["length_mm"]), 3)
        dv = b["vias"] - a["vias"]
        dc = b["connected_nets"] - a["connected_nets"]
        result.update(delta_mm=dl, delta_vias=dv, delta_connected=dc)
        if not base["engine"] or base["engine"] != candidate["engine"]:
            return finish("布线器或版本不同，不能直接比较")
        if base["timeout"] or candidate["timeout"]:
            return finish("试布超时，不能用不完整路径选稿")
        if _pour_spec(base) != _pour_spec(candidate):
            return finish("铺铜设置不同，请按同一规则重试")
        nets = set(a["per_net"])
        if a["total_nets"] != b["total_nets"] or not b["total_nets"] or nets != set(b["per_net"]):
            return finish("多端网络缺失或集合变化，无法比较")
        if not watch <= nets:
            return finish("缺少重点网 " + "、".join(sorted(watch - nets)))
        critical = watch or nets
        diff = difference(base, candidate, critical)
        result["changes"] = diff["changes"]
        comparable = True
        if any(candidate.get("corners", {}).get(k) for k in ("remaining", "other")):
            return finish("仍有残余直角或其他角度，待复核")
        if candidate["stalled"] or candidate.get("engine_open"):
            return finish("候选试布停滞或引擎仍有漏接，需复核")
        if (
            b["unconnected"]
            or b["connected_nets"] != b["total_nets"]
            or any(not n["connected"] for n in b["per_net"].values())
        ):
            return finish("候选尚有未连通网络，不能按线长选稿")
        if b["violations"] or b.get("fill_check", {}).get("floating"):
            return finish("候选仍有几何冲突或浮铜，请先处理")

        concerns, new = _layout_concerns(base, candidate, regressions)
        if diff["watch_regressions"]:
            concerns.append("重点网退化 " + "、".join(r["net"] for r in diff["watch_regressions"]))
        concerns.extend(_gap_risks(base, candidate, critical, result["changes"]))
        if concerns:
            return finish("，".join(concerns) + "，待复核")
        note = "。原有布局问题待核 " + "、".join(list(new)[:2]) if new else ""
        if dc > 0:
            return finish(f"候选补通 {dc} 个网络，已全通且未见试布冲突" + note, True)
        if a["violations"]:
            return finish(f"候选已全通并消除 {a['violations']} 处试布冲突" + note, True)
        if base["stalled"] or base.get("engine_open"):
            return finish("原稿停滞或引擎仍报漏接，缺少可靠代价对照")
        if (dl < 0 < dv) or (dv < 0 < dl):
            return finish("线长和过孔数有取舍，请结合用途判断" + note)
        if dl <= 0 and dv <= 0 and (dl < 0 or dv < 0):
            return finish("两案全通，候选缩短走线或减少过孔且另一项未增加" + note, True)
        return finish("线长和过孔数未改善，保留原稿" + note)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        return finish(f"试布证据不足，待复核 {exc}")
