"""同一轮复试的局部诊断。只比较可核实的焊盘分组与两案共同连通的多端网。"""

from __future__ import annotations

from math import fsum, isfinite
from typing import Any

Row = dict[str, Any]


def _count(n: Any) -> int:
    if type(n) is not int or n < 0:
        raise ValueError("数量无效")
    return n


def _length(n: Any) -> float:
    if isinstance(n, bool) or not isinstance(n, (int, float)) or not isfinite(n) or n < 0:
        raise ValueError("长度无效")
    return float(n)


def _summarize(case: Row) -> tuple[Row, dict[str, int | None]]:
    report = case["report"]
    rows = report["per_net"]
    total, connected = _count(report["total_nets"]), _count(report["connected_nets"])
    counts: dict[str, int | None] = {}
    opened = set()
    for name, row in rows.items():
        _length(row["length_mm"])
        _count(row["vias"])
        if type(row["connected"]) is not bool:
            raise ValueError("连通状态未知")
        # 旧回执可能没有焊盘明细。只有逐网条数等于多端网总数时才可整体使用。
        pads = row.get("pad_count")
        groups = row.get("groups")
        size = None
        if groups is not None:
            if (
                not isinstance(groups, list)
                or not groups
                or not all(isinstance(g, list) and g for g in groups)
            ):
                raise ValueError("焊盘分组不完整")
            size = len(groups)
            if (size == 1) != row["connected"]:
                raise ValueError("焊盘分组与连通状态不符")
            terminals = [i for group in groups for i in group]
            if len(set(terminals)) != len(terminals) or (
                pads is not None and len(terminals) != pads
            ):
                raise ValueError("焊盘分组与端点数不符")
        if pads is not None:
            if not _count(pads):
                raise ValueError("网内没有端点")
            if pads == 1:
                continue
        if pads is None and len(rows) != total:
            raise ValueError("无法区分单端与多端网")
        if not row["connected"]:
            opened.add(name)
        counts[name] = 1 if row["connected"] else size
    if (
        not total
        or total != len(counts)
        or total - connected != len(opened)
        or opened != set(report["unconnected"])
    ):
        raise ValueError("连通汇总与逐网证据不一致")
    # 每个未通网若分为 k 组，至少还要桥接 k−1 次，不能把 k 当作断线条数。
    split = [counts[n] for n in opened]
    groups_total = None if None in split else sum(n for n in split if n is not None)
    summary = dict(
        connected=connected,
        total=total,
        vias=_count(report["vias"]),
        open_groups=groups_total,
        missing_links=None if groups_total is None else groups_total - len(opened),
        violations=_count(report["violations"]),
        stalled=case["stalled"],
        common_mm=None,
        common_vias=None,
    )
    return summary, counts


def _measure(base: Row, candidate: Row, watch: set[str], out: Row) -> None:
    a, b = base["report"]["per_net"], candidate["report"]["per_net"]
    before, old = _summarize(base)
    out["before"] = before
    after, new = _summarize(candidate)
    out["after"] = after
    if not out["comparable"]:
        return
    if any(
        base.get(k) != candidate.get(k) for k in ("source_sha256", "pcb", "conditions", "layers")
    ):
        raise ValueError("试布来源、层序或条件变化")
    if old.keys() != new.keys() or any(a[k].get("pad_count") != b[k].get("pad_count") for k in a):
        raise ValueError("多端网络或端点数变化")
    common = sorted(n for n in old if old[n] == new[n] == 1)
    out["common_nets"] = len(common)
    if common:
        x, y = (fsum(r[n]["length_mm"] for n in common) for r in (a, b))
        before.update(common_mm=round(x, 3), common_vias=sum(a[n]["vias"] for n in common))
        after.update(common_mm=round(y, 3), common_vias=sum(b[n]["vias"] for n in common))
        out.update(
            common_delta_mm=round(y - x, 3),
            common_delta_vias=after["common_vias"] - before["common_vias"],
        )
    out["restored"] = sorted(n for n in old if old[n] != 1 and new[n] == 1)
    out["lost"] = sorted(n for n in old if old[n] == 1 and new[n] != 1)
    projections = [
        {p["net"]: _length(p["outside_mm"]) for p in c.get("pour", {}).get("reference_gaps", [])}
        for c in (base, candidate)
    ]
    for n in sorted((watch or set(old)) & old.keys()):
        g, h = old[n], new[n]
        gains, losses = n in out["restored"], n in out["lost"]
        mm = via = outside = None
        if g == h == 1:
            mm = round(b[n]["length_mm"] - a[n]["length_mm"], 3)
            via = b[n]["vias"] - a[n]["vias"]
            if n in projections[0] and n in projections[1]:
                outside = round(projections[1][n] - projections[0][n], 3)
            gains = mm < -0.2 or via < 0 or (outside is not None and outside < -0.2)
            losses = mm > 0.2 or via > 0 or (outside is not None and outside > 0.2)
        elif g is not None and h is not None:
            gains, losses = h < g, h > g
        if gains:
            out["watch_gains"].append(n)
        if losses:
            out["watch_losses"].append(n)
        if g != h or mm or via or outside:
            out["watch_changes"].append(
                dict(net=n, before_groups=g, after_groups=h, mm=mm, vias=via, outside_mm=outside)
            )

    notes = out["notes"]
    if before["stalled"] or after["stalled"]:
        notes.append("引擎曾停滞，仅对照实际连通与已走线段")
    if base.get("engine_open") or candidate.get("engine_open"):
        notes.append("引擎仍报漏接，请核对独立连通复核")
    if after["connected"] == after["total"]:
        return
    notes.append("有未通网，线长差只统计两案共同连通的多端网")
    if after["violations"] or candidate["report"].get("fill_check", {}).get("floating"):
        notes.append("候选存在试布冲突或浮铜")
        return
    x0, x1 = before["missing_links"], after["missing_links"]
    if x0 is None or x1 is None:
        notes.append("未通网分组数不完整，无法比较剩余连接")
        return
    # 未通稿的“更好”只用于预览。先看连通是否净改善；同覆盖时才对比已通代价。
    dc = after["connected"] - before["connected"]
    if dc >= 0 and x1 <= x0 and (dc > 0 or x1 < x0):
        out["preview_only"] = True
    elif common and dc == 0 and x1 == x0 and not out["lost"]:
        same = all(
            sorted(map(sorted, a[n]["groups"])) == sorted(map(sorted, b[n]["groups"]))
            for n in old
            if old[n] != 1
        )
        dl, dv = out["common_delta_mm"], out["common_delta_vias"]
        out["preview_only"] = same and dl <= 0 and dv <= 0 and (dl < 0 or dv < 0)


def comparison_diagnostic(base: Row, candidate: Row, watch: set[str], *, comparable: bool) -> Row:
    """诊断不修改回执，也不影响原有选稿结果。缺失的量标为未知。"""
    result: Row = dict(
        comparable=comparable,
        preview_only=False,
        before=None,
        after=None,
        common_nets=None,
        common_delta_mm=None,
        common_delta_vias=None,
        restored=[],
        lost=[],
        watch_gains=[],
        watch_losses=[],
        watch_changes=[],
        notes=[],
    )
    try:
        _measure(base, candidate, watch, result)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        result.update(comparable=False, preview_only=False)
        result["notes"].append(f"诊断证据不足，待复核 {exc}")
    return result
