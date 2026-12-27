"use strict";
// 移植第二版 risks.js 的同面外框、通孔跨面、真实旋转焊盘几何。
// 单独标注草稿初筛，未读取制造规则时不推测最小间距或电源角色。
function draftRisks(view, parts, zones) {
  const eps = 1e-7;
  const rows = [];
  const pcb = view.id === "pcb";
  const [L, B, R, T] = view.bbox;
  function padFor(p, pad) {
    const pos = pad.point,
      angle = (pad.angle * Math.PI) / 180;
    const c = Math.cos(angle),
      s = Math.sin(angle);
    const w = pad.w / 2,
      h = pad.h / 2;
    const type = String(pad.shape).toUpperCase();
    const oval = type === "OVAL" || (["ROUND", "ELLIPSE", "CIRCLE"].includes(type) && w === h);
    const radius = oval ? Math.min(w, h) : 0;
    const local = oval
      ? [
          [radius - w, radius - h],
          [w - radius, h - radius],
        ]
      : [
          [-w, -h],
          [w, -h],
          [w, h],
          [-w, h],
        ];
    const points = local.map(([u, v]) => [pos[0] + u * c - v * s, pos[1] + u * s + v * c]);
    const xs = points.map((a) => a[0]),
      ys = points.map((a) => a[1]);
    return {
      p,
      pad,
      points,
      radius,
      approx: !oval && type !== "RECT",
      mask: pad.through ? 3 : p.side === "Top" ? 1 : 2,
      l: Math.min(...xs) - radius,
      b: Math.min(...ys) - radius,
      r: Math.max(...xs) + radius,
      t: Math.max(...ys) + radius,
    };
  }
  const cross = (p, a, b) => (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]);
  function pointDistance(p, a, b) {
    const x = b[0] - a[0],
      y = b[1] - a[1];
    const f = Math.max(0, Math.min(1, ((p[0] - a[0]) * x + (p[1] - a[1]) * y) / (x * x + y * y || 1)));
    return Math.hypot(p[0] - a[0] - x * f, p[1] - a[1] - y * f);
  }
  function gap(a, b) {
    let nearest = Infinity;
    const A = a.points,
      B = b.points;
    for (const [poly, point] of [
      [A, B[0]],
      [B, A[0]],
    ])
      if (poly.length === 4 && poly.every((p, i) => cross(point, p, poly[(i + 1) % 4]) >= 0)) return 0;
    for (let i = 0; i < A.length; i++)
      for (let j = 0; j < B.length; j++) {
        const p = A[i],
          q = A[(i + 1) % A.length],
          u = B[j],
          v = B[(j + 1) % B.length];
        if (cross(p, u, v) * cross(q, u, v) < 0 && cross(u, p, q) * cross(v, p, q) < 0) return 0;
        nearest = Math.min(nearest, pointDistance(p, u, v), pointDistance(u, p, q));
      }
    return Math.max(0, nearest - a.radius - b.radius);
  }

  function report(kind, objects, text, reason, extra = {}) {
    const ids = objects.map((p) => p.id).sort();
    rows.push({ view: view.id, ids, text, reason, key: JSON.stringify([kind, ...ids]), ...extra });
  }
  const overlap = (a, b) =>
    Math.min(a[2], b[2]) - Math.max(a[0], b[0]) > eps && Math.min(a[3], b[3]) - Math.max(a[1], b[1]) > eps;
  const bodies = parts.slice().sort((a, b) => a.body[0] - b.body[0]);
  const pads = [];
  for (const [i, p] of bodies.entries()) {
    const [l, b, r, t] = p.body;
    if (pcb) {
      const distance = Math.min(l - L, b - B, R - r, T - t);
      if (distance < -eps)
        report(
          "edge",
          [p],
          "器件伸出板框",
          p.ref + " 伸出外接矩形 " + (-distance).toFixed(2) + " mil，请核对接口或机械要求。",
        );
    }
    for (let j = i + 1; j < bodies.length; j++) {
      const q = bodies[j];
      if (q.body[0] >= r) break;
      const across = p.side !== q.side;
      if (across && !p.pads.some((a) => a.through) && !q.pads.some((a) => a.through)) continue;
      if (!overlap(p.body, q.body)) continue;
      const dx = Math.min(r, q.body[2]) - Math.max(l, q.body[0]),
        dy = Math.min(t, q.body[3]) - Math.max(b, q.body[1]);
      report(
        "body",
        [p, q],
        across ? "通孔跨面投影重叠" : "器件外框重叠",
        p.ref + " 与 " + q.ref + " 包围框相交 " + dx.toFixed(2) + " × " + dy.toFixed(2) + " " + view.unit,
      );
    }
    const pins = pcb ? p.pads.filter((a) => a.w > 0 && a.h > 0).map((a) => padFor(p, a)) : [];
    pads.push(...pins);
    for (const zone of zones) {
      // 天线本体可位于自己的净空区，所有焊盘（含本器件）仍须逐一检查。
      const body = zone.owner_designator !== p.ref && overlap(zone.rect, p.body);
      if (!body && !pins.some((a) => overlap(zone.rect, [a.l, a.b, a.r, a.t]))) continue;
      report(
        "zone" + zone.rect,
        [p],
        "预留区可能被占用",
        p.ref + (body ? " 器件" : " 焊盘") + "外框与预留区相交 · " + zone.text,
        { rect: zone.rect },
      );
    }
  }
  pads.sort((a, b) => a.l - b.l);
  for (const [i, a] of pads.entries()) {
    if (!a.pad.net) continue;
    for (let j = i + 1; j < pads.length; j++) {
      const b = pads[j];
      if (b.l > a.r + eps) break;
      if (!b.pad.net || a.pad.net === b.pad.net || !(a.mask & b.mask) || Math.max(b.b - a.t, a.b - b.t) > eps)
        continue;
      if (gap(a, b) > eps) continue;
      const names = [a, b].map((c) => c.p.ref + "." + c.pad.pin + " (" + c.pad.net + ")");
      report(
        "pads" + names.join("/"),
        [a.p, b.p],
        "异网焊盘可能接触",
        names.join(" / ") + (a.approx || b.approx ? " · 特殊形状按外框初筛" : ""),
        { pins: [a, b].map((q) => q.pad.point) },
      );
    }
  }
  return rows;
}
