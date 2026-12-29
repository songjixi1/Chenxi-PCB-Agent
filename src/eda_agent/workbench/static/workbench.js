"use strict";
// 第二版 module_view.js 的本地 SVG 图标与分组，工程文本只经转义后插入界面。
const $ = (id) => document.getElementById(id);
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const by = (rows, fn) => {
  const out = new Map();
  for (const r of rows) {
    const k = fn(r);
    if (!out.has(k)) out.set(k, []);
    out.get(k).push(r);
  }
  return out;
};
const icons = {
  route: "M4.5 7a2.25 2.25 0 1 0 0-4.5A2.25 2.25 0 0 0 4.5 7ZM7 4.75h6.5l5.75 5.75v6.25M19.25 21.5a2.25 2.25 0 1 0 0-4.5 2.25 2.25 0 0 0 0 4.5ZM4.75 11v3l5.25 5.25h3",
  folder: "M2 7Q2 4 5 4h4l2.5 3H19q3 0 3 3v7q0 3-3 3H5q-3 0-3-3ZM2 10h20",
  compare: "M9 5H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h4m6 0h4a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-4M12 2v20M6 10h2m8 4h2",
  copy: "M10 8h9q2 0 2 2v10q0 2-2 2h-9q-2 0-2-2V10q0-2 2-2zM4 16H3V4q0-2 2-2h10v2",
  settings:
    "M10 2h4l.8 2.5 2.1 1.2 2.6-.5 2 3.5-1.8 2v2.6l1.8 2-2 3.5-2.6-.5-2.1 1.2L14 22h-4l-.8-2.5-2.1-1.2-2.6.5-2-3.5 1.8-2v-2.6l-1.8-2 2-3.5 2.6.5 2.1-1.2zM8.5 12a3.5 3.5 0 1 0 7 0a3.5 3.5 0 1 0-7 0",
  pulse: "M1 12h6l3-8 5 16 3-8h5",
  refresh: "M21 10a9 9 0 1 0 0 5M21 4v6h-6",
  up: "M5 15l7-7 7 7",
  down: "M5 9l7 7 7-7",
  search: "M3 10a7 7 0 1 0 14 0a7 7 0 1 0-14 0M15 15l6 6",
  book: "M12 6q-5-3-10-1v15q5-2 10 1 5-3 10-1V5q-5-2-10 1v15",
  modules: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  trash: "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7",
  history: "M3 11a9 9 0 1 1 2 7M3 5v6h6M12 7v6l3 2",
  tree: "M3 4h18v16H3zM9 4v16M13 8h4M13 12h4",
  undo: "M8 4 3 9l5 5M3 9h12a6 6 0 0 1 6 6v4",
  redo: "m16 4 5 5-5 5M21 9H9a6 6 0 0 0-6 6v4",
  layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  expand: "M9 3H3v6M15 3h6v6M3 15v6h6M15 21h6v-6",
  cursor: "M4 3l16.5 7-7.4 2.7L10 20ZM13 13l7 7",
  hand: "M6 12V6a1.7 1.7 0 0 1 3.4 0v5-7.4a1.7 1.7 0 0 1 3.4 0V11 5a1.7 1.7 0 0 1 3.4 0v6-3a1.7 1.7 0 0 1 3.4 0v7a7 7 0 0 1-12 5L2 13a1.8 1.8 0 0 1 2.7-2.3L6 12z",
  zone: "M3 9V4h5M11 4h2M16 4h5v5M21 12v1M21 16v4h-5M13 20h-2M8 20H3v-4M3 13v-1",
  ruler: "M2 16 16 2l6 6-14 14zM6 12l3 3M10 8l2 2M14 4l3 3",
  lock: "M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 15v2",
  rotate: "M3 11a9 9 0 1 1 2 7M3 5v6h6",
  flip: "M12 2v20M8 6 2 18h6zM16 6l6 12h-6z",
  note: "M3 4h18v13H9l-6 4zM7 9h10M7 13h6",
  close: "M5 5l14 14M5 19 19 5",
  plus: "M4 12h16M12 4v16",
  minus: "M4 12h16",
  fit: "M2 12h4M18 12h4M12 2v4M12 18v4M4 12a8 8 0 1 0 16 0 8 8 0 1 0-16 0M12 11v2",
  chip: "M5 8q0-3 3-3h8q3 0 3 3v8q0 3-3 3H8q-3 0-3-3ZM9.5 9.5h5v5h-5ZM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3",
  part: "M2 12h5v-4h10v4h5M7 12v4h10v-4",
  alert: "M2 19 11 3q1-2 2 0l9 16q1 2-2 2H4q-3 0-2-2zM12 9v5m0 3v.5",
  check: "M5 12l4 4 10-10",
};
const icon = (name) =>
  `<svg class="icon" viewBox="0 0 24 24" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" aria-hidden="true"><path d="${icons[name]}"/></svg>`;
for (const node of document.querySelectorAll("[data-i]")) {
  node.insertAdjacentHTML("afterbegin", icon(node.dataset.i));
  if (node.title) node.setAttribute("aria-label", node.title);
}
const btn = (act, text, cls = "", i = "") =>
  `<button class="${cls}" data-act="${esc(act)}">${i ? icon(i) : ""}${esc(text)}</button>`;
const main = document.querySelector("main");
let state = null,
  viewId = "pcb",
  three = false,
  sel = { view: "pcb", ids: [] },
  preview = null,
  previous = null;
let stageFilter = null,
  logs = false,
  busy = false,
  polling = false,
  revisionSeen = 0,
  failed = false;
let unsent = null;
let undo = [],
  redo = [];
let problem = null,
  expanded = new Set(),
  messageTimer,
  issues = [];
const baselineOf = (s) => JSON.stringify([s.baseline, s.baseline_revision]);
const rightState = () => preview?.after || state;
const shownState = () => (preview && !preview.current ? preview.snapshot : rightState());
const inHistory = () => shownState() !== state && !(preview?.proposal && !preview.current);
const shownEvents = () => shownState().events.filter((e) => e.revision <= shownState().revision);
const getView = (id = viewId, s = shownState()) => s.views.find((v) => v.id === id);
const all = (s) => s.views.flatMap((v) => v.components);
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const refs = (ids = []) =>
  all(shownState())
    .filter((p) => ids.includes(p.id))
    .map((p) => p.ref)
    .join("、");
const activeIds = () => (sel.view === viewId ? sel.ids : []);
const pick = () => getView().components.filter((p) => activeIds().includes(p.id));
const selection = (ids, rect) => ({ view: viewId, ids, ...(rect ? { rect } : {}) });
const status = (text, cls = "") => {
  $("save").textContent = text;
  $("save").className = cls;
};
function toast(s) {
  clearTimeout(messageTimer);
  $("message").textContent = s;
  $("message").hidden = false;
  messageTimer = setTimeout(() => ($("message").hidden = true), 3800);
}
function modal(title, body) {
  $("modalTitle").textContent = title;
  $("modalBody").innerHTML = body;
  $("modal").scrollTop = 0;
  if (!$("modal").open) $("modal").showModal();
}
function handoffBlocker() {
  if (!state || failed || $("save").classList.contains("bad")) return "草稿未同步，请刷新并核对后再复制";
  if (unsent) return "请先处理未同步的批注";
  if (busy) return "草稿正在暂存，请稍后再复制";
  if (editor.dragging || (typeof reader !== "undefined" && reader.dragging)) return "请先结束拖动，等待草稿暂存";
  if (preview) return "请先关闭版本对比或提案预览，再复制当前草稿的接续指令";
  if ($("modal").open) return "请先关闭对话框";
  if (state.busy || [state.write_status, state.baseline_status].some(s => ["结果待核", "已写入待核"].includes(s)))
    return "工程正在写入或结果待核，请核对后刷新";
  return "";
}
async function copyHandoff() {
  const button = $("copyHandoff");
  if (button.disabled) return;
  const reason = handoffBlocker();
  if (reason) return toast(reason);
  const fields = ["scope", "source", "board_id", "pcb_id", "baseline"];
  const base = { ...state }, stamp = revisionSeen;
  const stale = "工程或草稿版本已变化，请刷新并核对后重新复制";
  const matches = (s) => s && Number.isSafeInteger(s.revision) && s.revision === base.revision &&
    fields.every((key) => typeof s[key] === "string" && s[key].trim() && s[key] === base[key]);
  const current = () => !handoffBlocker() && stamp === revisionSeen && matches(state);
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    const response = await fetch("/api/handoff", { cache: "no-store", signal: AbortSignal.timeout(15000) });
    if (response.status === 404) return toast("此窗口的服务版本较旧，请用更新后的工作台打开同一份草稿");
    const data = await response.json();
    if (!response.ok || data?.ok !== true)
      return toast(typeof data?.error === "string" && data.error ? data.error : "未取得接续指令，请刷新后重试");
    if (!current() || !matches(data)) return toast(stale);
    if (typeof data.text !== "string" || !data.text.trim()) return toast("接续指令为空，请刷新后重试");
    try {
      await navigator.clipboard.writeText(data.text);
      toast(current() ? "已复制 v" + base.revision + " 接续指令，请粘贴到新对话" : stale);
    } catch {
      if (!current()) return toast(stale);
      // 对话框模板固定。工程名称、路径和批注仅以纯文本填入，不解释标记。
      modal("手动复制接续指令",
        '<p>浏览器未允许自动复制。请复制下方已选中的文字，粘贴到新对话。</p>' +
        '<textarea id="handoffText" aria-label="接续指令" readonly spellcheck="false"></textarea>');
      const text = $("handoffText");
      text.value = data.text;
      text.focus();
      text.select();
    }
  } catch {
    toast("未能读取接续指令，请检查本机服务并刷新");
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
}
function blocked() {
  if (!state || busy || preview || three || failed || state.busy) {
    if (state?.busy) {
      toast("工程写入中或结果待核，暂不编辑草稿");
      return true;
    }
    toast(
      busy
        ? "草稿正在保存"
        : failed
          ? "请先重新读取最新草稿"
          : three
            ? "请切回 PCB 编辑"
            : "请先关闭对比预览",
    );
    return true;
  }
  return false;
}
function pruneSelection() {
  if (viewId !== "pcb" || sel.view !== viewId) return false;
  const ids = editor.visibleIds(sel.ids, getView().components);
  if (ids.length === sel.ids.length) return false;
  sel = selection(ids);
  return true;
}
function revealParts(ids) {
  if (viewId !== "pcb" || !$("surface").value) return;
  const parts = getView().components.filter(p => ids.includes(p.id));
  if (parts.every(editor.visible)) return;
  const sides = new Set(parts.map(p => p.side));
  if (sides.size === 1) editor.followSide(parts[0].side);
  else $("surface").value = "";
}
const editor = draftEngine({
  $, esc, select, commit, toast, blocked,
  onSurfaceChange() {
    powerPanel.sync();
    if (pruneSelection()) render();
  },
});
let preferReading = true;
const reader = schematicReader({$,esc,select,trace:traceNet,onModule:activity});
const reading = () => !$("reading").hidden;
function traceNet(name){
  editor.setNet(editor.net===name ? "" : name);
  stageFilter=null;logs=false;canvas();activity();
  $("activity").scrollTop=0;
}
function readParts(view) {
  if(view.id==="pcb")return view.components;
  const board=new Map((getView("pcb")?.components||[]).map(p=>[p.ref,p]));
  return view.components.map(p=>({...p,value:p.value||board.get(p.ref)?.value||""}));
}
function nativeCaptions(view) {
  const frames = [...(view.frames || [])].sort((a,b) => b[3]-a[3] || a[0]-b[0]);
  const rows = frames.map(([l,b,r,t]) => (view.labels || [])
    .filter(p => l <= p.x && p.x <= r && b <= p.y && p.y <= t)
    .sort((a,z) => z.y-a.y || a.x-z.x).map(p => p.text)).filter(g => g.length);
  if (!rows.length) return "";
  return '<details class="sheet-notes"><summary>原图说明 · '+rows.length+' 个分区</summary>'+
    rows.map(([heading,...lines])=>'<div><b>'+esc(heading)+'</b>'+
      lines.map(line=>'<p>'+esc(line)+'</p>').join("")+'</div>').join("")+'</details>';
}
function readGuide(){
  if(!reading())return "";
  const view=getView(),shown=new Set(reader.ids),pins=view.components.filter(p=>shown.has(p.id)).flatMap(p=>p.pads);
  const nets=by(pins.filter(a=>a.net),a=>a.net);
  // 释义只引用原图上明确标出的脚名，避免从网络规模、位号或编号猜功能。
  const terms=new Map([["SCL","串行时钟"],["SDA","串行数据"],["VDD","电源"],["VSS","电源参考"],["VIN","输入电压"],["VOUT","输出电压"],["VCC","电源"],["GND","地"],["NRST","低有效复位"],["SWDIO","调试数据"],["SWCLK","调试时钟"]]);
  const visible=[...nets].sort((a,b)=>b[1].length-a[1].length).slice(0,8);
  const summary=visible.map(([n,ends])=>{
    const labels=[...new Set(ends.map(a=>terms.get(a.name)).filter(Boolean))];
    if(n==="GND"&&labels.includes("电源参考"))labels.splice(0,labels.length,"地");
    return '<button data-net="'+esc(n)+'" class="read-row"><b>'+esc(n)+'</b><span class="grow clip">'+esc(labels.join(" / "))+'</span><small>'+ends.length+' 脚</small></button>';
  });
  return summary.length?'<div class="read-summary"><small>本组网络'+(nets.size>visible.length?" · 前 "+visible.length+" 项":"")+'</small>'+summary.join("")+'</div>':"";
}
function networkInfo(){
  const n=editor.net;
  if(!n || viewId==="pcb")return "";
  const list=shownState().views.filter(v=>v.id!=="pcb").map(v=>({
    v, contacts:v.components.flatMap(p=>p.pads.filter(a=>a.net===n).map(a=>({p,a})))
  })).filter(s=>s.contacts.length);
  const count=list.reduce((sum,s)=>sum+s.contacts.length,0);
  return '<section class="block net-path"><div class="spread"><h3>'+esc(n)+' · '+count+' 脚</h3>'+btn("endTrace","取消高亮","link")+'</div>'+
    list.map(({v,contacts})=>'<p class="muted">'+esc(v.name)+'</p>'+
      contacts.map(({p,a})=>'<button class="outline blue" data-pin-owner="'+esc(p.id)+'">'+esc(p.ref+"."+a.pin+(a.name&&a.name!==a.pin?" "+a.name:""))+'</button>').join("")).join("")+'</section>';
}
// 外部工程几何最终用于 SVG 数值属性。文本另行转义，不接受伪装为数字的字符串。
function validateGeometry(data) {
  const numeric = (...values) => {
    if (!values.every(Number.isFinite)) throw Error("图板包含非数值坐标，无法安全绘制");
  };
  const point = (p) => numeric(p[0], p[1]);
  const box = (b) => numeric(b[0], b[1], b[2], b[3]);
  for (const v of data.views) {
    box(v.bbox);
    v.outline?.forEach(point);
    v.frames?.forEach(box);
    v.wires?.forEach((w) => (w.points || w).forEach(point));
    v.labels?.forEach((t) => numeric(t.x, t.y, t.size));
    for (const p of v.components) {
      numeric(p.x, p.y, p.angle, p.base.x, p.base.y, p.base.angle);
      box(p.box);
      p.symbol?.lines?.forEach(box);
      for (const a of p.pads) numeric(a.x, a.y, a.w, a.h, a.angle ?? 0);
    }
  }
  for (const item of [...data.zones, ...data.notes, ...data.issues, data.selection])
    if (item?.rect) box(item.rect);
  for (const c of data.proposal?.changes || []) numeric(c.x ?? 0, c.y ?? 0, c.angle ?? 0);
  for (const row of [...data.issues, ...(data.metrics || []), ...(data.proposal?.metrics || [])])
    row.pins?.forEach(point);
}
function screenIssues(snapshot) {
  const rows = (data, base) =>
    data.views.flatMap((v) =>
      draftRisks(
        v,
        v.components.map((p) => editor.transform(base ? { ...p, ...p.base } : p)),
        data.zones.filter((z) => z.view === v.id && (!base || z.verified)),
      ),
    );
  const baseIssues = new Set(rows(snapshot, true).map((o) => o.key));
  return [
    ...snapshot.issues,
    ...rows(snapshot, false).map((o) => ({ ...o, origin: baseIssues.has(o.key) ? "基线已有" : "草稿新增" })),
  ];
}
let stateTag = "";
async function request(payload, version, probe) {
  const opts = payload
    ? {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Workbench": "edit" },
        body: JSON.stringify(payload),
      }
    : {};
  const url = payload
    ? "/api/edit"
    : "/api/state" + (version == null ? "" : "?revision=" + encodeURIComponent(version));
  if (!payload && probe?.tag) opts.headers = { "If-None-Match": probe.tag };
  const r = await fetch(url, { ...opts, cache: "no-store", signal: AbortSignal.timeout(15000) });
  if (probe && r.status === 304 && probe.tag) return null;
  if (probe) probe.tag = r.headers.get("ETag") || "";
  const data = await r.json();
  if (!r.ok || !data.ok) {
    const error = Error(data.error || "本机服务未连接");
    error.conflict = r.status === 409;
    error.changed = data.changed_refs;
    throw error;
  }
  if (state && data.scope !== state.scope) throw Error("当前工程身份已变化，请刷新页面核对");
  validateGeometry(data);
  return data;
}
function adopt(data, remote = false) {
  stateTag = "";
  if (remote && state && state.revision !== data.revision) {
    preview = null;
    previous = null;
    problem = null;
    toast("共享草稿已更新至 v" + data.revision);
  }
  if (!state || (remote && state.revision !== data.revision)) {
    undo = data.versions
      .slice(1)
      .filter((v) => v >= (data.baseline_revision ?? 0))
      .reverse();
    if (state && baselineOf(data) !== baselineOf(state)) {
      scene = null;
      meshError = "";
      previous = null;
      problem = null;
    }
    redo = [];
  }
  if (!remote || !state || state.revision !== data.revision || failed) {
    sel = data.selection || { view: "pcb", ids: [] };
    if (!state) {
      const dest = new URLSearchParams(location.search).get("view");
      const focus=new URLSearchParams(location.search).get("focus");
      const sheets=data.views.filter(v=>v.id!=="pcb");
      viewId = dest==="sch" ? (sheets.find(v=>v.components.some(p=>p.ref===focus))||sheets[0])?.id || "pcb" : sel.view || "pcb";
    }
  }
  state = data;
  issues = screenIssues(shownState());
  if (problem?.measurement) problem = measurements().find((m) => m.key === problem.key) || null;
  else if (problem?.key) problem = issues.find((i) => i.key === problem.key) || null;
  else if (problem?.id) problem = shownState().notes.find((n) => n.id === problem.id) || null;
  if (!getView()) viewId = state.views[0].id;
  failed = false;
  status("已暂存", "ok");
  render();
}
const holdUpdates = () => $("modal").open && !$("routePanel");
async function refresh(manual = false) {
  if (busy || polling || reader.dragging || editor.dragging || (!manual && (document.hidden || failed || holdUpdates())))
    return;
  polling = true;
  const stamp = revisionSeen;
  try {
    // 只有已成功显示的当前版本才可用作下一次轮询的依据。手动刷新始终取完整状态。
    const probe = { tag: manual ? "" : stateTag };
    const data = await request(null, null, probe);
    if (stamp !== revisionSeen || busy || reader.dragging || editor.dragging || (!manual && holdUpdates())) return;
    if (data === null || (!manual && state && eq(state, data))) {
      stateTag = probe.tag;
      if ($("save").classList.contains("bad")) {
        writeLabel();
        progress();
        if (!failed) status("已暂存", "ok");
      }
      return;
    }
    if (preview?.proposal && preview.proposal.id !== data.proposal?.id) {
      preview = null;
      problem = null;
      previous = null;
      sel = data.selection;
    }
    adopt(data, true);
    stateTag = probe.tag;
  } catch (e) {
    if (stamp !== revisionSeen || busy) return;
    status("连接异常", "bad");
    $("action").textContent = "本地服务断开，操作状态待核";
    $("action").className = "wait";
    $("count").hidden = $("track").hidden = true;
    $("steps").innerHTML = '<span class="wait">连接中断 · 等待重新读取</span>';
    $("written").textContent = "工程状态待核";
    $("written").className = "verify";
    if (!state || manual) toast(e.message);
  } finally {
    polling = false;
  }
}
async function save(body, kind = "edit", followSide = null) {
  if (busy || failed || !state) return false;
  if (state.busy) {
    toast("工程写入中或结果待核，暂不编辑草稿");
    return false;
  }
  const base = state;
  const surface = $("surface").value;
  busy = true;
  ++revisionSeen;
  status("暂存中");
  for (const id of ["version", "versions", "compare", "undo", "redo"]) $(id).disabled = true;
  try {
    const result = await request({ scope: base.scope, base_revision: base.revision, ...body });
    if (result.revision <= base.revision && !body.reject && !body.selection)
      throw Error("未收到新版本，请重新读取");
    if (result.revision !== base.revision) {
      if (kind === "undo") {
        undo.pop();
        redo.push(base.revision);
      } else if (kind === "redo") {
        redo.pop();
        undo.push(base.revision);
      } else {
        undo.push(base.revision);
        redo = [];
      }
    }
    preview = null;
    previous = null;
    problem = null;
    logs = false;
    stageFilter = null;
    // 仅在翻面保存成功且用户没有另选图层时跟随目标面。
    if (followSide && surface === $("surface").value) editor.followSide(followSide);
    adopt(result);
    $("activity").scrollTop = 0;
    return true;
  } catch (e) {
    failed = true;
    status("未同步", "bad");
    if (body.note) unsent = { ...body, revision: base.revision };
    const changed = e.changed?.length ? "受影响器件 " + e.changed.join("、") : "";
    modal(
      e.conflict ? "草稿版本冲突" : "更改未同步",
      `<div class="notice fail">${esc(e.message)}</div>
      ${esc(changed)}<p>请先读取最新版本后核对。工具未自动重试。</p>
      ${body.note ? `<p class="notice">${esc(body.note)}</p><small>此页暂存了批注原文，重读后可重新编辑。</small>` : ""}
      <details><summary>查看本次输入</summary><textarea readonly>${esc(JSON.stringify(body, null, 2))}</textarea></details>
      ${btn("reload", "读取最新草稿", "primary", "refresh")}`,
    );
    return false;
  } finally {
    busy = false;
    for (const id of ["version", "versions", "compare"]) $(id).disabled = false;
  }
}
async function select(ids, rect, annotate = false) {
  if (blocked()) return;
  const target = selection(editor.visibleIds(ids), rect);
  if (
    eq(sel.ids, target.ids) &&
    sel.view === target.view &&
    eq(sel.rect || null, target.rect || null) &&
    eq(sel, state.selection)
  ) {
    if (annotate) note();
    return;
  }
  if ((await save({ selection: target })) && annotate) note();
}
function commit(changes, ids = activeIds()) {
  if (blocked()) return;
  let followSide = null;
  const surface = $("surface").value;
  if (viewId === "pcb" && surface) {
    const allowed = new Set(editor.visibleIds(ids));
    changes = changes.filter(c => allowed.has(c.id));
    const side = changes[0]?.side;
    if (side && side !== surface && changes.every(c => c.side === side)) {
      followSide = side;
      // 锁定或固定的器件留在原面，不随翻面选区写回。
      ids = changes.map(c => c.id);
    } else ids = [...allowed];
  }
  if (!changes.length) return;
  const target = selection(ids, eq(ids, activeIds()) ? sel.rect : null);
  save({ changes, selection: target }, "edit", followSide);
}
function note() {
  if (blocked()) return;
  const rect = sel.view === viewId && sel.rect;
  if (!activeIds().length && !rect) return toast("请先选择器件或划定区域");
  const zone = rect && viewId === "pcb";
  const dimensions = zone
    ? [rect[2] - rect[0], rect[3] - rect[1]].map(
        (x) => +(x * (getView().unit === "mil" ? 0.0254 : 1)).toFixed(3),
      )
    : [];
  modal(
    rect ? "区域批注" : "选区批注",
    `<p>${esc(getView().name)} · ${esc(refs(activeIds()) || "空白区域")}</p>
    <textarea id="content" aria-label="批注内容" placeholder="写下希望模型处理的要求或需要核实的问题"></textarea>
    ${zone ? `<label><input type="checkbox" id="reserve"> 将此处设为 PCB 预留区</label><div class="inline">宽 <input id="width" type="number" min="0.001" step="any" value="${dimensions[0]}"> 高 <input id="height" type="number" min="0.001" step="any" value="${dimensions[1]}"> mm</div><small>以选区中心调整尺寸</small>` : ""}
    <small>仅保存本地草稿。回到原对话说“继续”，让模型读取。</small>
    ${btn("saveNote", "保存批注", "primary", "note")}`,
  );
  $("content").required = true;
  $("content").focus();
}
async function saveNote() {
  const text = $("content").value.trim();
  const reserve = $("reserve")?.checked;
  if (!text && !reserve) {
    $("content").value = "";
    $("content").reportValidity();
    return;
  }
  let rect = sel.rect;
  if ($("width") && ["width", "height"].some((id) => $(id).value !== $(id).defaultValue)) {
    const [w, h] = [$("width"), $("height")].map(
      (el) => el.valueAsNumber * (getView().unit === "mil" ? 1 / 0.0254 : 1),
    );
    if (!(w > 0 && h > 0)) return $("width").focus();
    const x = (rect[0] + rect[2]) / 2,
      y = (rect[1] + rect[3]) / 2;
    rect = [x - w / 2, y - h / 2, x + w / 2, y + h / 2].map((v) => +v.toFixed(5));
  }
  const msg = text || "保持此区域净空";
  const body = {
    selection: selection(rect ? editor.regionIds(rect) : activeIds(), rect),
    note: msg,
    ...editor.noteContext,
  };
  if (reserve) body.zone = { view: viewId, rect, text: msg };
  if (await save(body)) {
    if (unsent?.note === msg || $("content")?.dataset.recovered) {
      unsent = null;
      activity();
    }
    $("modal").close();
    toast("批注已暂存 · 在原对话说“继续”");
  }
}

// 时间线按本机事件回放。未知总量只展示步骤状态，不按耗时推进。
const tone = (s) =>
  ({
    完成: "done",
    已处理: "done",
    已答复: "done",
    草稿已修改: "done",
    已写回核实: "done",
    失败: "fail",
    冲突: "fail",
    等待: "wait",
    等待用户: "wait",
    等待客户端: "wait",
    状态待核: "wait",
    待核: "wait",
    待处理: "wait",
    进行中: "running",
    处理中: "running",
  })[s] || "";
const mark = (s) =>
  `<span class="mark ${tone(s)}" title="${esc(s || "未开始")}">${tone(s) === "done" ? icon("check") : ["fail", "wait"].includes(tone(s)) ? "!" : ""}</span>`;
const when = (t) => String(t || "").match(/\d\d:\d\d:\d\d/)?.[0] || t || "";
const showTime = (t) =>
  String(t || "")
    .replace("T", " ")
    .slice(0, 19);
function stagesOf(s) {
  if (Array.isArray(s.progress)) return s.progress;
  const last = shownEvents().findLast((e) => e.revision === s.revision && !e.text.startsWith("已读取至"));
  return last ? [last] : [];
}
function countText(e) {
  return [
    Number.isFinite(e.done) && e.total > 0 ? e.done + "/" + e.total : "",
    e.attempt > 1 ? "第 " + e.attempt + " 次" : "",
  ]
    .filter(Boolean)
    .join(" · ");
}
function baselineText(s) {
  const version = s.baseline_revision == null ? "" : " v" + s.baseline_revision;
  const checked = s.baseline_run && s.baseline_status === "实读已核对";
  return (
    "原板基线" +
    version +
    " · " +
    (checked ? "已独立重开" : /待核|待复核/.test(s.baseline_status) ? "待核" : "已读取")
  );
}
function showBaseline() {
  const s = shownState();
  const prior = shownEvents().filter(
    (e) =>
      e.revision <= s.baseline_revision &&
      (e.stage === "保存重开" ||
        (e.run === s.baseline_run && s.baseline_run) ||
        (e.revision === s.baseline_revision && e.stage === "读取工程" && e.actor === "工作台")),
  );
  modal(
    baselineText(s),
    `<p>本次草稿依据该版本的图板数据。暂存草稿不会写入嘉立创工程。</p>
    ${s.baseline_run ? `<small>重开回执 · ${esc(s.baseline_run)}</small>` : ""}
    <h3>历史操作</h3>${prior.length ? eventList(prior.reverse(), true) : "<small>此基线未附历史写入事件</small>"}`,
  );
}
function writeLabel() {
  const s = shownState();
  const warning =
    /待核|待复核|异常|不明/.test(state.write_status) || /待核|待复核/.test(state.baseline_status);
  const writing =
    state.busy && !warning && state.progress?.some((e) => e.stage === "保存重开" && e.status === "进行中");
  const previewing = preview?.proposal && !preview.current;
  const draft = s.draft_only ?? (s.revision !== s.baseline_revision || s.write_status === "草稿有更改");
  // 未决的实际写入始终优先显示，回看或本地暂存不能覆盖它。
  let label,
    cls = "";
  if (state.busy || warning) {
    label = writing ? "正在写入工程 · 待核对" : "工程写入结果待核";
    cls = "verify";
  } else if (previewing) {
    label = "候选预览 · 未写入工程";
  } else if (draft) {
    label = (inHistory() ? "历史草稿" : "仅草稿") + " · 未写入工程";
    cls = "draft";
  } else if (s.baseline_run && s.baseline_status === "实读已核对") {
    label = inHistory() ? "历史实读 · 已核对" : "原板实读 · 已核对";
    cls = "verified";
  } else {
    label = "只读基线 · 未写入工程";
  }
  $("written").textContent = label;
  $("written").title = label;
  $("written").className = cls;
}
// 只概括当前版本的实测数据。候选连通数不能作为当前图板的结果。
function trialFocus(s) {
  const r = s.routing, f = r?.feedback;
  if (!r || r.stale || r.revision !== s.revision || ["failed", "running"].includes(r.status) ||
      f?.running || !Number.isInteger(r.total) || r.total < 1 ||
      !Number.isInteger(r.connected) || r.connected < 0 || r.connected > r.total) return null;
  const remaining = r.total - r.connected;
  const ratio = r.connected + " / " + r.total;
  const cases = f?.comparisons || [];
  const kept = cases.length > 0 && cases.every(c => c.eligible === false);
  const whole = cases.find(c => {
    const d = c.diagnostic;
    return d?.comparable && d.after?.total === r.total && d.after.connected === r.total;
  });
  const blocked = whole?.diagnostic.watch_losses || [];
  const reason = whole?.reason || "";
  const risks = [];
  if (reason.includes("新增布局风险")) risks.push("新增布局风险");
  if (blocked.length) risks.push(blocked.slice(0, 2).join("、") + (blocked.length > 2 ? " 等网络" : "") + "表现变差");
  const pending = s.proposal?.route_id === r.id && r.id && s.proposal.base_revision === s.revision;
  const candidate = pending && Number.isInteger(f?.selected) ? cases[f.selected] : null;
  const d = candidate?.eligible ? candidate.diagnostic : null;
  const gains = [];
  if (d?.comparable) {
    if (d.restored?.length) gains.push("补通 " + d.restored.length + " 个网络");
    const delta = d.common_delta_mm;
    if (Number.isFinite(delta) && Math.abs(delta) >= .001)
      gains.push("共同已通网" + (delta < 0 ? "缩短 " : "增加 ") + (+Math.abs(delta).toFixed(3)) + " mm");
    const vias = d.common_delta_vias;
    if (Number.isInteger(vias) && vias) gains.push("过孔" + (vias < 0 ? "减少 " : "增加 ") + Math.abs(vias) + " 个");
  }
  const headline = remaining ? "还有 " + remaining + " 个网络未通" : "试布已连通 " + ratio + " 个网络";
  return {
    headline, remaining, ratio, gains, pending, kept,
    summary: pending ? "布局建议待确认" : kept ? "保留当前草稿" : "当前草稿试布",
    names: Array.isArray(r.open) ? r.open.filter(n => typeof n === "string" && n) : [],
    warning: kept && risks.length ? "全通方案中，" + risks.join("，") + "。已保留原稿。" :
      kept ? "本轮没有候选满足选稿条件。" :
      r.issues > 0 ? "试布发现 " + r.issues + " 处冲突，需复核。" :
      r.status === "warning" ? "仍有项目待复核。" : "",
    originalRisk: !!d && candidate.reason?.includes("原有布局问题待核"),
  };
}
const brief = (text, max = 46) => {
  const value = String(text || "").trim();
  if (value.length <= max) return value;
  const first = value.split(/[。\n]/)[0];
  return first.length > max ? first.slice(0, max - 1) + "…" : first || value.slice(0, max) + "…";
};
function focusCaption(s, latest, title) {
  const trial = latest && ["布局复试", "布线"].includes(latest.stage) &&
    ["待核", "完成"].includes(latest.status) && trialFocus(s);
  if (!trial) return brief(title);
  const result = trial.remaining ? trial.headline : "试布连通 " + trial.ratio;
  return [latest.status, trial.summary, result].join(" · ");
}
function progress() {
  const s = shownState(),
    stages = stagesOf(s),
    events = shownEvents();
  const localIssues = issues.filter((issue) => issue.origin);
  const latest = stages.find((e) => e.current) || stages.findLast((e) => e.kind !== "check");
  const checks = [],
    tasks = [];
  const addStep = (item, act) => {
    const { stage, status, text, label } = item;
    const style = tone(status);
    const cls = style === "running" ? (item === latest ? "active" : "wait") : style;
    const title = [stage, status, countText(item), text].filter(Boolean).join(" · ");
    const caption =
      label || (stage === "批注" ? (status === "完成" ? "批注已处理" : "批注" + status) : stage);
    return `<button class="step ${cls}" data-act="${act}" title="${esc(title)}">${mark(status)}<span>${esc(caption)}</span></button>`;
  };
  stages.forEach((e, i) => {
    if (e.kind === "check") {
      const label = e.stage === "制造复核" ? "原板问题 " + s.issues.length : "草稿待核";
      checks.push(addStep({ ...e, label }, "stage:" + i));
    } else {
      if (tasks.length) tasks.push('<span class="stem"></span>');
      tasks.push(addStep(e, e.stage === "布线" && !preview ? "route" : "stage:" + i));
    }
  });
  if (localIssues.length)
    checks.push(
      addStep(
        { stage: "几何初筛 " + localIssues.length, status: "待核", text: "定位草稿几何问题" },
        "geometryIssue",
      ),
    );
  const regressed = measurements().filter((m) => m.regressed).length;
  if (regressed)
    checks.push(
      addStep(
        { stage: "距离变远 " + regressed, status: "待核", text: "定位相对实读变远的焊盘" },
        "regression",
      ),
    );
  $("steps").innerHTML =
    `<button class="baseline" data-act="baseline" title="查看原板基线及历史保存记录">${icon("history")}${esc(baselineText(s))}</button>
    <span class="scope-label">${inHistory() ? "当时操作" : "当前操作"}</span>${tasks.join("") || "<span>等待任务事件</span>"}
    ${!preview && !stages.some(e=>e.stage==="布线") ? btn("route","布线","route-launch","route") : ""}
    ${checks.length ? '<span class="review-list">' + checks.join("") + "</span>" : ""}`;
  const time = events.at(-1)?.time || latest?.time;
  const title = latest
    ? [latest.status, latest.attempt > 1 ? "第 " + latest.attempt + " 次" : "", latest.text || latest.stage]
        .filter(Boolean)
        .join(" · ")
    : "等待本机操作";
  const prefix = inHistory() ? "回看 v" + s.revision + " · " : "";
  const proposalCaption = preview?.proposal
    ? (preview.current ? "当前草稿" : "候选预览") + " · " + preview.proposal.changes.length + " 件调整 · 尚未接受"
    : "";
  $("action").textContent = prefix + (proposalCaption || (preview ? brief(title) : focusCaption(s, latest, title)));
  $("action").title = prefix + title;
  $("action").className = tone(latest?.status);
  $("time").textContent = time ? "最近更新 " + when(time) : "";
  // 进度条只有一个计量对象。没有当前操作的分母，就只显示事件状态。
  const measured =
    latest &&
    Number.isFinite(latest.done) &&
    latest.total > 0 &&
    latest.done >= 0 &&
    latest.done <= latest.total;
  $("count").hidden = $("track").hidden = !measured;
  $("count").textContent = measured
    ? (latest.stage === "批注" ? "批注已处理 " : (latest.meter || latest.stage) + " ") + latest.done + " / " + latest.total
    : "";
  $("track").title = $("count").textContent;
  $("bar").style.width = measured ? (100 * latest.done) / latest.total + "%" : "0%";
  for (const [attr, value] of [
    ["aria-label", $("count").textContent],
    ["aria-valuemax", latest?.total],
    ["aria-valuenow", latest?.done],
  ]) {
    if (measured) $("track").setAttribute(attr, value);
    else $("track").removeAttribute(attr);
  }
}
function tree() {
  const view = getView();
  const q = $("search").value.trim().toLowerCase();
  const results = readParts(view).filter(
    (p) =>
      !q ||
      [p.ref, p.value, p.name, p.module, ...p.pads.map((a) => a.net)].some((x) =>
        String(x || "")
          .toLowerCase()
          .includes(q),
      ),
  );
  if (view.id !== "pcb" && view.frames?.length) {
    const order = [...view.frames].sort((a,b)=>b[3]-a[3]||a[0]-b[0]);
    const rank = (p) => {
      const {x,y} = p.base || p;
      const k = order.findIndex(([l,b,r,t])=>l<=x && x<=r && b<=y && y<=t);
      return k < 0 ? order.length : k;
    };
    results.sort((a,b)=>rank(a)-rank(b));
  }
  const groups = by(results, (p) => p.module || "未分组");
  const totals = q ? by(view.components, (p) => p.module || "未分组") : groups;
  const selected = activeIds();
  const flagged = [...issues, ...shownState().notes.filter((n) => n.status === "冲突")];
  function row(label, parts, group, open, leaf = false) {
    const chosen = parts.length && parts.every((p) => selected.includes(p.id));
    const warning = flagged.some((e) => parts.some((p) => e.ids?.includes(p.id)));
    const boardRoot = !group && view.id === "pcb";
    const count = group ? totals.get(group).length : view.components.length;
    const hint = boardRoot ? "按原理图页和分组提取" : "提取" + (group ? "分组" : "整页") + "「" + label + "」全部 " + count + " 件";
    return `<div class="row ${chosen ? "selected" : ""}">
      ${leaf ? "" : `<button class="arrow" data-group="${esc(group)}" aria-label="展开或收起 ${esc(label)}" aria-expanded="${open}">${icon("down")}</button>`}
      <button class="entry" data-ids="${esc(JSON.stringify(parts.map((p) => p.id)))}" title="${esc(leaf ? label + " " + parts[0].name : label)}">${icon(leaf ? "part" : "chip")}<span class="grow">${esc(label)}</span></button>
      ${warning ? '<span class="wait">' + icon("alert") + "</span>" : ""}
      ${parts.length && parts.every((p) => p.fixed || p.locked) ? icon("lock") : !leaf ? `<small>${parts.length}${group === "" ? " 件" : ""}</small>` : ""}
      ${leaf ? "" : `<button type="button" class="tree-extract" data-structure="${esc(group)}" aria-haspopup="dialog" title="${esc(hint)}" aria-label="${esc(hint)}">${boardRoot ? "按图页" : q && count !== parts.length ? "提取全组" : "提取"}</button>`}
    </div>`;
  }
  let html = row(viewId === "pcb" ? state.board || "主板" : view.name, results, "", !expanded.has(""));
  if (!expanded.has("") || q) {
    html += '<div class="branch">';
    for (const [key, list] of groups) {
      if (view.id!=="pcb" && groups.size===1 && key===view.name) {
        html+=list.map(p=>row([p.ref,p.value].filter(Boolean).join("  "),[p],key,false,true)).join("");
        continue;
      }
      const open = expanded.has(key) || !!q;
      html += row(key, list, key, open);
      if (open)
        html +=
          '<div class="branch">' + list.map((p) => row(p.ref, [p], key, false, true)).join("") + "</div>";
    }
    html += "</div>";
  }
  $("tree").innerHTML = results.length ? html : '<p class="muted">没有匹配的器件或网络</p>';
}
const changed = (p, q) => !q || ["x", "y", "angle", "side", "locked"].some((k) => p[k] !== q[k]);
const pose = (p) =>
  p
    ? [p.x + ", " + p.y, p.angle + "°", p.side === "Top" ? "顶层" : "底层", p.locked ? "锁定" : "可调"].join(
        " · ",
      )
    : "无此器件";
function differences() {
  if (!preview) return [];
  // 图板改版可能沿用旧 primitiveId，位号和 UID 也必须一致才显示为同一器件。
  const key = (p) => JSON.stringify([p.id, p.uid, p.ref]);
  const nets = (p) => p.pads.map((a) => [a.pin, a.net]).sort();
  const current = new Map(all(rightState()).map((c) => [key(c), c]));
  const result = [];
  for (const q of all(preview.snapshot)) {
    const p = current.get(key(q));
    current.delete(key(q));
    const network = p && !eq(nets(p), nets(q));
    const part = p && (p.name !== q.name || p.value !== q.value);
    if (changed(q, p) || network || part) result.push({ p, q, network, part });
  }
  for (const p of current.values()) result.push({ p, q: null });
  return result;
}
let scene = null,
  loading = false,
  assembly = null,
  meshError = "",
  meshCaption = "";
async function loadModels() {
  if (loading || scene || meshError) return;
  loading = true;
  const requested = baselineOf(state);
  try {
    const response = await fetch("/api/scene", { cache: "no-store", signal: AbortSignal.timeout(45000) });
    const data = await response.json();
    if (!response.ok || !data.ok) throw Error(data.error || "无法读取三维文件");
    if (requested !== baselineOf(state)) return;
    if (data.scope !== state.scope) throw Error("模型与当前工程不一致");
    scene = data;
  } catch (e) {
    meshError = e.message;
  } finally {
    loading = false;
    if (three) render();
  }
}
function showModels(view, ids, markers) {
  $("mesh").hidden = true;
  $("canvas").classList.remove("covered");
  $("layerLabel").hidden = three || view.id !== "pcb";
  $("grid").parentElement.hidden = three;
  $("layers").disabled = three;
  $("coords").textContent = "";
  if (!three) return "";
  loadModels();
  if (scene) {
    try {
      assembly ??= createAssembly($("mesh"), $);
      const convex = assembly.refreshMesh(scene, view, editor.parts, ids, markers);
      $("mesh").hidden = false;
      $("canvas").classList.add("covered");
      $("coords").textContent = "拖动旋转 · 右键平移 · 滚轮缩放";
      const count = Object.keys(scene.meshes).length;
      meshCaption =
        `原生模型 ${count}/${view.components.length} 件 · 板厚 ${+scene.thickness.toFixed(3)} mm` +
        (convex ? "" : " · 非凸板仅显示侧壁");
      return meshCaption;
    } catch (e) {
      meshError = e.message;
      scene = null;
    }
  }
  return (loading ? "正在读取原生模型" : meshError) + " · 当前仅封装投影";
}
function canvas() {
  const shown = shownState();
  const view = getView(viewId, shown);
  const diffs = differences();
  pruneSelection();
  const ids = activeIds();
  const danger = problem
    ? issues.includes(problem) || problem.status === "冲突"
      ? [problem]
      : []
    : [...issues, ...shown.notes.filter((n) => n.status === "冲突")];
  const markers = danger.filter((e) => !e.view || viewId === e.view).flatMap((e) => e.ids || []);
  const parts=readParts(view);
  if (routeOverlay && (routeOverlay.route.id !== state.routing?.id ||
      routeOverlay.route.revision !== state.revision || state.routing?.stale)) routeOverlay = null;
  const trial = !preview && view.id === "pcb" && !three ? routeOverlay : null;
  const showPower = !preview && view.id === "pcb" && !three;
  $("powerToggle").hidden = !showPower;
  $("routeLegend").hidden = !trial;
  const surface = $("surface");
  const four = trial && trial.route.stackup?.count === 4;
  const inner = four ? ["Inner1","Inner2"] : !trial && !three && view.id === "pcb" ?
    (view.copper_stack || []).filter(layer => /^Inner\d+$/.test(layer)) : [];
  const hasInner = inner.length > 0;
  const innerLabels = inner.map((layer,i) => `L${i+2} · ${four ? ["GND","电源"][i] : "内层"}`);
  const existing = [...surface.querySelectorAll('[value^="Inner"]')];
  if (existing.length !== inner.length || existing.some((o,i) => o.value!==inner[i] || o.text!==innerLabels[i])) {
    const keep = surface.value;
    surface.querySelectorAll('[value^="Inner"]').forEach(o => o.remove());
    const before = surface.querySelector('[value="Bottom"]');
    inner.forEach((layer,i) => surface.add(new Option(innerLabels[i], layer), before));
    surface.value = keep.startsWith("Inner") && !inner.includes(keep) ? "" : keep;
  }
  surface.title = hasInner ? "选层查看本层铜和贯穿孔，保持当前视角" : "按器件安装面筛选，保持当前视角";
  editor.set({
    trial: trial?.paths,
    rails: four ? powerPanel.railColors(trial.route.widths.filter(w => w.layer === "L3").map(w => w.net)) : null,
    powerOverlay: showPower ? powerPanel.overlay : null,
    territoryMap: showPower ? powerPanel.territory : null,
    view: view.id==="pcb"?view:{...view,components:parts},
    three,
    ids,
    rect: sel.view === viewId ? sel.rect : null,
    markers,
    pins: problem?.view === viewId ? problem.pins || [] : [],
    archiveMark: showPower && !trial && problem?.archiveBaseline===state.baseline ? problem?.archiveMark : null,
    measurement: problem?.view === viewId && problem.measurement ? problem : null,
    zones: shown.zones.filter((z) => z.view === viewId),
    ghost: diffs
      .map((d) => (preview?.current ? d.q : d.p))
      .filter((p) => p && view.components.some((q) => q.id === p.id && q.uid === p.uid && q.ref === p.ref)),
  });
  const moved = view.components.some((p) => p.base && ["x", "y", "angle"].some((k) => p[k] !== p.base[k]));
  const modelInfo = showModels(view, ids, markers);
  const sch=view.id!=="pcb";
  const readable=sch && preferReading && !preview && !(problem?.view===viewId && (problem?.pins?.length || problem?.rect)) && parts.length;
  $("schMode").hidden=!sch;
  $("readSheet").disabled=!!preview||!parts.length;
  $("readSheet").classList.toggle("active",Boolean(readable));
  $("editSheet").classList.toggle("active",!readable);
  reader.show(readable?{view,parts,ids,markers,net:editor.net}:null);
  $("rotate").hidden=reading();
  $("grid").parentElement.hidden=three||reading();
  $("layers").disabled=three||reading();
  if (reading()) {
    $("pop").hidden=true;
    $("coords").textContent="框选批注 · 移动或划区请切换原图编辑";
  }
  $("viewport").classList.toggle("sheet-edit",sch&&!reading());
  const caution = three
    ? modelInfo
    : viewId !== "pcb" && !reading() && moved
      ? "导线仍在基线位置 · 移动后需重接并复核逐脚等价"
      : !reading() && editor.net
        ? "网络高亮 · " + editor.net + "（Esc 取消）"
        : "";
  $("caution").textContent = caution;
  $("caution").hidden = !caution;
  $("preview").hidden = !preview;
  if (preview)
    $("preview").innerHTML =
      `<span class="grow clip">${esc(preview.current ? (preview.after ? "处理后 v" + preview.after.revision : "当前稿 v" + state.revision) : preview.title)} · ${diffs.length} 件变化</span>${btn("swap", preview.after ? (preview.current ? "看处理前" : "看处理后") : preview.current ? "看对比稿" : "看当前稿", "outline blue")}${btn("leave", "关闭对比", "outline")}`;
  $("picked").hidden = !!preview || three || (!ids.length && !(sel.view === viewId && sel.rect));
  $("pickCount").textContent =
    sel.view === viewId && sel.rect ? "已圈定区域" : ids.length === 1 ? refs(ids) : ids.length + " 件";
  const chosen = pick();
  const flexible = chosen.filter((p) => !p.fixed);
  const locked = flexible.length && flexible.every((p) => p.locked);
  $("lock").textContent = locked ? "解锁" : "锁定";
  $("lock").disabled = !flexible.length;
  $("rotate").disabled = $("flip").disabled = !flexible.some((p) => !p.locked);
  $("flip").hidden = viewId !== "pcb";
  $("undo").disabled = !!preview || three || !undo.length;
  $("redo").disabled = !!preview || three || !redo.length;
}
function eventList(rows, full = false) {
  return `<div class="timeline">${rows
    .map(
      (e) => `<button class="log" data-act="event:${shownState().events.indexOf(e)}">
    ${mark(e.status)}<span class="grow">${esc(e.text)}${full ? `<span class="sub">${esc([e.actor, e.stage, e.status, "v" + e.revision].filter(Boolean).join(" · "))}</span>` : ""}</span>
    <time>${esc(String(when(e.time)).slice(0, 5))}</time></button>`,
    )
    .join("")}</div>`;
}
function details() {
  const parts = pick();
  if (!parts.length) return "";
  const p = readParts(getView()).find(q=>q.id===parts[0].id)||parts[0];
  const fields =
    parts.length === 1 ? [...new Set([p.module, p.name, p.value].filter(Boolean))].join(" · ") : refs(activeIds());
  const pads = parts.flatMap((p) => p.pads.map((a) => ({ p, a })));
  return `<section class="block part-info">
    <div class="spread"><h3>${esc(parts.length === 1 ? p.ref : "已选 " + parts.length + " 件")}</h3>${three ? btn("toPcb", "PCB 编辑", "link", "chip") : btn("note", "批注", "link", "note")}</div>
    <span class="muted">${esc(fields)}</span>
    ${parts.length === 1 ? `<p class="muted">${esc(pose(p))} · ${esc(getView().unit)}</p>` : ""}
    ${
      pads.length
        ? `<details ${parts.length === 1 ? "open" : ""}><summary>引脚与网络 · ${pads.length}</summary>
      <div class="pins">${pads.map(({ p, a }, i) => `<div>${esc(p.ref + "." + a.pin + " " + (a.name || ""))} ${a.net ? `<button data-net="${esc(a.net)}">${esc(a.net)}</button>` : esc(a.peers?.length ? a.peers.join("、") : "无网标")}</div>`).join("")}</div></details>`
        : ""
    }
    ${btn("linkView", viewId === "pcb" ? "原理图定位" : "PCB 定位", "outline blue", "fit")}
  </section>`;
}
const noteClosed = n => ["已处理", "已答复", "草稿已修改", "已写回核实"].includes(n.status);
function noteDiff(d) {
  const { before, after } = d;
  if (d.kind === "zone") return `新增预留区 ${after.text} · [${after.rect.join(", ")}]`;
  const fields = [];
  const signed = v => (v > 0 ? "+" : "") + Number(v.toFixed(5));
  for (const axis of ["x", "y"]) {
    const delta = d["d" + axis + "_mil"];
    if (delta) fields.push(`${axis} ${before[axis]} → ${after[axis]} (${signed(delta)} mil)`);
  }
  if (d.d_ang) fields.push(`${before.angle}° → ${after.angle}° (${signed(d.d_ang)}°)`);
  if (d.side_changed) fields.push(`${before.side} → ${after.side}`);
  if (before.locked !== after.locked) fields.push(after.locked ? "已锁定" : "已解锁");
  return `${d.ref} · ${fields.join("，")}`;
}
function showNote(n) {
  const id = shownState().notes.indexOf(n);
  const perspective = { front: "正面", back: "背面镜像", schematic: "原理图" }[n.perspective];
  const status = n.status === "已处理" && n.kind === "answer" ? "已答复" : n.status;
  const context = [perspective || "视角未知", n.surface_filter, n.coord_convention || "坐标约定未知",
    n.base_revision != null ? "基于 v" + n.base_revision : ""].filter(Boolean).join(" · ");
  return `<section class="block task-note">
    <div class="spread"><b>批注 · v${esc(n.revision)}</b><span class="kind ${tone(status)}">${esc(status)}</span></div>
    <div class="notice ${tone(n.status)}">${esc(n.text)}</div>
    <small>${esc([getView(n.view)?.name, n.target_refs?.join(", ") || refs(n.ids)].filter(Boolean).join(" · "))}</small>
    <div class="sub">${esc(context)}</div>
    ${status === "已答复" ? "<small>仅答复 · 无草稿修改</small>" : ""}
    ${n.applied_revision ? `<b>修改于 v${esc(n.applied_revision)}</b>` : ""}
    ${(n.diff || []).map(d => `<div>${esc(noteDiff(d))}</div>`).join("")}
    ${n.reason ? `<p>${esc(n.reason)}</p>` : ""}
    ${btn("noteAt:" + id, "定位选区", "link", "fit")}
  </section>`;
}
function showIssue(issue) {
  return `<section class="block issue"><div class="lead"><span class="wait">${icon("alert")}</span>
    <div><h2>${esc(issue.text)}</h2><span class="sub">${esc(refs(issue.ids))}</span></div></div>
    ${issue.reason ? `<p class="notice wait">${esc(issue.reason)}</p>` : ""}
    ${issue.origin ? `<small>几何初筛 · ${esc(issue.origin)}</small>` : ""}
    ${issue.ids?.length || issue.rect ? btn("issue:" + issues.indexOf(issue), issue.pins ? "定位焊盘" : "定位器件", "primary", "fit") : ""}
  </section>`;
}
function compareNotes(target) {
  const earlier = new Map(target.notes.map((n) => [n.id, n]));
  const later = new Map(rightState().notes.map((n) => [n.id, n]));
  return [...new Set([...earlier.keys(), ...later.keys()])]
    .map((id) => {
      const a = earlier.get(id),
        b = later.get(id);
      if (eq(a, b)) return "";
      return `<section class="block"><b>批注 · ${esc(a?.status || "无")} → ${esc(b?.status || "无")}</b>
      <p>${esc((b || a).text)}</p><small>${esc([a?.reason, b?.reason].filter(Boolean).join(" → "))}</small></section>`;
    })
    .join("");
}
function changeRow({ p, q, part, network }, index) {
  const c = p || q;
  const source = p ? rightState() : preview.snapshot;
  const name = source.views.find((v) => v.components.includes(c))?.name;
  const notes = [
    preview.after ? (!p ? "已移除" : !q ? "新增" : "") : !p ? "仅对比稿" : !q ? "仅当前稿" : "",
    part ? "型号或参数变化" : "",
    network ? "接网变化" : "",
  ].filter(Boolean);
  const describe = (x) =>
    [part && x ? [x.name, x.value].filter(Boolean).join(" ") : "", pose(x)].filter(Boolean).join(" · ");
  const [before, after] = preview.proposal ? [p, q] : [q, p];
  return `<div>${btn("diff:" + index, c.ref, "link")} · ${esc(name)} ${esc(notes.join(" · "))}<br>${esc(describe(before))}<br>→ ${esc(describe(after))}</div>`;
}
function measurements() {
  const s = shownState(),
    list = preview?.proposal && !preview.current ? preview.proposal.metrics : s.metrics;
  // 跨快照只对齐同网同脚对，两侧都读取该版报告，不能拿今天的位置倒推旧稿。
  const other = !preview
    ? null
    : preview.proposal
      ? preview.current
        ? preview.proposal
        : state
      : preview.current
        ? preview.snapshot
        : rightState();
  const peers = new Map((other?.metrics || []).map((m) => [m.key, m]));
  return (list || [])
    .map((m) => {
      const candidate = peers.get(m.key);
      const pair =
        candidate && candidate.net === m.net && eq(candidate.refs, m.refs) && eq(candidate.ids, m.ids)
          ? candidate
          : null;
      const change =
        pair && Number.isFinite(m.after_mm) && Number.isFinite(pair.after_mm)
          ? Math.abs(pair.after_mm - m.after_mm)
          : 0;
      return { ...m, measurement: true, pair, change };
    })
    .sort((a, b) => b.change - a.change || Number(!!b.regressed) - Number(!!a.regressed));
}
function metricCards() {
  const list = measurements();
  if (!list.length)
    return preview
      ? '<section class="block"><small>本版未上报旁路测量，无法比较距离。</small></section>'
      : "";
  const dist = (n) => (Number.isFinite(n) ? String(+n.toFixed(3)) : "待核");
  const active = problem?.measurement && list.find((m) => m.key === problem.key);
  const row = (m) => {
    const idx = list.indexOf(m);
    const reverse = preview?.proposal ? !preview.current : preview?.current;
    const pair = m.pair && (reverse ? [m.pair, m] : [m, m.pair]);
    const caption = preview?.proposal
      ? "草稿 → 候选"
      : preview
        ? "v" + preview.snapshot.revision + " → v" + rightState().revision
        : "";
    return `<article class="metric ${m.regressed ? "warn" : ""}">
      <b>${esc(m.text || m.net)}</b>
      <small>${esc(m.net)} · 焊盘中心距</small>
      ${pair ? `<p class="pair">${caption} · ${dist(pair[0].after_mm)} → ${dist(pair[1].after_mm)} mm</p>` : ""}
      ${preview && !preview.proposal && !pair ? "<small>另一版无匹配测量</small>" : ""}
      <p class="distance">对实读 · ${dist(m.before_mm)} → ${dist(m.after_mm)} mm${m.regressed ? " ↑" : ""}</p>
      ${m.regressed ? "<small>距离变远，请复核实际走线路径。</small>" : ""}
      <div class="buttons">${m.pins?.length === 2 ? btn("measureAt:" + idx, "定位焊盘", "link", "fit") : ""}${btn("basis:" + idx, "查看依据", "link", "book")}</div></article>`;
  };
  const top =
    active ||
    list.find((m) => m.change) ||
    list.find((m) => m.regressed) ||
    list.find((m) => m.ids?.some((id) => activeIds().includes(id))) ||
    list[0];
  const rest = list.filter((m) => m !== top);
  const heading = "焊盘距离";
  const compact = !preview && !active && !top.regressed;
  return `<section class="block distances"><div class="spread"><h3>${heading} · ${list.length} 组</h3><small>${preview?.proposal && !preview.current ? "候选" : "v" + shownState().revision}</small></div>${compact ? `<details><summary>${esc(top.text || top.net)} <b class="metric-mm">${dist(top.after_mm)} mm</b></summary>${row(top)}</details>` : row(top)}
    ${rest.length ? `<details><summary>其余 ${rest.length} 组 · ${rest.filter((m) => m.regressed).length} 组变远</summary>${rest.map(row).join("")}</details>` : ""}</section>`;
}
function replayEvent() {
  return state.events.findLast(
    (e) =>
      state.versions.some((v) => v < e.revision) &&
      ((e.actor !== "网页" &&
        (e.changes?.length || e.status === "已处理" || e.text.startsWith("独立重开"))) ||
        e.text.startsWith("接受候选")),
  );
}
function replayButton() {
  const e = replayEvent();
  if (!e) return "";
  const before = state.versions.find((v) => v < e.revision);
  const actor = e.text.startsWith("接受候选") ? "接受候选" : e.actor;
  return `<button class="replay" data-act="replay">${icon("compare")}<span>最近模型处理前后<small>${esc(actor)} · v${before} → v${e.revision}</small></span></button>`;
}
let checkFilter = false;
function filteredStage() {
  return stagesOf(shownState()).find((e) => e.stage === stageFilter && (e.kind === "check") === checkFilter);
}
function stageInfo() {
  if (!stageFilter) return "";
  const e = filteredStage();
  if (!e) return "";
  return `<div class="notice ${tone(e.status)}">${esc([e.status || "未开始", countText(e), e.text].filter(Boolean).join(" · "))}</div>
    <small>${esc([showTime(e.time), e.run, refs(e.ids)].filter(Boolean).join(" · "))}</small>
    ${e.ids?.length && e.stage !== "批注" ? btn("stageAt", "定位相关器件", "link", "fit") : ""}
    ${e.stage === "批注" ? shownState().notes.map(showNote).join("") : ""}
    ${/复核|制造|核验/.test(e.stage) ? (e.kind !== "check" ? issues : e.stage === "制造复核" ? shownState().issues : issues.filter((i) => i.origin)).map(showIssue).join("") : ""}`;
}
function proposalBody(p, trial) {
  const names = refs((p.changes || []).map(c => c.id));
  const gains = trial?.pending && trial.gains.length ? trial.gains.join("，") : brief(p.text, 68);
  return `${names ? `<strong class="focus-refs">${esc(brief(names, 48))}</strong>` : ""}
    <p>${esc(gains)}</p>
    ${trial?.pending && trial.originalRisk ? '<small class="wait">原有布局问题仍待复核</small>' : ""}
    ${p.text && gains !== p.text ? `<details data-fold="${preview ? "preview" : "proposal"}"><summary>查看模型原文</summary><p>${esc(p.text)}</p></details>` : ""}`;
}
function trialCard(t) {
  const visible = t.names.slice(0, 5);
  return `<section class="block focus-card">
    <div class="spread"><span class="eyebrow">${icon("route")}草稿试布</span><small>已通 ${esc(t.ratio)}</small></div>
    <h2>${esc(t.remaining ? t.headline : t.kept ? t.summary : "全部网络已连通")}</h2>
    ${t.remaining && visible.length ? `<div class="net-tags">${visible.map(n => `<button data-net="${esc(n)}" aria-pressed="${editor.net === n}" title="在 PCB 上高亮 ${esc(n)} 的焊盘">${esc(n)}</button>`).join("")}${t.names.length > visible.length ? "…" : ""}</div>` : ""}
    ${t.warning ? `<p>${esc(t.warning)}</p>` : ""}
    ${btn("route", t.kept ? "查看复试对比" : "查看试布详情", "primary", "compare")}
    </section>`;
}
function fold(key, heading, count, body) {
  return `<details class="focus-fold" data-fold="${key}"><summary>${esc(heading)}<small>${esc(count)}</small></summary>${body}</details>`;
}
function archivePanel(c) {
  if (!c) return "";
  const s=c.summary;
  const n=k=>(c.risk_groups||[]).filter(([i])=>c.risks[i].kind===k).length;
  return fold("copper","归档铜面与近邻", c.layers.length+" 层 · "+c.tracks.length+" 条线",
    `<div class="block copper-review">
      <p>全板直线 ${s.lines||0} · 外层 ${s.outer_lines||0} · 弧 ${s.arcs||0} · 过孔 ${s.vias||0}</p>
      <p>覆铜边框 ${s.pours||0} · 结果 ${s.poured||0} · 禁铺 ${s.no_pour||0}</p>
      <div id="copperJump" hidden></div>
      <select id="copperKind" aria-label="归档铜面检查项">
        <option value="parallel">同层并行 · ${n("parallel")} 组</option>
        <option value="reference">参考面缺口 · ${n("reference")} 组</option>
        <option value="via">换层回流孔待核 · ${n("via")} 组</option>
        <option value="pad">独立焊盘 · ${c.pads.length}</option>
      </select>
      <input id="copperFilter" aria-label="筛选归档网络" placeholder="按网络、功能脚、层、焊盘筛选" />
      <label><input type="checkbox" id="copperExpand"/> 展开同组全部位置</label>
      <div id="copperRows"></div>
      <small>${esc(c.scope||"")} 仅核对归档中已有填充，未代替制造文件核验。</small>
      ${c.issues.length ? `<p>未展开 ${c.issues.length} 项 · ${esc(c.issues.slice(0,3).join("；"))}</p>` : ""}
    </div>`);
}
let copperScope, copperKind="parallel", copperFilter="", copperExpand=false;
function bindArchive(c) {
  if (!c || !$("copperRows")) return;
  if (copperScope !== state.scope) {
    copperScope=state.scope;
    copperKind=c.risks[0]?.kind || "pad";
    copperFilter="";
    copperExpand=false;
  }
  const kind=$("copperKind"), filter=$("copperFilter"), rows=$("copperRows");
  kind.value=copperKind;
  filter.value=copperFilter;
  $("copperExpand").checked=copperExpand;
  const name=code=>"L"+(c.codes.indexOf(code)+1);
  const mark=problem?.archiveBaseline===state.baseline && problem?.archiveMark;
  if (mark?.reference_layer) {
    const jump=$("copperJump");
    jump.hidden=false;
    for (const layer of new Set([mark.layer,mark.reference_layer,mark.reference_to_layer,mark.to_layer].filter(Boolean))) {
      const ref=layer===mark.reference_layer || layer===mark.reference_to_layer;
      const b=document.createElement("button");
      b.textContent="L"+(c.layers.indexOf(layer)+1)+(ref?" 参考面":" 走线");
      b.type="button";
      b.onclick=()=>{
        $("surface").value=layer;
        editor.setNet(ref ? mark.other : mark.net);
        canvas();
      };
      jump.appendChild(b);
    }
  }
  let page=0;
  function renderRows() {
    const byGroup=(c.risk_groups||[]).filter(([i])=>c.risks[i].kind===copperKind);
    const all=copperKind==="pad" ? c.pads.filter(a=>!a.issue).map(a=>({...a,code:a.layer_id,
      kind:"pad",other:a.id,pins:[[a.x,a.y]]})) : byGroup.flatMap(ids=>copperExpand ? ids.map(i=>c.risks[i]) :
      [{...c.risks[ids[0]],count:ids.length}]);
    const probes=a=>[a.net,...(a.kind==="parallel"?[a.other]:[])].flatMap(n=>c.probe_pins?.[n]||[]);
    const items=all.filter(a=>[a.net,a.other,name(a.code),...probes(a)].join(" ").toLowerCase().includes(copperFilter.trim().toLowerCase()));
    const size=5, group=items.slice(page*size,(page+1)*size);
    rows.innerHTML=group.map((a,i)=>{
      const heading=(a.through ? "贯穿" : name(a.code))+" · "+a.net+" / "+a.other+(a.count>1?" · "+a.count+" 处":"");
      const detail=a.kind==="parallel" ? `并行 ${a.length_mm} mm · 间距 ${a.gap_mm} mm` :
        a.kind==="via" ? `至 ${name(a.to)} · ${a.distance_mm ? "最近同域孔 "+a.distance_mm+" mm" : "未找到同域地孔"}` :
        a.kind==="reference" ? `${name(a.reference)} 缺口 ${a.length_mm} mm${a.crossed.length?" · 跨 "+a.crossed.join("、"):""}` :
        `独立端点 · ${(a.x*.0254).toFixed(2)}, ${(a.y*.0254).toFixed(2)} mm`;
      const pins=probes(a).slice(0,2).join(" · ");
      return `<button type="button" data-cu="${i}">${esc(heading)}<small>${esc(detail)}${pins?"<br>"+esc(pins):""}</small></button>`;
    }).join("") || "<p>没有匹配的定位项。</p>";
    if (items.length>size) rows.innerHTML+=`<div><button id="copperPrev" ${page===0?"disabled":""}>上页</button>
      ${page+1} / ${Math.ceil(items.length/size)}
      <button id="copperNext" ${(page+1)*size>=items.length?"disabled":""}>下页</button></div>`;
    if ($("copperPrev")) $("copperPrev").onclick=()=>{page--;renderRows();};
    if ($("copperNext")) $("copperNext").onclick=()=>{page++;renderRows();};
    for (const el of rows.querySelectorAll("[data-cu]")) el.onclick=()=>{
      if (getView()?.copper !== c || viewId!=="pcb" || preview || routeOverlay) return;
      const a=group[Number(el.dataset.cu)];
      locate({view:"pcb",ids:[],pins:a.pins,text:el.firstChild.textContent,reason:el.lastChild.textContent,
        archiveBaseline:state.baseline,archiveMark:a});
      $("surface").value=a.layer || "";
      editor.setNet(a.net || "");
      canvas();
    };
  }
  kind.onchange=()=>{copperKind=kind.value; page=0; renderRows();};
  $("copperExpand").onchange=e=>{copperExpand=e.target.checked;page=0;renderRows();};
  filter.oninput=()=>{copperFilter=filter.value; page=0; renderRows();};
  renderRows();
}
function remainingIssues(list, highlight) {
  if (!list.length) return "";
  const first = highlight && list[0];
  const rest = first ? list.slice(1) : list;
  return (first ? showIssue(first) : "") + (rest.length ? fold("issues", first ? "其他待核问题" : "待核问题",
    rest.length + " 项", rest.map(showIssue).join("")) : "");
}
function distancePanel() {
  const list = measurements();
  if (!list.length) return "";
  if (list.some(m => m.regressed)) return metricCards();
  // 仅在展开时构建整批焊盘详情，避免选区每变动一次就重建上百行。
  return fold("distance", "焊盘距离", list.length + " 组", '<div data-distances></div>');
}
function showDistances(node) {
  if (!node.open) return;
  const target = node.querySelector("[data-distances]");
  if (target && !target.firstChild) target.innerHTML = metricCards();
}
$("activity").addEventListener("toggle", e => {
  if (e.target.dataset.fold === "distance") showDistances(e.target);
}, true);
function activity() {
  $("history").classList.toggle("active", logs);
  $("current").classList.toggle("active", !logs);
  const rows = shownEvents()
    .filter(
      (e) =>
        !stageFilter ||
        e.stage === stageFilter ||
        (stageFilter === "批注" &&
          (e.note_ids?.length || /批注 · |^(处理中|已处理|已答复|草稿已修改|已写回核实|冲突|待处理) · /.test(e.text))),
    )
    .reverse();
  if (logs) {
    $("activity").innerHTML =
      `<section class="block"><div class="spread"><h3>${esc(stageFilter || "全部操作")}</h3>${stageFilter ? btn("logs", "查看全部", "link") : ""}</div>${stageInfo()}${!preview && !stageFilter ? replayButton() : ""}${stageFilter && rows.length ? "<h3>相关历史操作</h3>" : ""}${rows.length ? eventList(rows, true) : "<small>本阶段尚无事件</small>"}</section>`;
    return;
  }
  const open = new Set([...$("activity").querySelectorAll("details[data-fold][open]")].map(d => d.dataset.fold));
  const trial = !preview && trialFocus(state);
  const selecting = activeIds().length > 0 || !!problem;
  let html = "";
  if (unsent && !preview)
    html += `<section class="block"><h3>未同步的批注 · v${esc(unsent.revision)}</h3><p class="notice wait">${esc(unsent.note)}</p><div class="buttons">${btn("resumeNote", "重新编辑", "outline blue")}${btn("dismissNote", "移除此提醒", "link")}</div></section>`;
  if (three) {
    const missing = scene?.missing || [];
    html += `<section class="block"><h3>三维预览</h3>
      <p>${esc(scene ? meshCaption : loading ? "正在加载原生模型" : meshError)}</p>
      ${missing.length ? `<p class="notice wait">仅投影 · ${esc(missing.join("、"))}</p>` : ""}
      ${scene?.unassigned ? `<p class="notice wait">未归属片段 ${esc(scene.unassigned)}</p>` : ""}
      <small>${scene ? "按草稿变换原生器件，仅示意板体和焊盘，不含铜层与钻孔。请另做机械碰撞复核。" : "投影不表示真实高度，未核验碰撞。"}</small>
    </section>`;
  }
  if (previous)
    html += `<section class="block">${btn("back", previous.viewport ? "返回先前视图" : "返回全图", "link", "undo")}</section>`;
  if (problem && issues.includes(problem)) html += showIssue(problem);
  if (problem && shownState().notes.includes(problem)) html += showNote(problem);
  if (problem?.measurement && !preview) html += metricCards();
  if (!preview && viewId === "pcb" && activeIds().length) html += details();
  if (preview) {
    const diffs = differences();
    const before = preview.snapshot,
      after = rightState();
    const description = preview.proposal?.text || (preview.after && preview.event.text) || "版本对比";
    html += `<section class="block"><h3>${esc(preview.after ? "最近模型处理前后" : description === "版本对比" ? "版本对比" : preview.title)}</h3>
      ${preview.proposal ? proposalBody(preview.proposal, trialFocus(state)) : `<p class="sub">${esc("v" + before.revision + " → v" + after.revision + " · 批注 " + before.notes.length + " → " + after.notes.length + " · 预留区 " + before.zones.length + " → " + after.zones.length)}</p>`}
      ${preview.after ? `<details><summary>${esc(preview.event.actor)} · 查看处理记录</summary><p class="notice">${esc(description)}</p></details>` : ""}
      <div class="changes">${diffs.map(changeRow).join("") || "器件位姿与接网无变化"}</div>
      ${
        preview.after
          ? "<small>只读回看 · 关闭对比返回最新草稿</small>"
          : preview.current
            ? btn("swap", "返回对比稿", "outline blue")
            : preview.proposal
              ? `<div class="buttons">${btn("reject", "拒绝", "outline")}${btn("accept", "接受为草稿", "primary")}</div>`
              : baselineOf(before) === baselineOf(state)
                ? btn("restore", "将此版本恢复为新草稿", "outline blue")
                : "<small>工程已重新实读，仅可对比旧基线。</small>"
      }
    </section>`;
  }
  if(!preview && viewId!=="pcb") {
    html+=networkInfo();
    if(activeIds().length)html+=details();
    if(!editor.net && !activeIds().length && !problem){
      html += `<section class="block"><h3>${esc(getView().name)}</h3>
        <p>${reading() ? "点击网名查看跨页引脚。点选或框选器件后按 N 批注，区域批注使用原图坐标。" : "原图保持工程坐标。滚轮放大查看密集引脚，框选后按 N 批注。"}</p>
        ${btn("zone", reading() ? "在原图划定区域" : "划定区域", "primary", "zone")}
        ${readGuide()}${nativeCaptions(getView())}
        ${btn("switchSheet", reading() ? "切换原图编辑" : "查看整理视图", "outline blue")}</section>`;
    }
  }
  if (preview) html += metricCards();
  if (!preview) {
    const notes = state.notes.slice().reverse();
    const latest = notes.find(n => n !== problem && n.status === "冲突") || notes.find(
      (n) => n !== problem && !noteClosed(n),
    ) || notes.find(n => n !== problem);
    const last = state.events.at(-1);
    const showTrial = trial && viewId === "pcb" && !three && !selecting;
    if (last && ["失败", "待核", "等待"].includes(last.status) &&
        !(showTrial && last.status === "待核" && ["布局复试","布线"].includes(last.stage)))
      html += `<section class="block"><h3>${esc(last.stage)} · ${esc(last.status)}</h3><p class="notice ${tone(last.status)}">${esc(brief(last.text, 80))}</p>${btn("event:" + (state.events.length - 1), "查看详情", "link")}</section>`;
    if (latest && !noteClosed(latest)) html += showNote(latest);
    if (state.proposal) {
      html += `<section class="block focus-card"><div class="spread"><span class="eyebrow">${icon("compare")}调整建议</span><small>${esc(state.proposal.actor)}</small></div>
        ${proposalBody(state.proposal, trial)}
        ${btn("proposal", "预览调整", "primary", "compare")}
        ${trial?.pending ? btn("route", "查看复试对比", "link") : ""}</section>`;
    } else if (showTrial) html += trialCard(trial);
    if (latest && noteClosed(latest)) html += showNote(latest);
    const others = notes.filter(n => n !== problem && n !== latest);
    if (others.length) {
      const count = others.filter(n => !noteClosed(n)).length;
      const conflicts = others.filter(n => n.status === "冲突").length;
      html += fold("notes", "其余批注", others.length + " 条" + (conflicts ? " · " + conflicts + " 条冲突" :
        count ? " · " + count + " 条未结" : ""), others.map(showNote).join(""));
    }
    if (!problem) html += replayButton();
    const pending = issues.filter(i => i !== problem);
    const added = pending.find(i => i.origin === "草稿新增" && i.view === viewId);
    if (added) pending.unshift(...pending.splice(pending.indexOf(added), 1));
    html += remainingIssues(pending, !selecting || added);
    if (!problem?.measurement) html += distancePanel();
    if (!three && !showTrial && viewId === "pcb" && !issues.length && !pick().length && !notes.length && !state.proposal) {
      html += `<section class="block quick-note"><div class="lead">${icon("note")}<h2>选区批注</h2><span class="sub">${getView().components.length} 件</span></div>
        <p>框选器件后按 <kbd>N</kbd> 添加批注，或划定区域。暂存后回到原对话说“继续”。</p>
        ${btn("zone", reading() ? "在原图划定区域" : "划定区域", "primary", "zone")}</section>`;
    }
  } else if (!preview.proposal) {
    html += compareNotes(preview.snapshot);
  }
  if (preview) html += remainingIssues(issues.filter(i => i !== problem), false);
  const readers = Object.entries(shownState().readers || {}).filter(([, v]) => v <= shownState().revision);
  html += fold("readers", "模型接续", readers.length + " 条记录",
    `<div class="block">${readers.map(([a, r]) => `<small>${esc(a)} 已读取至 v${esc(r)}</small>`).join("") || "<small>暂无模型读取记录</small>"}<small>仅显示本机已上报的操作</small></div>`);
  const power = !preview && !three && viewId === "pcb";
  const copper = power && !routeOverlay && getView().copper;
  if (copper) html = archivePanel(copper) + html;
  $("activity").innerHTML = (power ? '<section class="block" id="powerPanel" hidden></section>' : "") + html;
  if (copper) bindArchive(copper);
  for (const node of $("activity").querySelectorAll("details[data-fold]")) {
    if (!open.has(node.dataset.fold)) continue;
    node.open = true;
    if (node.dataset.fold === "distance") showDistances(node);
  }
  if (power) powerPanel.sync();
}
function render() {
  const title = state.project;
  $("project").textContent = title;
  const identity = [state.board, state.pcb_id, state.baseline?.slice(0,12)].filter(Boolean).join(" / ");
  $("project").title = title + " / " + identity;
  const brand = document.querySelector("header h1");
  if (brand && state.runtime_version) {
    brand.title = "星罗引 " + state.runtime_version + " · " + identity;
    brand.dataset.runtime = state.runtime_version;
  }
  document.title = title + " · 晨曦硬件工作台";
  $("version").title = "查看版本历史及最近模型处理前后";
  writeLabel();
  $("version").textContent = inHistory() ? "回看 v" + shownState().revision : "共享草稿 v" + state.revision;
  if (!getView()) viewId = shownState().views[0].id;
  const different = baselineOf(shownState()) !== baselineOf(state);
  $("three").disabled = different;
  if (different) three = false;
  const sheets = shownState().views.filter((v) => v.id !== "pcb");
  $("sch").disabled = !sheets.length;
  for (const [id, active] of [
    ["pcb", !three && viewId === "pcb"],
    ["sch", viewId !== "pcb"],
    ["three", three],
  ])
    $(id).classList.toggle("active", active);
  $("sheets").hidden = viewId === "pcb" || !sheets.length;
  if (
    !eq(
      [...$("sheets").options].map((o) => o.value),
      sheets.map((v) => v.id),
    )
  )
    $("sheets").replaceChildren(...sheets.map((v) => new Option(v.name, v.id)));
  $("sheets").value = viewId;
  progress();
  canvas();
  tree();
  activity();
  routingPanel.sync(state.routing);
}

function switchView(id, is3d = false) {
  if (!state || !getView(id) || busy || reader.dragging || editor.dragging) return;
  const marked = pick().map((p) => p.ref);
  viewId = id;
  three = is3d;
  const mates = getView().components.filter((p) => marked.includes(p.ref));
  if (mates.length) sel = selection(mates.map((p) => p.id));
  $("search").value = "";
  $("pop").hidden = true;
  render();
}
function locate(item) {
  if (!item) return;
  const target =
    shownState().views.find((v) => v.id === item.view) ||
    shownState().views.find((v) => v.components.some((p) => item.ids?.includes(p.id)));
  if (!target) return toast("本版未找到可定位的对象");
  if (!previous) previous = { viewId, three, sel, viewport: editor.viewport };
  main.classList.remove("drawer");
  viewId = target.id;
  three = false;
  problem = item;
  sel = selection(
    (item.ids || []).filter((id) => target.components.some((p) => p.id === id)),
    item.rect,
  );
  // 同面批注保持当前筛选。仅当目标包含另一面器件时，才需要展开两面。
  const surface = $("surface").value;
  if (surface && target.components.some((p) => sel.ids.includes(p.id) && p.side !== surface))
    $("surface").value = "";
  logs = false;
  stageFilter = null;
  render();
  if (item.pins?.length) {
    // 同一焊盘对在两版上取联合视口，切换前后保持未移动的端点原位。
    const points = item.measurement && item.pair?.pins ? [...item.pins, ...item.pair.pins] : item.pins;
    const xs = points.map((p) => p[0]),
      ys = points.map((p) => p[1]);
    editor.focusGroup([], [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)]);
  } else if(!reading())editor.focusGroup(sel.ids, sel.rect);
  $("activity").scrollTop = 0;
}
function linkView() {
  const marked = pick().map((p) => p.ref);
  const target = shownState().views.find(
    (v) => (viewId === "pcb") !== (v.id === "pcb") && v.components.some((p) => marked.includes(p.ref)),
  );
  if (!target) return toast("未找到对应图板对象");
  locate({ view: target.id, ids: target.components.filter((p) => marked.includes(p.ref)).map((p) => p.id) });
}
function toggleLock() {
  if (blocked()) return;
  const parts = pick().filter((p) => !p.fixed);
  if (!parts.length) return toast("没有可更改锁定状态的器件");
  const locked = !parts.every((p) => p.locked);
  commit(parts.filter((p) => p.locked !== locked).map((p) => ({ id: p.id, locked })));
}
function history() {
  if (!state) return;
  modal(
    "草稿历史",
    replayButton() +
      state.versions
        .map((v, i) => {
          const event = state.events.find((e) => e.revision === v);
          return `<div class="spread version"><div><b>v${v}</b><span class="sub">${esc(event ? [event.time, event.actor, event.text].join(" · ") : "")}</span></div>
      ${i ? btn("version:" + v, "对比", "outline blue") : "当前稿"}</div>`;
        })
        .join(""),
  );
}
async function compare(version, event = null) {
  if (!version) return history();
  const rev = state.revision;
  try {
    const [snapshot, after] = await Promise.all([
      request(null, version),
      event ? request(null, event.revision) : null,
    ]);
    if (state.revision !== rev || busy) return toast("草稿已变化，请重新对比");
    showDiff({ snapshot, after, event, title: (after ? "处理前 v" : "历史版本 v") + version });
    $("modal").close();
  } catch (e) {
    toast(e.message);
  }
}
function showDiff(next) {
  const origin = preview?.origin || {
    viewId,
    three,
    sel,
    viewport: editor.viewport,
    surface: $("surface").value,
  };
  preview = { ...next, origin };
  $("surface").value = "";
  previous = null;
  logs = false;
  stageFilter = null;
  three = false;
  problem = null;
  issues = screenIssues(preview.snapshot);
  const diffs = differences();
  const first = diffs.find((d) => d.q)?.q;
  const focus = first
    ? shownState().views.find((v) => v.components.some((p) => p.id === first.id))?.id
    : preview.snapshot.selection.view;
  if (getView(focus)) viewId = focus;
  sel = first
    ? selection(diffs.filter((d) => d.q && getView().components.includes(d.q)).map((d) => d.q.id))
    : preview.snapshot.selection;
  render();
  $("activity").scrollTop = 0;
  editor.fit();
  const metric = measurements().find((m) => m.change && m.ids.some((id) => activeIds().includes(id)));
  if (metric) locate(metric);
}
// 延用第二版 models.js 的版本核对、锁定保护和独立预览。接受时再次由本机服务校验。
function agentView() {
  const p = state.proposal;
  if (!p || p.base_revision !== state.revision) return toast("提案已过期，请重新读取");
  const snapshot = structuredClone(state),
    rows = all(snapshot),
    seen = new Set();
  for (const change of p.changes) {
    const item = rows.find((c) => c.id === change.id);
    if (!item || item.fixed || item.locked || seen.has(item.id)) return toast("提案含未知、重复或锁定对象");
    seen.add(item.id);
    Object.assign(item, change);
  }
  showDiff({ snapshot, proposal: p, title: p.actor + " · 候选预览" });
}
function leave() {
  const { origin } = preview;
  preview = null;
  previous = null;
  problem = null;
  logs = false;
  stageFilter = null;
  sel = origin.sel;
  viewId = origin.viewId;
  three = origin.three;
  $("surface").value = origin.surface;
  issues = screenIssues(state);
  render();
  editor.restore(origin.viewport);
  $("activity").scrollTop = 0;
}
function showLogs(stage = null) {
  logs = true;
  stageFilter = stage;
  activity();
  $("activity").scrollTop = 0;
}
function showEvent(event) {
  const actions = state.versions.filter((v) => v < event.revision);
  modal(
    event.stage + " · " + event.status,
    `<div class="notice ${tone(event.status)}">${esc(event.text)}</div>
    <small>${esc(showTime(event.time))} · ${esc(event.actor)} · v${esc(event.revision)}</small>
    ${event.run ? `<small>回执 · ${esc(event.run)}</small>` : ""}
    ${event.changes?.length ? `<div class="changes">${event.changes.map((c) => `<div><b>${esc(c.ref)}</b><br>${esc(pose(c.before))}<br>→ ${esc(pose(c.after))}</div>`).join("")}</div>` : ""}
    <p>${esc(refs(event.ids))}</p><p>${esc(event.reason || event.detail || "")}</p>
    ${event.ids?.length ? btn("locateEvent:" + shownState().events.indexOf(event), "在图上定位", "primary", "fit") : ""}
    ${actions.length ? btn("version:" + actions[0], "查看前一稿", "outline", "history") : ""}`,
  );
}
function displayPreference(p) {
  if (Array.isArray(p)) return p.map(displayPreference).join("、");
  if (p && typeof p === "object")
    return Object.entries(p)
      .map(([k, v]) => k + " · " + displayPreference(v))
      .join("\n");
  return typeof p === "boolean" ? (p ? "是" : "否") : String(p ?? "");
}
function lockedParts() {
  return all(shownState()).filter((c) => c.fixed || c.locked);
}
function referenceTargets(e) {
  return shownState().views.flatMap((v) => {
    const ids = v.components.filter((c) => e.refs?.includes(c.ref)).map((c) => c.id);
    return ids.length ? [{ view: v.id, ids, name: v.name }] : [];
  });
}
// 已存历史卡片与整板识别共用只读图板预览。
const moduleImage = (title, svg) =>
  `<figure>${
    svg ? `<button type="button" title="点击切换大图" aria-pressed="false">
      <span class="spread">${title}${icon("expand")}</span><img alt="${title}预览"
      src="data:image/svg+xml;charset=utf-8,${esc(encodeURIComponent(svg))}" /></button>` :
      `<figcaption>${title}</figcaption>暂无预览`
  }</figure>`;
const moduleField = (name, value) => `<dt>${name}</dt><dd>${esc(value || "未记录")}</dd>`;
function moduleTables(card) {
  const table = (title, caption, headings, rows) =>
    `<details class="module-table"><summary>${esc(title)}</summary>
      <div class="scroll"><table>
        <caption>${esc(caption)}</caption>
        <thead><tr>${headings.map((name) => `<th scope="col">${esc(name)}</th>`).join("")}</tr></thead>
        <tbody>${rows.map((values) =>
          `<tr>${values.map((v) => `<td>${esc(v ?? "—")}</td>`).join("")}</tr>`,
        ).join("")}</tbody>
      </table></div>
    </details>`;
  const pins = [], poses = [];
  let pinCount = 0, poseCount = 0;
  for (const ref of card.members) {
    const group = card.pin_details?.[ref] || [];
    if (!group.length) pins.push([ref, "—", "缺少引脚资料", "—"]);
    for (const pin of group) {
      pinCount++;
      const net = pin.board_net && pin.net ? `${pin.board_net}（原图 ${pin.net}）` : pin.board_net || pin.net;
      pins.push([ref, pin.number, pin.name || "—", net || (pin.empty_pad_net ? "PCB 焊盘无网络" : "未标明")]);
    }
    const at = card.relative_poses?.[ref];
    if (at) poseCount++;
    const [x, y, angle, side] = at || [];
    const layer = { 1: "顶层", 2: "底层", Top: "顶层", Bottom: "底层" }[side];
    poses.push([ref, x, y, angle == null ? "—" : angle + "°", layer || "未记录"]);
  }
  return table(
    `逐脚连接 · ${pinCount} 脚`, "显示原图网络或已核实的板端网名，未标明时请复查原图。",
    ["位号", "脚号", "引脚名", "网络"], pins,
  ) + table(
    `相对位姿 · ${poseCount}/${card.members.length} 件` +
      (card.pad_count == null ? "" : ` · ${card.pad_count} 个焊盘`),
    card.anchor ? `相对 ${card.anchor} 的偏移量，单位 mil。角度与板面沿用原板。` : "未记录参考器件。",
    ["位号", "ΔX", "ΔY", "角度", "板面"], poses,
  );
}
function bindModuleZoom(detail) {
  for (const button of detail.querySelectorAll("figure button")) {
    button.onclick = () => {
      const expanded = button.closest("figure").classList.toggle("enlarged");
      button.setAttribute("aria-pressed", String(expanded));
      button.scrollIntoView({ block: "nearest" });
    };
  }
}

// 历史模块只在打开面板时读取，选卡和查找都不改变当前图板与选区。
async function showModuleCatalog(initialCard = "", inTrash = false, query = "", feedback = "", tabs = {}) {
  const context = state && { scope: state.scope, baseline: state.baseline, revision: state.revision };
  modal(
    inTrash ? "历史模块 · 回收站" : "历史模块",
    `<div id="catalog">
      <div class="inline">
        <label class="catalog-search">${icon("search")}
          <input id="moduleSearch" type="search" aria-label="查找历史模块"
            placeholder="搜索用途、型号、位号或网络，如 复位按键、AT8236" autocomplete="off" />
        </label>
        <span role="status" id="moduleCount">读取中…</span>
        <button id="moduleBin" class="outline">${inTrash ? icon("undo") + "返回模块库" : icon("trash") + "回收站"}</button>
        <button id="moduleDiscover" class="primary">${icon("chip")}整板识别</button>
        <button id="moduleReload" class="outline">${icon("refresh")}刷新</button>
      </div>
      <p id="moduleNotice" role="status" ${feedback ? "" : "hidden"} class="notice done">${esc(feedback)}</p>
      <div class="catalog-body">
        <div class="scroll">
          ${inTrash ? `<p id="moduleHelp">AI 默认检索会跳过回收站中的来源。恢复后可再次检索。</p>` :
          `<details id="moduleHelp"><summary>如何添加模块</summary>
            已有分组可在工程结构里点“提取”。也可以点“整板识别”，区分完整分区和区内局部。想复用时直接告诉 AI 需要的功能和路数。
          </details>`}
          <div id="moduleList" aria-label="模块列表"></div>
        </div>
        <section class="scroll" id="moduleDetail" aria-label="模块详情"></section>
      </div>
    </div>`,
  );
  const root = $("catalog"), search = $("moduleSearch"), list = $("moduleList"),
    detail = $("moduleDetail"), count = $("moduleCount");
  let currentId = initialCard;
  $("moduleReload").onclick = () => showModuleCatalog(currentId, inTrash, search.value, "", tabs);
  $("moduleBin").onclick = () => {
    tabs[inTrash] = { id: currentId, query: search.value };
    const next = tabs[!inTrash] || {};
    return showModuleCatalog(next.id, !inTrash, next.query, "", tabs);
  };
  $("moduleDiscover").onclick = showBoardModules;
  search.value = query;
  search.focus();

  let cards, locked = false;
  try {
    const r = await fetch("/api/modules", { cache: "no-store", signal: AbortSignal.timeout(30000) });
    const result = await r.json();
    if (!r.ok || !result.ok || !Array.isArray(result.cards))
      throw Error(result.error || "读取历史模块失败。");
    if (!root.isConnected || !$("modal").open) return;
    const supported = Array.isArray(result.trash);
    if (!supported && inTrash) throw Error("当前服务未提供回收站，请重开工作台。");
    cards = inTrash ? result.trash : result.cards;
    if (!inTrash && result.trash?.length) $("moduleBin").append(" · " + result.trash.length);
    locked = !supported;
  } catch (error) {
    count.textContent = "读取失败";
    detail.textContent = error.message + " 请刷新后重试。";
    return;
  }
  if (!root.isConnected || !$("modal").open) return;
  const statusName = {
    COMPLETE: "有原理图及全组位姿",
    SCHEMATIC_ONLY: "仅原理图",
    PARTIAL: "缺部分布局",
    REFERENCE: "仅供参考",
  };
  const normalize = moduleText;
  const sourceName = (card) => ({
    NATIVE_LIBRARY_PAGE: "原生图页", STANDALONE: "独立母版",
    EXPLICIT_ARCHIVE: "归档卡片", EXPLICIT_PROJECT: "工程卡片",
  }[card.source_type] || "历史资料");
  const sourceOrder = (card) =>
    ({ NATIVE_LIBRARY_PAGE: 0, STANDALONE: 1 }[card.source_type] ?? 2);
  cards.sort((a, b) => sourceOrder(a) - sourceOrder(b) || b.revision - a.revision);
  // 仅折叠显示。切换来源后，图纸、端口、版本和复制引用始终指向选中的同一张卡。
  const groups = new Map();
  const key = (card) => card.display_group || card.id;
  cards.forEach((card, i) => {
    if (!groups.has(key(card))) groups.set(key(card), []);
    groups.get(key(card)).push(i);
  });
  const records = cards.map((card) =>
    normalize([card.id, card.title, moduleAlias(card.title), card.description, card.source_name, card.module_id, card.source_project,
      ...Object.values(card.materials || {}).flat(),
      sourceName(card), card.original_title, moduleMaterials(card).label, ...(card.applicable_conditions || []),
      ...Object.values(card.material_proposals || {}).flatMap((p) => [p?.supplier_part, p?.mpn, p?.package, p?.value]),
      ...Object.values(card.pin_details || {}).flat().flatMap((pin) => [pin.net, pin.board_net, pin.name]),
      ...Object.values(card.supplier_parts || {}), ...card.mpns, ...card.members, ...card.ports].join(" ")),
  );
  function summary(i) {
    const card = cards[i], copies = groups.get(key(card)).length;
    const { missing, proposed } = moduleMaterials(card);
    const status = { COMPLETE: "图板齐", SCHEMATIC_ONLY: "仅原理图", PARTIAL: "缺布局" }[card.status] || "参考";
    const gaps = [missing.length && ("待补料 " + missing.length), proposed.length && ("已补选 " + proposed.length)]
      .filter(Boolean).join(" · ");
    return `<b>${esc(card.title)}</b>
      <small>${sourceName(card)} · v${esc(card.revision)} · ${card.members.length} 件${copies > 1 ? " · " + copies + " 个来源" : ""}</small>
      <span class="module-states"><span>${status}</span>${gaps ? `<span class="mt-material-label">${gaps}</span>` : ""}</span>`;
  }
  function selectCard(i) {
    const card = cards[i];
    const sources = groups.get(key(card));
    const variants = card.members.filter((ref) =>
      new Set(sources.map((j) => cards[j].pad_signatures?.[ref])).size > 1
    );
    currentId = card.id;
    for (const b of list.children) {
      const active = key(cards[b.dataset.card]) === key(card);
      b.setAttribute("aria-pressed", active);
      if (active && Number(b.dataset.card) !== i) {
        b.dataset.card = String(i);
        b.innerHTML = summary(i);
      }
    }
    detail.innerHTML = `
      <div class="spread mt-card-title"><h3>${esc(card.title)}</h3>
        <div class="mt-actions">
          <button type="button" id="moduleManage" class="${inTrash ? "primary" : "outline"}"
            ${locked || !card.id || !card.library_id ? "disabled" : ""}>
            ${inTrash ? icon("undo") + "恢复" : icon("trash") + "移入回收站"}</button>
          ${inTrash ? "" : `<button type="button" class="primary" id="moduleCopy" title="复制当前来源的模块引用">${icon("copy")}复制给 AI</button>`}
        </div></div>
      ${sources.length > 1 ? `<label class="module-sources">切换来源
        <select id="moduleSources">${sources.map((j) =>
          `<option value="${j}"${j === i ? " selected" : ""}>${sourceName(cards[j])} · v${esc(cards[j].revision)} · ${esc(cards[j].title)} · ${esc(cards[j].source_name)} ${moduleMaterials(cards[j]).label}</option>`
        ).join("")}</select></label>` : ""}
      <div id="moduleConfirm" class="mt-warn" hidden></div>
      <div role="status" id="moduleMessage">${inTrash
        ? "恢复仅作用于当前来源，原生工程和独立母版不变。"
        : "复制当前来源给 AI，说明目标板和需要的路数。图板齐全只表示资料完整。"}</div>
      ${variants.length ? `<div class="notice">各来源的焊盘几何存在差异。当前尺寸（mil）为
        ${esc(variants.map((ref) => ref + " " + (card.pad_sizes?.[ref]?.join("、") || "未记录")).join("，"))}。请核对实际封装。</div>` : ""}
      <dl class="module-facts">${moduleField("来源", `${sourceName(card)} · ${card.source_name} · v${card.revision}`)}
        ${card.description && !card.description.startsWith("原生历史图页，网络名供定位") ? moduleField("用途", card.description) : ""}
        ${card.ports.length ? moduleField("端口及网络", card.ports.join("、")) : ""}
        ${card.applicable_conditions?.length ? moduleField("使用限制", card.applicable_conditions.join("、")) : ""}
        ${moduleField("图板资料", statusName[card.status] || card.status)}</dl>
      ${moduleMaterialDetails(card)}
      <div class="module-figures">${moduleImage("原理图", card.schematic_svg)}${moduleImage("PCB 布局", card.pcb_svg)}</div>
      ${moduleTables(card)}
      <dl>${moduleField("原件型号", card.mpns.join("、"))}
        ${moduleField("原件订货号", Object.entries(card.supplier_parts || {}).map(([ref, code]) => ref + " " + code).join("、"))}
        ${moduleField("位号", card.members.join("、"))}${moduleField("模块 ID", card.id)}</dl>`;
    detail.scrollTop = 0;
    if ($("moduleSources")) $("moduleSources").onchange = (e) => selectCard(Number(e.target.value));
    const message = $("moduleMessage");
    const manage = $("moduleManage"), confirm = $("moduleConfirm");
    async function submit() {
      if (locked || !manage.isConnected || !$("modal").open || (!inTrash && confirm.hidden)) return;
      locked = true;
      const dialog = $("modal"), close = $("close"), notice = $("moduleNotice");
      const stay = (event) => event.preventDefault();
      dialog.addEventListener("cancel", stay);
      close.disabled = root.inert = true;
      confirm.hidden = true;
      manage.disabled = true;
      message.textContent = inTrash ? "正在恢复…" : "正在移入回收站…";
      let result;
      try {
        result = await moduleCatalogAction(context, inTrash ? "restore" : "trash", card);
      } catch (error) {
        notice.hidden = false;
        notice.className = "notice fail";
        notice.textContent = error.message + " 请刷新列表并核对结果。";
        message.textContent = "未核实操作结果。";
        return;
      } finally {
        close.disabled = root.inert = false;
        dialog.removeEventListener("cancel", stay);
      }
      if (!root.isConnected || !dialog.open) return;
      const other = sources.find((j) => j !== i);
      const action = inTrash ? "已恢复" : "已移入回收站";
      return showModuleCatalog(cards[other]?.id, inTrash, search.value,
        result.message || `「${card.title}」的${sourceName(card)}${action}。`, tabs);
    }
    manage.onclick = inTrash ? submit : () => {
      manage.disabled = true;
      confirm.innerHTML = `
        <b>将「${esc(card.title)}」的当前来源移入回收站？</b>
        <p>${sourceName(card)} · v${esc(card.revision)} · ${esc(card.source_name)} · ${esc(card.id)}</p>
        <p>仅从 AI 默认检索中移除此来源。原生工程和独立母版保留，其他来源不受影响，可从回收站恢复。</p>
        <div class="mt-actions"><button type="button" id="moduleCancel">取消</button>
          <button type="button" id="moduleConfirmTrash">确认移入回收站</button></div>`;
      confirm.hidden = false;
      $("moduleCancel").onclick = () => {
        confirm.hidden = true;
        confirm.replaceChildren();
        manage.disabled = false;
        manage.focus();
      };
      $("moduleCancel").focus();
      $("moduleConfirmTrash").onclick = submit;
    };
    if (!inTrash) $("moduleCopy").onclick = async () => {
      const { missing, proposed } = moduleMaterials(card);
      const reference = [
        "历史模块引用 card_id=" + card.id + "（" + card.title + "，" + sourceName(card) + "，v" + card.revision + "）。",
        "请按此来源核对目标板已有器件、接口和工况，勿重复落图。",
        missing.length ? "缺料 " + missing.join("、") + "。复用时请自行查选并记录替代依据。" : "",
        proposed.length ? "请按实际工况复核已有补料建议。" : "",
        "按当前委托范围执行，未委托写入时只预览，不改历史库。",
      ].filter(Boolean).join("");
      try {
        await navigator.clipboard.writeText(reference);
        message.textContent = "已复制模块引用，请粘贴到模型对话。";
      } catch {
        const text = document.createElement("textarea");
        text.readOnly = true;
        text.value = reference;
        message.replaceChildren("请手动复制以下引用", text);
        text.select();
      }
    };
    bindModuleZoom(detail);
  }
  function filterCards() {
    const terms = moduleWords(search.value);
    const preferred = cards.findIndex((c) => c.id === currentId);
    const indices = [];
    for (const group of groups.values()) {
      const match = group.includes(preferred) && moduleMatches(records[preferred], terms)
        ? preferred : group.find((i) => moduleMatches(records[i], terms));
      if (match !== undefined) indices.push(match);
    }
    count.textContent = `${indices.length} / ${groups.size} 组`;
    list.innerHTML = indices.map((i) =>
      `<button data-card="${i}" aria-pressed="${i === preferred}">${summary(i)}</button>`
    ).join("");
    if (indices.length) {
      const chosen = indices.includes(preferred) ? preferred : indices[0];
      if (chosen !== preferred || !$("moduleManage") || !$("moduleConfirm")?.hidden) selectCard(chosen);
      list.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: "nearest" });
    }
    else detail.textContent = cards.length ? "没有匹配的模块，请换个关键词。" : inTrash ? "回收站为空。" :
      "暂无已保存的模块。点上方“整板识别”从当前工程提取。";
  }
  list.onclick = (event) => {
    const button = event.target.closest("[data-card]");
    if (button) selectCard(Number(button.dataset.card));
  };
  search.oninput = filterCards;
  filterCards();
}

function rules(metric = null) {
  if (!state) return;
  const s = shownState();
  const proof = s.evidence || [];
  const matches = metric
    ? proof.filter(
        (e) =>
          !e.outdated && (e.source === metric.source || e.refs?.some((ref) => metric.refs?.includes(ref))),
      )
    : proof;
  const items = matches
    .map((e) => {
      const targets = e.outdated ? [] : referenceTargets(e);
      return `<article class="reference">
      <div><span class="stamp">${esc(e.outdated ? "待重新核对" : e.kind || "已上报")}</span> <b>${esc(e.source)}</b>${e.outdated ? ' <strong class="wait">已失效</strong>' : ""}</div>
      <p>${esc(e.finding)}</p>
      <small>${esc([e.refs?.join("、"), e.actor].filter(Boolean).join(" · "))}</small>
      <div class="buttons">${targets.map((t, i) => btn("reference:" + proof.indexOf(e) + ":" + i, t.name, "link", "fit")).join("")}</div>
    </article>`;
    })
    .join("");
  const label =
    (inHistory() ? "历史版本 " : preview?.proposal && !preview.current ? "候选 · 基于 " : "") +
    "v" +
    s.revision;
  if (metric) {
    modal(
      "距离依据 · " + label,
      `<b>${esc(metric.text || metric.net)}</b>
    <div class="notice">${esc(metric.reason || "与本版实读对照，距离变化不代表已布线长度。")}</div>
    ${metric.source ? `<details ${matches.length ? "" : "open"}><summary>测量来源</summary><p>${esc(metric.source)}</p></details>` : ""}
    <h3>相关资料</h3>${items || "<p>本版没有关联的手册记录。</p>"}${btn("rules", "完整设计规范", "outline", "book")}`,
    );
    return;
  }
  const pref = displayPreference(s.preferences);
  const fixed = lockedParts()
    .map((c, i) =>
      btn(
        "locked:" + i,
        c.ref +
          " · " +
          (c.fixed ? "固定" : "锁定") +
          " · " +
          s.views.find((v) => v.components.includes(c)).name,
        "outline blue",
        "fit",
      ),
    )
    .join("");
  const zones = s.zones
    .map((z, i) => {
      const [x, y, a, b] = z.rect;
      const unit = getView(z.view)?.unit;
      const factor = unit === "mil" ? 0.0254 : 1;
      const size =
        [a - x, b - y].map((n) => +(n * factor).toFixed(3)).join(" × ") +
        " " +
        (unit === "mil" ? "mm" : unit);
      return `<div class="spread reference"><div><b>${esc(z.text)}</b><small>${esc([size, z.verified ? "实读复核" : "草稿", z.owner_designator && "仅允许本体 " + z.owner_designator].filter(Boolean).join(" · "))}</small></div>${btn("zoneAt:" + i, "定位", "link", "fit")}</div>`;
    })
    .join("");
  modal(
    "设计规范 · " + label,
    `
    <h3>工程规则</h3><div class="notice">${esc(s.rules?.join("\n") || "暂无工程规范")}</div>
    <h3>用户偏好</h3><p class="pref">${esc(pref || "本版无单独记录")}</p>
    <h3>锁定与预留区</h3>${fixed ? `<div class="buttons fixed">${fixed}</div>` : ""}${zones || (!fixed ? "本版未设置" : "")}
    <h3>资料与假设 · ${matches.length}</h3>${items || "本版未上报依据"}`,
  );
}
function layers() {
  const choices = {
    labels: "位号",
    pads: "引脚与焊盘",
    pins: "脚号",
    ...(viewId==="pcb"?{nets: "PCB 飞线（连接示意）"}:{netLabels:"网络标注"}),
    marks: "问题标记",
  };
  $("pop").innerHTML = Object.entries(choices)
    .map(
      ([k, t]) =>
        `<label><input data-layer="${k}" type="checkbox" ${editor.layers[k] ? "checked" : ""}>${esc(t)}</label>`,
    )
    .join("");
  $("pop").hidden = !$("pop").hidden;
}
// 仅在此浏览器的当前本机站点记住装饰开关，不改工程或草稿。
const dawnKey = "chenxi.workbench.decor";
const rootStyle = document.documentElement.classList;
try {
  rootStyle.toggle("no-dawn", localStorage.getItem(dawnKey) === "off");
} catch {
  // 禁用站点存储时，本页仍可切换。
}
function setup() {
  const hint = three
    ? "拖动查看不同角度。检查选区或添加批注，请先切回 PCB。"
    : viewId === "pcb"
      ? "选中器件后，点右侧的网络名高亮焊盘，或点「原理图定位」查看接线。"
      : reading()
        ? "点网名查看跨页引脚。整理视图按实际接网重排，移动器件请切换到「原图编辑」。"
        : "原图编辑保留原生坐标。移动器件后，请复查原图导线和引脚的连接。";
  modal(
    "晨曦 · 操作指南与显示设置",
    `<div class="guide-tip"><img src="chenxi.png" alt=""><div><h3>${three ? "三维预览" : viewId === "pcb" ? "PCB 布局" : "原理图"}小提示</h3><p>${hint}</p></div></div>
    <section class="guide-text">
      <h3>把批注交给模型</h3>
      <p>选中器件或划定区域，按 <kbd>N</kbd> 写下要求。等到显示「已暂存」，回到原对话说「继续」。网页只保存本机草稿，不写入正式工程。</p>
      <h3>选择与移动</h3>
      <p>向右框选完全包含的器件，向左框选相交器件。按住 <kbd>Shift</kbd> 加选，拖动时按 <kbd>Alt</kbd> 暂停吸附。右键平移，滚轮缩放。</p>
      <div class="guide-keys">${[["方向键","按网格平移"],["空格","旋转"],["F","换面"],["L","锁定"],["Home","全图"],["Esc","退出工具或对比"]].map(([key, text]) => `<span><kbd>${key}</kbd> ${text}</span>`).join("")}</div>
      <small>未解析的符号和封装用包围框表示。飞线只表示连接关系。</small>
    </section>
    <div class="guide-foot"><label><input id="dawnDecor" type="checkbox">显示晨曦插画</label>${$("layers").disabled ? "" : btn("layerMenu", "调整显示图层", "outline", "layers")}</div>`,
  );
  $("dawnDecor").checked = !rootStyle.contains("no-dawn");
  $("dawnDecor").onchange = ({target}) => {
    rootStyle.toggle("no-dawn", !target.checked);
    try {
      localStorage.setItem(dawnKey, target.checked ? "on" : "off");
    } catch {
      // 保留本页即时效果。
    }
  };
}
let routeOverlay = null;
const powerPanel = createPowerPanel({
  $, esc, locate, getState:()=>state, getView:()=>getView("pcb"),
  getMilPerPixel:()=>editor.milPerPixel, padXY:(c,p)=>editor.padXY(c,p),
  redraw:()=>{logs=false; stageFilter=null; render(); $("activity").scrollTop=0;},
});
async function showTrial() {
  const response = await fetch("/api/routing?paths=1", {cache:"no-store",signal:AbortSignal.timeout(15000)});
  const data = await response.json();
  if (!response.ok || !data.ok) throw Error(data.error || "读取试布线路失败");
  if (data.route.revision !== state.revision || data.route.id !== state.routing?.id || preview)
    throw Error("试布版本已变化，请刷新并核对最新结果");
  routeOverlay = data;
  switchView("pcb");
}
const routingPanel = createRoutePanel({
  $, esc, modal, toast, refresh: () => refresh(true), getState: () => state,
  getTerritory: () => powerPanel.snapshot(),
  canRun: () => {
    if (preview) return "关闭版本对比后可对当前草稿试布";
    if (failed || busy || !state || state.busy || $("save").classList.contains("bad"))
      return "请先核对工程状态，等草稿同步完成";
    return "";
  },
  getOverlay: () => !!routeOverlay,
  toggleOverlay: async (show) => {
    if (show) {
      await showTrial();
    } else {
      routeOverlay = null;
      canvas();
    }
  },
});
$("routeLegend").onclick = () => { routeOverlay = null; canvas(); };
const actions = {
  route: () => routingPanel.open(),
  endTrace: () => traceNet(editor.net),
  switchSheet:()=>$(reading()?"editSheet":"readSheet").click(),
  replay: () => {
    const e = replayEvent();
    if (e)
      compare(
        state.versions.find((v) => v < e.revision),
        e,
      );
  },
  rules: () => rules(),
  basis: (i) => rules(measurements()[i]),
  reference: (indices) => {
    const [e, t] = indices.split(":");
    $("modal").close();
    locate(referenceTargets(shownState().evidence[e])[t]);
  },
  zoneAt: (i) => {
    $("modal").close();
    locate(shownState().zones[i]);
  },
  locked: (i) => {
    $("modal").close();
    locate({ ids: [lockedParts()[i].id] });
  },
  baseline: showBaseline,
  stage: (i) => {
    const step = stagesOf(shownState())[i];
    checkFilter = step.kind === "check";
    showLogs(step.stage);
  },
  stageAt: () => locate(filteredStage()),
  geometryIssue: () => locate(issues.find((i) => i.origin)),
  problems: () => {
    const item =
      issues.find((i) => i.ids?.length || i.rect) || issues[0] || measurements().find((m) => m.regressed);
    if (item) locate(item);
  },
  regression: () => locate(measurements().find((m) => m.regressed)),
  measureAt: (i) => locate(measurements()[i]),
  dismissNote: () => {
    unsent = null;
    activity();
  },
  resumeNote: () => {
    if (!unsent || busy || state.busy) return;
    if (failed) {
      refresh(true);
      return;
    }
    const old = unsent.selection;
    locate(old);
    note();
    if ($("content")) {
      $("content").value = unsent.note;
      $("content").dataset.recovered = "true";
      if ($("reserve")) $("reserve").checked = !!unsent.zone;
    }
  },
  reload: () => {
    $("modal").close();
    refresh(true);
  },
  saveNote,
  note,
  linkView,
  logs: () => showLogs(),
  leave,
  toPcb: () => switchView("pcb"),
  back: () => {
    const old = previous;
    previous = null;
    problem = null;
    viewId = old.viewId;
    three = old.three;
    sel = old.sel;
    render();
    if (old.viewport) editor.restore(old.viewport);
    else editor.fit();
  },
  layerMenu: () => {
    $("modal").close();
    layers();
  },
  zone: () => {
    if (blocked()) return;
    if (reading()) sheetMode(false);
    if (!reading()) document.querySelector("[data-tool=zone]").click();
  },
  proposal: agentView,
  swap: () => {
    preview.current = !preview.current;
    issues = screenIssues(shownState());
    previous = null;
    const matching = problem?.measurement && measurements().find((m) => m.key === problem.key && m.pair);
    if (matching && viewId === matching.view && !three) {
      problem = matching;
      sel = selection(matching.ids);
      previous = { viewId, three: false, sel: shownState().selection };
      render();
      return;
    }
    if (problem?.measurement && !matching) toast("另一版无匹配测量，已取消焊盘定位");
    const changes = differences()
      .map((d) => (preview.current ? d.p : d.q))
      .filter(Boolean);
    sel = selection(changes.filter((p) => getView()?.components.includes(p)).map((p) => p.id));
    problem = null;
    render();
  },
  accept: () => save({ accept: preview.proposal.id }),
  reject: () => save({ reject: preview.proposal.id }),
  restore: () => save({ restore: preview.snapshot.revision }),
  issue: (i) => locate(issues[i]),
  noteAt: (i) => locate(shownState().notes[i]),
  diff: (index) => {
    const pair = differences()[index];
    if (!pair) return;
    if (!(preview.current ? pair.p : pair.q)) actions.swap();
    locate({ ids: [(preview.current ? pair.p : pair.q).id] });
  },
  event: (i) => showEvent(shownState().events[i]),
  locateEvent: (i) => {
    $("modal").close();
    locate(shownState().events[i]);
  },
  version: (i) => compare(Number(i)),
};
document.addEventListener("click", (e) => {
  if (!e.target.closest("#layers,#pop,[data-act=layerMenu]")) $("pop").hidden = true;
  const tag=e.target.closest("#canvas [data-trace]");
  if(tag&&state&&$("canvas").classList.contains("select")) return traceNet(tag.dataset.trace);
  const b = e.target.closest("button");
  if (!b || !state) return;
  if (b.dataset.structure != null) {
    void showProjectModules(getView(), b.dataset.structure);
    return;
  }
  if (b.dataset.pinOwner) {
    const id=b.dataset.pinOwner;
    const v=shownState().views.find(w=>w.components.some(p=>p.id===id));
    if(!v||busy||blocked())return;
    const n=editor.net;
    if(v.id!==viewId)switchView(v.id);
    revealParts([id]);
    editor.setNet(n);
    select([id]);
    if(!reading())editor.focusGroup([id]);
    return;
  }
  const { act, group, ids, stage, net } = b.dataset;
  if (act) {
    const [key, ...args] = act.split(":");
    actions[key]?.(args.join(":"));
  } else if (group != null) {
    if (expanded.has(group)) expanded.delete(group);
    else expanded.add(group);
    tree();
  } else if (ids) {
    const list = JSON.parse(ids);
    if (busy || editor.dragging) return;
    revealParts(list);
    if (preview || three) {
      sel = selection(list);
      render();
    } else select(list);
    if(!reading())editor.focusGroup(list);
    main.classList.remove("drawer");
  } else if (stage) showLogs(stage);
  else if (net) traceNet(net);
});
$("pop").onchange = (e) => {
  editor.layers[e.target.dataset.layer] = e.target.checked;
  editor.draw();
};
$("close").onclick = () => $("modal").close();
$("refresh").onclick = () => refresh(true);
$("version").onclick = $("versions").onclick = history;
$("compare").onclick = () => state && compare(state.versions[1]);
$("copyHandoff").onclick = copyHandoff;
$("prefs").onclick = setup;
$("dawnGuide").onclick = setup;
$("fold").onclick = () => {
  main.classList.add("folded");
  main.classList.remove("drawer");
};
$("unfold").onclick = () => {
  main.classList.remove("folded");
  main.classList.toggle("drawer");
};
$("expand").onclick = () => main.classList.toggle("full");
$("rules").onclick = () => rules();
$("modules").onclick = () => showModuleCatalog();
$("identifyModules").onclick = showBoardModules;
$("search").oninput = () => state && tree();
$("layers").onclick = layers;
$("undo").onclick = () => {
  if (!blocked() && undo.length) save({ restore: undo.at(-1) }, "undo");
};
$("redo").onclick = () => {
  if (!blocked() && redo.length) save({ restore: redo.at(-1) }, "redo");
};
$("sch").onclick = () => {
  if (!state) return;
  const selected = pick().map((p) => p.ref);
  const sheets = shownState().views.filter((v) => v.id !== "pcb");
  const v = sheets.find((v) => v.components.some((p) => selected.includes(p.ref))) || sheets[0];
  if (v) switchView(v.id);
};
$("pcb").onclick = () => switchView("pcb");
$("three").onclick = () => {
  meshError = "";
  switchView("pcb", true);
};
function sheetMode(read){
  if(!state||viewId==="pcb"||busy||reader.dragging||editor.dragging)return;
  preferReading=read;
  if(read && (problem?.pins?.length||problem?.rect))problem=null;
  render();
  if(!read){
    if(sel.view===viewId && (sel.rect||sel.ids.length))editor.focusGroup(sel.ids,sel.rect);
    else editor.fit();
  }
}
$("readSheet").onclick=()=>sheetMode(true);
$("editSheet").onclick=()=>sheetMode(false);
const camera = () => (reading()?reader:three && scene && assembly ? assembly : editor);
$("fit").onclick = () => camera().fit();
$("plus").onclick = () => camera().scale(1.25);
$("minus").onclick = () => camera().scale(0.8);
$("sheets").onchange = (e) => switchView(e.target.value);
$("lock").onclick = toggleLock;
$("rotate").onclick = () => {
  if (!blocked()) editor.adjust({ turn: 90 });
};
$("flip").onclick = () => {
  if (!blocked() && viewId === "pcb") editor.adjust({ side: "flip" });
};
$("annotate").onclick = note;
$("clear").onclick = () => select([]);
$("current").onclick = () => {
  if (state) {
    stageFilter = null;
    logs = false;
    activity();
  }
};
$("history").onclick = () => state && showLogs();
document.addEventListener("keydown", (ev) => {
  if (!state || $("modal").open || ev.target.closest("input,textarea,select,[contenteditable]"))
    return;
  const key = ev.key.toLowerCase();
  if (ev.ctrlKey || ev.metaKey) {
    if (!ev.altKey && !editor.dragging && !reader.dragging && (key === "z" || key === "y")) {
      ev.preventDefault();
      $(key === "y" || ev.shiftKey ? "redo" : "undo").click();
    }
    return;
  }
  if (key === "escape") {
    if (preview) leave();
    else if (main.classList.contains("full")) main.classList.remove("full");
    else {
      editor.cancel();
      editor.setNet("");
      $("pop").hidden = true;
      canvas();activity();
    }
  } else if (key === "home") camera().fit();
  else if (!preview && !three && !busy && !failed && !editor.dragging) {
    if (key === "n") note();
    if (key === "l") toggleLock();
    if (reading())return;
    if (key === "f") $("flip").click();
    if (key === "r" || (key === " " && ev.target.tagName !== "BUTTON")) {
      ev.preventDefault();
      editor.adjust({ turn: ev.shiftKey ? -90 : 90 });
    }
    const step = editor.step();
    const move = { arrowleft: [-step, 0], arrowright: [step, 0], arrowup: [0, step], arrowdown: [0, -step] }[
      key
    ];
    if (move && activeIds().length) {
      ev.preventDefault();
      editor.adjust({ dx: move[0], dy: move[1] });
    }
  }
});
// 本机链接只展开当前版本已有的试布结果，绝不自动发起试布或接受候选。
refresh().then(async () => {
  const mode = new URLSearchParams(location.search).get("trial");
  if (state && mode === "domains") {
    switchView("pcb");
    $("powerToggle").click();
    return;
  }
  if (!state || !["L2","L3","power","all"].includes(mode)) return;
  try {
    await showTrial();
    if (mode === "power") $("powerToggle").click();
    if (mode === "L2" || mode === "L3") {
      if (routeOverlay?.route.stackup?.count !== 4) return toast("当前没有四层试布，已显示全部层");
      $("surface").value = mode === "L2" ? "Inner1" : "Inner2";
      canvas();
    }
  } catch (e) { toast(e.message); }
});
// 试布只追加事件。无需修改草稿版本即可刷新正在进行的步骤。
const trialBusy = () => state?.routing?.status === "running" || state?.routing?.feedback?.running;
setInterval(() => { if (!trialBusy()) refresh(); }, 2500);
setInterval(() => { if (trialBusy()) refresh(); }, 550);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
