"use strict";

// 仅读取本轮复试结果。是否进入提案仍由选稿逻辑决定，对照页只展示本机已有证据。
function renderRouteDiagnostics(route, esc) {
  const feedback = route?.feedback;
  const rows = values => Array.isArray(values) ? values.filter(v => v && typeof v === "object" && !Array.isArray(v)) : [];
  const cases = rows(feedback?.comparisons).filter(c => c.name || c.diagnostic || c.reason);
  if (!cases.length || feedback.running || route.status === "running") return "";

  const current = !route.stale && route.status !== "failed";
  const ready = current && [route.id, feedback.job].every(v => typeof v === "string" && v.trim());
  const link = ready ? `<a target="_blank" rel="noopener" href="/api/routing/comparison?${esc(
    new URLSearchParams({ route: route.id, job: feedback.job }).toString()
  )}">打开试布对照图 ↗</a>` : "";
  const names = values => Array.isArray(values) ? values.filter(v => typeof v === "string" && v) : [];
  const fmt = value => Number.isFinite(value) ? String(+value.toFixed(3)) : "待核";
  const delta = (value, upIsGood = false, unit = "") => {
    if (!Number.isFinite(value)) return "待核";
    if (!value) return "持平";
    const tone = (value > 0) === upIsGood ? "gain" : "loss";
    return `<b class="rc-${tone}">${value > 0 ? "+" : ""}${fmt(value)}${unit}</b>`;
  };
  const diff = (a, b) => Number.isFinite(a) && Number.isFinite(b) ? b - a : null;
  const row = (name, a, b, change) => `<tr><th scope="row">${name}</th><td>${a}</td><td>${b}</td><td>${change}</td></tr>`;
  function metrics(d) {
    const a = d.before, b = d.after;
    const count = (name, key) => row(name, fmt(a[key]), fmt(b[key]), delta(diff(a[key], b[key])));
    const ratio = r => fmt(r.connected) + " / " + fmt(r.total);
    const common = d.common_nets > 0 && Number.isInteger(d.common_nets)
      ? `<tr class="rc-sub"><th colspan="4">两案共同已通的 ${d.common_nets} 个多端网</th></tr>
        ${row("线长 mm", fmt(a.common_mm), fmt(b.common_mm), delta(d.common_delta_mm))}
        ${row("过孔", fmt(a.common_vias), fmt(b.common_vias), delta(d.common_delta_vias))}`
      : `<tr class="rc-sub"><th colspan="4">${d.common_nets === 0 ? "没有共同已通的多端网" : "共同已通网络待核"}，不比较线长和过孔</th></tr>`;
    return `<table aria-label="布局复试前后对比">
      <thead><tr><th scope="col">整板</th><th scope="col">原布局</th><th scope="col">候选</th><th scope="col">变化</th></tr></thead>
      <tbody>${row("已通网络", ratio(a), ratio(b), delta(diff(a.connected, b.connected), true))}
      ${count("最少补接次数", "missing_links")}${count("几何冲突", "violations")}${common}</tbody></table>`;
  }

  function signals(d) {
    // 某一网可能线长减少但过孔增加。单列取舍，避免同一网重复列为改善和退化。
    const better = new Set(names(d.watch_gains)), worse = new Set(names(d.watch_losses));
    const groups = [
      ["补通", d.restored, "gain"], ["新增未通", d.lost, "loss"],
      ["重点网改善", [...better].filter(net => !worse.has(net)), "gain"],
      ["重点网退化", [...worse].filter(net => !better.has(net)), "loss"],
      ["有得有失", [...better].filter(net => worse.has(net)), "mixed"],
    ];
    return groups.map(([label, values, tone]) => {
      const nets = names(values);
      if (!nets.length) return "";
      const text = nets.length <= 4 ? esc(nets.join("、"))
        : `<details><summary>${esc(nets.slice(0,3).join("、"))} 等 ${nets.length} 个网</summary>${esc(nets.join("、"))}</details>`;
      return `<div class="rc-signals"><b class="rc-${tone}">${label}</b>
        <div>${text}</div></div>`;
    }).join("");
  }

  function changes(d) {
    const list = rows(d.watch_changes);
    const notes = names(d.notes);
    if (!list.length && !notes.length) return "";
    const details = list.map(change => {
      const {net, before_groups:a, after_groups:b, mm, vias, outside_mm:gap} = change;
      const parts = [];
      if (a !== b || a !== 1) parts.push(`焊盘分组 ${fmt(a)} → ${fmt(b)}`);
      if (Number.isFinite(mm) && mm) parts.push(`线长 ${delta(mm, false, " mm")}`);
      if (Number.isFinite(vias) && vias) parts.push(`过孔 ${delta(vias)}`);
      if (Number.isFinite(gap) && gap) parts.push(`参考面未覆盖 ${delta(gap, false, " mm")}`);
      return `<li><b>${esc(net)}</b>　${parts.join(" · ") || "待核"}</li>`;
    }).join("");
    return `<details class="rc-changes"><summary>${list.length ? "重点网变化 " + list.length + " 项" : ""}${list.length && notes.length ? " · " : ""}${notes.length ? "复核说明 " + notes.length + " 条" : ""}</summary>
      ${details ? `<ul>${details}</ul>` : ""}
      ${notes.map(note => `<div class="rc-note">${esc(note)}</div>`).join("")}</details>`;
  }

  function assessment(c) {
    const d = c.diagnostic;
    const comparable = d?.comparable === true && d.before && d.after;
    const eligible = current && comparable && c.eligible === true && !d.preview_only;
    const badge = !current ? "历史记录" : !comparable ? "无法比较" :
      eligible ? "可入选" : d.preview_only ? "仅供预览" : "不采纳";
    return {comparable, eligible, badge};
  }
  function candidate(c, i) {
    const d = c.diagnostic;
    const {comparable, eligible, badge} = assessment(c);
    const refs = names(c.refs);
    return `<article class="rc-case">
      <div class="rc-title"><b>${esc(c.name || "候选 " + (i + 1))}</b>
        <span class="rc-badge${eligible ? " rc-eligible" : ""}">${badge}</span></div>
      ${refs.length ? `<small>调整器件　${esc(refs.join("、"))}</small>` : ""}
      ${c.reason ? `<div class="rc-reason">${esc(c.reason)}</div>` : ""}
      ${comparable ? metrics(d) + signals(d) + changes(d)
        : names(d?.notes).map(note => `<div class="rc-note">${esc(note)}</div>`).join("")}
    </article>`;
  }

  function nutshell(c, comparable, eligible) {
    const reason = String(c.reason || "");
    const d = c.diagnostic;
    if (comparable) {
      const after = d.after;
      if (after.total > after.connected) return "还有 " + (after.total - after.connected) + " 个网未通";
      if (after.violations > 0) return "几何冲突 " + after.violations + " 处";
      if (after.stalled) return "试布停滞，需复核";
      if (eligible) {
        const changes = [];
        const mm = d.common_delta_mm, vias = d.common_delta_vias;
        if (d.restored?.length) changes.push("补通 " + d.restored.length + " 个网");
        if (mm < 0) changes.push("共同已通网缩短 " + fmt(-mm) + " mm");
        if (vias < 0) changes.push("减少 " + fmt(-vias) + " 个过孔");
        if (changes.length) return changes.slice(0,2).join("，");
      }
      // 全通仍可能因布局风险或重点网退化落选。只提取原选稿原因中已有的结论。
      const risks = ["新增布局风险","重点网退化","开窗投影增加"].filter(s => reason.includes(s));
      if (risks.length) {
        if (risks.length === 1 && risks[0] === "开窗投影增加")
          return reason.split(/[，。]/).find(text => text.includes(risks[0]));
        return risks.slice(0,2).join("，");
      }
    }
    return reason.split(/[，。]/)[0] || (comparable ? "待复核" : "缺少同条件复试证据");
  }

  const eligible = cases.some(c => assessment(c).eligible);
  const title = !current ? "历史复试结果" : route.proposalPending ? "布局提案待确认" :
    eligible ? "有候选达到入选条件" : cases.every(c => c.eligible === false) ? "保留当前草稿" : "复试结果待核";
  const brief = cases.map((c,i) => {
    const {comparable, eligible, badge} = assessment(c);
    const after = c.diagnostic?.after;
    const ratio = comparable ? fmt(after.connected) + " / " + fmt(after.total) : "";
    const name = esc(c.name || "候选 " + (i+1));
    const why = esc(nutshell(c, comparable, eligible));
    return `<div class="rc-brief"><b title="${name}">${name}</b><span>${ratio}</span>
      <span class="rc-badge${eligible ? " rc-eligible" : ""}">${badge}</span>
      <div title="${why}">${why}</div></div>`;
  }).join("");
  const original = [route.connected, route.total].every(Number.isFinite)
    ? "原布局已通 " + route.connected + " / " + route.total + " 个网" : "";
  const warning = route.status === "warning" ? route.layout?.length ? "布局待核" : "试布待核" : "";
  const guide = route.proposalPending && current ? "确认后才更新草稿" : "";
  return `<section class="route-diagnostics" aria-label="布局复试对比">
    <div class="rc-title"><b class="rc-outcome">${title}</b>${link}</div>
    <div class="rc-context">${[original, warning, guide].filter(Boolean).join(" · ")}</div>
    ${brief}
    <details id="routeEvidence"><summary>对比依据 · ${cases.length} 个候选</summary>
      ${cases.map(candidate).join("")}
      ${feedback.summary ? `<details class="rc-changes"><summary>复试记录原文</summary>${esc(feedback.summary)}</details>` : ""}
    </details>
  </section>`;
}

