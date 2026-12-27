"use strict";

// 只在实读几何上叠加文字和结点。坐标计算沿用原图的 Y 向上约定，输出 SVG 时才翻转。
function sheetLabels({ view, rows, px, net, esc, selected = [], layers = {}, occupied }) {
  if (!view || view.id === "pcb" || !(px > 0 && Number.isFinite(px))) return "";
  const pick = new Set(selected);
  const nodes = new Map();
  const edges = [];
  const point = (p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]);
  const nameOf = (s) => (typeof s === "string" && s.trim() ? s : "");
  const node = ([x, y]) => {
    const key = x + "," + y;
    if (!nodes.has(key)) nodes.set(key, { x, y, edges: [], pins: [] });
    return nodes.get(key);
  };

  // 按屏幕尺寸分格，避免每放一条网标就遍历全部导线。超长对象单独保存。
  const cells = new Map(),
    large = [];
  const cell = (x) => Math.max(-1e7, Math.min(1e7, Math.floor(x / (64 * px))));
  function visit([l, b, r, t], fn) {
    const x1 = cell(l),
      x2 = cell(r),
      y1 = cell(b),
      y2 = cell(t);
    for (let i = x1; i <= x2; i++) for (let j = y1; j <= y2; j++) if (fn(i + ":" + j)) return true;
    return false;
  }
  function reserve(box, edge) {
    if (!box || box.length !== 4 || !box.every(Number.isFinite)) return;
    const item = { box, edge };
    if ((cell(box[2]) - cell(box[0]) + 1) * (cell(box[3]) - cell(box[1]) + 1) > 64) {
      large.push(item);
      return;
    }
    visit(box, (key) => {
      if (!cells.has(key)) cells.set(key, []);
      cells.get(key).push(item);
    });
  }
  const blocked = ([l, b, r, t]) => {
    const hit = ({ box: a }) => l < a[2] && r > a[0] && b < a[3] && t > a[1];
    return large.some(hit) || visit([l, b, r, t], (key) => cells.get(key)?.some(hit));
  };
  const area = (x, y, w, h) => [x - w, y - h, x + w, y + h];
  const span = (x, y, u, v) => [
    Math.min(x, u) - px,
    Math.min(y, v) - px,
    Math.max(x, u) + px,
    Math.max(y, v) + px,
  ];
  const width = (name) => {
    let em = 0;
    for (const c of name) em += /[ilI.':]/.test(c) ? 0.36 : /[MW]|[^\x00-\x7f]/.test(c) ? 1.04 : 0.74;
    return em;
  };

  for (const box of occupied || []) reserve(box);
  for (const t of view.labels || []) {
    const size = t.size || 10;
    reserve([t.x, t.y - size * 0.65, t.x + size * width(String(t.text)), t.y + size * 0.65]);
  }
  for (const p of rows) {
    const [l, b, r, t] = p.body;
    reserve(p.body);
    if (!occupied && (layers.labels !== false || pick.has(p.id)))
      reserve(area((l + r) / 2, t + 11 * px, (width(String(p.ref)) * 7 + 3) * px, 10 * px));
    for (const a of p.pads || []) {
      if (!point(a.point)) continue;
      const n = node(a.point);
      const [x, y] = a.point;
      const u = Math.max(l, Math.min(r, x)),
        v = Math.max(b, Math.min(t, y));
      const active = pick.has(p.id);
      n.pins.push({ name: nameOf(a.net), connected: a.connected, dx: x - u, dy: y - v, active });
      if (layers.pads === false) continue;
      reserve(span(x, y, u, v));
      reserve(area(x, y, px * 2.5, px * 2.5));
      if (layers.pins || (net && net === a.net) || (active && Math.min(a.w, a.h) > 12 * px))
        reserve(area(x, y + 7 * px, px * (width(String(a.pin || "")) * 5 + 1), 6 * px));
    }
  }
  for (const wire of view.wires || []) {
    const points = wire?.points || wire;
    if (!Array.isArray(points)) continue;
    for (let i = 1; i < points.length; i++) {
      if (!point(points[i - 1]) || !point(points[i])) continue;
      const a = node(points[i - 1]),
        b = node(points[i]);
      if (a === b) continue;
      const edge = { a, b, name: nameOf(wire.net), length: Math.hypot(a.x - b.x, a.y - b.y) };
      a.edges.push(edge);
      b.edges.push(edge);
      edges.push(edge);
      reserve(span(a.x, a.y, b.x, b.y), edge);
    }
  }

  // 同名采用稳定的颜色，颜色不表示电源或功能。当前追踪网与主画布高亮色一致。
  const colors = ["#82e7f4", "#c7b1ff", "#7ef1bf", "#ffbf93", "#99c9ff", "#fcaed4", "#c7e686"];
  function color(name) {
    if (name === net) return "#ffe068";
    let hash = 0;
    for (const c of name) hash = (hash * 31 + c.codePointAt(0)) >>> 0;
    return colors[hash % colors.length];
  }
  const markers = [],
    options = [],
    columns = new Map();
  const enabled = (name, active) => layers.netLabels !== false || active || name === net;
  const offer = (name, kind, x, y, dx, dy, active, group) => {
    if (!enabled(name, active)) return;
    const priority = (name === net ? 8 : 0) + (active ? 4 : 0) + (kind === "end" ? 2 : kind === "pin" ? 1 : 0);
    const option = { name, kind, x, y, dx, dy, priority, group, pitch: Infinity };
    options.push(option);
    if (kind === "end" && dy === 0) {
      if (!columns.has(x)) columns.set(x, []);
      columns.get(x).push(option);
    }
  };

  // 一段连续的已命名导线只有在没有放下端点标注时，才尝试沿线标注。
  for (const start of edges) {
    if (!start.name || start.group) continue;
    const group = { active: false, labeled: false };
    const stack = [start];
    start.group = group;
    while (stack.length) {
      const e = stack.pop();
      for (const n of [e.a, e.b]) {
        if (n.pins.some((p) => p.active && (!p.name || p.name === e.name))) group.active = true;
        for (const next of n.edges) {
          if (next.group || next.name !== start.name) continue;
          next.group = group;
          stack.push(next);
        }
      }
    }
  }

  for (const n of nodes.values()) {
    const { x, y, pins, edges: incident } = n;
    const edge = incident.find((e) => e.name);
    if (!edge) {
      // 无名导线不继承相邻脚、同坐标图元或另一端的网络。只在引脚本身显示已知网名。
      const p = pins[0];
      if (layers.pads !== false && p?.name && pins.every((a) => a.name === p.name && a.connected !== false))
        offer(
          p.name,
          "pin",
          x,
          y,
          p.dx,
          p.dy,
          pins.some((a) => a.active),
        );
      continue;
    }
    if (pins.length || !enabled(edge.name, edge.group.active)) continue;
    // 仅在已有顶点处检查同网的 T 形分支，不把两根交叉线的交点当作结点。
    const directions = new Set();
    let conflict = false;
    function inspect({ edge: e }) {
      if (!e) return;
      const { a, b } = e;
      if ((x - a.x) * (x - b.x) > 0 || (y - a.y) * (y - b.y) > 0) return;
      if ((x - a.x) * (b.y - a.y) !== (y - a.y) * (b.x - a.x)) return;
      if (!e.name || e.name !== edge.name) conflict = true;
      for (const p of [a, b]) if (p !== n) directions.add(Math.atan2(p.y - y, p.x - x));
    }
    large.forEach(inspect);
    cells.get(cell(x) + ":" + cell(y))?.forEach(inspect);
    if (conflict || !directions.size || directions.size === 2) continue;
    const end = directions.size === 1;
    if (end) {
      const other = edge.a === n ? edge.b : edge.a;
      offer(edge.name, "end", x, y, x - other.x, y - other.y, edge.group.active, edge.group);
    }
    const paint = color(edge.name);
    const style = end ? `fill="#132f47" stroke="${paint}" stroke-width="${1.3 * px}"` : `fill="${paint}"`;
    markers.push(`<circle cx="${x}" cy="${-y}" r="${px * (end ? 2.1 : 2.8)}" ${style}/>`);
    reserve(area(x, y, px * 3, px * 3));
  }

  for (const { a, b, name, length, group } of edges) {
    if (!name || length < 12 * px) continue;
    offer(name, "span", (a.x + b.x) / 2, (a.y + b.y) / 2, b.x - a.x, b.y - a.y, group.active, group);
  }
  // 同列排针依据实际行距统一收紧字号，避免先放的大字挤掉下一行。
  for (const column of columns.values()) {
    column.sort((a, b) => a.y - b.y);
    for (let i = 1; i < column.length; i++) {
      const a = column[i - 1],
        b = column[i];
      const pitch = (b.y - a.y) / px;
      a.pitch = Math.min(a.pitch, pitch);
      b.pitch = Math.min(b.pitch, pitch);
    }
  }
  options.sort((a, b) => b.priority - a.priority || Math.hypot(b.dx, b.dy) - Math.hypot(a.dx, a.dy));
  const labels = [];
  for (const { name, kind, x, y, dx, dy, group, pitch } of options) {
    if (kind === "span" && group.labeled) continue;
    const horizontal = Math.abs(dx) >= Math.abs(dy);
    const compact = /^[A-Z0-9_+.-]+$/.test(name);
    const normal = Math.max(10, Math.min(13, 12 / Math.sqrt(px)));
    const font = name === net ? 13 : Math.max(9, Math.min(normal, pitch * (compact ? 0.98 : 0.82)));
    const em = width(name);
    for (const fs of font > 9 ? [font, 9] : [font]) {
      const w = (em * fs * 0.5 + 1.5) * px,
        h = fs * (compact ? 0.5 : 0.61) * px;
      const ax = (Math.sign(dx) || 1) * (w + 3.5 * px),
        ay = (Math.sign(dy) || 1) * (h + 3.5 * px);
      // 密集排针优先在同一行向外排版，容不下时让出空间，放大后自然展开。
      const spots = horizontal
        ? [
            [0, h + 3 * px],
            [0, -h - 3 * px],
          ]
        : [
            [w + 3 * px, 0],
            [-w - 3 * px, 0],
          ];
      // 短引脚旁的长网名允许首端紧贴引脚，向器件外侧排字。锚点仍在原引脚旁。
      if (kind === "pin") {
        if (horizontal) spots.push([Math.sign(dx) * w, h + 3 * px], [Math.sign(dx) * w, -h - 3 * px]);
        else spots.push([w + 3 * px, Math.sign(dy) * h], [-w - 3 * px, Math.sign(dy) * h]);
      }
      if (kind !== "span") spots.unshift(horizontal ? [ax, 0] : [0, ay]);
      const pos = spots.find(([u, v]) => !blocked(area(x + u, y + v, w, h)));
      if (!pos) continue;
      const tx = x + pos[0],
        ty = y + pos[1],
        safe = esc(name);
      reserve(area(tx, ty, w, h));
      if (group) group.labeled = true;
      labels.push(
        `<text data-trace="${safe}" x="${tx}" y="${-ty}" font-size="${fs * px}" fill="${color(name)}" ` +
          `text-anchor="middle" dominant-baseline="central" font-weight="600" paint-order="stroke" ` +
          `stroke="#102339" stroke-width="${2.5 * px}" style="cursor:pointer;pointer-events:visiblePainted">${safe}</text>`,
      );
      break;
    }
  }
  const dots = markers.length ? `<g pointer-events="none">${markers.join("")}</g>` : "";
  return dots + labels.join("");
}
