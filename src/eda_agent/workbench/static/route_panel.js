"use strict";

// 复用工作台对话框。浏览器只提交已登记的标识和当前版本，配置与启动命令始终留在本机。
function createRoutePanel({ $, esc, modal, toast, refresh, getState, canRun, getOverlay, toggleOverlay, getTerritory }) {
  const commands = [
    ["查看列表", "eda-local routers"],
    ["导出源码", "eda-local routers --export-grid my-router"],
    ["新增", "eda-local routers --router local1 --router-config my-router/router.json"],
    ["更新", "eda-local routers --router local1 --router-config my-router/router.json --replace"],
    ["设为默认", "eda-local routers --router local1 --default"],
    ["移除登记", "eda-local routers --router local1 --remove"],
  ];
  const states = { running: "试布中", done: "已完成", warning: "需复核", failed: "失败" };
  const widths = createWidthEditor({$, esc});
  const entered = () => $("modal").open && $("routePanel");
  let route, routers = [], loading = false, pending = false, preferred = "";
  let sendingFeedback = false, savedFeedbackId = "";
  let seconds = 30, grid = 5, groundPlane = true, revision, stackup, via;
  let reportNode, reportHtml = "", reportId;
  const shortVersion = (v) => String(v || "").length > 24 ? String(v).slice(0, 16) + "…" : String(v || "");
  const groundLabel = stack => stack?.count === 4 ? "L2 整面试铺" : stack?.count === 2 ? "双面试铺" : "试铺";
  const stackLabel = stack => stack?.count === 4 ? "四层板" : stack?.count === 2 ? "两层板" : "";
  const layerOrder = stack => JSON.stringify([stack?.count || 0, stack?.layers || []]);
  const reference = stack => stack?.count === 4 ? "L1 / L4 走信号和短引出，L2 为 GND 整面，L3 走电源线。L4 无相邻地参考面，底层全程计入未覆盖，请复核回流。" :
    stack?.count === 2 ? "开窗投影取对面地铜。" : "层叠待核。";

  async function request(payload, url = "/api/routing") {
    const options = payload ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Workbench": "routing" },
      body: JSON.stringify(payload),
    } : {};
    let response, data;
    try {
      response = await fetch(url, {
        ...options, cache: "no-store", signal: AbortSignal.timeout(15000),
      });
      data = await response.json();
    } catch {
      throw Error("未收到本机服务的有效回复，请检查连接并刷新。");
    }
    if (!response.ok || data?.ok === false || !data) throw Error(data?.error || "读取本机布线状态失败");
    return data;
  }

  function problem(text) {
    $("routeError").textContent = text;
    $("routeError").hidden = !text;
  }

  function feedbackStatus() {
    const state = getState();
    const current = state?.routing;
    const f = route?.feedback;
    if (!state || !f || !route.id || !["done", "warning"].includes(route.status) ||
        route.stale || route.revision !== state.revision) return null;
    if (revision !== state.revision || (current && current.id !== route.id))
      return {message:"草稿或试布任务已更新，请刷新后核对。"};
    const saved = f.requested || savedFeedbackId === route.id;
    if (sendingFeedback) return {message:"正在保存优化请求…"};
    if (f.running) return {message:"正在复试布局"};
    if (route.timeout) return {message:"本轮已超时，请延长预算后重新试布。"};
    if (f.summary) return {message:f.summary};
    if (state.proposal) return {message:"已有布局建议，请返回画布查看并处理。"};
    if (saved) return {message:"请求已保存。回原对话说“继续”。", copy:true};
    const cause = canRun();
    if (cause) return {message:cause};
    return {message:"保存反馈后，回原对话说“继续”。", enabled:!loading && !pending};
  }

  function feedbackControls() {
    const status = feedbackStatus();
    const compared = route?.feedback?.comparisons?.length && !route.feedback.running && route.feedback.summary;
    $("routeFeedback").hidden = !status || !!(compared && status.message === route.feedback.summary);
    $("routeOptimize").disabled = !status?.enabled;
    if (!status) return;
    $("routeOptimize").hidden = !("enabled" in status);
    $("routeCopyHandoff").hidden = !status.copy;
    $("routeFeedbackStatus").textContent = status.message === route.feedback.summary && status.message.length > 55
      ? "复试记录较长，请展开试布详情查看。" : status.message;
    const focus = route.feedback.focus;
    const items = Array.isArray(focus) ? focus.slice(0, 2) : [];
    $("routeFocus").innerHTML = items.map(({net, refs, reason}) => {
      const parts = Array.isArray(refs) ? refs.join("、") : "";
      const text = [net, parts, reason].filter(Boolean).join(" · ");
      return `<li title="${esc(text)}"><b>${esc(net)}</b> ${esc([parts, reason].filter(Boolean).join(" · "))}</li>`;
    }).join("");
  }

  function focusDetails(r) {
    const focus = Array.isArray(r.feedback?.focus) ? r.feedback.focus : [];
    const guide = r.handoff && !r.stale ? [
      r.territory?.counts?.length && "电源占区 " + r.territory.counts.length + " 域",
      r.handoff.splits?.length && "断组及代表引脚",
      r.handoff.reference_gaps?.length && "参考面缺口",
      r.handoff.critical?.length && "分层长度和线宽",
      r.trial_notes?.length && "铜层与孔槽",
    ].filter(Boolean) : [];
    if (!focus.length && !guide.length) return "";
    return `<details><summary>布局优化线索${focus.length ? " · " + focus.length + " 项" : ""}</summary>
      ${focus.map(({net,refs,reason}) => `<p>${esc([net, refs?.join("、"), reason].filter(Boolean).join(" · "))}</p>`).join("")}
      ${guide.length ? `<small>模型可读 · ${esc(guide.join(" / "))}</small>` : ""}
      <p>保存优化请求不会在后台调用模型或写入原板。</p></details>`;
  }

  function parameterSummary() {
    const engine = routers.find(r => r.id === $("routeEngine").value);
    const seconds = $("routeSeconds").valueAsNumber, grid = $("routeGrid").valueAsNumber;
    const label = [
      engine?.name,
      Number.isFinite(seconds) && seconds + " 秒",
      Number.isFinite(grid) && grid + " mil",
      $("routeGround").checked ? "GND 试铺" : "逐网走线",
    ].filter(Boolean).join(" · ");
    $("routeSettingsBrief").textContent = label;
  }

  function updateControls() {
    const item = routers.find((r) => r.id === $("routeEngine").value);
    const busy = route?.status === "running" || route?.feedback?.running || sendingFeedback;
    const current = getState()?.stackup;
    const stack = stackup || current;
    const four = stack?.count === 4;
    const changed = stackup && current && layerOrder(stackup) !== layerOrder(current);
    const cause = canRun() || (revision == null || revision !== getState()?.revision || changed ? "草稿版本或层叠已变化，请刷新后重试。" : "");
    const missing = four && item?.engine !== "grid" ? "四层试布仅支持内置 Grid，请检查本机布线器列表。" :
      !routers.length ? "请先登记可用的本机布线器。" :
      !item || item.engine === "unavailable" ? "所选布线器不可用，请检查配置或选择其他布线器。" : "";
    const reason = loading ? "正在读取本机布线器…" : pending ? "正在提交试布请求…" :
      sendingFeedback ? "正在保存优化请求…" :
      busy ? "可以关闭窗口，进度栏会继续更新。" : cause || missing;
    $("routeNote").textContent = reason;
    $("routeNote").hidden = !reason;
    $("routeReload").disabled = loading || pending || sendingFeedback;
    $("routeEngine").disabled = loading || pending || busy || !routers.length;
    $("routeGrid").disabled = $("routeSeconds").disabled = loading || pending || busy;
    if ($("routeVia")) $("routeVia").disabled = loading || pending || busy;
    $("routeGround").disabled = four || loading || pending || busy;
    if (four) $("routeGround").checked = true;
    if ($("widthFields")) $("widthFields").disabled = loading || pending || busy;
    $("routeSubmit").disabled = !!reason;
    $("routeSubmit").textContent = route?.feedback?.running ? "正在复试布局" :
      route?.status === "running" ? "正在试布" : pending ? "提交中…" : route ? "重新试布" : "开始试布";
    $("routeSettingsLabel").textContent = route ? "下次试布设置" : "试布设置";
    const version = item?.version || "";
    $("routeDescription").title = version;
    $("routeDescription").textContent = item
      ? [item.id, version && "版本 " + shortVersion(version), stackLabel(stack), stack?.detail].filter(Boolean).join(" · ")
      : "";
    $("routeGroundLabel").textContent = "GND " + groundLabel(stack);
    $("routeGroundHint").textContent = (four ? "仅支持内置 Grid，需有 GND 多端网。" :
      "仅对精确名为 GND 的多端网试铺，只接同网。") + reference(stack);
    parameterSummary();
    feedbackControls();
    $("routeSubmit").className = getState()?.proposal || (!$("routeFeedback").hidden && !$("routeOptimize").hidden)
      ? "outline" : "primary";
  }

  function comparison(current) {
    const state = getState();
    const events = state?.events || [];
    // 弹窗和主视图独立读取。等两端都拿到同一次试布的终态，再一起显示。
    const latest = events.findLast((e) => e.route)?.route;
    if (!current.id || latest?.id !== current.id || latest.status !== current.status ||
        current.stale || current.revision !== state?.revision ||
        ![current.revision, current.grid_mil, current.seconds].every(Number.isFinite)) return "";
    const map = new Map();
    for (const e of events) {
      const r = e.route;
      if (!r?.router || r.revision !== current.revision || r.grid_mil !== current.grid_mil ||
          r.seconds !== current.seconds || r.ground_plane !== current.ground_plane ||
          (r.via_mil || "24/12") !== (current.via_mil || "24/12") ||
          JSON.stringify(r.sense_taps || {}) !== JSON.stringify(current.sense_taps || {}) ||
          layerOrder(r.stackup) !== layerOrder(current.stackup) ||
          (r.pour?.net || "") !== (current.pour?.net || "") ||
          r.pour?.min_width_mil !== current.pour?.min_width_mil || !widths.comparable(r, current)) continue;
      // 先按登记标识取最后一次，重试失败时不能退回上次成功，也不能因改名而重复计数。
      map.set(r.router, r);
    }
    const rows = [...map.values()].filter((r) => !r.stale && ["done", "warning"].includes(r.status));
    if (rows.length < 2 || !rows.some((r) => r.id === current.id)) return "";
    const number = (v, decimals = 0) => Number.isFinite(v) ? v.toFixed(decimals) : "—";
    const body = rows.map(r => `<tr>
      <td title="${esc([r.router, r.version].filter(Boolean).join(" · "))}">${esc(r.engine)}<br><small>${esc(r.router)}</small></td>
      <td>${number(r.connected)}/${number(r.total)}</td>
      <td>${number(r.length_mm, 2)}</td>
      <td>${number(r.vias)}</td><td>${number(r.elapsed_s, 2)}</td>
      <td>${r.status === "done" ? "完成" : "待核"}</td></tr>`).join("");
    const condition = (stackLabel(current.stackup) ? " · " + stackLabel(current.stackup) : "") +
      (current.pour ? " · GND " + groundLabel(current.stackup) : current.ground_plane ? " · 无可试铺 GND" : " · 逐网走线");
    return `<div id="routeComparison"><b>本版同条件试布</b><small> · ${esc(current.grid_mil)} mil 网格 · ${esc(current.seconds)} 秒预算${condition}</small>
      <table><thead><tr><th>布线器</th><th>连通</th><th>长度 mm</th><th>过孔</th><th>耗时 s</th><th>状态</th></tr></thead>
      <tbody>${body}</tbody></table><small>限同线宽及优先级，每个登记项只看本条件下最近一次试布，失败或运行中不列入。未全通或有冲突时，不能按线长选优。</small></div>`;
  }

  function pourSummary(r) {
    if (!r.pour) {
      if (r.ground_plane) return '<p id="routePour">未找到精确名为 GND 的多端网络，本次未试铺。</p>';
      return r.ground_plane === false ? '<p id="routePour">逐网走线 · 本次未试铺</p>' : "";
    }
    const {net, pad_groups: groups, removed_islands: islands, min_width_mil: width} = r.pour;
    const count = Array.isArray(groups) ? groups.length : null;
    const detail = [
      Number.isFinite(width) && "最小铜宽 " + width + " mil",
      count != null && "焊盘连通组 " + count + " 组",
      Number.isFinite(islands) && "已移除浮岛 " + islands + " 个",
    ].filter(Boolean).join(" · ");
    return `<p id="routePour"><b>${esc(net)} ${groundLabel(r.stackup)}</b> · ${esc(detail)}<br>${reference(r.stackup)}
      ${count > 1 ? '<strong class="rt-warn">存在断组，请复核地网连通性。</strong>' : ""}</p>`;
  }

  function headline(r, stale) {
    let title = r.stage || states[r.status] || "试布待核";
    let text = r.detail || "";
    if (stale) {
      title = "这是旧草稿的试布结果";
      text = "不能叠加到当前画布。请按最新版本重新试布。";
    } else if (r.feedback?.running) {
      title = "正在复试候选布局";
      text = "下方保留原布局的试布依据。";
    } else if (r.status === "done" || r.status === "warning") {
      const count = [r.connected, r.total].every(Number.isFinite) && r.total > 0;
      const missing = count ? r.total - r.connected : r.open?.length;
      title = r.timeout ? "本次试布超时" : missing > 0 ? "还有 " + missing + " 个网未通"
        : count && r.connected === r.total ? r.total + " 个网均已连通" : r.stage || "试布结果待核";
      const warnings = [
        r.issues > 0 && "几何冲突 " + r.issues + " 处",
        r.pour?.pad_groups?.length > 1 && "地网断组",
        r.detail?.includes("停滞") && "试布停滞",
        r.layout?.length && "布局待核",
        (r.corners?.remaining || r.corners?.other) && "走线角度待核",
      ].filter(Boolean);
      const brief = [
        count && missing > 0 && "已通 " + r.connected + " / " + r.total,
        r.timeout ? "请延长时间后重试" : warnings[0],
        missing > 0 && r.open?.length && "未通 " + r.open.slice(0,2).join("、") + (missing > 2 ? " 等" : ""),
      ].filter(Boolean);
      text = brief.join(" · ") || (r.status === "warning" ? text : "");
    }
    return `<div class="rt-row"><b class="rt-outcome">${esc(title)}</b>
      <span class="rt-badge">${stale ? "旧版本" : r.feedback?.running ? "复试中" : esc(states[r.status] || "待核")}</span></div>
      ${text ? `<div class="rt-brief">${esc(text)}</div>` : ""}`;
  }

  function sync(next) {
    route = next;
    if (!entered()) return;
    updateControls();
    const summary = $("routeResult");
    summary.hidden = !route;
    if (!route) return;
    const state = getState();
    const stale = route.stale || (route.revision != null && route.revision !== state?.revision);
    const finished = route.status === "done" || route.status === "warning";
    const proposal = state?.proposal;
    const proposalPending = Boolean(!stale && route.id && proposal?.route_id === route.id &&
      route.feedback?.job && proposal.trial?.id === route.feedback.job && proposal.base_revision === route.revision);
    $("routeClose").className = proposalPending ? "primary" : "outline";
    $("routeClose").textContent = proposalPending ? "回画布查看提案" : "返回画布";
    $("routeOverlayLabel").textContent = proposalPending ? "显示原布局试布线路" : "显示试布线路";
    const diagnostics = finished && typeof renderRouteDiagnostics === "function"
      ? renderRouteDiagnostics({...route, stale, proposalPending}, esc) : "";
    const source = [route.engine, route.router, route.version && "版本 " + shortVersion(route.version), stackLabel(route.stackup),
      route.revision != null && "草稿 v" + route.revision]
      .filter(Boolean).join(" · ");
    const metrics = [
      ["连通网络", [route.connected, route.total].every(Number.isFinite) ? route.connected + " / " + route.total : null],
      ["走线长度", Number.isFinite(route.length_mm) ? Number(route.length_mm.toFixed(2)) + " mm" : null],
      ["过孔", route.vias],
      ["布线几何冲突", route.issues],
    ].filter(([,value]) => value != null);
    const list = Array.isArray(route.open) ? route.open : [];
    const badge = states[route.status] || "待核";
    const result = `${diagnostics && !stale ? diagnostics : headline(route, stale)}
      <details id="routeFacts"><summary>${diagnostics && !stale ? "原布局试布详情" : "试布详情"}${stackLabel(route.stackup) ? " · " + stackLabel(route.stackup) : ""}</summary>
      <div class="rt-facts"><div class="rt-row"><b>${esc(source || "本次试布")}</b>
        <span class="rt-badge">${esc(badge)}${stale ? " · 旧版" : ""}</span></div>
      ${finished && [route.grid_mil, route.seconds].every(Number.isFinite) ?
        `<small>本次使用 ${route.grid_mil} mil 网格 · ${route.seconds} 秒预算 · 过孔 ${esc(route.via_mil || "24/12")} mil${route.via_mil && route.via_mil !== "24/12" ? " · 孔径及载流待核" : ""}</small>` : ""}
      ${route.stage && route.stage !== badge ? `<strong>${esc(route.stage)}</strong>` : ""}
      ${route.detail ? `<p>${esc(route.detail)}</p>` : ""}
      ${metrics.length ? `<dl>${metrics.map(([k,v])=>`<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>` : ""}
      ${finished ? pourSummary(route) : ""}
      ${finished && route.corners ? `<p id="routeCorners">45° 斜段 ${route.corners.diagonal} · 切角 ${route.corners.beveled} · 剩余直角 ${route.corners.remaining}${route.corners.other ? " · 其他角度 " + route.corners.other : ""}${route.stitched ? " · 接地缝合孔 " + route.stitched : ""}</p>` : ""}
      ${finished ? widths.summary(route) : ""}
      ${list.length ? `<p class="rt-warn">未连通网络 · ${esc(list.join("、"))}</p>` : ""}
      ${route.layout?.length ? `<p class="rt-warn">${esc(route.layout.join("、"))}</p>` : ""}
      ${route.trial_notes?.length ? `<details class="rt-geometry"><summary>原板几何与保留项 · ${route.trial_notes.length} 项</summary>${route.trial_notes.map(n=>`<p>${esc(n)}</p>`).join("")}</details>` : ""}
      ${!stale && finished ? comparison(route) : ""}
      ${finished ? focusDetails({...route, stale}) : ""}
      ${stale ? diagnostics : ""}
      ${!diagnostics && route.feedback?.summary ? `<p>${esc(route.feedback.summary)}</p>` : ""}
      </div></details>`;
    summary.dataset.state = stale ? "stale" : route.status;
    // 比较生成的原文，避免轮询误把用户展开的 details 当成结果变化。
    const node = $("routeReport");
    if (node !== reportNode || result !== reportHtml || route.id !== reportId) {
      const same = node === reportNode && route.id === reportId;
      const keep = same && $("widthReport")?.open;
      const facts = same && $("routeFacts")?.open;
      const evidence = same && $("routeEvidence")?.open;
      const y = keep && $("widthReport").querySelector?.(".wd-grid")?.scrollTop;
      node.innerHTML = result;
      reportNode = node;
      reportHtml = result;
      reportId = route.id;
      if (facts && $("routeFacts")) $("routeFacts").open = true;
      if (evidence && $("routeEvidence")) $("routeEvidence").open = true;
      if (keep && $("widthReport")) {
        $("widthReport").open = true;
        const grid = $("widthReport").querySelector?.(".wd-grid");
        if (grid && y) grid.scrollTop = y;
      }
    }
    $("routeOverlayRow").hidden = stale || !finished || !!canRun() || !(route.tracks > 0 || route.vias > 0 || route.pour?.islands);
    $("routeOverlay").checked = !!getOverlay();
  }

  async function load() {
    const panel = entered();
    loading = true;
    problem("");
    updateControls();
    try {
      const data = await request();
      if (entered() !== panel) return;
      if (!Array.isArray(data.routers)) throw Error("本机未返回布线器列表");
      stackup = data.stackup || getState()?.stackup;
      const four = stackup?.count === 4;
      routers = data.routers;
      const options = routers.map((r) => {
        const duplicate = routers.some((other) => other.id !== r.id && other.name === r.name);
        const name = r.name + (duplicate || r.engine === "unavailable" ? " · " + r.id : "");
        const option = new Option(name + (r.default ? " · 默认" : ""), r.id);
        option.disabled = r.engine === "unavailable" || (four && r.engine !== "grid");
        return option;
      });
      // 列表刷新时不擅自用其他引擎替代已移除的选择或失联的默认项。
      let choice = routers.find((r) => preferred ? r.id === preferred : r.default);
      if (four && choice?.engine !== "grid") choice = routers.find(r => r.engine === "grid");
      if (!choice) {
        const hint = new Option(routers.length ? "请选择布线器" : "暂无可用布线器", "");
        hint.disabled = true;
        options.unshift(hint);
      }
      $("routeEngine").replaceChildren(...options);
      $("routeEngine").value = choice?.id || "";
      revision = getState()?.revision;
      if ($("routeVia")) $("routeVia").value = via || data.route?.via_mil || "24/12";
      $("routeWidths").innerHTML = widths.html(data.widths || [], data.route, getState()?.scope, stackup);
      widths.bind();
      $("routeRevision").textContent = revision == null ? "草稿未就绪" : "草稿 v" + revision;
      if (!$("routeParameters").dataset.ready) {
        $("routeParameters").open = !data.route;
        $("routeParameters").dataset.ready = "1";
      }
      sync(data.route);
    } catch (e) {
      if (entered() !== panel) return;
      routers = [];
      $("routeEngine").replaceChildren();
      problem(e.message || "本机服务未连接");
    } finally {
      if (entered() === panel) {
        loading = false;
        updateControls();
      }
    }
  }

  async function submit(event) {
    event.preventDefault();
    updateControls();
    if ($("routeSubmit").disabled || !event.target.reportValidity()) return;
    const panel = entered();
    preferred = $("routeEngine").value;
    seconds = $("routeSeconds").valueAsNumber;
    grid = $("routeGrid").valueAsNumber;
    groundPlane = $("routeGround").checked;
    problem("");
    pending = true;
    updateControls();
    try {
      const territory = getTerritory?.();
      via = $("routeVia")?.value || "24/12";
      const data = await request({
        router: preferred, base_revision: revision, seconds, grid_mil: grid, ground_plane: groundPlane,
        settings: widths.settings(),
        ...(via !== "24/12" ? {via_mil:via} : {}),
        ...(territory ? {territory} : {}),
      });
      if (data.route) {
        if (entered() === panel) {
          $("routeParameters").open = false;
          $("modal").scrollTop = 0;
        }
        sync(data.route);
      }
    } catch (e) {
      const error = "试布请求未确认，请刷新核对。 " + e.message;
      if (entered() === panel) problem(error);
      else toast(error);
    } finally {
      pending = false;
      if (entered()) updateControls();
      refresh();
    }
  }

  async function optimize() {
    if (!entered() || !feedbackStatus()?.enabled) return;
    const panel = entered(), id = route.id;
    sendingFeedback = true;
    problem("");
    updateControls();
    try {
      const data = await request({route_id:id, base_revision:revision}, "/api/routing/feedback");
      if (!data.ok || data.route?.id !== id || !data.route.feedback?.requested)
        throw Error("未收到对应试布任务的保存记录");
      savedFeedbackId = id;
      if (route?.id === id && !route.feedback?.running && !route.feedback?.summary) sync(data.route);
      if (entered() !== panel) toast("布局优化请求已保存，回原对话说“继续”。");
    } catch (e) {
      const error = "优化请求未确认，请刷新核对。 " + e.message;
      if (entered() === panel) problem(error);
      else toast(error);
    } finally {
      sendingFeedback = false;
      if (entered()) updateControls();
      refresh();
    }
  }

  async function copy(button) {
    const code = button.previousElementSibling;
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = "已复制";
      setTimeout(() => (button.textContent = "复制"), 1800);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      button.textContent = "请手动复制";
    }
  }

  function open() {
    modal("PCB 试布", `<div id="routePanel">
      <div class="rt-intro">
        <svg aria-hidden="true" viewBox="0 0 36 36" fill="none" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">
          <rect width="36" height="36" rx="10" fill="#2665df"/>
          <path d="M7 15h10l8 8h4M7 23h7l4 4h5" stroke="#fff"/>
          <circle cx="8" cy="15" r="2.5" fill="#fff"/><circle cx="8" cy="23" r="2.5" fill="#fff"/>
          <circle cx="28" cy="23" r="2.5" fill="#fff"/>
          <path d="M18 13a5.5 5.5 0 0 1 11 0" fill="#ffcf64"/><path d="M18 14h11" stroke="#fff" stroke-width="1.6"/>
        </svg>
        <h3>本机预览 <span id="routeRevision"></span></h3>
        <span>不写入原板</span>
      </div>
      <section id="routeResult" hidden>
        <div id="routeReport" role="status"></div>
        <section id="routeFeedback" hidden>
          <ul id="routeFocus"></ul>
          <div class="rt-feedback-actions">
            <p id="routeFeedbackStatus" role="status"></p>
            <button type="button" class="primary" id="routeOptimize" disabled>请 AI 优化布局</button>
            <button type="button" class="outline" id="routeCopyHandoff" hidden>复制接续指令</button>
          </div>
        </section>
        <div id="routeOverlayRow" class="rt-row" hidden>
          <label><input id="routeOverlay" type="checkbox"><span id="routeOverlayLabel">显示试布线路</span></label>
          <button type="button" class="outline" id="routeClose">返回画布</button>
        </div>
      </section>
      <form id="routeForm">
        <details id="routeParameters">
        <summary><span id="routeSettingsLabel">试布设置</span> <small id="routeSettingsBrief"></small></summary>
        <div class="rt-inputs">
        <label>布线器<select id="routeEngine" required aria-describedby="routeDescription"></select></label>
        <label>时间上限（秒）<input id="routeSeconds" type="number" min="1" max="120" step="1" value="${seconds}" required></label>
        <label>网格（mil）<input id="routeGrid" type="number" min="1" max="20" step="1" value="${grid}" required></label>
        <small id="routeDescription"></small>
        <div class="rt-via"><label>过孔外径 / 钻径（mil）
          <select id="routeVia"><option value="24/12">24 / 12</option><option value="20/10">20 / 10</option><option value="18/8">18 / 8</option></select>
        </label><small>仅试布假设，另核工艺和载流能力</small></div>
        <label id="routeGroundOption">
          <input id="routeGround" type="checkbox" ${groundPlane ? "checked" : ""}>
          <span id="routeGroundLabel">GND 试铺</span>
          <small id="routeGroundHint"></small>
        </label>
        <div id="routeWidths"></div>
        </div>
        </details>
        <p id="routeNote"></p>
        <p id="routeError" role="alert" hidden></p>
        <div class="rt-row">
          <button id="routeReload" type="button" class="outline">刷新布线器列表</button>
          <button id="routeSubmit" type="submit" class="primary" disabled>开始试布</button>
        </div>
      </form>
      <details id="routeManage">
        <summary>管理布线器 · 新增、修改与移除</summary>
        <p>可以回到对话让模型管理本机布线器，也可以在助手的命令行操作。只登记可信、离线的程序。变更后刷新列表即可切换。</p>
        <p>下面用 local1 演示。导出到空目录 my-router 后可自行修改源码，再用配套配置登记。接入其他开源引擎时，按试布协议提供适配器和配置。</p>
        ${commands.map(([title,cmd]) => `<div class="rt-command"><span>${title}</span>
          <code>${esc(cmd)}</code><button type="button" aria-label="复制${title}命令">复制</button></div>`).join("")}
        <small>配置示例与协议见安装目录中的 references/trial_route.md。</small>
      </details>
    </div>`);
    $("routeForm").onsubmit = submit;
    $("routeForm").oninput = parameterSummary;
    $("routeForm").addEventListener?.("invalid", () => { $("routeParameters").open = true; }, true);
    $("routeEngine").onchange = () => {
      preferred = $("routeEngine").value;
      updateControls();
    };
    $("routeReload").onclick = load;
    $("routeOptimize").onclick = optimize;
    $("routeCopyHandoff").onclick = () => {
      $("modal").close();
      $("copyHandoff").click();
    };
    $("routeClose").onclick = () => $("modal").close();
    $("routeOverlay").onchange = async ({target}) => {
      target.disabled = true;
      try {
        await toggleOverlay(target.checked);
      } catch (e) {
        if (entered()) problem(e.message);
      } finally {
        target.checked = !!getOverlay();
        target.disabled = false;
      }
    };
    for (const button of $("routeManage").querySelectorAll("button")) button.onclick = () => copy(button);
    return load();
  }
  return {open, sync};
}
