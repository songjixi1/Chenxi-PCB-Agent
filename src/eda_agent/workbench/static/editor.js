"use strict";
// 从第二版多模型在线编辑器迁入 draftEngine、SVG 视口和双向框选。
// 保留顶视图 Y 向上坐标。封装、焊盘和导线只取自图板实读基线。
function draftEngine({ $, esc, select, commit, toast, blocked, onSurfaceChange }) {
  const svg = $("canvas");
  const center = (b) => [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2];
  const norm = (a) => ((a % 360) + 360) % 360;
  const trig = (t) => {
    const r = norm(t) / 90;
    return Number.isInteger(r)
      ? [[1, 0, -1, 0][r], [0, 1, 0, -1][r]]
      : [Math.cos((t * Math.PI) / 180), Math.sin((t * Math.PI) / 180)];
  };
  const union = (boxes) => [0, 1, 2, 3].map((i) => (i < 2 ? Math.min : Math.max)(...boxes.map((v) => v[i])));
  const corners = ([x, y, r, t]) => [
    [x, y],
    [x, t],
    [r, t],
    [r, y],
  ];
  const bounds = (points) => union(points.map((p) => [...p, ...p]));
  const shifted = ([x, y], dx, dy) => [x + dx, y + dy];
  const rect = ([x, y, r, t], attr) => `<rect x="${x}" y="${-t}" width="${r - x}" height="${t - y}" ${attr}/>`;
  const wire = ([x, y], [a, b], attr) => `<line x1="${x}" y1="${-y}" x2="${a}" y2="${-b}" ${attr}/>`;
  const label = ([x, y], text, size, color, extra = "") => {
    // 随板移动文字锚点，在锚点处抵消镜像，位号、脚号和测量值始终正读。
    const upright = backView() ? ` transform="matrix(-1 0 0 1 ${2 * x} 0)"` : "";
    return `<text x="${x}" y="${-y}"${upright} text-anchor="middle" dominant-baseline="central" font-size="${size}" fill="${color}" ${extra}>${esc(text)}</text>`;
  };
  const poly = (points, attr) =>
    `<polygon points="${points.map(([x, y]) => x + "," + -y).join(" ")}" ${attr}/>`;
  const stroke = (color, width = 1.2) =>
    `stroke="${color}" stroke-width="${width}" vector-effect="non-scaling-stroke"`;
  const fmt = (x) => +x.toFixed(3);
  let view,
    trial,
    rails,
    territoryMap,
    powerOverlay,
    parts = [],
    pick = [],
    zones = [],
    region,
    markers = [],
    pins = [],
    archiveMark = null,
    measurement = null,
    ghost = [],
    three = false,
    mirrored = false;
  let focus = [0, 0],
    zoom = 1,
    baseWidth = 1,
    unit = 1,
    px = 1,
    drag,
    net = "",
    tool = "select";
  const layers = { labels: true, netLabels: true, pads: true, pins: false, nets: false, marks: true };
  // 相机只影响当前网页。焦点、选区、批注及提交的器件位姿始终用原板坐标。
  const backView = () => mirrored && view?.id === "pcb" && !three;
  const axisSum = () => view.bbox[0] + view.bbox[2];
  const projectX = (x) => (backView() ? axisSum() - x : x);
  const direction = () => (backView() ? -1 : 1);
  const reflection = () => (backView() ? ` transform="matrix(-1 0 0 1 ${axisSum()} 0)"` : "");
  function syncMirrorButton() {
    const button = $("mirrorBoard");
    button.hidden = view.id !== "pcb" || three;
    button.setAttribute("aria-pressed", String(backView()));
    $("mirrorBoardLabel").textContent = backView() ? "背视" : "正视";
  }
  const visible = (p) => view?.id !== "pcb" || !$("surface").value || $("surface").value === p.side;
  const movable = (p) => visible(p) && !p.fixed && !p.locked;
  function visibleIds(ids, rows = parts) {
    if (!ids.length || !$("surface").value) return ids;
    const shown = new Set(rows.filter(visible).map(p => p.id));
    return ids.filter(id => shown.has(id));
  }
  function followSide(side) {
    $("surface").value = side;
    mirrored = side === "Bottom";
    syncMirrorButton();
    $("coords").textContent = "";
  }
  function projection(p) {
    const base = p.base || p;
    const mirror = base.side !== p.side;
    const deg = (p.angle || 0) + (mirror ? 1 : -1) * (base.angle || 0);
    const [c, s] = trig(deg);
    const map = ([x, y]) => {
      const dx = x - base.x,
        dy = (y - base.y) * (mirror ? -1 : 1);
      return [p.x + c * dx - s * dy, p.y + s * dx + c * dy];
    };
    return { base, mirror, deg, map };
  }
  const padXY = (p, a) => projection(p).map([a.x, a.y]);
  function transform(p) {
    const { base, mirror, deg, map } = projection(p);
    const box = p.box || [base.x - unit, base.y - unit, base.x + unit, base.y + unit];
    const outline = corners(box).map(map);
    const lines = (p.symbol?.lines || []).map(([x, y, r, t]) => [map([x, y]), map([r, t])]);
    return {
      ...p,
      outline,
      body: bounds(outline),
      lines,
      pads: (p.pads || []).map((a) => ({
        ...a,
        point: map([a.x, a.y]),
        // 轮廓已经是基线板坐标，不再叠加焊盘固有角度。
        copper_ring: a.copper_ring?.length >= 3 ? a.copper_ring.map(map) : null,
        drill_shape: a.drill_shape?.length >= 3 ? a.drill_shape.map(map) : null,
        angle: deg + (mirror ? -1 : 1) * (a.angle || 0),
      })),
    };
  }
  function adjust({ turn = 0, side, dx = 0, dy = 0 } = {}) {
    // 方向键和旋转命令按屏幕方向解释。F 仍独立修改器件安装面。
    dx *= direction();
    turn *= direction();
    const chosen = parts.filter((p) => pick.includes(p.id) && movable(p));
    if (!chosen.length) return toast("请先选中未锁定的器件");
    const [c, s] = trig(turn),
      [cx, cy] = center(union(chosen.map((p) => p.body)));
    const shared = chosen.length > 1 && turn;
    commit(
      chosen.map((p) => {
        const target = side === "flip" ? (p.side === "Top" ? "Bottom" : "Top") : side;
        const change = { id: p.id };
        if (shared || dx || dy) {
          change.x = fmt(shared ? cx + c * (p.x - cx) - s * (p.y - cy) : p.x + dx);
          change.y = fmt(shared ? cy + s * (p.x - cx) + c * (p.y - cy) : p.y + dy);
        }
        if (target) change.side = target;
        if (turn || target)
          change.angle = norm((!target || target === p.side ? p.angle : 180 - p.angle) + turn);
        return change;
      }),
    );
  }
  // 延用第二版最近点生成树飞线，并缓存每轮距离，避免大量同名电源脚反复搜索。
  function rats(pads) {
    const byNet = new Map();
    for (const p of pads)
      if (p.net && (!net || p.net === net)) {
        if (!byNet.has(p.net)) byNet.set(p.net, []);
        byNet.get(p.net).push({ point: p.point, d: Infinity });
      }
    let out = "";
    for (const list of byNet.values()) {
      let a = list.pop();
      while (list.length) {
        let index = 0;
        for (const [i, b] of list.entries()) {
          const d = Math.hypot(a.point[0] - b.point[0], a.point[1] - b.point[1]);
          if (d < b.d) {
            b.d = d;
            b.from = a.point;
          }
          if (b.d < list[index].d) index = i;
        }
        a = list.splice(index, 1)[0];
        out += wire(
          a.from,
          a.point,
          stroke(net ? "#53f9eb" : "#53d4eb", net ? 1.8 : 0.8) + ` opacity="${net ? 0.95 : 0.48}"`,
        );
      }
    }
    return out;
  }
  function frame() {
    const ratio = svg.clientWidth / (svg.clientHeight || 1) || 1;
    const b = view.bbox;
    const boxes = [
      b,
      ...parts.map((p) => p.body),
      ...ghost.map((p) => p.body),
      ...zones.map((z) => z.rect),
    ].filter(Boolean);
    const box = union(boxes);
    // 顶部保留图名余量，底部给选区操作条留位置。
    const safeHeight = Math.max(0.68, 1 - (view.id === "pcb" ? 82 : 78) / Math.max(1, svg.clientHeight));
    baseWidth = Math.max((box[2] - box[0]) * 1.15, ((box[3] - box[1]) * ratio) / safeHeight, 1);
    const w = baseWidth / zoom,
      h = w / ratio;
    px = w / (svg.clientWidth || 1);
    svg.setAttribute("viewBox", [projectX(focus[0]) - w / 2, -focus[1] - h / 2 + (view.id==="pcb"?15:0) * px, w, h].join(" "));
    if($("reading").hidden) $("zoom").textContent = Math.round(zoom * 100) + "%";
    return box;
  }
  function fit() {
    if (!view) return;
    zoom = 1;
    focus = center(frame());
    draw();
  }
  function focusGroup(ids, box) {
    const boxes = parts.filter((p) => ids.includes(p.id)).map((p) => p.body);
    if (box) boxes.push(box);
    if (!boxes.length) return;
    const b = union(boxes);
    focus = center(b);
    const ratio = svg.clientWidth / (svg.clientHeight || 1);
    zoom = Math.max(0.5, Math.min(12, (0.68 * baseWidth) / Math.max(b[2] - b[0], (b[3] - b[1]) * ratio, 1)));
    draw();
  }
  let zoomTimer = 0;
  function scale(f, p = focus, wheeling = false) {
    const next = Math.min(60, Math.max(0.12, zoom * f));
    if (next === zoom) return;
    focus = p.map((v, i) => v + ((focus[i] - v) * zoom) / next);
    zoom = next;
    if (!wheeling) return draw();
    // 连续缩放时让浏览器直接缩放现有矢量图，停下后再重排等屏幕大小的位号和标记。
    frame();
    clearTimeout(zoomTimer);
    zoomTimer = setTimeout(draw, 140);
  }
  function pad(a, sch, active) {
    const [x, y] = a.point,
      w = a.w || unit * 0.65,
      h = a.h || w;
    const highlight = net && net === a.net;
    const hole = !!a.through;
    const fill = highlight
      ? "#4ffff2"
      : sch
        ? "#ffcc73"
        : hole
          ? "#ffbf4c"
          : a.side === "Bottom"
            ? "#72aaff"
            : "#fa8475";
    const shape = String(a.shape || "").toLowerCase();
    const radius =
      hole || /circle|oval|round|ellipse/.test(shape) ? Math.min(w, h) * 0.5 : Math.min(w, h) * 0.1;
    const attr = `fill="${fill}" ${stroke(highlight ? "#fff" : "#ffe0cf", highlight ? 1.6 : 0.5)}`;
    let s = sch
      ? `<circle cx="${x}" cy="${-y}" r="${2.1 * px}" fill="${fill}"/>`
      : a.copper_ring
        ? poly(a.copper_ring, `class="pad-copper" ${attr}`)
        : rect([x - w / 2, y - h / 2, x + w / 2, y + h / 2],
            `${attr} rx="${radius}" transform="rotate(${-a.angle} ${x} ${-y})"`);
    if (!sch) {
      if (a.drill_shape) s += poly(a.drill_shape, 'class="pad-slot" fill="#0b2035"');
      // 基线若已含铜形，仅画实读孔。与机械孔重合的钻孔由机械层统一绘制。
      else if (a.drill_r > 0 || (hole && !a.copper_ring))
        s += `<circle class="pad-drill" cx="${x}" cy="${-y}" r="${a.drill_r || Math.min(w, h) * 0.27}" fill="#0b2035"/>`;
    }
    if (layers.pins || highlight || (active && Math.min(w, h) > 12 * px))
      s += label(
        [x, y + (sch ? 7 * px : 0)],
        a.pin ?? "",
        px * 10,
        "#fff",
        `paint-order="stroke" stroke="#0b2037" stroke-width="${px * 2.5}"`,
      );
    return `<g><title>${esc([a.pin, a.net].filter(Boolean).join(" · "))}</title>${s}</g>`;
  }
  // 引脚端点和框线来自同一图页。器件只绘制外框，移动时基线导线不跟随。
  function sheetFrames() {
    let out = "";
    const placed = new Set();
    const all = view.labels || [];
    const measure = (text) => Array.from(text).reduce((sum,c) =>
      sum + (c.charCodeAt(0)>127 ? 1 : /[il1 .]/.test(c) ? .36 : .66), 0);
    for (const box of view.frames || []) {
      const [left,bottom,right,top] = box;
      out += rect(box, `fill="#122d49" fill-opacity=".18" ${stroke("#7499be", 1)}`);
      const inside = (x,y) => x>=left && x<=right && y>=bottom && y<=top;
      const labels = all.filter(t=>inside(t.x,t.y)).sort((a,b)=>b.y-a.y || a.x-b.x);
      if (!labels.length || labels[0].size<11 || top-labels[0].y>38) continue;
      // 图框位置不变。缩小时只在标题带内换行，给原生符号和导线保留空间。
      const limit = Math.max(bottom + 3*px,
        ...parts.filter(p=>inside(p.x,p.y)).map(p=>p.body[3]+16*px),
        ...(view.wires||[]).flatMap(w=>(w.points||[]).filter(([x,y])=>inside(x,y)).map(p=>p[1]+8*px)));
      const room = right-left-12*px;
      if (room<30*px) continue;
      if (labels[0].size / px >= 13 && labels.slice(1).every(t=>t.size/px>=10)) continue;
      let y = top-4*px;
      for (const [i,t] of labels.entries()) {
        if (placed.has(t) || (i && labels[i-1].y-t.y>25)) break;
        const size = (i ? 10 : 12)*px;
        const lines = [];
        let line = "";
        for (const token of String(t.text).match(/\d+\s+[a-zA-Z0-9_.-]+|[a-zA-Z0-9_.-]+|.\p{Pe}*[,。；，]?/gu) || []) {
          if (line && measure(line+token)*size>room) {
            lines.push(line.trim());
            line = "";
          }
          line += token;
        }
        if (line.trim()) lines.push(line.trim());
        const step = size*1.22;
        const count = Math.max(0,Math.floor((y-limit)/step));
        if (!count) break;
        out += '<g class="native-caption"><title>'+esc(t.text)+'</title>';
        for (let j=0;j<Math.min(count,lines.length);j++) {
          let text = lines[j];
          if (measure(text)*size>room || (j===count-1 && lines.length>count)) {
            while (text && measure(text+"…")*size>room) text=text.slice(0,-1);
            text+="…";
          }
          out += label([left+6*px,y-step/2],text,size,i?"#bed6eb":"#ffce75",
            `style="text-anchor:start" font-weight="${i ? 400 : 650}"`);
          y -= step;
        }
        placed.add(t);
        out += "</g>";
      }
    }
    for (const t of all) {
      const size = t.size || 10;
      if (placed.has(t) || size / px < 7.5) continue;
      out += label(
        [t.x, t.y],
        t.text,
        size,
        size >= 15 ? "#ffc868" : "#a9c0db",
        `style="text-anchor:start" font-weight="${size >= 15 ? 600 : 400}"`,
      );
    }
    return out;
  }
  function pinLead(p, a) {
    const [x, y] = a.point,
      [l, b, r, t] = p.body;
    const tx = Math.min(r, Math.max(x, l)),
      ty = Math.min(t, Math.max(y, b));
    let out = p.lines.length ? "" : wire([x, y], [tx, ty], stroke(a.connected ? "#79d7cb" : "#6a89a5", 1));
    if (tx !== x && y === ty && r - l > 80 * px && 10 / px >= 7) {
      const side = x < tx ? 1 : -1;
      const caption = [a.pin, a.name === a.pin ? "" : a.name].join(" ");
      const width = (r - l) * 0.38;
      const fs = Math.min(12 * px, 8, width / (Math.max(1, caption.length) * 0.58));
      if (fs > 6 * px)
        out += label(
          [tx + side * 3 * px, y],
          caption,
          fs,
          "#c1e5ff",
          `style="text-anchor:${side === 1 ? "start" : "end"}"`,
        );
    }
    return out;
  }
  // 归档走线与试布结果禁止混绘。覆铜只显示已有轮廓，负片层未核实时不填充。
  function archiveLines() {
    const c = view.copper, side = $("surface").value;
    if (!c || trial || !c.layers.length) return "";
    const inks = ["#7bd4a3", "#fbc56c", "#c392fc", "#56d1da"];
    const color = t => (net && t.net === net) ? "#fcf172" :
      t.layer === "Top" ? "#ff816b" : t.layer === "Bottom" ? "#7eb4ff" :
      inks[(c.layers.indexOf(t.layer)-1) % inks.length];
    const dim = t => net && net !== t.net;
    let result = '<g class="passive archive-lines" stroke-linecap="round" stroke-linejoin="round">';
    for (const t of c.fills) {
      if (side && side !== t.layer) continue;
      const alpha = dim(t) ? .025 : side ? .39 : .09;
      result += `<path fill-rule="evenodd" fill="${color(t)}" opacity="${alpha}" d="${esc(t.path)}"/>`;
    }
    for (const layer of (backView() ? c.layers : [...c.layers].reverse())) {
      if (side && side !== layer) continue;
      for (const t of c.tracks) {
        if (t.layer !== layer) continue;
        const alpha = dim(t) ? .14 : side || net ? .99 : layer.startsWith("Inner") ? .54 : .82;
        const d = t.points.map(([x,y]) => x + "," + -y).join(" ");
        result += `<polyline fill="none" points="${d}" stroke-width="${t.w}" stroke="${color(t)}" opacity="${alpha}"/>`;
      }
    }
    if (layers.pads) for (const a of c.pads) {
      if (a.issue || (!a.through && (!a.layer || side && a.layer !== side))) continue;
      result += pad({...a,side:a.layer,point:[a.x,a.y]},false,false);
    }
    const code = c.codes[c.layers.indexOf(side)];
    for (const via of c.vias) {
      const [x,y] = via.at;
      const d = via.excluded.includes(code) ? via.drill : via.d;
      const ink = net && via.net === net ? "#fcf172" : "#f7c05d";
      result += `<circle cx="${x}" cy="${-y}" r="${d/2}" fill="${ink}" opacity="${dim(via) ? .23 : .94}"/>` +
        `<circle cx="${x}" cy="${-y}" r="${via.drill/2}" fill="#112335"/>`;
    }
    return result + "</g>";
  }
  // 几何筛查位置只随视图变换，不改变实际图形和批注坐标。
  function paintArchiveMark(mark) {
    if (!Array.isArray(mark.at)) return "";
    const side=$("surface").value;
    if (side && ![mark.layer,mark.reference_layer,mark.to_layer,mark.reference_to_layer].includes(side)) return "";
    const [x,y]=mark.at;
    const dash=' stroke-dasharray="6 4"';
    const tag='font-weight="600" paint-order="stroke" stroke="#112236" stroke-width="'+3.5*px+'"';
    const ink="#ff649c", other="#4cfae3";
    let caption="", body="", lift=24*px;
    const segment=(a,b,color)=>wire(a,b,stroke("#122a45",6))+wire(a,b,stroke(color,3));
    if (mark.kind==="parallel" && mark.axis) {
      const delta=mark.axis.map(n=>n*mark.length_mm*unit/2);
      mark.pins.forEach(([a,b],i)=>{
        body+=segment([a-delta[0],b-delta[1]],[a+delta[0],b+delta[1]],i?other:ink);
      });
      body+=wire(...mark.pins,stroke("#fff",1.8)+dash);
      caption="并行 "+mark.length_mm+" mm · 边距 "+mark.gap_mm+" mm";
    } else if (mark.kind==="reference" && mark.segment) {
      body=segment(...mark.segment,ink);
      caption=mark.other+" 投影缺口 "+mark.length_mm+" mm";
    } else if (mark.kind==="via" && mark.radius_mm) {
      const r=mark.radius_mm*unit;
      body=`<circle cx="${x}" cy="${-y}" r="${r}" fill="${ink}" fill-opacity=".07" ${stroke(ink,2)}${dash}/>`;
      if (mark.nearest) {
        body+=wire(mark.at,mark.nearest,stroke(other,1.8)+dash);
        body+=`<circle cx="${mark.nearest[0]}" cy="${-mark.nearest[1]}" r="${9*px}" fill="none" ${stroke(other,2)}/>`;
      }
      lift+=r;
      caption=mark.radius_mm+" mm 内未见 "+mark.other+" 回流孔";
    } else return "";
    return '<g class="passive archive-mark">'+body+label([x,y+lift],caption,13*px,"#fff",tag)+"</g>";
  }
  // 试布结果统一使用毫米，板图单位是 mil。仅投影到当前视角，不创建图元。
  function trialLines() {
    if (!trial) return "";
    const at = ([x,y]) => [x * unit, y * unit];
    const visibleSide = $("surface").value;
    const longest = new Map();
    let result = '<g class="passive trial-lines" fill="none" stroke-linecap="round">';
    for (const f of trial.fills || []) {
      if (visibleSide && visibleSide !== f.layer) continue;
      const path = [f.outer, ...f.holes].map(ring => "M" + ring.map(([x,y]) =>
        fmt(Number(x) * unit) + "," + fmt(-Number(y) * unit)).join("L") + "Z").join("");
      const color = f.layer === "Bottom" ? "#62bfff" : "#72deb5";
      const alpha = net && net !== f.net ? .04 : visibleSide || net === f.net ? .35 : .17;
      result += `<path class="trial-fill" d="${path}" fill-rule="evenodd" fill="${color}" fill-opacity="${alpha}" stroke="${color}" stroke-width="${px*.65}" stroke-opacity=".5"/>`;
    }
    for (const side of (backView() ? ["Top", "Inner2", "Bottom"] : ["Bottom", "Inner2", "Top"])) {
      if (visibleSide && visibleSide !== side) continue;
      for (const t of trial.tracks) {
        if (t.layer !== side) continue;
        const color = t.net === net ? "#ffe585" : side === "Top" ? "#ff927c" :
          side === "Inner2" ? rails?.get(t.net) || "#ffbd5b" : "#6db6ff";
        if (visibleSide === "Inner2" && layers.netLabels) {
          const length = Math.hypot(t.a[0] - t.b[0], t.a[1] - t.b[1]);
          if (length > (longest.get(t.net)?.length || 0)) longest.set(t.net, {t, color, length});
        }
        result += wire(at(t.a), at(t.b),
          `stroke="${color}" stroke-width="${Number(t.w) * unit}" opacity="${net && net !== t.net ? .26 : .94}"`);
      }
    }
    for (const v of trial.vias) {
      const [x,y] = at(v.at);
      result += `<circle cx="${x}" cy="${-y}" r="${v.d * unit / 2}" fill="#f9cc68"/>
        <circle cx="${x}" cy="${-y}" r="${v.drill * unit / 2}" fill="#13283e"/>`;
    }
    // 电源层每路只在最长一段旁标一次，按正背视保持正读，拥挤时留给放大查看。
    const placed = [];
    for (const [name,{t,color}] of longest) {
      const [x,y] = at([(t.a[0]+t.b[0])/2,(t.a[1]+t.b[1])/2]);
      const half = px * (6 + Math.min(name.length,24) * 4);
      const dist = 11*px + t.w * unit / 2;
      const p = t.a[1] === t.b[1] ? [x,y+dist] : [x+dist+half,y];
      if (placed.some(([a,b,w]) => Math.abs(p[0]-a) < w+half && Math.abs(p[1]-b) < 18*px)) continue;
      placed.push([...p,half]);
      result += label(p, name.length > 24 ? name.slice(0,23)+"…" : name, px*13, color,
        `class="rail-name" font-weight="700" paint-order="stroke" stroke="#0d2d42" stroke-width="${px*4}"`);
    }
    return result + "</g>";
  }
  function padBounds(a) {
    if (a.copper_ring) return bounds(a.copper_ring);
    const [c, t] = trig(a.angle).map(Math.abs);
    const width = a.w || unit * .65, height = a.h || width;
    const hw = (c * width + t * height) / 2, hh = (t * width + c * height) / 2;
    const [cx, cy] = a.point;
    return [cx - hw, cy - hh, cx + hw, cy + hh];
  }
  function boardShapes(rows, placed) {
    let metal = "", restrictions = "", holes = "";
    const surface = $("surface").value;
    for (const item of boardObstacles(view, rows, padXY, surface)) {
      const {kind, at, r, polygon, reason, layers} = item;
      if (kind === "hole" && at && r > 0) {
        const [x, y] = at;
        holes += `<circle class="board-hole" cx="${x}" cy="${-y}" r="${r}"/>`;
        placed.push([x-r, y-r, x+r, y+r]);
      } else if (polygon?.length >= 3) {
        if (kind === "slot") {
          holes += poly(polygon, 'class="board-slot"');
          placed.push(bounds(polygon));
        } else if (kind === "copper" || kind === "no_pour") {
          const side = surface || layers?.[0];
          const color = net && net === item.net ? "#4ffff2" : side === "Bottom" ? "#72aaff" :
            side === "Top" ? "#ff927c" : rails?.get(item.net) || "#ffc15a";
          const attr = kind === "copper"
            ? `class="board-copper" fill="${color}" fill-opacity=".68" ${stroke(color, .9)}`
            : `class="board-no-pour" fill="#ffb657" fill-opacity=".05" ${stroke("#ffc477")} stroke-dasharray="5 3"`;
          const title = [reason, item.net, layers?.join(" / ")].filter(Boolean).join(" · ");
          const svg = `<g><title>${esc(title)}</title>${poly(polygon, attr)}</g>`;
          if (kind === "copper") metal += svg;
          else restrictions += svg;
        }
      }
    }
    return {
      metal: metal && `<g class="passive">${metal}</g>`,
      restrictions: restrictions && `<g class="passive">${restrictions}</g>`,
      holes: holes && `<g class="passive" fill="#081d30" stroke="#97bacb" stroke-width="${px}">${holes}</g>`,
    };
  }
  function paint(rows) {
    const sch = view.id !== "pcb";
    const placed = [], padBoxes = [];
    const shapes = sch ? null : boardShapes(rows, placed);
    const outline = view.outline?.length > 2 ? view.outline : corners(view.bbox);
    const fill = "url(#boardSurface)";
    const layer = "#42e0df";
    let s = sch ? "" : `<defs>
      <linearGradient id="boardSurface" x2="0.75" y2="1">
        <stop stop-color="#10505c"/><stop offset="1" stop-color="#0b3748"/>
      </linearGradient>
      <linearGradient id="packageSurface" x2="0.22" y2="1">
        <stop stop-color="#33455e"/><stop offset="1" stop-color="#1e2c42"/>
      </linearGradient>
    </defs>`;
    if (three) {
      const [x, y] = focus;
      s += `<g transform="translate(${x} ${-y}) skewX(-17) scale(.79 .65) translate(${-x} ${y})">`;
      s += poly(
        outline.map(([a, b]) => [a, b - 5 * px]),
        'fill="#0d5262"',
      );
    }
    if (!sch) s += poly(outline, `fill="${fill}" fill-opacity=".78" ${stroke(layer, 1.8)}`);
    if (!sch && !three && !drag && territoryMap) s += territoryMap(backView(), placed);
    if (shapes) s += shapes.metal;
    if (!sch && !three) s += trial ? trialLines() : archiveLines();
    if (sch) s += sheetFrames();
    for (const w of view.wires || []) {
      const points = w.points || w;
      if (!Array.isArray(points)) continue;
      for (let i = 1; i < points.length; i++)
        s += wire(
          points[i - 1],
          points[i],
          stroke(
            net && net === w.net ? "#ffe068" : sch ? "#65d4c3" : "#dd7a68",
            net && net === w.net ? 2.7 : 1.25,
          ),
        );
    }
    for (const z of zones) {
      const max = Math.floor((z.rect[2] - z.rect[0]) / (px * 12));
      const caption = z.text || "预留区";
      s += rect(z.rect, `fill="#f8cf5e" fill-opacity=".12" ${stroke("#ffc547")} stroke-dasharray="5 3"`);
      if (max > 1)
        s += label(
          center(z.rect),
          caption.length > max ? caption.slice(0, max - 1) + "…" : caption,
          12 * px,
          "#ffd15e",
        );
    }
    if (region)
      s += rect(region, `fill="#52cbff" fill-opacity=".13" ${stroke("#63cbff", 2)} stroke-dasharray="6 4"`);
    const inner = !sch && $("surface").value.startsWith("Inner");
    // 筛选单层时，补画被隐藏安装面的贯穿焊盘。可见器件仍在本体内只画一次。
    if (!sch && $("surface").value && layers.pads) {
      s += '<g class="passive inner-holes">';
      for (const part of rows) if (!visible(part))
        for (const a of part.pads) if (a.through) {
          s += pad(a, false, false);
          padBoxes.push(padBounds(a));
        }
      s += "</g>";
    }
    const shown = rows.filter(visible);
    // SVG 后绘制的器件先命中。两面投影重叠时，优先操作朝向观察者的一面。
    // 仅改变绘制顺序，不改变飞线计算、框选集合或原始器件顺序。
    const facing = backView() ? "Bottom" : "Top";
    const paintOrder = sch || $("surface").value
      ? shown
      : [...shown].sort((a, b) => Number(a.side === facing) - Number(b.side === facing));
    for (const p of ghost)
      if (visible(p)) {
        const after = shown.find((q) => q.id === p.id);
        s += poly(
          p.outline,
          `fill="#ca92ff" fill-opacity=".16" ${stroke("#cf9bff", 2)} stroke-dasharray="4 3"`,
        );
        if (after) s += wire(center(p.body), center(after.body), stroke("#cf9bff", 1.6));
      }
    const labels = [];
    // 焊盘可伸出器件包围框。位号、锁图标都要避开旋转后的焊盘。
    for (const p of paintOrder) {
      const selected = pick.includes(p.id);
      const risk = layers.marks && markers.includes(p.id);
      const color = selected
        ? "#ffc941"
        : risk
          ? "#ff972c"
          : sch
            ? "#94caff"
            : p.side === "Bottom"
              ? "#93aaff"
              : "#d4e4f6";
      const [x, y] = center(p.body);
      const w = p.body[2] - p.body[0],
        h = p.body[3] - p.body[1];
      const attr = stroke(color, selected || risk ? 2 : 1.05);
      s += `<g data-u="${esc(p.id)}"><title>${esc([p.ref, p.name, p.module].filter(Boolean).join(" · "))}</title>`;
      if (three) {
        const offset = -6 * px;
        for (let i = 0; i < 4; i++) {
          const a = p.outline[i],
            b = p.outline[(i + 1) % 4];
          s += poly([a, b, shifted(b, 0, offset), shifted(a, 0, offset)], 'fill="#516379"');
        }
      }
      const bodyColor = selected ? "#674420" : sch ? "#193f5a" : p.side === "Bottom" ? "#203561" : "url(#packageSurface)";
      if (sch && p.lines.length) {
        s += poly(p.outline, `fill="${bodyColor}" fill-opacity="${selected ? 0.75 : 0.25}"`);
        const path = p.lines.map(([[a, b], [c, d]]) => "M" + a + " " + -b + "L" + c + " " + -d).join("");
        s += `<path d="${path}" fill="none" ${stroke(selected ? "#ffcc6c" : "#b6d8ff", Math.min(3, 1.2 + 0.12 * zoom))}/>`;
      } else s += poly(p.outline, `fill="${bodyColor}" fill-opacity="${(trial || (view.copper && !three)) && !selected ? .42 : 1}" ${attr}`);
      if (layers.pads)
        for (const a of p.pads) {
          if (sch) s += pinLead(p, a);
          else padBoxes.push(padBounds(a));
          s += pad({ ...a, side: p.side }, sch, selected);
        }
      if (selected || risk) {
        const margin = px * 3.5;
        s += rect(
          [x - w / 2 - margin, y - h / 2 - margin, x + w / 2 + margin, y + h / 2 + margin],
          `fill="transparent" rx="${px * 4}" ${attr}`,
        );
      }
      s += "</g>";
      if (!layers.labels && !selected) continue;
      const value = String(p.ref);
      const font = px * (sch ? (selected ? 16 : Math.min(18, 12 + zoom * 1.6)) : selected ? 14 : Math.min(15, Math.max(11, svg.clientWidth / 110 + zoom * 2)));
      const textWidth = font * [...value].reduce((n, c) => n + (c.charCodeAt(0) > 127 ? 1 : .64), 0);
      const freeCenter = !p.pads.some(
        (a) =>
          Math.abs(a.point[0] - x) < textWidth * 0.5 + a.w * 0.5 &&
          Math.abs(a.point[1] - y) < font * 0.6 + a.h * 0.5,
      );
      const inside = (!sch || !p.lines.length) && w > textWidth + 4 * px && h > font * 1.7 && p.pads.length !== 2 && freeCenter;
      const cy = inside ? y : p.body[3] + font * 0.82;
      labels.push({ selected, x, y: cy, textWidth, font, color, value, p, inside, risk });
    }
    if (shapes) s += shapes.restrictions + shapes.holes;
    if (!three && (layers.nets || net) && !sch)
      s += `<g class="passive">${rats(shown.flatMap((p) => p.pads))}</g>`;
    // 位号太密时优先显示选区、风险及较大的器件，放大后自动展开细节。
    labels.sort(
      (a, b) =>
        Number(b.selected) - Number(a.selected) ||
        Number(b.risk) - Number(a.risk) ||
        Number(b.p.side === facing) - Number(a.p.side === facing) ||
        Number(b.inside) - Number(a.inside),
    );
    const widthLimit = svg.clientWidth * px / 2;
    for (const l of labels) {
      const { selected, x, y, textWidth: w, font: f, value, p, risk, inside } = l;
      const lock = p.fixed || p.locked;
      const indent = lock ? px * 5.5 : 0;
      const candidates = [
        [x - indent, y],
        [x - indent, p.body[1] - f * 0.86],
        [p.body[2] + w / 2 + f * 0.48, center(p.body)[1]],
        [p.body[0] - w / 2 - f * 0.48 - 2 * indent, center(p.body)[1]],
      ];
      if (!sch) {
        const offsets = Math.min(f * .85, (w + 2 * indent) * .3);
        for (const height of [p.body[3] + f * .86, p.body[1] - f * .86]) {
          candidates.push([x - indent - offsets, height], [x - indent + offsets, height]);
        }
      }
      const labelBox = ([a, b]) => [a - w / 2 - 3 * px, b - f * 0.62, a + w / 2 + 3 * px, b + f * 0.62];
      const hit = (b, c) => b[0] < c[2] && b[2] > c[0] && b[1] < c[3] && b[3] > c[1];
      const occupied = (point) => {
        const box = labelBox(point);
        if (lock) box[2] += 11 * px;
        return box;
      };
      const valid = (c) => {
        const box = occupied(c);
        if (!sch && !three && Math.abs(c[0] + indent - focus[0]) + (box[2] - box[0]) / 2 > widthLimit) return false;
        return !placed.some((b) => hit(b, box)) && !padBoxes.some((b) => hit(b, box));
      };
      const target = candidates.find((c) => {
        const box = occupied(c);
        return valid(c) && !shown.some((q) => p.id !== q.id && hit(q.body, box));
      });
      if (!target && !selected && !risk) continue;
      const [lx, ly] = target || candidates.find(valid) || candidates[0],
        box = labelBox([lx, ly]);
      placed.push(occupied([lx, ly]));
      const extra = `font-weight="600" paint-order="stroke" stroke="#102339" stroke-width="${2.9 * px}"`;
      if (selected && !inside) s += rect(box, `fill="#132438" rx="${3 * px}" ${stroke("#ffc941")}`);
      s += label([lx, ly], value, f, selected || risk ? "#ffd55b" : "#f0f7ff", extra);
      if (sch && (p.value || p.name)) {
        const param = String(p.value || p.name);
        const fs = Math.min(14, 11.5 + zoom) * px;
        const half = Math.max(2, [...param].reduce((w,c)=>w+(c.charCodeAt(0)>127?1:.6),0))*fs/2;
        const coords = [[x,p.body[1]-fs],[lx,ly+f*1.12],[x,p.body[3]+fs]];
        for (const [vx,vy] of coords){
          const b=[vx-half-2*px,vy-fs*.65,vx+half+2*px,vy+fs*.65];
          if (placed.some(c=>hit(c,b)) || shown.some(q=>hit(q.body,b)) ||
              (view.wires||[]).some(w=>hit(bounds(w.points||w),b))) continue;
          placed.push(b);
          s+=label([vx,vy],param,fs,"#9eeadb",extra);
          break;
        }
      }
      if (
        inside && lx === candidates[0][0] && ly === y &&
        p.name &&
        p.body[2] - p.body[0] > String(p.name).length * f * 0.61 &&
        p.body[3] - p.body[1] > f * 4
      )
        s += label([x, y - f * 1.32], p.name, f * 0.86, "#d1e1ef", extra);
      if (lock)
        s += `<g class="passive" transform="translate(${box[2] + 2 * px} ${-ly - 6 * px}) scale(${px})"><rect x="0" y="5" width="9" height="7" fill="#7decd3" rx="1"/><path d="M1.5 5V3a3 3 0 0 1 6 0v2" stroke="#7decd3" fill="none" stroke-width="1.5"/></g>`;
    }
    if(sch) s+=sheetLabels({view,rows:shown,px,net,esc,selected:pick,layers,occupied:placed});
    if (measurement && pins.length === 2) {
      const [a, b] = pins;
      const color = measurement.regressed ? "#ffb552" : "#53f6df";
      const tag = center(bounds(pins));
      tag[1] += 19 * px;
      const caption = Number.isFinite(measurement.after_mm)
        ? fmt(measurement.after_mm) + " mm"
        : measurement.net;
      s += `<g class="passive">${wire(a, b, stroke("#0e2038", 5))}${wire(a, b, stroke(color, 2) + ' stroke-dasharray="5 3"')}`;
      for (const [x, y] of pins)
        s += `<circle cx="${x}" cy="${-y}" r="${8 * px}" fill="#16325480" ${stroke(color, 2.5)}/>`;
      s +=
        label(
          tag,
          caption,
          13 * px,
          color,
          'font-weight="700" paint-order="stroke" stroke="#0e2038" stroke-width="' + 4 * px + '"',
        ) + "</g>";
    } else if (layers.marks)
      for (const [x, y] of pins)
        s += `<circle class="passive" cx="${x}" cy="${-y}" r="${8 * px}" fill="none" ${stroke("#ff6960", 2)}/>`;
    if (powerOverlay && !sch && !three && !drag && !inner) s += powerOverlay(trial?.gaps);
    if (powerOverlay && trial && inner && $("surface").value === "Inner2") s += powerOverlay(trial.gaps);
    if (archiveMark && !three && !trial && !sch && layers.marks) s+=paintArchiveMark(archiveMark);
    svg.innerHTML = backView() ? `<g${reflection()}>${s}</g>` : s + (three ? "</g>" : "");
  }
  let drawnSurface = "";
  function draw() {
    if (!view) return;
    clearTimeout(zoomTimer);
    zoomTimer = 0;
    if (drawnSurface !== $("surface").value) pick = visibleIds(pick);
    frame();
    paint(parts);
    if (drawnSurface !== $("surface").value) {
      drawnSurface = $("surface").value;
      onSurfaceChange?.();
    }
  }
  function pos(ev) {
    const p = new DOMPoint(ev.clientX, ev.clientY).matrixTransform(svg.getScreenCTM().inverse());
    return [projectX(p.x), -p.y];
  }
  function down(ev) {
    if (!view || drag) return;
    if (tool==="select" && ev.button===0 && ev.target.closest("[data-trace]")) return;
    const pan = ev.button !== 0 || tool === "pan" || three;
    if (!pan && blocked()) return;
    document.activeElement?.blur();
    const id = tool === "select" ? ev.target.closest("[data-u]")?.dataset.u : null;
    if (!pan && id && !parts.some(p => p.id === id && visible(p))) return;
    pick = visibleIds(pick);
    const multi = ev.shiftKey || ev.ctrlKey || ev.metaKey;
    if (!pan && id && multi) return select(pick.includes(id) ? pick.filter((u) => u !== id) : [...pick, id]);
    const ids = id && !pick.includes(id) ? [id] : pick;
    if (zoomTimer) draw();
    ev.preventDefault();
    svg.setPointerCapture(ev.pointerId);
    drag = {
      ptr: ev.pointerId,
      surface: $("surface").value,
      mode: pan ? "pan" : id ? "drag" : tool === "select" ? "box" : tool,
      start: pos(ev),
      base: multi ? pick : [],
      ids,
      focus,
      screen: [ev.clientX, ev.clientY],
      scale: svg.getScreenCTM().a,
      id,
    };
  }
  const snap = (v, free) => (free ? v : Math.round(v / step()) * step());
  const step = () => Number($("grid").value) || 1;
  function move(ev) {
    if (!view) return;
    const [x, y] = pos(ev);
    const coords = $("coords");
    coords.textContent = three ? "" : `${fmt(x)}, ${fmt(y)} ${view.unit}`;
    if (!drag || ev.pointerId !== drag.ptr) return;
    const {
      start: [a, b],
      mode,
      screen,
      scale: k,
    } = drag;
    if (Math.hypot(ev.clientX - screen[0], ev.clientY - screen[1]) < 3 && !drag.moved) return;
    drag.moved = true;
    if (mode === "pan") {
      focus = [
        drag.focus[0] - (direction() * (ev.clientX - screen[0])) / k,
        drag.focus[1] + (ev.clientY - screen[1]) / k,
      ];
      frame();
    } else if (mode === "drag") {
      const dx = snap(x - a, ev.altKey),
        dy = snap(y - b, ev.altKey);
      const selected = parts.find((p) => p.id === drag.id);
      if (!selected || !movable(selected)) return;
      if (drag.dx === dx && drag.dy === dy) return;
      drag.dx = dx;
      drag.dy = dy;
      drag.changes = [];
      paint(
        parts.map((p) => {
          if (!drag.ids.includes(p.id) || !movable(p)) return p;
          const change = { id: p.id, x: fmt(p.x + dx), y: fmt(p.y + dy) };
          if (dx || dy) drag.changes.push(change);
          return transform({ ...p, ...change, pads: view.components.find((q) => q.id === p.id).pads });
        }),
      );
    } else {
      $("marquee")?.remove();
      const attr = stroke("#60eac8", 1.5);
      if (mode === "measure") {
        const length = fmt(Math.hypot(x - a, y - b));
        const caption =
          length + " " + view.unit + (view.unit === "mil" ? " · " + fmt(length * 0.0254) + " mm" : "");
        svg.insertAdjacentHTML(
          "beforeend",
          `<g id="marquee"${reflection()}>${wire([a, b], [x, y], attr)}${label([(a + x) / 2, (b + y) / 2 + 14 * px], caption, 13 * px, "#ffef8d", `paint-order="stroke" stroke="#12283e" stroke-width="${4 * px}"`)}</g>`,
        );
        return;
      }
      // 使用屏幕拖动方向判定全包围与相交，不受原板 X 轴方向影响。
      drag.crossing = ev.clientX < screen[0];
      drag.box = [Math.min(x, a), Math.min(y, b), Math.max(x, a), Math.max(y, b)].map(fmt);
      svg.insertAdjacentHTML(
        "beforeend",
        rect(drag.box, `id="marquee"${reflection()} fill="#60eac8" fill-opacity=".12" ${attr}`),
      );
    }
  }
  function up(ev) {
    if (!drag || ev.pointerId !== drag.ptr) return;
    if (drag.surface !== $("surface").value) return cancel();
    // 最后一次移动可能被浏览器合并掉，松手位置才是用户实际落点。
    pendingMove = ev;
    flushMove();
    const { mode, box, base, id, ids, changes, crossing } = drag;
    drag = null;
    if (mode === "measure" || (mode === "pan" && !three)) return;
    draw();
    if (mode === "drag") {
      if (changes?.length) commit(changes, ids);
      else if (pick.length !== 1 || pick[0] !== id) select([id]);
    } else if (mode === "zone") {
      if (!box || box[2] <= box[0] || box[3] <= box[1]) return toast("请拖出一个矩形区域");
      setTool("select");
      select(
        parts
          .filter(
            (p) =>
              visible(p) &&
              p.body[0] <= box[2] &&
              p.body[2] >= box[0] &&
              p.body[1] <= box[3] &&
              p.body[3] >= box[1],
          )
          .map((p) => p.id),
        box,
        true,
      );
    } else if (mode === "box") {
      const chosen = parts.filter((p) => {
        if (!box || !visible(p)) return false;
        const b = p.body;
        return crossing
          ? b[0] <= box[2] && b[2] >= box[0] && b[1] <= box[3] && b[3] >= box[1]
          : b[0] >= box[0] && b[2] <= box[2] && b[1] >= box[1] && b[3] <= box[3];
      });
      select([...new Set([...base, ...chosen.map((p) => p.id)])]);
    }
  }
  function setTool(mode) {
    tool = mode;
    svg.setAttribute("class", mode);
    document
      .querySelectorAll("[data-tool]")
      .forEach((b) => b.classList.toggle("active", b.dataset.tool === mode));
    $("marquee")?.remove();
  }
  function cancel() {
    cancelAnimationFrame(moveFrame);
    pendingMove = null;
    moveFrame = 0;
    drag = null;
    setTool("select");
    draw();
  }
  // 多个指针事件合成一次绘制。抬手先消费最后一个位置，再提交实际网格坐标。
  let pendingMove = null, moveFrame = 0;
  function flushMove() {
    cancelAnimationFrame(moveFrame);
    moveFrame = 0;
    if (pendingMove) move(pendingMove);
    pendingMove = null;
  }
  svg.onpointerdown = down;
  svg.onpointermove = (ev) => {
    if (!drag) return move(ev);
    if (ev.pointerId !== drag.ptr) return;
    pendingMove = ev;
    if (!moveFrame) moveFrame = requestAnimationFrame(flushMove);
  };
  svg.onpointerup = up;
  svg.onpointercancel = cancel;
  svg.oncontextmenu = (ev) => ev.preventDefault();
  svg.onwheel = (ev) => {
    ev.preventDefault();
    if (view && !drag && ev.deltaY) scale(ev.deltaY < 0 ? 1.18 : 1 / 1.18, pos(ev), true);
  };
  $("fit").onclick = fit;
  $("minus").onclick = () => scale(0.8);
  $("plus").onclick = () => scale(1.25);
  $("mirrorBoard").onclick = () => {
    if (view?.id !== "pcb" || three || drag) return;
    mirrored = !mirrored;
    $("coords").textContent = "";
    syncMirrorButton();
    draw();
  };
  $("surface").onchange = () => {
    const ids = visibleIds(pick);
    if (ids.length !== pick.length && !blocked()) select(ids);
    if (drag) return cancel();
    draw();
  };
  for (const b of document.querySelectorAll("[data-tool]")) b.onclick = () => setTool(b.dataset.tool);
  new ResizeObserver(draw).observe(svg);
  setTool(tool);
  return {
    visible,
    visibleIds,
    followSide,
    get milPerPixel() { return px; },
    padXY,
    set(data) {
      const changed = view?.id !== data.view.id || three !== data.three;
      view = data.view;
      trial = data.trial;
      rails = data.rails;
      territoryMap = data.territoryMap;
      powerOverlay = data.powerOverlay;
      three = data.three;
      zones = data.zones;
      region = data.rect;
      unit = view.unit === "mil" ? 1 / 0.0254 : 1;
      markers = data.markers;
      pins = data.pins;
      archiveMark = data.archiveMark;
      measurement = data.measurement;
      ghost = data.ghost.map(transform);
      parts = view.components.map(transform);
      pick = changed ? data.ids : visibleIds(data.ids);
      if (changed) {
        syncMirrorButton();
        const choices =
          view.unit === "mil"
            ? [1, 5, 10, 25, 50, 100]
            : view.unit === "mm"
              ? [0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.54]
              : [1, 5, 10, 20, 50];
        $("grid").replaceChildren(...choices.map((v) => new Option(v + " " + view.unit, String(v))));
        $("grid").selectedIndex = 2;
        $("surface").value = "";
        $("layerLabel").hidden = view.id !== "pcb";
        $("tools").hidden = three;
        net = "";
        setTool("select");
        fit();
      } else draw();
    },
    get parts() {
      return parts;
    },
    get noteContext() {
      const pcb = view.id === "pcb", back = backView();
      const plane = pcb ? "PCB" : "原理图";
      return {
        perspective: pcb ? (back ? "back" : "front") : "schematic",
        mirrored: back,
        surface_filter: pcb ? $("surface").value || "All" : "All",
        coord_convention: `屏幕向右 = ${plane} ${back ? "-" : "+"}X，向上 = ${plane} +Y`,
      };
    },
    get viewport() {
      return { focus, zoom, net, surface: $("surface").value, mirrored };
    },
    restore(v) {
      ({ focus, zoom, net } = v);
      mirrored = Boolean(v.mirrored);
      syncMirrorButton();
      $("surface").value = v.surface;
      draw();
    },
    regionIds(box) {
      return parts
        .filter(
          (p) => visible(p) && p.body[0] <= box[2] && p.body[2] >= box[0] && p.body[1] <= box[3] && p.body[3] >= box[1],
        )
        .map((p) => p.id);
    },
    get dragging() {
      return !!drag;
    },
    get net() {
      return net;
    },
    setNet(n) {
      net = n;
      draw();
    },
    layers,
    draw,
    fit,
    adjust,
    focusGroup,
    cancel,
    step,
    scale,
    transform,
  };
}
