"use strict";
// 网页按同一版的逐脚连接重排。示意坐标仅用于阅读和框选，绝不提交到草稿。
function schematicReader({ $, esc, select, trace, onModule }) {
  const root = $("reading"),
    svg = $("diagram"),
    menu = $("readModule");
  let page,
    moduleName,
    data,
    selectedKey,
    choices = [],
    paper,
    boxes = [],
    drag,
    width,
    height;
  let zoom = 1,
    center = [0, 0];
  // 位号用钴蓝，符号和引脚用深蓝灰，绿线和网名同色。琥珀色留给追踪与提醒。
  const ink = "#183451",
    wireInk = "#087c70",
    netInk = "#056958",
    symbolInk = "#34588d",
    bodyFill = "#f2f8ff",
    refInk = "#124bb5",
    soft = "#586880";
  const measure = document.createElement("canvas").getContext("2d");
  function length(s, size = 15, weight = 500) {
    measure.font = weight + " " + size + "px 'Segoe UI','Microsoft YaHei', sans-serif";
    return measure.measureText(s).width;
  }
  function text(x, y, s, size = 15, color = ink, anchor = "middle", bold = 500, limit = Infinity) {
    const w = length(s, size, bold);
    const fitted = w > limit ? ' textLength="' + limit + '" lengthAdjust="spacingAndGlyphs"' : "";
    return (
      '<text x="' +
      x +
      '" y="' +
      y +
      '" fill="' +
      color +
      '" text-anchor="' +
      anchor +
      '" font-size="' +
      size +
      '" font-weight="' +
      bold +
      '" dominant-baseline="central"' +
      fitted +
      ">" +
      esc(s) +
      "</text>"
    );
  }
  function path(d, c = wireInk, w = 1.9, extra = "") {
    return (
      '<path d="' +
      d +
      '" fill="none" stroke="' +
      c +
      '" stroke-width="' +
      w +
      '" stroke-linecap="round" stroke-linejoin="round" ' +
      extra +
      "/>"
    );
  }
  function dot(x, y, c = wireInk, r = 4) {
    return '<circle cx="' + x + '" cy="' + y + '" r="' + r + '" fill="' + c + '"/>';
  }
  function rect(x, y, w, h, c, fill, r = 0, sw = 1.5) {
    return (
      '<rect x="' +
      x +
      '" y="' +
      y +
      '" width="' +
      w +
      '" height="' +
      h +
      '" rx="' +
      r +
      '" fill="' +
      fill +
      '" stroke="' +
      c +
      '" stroke-width="' +
      sw +
      '"/>'
    );
  }
  const pinName = (a) => (a.name && a.name !== a.pin && a.name !== "~" ? a.name : "");
  const partName = (p) => p.value || p.name || "";
  const numberSort = (a, b) => String(a.pin).localeCompare(String(b.pin), "en", { numeric: true });
  const shortNet = (a) => a.net || (a.peers?.length ? a.peers[0] : a.connected ? "无网标" : "未接");
  const info = (p, a) => p.ref + "." + a.pin + "  " + pinName(a) + "  ·  " + shortNet(a);
  function netGroup(n, html, title = n) {
    const active = data.net && n === data.net;
    return (
      "<g " +
      (n ? 'data-trace="' + esc(n) + '"' : "") +
      ' class="read-net' +
      (active ? " lit" : data.net ? " muted-net" : "") +
      '"><title>' +
      esc(title) +
      "</title>" +
      html +
      "</g>"
    );
  }
  function part(p, b, html) {
    boxes.push({ id: p.id, b });
    const [x, y, r, t] = b,
      chosen = data.ids.includes(p.id),
      warn = data.markers.includes(p.id);
    const bg = rect(
      x,
      y,
      r - x,
      t - y,
      warn ? "#c06805" : chosen ? "#1763ea" : "none",
      chosen ? "#dbeaff" : warn ? "#fff5df" : "transparent",
      6,
      2,
    );
    const lock =
      p.fixed || p.locked
        ? path("M" + (r - 15) + " " + (y + 10) + "v-2a3 3 0 0 1 6 0v2", refInk, 1.5) +
          rect(r - 17, y + 10, 10, 7, refInk, refInk, 1)
        : "";
    return (
      '<g data-u="' +
      esc(p.id) +
      '" class="read-part' +
      (chosen ? " chosen" : "") +
      (warn ? " marked" : "") +
      '"><title>' +
      esc([p.ref, partName(p), p.name].filter(Boolean).join(" · ")) +
      "</title>" +
      bg +
      html +
      lock +
      "</g>"
    );
  }
  // 两脚符号按原图引脚在局部坐标中旋转，保留极性、二极管方向和实际脚号。
  function symbol(p, a, b, x, y, h) {
    const dx = b.x - a.x,
      dy = b.y - a.y,
      den = dx * dx + dy * dy;
    const point = (u, v) => [
      x + (((u - a.x) * dy - (v - a.y) * dx) * h) / den,
      y + (((u - a.x) * dx + (v - a.y) * dy) * h) / den,
    ];
    if (!den || !p.symbol?.lines?.length)
      return (
        path("M" + x + " " + y + "v12m0 " + (h - 24) + "v12", symbolInk) +
        rect(x - 19, y + 12, 38, h - 24, symbolInk, bodyFill, 1) +
        text(x, y + h / 2, "?", 16, symbolInk)
      );
    return path(
      p.symbol.lines.map(([u, v, r, t]) => "M" + point(u, v).join(" ") + "L" + point(r, t).join(" ")).join(""),
      symbolInk,
      2.1,
    );
  }
  // 端点随实际绘制位置登记。引脚名、编号与网名来自同一页的同一个引脚。
  function contact(p, a, x, y) {
    return (
      '<circle data-read-pin="' +
      esc(a.pin) +
      '" data-read-net="' +
      esc(a.net) +
      '" data-pin-name="' +
      esc(a.name) +
      '" ' +
      (a.net ? 'data-trace="' + esc(a.net) + '" ' : "") +
      (a.net && a.net === data.net ? 'class="read-pin-lit" ' : "") +
      'cx="' +
      x +
      '" cy="' +
      y +
      '" r="6" fill="transparent"><title>' +
      esc(info(p, a)) +
      "</title></circle>"
    );
  }
  function stub(a, x, y, side, span = 32) {
    const n = a.net,
      end = x + side * span;
    if (!n && !a.connected && !a.peers?.length)
      return path("M" + (x - 4) + " " + (y - 4) + "l8 8m0 -8l-8 8", soft, 1.55);
    return netGroup(
      n,
      path("M" + x + " " + y + "H" + end) +
        text(end + side * 4, y, shortNet(a), 15, netInk, side < 0 ? "end" : "start", 600, 120),
    );
  }
  function flag(a, x, y, up) {
    const n = a.net,
      dir = up ? -1 : 1,
      t = y + dir * 18;
    if (!n && !a.connected && !a.peers?.length)
      return path("M" + (x - 4) + " " + (y - 4) + "l8 8m0 -8l-8 8", soft, 1.55);
    let mark = path("M" + x + " " + y + "V" + t);
    if (!up && /^GND$/i.test(n)) mark += ground(x, t);
    else mark += path("M" + (x - 10) + " " + t + "h20", wireInk, 2.3);
    return netGroup(n, mark + text(x, t + dir * (up ? 13 : 19), shortNet(a), 15, netInk, "middle", 600, 134));
  }
  function ground(x, y) {
    return path("M" + (x - 12) + " " + y + "h24m-20 5h16m-12 5h8", wireInk, 2);
  }
  function passive(p, x, y, w, a, b, topFlag = true, bottomFlag = true) {
    const h = 68,
      left = x - 20;
    const dx = b.x - a.x,
      dy = b.y - a.y;
    const far = Math.max(
      0,
      ...(p.symbol?.lines || []).map(([u, v]) => (((u - a.x) * dy - (v - a.y) * dx) * h) / (dx * dx + dy * dy)),
    );
    const labelX = Math.max(25, far + 6);
    let s = symbol(p, a, b, x, y, h) + contact(p, a, x, y) + contact(p, b, x, y + h);
    // 末列靠近图框时按剩余空间收窄长型号，较宽的符号也要扣除标注起点。
    const labelWidth = Math.max(1, Math.min(w - 24, width - x - 6) - labelX);
    s += text(x + labelX, y + 22, p.ref, 17, refInk, "start", 700, labelWidth);
    s += text(x + labelX, y + 46, partName(p), 16, ink, "start", 500, labelWidth);
    s += text(x - 14, y + 7, a.pin, 14, symbolInk, "end") + text(x - 14, y + h - 7, b.pin, 14, symbolInk, "end");
    if (topFlag) s += flag(a, x, y, true);
    if (bottomFlag) s += flag(b, x, y + h, false);
    return part(p, [left - 3, y - 5, left + w, y + h + 5], s);
  }
  // 稀疏网络采用共线母线。必须由每个端点的同网记录互证，不能仅凭网名拼接。
  function connectedLayout(rows, nets) {
    if (
      rows.every(axial) ||
      rows.some((p) => p.pads.length === 2 && !axial(p)) ||
      !nets.size ||
      nets.size > 7 ||
      rows.length > 9 ||
      rows.some((p) => p.pads.length < 2 || p.pads.length > 7)
    )
      return;
    if (rows.some((p) => p.pads.some((a) => !a.net && (a.connected || a.peers?.length)))) return;
    for (const list of nets.values()) {
      if (
        list.length > 1 &&
        !list.every(
          ({ a }) =>
            a.connected && list.every(({ p: b, a: c }) => a === c || a.peers?.includes(b.ref + "." + c.pin)),
        )
      )
        return;
    }
    const small = rows.filter((p) => p.pads.length === 2),
      big = rows.filter((p) => p.pads.length !== 2);
    // 选取共享最多两脚元件的一条网置顶，只影响排版，不判定电源属性。
    const top = [...nets.keys()].sort((a, b) => score(b) - score(a))[0];
    function score(net) {
      const list = nets.get(net);
      return (
        list.filter(({ p }) => p.pads.length === 2).length * 5 +
        list.filter(({ a }) => /^(VDD|VCC|VIN|VREF)$/i.test(a.name)).length * 2 +
        list.length
      );
    }
    if (
      small.some(
        (p) =>
          p.pads.filter((a) => a.net === top).length !== 1 ||
          p.pads.some((a) => !a.net || (a.net === top && a.connected === false)),
      )
    )
      return;
    if (big.some((p) => p.pads.filter((a) => a.net === top).length > 1)) return;
    const bottom = [...nets.keys()]
      .filter((n) => n !== top)
      .sort((a, b) => Number(/^GND$/i.test(a)) - Number(/^GND$/i.test(b)) || a.localeCompare(b));
    if (!bottom.length) return;
    const cols = [],
      byEnd = new Map();
    for (const p of small) {
      const end = p.pads.find((a) => a.net !== top).net;
      if (!byEnd.has(end)) byEnd.set(end, []);
      byEnd.get(end).push(p);
    }
    const branches = bottom.flatMap((n) => (byEnd.get(n) || []).sort((p, q) => p.ref.localeCompare(q.ref)));
    const major = big.sort((p, q) => p.pads.length - q.pads.length || p.ref.localeCompare(q.ref));
    // 主器件居中，两侧留给接口与并联支路。
    const main = major.pop(),
      left = major.splice(0, Math.ceil(major.length / 2)),
      split = main ? Math.ceil(branches.length / 2) : branches.length;
    const ordered = [
      ...left,
      ...branches.slice(0, split),
      ...(main ? [main] : []),
      ...branches.slice(split),
      ...major,
    ];
    const margin = Math.max(68, ...[...nets.keys()].map((n) => length(n, 17, 700) + 20));
    let cursor = margin;
    for (const p of ordered) {
      const hi = p.pads.find((a) => a.net === top),
        lo = p.pads.filter((a) => a !== hi).sort(numberSort);
      const pitch = Math.max(
        39,
        ...lo.map((a) => Math.min(length(pinName(a) || shortNet(a), 14, 600) + 10, 84)),
      );
      const lite = p.pads.length === 2;
      const w = lite
        ? Math.max(105, Math.min(165, Math.max(length(p.ref, 17, 700), length(partName(p), 16)) + 55))
        : Math.max(148, Math.min(length(partName(p), 17, 600) + 38, 240), pitch * lo.length + 20);
      cols.push({ p, hi, lo, pitch, w, x: cursor + (lite ? 27 : w / 2), lite });
      cursor += w + 26;
    }
    width = cursor - 26 + margin;
    const yTop = 52,
      yFirst = 309,
      dy = 51;
    height = yFirst + dy * (bottom.length - 1) + 64;
    const rails = new Map([[top, yTop], ...bottom.map((n, i) => [n, yFirst + i * dy])]);
    const taps = new Map([...nets.keys()].map((n) => [n, []]));
    let bodies = "",
      lines = "",
      leads = "",
      dots = "";
    function tap(p, a, x, y) {
      if (!a.net) return path("M" + (x - 4) + " " + (y - 4) + "l8 8m0 -8l-8 8", soft, 2);
      taps.get(a.net).push(x);
      const d = "M" + x + " " + y + "V" + rails.get(a.net);
      leads += netGroup(a.net, path(d, "#fff", 5, 'class="read-bridge"') + path(d), info(p, a));
      return "";
    }
    for (const { p, hi, lo, w, x, pitch, lite } of cols) {
      if (lite) {
        tap(p, hi, x, 141);
        tap(p, lo[0], x, 209);
        bodies += passive(p, x, 141, w, hi, lo[0], false, false);
        continue;
      }
      const l = x - w / 2;
      let s = rect(l, 116, w, 114, symbolInk, bodyFill, 2, 2);
      if (hi) {
        tap(p, hi, x, 93);
        s +=
          contact(p, hi, x, 93) + path("M" + x + " 93V116", symbolInk) + text(x + 9, 103, hi.pin, 14, symbolInk, "start");
        s += text(x, 130, pinName(hi) || hi.net, 14, symbolInk, "middle", 600, w - 10);
      }
      s +=
        text(x, 157, p.ref, 21, refInk, "middle", 700, w - 14) +
        text(x, 182, partName(p), 16, ink, "middle", 600, w - 12);
      lo.forEach((a, i) => {
        const u = x + (i - (lo.length - 1) / 2) * pitch;
        s +=
          "<g><title>" +
          esc(info(p, a)) +
          "</title>" +
          path("M" + u + " 230V251", symbolInk) +
          text(u + 6, 241, a.pin, 14, symbolInk, "start", 500, pitch - 10);
        s += text(u, 215, pinName(a) || shortNet(a), 14, symbolInk, "middle", 600, pitch - 4);
        s += tap(p, a, u, 251) + contact(p, a, u, 251) + "</g>";
      });
      bodies += part(p, [l - 4, 110, l + w + 4, 235], s);
    }
    for (const [n, y] of rails) {
      const xs = taps.get(n).sort((a, b) => a - b);
      if (!xs.length) continue;
      const start = margin - 8,
        last = xs.at(-1);
      let wire = path("M" + start + " " + y + "H" + last) + text(start - 7, y, n, 18, netInk, "end", 700);
      if (/^GND$/i.test(n) && n === bottom.at(-1))
        wire += path("M" + last + " " + y + "v21") + ground(last, y + 21);
      lines += netGroup(n, wire);
      const joins = xs.filter((x) => x !== last || (n === bottom.at(-1) && /^GND$/i.test(n)));
      dots += netGroup(n, joins.map((x) => dot(x, y)).join(""));
    }
    return lines + leads + dots + bodies;
  }
  // 高密度器件按两侧脚号展开，导线以实读网标收尾。相同网名可整页追踪。
  // 不是所有两脚件都能当作轴向元件。端子、同侧引脚和缺图形的器件走带脚号的器件框。
  function axial(p) {
    if (p.pads.length !== 2 || !p.symbol?.lines?.length) return false;
    const [a, b] = p.pads,
      dx = b.x - a.x,
      dy = b.y - a.y,
      den = dx * dx + dy * dy;
    if (!den) return false;
    function within(x, y) {
      const u = ((x - a.x) * dx + (y - a.y) * dy) / den,
        v = ((x - a.x) * dy - (y - a.y) * dx) / den;
      return u >= -0.01 && u <= 1.01 && Math.abs(v) < 0.51;
    }
    return p.symbol.lines.every(([x, y, r, t]) => within(x, y) && within(r, t));
  }
  function paired(p, a, q, b) {
    return Boolean(
      a?.net &&
      a.net === b?.net &&
      a.connected &&
      b.connected &&
      a.peers?.includes(q.ref + "." + b.pin) &&
      b.peers?.includes(p.ref + "." + a.pin),
    );
  }
  function banks(rows, y) {
    let s = "";
    // 同网且逐脚互证的并联支路共享上下导线，其余为真实网标短线。
    const clusters = [];
    for (const p of rows) {
      const [a, b] = [...p.pads].sort(
        (u, v) => Number(/^GND$/i.test(u.net)) - Number(/^GND$/i.test(v.net)) || numberSort(u, v),
      );
      const group = clusters.find((g) => g.every((k) => paired(k.p, k.a, p, a) && paired(k.p, k.b, p, b)));
      if (group) group.push({ p, a, b });
      else clusters.push([{ p, a, b }]);
    }
    const maxCols = Math.min(6, Math.max(1, Math.floor(width / 176)));
    let batch = [],
      n = 0;
    function flush() {
      if (!n) return;
      const step = Math.min(width / n, 232);
      let x = (width - n * step) / 2 + step / 2 - 22;
      for (const bank of batch) {
        const xs = bank.map((_, i) => x + i * step),
          last = xs.at(-1);
        const common = bank.length > 1;
        const cy = y + 56;
        for (const [i, { p, a, b }] of bank.entries()) {
          s += passive(p, xs[i], cy, Math.min(step - 9, 174), a, b, !common, !common);
        }
        if (common) {
          for (const [pad, t, dir] of [
            [bank[0].a, cy, -1],
            [bank[0].b, cy + 68, 1],
          ]) {
            const bar = t + dir * 17,
              mid = (x + last) / 2;
            let lines = path("M" + x + " " + bar + "H" + last);
            for (const u of xs) {
              lines += path("M" + u + " " + t + "V" + bar);
              if (u !== x && u !== last) lines += dot(u, bar);
            }
            if (dir === 1 && /^GND$/i.test(pad.net))
              lines += dot(mid, bar) + path("M" + mid + " " + bar + "v8") + ground(mid, bar + 8);
            lines += text(
              mid,
              bar + dir * (dir === 1 && /^GND$/i.test(pad.net) ? 30 : 15),
              pad.net,
              16,
              netInk,
              "middle",
              600,
              180,
            );
            s += netGroup(pad.net, lines);
          }
        }
        x += bank.length * step;
      }
      batch = [];
      n = 0;
      y += 186;
    }
    let remaining = rows.length;
    for (const group of clusters.sort((a, b) => b.length - a.length)) {
      if (n + group.length > maxCols) flush();
      // 先放完整的并联组，剩余单件均分到各行，避免末行只有孤立一件。
      if (group.length === 1) {
        const total = n + remaining;
        if (n >= Math.ceil(total / Math.ceil(total / maxCols))) flush();
      }
      remaining -= group.length;
      for (let i = 0; i < group.length; i += maxCols) {
        const block = group.slice(i, i + maxCols);
        batch.push(block);
        n += block.length;
        if (n === maxCols) flush();
      }
    }
    flush();
    return { s, y };
  }
  // 共节点的一进多出分支，向上接入单支路，左右展开并联支路。
  function branchLayout(rows) {
    if (rows.length < 3 || rows.length > 6 || !rows.every(axial)) return;
    const common = rows[0].pads.find(
      (a) =>
        a.net && !/^GND$/i.test(a.net) && rows.every((p) => p.pads.filter((b) => b.net === a.net).length === 1),
    );
    if (!common) return;
    const set = rows.map((p) => ({
      p,
      a: p.pads.find((t) => t.net === common.net),
      b: p.pads.find((t) => t.net !== common.net),
    }));
    const down = set.filter((k) => /^GND$/i.test(k.b.net)),
      up = set.filter((k) => !down.includes(k));
    if (
      up.length !== 1 ||
      !up[0].b.net ||
      !set.every((k) => set.every((l) => k === l || paired(k.p, k.a, l.p, l.a))) ||
      !down.every((k) => down.every((l) => k === l || paired(k.p, k.b, l.p, l.b)))
    )
      return;
    const { p, a, b } = up[0],
      mid = 172;
    width = 250 + 184 * down.length;
    height = 347;
    let s = passive(p, mid, 56, 167, b, a, true, false);
    s += netGroup(
      a.net,
      path("M" + mid + " 124V167H" + (width - 125)) +
        text(width - 118, 167, a.net, 17, netInk, "start", 650, 110) +
        dot(mid, 167),
    );
    for (const [i, k] of down.entries()) {
      const x = mid + 184 * i;
      s += passive(k.p, x, 205, 170, k.a, k.b, false, false);
      s += netGroup(a.net, path("M" + x + " 167V205") + (i ? dot(x, 167) : ""));
      s += netGroup(k.b.net, path("M" + x + " 273V302"));
    }
    const end = mid + 184 * (down.length - 1);
    return (
      s +
      netGroup(
        down[0].b.net,
        path("M" + end + " 302H" + mid + "V312") +
          dot(mid, 302) +
          ground(mid, 312) +
          text(mid - 19, 314, down[0].b.net, 16, netInk, "end", 600) +
          down
            .slice(1, -1)
            .map((_, i) => dot(mid + 184 * (i + 1), 302))
            .join(""),
      )
    );
  }
  // 两个符号有可配对端点时，调整引脚显示顺序，左右对齐后直接连线。原生引脚编号不变。
  function linkedPair(first, second, y, compact) {
    const available = [...second.pads].sort(numberSort),
      both = [],
      own = [];
    for (const a of [...first.pads].sort(numberSort)) {
      const i = available.findIndex((b) => paired(first, a, second, b));
      if (i < 0) own.push(a);
      else both.push([a, available.splice(i, 1)[0]]);
    }
    if (!both.length || Math.max(both.length, available.length, own.length) > 11) return;
    const count = Math.max(2, both.length, available.length, own.length),
      step = 36;
    const h = count * step + 20, up = y + 59;
    // 窄屏按芯片脚名和外侧网名留白，不能把两端器件的连线割开。
    const pins = [...first.pads, ...second.pads];
    const w = compact
      ? Math.max(132, ...pins.map((a) => Math.min(286, 2 * length(pinName(a) || a.pin, 16) + 36)))
      : 286;
    const outside = compact
      ? Math.max(80, ...[...own, ...available].map((a) => Math.min(120, length(shortNet(a), 15, 600)) + 52))
      : 180;
    const between = Math.max(80, ...both.map(([a]) => Math.min(144, length(a.net, 16, 600) / 2 + 42)));
    width = Math.max(width, 2 * (w + outside + between));
    const mid = width / 2,
      offset = mid - outside - w;
    let s = "";
    for (const [p, pads, sign] of [
      [first, own, -1],
      [second, available, 1],
    ]) {
      const inner = mid + sign * offset,
        outer = inner + sign * w,
        l = Math.min(inner, outer),
        x = l + w / 2;
      let body = rect(l, up, w, h, symbolInk, bodyFill, 2, 2);
      body +=
        text(x, y + 12, p.ref, 20, refInk, "middle", 700, w) +
        text(x, y + 36, partName(p), 16, ink, "middle", 500, w);
      for (const [pins, d, edge] of [
        [pads, sign, outer],
        [both.map((row) => row[sign === -1 ? 0 : 1]), -sign, inner],
      ]) {
        pins.forEach((a, i) => {
          const t = up + h / 2 + (i - (pins.length - 1) / 2) * step,
            end = edge + d * 31;
          body += "<g><title>" + esc(info(p, a)) + "</title>" + path("M" + edge + " " + t + "H" + end, symbolInk);
          body += text(
            edge - d * 10,
            t,
            pinName(a) || a.pin,
            16,
            ink,
            d < 0 ? "start" : "end",
            500,
            w / 2 - 16,
          );
          body += text(edge + d * 15, t - 10, a.pin, 14, symbolInk, "middle", 500, 27);
          body += contact(p, a, end, t);
          if (d === sign) body += stub(a, end, t, d, 10);
          body += "</g>";
        });
      }
      s += part(p, [l - 4, y - 1, l + w + 4, up + h + 4], body);
    }
    for (const [i, [a]] of both.entries()) {
      const t = up + h / 2 + (i - (both.length - 1) / 2) * step;
      s += netGroup(
        a.net,
        path("M" + (mid - offset + 31) + " " + t + "H" + (mid + offset - 31)) +
          text(mid, t - 12, a.net, 16, netInk, "middle", 600, 2 * offset - 76),
      );
    }
    return { s, y: up + h + 32 };
  }
  // 单芯片两侧各为一个网络、另一端共地时，按输入到输出展开。
  function throughLayout(rows) {
    const major = rows.filter((p) => !axial(p));
    if (major.length !== 1 || rows.length < 3 || rows.length > 8) return;
    const p = major[0],
      sm = rows.filter((q) => q !== p);
    const g = p.pads.filter((a) => /^GND$/i.test(a.net));
    const left = p.pads.filter((a) => /^(VIN|IN|INP|V_IN)$/i.test(a.name));
    const right = p.pads.filter((a) => /^(VOUT|OUT|V_OUT)$/i.test(a.name));
    if (
      g.length !== 1 ||
      left.length !== 1 ||
      !right.length ||
      right.length > 3 ||
      right.length + 2 !== p.pads.length
    )
      return;
    const input = left[0].net,
      output = right[0].net;
    if (!input || !output || input === output || right.some((a) => a.net !== output)) return;
    const groups = [[], []];
    for (const q of sm) {
      const b = q.pads.find((a) => paired(p, g[0], q, a));
      if (!b) return;
      const a = q.pads.find((pin) => pin !== b),
        side = a.net === input ? 0 : 1;
      if (!(side ? right : left).every((t) => paired(p, t, q, a))) return;
      groups[side].push({ q, a, b });
    }
    if (groups.some((group) => !group.length)) return;
    const step = 175,
      x = groups[0].length * step + 155;
    width = sm.length * step + 395;
    height = 355;
    let body = rect(x - 112, 60, 224, 148, symbolInk, bodyFill, 2, 2);
    body += text(x, 18, p.ref, 20, refInk, "middle", 700) + text(x, 41, partName(p), 16, ink, "middle", 500, 245);
    let s = "";
    const taps = [x];
    for (const [side, pins] of [
      [-1, left],
      [1, right],
    ]) {
      const k = x + side * 112,
        end = k + side * 32,
        meet = end + side * 16;
      const group = groups[side === -1 ? 0 : 1],
        net = pins[0].net;
      let leads = "";
      for (const [i, t] of pins.entries()) {
        const h = 100 + i * 30;
        body +=
          contact(p, t, end, h) +
          path("M" + k + " " + h + "H" + end, symbolInk) +
          text(k + side * 15, h - 11, t.pin, 14, symbolInk);
        body += text(k - side * 10, h, t.name, 17, ink, side === -1 ? "start" : "end", 600, 93);
        leads += path("M" + end + " " + h + "H" + meet);
        if (pins.length > 1 && i < pins.length - 1) leads += dot(meet, h);
      }
      const last = meet + side * (65 + (group.length - 1) * step);
      leads += path("M" + meet + " " + (100 + (pins.length - 1) * 30) + "V100H" + last);
      leads += text(last, 78, net, 18, netInk, "middle", 700, 145);
      for (const [i, { q, a, b }] of group.entries()) {
        const cx = meet + side * (65 + i * step);
        leads += path("M" + cx + " 100V158");
        if (cx !== last) leads += dot(cx, 100);
        s += passive(q, cx, 158, 161, a, b, false, false);
        s += netGroup(b.net, path("M" + cx + " 226V289"));
        taps.push(cx);
      }
      s += netGroup(net, leads);
    }
    body +=
      contact(p, g[0], x, 237) +
      text(x, 186, g[0].name || g[0].net, 16, ink) +
      text(x + 12, 222, g[0].pin, 14, symbolInk) +
      path("M" + x + " 208V237", symbolInk);
    taps.sort((a, b) => a - b);
    s += netGroup(
      g[0].net,
      path("M" + x + " 237V311M" + taps[0] + " 289H" + taps.at(-1)) +
        ground(x, 311) +
        taps
          .slice(1, -1)
          .map((u) => dot(u, 289))
          .join("") +
        text(x, 338, g[0].net, 17, netInk),
    );
    return s + part(p, [x - 116, 3, x + 116, 216], body);
  }
  // 具有横向引脚的小符号优先保留原生图形，例如开关或端子。
  function nativeSmall(p, y) {
    if (!p.symbol?.lines?.length || !p.pads.length || p.pads.length > 6) return;
    const [l, b, r, t] = p.box;
    if (!p.pads.every((a) => (a.x < l || a.x > r) && a.y >= b && a.y <= t)) return;
    const x = (l + r) / 2,
      cy = (b + t) / 2,
      k = Math.min(3.5, 285 / Math.max(1, r - l), 240 / Math.max(1, t - b));
    if (!p.pads.every((a) => Math.abs(a.x - x) * k < width / 2 - 164)) return;
    const nameWidth = (r - l) * k / 2 - 14;
    if (p.pads.some(a => pinName(a) && (nameWidth < 22 || Math.min(a.y-b,t-a.y)*k < 10))) return;
    const u = width / 2,
      v = y + 68 + ((t - b) * k) / 2;
    const toX = (n) => u + (n - x) * k,
      toY = (n) => v - (n - cy) * k;
    let s = path(
      p.symbol.lines.map(([a, b, c, d]) => "M" + toX(a) + " " + toY(b) + "L" + toX(c) + " " + toY(d)).join(""),
      symbolInk,
      1.9,
    );
    s +=
      text(u, y + 14, p.ref, 19, refInk, "middle", 700) +
      text(u, y + 38, partName(p), 16, ink, "middle", 500, 320);
    let low = toX(l),
      high = toX(r);
    for (const a of p.pads) {
      const side = a.x < l ? -1 : 1,
        px = toX(a.x),
        py = toY(a.y);
      low = Math.min(low, px);
      high = Math.max(high, px);
      // 引脚伸出长度因符号而异，脚名从本体内侧起排，不能从针脚端点固定偏移。
      const edge = toX(side < 0 ? l : r);
      s += contact(p, a, px, py) + stub(a, px, py, side, 24);
      s += text((px + edge) / 2, py - 10, a.pin, 14, symbolInk, "middle", 500, Math.max(10, Math.abs(px - edge) - 4));
      if (pinName(a)) {
        s += text(edge - side * 9, py, pinName(a), 13, ink, side < 0 ? "start" : "end", 500, nameWidth);
      }
    }
    return { s: part(p, [low - 3, y, high + 3, toY(b) + 4], s), y: toY(b) + 27 };
  }
  function namedLayout(rows) {
    let s = "";
    const large = rows.filter((p) => !axial(p)).sort((a, b) => b.pads.length - a.pads.length);
    const small = rows.filter(axial);
    // 竖屏缩短非直连行，保留可配对的横向连线。
    const portrait = svg.clientWidth > 0 && svg.clientWidth < 560 &&
      (root.clientHeight || svg.clientHeight) > svg.clientWidth * 0.85;
    const dense = large.some((p) => p.pads.length > 20);
    const perRow = dense || portrait || large.length < 2 ? 1 : 2;
    const nCols = Math.min(portrait ? 3 : 6, Math.max(1, small.length));
    width = Math.max(
      600,
      Math.min(perRow, large.length) * 610,
      nCols * 181,
      dense ? 820 : 0,
    );
    let y = 16;
    const linked =
      large.length === 1
        ? nativeSmall(large[0], y)
        : large.length === 2 && !dense && linkedPair(large[0], large[1], y, portrait);
    if (linked) {
      s += linked.s;
      y = linked.y;
    } else {
      // 各列独立向下排，避免一侧多脚芯片让另一侧小接口之间留下大块空白。
      const columns = Array(perRow).fill(y);
      for (const p of large) {
        const j = columns.indexOf(Math.min(...columns));
        const y = columns[j];
        const x = (width * (j + 0.5)) / perRow,
          pins = [...p.pads].sort(numberSort);
        const count = Math.ceil(pins.length / 2),
          gap = pins.length > 20 ? 20 : 31;
        // 接插件可能使用组合脚号，延长两侧引脚并等量收窄本体，保持网标不越界。
        const lead = Math.min(62, Math.max(34, ...pins.map((a) => length(a.pin, 14) + 6)));
        const w = Math.min(width / perRow - 272 - 2 * lead, p.pads.length > 20 ? 480 : 348),
          top = y + 60,
          high = Math.max(62, count * gap + 16);
        let b = rect(x - w / 2, top, w, high, symbolInk, bodyFill, 2, 1.9);
        b +=
          text(x, y + 13, p.ref, 19, refInk, "middle", 700, w) +
          text(x, y + 36, partName(p), 16, ink, "middle", 500, w);
        if (!pins.length) b += text(x, top + high / 2, "缺少引脚数据", 15, soft);
        pins.forEach((a, k) => {
          const side = k < count ? -1 : 1,
            row = k < count ? k : pins.length - k - 1;
          const edge = x + (side * w) / 2,
            cy = top + 8 + gap * (row + 0.5),
            end = edge + side * lead;
          b += "<g><title>" + esc(info(p, a)) + "</title>" + path("M" + edge + " " + cy + "H" + end, symbolInk);
          b += text(
            edge - side * 10,
            cy,
            pinName(a) || a.pin,
            15,
            ink,
            side < 0 ? "start" : "end",
            500,
            w / 2 - 18,
          );
          b +=
            contact(p, a, end, cy) +
            text((edge + end) / 2, cy - 9, a.pin, 14, symbolInk, "middle", 500, lead - 5) +
            stub(a, end, cy, side, 6) +
            "</g>";
        });
        s += part(p, [x - w / 2 - 4, y - 2, x + w / 2 + 4, top + high + 4], b);
        columns[j] += high + 87;
      }
      y = Math.max(...columns);
    }
    if (small.length && large.length) {
      s += path("M26 " + y + "H" + (width - 26), "#d0deec", 1.4, 'stroke-dasharray="5 6"');
      y += 12;
    }
    const out = banks(small, y);
    height = out.y + 4;
    return s + out.s;
  }
  // 以原生符号的基线坐标匹配图框，手动移动的草稿不会让器件跳到另一个阅读分区。
  function pageSections({ view, parts }) {
    const frames = (view.frames || [])
      .map(([l, b, r, t]) => ({ l, b, r, t, area: (r - l) * (t - b), labels: [] }))
      .filter((f) => f.r > f.l && f.t > f.b)
      .sort((a, b) => a.area - b.area);
    const at = (x, y) => frames.find((f) => x >= f.l && x <= f.r && y >= f.b && y <= f.t);
    const pageLabels = [];
    for (const label of view.labels || []) {
      if (!String(label.text || "").trim()) continue;
      (at(label.x, label.y)?.labels || pageLabels).push(label);
    }
    const locations = parts.map((p) => {
      const origin = p.base || p;
      const [l, b, r, t] = p.box;
      return at(origin.x, origin.y) || at((l + r) / 2, (t + b) / 2);
    });
    // 原图只有一个外框时，保留原有逻辑模块。多个有效分区可以拆开同名模块。
    const split = new Set(locations).size > 1;
    const groups = new Map();
    parts.forEach((p, i) => {
      const frame = locations[i], key = (split && frame) || p.module || view.name;
      if (!groups.has(key)) groups.set(key, { frame, rows: [] });
      groups.get(key).rows.push(p);
    });
    const names = new Set();
    const sections = [];
    const ordered = [...groups.values()].sort((a,b) =>
      (b.frame?.t ?? -Infinity) - (a.frame?.t ?? -Infinity) || (a.frame?.l ?? 0) - (b.frame?.l ?? 0));
    for (const { frame, rows } of ordered) {
      if (frame) rows.sort((a,b) => (b.base||b).y - (a.base||a).y || (a.base||a).x - (b.base||b).x);
      const fallback = rows[0].module || view.name || "原理图";
      const labels = frame && (split || groups.size === 1) ? frame.labels : groups.size === 1 ? pageLabels : [];
      labels.sort((a, b) => b.y - a.y || a.x - b.x);
      const titleLabel = labels.find((l) => l.text === fallback) ||
        (labels.length > 1 || labels[0]?.size >= 14 ? labels[0] : undefined);
      const title = String(titleLabel?.text || fallback).trim();
      const note = [...new Set(labels.filter((l) => l !== titleLabel).map((l) => String(l.text).trim()))].join("  ·  ");
      let name = title;
      for (let n = 2; names.has(name) || name === "整页"; n++) name = title + " (" + n + ")";
      names.add(name);
      sections.push({ name, title, note, rows });
    }
    return sections;
  }
  // 缺少原生说明时，只摘录真实参数和脚号对应的网名，避免给器件猜测功能。
  function readingNote(rows) {
    const rank = (p) => p.pads.filter((a) => a.net && pinName(a)).length;
    const primary = [...rows].sort((a, b) => rank(b) - rank(a) || b.pads.length - a.pads.length)[0];
    const pins = primary.pads.filter((a) => a.net).sort(numberSort);
    const device = [primary.ref, partName(primary)].filter(Boolean).join("  ");
    const contacts = pins.slice(0, 4).map((a) => (a.pin ? a.pin + " 脚 " : "") + a.net);
    if (contacts.length) return device + "   ·   " + contacts.join("，") + (pins.length > 4 ? " …" : "");
    return rows.slice(0, 3).map((p) => [p.ref, partName(p)].filter(Boolean).join("  ")).join("   ·   ");
  }
  // 图签按可用宽度换行，不挤扁字形。过长时保留悬停全文和原图说明。
  function captionLines(value, limit, size, weight, count) {
    const lines = [];
    let rest = String(value);
    while (length(rest, size, weight) > limit) {
      const last = lines.length === count - 1;
      const chars = Array.from(rest);
      let lo = 0, hi = chars.length;
      const space = limit - (last ? length("…", size, weight) : 0);
      while (lo + 1 < hi) {
        const mid = Math.floor((lo + hi) / 2);
        if (length(chars.slice(0, mid).join(""), size, weight) <= space) lo = mid;
        else hi = mid;
      }
      if (last || !lo) return [...lines, chars.slice(0, lo).join("") + "…"];
      // 尽量不拆开英文型号、网名和单位。
      let cut = lo;
      while (cut > lo * 0.6 && /[\w./+-]/.test(chars[cut]) && /[\w./+-]/.test(chars[cut - 1])) cut--;
      if (cut <= lo * 0.6) cut = lo;
      if (cut > 1 && /[，、。；：）]/.test(chars[cut])) cut--;
      lines.push(chars.slice(0, cut).join(""));
      rest = chars.slice(cut).join("");
    }
    return [...lines, rest];
  }
  function sunrise(x, y) {
    return (
      '<g transform="translate(' + x + " " + y + ')" aria-hidden="true">' +
      '<path d="M-7 3a7 7 0 0 1 14 0Z" fill="#ffb544"/>' +
      path("M-10 3H10M-6 7H6", "#2467ca", 1.8) +
      path("M0 -10v2M-8 -7l1.5 1.5M8 -7L6.5 -5.5", "#dc870f", 1.65) +
      "</g>"
    );
  }
  // 先在屏幕上为图签和分区索引预留高度，再按图面比例等比缩放。器件与框选共用同一坐标系。
  function frameDiagram(drawing, group, sections) {
    const whole = !group.name;
    const active = sections.filter((section) => section.rows.some((p) => data.ids.includes(p.id)));
    const heading = whole && active.length === 1 ? active[0] : group;
    const note = heading.note || readingNote(heading.rows);
    const vw = svg.clientWidth || 760, vh = svg.clientHeight || 410;
    const compact = vw < 540 || vh < 360;
    const margin = compact ? 6 : 11, pad = compact ? 5 : 9;
    const w = Math.min(Math.max(200, vw - 2 * margin), Math.max(640, (width * (vh - 46)) / height + 2 * pad));
    const titleSize = compact ? 15 : 17, noteSize = compact ? 12.5 : 13.5;
    const side = compact ? 10 : 15, tx = side + 30;
    const titleWidth = length(heading.title, titleSize, 700);
    const inline = tx + titleWidth + 28 + length(note, noteSize) + side <= w;
    const nx = inline ? tx + titleWidth + 28 : side;
    const title = captionLines(heading.title, w - tx - side, titleSize, 700, 1)[0];
    const notes = captionLines(note, w - nx - side, noteSize, 500, vh < 250 ? 1 : 2);
    const head = (compact ? 34 : 40) + (inline ? 0 : notes.length * 18);
    const maxCols = Math.max(2, Math.floor(w / (compact ? 110 : 148)));
    const indexRows = Math.ceil(sections.length / maxCols);
    const rowHeight = compact ? 29 : 34;
    const indexHeight = whole ? indexRows * rowHeight + 8 : 0;
    const room = Math.max(90, vh - head - indexHeight - 2 * (margin + pad));
    const unit = Math.max(width / (w - 2 * pad), height / room);
    const left = (width - w * unit) / 2;
    const top = -head - pad, base = height / unit + pad, bottom = base + indexHeight;
    paper = {
      w: (w + 2 * margin) * unit,
      h: (bottom - top + 2 * margin) * unit,
      center: [width / 2, ((top + bottom) * unit) / 2],
      viewport: [svg.clientWidth, svg.clientHeight],
    };
    const start = '<g transform="translate(' + left + ' 0) scale(' + unit + ')">';
    let frame = start + '<g class="read-paper"><title>' + esc(heading.title + " · " + note) + "</title>";
    frame += rect(0, top, w, bottom - top, "#b5cee9", "#fff", 8, 1);
    frame += '<path d="M.5 ' + -pad + 'V' + (top + 8) + 'q0 -7.5 7.5 -7.5H' + (w - 8) +
      'q7.5 0 7.5 7.5V' + -pad + 'Z" fill="#eff7ff"/>';
    frame += path("M0 " + -pad + "H" + w, "#cbdff3", 1);
    const ty = top + (compact ? 17 : 20);
    frame += sunrise(side + 10, ty);
    frame += text(tx, ty, title, titleSize, "#123e71", "start", 700);
    if (inline) frame += path("M" + (nx - 14) + " " + (ty - 8) + "v16", "#b5cde8", 1);
    const ny = inline ? ty : ty + 20;
    frame += '<text x="' + nx + '" y="' + ny + '" fill="#375779" font-size="' + noteSize +
      '" font-weight="500" dominant-baseline="central">' +
      notes.map((line, i) => '<tspan x="' + nx + '" y="' + (ny + i * 18) + '">' + esc(line) + "</tspan>").join("") +
      "</text>";
    frame += "</g></g>";
    if (!whole) return frame + drawing;
    // 整页保留跨分区的直连图。下沿按原生图框列出分区，点击后仅展开该区。
    let index = start + path("M0 " + base + "H" + w, "#d8e6f6", 1);
    let row = 0, first = 0, cols = Math.ceil(sections.length / indexRows);
    for (const [i, section] of sections.entries()) {
      if (i === first + cols) {
        row++;
        first = i;
        cols = Math.ceil((sections.length - first) / (indexRows - row));
      }
      const step = (w - 10) / cols;
      const x = (i - first) * step + 7, y = base + row * rowHeight + 6;
      const cw = step - 4, cy = y + (rowHeight - 4) / 2;
      const refs = section.rows.map((p) => p.ref).join("、");
      const selected = active.includes(section);
      const caption = captionLines(section.title, cw - 30, 12.5, 600, 1)[0];
      const refsX = x + length(caption, 12.5, 600) + 16;
      const detail = [section.title, refs, section.note || readingNote(section.rows)].join(" · ");
      index += '<g data-read-section="' + (i + 1) + '" tabindex="0" role="button" aria-label="展开' +
        esc(section.name) + '"><title>' + esc(detail) + "</title>";
      index += rect(x, y, cw, rowHeight - 4, selected ? "#9fc5fc" : "#e1ebf8", selected ? "#e2efff" : "#f6faff", 5, 1);
      index += text(x + 8, cy, caption, 12.5, selected ? refInk : "#254c76", "start", 600);
      if (refsX + length(refs, 12) < x + cw - 19) index += text(refsX, cy, refs, 12, "#536e8d", "start");
      index += path("M" + (x + cw - 12) + " " + (cy - 3.5) + "l3.5 3.5 -3.5 3.5", "#4b78a8", 1.45);
      index += "</g>";
    }
    return frame + drawing + index + "</g>";
  }
  function camera() {
    if (root.hidden || !width || !height || !svg.clientWidth || !svg.clientHeight) return;
    // 图面尺寸改变时保持同一个逻辑中心。
    const ratio = svg.clientWidth / Math.max(1, svg.clientHeight);
    const w = Math.max(paper.w, paper.h * ratio) / zoom,
      h = w / ratio;
    svg.setAttribute("viewBox", [center[0] - w / 2, center[1] - h / 2, w, h].join(" "));
    $("zoom").textContent = Math.round(zoom * 100) + "%";
  }
  function fit() {
    if (!paper) return;
    zoom = 1;
    center = paper.center;
    camera();
  }
  function scale(f, at = center) {
    const z = Math.max(0.3, Math.min(10, zoom * f));
    center = at.map((n, i) => n + ((center[i] - n) * zoom) / z);
    zoom = z;
    camera();
  }
  function point(e) {
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(svg.getScreenCTM().inverse());
    return [p.x, p.y];
  }
  function show(d) {
    const fitted = paper?.center === center && zoom === 1;
    data = d;
    if (!data?.parts.length) {
      root.hidden = true;
      boxes = [];
      drag = null;
      return;
    }
    const sections = pageSections(d);
    const allowWhole = (d.view.components?.length ?? d.parts.length) <= 9 && sections.length > 1;
    choices = allowWhole ? [{ name: "", title: d.view.name || "整页", rows: d.parts }, ...sections] : sections;
    const groups = choices.map((g) => g.name || "整页");
    const chosen = sections.filter((g) => g.rows.some((p) => d.ids.includes(p.id)));
    const key = JSON.stringify([d.view.id, d.ids]);
    const changed = !eqNames(groups);
    let reset = page !== d.view.id || root.hidden || changed || !choices.some((g) => g.name === moduleName);
    if (reset) {
      const focus = new URLSearchParams(location.search).get("focus");
      const target = focus && sections.find((g) => g.rows.some((p) => p.ref === focus));
      moduleName = target ? target.name : allowWhole ? "" : (chosen[0] || sections[0]).name;
    }
    if (!reset && key !== selectedKey && moduleName && chosen.length) {
      if (allowWhole && chosen.length > 1) {
        moduleName = "";
        reset = true;
      } else if (!chosen.some((g) => g.name === moduleName)) {
        moduleName = chosen[0].name;
        reset = true;
      }
    }
    selectedKey = key;
    page = d.view.id;
    root.hidden = false;
    if (changed) menu.replaceChildren(...groups.map((n, i) => new Option(n, String(i))));
    const group = choices.find((g) => g.name === moduleName);
    menu.value = String(choices.indexOf(group));
    menu.title = moduleName || "整页";
    menu.hidden = groups.length < 2;
    $("readTitle").hidden = !menu.hidden;
    $("readTitle").textContent = moduleName;
    const rows = group.rows;
    const moved = rows.some((p) => p.base && ["x", "y", "angle"].some((k) => p[k] !== p.base[k]));
    $("readWarning").hidden = !moved;
    const nets = new Map();
    for (const p of rows)
      for (const a of p.pads)
        if (a.net) {
          if (!nets.has(a.net)) nets.set(a.net, []);
          nets.get(a.net).push({ p, a });
        }
    boxes = [];
    const wired = throughLayout(rows) || branchLayout(rows) || (rows.length > 1 && connectedLayout(rows, nets));
    const drawing = wired || namedLayout(rows);
    svg.innerHTML = frameDiagram(drawing, group, sections);
    const counts = [[rows.length, "件"], [nets.size, "个命名网络"]];
    if (sections.length > 1) {
      const ordinal = moduleName ? sections.indexOf(group) + 1 + " / " : "";
      counts.unshift([ordinal + sections.length, "组"]);
    }
    $("readStats").innerHTML = counts.map(([value, label]) =>
      "<span><b>" + value + "</b> " + label + "</span>").join("");
    const count = d.net ? nets.get(d.net)?.length || 0 : 0;
    $("readHint").classList.toggle("tracing", !!d.net);
    $("readHint").textContent = d.net
      ? d.net + (moduleName ? " · 本组 " : " · 整页 ") + count + " 脚 · Esc 取消"
      : wired
        ? "实心点相连 · × 未接 · 点击网名追踪"
        : "按网标查找连接 · × 未接 · 点击网名追踪";
    $("readHint").title = $("readHint").textContent;
    if (reset || fitted) fit();
    else camera();
  }
  function eqNames(groups) {
    return groups.length === menu.options.length && groups.every((n, i) => menu.options[i].textContent === n);
  }
  menu.onchange = () => {
    moduleName = choices[Number(menu.value)].name;
    show(data);
    fit();
    onModule();
  };
  svg.onkeydown = (e) => {
    const section = e.target.closest("[data-read-section]")?.dataset.readSection;
    if (!section || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    menu.value = section;
    menu.onchange();
    menu.focus({ preventScroll: true });
  };
  svg.oncontextmenu = (e) => e.preventDefault();
  svg.onwheel = (e) => {
    e.preventDefault();
    if (!drag) scale(e.deltaY < 0 ? 1.16 : 1 / 1.16, point(e));
  };
  svg.onpointerdown = (e) => {
    if (!data || drag) return;
    e.preventDefault();
    svg.setPointerCapture(e.pointerId);
    const a = e.target.closest("[data-trace]"),
      u = e.target.closest("[data-u]");
    drag = {
      ptr: e.pointerId,
      section: e.target.closest("[data-read-section]")?.dataset.readSection,
      part: u?.dataset.u,
      net: a?.dataset.trace,
      base: e.shiftKey || e.ctrlKey || e.metaKey ? data.ids : [],
      start: point(e),
      sx: e.clientX,
      sy: e.clientY,
      center,
      ratio: svg.getScreenCTM().a,
      pan: e.button !== 0 || e.altKey,
    };
  };
  svg.onpointermove = (e) => {
    if (!drag || drag.ptr !== e.pointerId) return;
    const dx = e.clientX - drag.sx,
      dy = e.clientY - drag.sy;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    drag.moved = true;
    if (drag.pan) {
      center = [drag.center[0] - dx / drag.ratio, drag.center[1] - dy / drag.ratio];
      camera();
      return;
    }
    const [x, y] = point(e),
      [a, b] = drag.start;
    $("readBox")?.remove();
    drag.box = [Math.min(x, a), Math.min(y, b), Math.max(x, a), Math.max(y, b)];
    drag.crossing = x < a;
    svg.insertAdjacentHTML(
      "beforeend",
      '<g id="readBox">' +
        rect(drag.box[0], drag.box[1], Math.abs(x - a), Math.abs(y - b), "#1560ed", "#246dea1c") +
        "</g>",
    );
  };
  svg.onpointercancel = () => {
    drag = null;
    $("readBox")?.remove();
  };
  svg.onpointerup = (e) => {
    if (!drag || drag.ptr !== e.pointerId) return;
    const { part, net, pan, box, base, crossing, section } = drag;
    svg.onpointercancel();
    if (pan) return;
    if (box) {
      const [x, y, r, b] = box;
      const ids = boxes
        .filter(({ b: [l, t, u, v] }) =>
          crossing ? l <= r && u >= x && t <= b && v >= y : l >= x && t >= y && u <= r && v <= b,
        )
        .map((p) => p.id);
      select([...new Set([...base, ...ids])]);
      return;
    }
    if (section) {
      menu.value = section;
      return menu.onchange();
    }
    if (net) return trace(net);
    if (part) return select(base.includes(part) ? base.filter((id) => id !== part) : [...base, part]);
    if (data.net) trace(data.net);
    else select([]);
  };
  new ResizeObserver(() => {
    if (!paper || root.hidden) return;
    const [w, h] = paper.viewport;
    if (w !== svg.clientWidth || h !== svg.clientHeight) show(data);
    else camera();
  }).observe(svg);
  return {
    show,
    fit,
    scale,
    get module() {
      return moduleName;
    },
    get ids() {
      return boxes.map((p) => p.id);
    },
    get dragging() {
      return !!drag;
    },
  };
}
