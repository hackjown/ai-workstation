/* v4.0.22 手机定时操作 + 演示学习 (例程 page).
   - 例程 form: 「在哪做」 picker gets the iPhone targets (GET /api/task_targets): a routine on 我的 iPhone fires a phone task.
   - 「📱 手机自动化」 card: steps written one per line (打开 / 点 / 长按 / 输入 / 滑动 / 按键 / 等 / 确认), saved as a phone
     recipe + schedule (POST /api/phone/automations); replayed on the phone without the model, a broken step repaired.
   - 演示学习: upload a screen recording (POST /api/phone/recordings/video) -> draft steps (…/plan) to review here; on the
     iPhone itself use aiw App › 例程 › 录制操作 (ReplayKit). */
(function () {
  const OPS = { "打开": "open_app", "点": "tap", "点击": "tap", "长按": "long_press", "输入": "type", "滑动": "swipe",
    "按键": "key", "等": "wait", "等待": "wait", "确认": "expect" };
  const DIR = { "上": "up", "下": "down", "左": "left", "右": "right" };
  const EXAMPLE = "打开 什么值得买\n长按 签到\n确认 签到成功|已签到";
  let editing = null;

  function parseLines(text) {
    const out = [];
    for (const raw of String(text || "").split(/\n+/)) {
      const ln = raw.trim(); if (!ln) continue;
      const m = ln.match(/^(\S+)\s*(.*)$/); const op = OPS[m[1]];
      if (!op) throw new Error(`看不懂这一行：${ln}（开头要是 打开/点/长按/输入/滑动/按键/等/确认）`);
      let arg = m[2].trim(); const st = { kind: "phone", op };
      const pos = arg.match(/@\s*([\d.]+)\s*,\s*([\d.]+)\s*$/);   // 点 签到 @0.9,0.07 = fallback position
      if (pos) { st.x = +pos[1]; st.y = +pos[2]; arg = arg.slice(0, pos.index).trim(); }
      if (op === "open_app") { if (/^[\w.-]+\.[\w.-]+$/.test(arg)) st.bundle_id = arg; else st.app = arg; }
      else if (op === "tap" || op === "long_press") { st.label = arg; if (op === "long_press") st.duration = 1000; }
      else if (op === "type") st.text = arg;
      else if (op === "swipe") st.direction = DIR[arg] || arg;
      else if (op === "key") st.key = arg;
      else if (op === "wait") st.seconds = parseFloat(arg) || 1;
      else if (op === "expect") st.text = arg;
      out.push(st);
    }
    return out;
  }
  function toLines(steps) {
    const name = { open_app: "打开", tap: "点", long_press: "长按", type: "输入", swipe: "滑动", key: "按键", wait: "等", expect: "确认" };
    const dir = { up: "上", down: "下", left: "左", right: "右" };
    return (steps || []).map((s) => {
      const pos = s.x != null && s.y != null ? ` @${s.x},${s.y}` : "";
      const a = s.op === "open_app" ? (s.app || s.bundle_id) : s.op === "swipe" ? (dir[s.direction] || s.direction)
        : s.op === "key" ? s.key : s.op === "wait" ? s.seconds : s.op === "tap" || s.op === "long_press" ? (s.label || "") : s.text;
      return `${name[s.op] || s.op} ${a == null ? "" : a}${pos}`.trim();
    }).join("\n");
  }
  window.phoneSchedParse = parseLines;

  function card() {
    const page = document.querySelector("#v-routines .page");
    if (!page || document.getElementById("phoneSchedCard")) return;
    const el = document.createElement("div");
    el.className = "card"; el.id = "phoneSchedCard";
    el.innerHTML = `<div class="heading">📱 手机自动化（定时操作 iPhone）</div>
      <div class="muted">一行一步：打开 App名 · 点 按钮文字 · 长按 按钮文字 · 输入 文字 · 滑动 上/下/左/右 · 按键 home/back · 等 2 · 确认 成功文字（| 分隔）。
        按钮找不到时可在行尾加 <code>@0.9,0.07</code>（屏幕比例）作后备位置。到点后在 iPhone 上直接重放（不用模型），某一步坏了先自动修这一步并存成新版本。</div>
      <div class="muted small" id="psHelp" style="margin-top:4px"></div>
      <form class="grid2" id="psForm" onsubmit="return false">
        <input name="name" placeholder="名称，例如 什么值得买签到" required />
        <input name="schedule" value="daily 03:00" placeholder="daily 03:00 / 每天凌晨3点 / cron" />
        <textarea name="steps" rows="5" class="span2">${EXAMPLE}</textarea>
        <button class="btn primary" id="psSave"><i data-i="plus"></i>保存并定时</button>
        <label class="btn" title="在 iPhone 上用系统录屏录下你的操作，上传后生成步骤（也可以在 iPhone aiw App › 例程 › 录制操作 直接录）">上传录屏生成步骤（录制操作）<input type="file" accept="video/*" id="psVideo" hidden /></label>
        <button class="btn" id="psCheck" type="button">检测手机（是否在线/锁屏）</button>
        <button class="btn" id="psCancel" type="button" style="display:none">取消编辑</button>
      </form>
      <div id="psList" class="list"></div>
      <div class="ps-status" id="psPhone"></div>
      <details class="ps-safety" id="psSafety"><summary>🔒 安全限制：aiw 不会操作银行/支付/证券类 App</summary><div class="ps-safety-body"></div></details>`;
    const first = page.querySelector(".card");
    first ? first.after(el) : page.prepend(el);
    const f = el.querySelector("#psForm");
    el.querySelector("#psSave").onclick = () => save(f);
    el.querySelector("#psCheck").onclick = check;
    el.querySelector("#psCancel").onclick = () => { editing = null; f.reset(); f.steps.value = EXAMPLE; el.querySelector("#psCancel").style.display = "none"; };
    el.querySelector("#psVideo").onchange = (e) => upload(e.target.files[0], f);
    api("GET", "/api/phone/apps").then((r) => { el.querySelector("#psHelp").textContent = r.help || ""; }).catch(() => {});
    phoneStatus(); safety();
  }

  /* v4.0.23 自动解锁 / 后台保活: read-only, as the phone reported it. The passcode lives only in the phone's Keychain:
     never a field here or on the server. */
  const UNLOCK_WHERE = "自动解锁需在 iPhone 的 aiw App 里设置：例程 › 📱 手机自动化 › 自动解锁与后台保活";
  async function phoneStatus() {
    const box = document.getElementById("psPhone"); if (!box) return;
    let devs = [];
    try { devs = (await api("GET", "/api/ui_control")).devices || []; } catch (e) { /* older server */ }
    const rows = devs.map((d) => {
      const au = d.auto_unlock || {}, ui = d.ui || {};
      const unlock = au.text || (au.enabled ? "自动解锁：已开启" : "自动解锁：未开启");
      const keep = ui.keepalive === true ? "后台保活：运行中" : ui.keepalive === false ? "后台保活：未运行" : "后台保活：未知";
      return `<div class="ps-dev"><b>📱 ${esc(d.name || d.id)}</b> <span class="chip ${d.online ? "ok" : ""}">${d.online ? "在线" : "离线"}</span>
        <span class="chip ${au.enabled ? "ok" : ""}">${esc(unlock)}</span> <span class="chip ${ui.keepalive ? "ok" : ""}">${esc(keep)}</span></div>`;
    }).join("");
    box.innerHTML = `${rows}<div class="muted small">${esc(UNLOCK_WHERE)}（这里只显示手机上报的状态，锁屏密码只存在手机钥匙串里，网页和服务器都不会保存）</div>`;
  }

  /* v4.0.23 安全限制: built-ins are fixed; the user may only add (bundle id or App 名称) */
  async function safety() {
    const box = document.querySelector("#psSafety .ps-safety-body"); if (!box) return;
    let s; try { s = await api("GET", "/api/phone/safety"); } catch (e) { box.textContent = "服务器版本太旧，没有安全限制接口"; return; }
    const ex = s.extra || { bundles: [], names: [] }, b = s.builtin || {};
    const mine = [...ex.bundles.map((x) => ({ k: "bundle_id", v: x })), ...ex.names.map((x) => ({ k: "name", v: x }))];
    const logs = (s.log || []).slice(-5).reverse();
    box.innerHTML = `<div class="muted small">任何模式下（包括「全部放行」、定时例程、步骤重放与自动修复、画面模式、快捷指令）都不会打开或操作银行、支付、证券/股票/基金、加密货币、钱包类 App；
      微信/QQ/淘宝/京东/美团里出现支付密码、确认付款、转账、提现、发红包、指纹/面容支付等界面时立刻停止。这些 App 的控件树和截图不会发给模型或服务器。
      内置 ${(b.names || []).length} 个 App 名称、${(b.bundles || []).length + (b.prefixes || []).length} 条 bundle 规则（不能移除），另按名称关键词（银行/支付/钱包/证券/股票/基金/金融/理财/信用卡/交易所/Bank/Pay/Wallet…）判断。</div>
      <div class="ps-extra">${mine.map((m) => `<span class="chip">${esc(m.v)} <a href="#" data-k="${m.k}" data-v="${esc(m.v)}" title="移除（只能移除你自己加的）">×</a></span>`).join(" ") || '<span class="muted small">还没有你自己加的</span>'}</div>
      <form class="ps-addrow" onsubmit="return false"><input name="v" placeholder="再加一个：App 名称或 bundle id（如 com.example.bank）" /><button class="btn sm" type="button">添加</button></form>
      ${logs.length ? `<div class="muted small">最近拦截：${logs.map((l) => esc(`${when(l.at)} ${l.why || ""}`)).join("；")}</div>` : ""}`;
    box.querySelector(".ps-addrow button").onclick = async () => {
      const v = box.querySelector(".ps-addrow input").value.trim(); if (!v) return;
      const body = /^[\w-]+(\.[\w-]+)+\.?$/.test(v) && !/[\u4e00-\u9fff\s]/.test(v) ? { bundle_id: v } : { name: v };
      try { await api("POST", "/api/phone/safety/extra", body); toast("已加入安全限制"); safety(); } catch (e) { toast(e.message); }
    };
    box.querySelectorAll("[data-k]").forEach((a) => a.onclick = async (e) => {
      e.preventDefault();
      try { await api("DELETE", `/api/phone/safety/extra?${a.dataset.k}=${encodeURIComponent(a.dataset.v)}`); safety(); } catch (er) { toast(er.message); }
    });
  }

  async function save(f) {
    let plan;
    try { plan = parseLines(f.steps.value); } catch (e) { toast(e.message); return; }
    try {
      if (editing) { await api("PUT", `/api/phone/automations/${editing}`, { plan, name: f.name.value, schedule: f.schedule.value }); toast("步骤已更新（新版本）"); }
      else { await api("POST", "/api/phone/automations", { name: f.name.value, plan, schedule: f.schedule.value }); toast("手机自动化已保存"); }
      editing = null; document.getElementById("psCancel").style.display = "none";
      load(); if (typeof loadRoutines === "function") loadRoutines();
    } catch (e) { toast(e.message || String(e)); }
  }
  async function check() {
    try { const r = await api("POST", "/api/phone/check", { wake: true });
      toast(r.ok ? (r.locked === false ? "手机在线，未锁屏" : "手机在线（锁屏状态未知：请更新 iPhone 上的 aiw App）") : ("不能执行：" + r.error)); }
    catch (e) { toast(e.message); }
  }
  async function upload(file, f) {
    if (!file) return;
    const mb = Math.max(1, Math.round(file.size / 1024 / 1024));
    toast(`上传录屏（${mb} MB）…`);
    try {
      const j = await new Promise((res, rej) => {
        const x = new XMLHttpRequest();
        x.open("POST", `/api/phone/recordings/video?name=${encodeURIComponent(f.name.value || file.name)}`);
        const hdrs = H();
        Object.keys(hdrs).forEach((k) => x.setRequestHeader(k, hdrs[k]));
        x.setRequestHeader("Content-Type", file.type || "application/octet-stream");
        let lastPct = -10;
        x.upload.onprogress = (ev) => {
          if (!ev.lengthComputable) return;
          const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
          if (pct - lastPct >= 10 || pct === 100) {
            lastPct = pct;
            toast(pct >= 100 ? "上传完成，服务器正在提取关键帧…" : `上传录屏 ${pct}%（${mb} MB）…`);
          }
        };
        x.onload = () => {
          let data = {};
          try { data = JSON.parse(x.responseText || "{}"); } catch (_) { data = { detail: (x.responseText || "").slice(0, 160) }; }
          if (x.status >= 200 && x.status < 300) res(data);
          else rej(new Error(data.detail || (x.status === 413 ? "视频太大（超过服务器上限）" : `HTTP ${x.status}`)));
        };
        x.onerror = () => rej(new Error("网络断开或上传失败"));
        x.send(file);
      });
      toast(`提取了 ${j.frames} 张关键帧，正在生成步骤…`);
      const d = await api("POST", `/api/phone/recordings/${j.id}/plan`);
      f.steps.value = toLines(d.steps); if (!f.name.value) f.name.value = d.name || "";
      toast(d.source === "model" ? "已生成草稿步骤：检查/修改后点「保存并定时」" : (d.notes || "只识别出打开的 App，请补上要点的按钮"));
    } catch (e) { toast("没有生成：" + (e.message || e)); }
    finally { const inp = document.getElementById("psVideo"); if (inp) inp.value = ""; }
  }
  /* v4.0.23: one line per step (each truncated with …), at most 4 shown, so a narrow phone never squeezes it */
  function stepsList(steps) {
    if (!steps.length) return "";
    const shown = steps.slice(0, 4).map((t) => `<li title="${esc(t)}">${esc(t)}</li>`).join("");
    return `<ol class="ps-steps">${shown}${steps.length > 4 ? `<li class="more">…共 ${steps.length} 步</li>` : ""}</ol>`;
  }
  async function load() {
    const box = document.getElementById("psList"); if (!box) return;
    let rows = []; try { rows = await api("GET", "/api/phone/automations"); } catch (e) { return; }
    box.innerHTML = rows.map((a) => `<div class="item ps-item"><div class="iconbox sm">📱</div><div class="grow">
      <div><b>${esc(a.name)}</b> <span class="chip ok">v${a.version || 1}</span> ${a.routine ? `<span class="chip">${esc(a.routine.schedule)}</span>` : '<span class="chip">不定时</span>'}</div>
      ${stepsList(a.steps || [])}</div>
      <div class="acts"><button class="btn sm primary" data-run="${esc(a.id)}">现在运行</button>
      <button class="btn sm" data-edit="${esc(a.id)}">编辑步骤</button>
      <button class="btn sm" onclick="automationVersions('${esc(a.id)}')">版本</button></div></div>`).join("")
      || `<div class="empty">还没有手机自动化。例：每天凌晨 3 点 打开什么值得买 → 长按「签到」→ 确认 签到成功</div>`;
    box.querySelectorAll("[data-run]").forEach((b) => b.onclick = async () => {
      try { const r = await api("POST", `/api/automations/${b.dataset.run}/run`); toast((r.task && r.task.result) || (r.phone_error ? "没执行：" + r.phone_error : "已开始")); load(); }
      catch (e) { toast(e.message); } });
    box.querySelectorAll("[data-edit]").forEach((b) => b.onclick = () => {
      const a = rows.find((x) => x.id === b.dataset.edit); const f = document.getElementById("psForm");
      editing = a.id; f.name.value = a.name; f.schedule.value = (a.routine && a.routine.schedule) || "none";
      f.steps.value = toLines(a.plan); document.getElementById("psCancel").style.display = ""; f.scrollIntoView({ behavior: "smooth" }); });
  }
  async function targetPicker() {
    const form = document.querySelector("#v-routines form[onsubmit^='addRoutine']");
    if (!form || form.querySelector("select[name=target]")) return;
    let ts = []; try { ts = (await api("GET", "/api/task_targets")).targets || []; } catch (e) { return; }
    if (!ts.length) return;
    const sel = document.createElement("select"); sel.name = "target"; sel.title = "在哪做";
    sel.innerHTML = `<option value="">在当前电脑上做</option>` + ts.map((t) => `<option value="${esc(t.id)}">📱 ${esc(t.label || t.name)}</option>`).join("");
    form.querySelector("select[name=bot]").after(sel);
  }
  function init() { card(); load(); targetPicker(); }
  const orig = window.loadRoutines;
  if (typeof orig === "function") window.loadRoutines = async function () { const r = await orig.apply(this, arguments); try { init(); } catch (e) { /* ignore */ } return r; };
  document.addEventListener("DOMContentLoaded", () => { try { card(); } catch (e) { /* ignore */ } });
})();
