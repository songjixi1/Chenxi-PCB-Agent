"""从已核验的单稿提炼试布证据。传递可定位的少量坐标，不传整板铜形。"""

from __future__ import annotations

from collections import Counter, defaultdict
from math import dist
from typing import Any

from shapely import get_parts, line_merge, union_all  # type: ignore[import-untyped]
from shapely.geometry import LineString  # type: ignore[import-untyped]

from eda_agent.pcb_organizer.trial_pour import reference_segments

from .review import project_pin

Row = dict[str, Any]
_MM = 0.0254


def _point(pair: Any) -> list[float]:
    return [round(v, 3) for v in pair]


class _Locations:
    """按工作台与试布共同的封装源顺序核对焊盘，并把候选位姿投到毫米坐标。"""

    def __init__(self, case: Row, project: Row):
        parts: list[Row] = next((v["components"] for v in project["views"] if v["id"] == "pcb"), [])
        counts = Counter(p["ref"] for p in parts)
        self.parts = {p["ref"]: p for p in parts if counts[p["ref"]] == 1}
        self.pads: list[tuple[str, Row]] = [
            (p["ref"], pad) for p in parts for pad in p.get("pads", [])
        ]
        self.poses = case.get("poses", {})
        pins = [f"{r}.{p['pin']}" for r, p in self.pads]
        unique = Counter(pins)
        self.pins = {
            name: (ref, p["net"])
            for name, (ref, p) in zip(pins, self.pads, strict=True)
            if ref in self.parts and p["pin"] and unique[name] == 1
        }
        self.ids: dict[str, str] = {}

    def locate(self, ref: str) -> None:
        if ref in self.parts:
            self.ids[ref] = self.parts[ref]["id"]

    def pin(self, net: str, index: int, at: list[float], expected: str | None = None) -> str | None:
        if not 0 <= index < len(self.pads):
            return None
        ref, pad = self.pads[index]
        label = f"{ref}.{pad['pin']}"
        if self.pins.get(label) != (ref, net) or (expected and expected != label):
            return None
        base = self.parts[ref]["base"]
        pose = base
        if ref in self.poses:
            x, y, angle = self.poses[ref]
            pose = dict(base, x=x, y=y, angle=angle)
        xy = project_pin([pad["x"], pad["y"]], base, pose)
        if dist(at, [u * _MM for u in xy]) > 0.001:
            return None
        self.locate(ref)
        return label


def _groups(report: Row, loc: _Locations, result: Row) -> None:
    opened = {n: r for n, r in report["per_net"].items() if not r["connected"]}
    if all(len(r.get("groups", [])) >= 2 for r in opened.values()):
        result["open_groups"] = sum(len(r["groups"]) for r in opened.values())
        result["missing_links"] = result["open_groups"] - len(opened)
    splits = []
    for net in sorted(opened, key=lambda n: (-len(opened[n].get("groups", [])), n))[:6]:
        row = opened[net]
        by_group = {i: g for g, items in enumerate(row.get("groups", [])) for i in items}
        reps: list[Row] = []
        for p in sorted(
            row.get("isolated", []), key=lambda x: (x["group_size"], -x["distance_mm"])
        )[:3]:
            i, j = p["index"], p["nearest_index"]
            if i not in by_group or j not in by_group or by_group[i] == by_group[j]:
                continue
            entry: Row = dict(size=p["group_size"], at_mm=_point(p["at"]))
            if name := loc.pin(net, i, p["at"], p["pin"]):
                entry["pin"] = name
            if not reps:
                entry.update(
                    nearest_mm=_point(p["nearest_at"]), distance_mm=round(p["distance_mm"], 3)
                )
                if peer := loc.pin(net, j, p["nearest_at"]):
                    entry["nearest_pin"] = peer
            reps.append(entry)
        splits.append(
            dict(net=net, groups=len(row.get("groups", [])) or None, representatives=reps)
        )
    if splits:
        result["splits"] = splits
        result["notes"].append("分组代表按小组优先，最近异组距离为焊盘中心直距，不能替代试布长度")
        if len(opened) > len(splits):
            result["notes"].append(f"仅列未通分组较多的 {len(splits)} 网")


def _references(case: Row, paths: Row, result: Row) -> None:
    pour = case.get("pour", {})
    if not pour:
        return
    if "reference_gaps" not in pour:
        result["notes"].append("缺少已核验的参考面投影，不按零缺口处理")
        return
    top = sorted(
        (g for g in pour["reference_gaps"] if g["outside_mm"] > 0),
        key=lambda g: (-g["outside_mm"], g["net"]),
    )[:3]
    if not top:
        return
    segments = paths.get("gaps")
    if segments is None and "fills" in paths:
        segments = reference_segments(paths, dict(pour, reference_gaps=top))
    gaps = []
    for gap in top:
        net = gap["net"]
        row = {k: gap[k] for k in ("net", "outside_mm", "projection_mm")}
        # 未覆盖区会在切角、变宽处被拆成多个线段。同层无分叉的连续段合并后再取最长。
        by_layer: dict[str, list[Any]] = defaultdict(list)
        for segment in segments or []:
            if segment["net"] == net:
                by_layer[segment["layer"]].append(LineString(segment["points"]))
        pieces = [
            (piece, layer)
            for layer, lines in by_layer.items()
            for piece in get_parts(line_merge(union_all(lines)))
            if piece.length > 0
        ]
        if pieces and abs(sum(line.length for line, _ in pieces) - gap["outside_mm"]) <= 0.001:
            line, layer = max(pieces, key=lambda pair: pair[0].length)
            mid = line.interpolate(0.5, normalized=True)
            row.update(layer=layer, longest_mm=round(line.length, 3), at_mm=_point([mid.x, mid.y]))
        gaps.append(row)
    result["reference_gaps"] = gaps
    result["notes"].append("缺口按网汇总未覆盖的中心线投影，坐标为最长单段中点，不能证明真实回流")
    if "Inner1" in pour.get("areas_mm2", {}):
        result["notes"].append("L4 无相邻地参考，底层投影全部计入缺口")


def _critical(case: Row, project: Row, paths: Row, loc: _Locations) -> list[Row]:
    nets = case["report"]["per_net"]
    priorities = {w["net"]: w["priority"] for w in case.get("widths", []) if w["priority"] <= 3}
    if not priorities:
        for i, row in enumerate(case.get("sequence", [])[:3], 1):
            priorities.update(dict.fromkeys(row, i))
    rails = {
        d.get(k) for d in project.get("power", {}).get("domains", []) for k in ("net", "switch_net")
    }
    split = {t["net"] for t in paths["tracks"] if t.get("tap")}
    chosen = set(priorities) | rails | split

    def rank(n: str) -> tuple[Any, ...]:
        return (
            n not in split,
            n not in rails,
            priorities.get(n, 99),
            -nets[n]["vias"],
            -nets[n]["length_mm"],
            n,
        )

    ordered = sorted(
        (n for n in nets if n in chosen and nets[n].get("pad_count", 2) > 1), key=rank
    )[:8]
    grouped: dict[str, list[Row]] = defaultdict(list)
    for track in paths["tracks"]:
        grouped[track["net"]].append(track)
    result = []
    for n in ordered:
        per = nets[n]
        layers: dict[str, float] = defaultdict(float)
        widths = set()
        taps: dict[str, set[float]] = defaultdict(set)
        for t in grouped[n]:
            layers[t["layer"]] += dist(t["a"], t["b"])
            w = round(t["w"] / _MM, 3)
            if pin := t.get("tap"):
                if pin in loc.pins and loc.pins[pin][1] == n:
                    taps[pin].add(w)
                    loc.locate(loc.pins[pin][0])
            else:
                widths.add(w)
        item: Row = dict(
            net=n,
            connected=per["connected"],
            mm=round(per["length_mm"], 3),
            vias=per["vias"],
            layer_mm={k: round(v, 3) for k, v in layers.items()},
            width_mil=sorted(widths),
        )
        if taps:
            item["tap_mil"] = {pin: sorted(values) for pin, values in taps.items()}
        result.append(item)
    return result


def handoff(case: Row, project: Row, paths: Row) -> Row:
    """仅向当前板同源回执补充摘要。所有 at_mm 与试布坐标同向，工作台位姿仍使用 mil。"""
    if any(
        case.get(k) and project.get(p) and case[k] != project[p]
        for k, p in (("source_sha256", "baseline"), ("pcb", "pcb_id"))
    ):
        return {"notes": ["试布来源或主板与当前工程不一致，不能定位"]}
    loc = _Locations(case, project)
    result: Row = dict(notes=[])
    _groups(case["report"], loc, result)
    _references(case, paths, result)
    result["critical"] = _critical(case, project, paths, loc)
    if count := case.get("stitched"):
        # stitch_ground 通过复铺检查后依次追加贯穿孔。四层原有地孔不按缝合孔统计。
        added = paths["vias"][-count:]
        if (
            len(added) == count
            and all(v["net"] == "GND" for v in added)
            and case.get("layers") == ["Top", "Bottom"]
        ):
            result["stitches"] = dict(net="GND", sample_mm=[_point(v["at"]) for v in added[:4]])
    for ref in case.get("fixed_overhang", []):
        if ref in loc.parts:
            loc.locate(ref)
            part = loc.parts[ref]
            point = [part["base"]["x"], part["base"]["y"]]
            result.setdefault("overhang", []).append(
                dict(ref=ref, anchor_mm=_point([x * _MM for x in point]))
            )
    parallel = case.get("layout", {}).get("parallel_decoupling_check", {})
    for v in parallel.get("violations", [])[:4]:
        if v["a"] in loc.parts and v["b"] in loc.parts:
            loc.locate(v["a"])
            loc.locate(v["b"])
            result.setdefault("parallel", []).append(
                {k: v[k] for k in ("a", "b", "nets", "gap_mil", "kind") if k in v}
            )
    for h in case.get("hotspots", [])[:2]:
        refs = [r for r in h.get("near", []) if r in loc.parts][:3]
        for ref in refs:
            loc.locate(ref)
        result.setdefault("hotspots", []).append(
            dict(
                layer=h["layer"],
                at_mm=_point(h["mm"]),
                hits=h["hits"],
                nets=h["nets"][:3],
                near=refs,
            )
        )
    if result.get("hotspots"):
        result["notes"].append("争用次数仅表示寻路过程，邻近器件不一定是原因")
    if loc.ids:
        result["ids"] = loc.ids
    return result
