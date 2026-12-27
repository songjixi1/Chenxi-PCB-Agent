"""把单案试布复核结果整理成可回指 PCB 的线索。只使用同一份试布输入的实际位号。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

Row = dict[str, Any]


def diagnose(case: Row, pcb: Row) -> Row:
    """按独立连通、几何、争用、并联去耦和代价排序。发现线索本身不授权修改。"""
    report = case.get("report", {})
    per_net = report.get("per_net", {})
    components = pcb.get("components", [])
    counts = Counter(c.get("ref") for c in components)
    known = {ref for ref, count in counts.items() if ref and count == 1}
    members: dict[str, list[str]] = defaultdict(list)
    pins: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for part in components:
        ref = part.get("ref")
        if ref not in known:
            continue
        for pad in part.get("pads", []):
            net = pad.get("net", "")
            if net and ref not in members[net]:
                members[net].append(ref)
            # 位号本身可能带点，不用拆字符串的方式猜器件或引脚。
            if pad.get("pin") not in ("", None):
                pins[f"{ref}.{pad['pin']}"].append((ref, net))

    focus: list[Row] = []

    def add(net: str, refs: Iterable[str], reason: str) -> None:
        names = list(dict.fromkeys(r for r in refs if r in known))[:6]
        row = dict(net=net, refs=names, reason=reason)
        if len(focus) < 5 and names and row not in focus:
            focus.append(row)

    # isolated 每组只给一个代表焊盘。大组代表并非孤脚，优先列出小组。
    opened = dict.fromkeys(report.get("unconnected", []))
    for net, data in per_net.items():
        if data.get("connected") is False:
            opened[net] = None
    for net in opened:
        if net not in members:
            continue
        isolated = per_net.get(net, {}).get("isolated", [])
        ends = {}
        for end in sorted(isolated, key=lambda item: item.get("group_size", 0)):
            pin = end.get("pin")
            if len(pins.get(pin, [])) == 1 and pins[pin][0][1] == net:
                ends[pin] = pins[pin][0][0]
        detail = "，分组代表焊盘 " + "、".join(list(ends)[:6]) if ends else "，需核对同网端点"
        add(net, ends.values() if ends else members[net], "本次试布未连通" + detail)
        if len(focus) == 5:
            return dict(focus=focus, requested=False)

    # 仅 p序号:位号.脚号 能直接对应试布焊盘。t、v 等索引在无路径报告中不能反推位置。
    affected = set(report.get("violation_nets", []))
    located = set()
    for issue in report.get("issues", []):
        names = []
        for obj in issue.get("objects", []):
            match = re.fullmatch(r"p\d+:(.+?)(?:/(?:Top|Bottom|Inner1|Inner2)/\d+)?", obj)
            if match and len(pins.get(match[1], [])) == 1:
                names.append(match[1])
        if not names:
            continue
        contacts = [pins[k][0] for k in names]
        nets = [n for _, n in contacts if n]
        located.update(nets)
        affected.update(nets)
        reason = f"试布几何冲突，{issue.get('kind', '待定位')}涉及{'、'.join(names)}"
        if "actual_mm" in issue and "limit_mm" in issue:
            reason += f"，计算值 {issue['actual_mm']} mm，规则 {issue['limit_mm']} mm"
        add(next(iter(nets), ""), [r for r, _ in contacts], reason)
        if len(focus) == 5:
            return dict(focus=focus, requested=False)
    for net in sorted(affected - located):
        if net in members:
            add(net, members[net], "试布几何冲突涉及此网，列出同网器件，具体冲突位置待核")

    # 高争用位置至多取两处，给并联去耦留位置。热点计数是引擎轨迹，不是违规数。
    pairs = case.get("layout", {}).get("parallel_decoupling_check", {}).get("violations", [])
    hotspots = sorted(case.get("hotspots", []), key=lambda z: -z.get("hits", 0))
    limit = min(len(focus) + 2, 4 if pairs else 5)
    for zone in hotspots:
        if len(focus) >= limit:
            break
        nets = [n for n in zone.get("nets", []) if n in members]
        if not nets or zone.get("hits", 0) <= 0:
            continue
        layer = {"Top": "顶层", "Bottom": "底层"}.get(zone.get("layer"), "")
        xy = zone.get("mm")
        where = f"{layer}（{xy[0]}，{xy[1]}）mm " if xy else layer
        reason = f"{where}争用 {zone['hits']} 次，涉及{'、'.join(nets[:4])}。邻近器件仅供定位，非违规判定"
        add(nets[0], zone.get("near", []), reason)

    for pair in pairs:
        a, b = pair.get("a"), pair.get("b")
        nets = [n for n in pair.get("nets", []) if a in members.get(n, []) and b in members[n]]
        if a == b or len(set(nets)) < 2:
            continue
        # 轴向来自引脚连线方向，不是装配极性。直线示意交叉也不代表实际铜层短接。
        dot = pair.get("polarity_dot")
        axis = "两焊盘轴近似垂直，" if dot is not None and abs(dot) < 0.01 else ""
        reason = f"并联去耦 {a}、{b} 共接{'、'.join(nets)}，{axis}请复核同网引出和回流路径"
        add(nets[0], [a, b], reason)

    # 只有完成并连通的网络才按实际代价补充线索。短缺的支路会低估总长。
    if not case.get("timeout") and not case.get("stalled"):
        covered = {row["net"] for row in focus} | affected | set(opened)
        ranked = sorted(
            per_net, key=lambda n: (-per_net[n].get("vias", 0), -per_net[n].get("length_mm", 0), n)
        )
        for net in ranked:
            if len(focus) == 5:
                break
            data = per_net[net]
            if net in covered or net not in members or data.get("connected") is not True:
                continue
            vias, length = data.get("vias"), data.get("length_mm")
            if (not vias and not length) or data.get("pad_count", 2) < 2:
                continue
            costs = []
            if length is not None:
                costs.append(f"线长 {length:g} mm")
            if vias is not None:
                costs.append(f"{vias} 个过孔")
            add(net, members[net], f"试布{'、'.join(costs)}，可对比布局代价，非违规判定")
    return dict(focus=focus, requested=False)
