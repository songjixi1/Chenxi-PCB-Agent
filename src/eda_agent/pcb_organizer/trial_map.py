"""把独立试布结果绘成一份本机可直接打开的交互图，不修改工程。"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from html import escape
from typing import Any

Row = dict[str, Any]


def _n(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError("试布图坐标与尺寸必须是有限数")
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _net(value: Any) -> str:
    return str(value) if value is not None else ""


def _disconnected(details: Row) -> set[int]:
    """标记未并入主组的焊盘。最大组并列时不擅自指定哪组为主。"""
    pins: set[int] = set()
    for item in details.values():
        groups = sorted(item.get("groups", []), key=len, reverse=True)
        if len(groups) < 2 or item.get("connected"):
            continue
        if len(groups[0]) > len(groups[1]):
            groups = groups[1:]
        pins.update(i for group in groups for i in group)
    return pins


def _draw(case: Row, ids: dict[str, int], box: str) -> str:
    board, paths, report = case["board"], case["paths"], case["report"]
    details = report.get("per_net", {})
    pour = case.get("pour") or {}
    fills = paths.get("fills", [])
    pour_nets = {_net(fill["net"]) for fill in fills}
    if pour.get("net"):
        pour_nets.add(_net(pour["net"]))
    gaps = set(map(str, report["unconnected"]))
    gaps.update(k for k, v in details.items() if v.get("connected") is False)
    conflicts = set(map(str, report.get("violation_nets") or []))
    conflicts.update(k for k, v in details.items() if v.get("violations"))

    def attr(name: str) -> str:
        issue = "conflict" if name in conflicts else "open" if name in gaps else ""
        return f'data-n="{ids.get(name, 0)}" class="{issue}"'

    def xy(p: list[float]) -> str:
        return f"{_n(p[0])},{_n(-p[1])}"

    def polygon(rings: list[list[list[float]]]) -> str:
        return "".join("M" + " ".join(map(xy, ring)) + "Z" for ring in rings if ring)

    def circle(at: list[float], diameter: float, cls: str) -> str:
        return f'<circle class="{cls}" cx="{_n(at[0])}" cy="{_n(-at[1])}" r="{_n(diameter / 2)}"/>'

    def layer(key: str) -> str:
        return {"Top": "top", "Bottom": "bottom", "Inner1": "inner1", "Inner2": "inner2"}.get(
            key, "other"
        )

    def chips(label: str, values: set[str], cls: str, unknown: bool = False) -> str:
        if not values and not unknown:
            return ""
        buttons = "".join(
            f'<button data-pick="{ids[name]}">{escape(name)}</button>'
            for name in sorted(values)
            if name
        )
        return f'<div class="row {cls}">{label} {buttons or "未提供网名"}</div>'

    metrics = {
        ids[k]: f"{'已连通' if v.get('connected') else '未连通'} · "
        f"{float(v['length_mm']):.2f} mm · {int(v['vias'])} 孔"
        + (" · 冲突" if k in conflicts else "")
        for k, v in details.items()
        if k
    }
    name = escape(str(case["name"]))
    violations = int(report["violations"])
    info = escape(json.dumps(metrics, ensure_ascii=False, separators=(",", ":")))
    contour = polygon(board["outline"]) + polygon(board.get("outline_holes", []))
    observations = []
    if case.get("timeout") or case.get("stalled"):
        observations.append("超时或停滞，不能选优")
    for missing, pins in case.get("engine_open", [])[:3]:
        observations.append(
            "引擎未布出 "
            + escape(missing)
            + " "
            + escape("、".join(pins))
            + "，连通数按铜面几何核算"
        )
    if gaps:
        observations.append("未连通，线长仅计已出段")
    observations.extend(escape(str(note)) for note in board.get("trial_notes", []))
    if pour:
        areas = pour["areas_mm2"]
        observations.extend(
            [
                f"L2 GND 试铺 {float(areas['Inner1']):.2f} mm² · L3 分网电源走线"
                if "Inner1" in areas
                else f"{escape(str(pour['net']))} 铺铜 · 顶层 {float(areas['Top']):.2f} mm² · 底层 {float(areas['Bottom']):.2f} mm²",
                f"最小铜宽设定 {_n(pour['min_width_mil'])} mil · 该网过孔 {int(pour['vias'])} · 已移除浮铜 {int(pour['removed_islands'])}",
            ]
        )
    for pair, distance in case.get("pad_mm", {}).items():
        observations.append(f"{escape(str(pair))} 中心距 {float(distance):.3f} mm")
    if case.get("layout"):
        layout = case["layout"]
        observations.append(
            f"丝印 {int(layout['silkscreen_defects'])} 项 · 并联去耦 {int(layout['parallel_decoupling_check']['violation_count'])} 项待核"
        )
    svg = [
        f'<article><h2>{name}</h2><div class="stats">',
        f"<b>{int(report['connected_nets'])} / {int(report['total_nets'])}</b> 网连通　"
        f"{float(report['length_mm']):.2f} mm　{int(report['vias'])} 孔　"
        f'<strong class="{"conflict" if violations else ""}">{violations} 项冲突</strong></div>',
        f'<svg viewBox="{box}" aria-label="{name} 试布图"><g class="camera">',
        f'<path class="board" fill-rule="evenodd" d="{contour}"/>',
    ]
    # 铜层始终画在焊盘和走线后面。各岛分开绘制，环内开窗保留为空白。
    for fill in fills:
        net = _net(fill["net"])
        side = layer(fill["layer"])
        label = {"top": "顶层", "bottom": "底层", "inner1": "内层 1", "inner2": "内层 2"}[side]
        path = polygon([fill["outer"], *fill.get("holes", [])])
        svg.append(
            f"<g {attr(net)}><title>{escape(net)} · {label}铺铜</title>"
            f'<path class="pour {side}" fill-rule="evenodd" d="{path}"/></g>'
        )
    for zone in board.get("keepouts", []):
        if not zone.get("reason"):
            continue
        kind = "preserved" if zone["tracks"] else "no-pour"
        net = escape(str(zone.get("source_net", "")))
        for key in zone["layers"]:
            label = escape(f"{key} · {zone['reason']}") + (" · " + net if net else "")
            svg.append(
                f'<path class="{kind} {layer(key)}" d="{polygon(zone["polys"])}">'
                f"<title>{label}</title></path>"
            )
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for track in paths["tracks"]:
        key = (layer(track["layer"]), _net(track["net"]), _n(track["w"]))
        groups[key].append(f"M{xy(track['a'])}L{xy(track['b'])}")
    for (side, net, width), segments in sorted(groups.items()):
        svg.append(
            f"<g {attr(net)}><title>{escape(net)} · 线宽 {width} mm</title>"
            f'<path class="trace {side}" stroke-width="{width}" d="{"".join(segments)}"/></g>'
        )
    for via in paths["vias"]:
        net = _net(via["net"])
        stitch = net in pour_nets
        label = "铺铜网过孔" if stitch else "过孔"
        svg.append(
            f"<g {attr(net)}><title>{escape(net)} · {label} · 孔径 {_n(via['drill'])} mm</title>"
            + circle(via["at"], via["d"], "via")
            + circle(via["at"], via["drill"], "hole")
            + (circle(via["at"], via["d"] + 0.35, "stitch") if stitch else "")
            + "</g>"
        )
    disconnected = _disconnected(details)
    markers = []
    links: list[str] = []
    drill_positions = set()
    for index, pad in enumerate(board["pads"]):
        net, at = _net(pad["net"]), pad["at"]
        pin = escape(f"{pad['ref']}.{pad['num']}")
        # 通孔焊盘两面常共用同一轮廓。仅合并完全相同的投影，异形焊盘分层保留。
        shapes: dict[str, set[str]] = defaultdict(set)
        for key, rings in pad["shapes"].items():
            if d := polygon(rings):
                shapes[d].add(layer(key))
        for d, sides in shapes.items():
            side = "both" if len(sides) > 1 else next(iter(sides))
            drill = ""
            if pad.get("drill_shape"):
                drill = f'<path class="hole slot" d="{polygon([pad["drill_shape"]])}"/>'
            elif pad.get("drill_r"):
                drill = circle(at, 2 * pad["drill_r"], "hole")
            if drill:
                drill_positions.add((pad["ref"], tuple(at), pad.get("drill_r")))
            svg.append(
                f'<g {attr(net)}><g class="{side}"><title>{pin} · {escape(net) or "无网络"}'
                + (" · 镀铜槽孔" if pad.get("drill_shape") else "")
                + "</title>"
                f'<path class="pad" fill-rule="evenodd" d="{d}"/>{drill}</g></g>'
            )
        if index in disconnected:
            side = "both" if len(pad["shapes"]) > 1 else layer(next(iter(pad["shapes"])))
            markers.append(f"<g {attr(net)}>" + circle(at, 1.9, f"pin-marker {side}") + "</g>")
            if len(links) < 8:
                links.append(
                    f'<button data-pick="{ids[net]}" data-pin="{xy(at)}" data-face="{side}">{pin}</button>'
                )
    for hole in board.get("holes", []):
        if (hole.get("ref"), tuple(hole["at"]), hole["r"]) not in drill_positions:
            svg.append(circle(hole["at"], 2 * hole["r"], "hole"))
    svg.extend(markers)
    targets = ""
    if links:
        skipped = f"另有 {len(markers) - len(links)} 个" if len(markers) > len(links) else ""
        targets = f'<div class="row open">定位断组焊盘 {"".join(links)} {skipped}</div>'
    svg.extend(
        [
            "</g></svg>",
            f'<output data-metrics="{info}">指向焊盘查看位号与脚号，点击高亮网络</output>',
            chips("未连通", gaps, "open", report["connected_nets"] < report["total_nets"]),
            targets,
            chips("冲突", conflicts, "conflict", bool(violations)),
            '<div class="stats">' + "<br>".join(observations) + "</div>",
            "</article>",
        ]
    )
    return "".join(svg)


def render_trials(cases: list[dict[str, Any]]) -> str:
    """同一毫米坐标系下绘制一至三案。仅投影输入几何，连通性及冲突采用独立报告。"""
    if not 1 <= len(cases) <= 3:
        raise ValueError("试布图需提供一至三案")
    names: set[str] = set()
    points = []
    for case in cases:
        board, paths, report = case["board"], case["paths"], case["report"]
        outline = [p for ring in board["outline"] for p in ring]
        if len(outline) < 3:
            raise ValueError("缺少板框")
        points.extend(outline)
        names.update(map(str, board["nets"]))
        names.update(map(str, report.get("per_net", {})))
        names.update(map(str, report["unconnected"]))
        names.update(map(str, report.get("violation_nets") or []))
        for items in (board["pads"], paths["tracks"], paths["vias"], paths.get("fills", [])):
            names.update(_net(item["net"]) for item in items)
    xs, ys = zip(*points, strict=True)
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    if min(w, h) <= 0:
        raise ValueError("板框尺寸无效")
    margin = max(w, h) * 0.045
    box = " ".join(
        _n(v) for v in (min(xs) - margin, -max(ys) - margin, w + 2 * margin, h + 2 * margin)
    )
    ids = {n: i for i, n in enumerate(sorted(names - {""}), 1)}
    options = "".join(f'<option value="{i}">{escape(net)}</option>' for net, i in ids.items())
    title = escape(str(cases[0].get("conditions", "")))
    head = (
        _HEAD.replace("</header>", f'</header><div class="stats">{title}</div>') if title else _HEAD
    )
    controls, end = _CONTROLS, _END
    if any(len(case.get("layers", [])) == 4 for case in cases):
        head = head.replace(
            '<button data-side="bottom">',
            '<button data-side="inner1">内层 1</button><button data-side="inner2">内层 2</button><button data-side="bottom">',
        )
    if any(case.get("pour") or case["paths"].get("fills") for case in cases):
        buttons = '<button id="pour-toggle" aria-pressed="true">显示铺铜</button>'
        focus = {_net((case.get("pour") or {}).get("net")) for case in cases} - {""}
        if len(focus) == 1:
            target = next(iter(focus))
            if target in ids:
                buttons += f'<button data-pick="{ids[target]}" aria-pressed="false">高亮 {escape(target)}</button>'
        controls = controls.replace("</select>", "</select>" + buttons)
        end = end.replace(
            "</footer>",
            "<br>半透明色为模拟铜面，青环为铺铜网过孔，白环标出断组焊盘。请切到单层检查铜面开窗。</footer>",
        )
    return head + options + controls + "".join(_draw(case, ids, box) for case in cases) + end


_HEAD = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'">
<title>试布对比 · 离线预览</title>
<style>
*{box-sizing:border-box}body{margin:0 auto;max-width:1760px;padding:3vw;color:#153649;background:#edf3f5;font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif}
header,nav,.row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
header{justify-content:space-between}h1,h2{margin:0;font-size:24px}header span{color:#904318;background:#fff4df;padding:4px 12px;border-radius:6px}
nav{margin:20px 0 14px}button,select{font:inherit;cursor:pointer;background:white;border:1px solid #c8d8de;border-radius:7px;color:inherit;padding:6px 12px}
button:hover,select:hover{border-color:#06877d}button[aria-pressed=true]{background:#115569;color:white}
select{max-width:44vw}i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px}
main{display:grid;grid-auto-columns:minmax(0,1fr);grid-auto-flow:column;gap:14px}
article{border:1px solid #dae5e9;background:white;border-radius:14px;padding:16px;min-width:0;box-shadow:0 5px 17px #103f5410}
h2,output,.stats{overflow-wrap:anywhere}
h2{font-size:18px}.stats{color:#536b7c;margin:6px 0 12px;font-size:13px;font-variant-numeric:tabular-nums}b{color:#087666}
svg{display:block;background:#0b1b28;width:100%;height:clamp(260px,44vh,640px);border-radius:8px;touch-action:none;cursor:grab;user-select:none}
article:only-child svg{height:62vh}svg:active{cursor:grabbing}
.board{fill:#122f3d;stroke:#7ea4b4;stroke-width:.14}.trace{fill:none;stroke-linecap:round;opacity:.93}
.top.trace{stroke:#fb836d}.bottom.trace{stroke:#58b7ff}.other.trace,.inner2.trace{stroke:#b499ff}
.inner1.trace{stroke:#50d6ac}.preserved{fill:#ff9f56;stroke:#ffe1af;stroke-width:.06}
.no-pour{fill:#edbd5c17;stroke:#edbd5c;stroke-width:.09;stroke-dasharray:.4 .25}
.pour{opacity:.28}.pour.top{fill:#e98f65}.pour.bottom{fill:#43b7fa}
.pour.inner1{fill:#50d6ac}.pour.inner2{fill:#ad93ff}
body[data-side=top] svg :is(.inner1,.inner2),body[data-side=bottom] svg :is(.inner1,.inner2),
body[data-side=inner1] svg :is(.bottom,.top,.inner2),body[data-side=inner2] svg :is(.bottom,.top,.inner1){display:none}
body:is([data-side=top],[data-side=bottom]) .pour{opacity:.56}body[data-copper=off] .pour{display:none}
.stitch,.pin-marker{fill:none;pointer-events:none;vector-effect:non-scaling-stroke}
.stitch{stroke:#25ffe3;stroke-width:1.55}.pin-marker{stroke:white;stroke-width:2}
.via{fill:#aff2ea}.pad{fill:#f4cc82;stroke:#684729;stroke-width:.04}.hole{fill:#08151f}
.open{color:#a45f05}.conflict{color:#ae2252}g.open{color:#ffe026}g.conflict{color:#ff4eaa}
:is(.open,.conflict) .trace{stroke:currentColor}:is(.open,.conflict) :is(.pad,.via){fill:currentColor}
body[data-side=top] svg :is(.bottom,.other),body[data-side=bottom] svg :is(.top,.other){display:none}
[data-n]{cursor:pointer}.dim{opacity:.12}[data-n]:hover .pad{stroke:white;stroke-width:.15}
output{display:block;margin-top:10px;color:#416375;font-size:13px}.row{margin-top:10px;gap:5px}.row button{padding:2px 7px;overflow-wrap:anywhere}
footer{margin-top:14px;color:#526b7a}#zoom{min-width:50px;text-align:center}
@media(max-width:980px){main{grid-auto-flow:row}article{padding:12px}body{padding:14px}}
</style>
<header><h1>离线试布对比</h1><span>仅作布局评估 · 未写铜 · 未写入工程</span></header>
<nav><button data-side="all" aria-pressed="true">全部层</button>
<button data-side="top"><i style="background:#fb836d"></i>顶层</button>
<button data-side="bottom"><i style="background:#58b7ff"></i>底层</button>
<select id="net" aria-label="高亮网络"><option value="0">全部网络</option>"""

_CONTROLS = """</select>
<button id="less" aria-label="缩小">−</button><span id="zoom">100%</span>
<button id="more" aria-label="放大">＋</button><button id="reset">查看全板</button></nav>
<main>"""

_END = """</main>
<footer>各图同尺度，底层沿用顶视坐标。滚轮缩放，拖动画布，同步查看局部。点击空白取消高亮。
金色为焊盘，亮黄为未连通网络，粉色为冲突网络。冲突按整网标色，具体位置须复核。</footer>
<script>
"use strict";
const all = s => document.querySelectorAll(s), net = document.querySelector("#net");
function detail(out) {
  const value = JSON.parse(out.dataset.metrics)[net.value];
  out.textContent = net.value === "0" ? "指向焊盘查看位号与脚号，点击高亮网络" :
    net.selectedOptions[0].textContent + " · " + (value || "此案无逐网数据");
}
function select(n) {
  net.value = n || "0";
  all("[data-n]").forEach(g=>g.classList.toggle("dim",net.value!=="0" && g.dataset.n!==net.value));
  all("output").forEach(detail);
  all("[data-pick]:not([data-pin])").forEach(b=>b.setAttribute("aria-pressed",b.dataset.pick===net.value));
}
net.onchange=()=>select(net.value);
const pourButton=document.querySelector("#pour-toggle");
if(pourButton)pourButton.onclick=()=>{
  const show=pourButton.getAttribute("aria-pressed")!=="true";
  document.body.dataset.copper=show?"on":"off";
  pourButton.setAttribute("aria-pressed",String(show));
  all("output").forEach(detail);
};
all("button[data-side]").forEach(b=>b.onclick=()=>{
  document.body.dataset.side=b.dataset.side;
  all("button[data-side]").forEach(o=>o.setAttribute("aria-pressed",b===o));
  all("output").forEach(detail);
});
const svg=document.querySelector("svg"), box=svg.viewBox.baseVal;
const center=[box.x+box.width/2,box.y+box.height/2];
let z=1,x=0,y=0,drag=null;
function paint(){
  all(".camera").forEach(g=>g.setAttribute("transform","translate("+x+" "+y+") scale("+z+")"));
  document.querySelector("#zoom").textContent=Math.round(z*100)+"%";
}
all("[data-pick]").forEach(b=>b.onclick=()=>{
  select(!b.dataset.pin && b.dataset.pick===net.value ? "0" : b.dataset.pick);
  if(!b.dataset.pin)return;
  if(b.dataset.face!=="both")document.querySelector("button[data-side="+b.dataset.face+"]").click();
  const [px,py]=b.dataset.pin.split(",").map(Number);
  z=Math.max(2,Math.min(32,Math.max(box.width,box.height)/10));
  x=center[0]-px*z;y=center[1]-py*z;
  paint();
});
function zoom(f,p=center){
  const k=Math.max(1,Math.min(64,z*f))/z;
  x=p[0]-(p[0]-x)*k;y=p[1]-(p[1]-y)*k;z*=k;
  if(z===1)x=y=0;
  paint();
}
document.querySelector("#reset").onclick=()=>zoom(1/z);
document.querySelector("#less").onclick=()=>zoom(1/1.5);
document.querySelector("#more").onclick=()=>zoom(1.5);
all("svg").forEach(s=>{
  const pos=e=>{
    const p=new DOMPoint(e.clientX,e.clientY).matrixTransform(s.getScreenCTM().inverse());
    return [p.x,p.y];
  };
  const out=s.nextElementSibling;
  s.onwheel=e=>{e.preventDefault();zoom(e.deltaY<0?1.2:1/1.2,pos(e))};
  s.onpointerdown=e=>{
    if(e.button!==0 || drag)return;
    drag={id:e.pointerId,p:pos(e),x,y,n:e.target.closest("[data-n]")?.dataset.n,moved:false};
    s.setPointerCapture(e.pointerId);
  };
  s.onpointermove=e=>{
    if(!drag){
      const title=e.target.closest("[data-n]")?.querySelector("title");
      if(title)out.textContent=title.textContent;else detail(out);
    } else if(drag.id===e.pointerId){
      const p=pos(e),dx=p[0]-drag.p[0],dy=p[1]-drag.p[1];
      if(!drag.moved && Math.hypot(dx,dy)*s.getScreenCTM().a<3)return;
      drag.moved=true;x=drag.x+dx;y=drag.y+dy;paint();
    }
  };
  s.onpointerleave=()=>detail(out);
  s.onpointerup=e=>{
    if(drag?.id!==e.pointerId)return;
    if(!drag.moved)select(drag.n===net.value?"0":drag.n);
    drag=null;
  };
  s.onlostpointercapture=s.onpointercancel=e=>{if(drag?.id===e.pointerId)drag=null};
});
</script></html>"""
