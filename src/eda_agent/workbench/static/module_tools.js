"use strict";

// 工程结构和自动识别共用服务端候选，不从画布选区或筛选结果拼出器件集合。
// 检索只定位来源。全角、带空格的单位和方位说法归一，绝不据此推断接线。
function moduleText(text) {
  return String(text ?? "").normalize("NFKC").toLowerCase()
    .replace(/(\d+(?:\.\d+)?)\s+(mv|ma|v|a|nf|uf|pf|mhz|khz)\b/g, "$1$2")
    .replace(/([左右])(?:路|侧|边)(?=电机驱动|驱动|电机|$)/g, "$1侧");
}

function moduleWords(input) {
  return moduleText(input).trim().replace(/[。?!]+$/, "")
    .replace(/^(?:请)?(?:帮我)?(?:沿用|复用|查找|找出|找一下|用(?=上次|以前|之前|原来))\s*(?:上次的?|以前的?|之前的?|原来的?)?/, "")
    .replace(/([a-z0-9])(?=[\u4e00-\u9fff])/g, "$1 ")
    .replace(/([\u4e00-\u9fff])(?=[a-z]+\d)/g, "$1 ")
    .replace(/([\u4e00-\u9fff]{2}|\s)(?:电路|模块)(?=$|\s)/g, "$1")
    .replace(/(按键|复位)(?=复位|按键)/g, "$1 ")
    .replace(/([左右][侧前后])(?=电机驱动|驱动|电机)/g, "$1 ")
    .split(/[\s,;\/|+、·]+/).filter(Boolean);
}

function moduleMatches(record, terms) {
  return terms.every((t) => {
    if (/^[a-z0-9_]+(?:[.-][a-z0-9_]+)*\*$/.test(t)) {
      return new RegExp("(^|[^a-z0-9_.-])" + t.slice(0, -1).replace(/\./g, "\\.")).test(record);
    }
    if (!record.includes(t)) return false;
    if (!/\d/.test(t) || !/^[a-z0-9_]+(?:[.-][a-z0-9_]+)*$/.test(t)) return true;
    return new RegExp("(^|[^a-z0-9_.-])" + t.replace(/\./g, "\\.") + "(?![a-z0-9_.-])").test(record);
  });
}

function moduleAlias(text) {
  return /桥式驱动|[左右](路|侧|边|前|后)驱动|电机驱动/.test(text) ? "电机驱动 motor driver" : "";
}

function moduleScopeText(x) {
  if (!x.frame_count) return "";
  return x.members.length === x.frame_count
    ? "完整分区 · "
    : "区内局部 " + x.members.length + "/" + x.frame_count + " · ";
}

function moduleNameIssue(name) {
  const value = name.trim();
  if (!value || [...value].length > 48) return "模块名请填写 1 至 48 个字";
  if (/[<>:"/\\|?*\u0000-\u001f\u007f]/.test(name)) return "名称请勿使用路径符号、问号、双引号或星号";
  if (value.endsWith(".")) return "名称请勿以英文句号结尾";
  return "";
}

function moduleSuggestedName(title) {
  const clean = (title || "").replace(/[<>:"/\\|?*\u0000-\u001f\u007f]/g, "·").trim();
  return [...clean].slice(0, 48).join("").replace(/\.+$/, "").trim();
}

function moduleNetFields(info, fallback) {
  const groups = { EXTERNAL: [], INTERNAL: [], UNRESOLVED: [] };
  if (Array.isArray(info)) groups.EXTERNAL = info;
  else
    for (const [net, entry] of Object.entries(info || {})) {
      const kind = entry?.kind;
      if (kind === "EXTERNAL" || kind === "INTERNAL" || kind === "UNRESOLVED") groups[kind].push(net);
      else groups.UNRESOLVED.push(net);
    }
  if (!groups.EXTERNAL.length && !groups.INTERNAL.length && !groups.UNRESOLVED.length) {
    return moduleField("端口", (fallback || []).join("、"));
  }
  const labels = { EXTERNAL: "端口", INTERNAL: "内网", UNRESOLVED: "待核" };
  return Object.entries(groups)
    .map(([kind, names]) => (names.length ? moduleField(labels[kind], names.join("、")) : ""))
    .join("");
}

// 仅在新接口明确区分了所有缺项时，允许缺料卡片进入个人收藏。
function moduleMaterialOnly(data) {
  return Array.isArray(data?.material_missing) && data.material_missing.length > 0 &&
    Array.isArray(data.blocking_missing) && data.blocking_missing.length === 0 &&
    Array.isArray(data.missing) && data.missing.length > 0 &&
    data.missing.every((x) => data.material_missing.includes(x));
}

function modulePreviewIssue(item, kind = "native") {
  if (item.error) return item.error;
  if (!item.preview) return "正在核对图板与物料…";
  const data = item.preview;
  if (!data.token || !Array.isArray(data.missing)) return "缺少预览凭据或核对结果，请重新识别。";
  if (moduleMaterialOnly(data)) {
    if (kind === "personal") return "";
    return "待补料 · " + data.material_missing.join("、") +
      "。可保存为个人卡片，复用时由 AI 核实补料。补齐前不能追加到嘉立创历史库。";
  }
  if (Array.isArray(data.blocking_missing) && data.blocking_missing.length) {
    const materials = data.material_missing?.length ? "。待补料 · " + data.material_missing.join("、") : "";
    return "暂不能保存 · " + data.blocking_missing.join("、") + materials;
  }
  if (data.missing.length) return "暂不能保存 · " + data.missing.join("、") + "。请重新识别并核对缺项。";
  if (data.blocking_missing?.length || data.material_missing?.length || data.card?.missing_materials?.length)
    return "缺项与预览结果不一致，请重新识别。";
  return "";
}

function moduleSaveIssue(items, kind = "native") {
  if (!items.length) return "请选择至少一组";
  const names = new Set();
  let materialIssue = "";
  for (const [i, item] of items.entries()) {
    const name = item.name.trim() || item.entry?.title || "未命名";
    const anchor = item.entry?.anchor;
    const label = `第 ${i + 1} 组「${name}」${anchor && !name.includes(anchor) ? "（" + anchor + "）" : ""}　`;
    const issue = modulePreviewIssue(item, "personal") || moduleNameIssue(item.name);
    if (issue) {
      const hint = items.length > 1 && item.preview?.blocking_missing?.length
        ? "。可先移出此组，继续核对其他模块。" : "";
      return label + issue + hint;
    }
    if (kind !== "personal" && !materialIssue && moduleMaterialOnly(item.preview))
      materialIssue = label + modulePreviewIssue(item);
    const key = item.name.trim().normalize("NFKC").toLowerCase();
    if (names.has(key)) return label + "本次有同名模块，请分别命名。";
    names.add(key);
  }
  return materialIssue;
}

async function historyRequest(context, action, fields = {}) {
  const writing = ["save", "trash", "restore"].includes(action);
  let response, data;
  try {
    response = await fetch("/api/history", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Workbench": "history" },
      body: JSON.stringify({ ...fields, ...context, action }),
      ...(writing ? {} : { signal: AbortSignal.timeout(90000) }),
    });
    if (response.status === 404) throw Error("版本过旧");
    data = await response.json();
  } catch (error) {
    if (response?.status === 404) throw Error("此窗口仍在使用旧工作台，请重新打开本工程。");
    if (writing) throw Error("未取得操作回执，结果待核。请先刷新历史模块核对，不要重复提交。");
    throw Error("本机服务未返回有效结果，请检查连接后重新识别。");
  }
  if (!response.ok || data?.ok !== true) {
    throw Error(
      data?.error || data?.message || (writing ? "保存未核实，请先检查目标库。" : "未能核对本次识别。"),
    );
  }
  return data;
}

// 不从分组或第一张卡推断来源。只用打开列表时的工程身份和选中卡片的库身份。
async function moduleCatalogAction(context, action, card) {
  if (!["trash", "restore"].includes(action) || !card.id || !card.library_id)
    throw Error("无法核实卡片来源，请刷新历史模块。");
  if (!state || !context?.scope || !context.baseline || !Number.isInteger(context.revision) ||
      ["scope", "baseline", "revision"].some((key) => context[key] !== state[key]))
    throw Error("工程或版本已变化，请刷新后重新核对来源。");
  if (busy || failed || unsent || preview || state.busy)
    throw Error("请先结束预览并等待草稿同步，再刷新历史模块。");
  return historyRequest(context, action, { id: card.id, library_id: card.library_id });
}

function moduleMaterials(card) {
  const parts = card.material_proposals || {};
  const refs = card.missing_materials || [];
  const proposed = refs.filter((ref) => parts[ref]?.supplier_part);
  const missing = refs.filter((ref) => !parts[ref]?.supplier_part);
  const label = [missing.length ? "待补料" : "", proposed.length ? "已补选" : ""].filter(Boolean).join(" · ");
  return { label, missing, proposed };
}

function moduleMaterialDetails(card) {
  const { missing, proposed } = moduleMaterials(card);
  const rows = proposed.map((ref) => {
    const part = card.material_proposals[ref];
    const info = [part.supplier_part, part.mpn, part.package, part.value].filter(Boolean).join(" · ");
    return `<li><b>${esc(ref)}</b>　${esc(info)}${part.note ? `<p>${esc(part.note)}</p>` : ""}</li>`;
  });
  return (missing.length
    ? `<p class="mt-warn">待补料　${esc(missing.join("、"))}。复用时由 AI 查料、按位号核对并记录选用依据。</p>` : "") +
    (rows.length ? `<div class="mt-proposals"><b>已补选，复用前核对</b>
      <span>以下为建议物料，原件记录保持不变。</span><ul>${rows.join("")}</ul></div>` : "");
}

// 整批核对后逐项提交。只有收到明确成功回执才允许继续下一项。
async function saveModuleQueue(context, items, kind, before, after) {
  const problem = moduleSaveIssue(items, kind);
  if (problem) throw Error(problem);
  for (const item of items) {
    const title = item.name.trim();
    if (!before(title)) break;
    const data = await historyRequest(context, "save", {
      id: item.entry.id,
      token: item.preview.token,
      title,
      kind,
    });
    after(data, title);
  }
}

function showBoardModules() {
  return openModulePicker(null);
}

function showProjectModules(view, group) {
  const parts = group ? view.components.filter(p => (p.module || "未分组") === group) : view.components;
  return openModulePicker({ view: view.id, group, refs: parts.map(p => p.ref) });
}

function structureChoice(rows, target) {
  if (target.view === "pcb" && !target.group) return null;
  const refs = new Set(target.refs);
  const matches = rows.filter(row =>
    (target.view === "pcb" || "sch:" + row.page === target.view) &&
    (target.group ? row.structure_group === target.group || row.structure_group === null
      : row.structure_group === null) &&
    row.members.length === refs.size && row.members.every(ref => refs.has(ref)));
  return matches.length === 1 ? matches[0] : null;
}

async function openModulePicker(structure) {
  const base = state;
  const blocked =
    !base ||
    busy ||
    failed ||
    unsent ||
    preview ||
    base.busy ||
    [base.write_status, base.baseline_status].some((x) => ["结果待核", "已写入待核"].includes(x));
  if (blocked) {
    const reason = preview
      ? "请先关闭版本对比或提案预览，再识别当前工程。"
      : "请等待草稿同步、处理未保存的批注或核实工程状态，再重新识别。";
    if ($("modal").open) modal("暂不能识别", '<p role="alert">' + esc(reason) + "</p>");
    else toast(reason);
    return;
  }
  const context = { scope: base.scope, baseline: base.baseline, revision: base.revision };
  const host = [base.project, base.board].filter(Boolean).join(" / ");
  modal(
    structure ? "从工程结构提取" : "整板识别",
    '<div id="moduleTools"><p role="status">' +
      (structure ? "正在读取原理图页和分组…" : "正在读取整板连接，识别可提取的电路…") + "</p></div>",
  );
  const root = $("moduleTools");
  const live = () => root.isConnected && $("modal").open;
  const current = () => live() && Object.keys(context).every((k) => state?.[k] === context[k]);
  const check = () => {
    if (!current()) throw Error("工程或草稿已变化，请刷新工作台后重新识别。");
  };
  const libraryLink =
    '<button type="button" id="mtLibrary" class="outline">' + icon("modules") + "历史模块</button>";
  const openLibrary = (id = "") => {
    if (live()) showModuleCatalog(id);
  };
  const note = (text) => '<p class="mt-warn" role="alert">' + esc(text) + "</p>";
  function empty(message) {
    if (!live()) return;
    root.innerHTML =
      '<div class="mt-bar"><b>' + esc(host) + "</b>" + libraryLink + "</div>" + note(message);
    $("mtLibrary").onclick = () => openLibrary();
  }

  let scan;
  try {
    scan = await historyRequest(context, structure ? "structure" : "scan");
    check();
    if (!Array.isArray(scan.candidates) || !scan.candidates.length) {
      return empty(scan.message || "没有找到可单独提取的电路，请核对来源工程和图板资料。");
    }
  } catch (error) {
    empty(error.message);
    return;
  }

  const initial = structure && structureChoice(scan.candidates, structure);
  const ambiguous = structure && (structure.group || structure.view !== "pcb") && !initial;
  if (initial) scan.candidates = [initial, ...scan.candidates.filter(row => row !== initial)];
  const groups = scan.candidates.map((entry, i) => ({
    entry,
    i,
    name: moduleSuggestedName(entry.title),
    checked: entry === initial,
    error: "",
    preview: null,
    terms: moduleText([
      entry.title,
      entry.anchor,
      entry.frame_count === entry.members.length ? entry.frame_title : "",
      moduleAlias(entry.title + " " + (entry.frame_count === entry.members.length ? entry.frame_title || "" : "")),
      ...(entry.signal_names || []),
      ...Object.values(entry.supplier_parts || {}),
      ...entry.members,
      ...(entry.mpns || []),
      ...Object.keys(entry.ports || {}),
      ...Object.values(entry.ports || {})
        .flat()
        .filter((x) => typeof x === "string"),
      // 同义检索不更改识别结果和电路属性。
      entry.title?.includes("桥式驱动") ? "电机" : "",
      entry.title?.includes("供电入口") ? "电源入口 电源输入" : "",
      /^(?:N?RST|RESET)(?:_|$|[0-9])/i.test(entry.anchor) ||
      Object.values(entry.ports || {}).flat().some((n) => /^(N?RST|RESET)$/i.test(n))
        ? "复位" : "",
    ]
      .filter(Boolean)
      .join(" ")),
  }));
  const picked = () => groups.filter((x) => x.checked);
  const source = scan.source || base.source || host;
  const target = scan.library;
  let selected = groups[0],
    query = "";
  const banner = `<div class="mt-bar"><div class="mt-id"><b title="${esc(source)}">${esc(host)}</b>
    <span>${structure ? "按已保存的原图整页或分组提取，不受搜索和画布选择影响" : "仅识别已保存的图板，不改原理图或 PCB"}${base.pending_design_changes?.length ? "。本次不含草稿中的移动" : ""}</span>
    </div>${libraryLink}</div>`;
  function load(item) {
    if (!item.pending) {
      item.pending = (async () => {
        try {
          check();
          const data = await historyRequest(context, "preview", { id: item.entry.id });
          check();
          if (!data.card || !Array.isArray(data.card.members) || !Array.isArray(data.missing))
            throw Error("预览资料不完整，请重新识别。");
          item.preview = data;
        } catch (error) {
          item.error = error.message;
        }
      })();
    }
    return item.pending;
  }

  function browse() {
    root.innerHTML =
      banner + (ambiguous ? note("这个分组无法唯一对应到一个图页，未自动勾选。请按图页核对完整成员。") : "") +
      `
      <div class="mt-content">
        <div class="mt-choices">
          <label class="catalog-search">${icon("search")}
            <input id="mtSearch" type="search" aria-label="筛选识别结果" placeholder="${structure ? "搜索图页、分组或位号" : "搜索功能、位号或型号"}" autocomplete="off" />
          </label>
          <div class="mt-bar"><b id="mtCount"></b><button id="mtClear">取消勾选</button></div>
          <div class="scroll" id="mtList" aria-label="可提取的电路"></div>
        </div>
        <section class="scroll" id="mtDetail" aria-label="电路预览"></section>
      </div>
      <div class="mt-footer"><span id="mtSelection" role="status"></span>
        <button id="mtReview" class="primary">命名与保存</button>
      </div>`;
    $("mtLibrary").onclick = () => openLibrary();
    const list = $("mtList"),
      detail = $("mtDetail"),
      search = $("mtSearch");
    function mark() {
      for (const row of list.children) {
        const item = groups[Number(row.dataset.group)];
        row.querySelector("input").checked = item.checked;
        row.querySelector("button").setAttribute("aria-pressed", String(item === selected));
        const badge = row.querySelector("em");
        badge.textContent = item.error ? "未核实" : moduleMaterialOnly(item.preview)
          ? "待补料" : item.preview?.missing.length ? "待核对" : "";
      }
      if ($("mtPick")) {
        $("mtPick").textContent = selected.checked ? "已勾选" : "勾选这组";
        $("mtPick").setAttribute("aria-pressed", String(selected.checked));
      }
      const n = picked().length;
      $("mtReview").disabled = !n;
      $("mtClear").disabled = !n;
      $("mtSelection").textContent = n
        ? "已勾选 " + n + " 组，可分别命名后一起保存"
        : "点击查看图板，勾选要保留的电路";
    }
    function previewHTML(item) {
      const { card, ports } = item.preview;
      const materials = card.members
        .map(
          (ref) =>
            `<span><b>${esc(ref)}</b> ${esc(card.supplier_parts?.[ref] || "未记录订货号")}</span>`,
        )
        .join("");
      return `
        ${modulePreviewIssue(item) ? note(modulePreviewIssue(item)) : ""}
        <div class="module-figures">${moduleImage("原理图", card.schematic_svg)}${moduleImage("PCB 布局", card.pcb_svg)}</div>
        <dl>${moduleNetFields(ports, card.ports)}
          ${moduleField("型号", (card.mpns || []).join("、"))}
          <dt>物料</dt><dd class="mt-parts">${materials}</dd></dl>
        ${moduleTables(card)}`;
    }
    async function focus(item) {
      selected = item;
      detail.innerHTML = `<div class="mt-bar"><h3>${esc(item.entry.title)}</h3>
        <button type="button" id="mtPick" class="outline"></button></div>
        <p class="mt-description">${esc(item.entry.summary || item.entry.members.join("、"))}</p>
        <div id="mtPaper" role="status">正在预览图板和物料…</div>`;
      detail.scrollTop = 0;
      $("mtPick").onclick = () => {
        item.checked = !item.checked;
        mark();
      };
      mark();
      await load(item);
      if (!detail.isConnected || !live() || selected !== item) return;
      $("mtPaper").innerHTML = item.error ? note(item.error) : previewHTML(item);
      bindModuleZoom(detail);
      mark();
    }
    function filter() {
      query = search.value;
      const terms = moduleWords(query);
      const match = groups.filter((item) => moduleMatches(item.terms, terms));
      $("mtCount").textContent = (structure ? "工程结构 " : "候选 ") + match.length + " / " + groups.length + " 组";
      list.innerHTML = match
        .map(
          ({ entry: x, i }) =>
            `<div data-group="${i}">
          <input type="checkbox" aria-label="勾选 ${esc(x.title)} ${esc(x.anchor)}" />
          <button type="button"><strong>${esc(x.title)}<em></em></strong>
            <small>${structure ? (x.structure_group === null ? "整页 · " : "分组 · ") : moduleScopeText(x)}${x.members.length} 件　${esc(x.members.join("、"))}</small></button>
        </div>`,
        )
        .join("");
      list.scrollTop = 0;
      if (!match.length) {
        detail.textContent = "没有匹配项，请尝试器件位号、型号或网络名。";
        selected = null;
        mark();
      } else {
        void focus(match.includes(selected) ? selected : match[0]);
      }
    }
    list.onclick = (event) => {
      const row = event.target.closest("[data-group]");
      if (!row) return;
      const item = groups[Number(row.dataset.group)];
      if (event.target.matches("input")) item.checked = event.target.checked;
      void focus(item);
    };
    $("mtClear").onclick = () => {
      for (const item of groups) item.checked = false;
      mark();
    };
    $("mtReview").onclick = review;
    search.oninput = filter;
    search.value = query;
    filter();
  }

  function review() {
    const items = picked();
    if (!items.length) return;
    root.innerHTML = `
      <div class="mt-bar"><h3>给 ${items.length} 个模块命名</h3>
        <button id="mtBack" class="outline">返回选择</button></div>
      <div id="mtNames" class="scroll">${items
        .map(
          (item, i) => `
        <div class="mt-entry" data-entry="${item.i}">
          <div><b>第 ${i + 1} 组　${esc(item.entry.title)}</b>
            <p class="mt-description">${esc(item.entry.members.join("、"))}</p></div>
          <input type="text" aria-label="模块名称 ${esc(item.entry.anchor)}" autocomplete="off"
            value="${esc(item.name)}" placeholder="输入便于查找的名称" />
          <button type="button" data-remove="${item.i}">移出</button>
          <small role="status"></small>
        </div>`,
        )
        .join("")}</div>
      <p id="mtIssue" class="mt-warn" role="status" hidden></p>
      <p class="mt-context">来源　${esc(host)}　 · 　目标库　<b>${esc(target || "未绑定")}</b></p>
      <div class="mt-destinations">
        <div><p>仅存本机个人目录，保留图板与来源引用。请保留可读的原工程。</p>
          <button id="mtPersonal" class="primary">${icon("modules")}保存为个人卡片</button></div>
        <div><p>实际写入上方嘉立创历史库。逐组追加、保存并重开检查，保留已有内容。</p>
          <button id="mtNative" class="outline">${icon("plus")}追加到嘉立创历史库</button></div>
      </div>`;
    const rows = $("mtNames"),
      issue = $("mtIssue");
    function validate() {
      const personal = moduleSaveIssue(items, "personal") || (!target ? "请先绑定历史库。" : "");
      const reason = personal || moduleSaveIssue(items, "native");
      $("mtNative").disabled = !!reason;
      $("mtPersonal").disabled = !!personal;
      issue.hidden = !reason;
      issue.textContent = reason;
      for (const row of rows.children) {
        const item = groups[Number(row.dataset.entry)];
        const status = row.querySelector("small");
        const problem = modulePreviewIssue(item, "personal") || moduleNameIssue(item.name) ||
          (moduleMaterialOnly(item.preview) ? "待补料 · " + item.preview.material_missing.join("、") + "（可存为个人卡片）" : "");
        status.className = problem ? "mt-problem" : "mt-pass";
        status.textContent = problem || "图板已预览 · " + item.entry.members.length + " 件";
      }
    }
    $("mtBack").onclick = browse;
    rows.oninput = (event) => {
      const item = groups[Number(event.target.closest("[data-entry]").dataset.entry)];
      item.name = event.target.value;
      validate();
    };
    rows.onclick = (event) => {
      const option = event.target.closest("[data-remove]");
      if (!option) return;
      groups[Number(option.dataset.remove)].checked = false;
      if (picked().length) review();
      else browse();
    };
    $("mtPersonal").onclick = () => save(items, "personal");
    $("mtNative").onclick = () => save(items, "native");
    validate();
    void (async () => {
      for (const item of items) {
        if (!rows.isConnected || !live()) break;
        await load(item);
        if (!rows.isConnected || !live()) break;
        validate();
      }
    })();
  }

  async function save(items, kind) {
    if (!target || moduleSaveIssue(items, kind)) return;
    const native = kind === "native";
    const dialog = $("modal"),
      close = $("close");
    const stay = (event) => event.preventDefault();
    const action = native ? "追加到嘉立创历史库" : "保存个人卡片";
    root.innerHTML = `<h3>${action} · ${native ? esc(target) : "本机个人目录"}</h3>
      <p id="mtProgress" role="status"></p>
      <ol id="mtResults" class="scroll"></ol>
      <div id="mtDone"></div>`;
    const progress = $("mtProgress"),
      results = $("mtResults"),
      done = $("mtDone");
    let lastID,
      count = 0,
      stop = false,
      error = "";
    dialog.addEventListener("cancel", stay);
    close.disabled = true;
    if (items.length > 1) {
      done.innerHTML = '<button type="button" class="outline" id="mtStop">本组完成后停止</button>';
      $("mtStop").onclick = () => {
        stop = true;
        done.textContent = "已暂停后续任务，等待本组结果。";
      };
    }
    try {
      await saveModuleQueue(
        context,
        items,
        kind,
        (title) => {
          if (stop) return false;
          check();
          progress.textContent =
            `正在处理 ${count + 1} / ${items.length}　${title}` +
            (native ? "。正在核对目标库并处理追加，请保持窗口打开。" : "。正在保存个人卡片。");
          return true;
        },
        (data, title) => {
          const row = document.createElement("li");
          row.textContent = title + "　" + (data.message || (native ? "已追加" : "已保存"));
          results.appendChild(row);
          lastID = typeof data.card === "string" ? data.card : data.card?.id;
          count++;
        },
      );
    } catch (failure) {
      error = failure.message;
    } finally {
      dialog.removeEventListener("cancel", stay);
      close.disabled = false;
    }
    if (!live()) return;
    const completed = items.slice(0, count);
    const missing = items.slice(count + (error ? 1 : 0));
    progress.textContent =
      (error || count < items.length ? "已停止" : "处理完成") +
      `　${native ? "已追加" : "已保存"} ${count} / ${items.length} 组`;
    done.innerHTML =
      (error ? note(items[count].name + "　" + error) : "") +
      (missing.length ? "<p>未提交　" + esc(missing.map((x) => x.name).join("、")) + "</p>" : "") +
      (completed.length
        ? `<div class="mt-tip">复用交给 AI。直接说“这块板沿用以前的「${esc(completed[0].name.trim())}」”，AI 会查库并核对已有电路。${completed.some((x) => moduleMaterialOnly(x.preview)) ? "待补料的器件会在复用时由 AI 核实补料。" : ""}</div>`
        : "") +
      '<div class="mt-bar"><span>本次未修改来源工程。</span>' +
      libraryLink +
      "</div>";
    $("mtLibrary").onclick = () => openLibrary(lastID);
  }
  browse();
}
