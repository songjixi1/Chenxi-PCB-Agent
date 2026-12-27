"use strict";

// 电源域和支路仅取本机审查结果。投影使用当前 PCB 焊盘，不改选区、草稿、视角或真实铜层。
function createPowerPanel({ $, esc, redraw, getState, getView, locate, padXY, getMilPerPixel }) {
  const palette = ["#ffd364", "#42eaff", "#ff93de", "#80ef99", "#c9adff", "#ff9762", "#adf8eb"];
  const color = i => palette[i % palette.length];
  const t = typeof createTerritories === "function" ? createTerritories() : null;
  let showMap = true;
  function mapData(mirrored = false) {
    return t?.build({view:getView(), domains:getState().power?.domains || [], selected, color,
      padXY, surface:$("surface")?.value || "", px:getMilPerPixel(), mirrored,
      zones:getState().zones || []});
  }
  function territory(mirrored, boxes) {
    if (!visible() || !showMap || $("surface")?.value?.startsWith("Inner")) return "";
    const map = mapData(mirrored);
    if (map?.boxes) boxes?.push(...map.boxes);
    return map?.svg || "";
  }
  function snapshot() {
    // 模型读取当前草稿整板。对比预览、当前页面、选域和单面筛选均不改变统计。
    const state = getState();
    if (!state || !t) return null;
    const view = state.views?.find(v => v.id === "pcb") || getView();
    const domains = state.power?.domains || [];
    if (view?.id !== "pcb" || !domains.length) return null;
    const { cells, blocked, contested, pitch_mm, counts } = t.build({
      view, domains, padXY, surface:"", zones:state.zones || [],
    });
    if (!pitch_mm || !counts.length) return null;
    return { cells, blocked, contested, pitch_mm,
      counts:counts.map(({net, cells, seeds, contested}) => ({net, cells, seeds, contested})) };
  }
  const buttons = () => $("powerToggle");
  let active = false, scope = "", selected = "", branch = "";
  const expanded = new Set();
  const visible = () => active && !buttons()?.hidden && getView()?.id === "pcb";
  const idOf = (domain, path) => JSON.stringify([domain.net, path.supply, path.returning]);
  const moved = part => part.base && ["x", "y", "angle", "side"].some(k => part.base[k] !== part[k]);
  const shownPin = ({part, pad}, surface) => !surface || surface === part.side ||
    (pad.through && !surface.startsWith("Inner"));
  const row = (text, warn = false) => `<p class="${warn ? "pw-risk" : ""}">${esc(text)}</p>`;
  const finite = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite);
  const num = n => Number.isFinite(n) ? String(+n.toFixed(3)) : "待核";

  function current() {
    const state = getState();
    const power = state.power || {};
    const domains = power.domains || [];
    const selectedIndex = domains.findIndex(d => d.net === selected);
    const parts = getView().components;
    const byRef = new Map(parts.map(p => [p.ref, p]));
    const pins = new Map(), membership = new Map(), members = [], paths = [];
    // 一个引脚可能对应多个焊盘，保留所有位置，避免任意取其中一个绘制支路。
    for (const part of parts) for (const pad of part.pads || []) {
      const point = padXY(part, pad);
      if (!finite(point)) continue;
      const name = part.ref + "." + pad.pin;
      if (!pins.has(name)) pins.set(name, []);
      pins.get(name).push({ part, pad, point });
    }
    domains.forEach((domain, i) => {
      const chosen = selectedIndex < 0 || selectedIndex === i;
      for (const item of domain.members || []) {
        const part = byRef.get(item.ref);
        if (part) {
          if (!membership.has(part)) membership.set(part, new Set());
          membership.get(part).add(i);
        }
        if (!chosen) continue;
        const net = item.role === "转换开关脚" ? domain.switch_net : domain.net;
        const contacts = (item.pins || []).flatMap(number => {
          const id = String(number);
          return pins.get(item.ref + "." + id) || (id.startsWith(item.ref + ".") && pins.get(id)) || [];
        }).filter(p => net && p.part === part && p.pad.net === net);
        members.push({ item, part, domain, i, contacts });
      }
      if (chosen) for (const path of domain.branches || []) {
        paths.push({ domain, path, id:idOf(domain, path), i });
      }
    });
    const focus = paths.find(p => p.id === branch);
    const resolve = (names, net) => (names || []).map(n => {
      const hits = (pins.get(n) || []).filter(hit => hit.pad.net === net);
      return hits.length === 1 ? hits[0] : null;
    });
    const supply = focus ? resolve(focus.path.supply, focus.domain.net) : [];
    const returning = focus ? resolve(focus.path.returning, focus.domain.ground) : [];
    return { state, power, domains, selectedIndex, parts, byRef, pins, membership, members, paths, focus, supply, returning };
  }

  function overlay(gaps = []) {
    if (!visible()) return "";
    const {members, membership, supply, returning, focus, selectedIndex} = current();
    const surface = $("surface")?.value;
    const shown = part => !surface || surface === part.side;
    const px = Math.max(.001, getMilPerPixel() || 1);
    let shapes = "";
    const point = ([x, y]) => x + "," + -y;
    const projected = selected || focus?.domain.net;
    for (const seg of gaps) {
      if ((surface && seg.layer !== surface) || (projected && seg.net !== projected)) continue;
      const unit = getView().unit === "mil" ? 1 / .0254 : 1;
      const points = seg.points.map(([x,y])=> point([x * unit, y * unit])).join(" ");
      shapes += `<polyline class="reference-gap" points="${points}" stroke="#ff4498" stroke-width="${5*px}" stroke-opacity=".9"/>`;
    }
    function ring(hit, stroke, r) {
      const [x, y] = hit.point;
      return `<circle cx="${x}" cy="${-y}" r="${r}" stroke="${stroke}" stroke-width="${1.8*px}"/>`;
    }
    // 跨域器件用交错边框表达，保留焊盘、网名和器件本体可见。
    for (const [part, indices] of membership) {
      if (indices.size < 2 || !shown(part) || !part.box ||
          (selectedIndex >= 0 && !indices.has(selectedIndex))) continue;
      const [x, y, r, t] = part.box;
      const corners = [[x,y],[x,t],[r,t],[r,y]].map(([x,y]) => padXY(part, {x,y}));
      if (!corners.every(finite)) continue;
      const coords = corners.map(point).join(" ");
      [...indices].forEach((i,k) => {
        shapes += `<polygon points="${coords}" stroke="${color(i)}" stroke-width="${2*px}" stroke-dasharray="${5*px} ${5*px*(indices.size-1)}" stroke-dashoffset="${-5*px*k}"/>`;
      });
    }
    for (const {contacts, i} of members) for (const hit of contacts) {
      if (!shownPin(hit, surface)) continue;
      if (hit.pad.drill_shape && hit.pad.copper_ring?.length >= 3) {
        const outline = hit.pad.copper_ring.map(([x,y]) => point(padXY(hit.part, {x,y}))).join(" ");
        shapes += `<polygon points="${outline}" stroke="${color(i)}" stroke-width="${1.8*px}"/>`;
      } else shapes += ring(hit, color(i), Math.max(3*px, .58*Math.min(hit.pad.w || 0, hit.pad.h || 0)));
    }
    function project(hits, stroke, dash) {
      if (hits.length < 2 || hits.some(h => !h || !shownPin(h, surface))) return;
      const points = hits.map(h => point(h.point)).join(" ");
      shapes += `<polyline points="${points}" stroke="${stroke}" stroke-width="${2.1*px}" stroke-dasharray="${dash*px} ${4*px}"/>`;
      for (const hit of hits) shapes += ring(hit, stroke, 6*px);
    }
    if (focus) {
      project(supply, color(focus.i), 7);
      project(returning, "#f6fcff", 1);
    }
    return `<g class="passive" fill="none" stroke-linecap="round" pointer-events="none">${shapes}</g>`;
  }

  function details(key, title, body, warn = false) {
    return `<details data-pw-key="${key}" ${expanded.has(key) ? "open" : ""}><summary class="${warn ? "pw-risk" : ""}">${esc(title)}</summary>${body}</details>`;
  }

  function trial(data, guide) {
    const {state, domains, selectedIndex, focus} = data;
    const route = state.routing;
    const valid = route && !route.stale && route.revision === state.revision && ["done","warning"].includes(route.status);
    const stack = state.stackup || (valid && route.stackup);
    const four = stack?.count === 4;
    const caution = four ? row("L4 无相邻地参考面，请复核回流。",true) : "";
    if (four) guide.push(row("L1 / L4 走信号和短引出，L2 为 GND 整面，L3 走电源线。L4 全程计入未覆盖。"));
    if (!valid) return caution + row(route ? "本版暂无有效试布，回流待核。" : "尚未试布，线宽和回流待核。");
    if (state.stackup?.count && (route.stackup?.count !== state.stackup.count ||
        JSON.stringify(route.stackup.layers || []) !== JSON.stringify(state.stackup.layers || [])))
      return caution + row("试布记录与当前层叠不匹配，需重新试布。",true);
    const domain = domains[selectedIndex] || focus?.domain;
    const relevant = n => !domain || n === domain.net;
    const widths = (route.widths || []).filter(w => domain ? relevant(w.net) : domains.some(d => d.net === w.net));
    const pending = widths.filter(w => !w.verified).length;
    const label = domain && widths.length ? num(widths[0].width_mil) + " mil" : "线宽";
    const width = widths.length ? details("width",
      `${label} · ${pending ? (domain ? "载流待核" : pending + " 项待核") : "已核"}`,
      widths.map(w => row(`${w.net} · ${num(w.width_mil)} mil · ${w.verified ? "已核" : "待核"} · ${w.basis || "缺少依据"}`, !w.verified)).join(""),pending > 0)
      : row("线宽记录缺失，载流待核。",true);
    const pour = route.pour;
    if (!pour) return caution + row("暂无同版试铺，地网连通待核。",true) + width;
    const groups = pour.pad_groups || [], split = groups.length > 1;
    if (!four) guide.push(row(stack?.count === 2 ? "两层板的开窗投影取对面地铜。" : "参考层待核。"));
    const status = groups.length ? `${groups.length} 组${split ? " · 存在断组" : ""}` : "分组待核";
    let warning = "";
    if (domain && !domain.ground) warning = "参考地未确认，回流待核。";
    else if (domain && domain.ground !== pour.net) warning = `参考地 ${domain.ground} 未按此铜面核验。`;
    const gaps = (pour.reference_gaps || []).filter(g => relevant(g.net))
      .sort((a,b) => b.outside_mm - a.outside_mm);
    if (!gaps.length && !warning) warning = "暂无对应投影，回流待核。";
    const headline = !warning && !domain && gaps[0]?.outside_mm > 0 ? "最大回流投影缺口" : "回流投影";
    const header = `<div class="pw-heading"><strong>${headline}</strong><span class="${groups.length!==1?"pw-risk":""}">${esc(pour.net || "地网")} · ${status}</span></div>`;
    if (warning) return header + row(warning,true) + caution + width;
    guide.push(row("试布线路上的玫红段表示相邻地铜未覆盖的投影，不能据此确认真实回流。"));
    const text = g => `${g.net} · ${four ? "未覆盖" : "开窗"} ${num(g.outside_mm)} / 投影 ${num(g.projection_mm)} mm`;
    const top = gaps[0];
    // 只允许定位同一版、同网、投影量一致的实测缺口。不依据器件位置猜测。
    const point = route.id && top.outside_mm > 0 && route.handoff?.reference_gaps?.find(g =>
      g.net===top.net && g.outside_mm===top.outside_mm && g.projection_mm===top.projection_mm &&
      finite(g.at_mm) && g.longest_mm > 0 && g.layer);
    if (point) data.gapTarget = point;
    const target = point ? `<button type="button" id="powerGap" title="定位最长连续缺口 · ${esc(point.layer)} · ${num(point.longest_mm)} mm">定位缺口</button>` : "";
    const main = `<div class="pw-gap">${row(text(top), top.outside_mm > 0)}${target}</div>`;
    const rest = gaps.length>1 ? details("gaps",`其他网络 · ${gaps.length-1}`,gaps.slice(1)
      .map(g => row(text(g),g.outside_mm>0)).join("")) : "";
    return header + main + caution + `<div class="pw-extra">${rest}${width}</div>`;
  }

  function risks(domains, warnings) {
    // 同类提醒在首屏合并。未知提醒原样保留，完整证据可展开核对。
    const alerts = [], skipped = [], sources = [], bridges = [];
    for (const w of warnings) {
      if (w.endsWith(" 来源未唯一确定，未推断供电方向")) sources.push(w.split(" 来源未唯一")[0]);
      else if (w.endsWith(" 重号或图板网络不一致，跳过该脚")) skipped.push(w.split(" 重号")[0]);
      else if (w.endsWith("接口地不可当作电机回线")) bridges.push(w);
      else if (w.endsWith("，需核对方向及可能的并供路径")) alerts.push(w.split("，需核对")[0] + " · 并供方向待核");
      else if (!w.startsWith("按基线焊盘中心复核。")) alerts.push(w);
    }
    const inputs = domains.filter(d => d.members?.some(m => m.role === "供电接口候选")).map(d=>d.net);
    if (inputs.length) alerts.unshift(inputs.join("、") + " 输入方向待核");
    if (sources.length) alerts.unshift(sources.join("、") + " 来源未确认");
    if (skipped.length) alerts.push(skipped.join("、") + " 重号或图板网络不一致");
    if (bridges.length) alerts.push(`${bridges.length} 路桥式负载候选，接口地不可当作电机回线`);
    return alerts.length ? `<div class="pw-alerts">${alerts.map(a=>row(a,true)).join("")}</div>` : "";
  }
  const swatch = i => `<i aria-hidden="true" style="--pw-accent:${color(i)}"></i>`;
  function roles(members) {
    const groups = new Map();
    members.forEach(({item, i, part, contacts}, n) => {
      const role = item.role || "角色待核";
      if (!groups.has(role)) groups.set(role, []);
      const title = contacts.length ? "定位供电脚 " + contacts.map(hit => hit.pad.pin).join("、") : "供电脚待核";
      groups.get(role).push(`<button type="button" data-pw-member="${n}" ${!part ? "disabled" : ""}
        title="${esc(title)}">${swatch(i)}${esc(item.ref)}</button>`);
    });
    return [...groups].map(([role, buttons]) =>
      `<div class="pw-chips"><b>${esc(role)}</b>${buttons.join("")}</div>`).join("");
  }

  function togglePanel() {
    active = !active || !$("powerPanel");
    redraw();
  }

  function sync() {
    const root = $("powerPanel"), toggle = buttons();
    if (!root || !toggle) return;
    toggle.onclick = togglePanel;
    toggle.setAttribute("aria-pressed", String(active));
    toggle.classList.toggle("active", active);
    root.hidden = !visible();
    if (root.hidden) return;

    const identity = getState().scope;
    if (scope !== identity) {
      selected = branch = "";
      expanded.clear();
      scope = identity;
    }
    const data = current();
    const {power, domains, selectedIndex, byRef, parts, members, paths, focus, supply, returning} = data;
    const chosen = domains[selectedIndex];
    if (!chosen) selected = "";
    if (!focus) branch = "";
    const hits = [...supply, ...returning].filter(Boolean);
    const path = focus?.path;
    const unknown = power.unknown || [], warnings = power.warnings || [];
    const label = path => (path.supply || []).join(" → ") || "端点待核";
    const obstacles = path?.obstacles || [];
    const description = chosen || focus?.domain;
    const option = (i, name, on) => `<option value="${i}" ${on ? "selected" : ""}>${esc(name)}</option>`;
    const refs = [...new Set(members.map(m => m.item.ref))];
    const hints = [], guide = [];
    if (parts.some(moved)) hints.push(row("位姿已改变，原板障碍需复核。", true));
    if (description?.reason) guide.push(row(description.reason));
    if (focus) {
      hints.push(`<div class="pw-trace">${swatch(focus.i)}供电　${esc(label(path))}
        <br><i style="--pw-accent:white"></i>回流　${esc((path.returning || []).join(" → ") || "待核")}</div>`);
      if (supply.length < 2 || returning.length < 2 || hits.length !== supply.length + returning.length)
        hints.push(row("端点缺失或重号，部分投影已隐藏。", true));
      else if (hits.some(h => !shownPin(h, $("surface")?.value)))
        hints.push(row("单面筛选隐藏了部分端点，点击定位查看两面。"));
      if (path.evidence) guide.push(row("原板 · " + path.evidence));
      if (obstacles.length) hints.push(row("障碍待核 · " + obstacles.join("、"), true));
    }
    const territoryLegend = showMap && domains.length ? mapData()?.legend : "";
    const inner = $("surface")?.value?.startsWith("Inner");
    if (inner) hints.push(row("切至全部层或外层查看占区。"));
    const summary = domains.length ? trial(data,guide) : "";
    if (territoryLegend) guide.push(row("占区按供电脚和可达距离估算。斜纹表示两域代价相差不超过一格。占区不代表实际铜面或载流能力。"));
    if (domains.length) guide.push(row("色环标供电脚，交错边框标跨域器件。长虚线示供电，白点线示回流。均为端点投影。"));
    root.innerHTML = `<h2>电源域与回流${t && domains.length && !inner ? `<button type="button" class="outline" id="toggleMap" aria-pressed="${showMap}">${showMap?"隐藏占区":"显示占区"}</button>` : ""}</h2>
      ${domains.length ? `<select id="powerDomain" aria-label="选择电源域">
        ${option(-1, "全部电源域 · " + domains.length, !chosen)}
        ${domains.map((d,i) => option(i,d.net + " / " + (d.ground || "参考地待核"),chosen === d)).join("")}</select>
        ${territoryLegend || `<div class="pw-chips">${domains.map((d,i) => `<button type="button" data-pw-domain="${i}"
          aria-pressed="${chosen === d}">${swatch(i)}${esc(d.net)}</button>`).join("")}</div>`}
        ${paths.length ? `<div class="pw-line"><select id="powerBranch" aria-label="选择支路">
          ${option(-1,"只看引脚 · " + paths.length + " 条支路",!focus)}
          ${paths.map((p,i) => option(i,(chosen ? "" : p.domain.net + " · ") + label(p.path),focus === p)).join("")}
        </select><button id="powerLocate" type="button" ${hits.length ? "" : "disabled"}>定位</button></div>` :
          row("缺少可识别的支路端点。")}
        ${hints.join("")}
        <div class="pw-trial">${summary}</div>` :
        row("暂无可识别电源域，请先核对电源网与器件引脚。")}
      ${risks(domains,warnings)}
      ${members.length ? details("members","器件角色 · " + refs.length + " 件",roles(members)) : ""}
      ${unknown.length ? details("unknown", "角色待核 · " + unknown.length, row(unknown.join("、"))) : ""}
      ${warnings.length ? details("warnings","完整提醒 · " + warnings.length, warnings.map(w => row(w,true)).join("")) : ""}
      ${guide.length ? details("guide","图例与核对依据",guide.join("")) : ""}`;

    const choose = i => {
      const domain = domains[i];
      selected = domain?.net || "";
      branch = domain?.branches?.length ? idOf(domain, domain.branches[0]) : "";
      redraw();
    };
    const go = (ids, contacts, text, reason) => locate({
      view:"pcb", ids:[...new Set(ids)], pins:contacts.map(h => h.point), text, reason:reason || "",
    });
    if (domains.length) $("powerDomain").onchange = e => choose(+e.target.value);
    if (data.gapTarget) {
      const {net, layer, at_mm, longest_mm} = data.gapTarget;
      const {revision, id} = data.state.routing;
      $("powerGap").onclick = () => {
        const state = getState();
        if (state.scope !== identity || state.revision !== revision || state.routing?.id !== id ||
            state.routing?.stale || !visible()) return;
        const unit = getView().unit === "mil" ? 1 / .0254 : 1;
        if ($("surface")?.value && $("surface").value !== layer) $("surface").value = "";
        locate({view:"pcb",ids:[],pins:[at_mm.map(x=>x*unit)],
          text:`${net} · ${layer} · ${num(longest_mm)} mm`,reason:"最长连续缺口中点，需复核回流"});
      };
    }
    if (t && $("toggleMap")) $("toggleMap").onclick = () => {showMap=!showMap; redraw();};
    for (const el of root.querySelectorAll("[data-territory]"))
      el.onclick = () => choose(chosen && +el.dataset.territory === selectedIndex ? -1 : +el.dataset.territory);
    if (paths.length) {
      $("powerBranch").onchange = e => {
        branch = paths[+e.target.value]?.id || "";
        redraw();
      };
      $("powerLocate").onclick = () => {
        if (!hits.length) return;
        const ids = hits.map(h => h.part.id);
        const contacts = hits.slice();
        for (const ref of obstacles) {
          if (byRef.has(ref)) ids.push(byRef.get(ref).id);
          const pads = data.pins.get(ref);
          if (pads?.length === 1) {
            ids.push(pads[0].part.id);
            contacts.push(pads[0]);
          }
        }
        go(ids, contacts, focus.domain.net + " · " + label(path), [path.evidence,...obstacles].filter(Boolean).join(" · "));
      };
    }
    for (const el of root.querySelectorAll("[data-pw-domain]"))
      el.onclick = () => choose(+el.dataset.pwDomain);
    for (const el of root.querySelectorAll("[data-pw-member]")) {
      const {part, contacts, item, domain} = members[+el.dataset.pwMember];
      if (part) el.onclick = () => go([part.id], contacts, item.ref + " · " + domain.net, item.role);
    }
    for (const el of root.querySelectorAll("details[data-pw-key]")) el.ontoggle = () => {
      if (!el.isConnected) return;
      if (el.open) expanded.add(el.dataset.pwKey);
      else expanded.delete(el.dataset.pwKey);
    };
  }
  // 首次从操作记录切到 PCB 时右侧尚无电源区，顶栏仍应可直接打开。
  if (buttons()) buttons().onclick = togglePanel;
  function railColors(nets) {
    const domains = (getState()?.power?.domains || []).map(d => d.net);
    const ids = [...new Set([...domains,...nets])];
    return new Map(ids.map((name,i) => [name,color(i)]));
  }
  return {sync, overlay, railColors, territory, snapshot};
}
