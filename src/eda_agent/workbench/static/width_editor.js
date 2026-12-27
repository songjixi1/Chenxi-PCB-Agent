"use strict";

// 试布窗口只记录用户覆盖项。默认规则、估算结果和实际批次均取自本机服务。
function createWidthEditor({ $, esc }) {
  let scope, expanded = false, initialized = false;
  let values = new Map();
  const fields = {
    copper_um: ["外层铜厚 μm", 17.5, 105],
    inner_copper_um: ["内层铜厚 μm", 17.5, 105],
    rise_c: ["全局温升 ℃", 10, 100],
    current_a: ["电流 A", 0, 35],
    width_mil: ["最小宽度 mil", 8, 400],
    priority: ["优先级", 1, 99],
  };
  const key = (net, field) => JSON.stringify([net, field]);
  const role = w => [w.role, w.layer === "L3" ? "L3 电源线" : w.layer === "L2" ? "L2 地平面" : ""].filter(Boolean).join(" · ");

  function input(field, hint, net, id, layer) {
    const [label, min, ceiling] = fields[field];
    const max = field === "current_a" && layer === "L3" ? 17.5 : ceiling;
    const text = (net ? net + " " : "") + label;
    const limit = field === "current_a" ? "大于 0 且不超过 " + max : min + " 至 " + max;
    return `<input type="number" ${id ? `id="${id}"` : `data-net="${esc(net)}"`} data-field="${field}"
      min="${min}" max="${max}" step="${field === "priority" ? 1 : "any"}"
      aria-label="${esc(text)}" title="${esc(text)} · ${limit}" placeholder="${esc(hint)}"
      value="${esc(values.get(key(net, field)) ?? "")}">`;
  }

  function html(widths, route, identity, stack) {
    const four = stack?.count === 4;
    // 列表重新读取、切换布线器或关闭后重新打开时，优先保留同一工程的手填值。
    if (!initialized || scope !== identity) {
      initialized = true;
      scope = identity;
      expanded = false;
      values = new Map();
      const original = !route?.stale && route?.settings;
      if (original) {
        for (const field of ["copper_um","inner_copper_um","rise_c"])
          if (Number.isFinite(original[field])) values.set(key(undefined,field),original[field]);
        for (const [net, settings] of Object.entries(original.nets || {}))
          for (const field of ["current_a","width_mil","priority"])
            if (Number.isFinite(settings[field])) values.set(key(net,field),settings[field]);
        for (const [net, settings] of Object.entries(original.nets || {}))
          if (settings.role) values.set(key(net,"role"),settings.role);
      }
    }
    if (!widths.length) return "";
    const correction = w => {
      if (w.net === "GND" || w.role === "地回流") return "";
      const options = ["电源","功率路径","敏感反馈","旁路","普通信号"];
      return `<select data-net="${esc(w.net)}" data-field="role" aria-label="${esc(w.net)} 指定功能">
        <option value="">自动识别</option>${options.map(r =>
          `<option value="${r}" ${values.get(key(w.net,"role")) === r ? "selected" : ""}>${r === "电源" && four ? "L3 直流电源" : r}</option>`).join("")}</select>`;
    };
    const rows = widths.map(w => `<tr>
      <th scope="row"><details><summary>${esc(w.net)}<small>${esc(role(w))}</small></summary>
        <small>${esc(w.basis || "依据待核")}</small></details>${correction(w)}</th>
      <td>${input("current_a","待定",w.net,undefined,w.layer)}</td>
      <td>${input("width_mil",w.width_mil,w.net)}</td>
      <td>${input("priority",w.priority,w.net)}</td>
    </tr>`).join("");
    return `<details id="widthEditor" ${expanded ? "open" : ""}>
      <summary>线宽与优先级 · ${widths.length} 个网络 <span id="widthCount"></span></summary>
      <fieldset id="widthFields">
        <div class="wd-pair${four ? " wd-four" : ""}">
          <label>外层铜厚（μm）${input("copper_um","35",undefined,"widthCopper")}</label>
          ${four ? `<label>内层铜厚（μm）${input("inner_copper_um","17.5",undefined,"widthInnerCopper")}</label>` : ""}
          <label>全局温升（℃）${input("rise_c","10",undefined,"widthRise")}</label>
          <button type="button" id="widthReset" class="outline">恢复默认</button>
        </div>
        <p>留空按灰字假设值试布，点击网名查看依据。优先级 1 最先，同级成组。${four ? "先预留接地过孔。电源域默认走 L3，可指定直流电源网。" : ""}</p>
        <div class="wd-grid">
          <table aria-label="各网试布设置"><thead>
            <tr><th>网络与功能</th><th>电流 A</th><th>最小宽度 mil</th><th>优先级</th></tr>
          </thead><tbody>${rows}</tbody></table>
        </div>
        <small>可填电流或最小宽度。实际下限取功能规则、手填下限和载流初估中的最大值。${four ? "L3 电源线按内层初估，电流上限 17.5 A。" : ""}试铺时 GND 下限用于铜宽，地平面载流能力待核。</small>
      </fieldset>
    </details>`;
  }

  function bind() {
    const editor = $("widthEditor");
    if (!editor) return;
    const controls = [...$("routeWidths").querySelectorAll("[data-field]")];
    const count = () => {
      const n = controls.filter(c => c.value !== "").length;
      $("widthCount").textContent = n ? "已填 " + n + " 项" : "";
    };
    editor.ontoggle = () => { if (editor.isConnected) expanded = editor.open; };
    for (const el of controls) {
      el.oninvalid = () => { editor.open = true; };
      el.oninput = () => {
        const {field, net} = el.dataset;
        const k = key(net, field);
        if (el.value === "") values.delete(k);
        else values.set(k, el.value);
        const zero = field === "current_a" && el.valueAsNumber === 0;
        el.setCustomValidity(zero ? "电流须大于 0 A，未知时请留空。" : "");
        count();
      };
      if (el.value !== "") el.oninput();
    }
    $("widthReset").onclick = () => {
      values.clear();
      for (const el of controls) {
        el.value = "";
        el.setCustomValidity("");
      }
      count();
    };
    count();
  }

  function settings() {
    const result = {}, nets = Object.create(null);
    for (const el of $("routeWidths").querySelectorAll("[data-field]")) {
      if (el.value === "") continue;
      const {field, net} = el.dataset;
      const v = field === "role" ? el.value : el.valueAsNumber;
      if (net == null) result[field] = v;
      else (nets[net] ||= {})[field] = v;
    }
    if (Object.keys(nets).length) result.nets = nets;
    return result;
  }

  function summary(route) {
    const widths = route.widths || [];
    if (!widths.length && !route.sequence) return "";
    const sequence = (route.sequence || []).filter(batch => batch.length);
    const batches = sequence.map((batch,i) =>
      `<li>第 ${i+1} 批 · ${esc(batch.join("、"))}</li>`).join("");
    const rows = widths.map(w => `<tr><th scope="row">${esc(w.net)}
      <small>${esc(role(w))} · ${w.verified ? "已核" : "载流待核"}</small></th>
      <td>${esc(w.width_mil)}</td><td>${esc(w.priority)}</td><td>${esc(w.basis || "待核")}</td></tr>`).join("");
    return `<details id="widthReport">
      <summary>本次线宽与优先级 · ${widths.length} 个网络${sequence.length ? " · " + sequence.length + " 批" : ""}</summary>
      ${batches ? `<ol>${batches}</ol>` : ""}
      ${rows ? `<div class="wd-grid"><table aria-label="本次实际试布规则"><thead>
        <tr><th>网络</th><th>宽度 mil</th><th>优先级</th><th>依据</th></tr>
        </thead><tbody>${rows}</tbody></table></div>` : ""}
      </details>${!batches ? '<p class="rt-warn">布线器未提供实际批次，无法确认执行顺序。</p>' : ""}`;
  }

  function comparable(a,b) {
    const rules = route => {
      const rows = (route.widths || []).map(w => [w.net,w.layer,w.width_mil,w.priority]);
      return JSON.stringify(rows.sort((x,y) => x[0] === y[0] ? 0 : x[0] < y[0] ? -1 : 1));
    };
    return rules(a) === rules(b);
  }

  return {html,bind,settings,summary,comparable};
}
