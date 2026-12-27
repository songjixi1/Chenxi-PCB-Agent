"use strict";

// 占区和编辑器共用板级几何。安装孔跟随封装位姿，原铜、禁铺和板框开槽留在板上。
function boardObstacles(view, parts, padXY, surface) {
  const list = [];
  const byRef = new Map((parts || []).map(p => [p.ref, p]));
  for (const item of view.obstacles || []) {
    if (!item || (surface && item.layers?.length && !item.layers.includes(surface))) continue;
    const owner = item.ref && byRef.get(item.ref);
    if (owner && Array.isArray(item.at)) {
      const [x, y] = item.at;
      list.push({...item, at: padXY(owner, {x, y})});
    } else list.push(item);
  }
  for (const polygon of view.holes || view.outline_holes || [])
    list.push(Array.isArray(polygon) ? {kind:"slot", polygon} : polygon);
  return list;
}

// 电源域沙盘只表示已知供电脚在可达栅格上的影响范围，不替代铜形、连通或电流分析。
// 同一画布在平移、缩放和选域时复用占区。只把投影写到 SVG，不产生草稿或工程图元。
function createTerritories() {
  const name = "supply-" + (createTerritories.count = (createTerritories.count || 0) + 1);
  const escape = (s) =>
    String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  const num = (n) => +n.toFixed(4);
  const point = (p) => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite);
  const rect = (r) => Array.isArray(r) && r.length === 4 && r.every(Number.isFinite);
  const ring = (p) => Array.isArray(p) && p.length >= 3 && p.every(point);
  const corners = ([x, y, r, t]) => [
    [x, y],
    [r, y],
    [r, t],
    [x, t],
  ];
  const bounds = (ps) =>
    ps.reduce(
      ([a, b, c, d], [x, y]) => [Math.min(a, x), Math.min(b, y), Math.max(c, x), Math.max(d, y)],
      [Infinity, Infinity, -Infinity, -Infinity],
    );
  const contains = (ps, x, y) => {
    let inside = false;
    for (let i = 0, j = ps.length - 1; i < ps.length; j = i++) {
      const [a, b] = ps[i],
        [r, t] = ps[j];
      if (b > y !== t > y && x < a + ((r - a) * (y - b)) / (t - b)) inside = !inside;
    }
    return inside;
  };
  const toSVG = (points) => "M" + points.map(([x, y]) => num(x) + "," + num(-y)).join("L") + "Z";
  const steps = [
    [-1, 0, 10],
    [0, -1, 10],
    [1, 0, 10],
    [0, 1, 10],
    [-1, -1, 14],
    [-1, 1, 14],
    [1, -1, 14],
    [1, 1, 14],
  ];
  const defaults = ["#ffd364", "#42eaff", "#ff93de", "#80ef99", "#c9adff", "#ff9762", "#adf8eb"];
  // 角色只影响起点不到一格的先后，绝不由扇出、器件数量或网名序号决定功能。
  const priority = new Map([
    ["转换输出", 0],
    ["输出电感", 0],
    ["供电接口", 1],
    ["转换输入", 2],
    ["负载供电脚", 2],
    ["供电接口候选", 3],
    ["参考电压", 4],
    ["并联电容", 5],
    ["同网支路", 6],
  ]);

  function obstacles(view, zones, padXY, surface) {
    const list = [];
    for (const item of [...boardObstacles(view, view.components, padXY, surface), ...zones]) {
      if (!item || (item.view && item.view !== "pcb")) continue;
      const shape = Array.isArray(item) ? item : item.polygon || item.outer || item.rect;
      if (ring(shape)) list.push(shape);
      else if (rect(shape)) list.push(corners(shape));
      else if (point(item.at) && Number.isFinite(item.r) && item.r > 0) {
        list.push(
          Array.from({ length: 32 }, (_, i) => [
            item.at[0] + Math.cos((i * Math.PI) / 16) * item.r,
            item.at[1] + Math.sin((i * Math.PI) / 16) * item.r,
          ]),
        );
      }
    }
    return list;
  }

  function solve(view, domains, padXY, surface, walls) {
    const outline = ring(view.outline) ? view.outline : rect(view.bbox) ? corners(view.bbox) : null;
    if (!outline) return null;
    const [left, bottom, right, top] = bounds(outline);
    if (!(right > left && top > bottom)) return null;
    // 目标为长边约八十格，格距按毫米规整。画布缩放和正背视不改变计算结果。
    const mm = view.unit === "mil" ? 0.0254 : 1;
    const span = Math.max(right - left, top - bottom) * mm;
    const step = 10 ** Math.floor(Math.log10(span / 80));
    const pitch_mm = num((Math.max(1, Math.round((span / 80 / step) * 5)) * step) / 5);
    if (!pitch_mm || !Number.isFinite(pitch_mm)) return null;
    const pitch = pitch_mm / mm;
    const w = Math.ceil((right - left) / pitch),
      h = Math.ceil((top - bottom) / pitch);
    const n = w * h;
    const lx = left - (w * pitch - (right - left)) / 2,
      ly = bottom - (h * pitch - (top - bottom)) / 2;
    const col = (x) => Math.floor((x - lx) / pitch),
      row = (y) => Math.floor((y - ly) / pitch);
    const xs = (i) => lx + i * pitch,
      ys = (j) => ly + j * pitch;
    const valid = (i, j) => i >= 0 && i < w && j >= 0 && j < h;
    const allowed = new Uint8Array(n),
      occupied = new Uint8Array(n);
    let cells = 0,
      blocked = 0,
      contested = 0;
    // 按水平扫描线求交，复杂开槽轮廓只需访问每条边经过的行。
    function interior(p, fill) {
      const hits = Array.from({ length: h }, () => []);
      for (let m = 0; m < p.length; m++) {
        let [x, y] = p[m],
          [r, t] = p[(m + 1) % p.length];
        if (y === t) continue;
        if (t < y) {
          [x, r] = [r, x];
          [y, t] = [t, y];
        }
        for (let j = Math.max(0, row(y)); j < h && ys(j + 0.5) < t; j++) {
          const cy = ys(j + 0.5);
          if (cy >= y) hits[j].push(x + ((r - x) * (cy - y)) / (t - y));
        }
      }
      for (let j = 0; j < h; j++) {
        const xsAt = hits[j].sort((a, b) => a - b);
        for (let m = 0; m + 1 < xsAt.length; m += 2)
          for (let i = Math.max(0, col(xsAt[m])); i < w && xs(i + 0.5) < xsAt[m + 1]; i++)
            if (xs(i + 0.5) >= xsAt[m]) fill(j * w + i);
      }
    }
    interior(outline, (k) => {
      allowed[k] = 1;
    });

    // 除了区域内的格心，边线经过的格子也要封闭。窄槽不能因小于格距而消失。
    function mark(box, fn) {
      for (let j = Math.max(0, row(box[1])); j <= Math.min(h - 1, row(box[3])); j++)
        for (let i = Math.max(0, col(box[0])); i <= Math.min(w - 1, col(box[2])); i++) fn(i, j, j * w + i);
    }
    function block(k) {
      if (allowed[k]) {
        allowed[k] = 0;
        blocked++;
      }
    }
    for (const p of walls) {
      interior(p, block);
      for (let i = 0; i < p.length; i++) {
        const [x, y] = p[i],
          [r, t] = p[(i + 1) % p.length];
        const a = col(x),
          b = row(y),
          c = col(r),
          d = row(t);
        // 裁到板内的行带，再对穿过此行的所有列封格。不会沿板外长边生成无界循环。
        for (let j = Math.max(0, Math.min(b, d)); j <= Math.min(h - 1, Math.max(b, d)); j++) {
          const along = (v) => x + (r - x) * Math.max(0, Math.min(1, (v - y) / (t - y)));
          const u = t === y ? a : col(along(ys(j))),
            v = t === y ? c : col(along(ys(j + 1)));
          for (let k = Math.max(0, Math.min(u, v)); k <= Math.min(w - 1, Math.max(u, v)); k++)
            block(j * w + k);
        }
      }
    }

    const contacts = new Map();
    const supplyNames = new Set(domains.map((d) => d.net));
    for (const part of view.components || []) {
      const shown = !surface || surface === part.side;
      const bbox = part.fp_box || part.box;
      if (shown && rect(bbox)) {
        const points = corners(bbox).map(([x, y]) => padXY(part, { x, y }));
        if (points.every(point))
          mark(bounds(points), (_i, _j, k) => {
            occupied[k] = 1;
          });
      }
      for (const pad of part.pads || []) {
        if (!shown && !pad.through) continue;
        const xy = padXY(part, pad);
        if (!point(xy)) continue;
        const [x, y] = xy,
          i = col(x),
          j = row(y);
        if (!valid(i, j) || !allowed[j * w + i]) continue;
        const k = j * w + i;
        occupied[k] = 1;
        if (!pad.net || !supplyNames.has(pad.net) || !contains(outline, x, y)) continue;
        const pin = part.ref + "." + pad.pin;
        if (!contacts.has(pin)) contacts.set(pin, []);
        contacts.get(pin).push({ k, net: pad.net });
      }
    }
    const grounds = new Set(domains.map((d) => d.ground).filter(Boolean));
    const rows = domains
      .map((d, index) => ({ index, net: d.net, cells: 0, seeds: 0, contested: 0 }))
      .filter((a) => a.net && !grounds.has(a.net) && !/^(?:[ADP]?GND|VSS)$/i.test(a.net));
    const buckets = [];
    const enqueue = (cost, k, i) => {
      (buckets[cost] ||= []).push(k, i);
    };
    rows.forEach((r, i) => {
      const d = domains[r.index];
      const seen = new Set();
      // 只接受成员、引脚与焊盘网络三者一致的种子。开关脚不能替代电感输出端。
      for (const m of d.members || [])
        for (const pin of m.pins || []) {
          const key = String(pin).startsWith(m.ref + ".") ? String(pin) : m.ref + "." + pin;
          for (const hit of contacts.get(key) || []) {
            if (hit.net !== d.net || seen.has(hit)) continue;
            seen.add(hit);
            enqueue(priority.get(m.role) ?? 6, hit.k, i);
          }
        }
      r.seeds = seen.size;
    });
    // 每格仅扩展来自两个不同电源域的最小代价。后续沿同一路径扩展不会改变前两名。
    const owner = new Int32Array(n).fill(-1),
      dist = new Int32Array(n),
      rival = new Int32Array(n).fill(-1);
    const conflict = new Uint8Array(n);
    for (let d = 0; d < buckets.length; d++) {
      const q = buckets[d];
      if (!q) continue;
      for (let b = 0; b < q.length; b += 2) {
        const k = q[b],
          i = q[b + 1];
        if (owner[k] === i || rival[k] !== -1) continue;
        if (owner[k] === -1) {
          owner[k] = i;
          dist[k] = d;
          rows[i].cells++;
          cells++;
        } else {
          rival[k] = i;
          if (d - dist[k] <= 10) {
            conflict[k] = 1;
            contested++;
            rows[i].contested++;
            rows[owner[k]].contested++;
          }
        }
        const x = k % w,
          y = Math.floor(k / w);
        for (const [a, b, step] of steps) {
          const target = k + a + b * w;
          if (!valid(x + a, y + b) || !allowed[target] || owner[target] === i || rival[target] !== -1)
            continue;
          if (a && b && (!allowed[k + a] || !allowed[k + b * w])) continue;
          enqueue(d + step, target, i);
        }
      }
      buckets[d] = null;
    }
    return {
      outline,
      w,
      h,
      n,
      pitch,
      pitch_mm,
      lx,
      ly,
      xs,
      ys,
      owner,
      conflict,
      dist,
      occupied,
      allowed,
      cells,
      blocked,
      contested,
      rows,
    };
  }

  // 按行压缩同色的相邻格。真正的边界按相邻占区提取，避免为每个栅格建立 DOM。
  function tiles(g) {
    const { w, h, pitch, rows, xs, ys, owner, dist, conflict, occupied, allowed } = g;
    const bands = rows.map(() => ["", "", ""]);
    let contested = "",
      border = "",
      blocked = "";
    function run(i, j, m) {
      return (
        "M" +
        num(xs(i)) +
        "," +
        num(-ys(j + 1)) +
        "h" +
        num(m * pitch) +
        "v" +
        num(pitch) +
        "h-" +
        num(m * pitch) +
        "Z"
      );
    }
    const level = (d) => (d < 32 ? 2 : d < 77 ? 1 : 0);
    for (let j = 0; j < h; j++) {
      for (let i = 0; i < w;) {
        const k = j * w + i,
          o = owner[k];
        if (o < 0) {
          if (!allowed[k]) blocked += run(i, j, 1);
          i++;
          continue;
        }
        const shade = level(dist[k]);
        let len = 1;
        while (i + len < w && owner[k + len] === o && level(dist[k + len]) === shade) len++;
        bands[o][shade] += run(i, j, len);
        i += len;
      }
      for (let i = 0; i < w; i++) {
        const k = j * w + i;
        if (owner[k] < 0) continue;
        if (conflict[k]) contested += run(i, j, 1);
        const edge = (t) => owner[t] >= 0 && owner[t] !== owner[k];
        if (i + 1 < w && edge(k + 1))
          border += "M" + num(xs(i + 1)) + "," + num(-ys(j + 1)) + "v" + num(pitch);
        if (j + 1 < h && edge(k + w)) border += "M" + num(xs(i)) + "," + num(-ys(j + 1)) + "h" + num(pitch);
      }
    }
    // 到器件、交界和板边的留白深度，用于挑选不压住器件的网名位置。
    const depth = new Uint16Array(w * h);
    const centers = rows.map(() => [0, 0]);
    const queue = [];
    for (let k = 0; k < w * h; k++) {
      const i = k % w,
        j = Math.floor(k / w),
        o = owner[k];
      if (o < 0 || occupied[k] || conflict[k]) queue.push(k);
      else if (
        !i ||
        !j ||
        i === w - 1 ||
        j === h - 1 ||
        [k - 1, k + 1, k + w, k - w].some((t) => owner[t] !== o)
      )
        depth[k] = 1;
      if (o >= 0) {
        centers[o][0] += i;
        centers[o][1] += j;
      }
    }
    for (let k = 0; k < w * h; k++) if (depth[k] === 1) queue.push(k);
    for (let m = 0; m < queue.length; m++) {
      const k = queue[m],
        i = k % w,
        j = Math.floor(k / w);
      for (const [a, b] of steps) {
        const t = k + a + b * w;
        if (
          i + a < 0 ||
          i + a >= w ||
          j + b < 0 ||
          j + b >= h ||
          depth[t] ||
          owner[t] < 0 ||
          occupied[t] ||
          conflict[t]
        )
          continue;
        depth[t] = depth[k] + 1;
        queue.push(t);
      }
    }
    const labels = rows.map(() => []);
    for (let k = 0; k < w * h; k++) {
      const o = owner[k];
      if (o < 0 || occupied[k]) continue;
      const i = k % w,
        j = Math.floor(k / w);
      const [cx, cy] = centers[o];
      const weight = depth[k] - Math.hypot(i - cx / rows[o].cells, j - cy / rows[o].cells) * 0.055;
      labels[o].push({ i, j, weight });
    }
    for (const places of labels) places.sort((a, b) => b.weight - a.weight);
    return { bands, border, contested, blocked, labels };
  }

  function labels(g, counts, px, mirrored, selected, boxes) {
    const { xs, ys, owner, w, h, occupied, pitch } = g;
    let svg = "";
    for (let ix = 0; ix < counts.length; ix++) {
      const { net, color } = counts[ix],
        places = g.tiles.labels[ix];
      const text = net.length > 16 ? net.slice(0, 14) + "…" : net;
      const width = [...text].reduce((n, c) => n + (/[\u0000-\u007f]/u.test(c) ? 0.69 : 1), 0);
      let center = null;
      for (const font of [16, 14, 12, 10]) {
        const fx = (width / 2 + 0.56) * font,
          fy = 0.82 * font;
        const rx = Math.floor((fx * px) / pitch + 0.5),
          ry = Math.floor((fy * px) / pitch + 0.5);
        for (const { i, j } of places) {
          if (i < rx || i + rx >= w || j < ry || j + ry >= h) continue;
          let ok = true;
          for (let r = j - ry; ok && r <= j + ry; r++)
            for (let c = i - rx; c <= i + rx; c++) {
              if (owner[r * w + c] !== ix || occupied[r * w + c]) {
                ok = false;
                break;
              }
            }
          if (!ok) continue;
          center = { x: xs(i + 0.5), y: -ys(j + 0.5), fx, fy, font };
          break;
        }
        if (center) break;
      }
      if (!center) continue;
      const { x, y, fx, fy, font } = center;
      boxes.push([x - (fx + 2) * px, -y - (fy + 2) * px, x + (fx + 2) * px, -y + (fy + 2) * px]);
      const transform =
        "translate(" + num(x) + " " + num(y) + ") scale(" + (mirrored ? -px : px) + " " + px + ")";
      const opacity = selected && selected !== net ? 0.76 : 1;
      svg += `<g class="territory-tag" transform="${transform}" opacity="${opacity}">
        <rect x="${-fx}" y="${-fy}" width="${2 * fx}" height="${2 * fy}" rx="5"
          stroke="${color}" fill="#071f33" fill-opacity=".94" stroke-width="1.3"/>
        <text x="0" y="0" fill="${color}" text-anchor="middle" dominant-baseline="central"
          font-size="${font}" font-weight="800">${escape(text)}</text>
      </g>`;
    }
    return svg;
  }

  function draw(g, counts, selected, px, mirrored, boxes) {
    if (!g.cells) return "";
    const { pitch, lx, ly, outline } = g;
    const { bands, border, contested, blocked } = g.tiles;
    const line = Math.min(px * 0.75, pitch * 0.07);
    const stripe = Math.min(px * 6, pitch * 0.7);
    const frame = toSVG(outline);
    let s = `<g class="passive territory-map" pointer-events="none" aria-hidden="true" stroke="none">
      <defs>
        <clipPath id="${name}-edge"><path d="${frame}"/></clipPath>
        <pattern id="${name}-grid" patternUnits="userSpaceOnUse" x="${lx}" y="${-ly}" width="${pitch}" height="${pitch}">
          <path d="M0,${pitch}V0H${pitch}" fill="none" stroke="#092036" stroke-width="${2 * line}" stroke-opacity=".46"/>
        </pattern>
        <pattern id="${name}-rival" patternUnits="userSpaceOnUse" width="${stripe}" height="${stripe}" patternTransform="rotate(35)">
          <rect width="${stripe * 0.33}" height="${stripe}" fill="#fff0ac" fill-opacity=".68"/>
        </pattern>
      </defs><g clip-path="url(#${name}-edge)">`;
    for (let i = 0; i < counts.length; i++) {
      const { net, color } = counts[i];
      const focus = !selected ? 1 : net === selected ? 1.12 : 0.49;
      s += `<g class="territory-fill" fill="${color}" data-rail="${escape(net)}">`;
      for (let j = 0; j < 3; j++)
        if (bands[i][j])
          s += `<path d="${bands[i][j]}" fill-opacity="${num([0.36, 0.46, 0.56][j] * focus)}"/>`;
      s += "</g>";
    }
    if (blocked) s += `<path d="${blocked}" fill="#0b2032" fill-opacity=".73"/>`;
    s += `<path d="${frame}" fill="url(#${name}-grid)"/>`;
    if (contested) s += `<path class="territory-contested" d="${contested}" fill="url(#${name}-rival)"/>`;
    if (border)
      s += `<g class="territory-border" fill="none" stroke-linecap="square">
      <path d="${border}" stroke="#10283c" stroke-width="${3 * px}" stroke-opacity=".85"/>
      <path d="${border}" stroke="#f4fcff" stroke-width="${1.4 * px}" stroke-opacity=".94"/>
    </g>`;
    return s + labels(g, counts, px, mirrored, selected, boxes) + "</g></g>";
  }

  function legend(g, counts, selected) {
    const title = g.cells ? "供电占区 · 估算" : "本面未找到供电脚";
    const badges = counts
      .map(({ index, net, color, cells, seeds, contested }) => {
        const ratio = g.cells ? Math.round((1000 * cells) / g.cells) / 10 : 0;
        return `<button type="button" data-territory="${index}" aria-pressed="${net === selected}" style="--territory:${color}"
        title="${escape(net)} · ${seeds} 个供电脚 · ${cells} 格 · 涉及 ${contested} 个争用格">
        <span></span><strong>${escape(net)}</strong><small>${cells} 格</small><b>${ratio}%</b>
      </button>`;
      })
      .join("");
    return `<section class="territory-legend">
      <div><strong>${title}</strong><span>${g.pitch_mm} mm / 格</span></div>
      ${badges}
      <div class="territory-stat"><span>斜纹争用 ${g.contested} 格</span><span>避障 ${g.blocked} 格</span></div>
    </section>`;
  }

  let lastKey = "",
    grid = null,
    style = "",
    result = null;
  function build({
    view,
    domains = [],
    selected = "",
    color,
    padXY = (p, a) => a.point || [a.x, a.y],
    surface = "",
    px = 1,
    mirrored = false,
    zones = [],
  } = {}) {
    const empty = {
      svg: "",
      legend: "",
      boxes: [],
      counts: [],
      cells: 0,
      contested: 0,
      blocked: 0,
      pitch: 0,
      pitch_mm: 0,
    };
    if (!view || !domains.length || surface.startsWith("Inner")) return empty;
    const walls = obstacles(view, zones, padXY, surface);
    const key = JSON.stringify([
      view.outline,
      view.bbox,
      view.unit,
      surface,
      walls,
      domains.map((d) => [d.net, d.ground, d.members]),
      (view.components || []).map((p) => [
        p.ref,
        p.base,
        p.x,
        p.y,
        p.angle,
        p.side,
        p.fp_box,
        p.box,
        (p.pads || []).map((a) => [a.pin, a.net, a.x, a.y, a.through, a.point]),
      ]),
    ]);
    if (key !== lastKey) {
      grid = solve(view, domains, padXY, surface, walls);
      if (grid) grid.tiles = tiles(grid);
      lastKey = key;
      result = null;
    }
    if (!grid) return empty;
    const colors = domains.map((_, i) => {
      const raw = color?.(i);
      return /^#[\da-f]{6}$/i.test(raw) ? raw : defaults[i % defaults.length];
    });
    if (!Number.isFinite(px) || px <= 0) px = 1;
    const next = JSON.stringify([colors, px, mirrored, selected]);
    if (result && next === style) return result;
    const counts = grid.rows.map((r) => ({ ...r, color: colors[r.index] }));
    if (!counts.some((c) => c.net === selected)) selected = "";
    const { contested, blocked, cells, pitch, pitch_mm } = grid;
    style = next;
    const boxes = [];
    result = {
      counts,
      cells,
      contested,
      blocked,
      pitch,
      pitch_mm,
      boxes,
      svg: draw(grid, counts, selected, px, mirrored, boxes),
      legend: legend(grid, counts, selected),
    };
    return result;
  }
  return { build };
}
