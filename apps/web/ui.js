/* AIW UI layer (loaded after app.js): AtomCode-style theme (dark/light), current-step card, grouped settings,
   composer "+" menu (upload + skills), connectors, online update. It wraps app.js functions so the layout,
   handlers and API calls of app.js stay the same. */
"use strict";

/* ---------- chat: current step expands into a card (tool steps, file, 暂停/停止/接管) */
const _renderChat = renderChat;
renderChat = function (scroll) { _renderChat(scroll); patchChat(); };
function mmss(s) { s = Math.max(0, Math.round(s)); return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); }
function patchChat() {
  const box = $("msgs"); if (!box) return;
  box.querySelectorAll(".work").forEach((w, wi) => {
    // timings sit in their own column, never wrap under the command
    w.querySelectorAll(".steplist .s").forEach((s) => { const em = s.querySelector("span em.ms"); if (em) s.appendChild(em); });
    // plan numbers
    const sts = [...w.querySelectorAll(".plan .st")];
    const done = sts.filter((s) => s.classList.contains("done")).length;
    const cur = w.querySelector(".plan .st.cur");
    const head = w.querySelector(".head");
    if (!cur) return;
    const live = (S.thread && S.thread.tasks || []).find((t) => LIVE.includes(t.status) || t.live);
    const evs = live ? S.evs[live.id] || [] : [];
    const st = evs.find((e) => e.type === "task.started");
    const el = st ? Date.now() / 1000 - st.ts : null;
    const status = head.querySelector(".grow").textContent;
    head.querySelector(".grow").innerHTML = `工作中 · 步骤 <b>${done + 1}</b> / ${sts.length}${el != null ? ` · 已用 ${mmss(el)}` : ""}`;
    const card = document.createElement("div"); card.className = "curcard";
    cur.parentNode.insertBefore(card, cur); card.appendChild(cur);
    // the step's own running time = since the last plan_update
    const pu = [...evs].reverse().find((e) => e.type === "agent.plan_update");
    cur.insertAdjacentHTML("beforeend", `${pu ? `<span class="now">${mmss(Date.now() / 1000 - pu.ts)}</span>` : ""}<span class="state">${esc(status)}</span>`);
    const det = w.querySelector("details.steps"); if (det) card.appendChild(det);
    w.querySelectorAll(".filecard").forEach((f) => {
      const ext = (f.querySelector("b").textContent.split(".").pop() || "").slice(0, 4).toUpperCase();
      f.querySelector(".iconbox").textContent = ext;
      const sm = f.querySelector(".small"); sm.textContent = sm.textContent.replace(" · 点击下载", " · 刚刚生成");
      f.insertAdjacentHTML("beforeend", `<span class="dl">${icon("up").replace('class="i ', 'style="transform:rotate(180deg)" class="i ')}</span>`);
      card.appendChild(f);
    });
    const pause = head.querySelector(".btn"); const foot = w.querySelector(".foot");
    const stop = foot && [...foot.querySelectorAll(".btn")].find((b) => b.textContent.includes("停止"));
    const see = foot && [...foot.querySelectorAll(".btn")].find((b) => b.textContent.includes("看桌面"));
    const ctl = document.createElement("div"); ctl.className = "ctl";
    if (pause) { pause.className = "btn sm"; ctl.appendChild(pause); }
    if (stop) { stop.className = "btn sm danger"; ctl.appendChild(stop); }
    // v3.9.28 手机快通道: a task running on the phone (its chat card says fast_path "device") has no computer to take
    // over; "escalated" (handed to the computer) keeps the normal bar
    if (live && taskOnPhone(live)) ctl.insertAdjacentHTML("beforeend", `<span class="chip">📱 手机</span>`);
    else ctl.insertAdjacentHTML("beforeend", `<button class="btn sm primary" onclick="toggleTakeover()">${icon("hand")}接管</button>`);
    card.appendChild(ctl);
    if (see) see.remove();   // the live screen is already beside the chat on wide screens
  });
  // live readout on the viewfinder
  const fr = document.querySelector("#deskPane .deskframe");
  if (fr) {
    fr.querySelectorAll(".vfnow").forEach((n) => n.remove());
    const c = box.querySelector(".curcard .st.cur");
    if (c && !fr.classList.contains("empty")) {
      const last = box.querySelector(".curcard .steplist .s:last-child");
      fr.insertAdjacentHTML("beforeend", `<div class="vfnow"><small>${esc(last ? last.querySelector("b").textContent + " " + (last.querySelector(".ms") || { textContent: "" }).textContent : "")}</small>${esc(c.querySelector(".tx").textContent)}</div>`);
    }
  }
}

function taskOnPhone(t) {   // v3.9.28: the task's card in the home chat, or the task itself, says where it runs
  if (!t) return false;
  if (t.fast_path) return t.fast_path === "device";
  const msgs = (typeof HS !== "undefined" && HS && HS.msgs) || [];
  const card = msgs.find((m) => m.kind === "task" && ((m.data || {}).task_id === t.id || m.task_id === t.id));
  return !!(card && (card.data || {}).fast_path === "device");
}

/* ---------- thread list: status dot per thread */
const _loadThreads = loadThreads;
loadThreads = async function () {
  await _loadThreads();
  const btns = $("threadList").querySelectorAll("button");
  (S.threads || []).forEach((t, i) => { if (btns[i] && t.last_status) btns[i].classList.add("st-" + t.last_status); });
};

/* ---------- desktop: viewfinder chip + a real empty state */
function ensureEmpty(frame) {
  if (frame.querySelector(".deskempty")) return;
  frame.insertAdjacentHTML("beforeend", `<div class="vfchip" id="vf_${frame.querySelector("iframe").id}">观看中</div>
    <div class="deskempty"><div class="ring">${icon("monitor")}</div><b class="em-t">还没有画面</b><p class="em-p"></p>
    <div class="row"><button class="btn sm primary" onclick="vmOp('start')">开机</button><button class="btn sm" onclick="go('settings');setTimeout(()=>document.getElementById('g-pc')&&document.getElementById('g-pc').scrollIntoView(),300)">检查电脑设置</button></div></div>`);
}
const _loadDesktop = loadDesktop;
loadDesktop = async function (...args) {
  document.querySelectorAll(".deskframe").forEach(ensureEmpty);
  await _loadDesktop(...args);
  const paused = /暂停/.test($("deskMode").textContent);
  document.querySelectorAll(".deskframe").forEach((fr) => {
    const src = fr.querySelector("iframe").getAttribute("src") || "";
    const empty = !src || src === "about:blank";
    const visible = fr.offsetParent !== null;
    fr.classList.toggle("empty", empty && visible);
    fr.querySelector(".em-t").textContent = paused ? "云电脑已自动暂停" : "电脑画面未连接";
    fr.querySelector(".em-p").textContent = paused ? "空闲 30 分钟后会自动暂停。点击「开机」即可立即唤醒，大约 15–30 秒。"
      : "可能是电脑没开机或云电脑离线。点击「开机」直接唤醒，或到设置 › 电脑检查。";
    const chip = fr.querySelector(".vfchip"); if (chip) chip.textContent = S.take ? "你在操作" : "观看中";
  });
  if (S.view === "chat") patchChat();
};

/* quieter option labels (the chips under each select already show the probe result) */
probeTag = function (m) { const p = S.probes[m]; if (!p) return ""; return "  · " + [p.tools ? "工具" : "", p.vision ? "看图" : "", { fast: "快", medium: "中速", slow: "慢" }[p.speed] || ""].filter(Boolean).join(" "); };
const HINTS = { model: "决定每一步操作，需能调用工具", vision_model: "可选，主模型看不了图时用", fallback: "主模型出错时用", subagent_model: "纯文本命令行任务",
  video_model: "可选，做视频的任务用它，失败回到主模型", image_model: "可选，如 gpt-image-1" };
MODEL_ROLES.forEach((r) => { if (HINTS[r.key]) r.hint = HINTS[r.key]; });
loadThreads();

/* ---------- settings: grouped page (模型 / 电脑 / 集成 / 通知 / 你 / 关于), same handlers */
const SECTIONS = [["g-model", "模型"], ["g-web", "联网"], ["g-home", "智能家居"], ["g-pc", "电脑"], ["g-conn", "连接器"], ["g-wxb", "微信备份"], ["g-int", "集成"], ["g-skill", "技能"], ["g-travel", "出行"], ["g-notify", "通知"], ["g-me", "你和记忆"], ["g-upd", "更新"], ["g-about", "关于"]];
// v3.9.95: 不常用的分组不放导航条（页面里照样在，往下滑能找到；编号只数导航条上的）
const NAV_HIDE = new Set(["g-travel", "g-me"]);
const NAV_SECTIONS = SECTIONS.filter(([id]) => !NAV_HIDE.has(id));
const secNo = (id) => { const i = NAV_SECTIONS.findIndex((x) => x[0] === id); return i < 0 ? "" : `<span class="no">// ${String(i + 1).padStart(2, "0")}</span>`; };
const pill = (ok, on, off) => `<span class="chip ${ok === true ? "ok" : ok === false ? "" : "bad"}">${ok ? on : off}</span>`;
function row(k, hint, v, t = "", cls = "") { return `<div class="rw ${cls}"><div class="k">${k}${hint ? `<small>${hint}</small>` : ""}</div><div class="v">${v}</div><div class="t">${t}</div></div>`; }
/* ---------- computers: display names (云电脑 1, 2, 3… by the order added, or the user's own), shared with iOS */
/* v4.0.4 Gemini 4 Live voices: <datalist> options (the current voice, the curated 30, then the extended library the
   server lists from GET /v1beta/voices?type=prebuilt, cached 24 h; the curated list when that fails) */
function gemVoiceOptions(voices, labels, cur) {
  const list = [...new Set([...(cur ? [cur] : []), ...(voices || [])])];
  return list.map((v) => `<option value="${esc(v)}"${labels && labels[v] ? ` label="${esc(v + " · " + labels[v])}"` : ""}></option>`).join("");
}
async function loadGemVoices(refresh) {
  const dl = $("gemVoiceList"); if (!dl) return;
  try {
    const r = await api("GET", "/api/omni/gemini/voices" + (refresh ? "?refresh=1" : ""));
    const inp = document.querySelector("input[name=omni_gemini_voice]");
    dl.innerHTML = gemVoiceOptions(r.voices, r.labels, inp && inp.value.trim());
    const n = $("gemVoiceNote");
    if (n) n.textContent = r.source === "api" ? ` 共 ${r.voices.length} 个` : "";
  } catch (e) { /* keep the curated list */ }
}
function curBadge(id) { return id === MID ? '<span class="curb">当前</span>' : ""; }
function useBtn(id) { return id === MID ? '<button type="button" class="btn sm" disabled>使用中</button>'
  : `<button type="button" class="btn sm" onclick="pickMachine('${esc(id)}');go('chat')">使用</button>`; }
function renameBtn(id, name) { return `<button type="button" class="btn sm" onclick="renameMachine('${esc(id)}', this.dataset.n)" data-n="${esc(name)}">重命名</button>`; }
function localNameRow(m) {
  return row("名称", m.custom_name ? "默认 " + esc(m.default_name) : "web 和 iOS 通用", `<div class="mach"><span class="ic">${icon("monitor")}</span><div><b>${esc(m.name)}</b>${curBadge(m.id)}<span class="mono idl">${esc(m.id)}${m.provider_vm_id ? " · VM " + esc(m.provider_vm_id) : ""}</span></div></div>`,
    useBtn(m.id) + renameBtn(m.id, m.name));
}
function cloudRowsHTML(cloudList) {
  return cloudList.slice().sort((a, b) => (a.order || 99) - (b.order || 99)).map((c) => {
    const ok = c.status === "ready", paused = c.paused;
    return `<div class="rw"><div class="k"><div class="mach"><span class="ic">${icon("monitor")}</span><div><b>${esc(c.name)}</b>${curBadge(c.id)}<span class="mono">4 核 8G</span></div></div></div>
      <div class="v"><span class="mono idl">${esc(c.remote_id || c.id)}</span><span class="small">${esc((c.log || []).slice(-1)[0] || c.error || "空闲 30 分钟自动暂停，发任务时自动唤醒")}</span></div>
      <div class="t">${c.status === "error" ? '<span class="chip bad">出错</span>' : paused ? '<span class="chip">已暂停</span>' : ok ? '<span class="chip ok">已连接</span>' : `<span class="chip">${CLOUD_ST[c.status] || esc(c.status)}</span>`}
      ${ok ? `<button type="button" class="btn sm${paused ? " primary" : ""}" onclick="vmOp('start','${esc(c.id)}',this)">开机</button>` : ""}
      ${useBtn(c.id)}${renameBtn(c.id, c.name)}
      <button type="button" class="btn sm ghost" onclick="cloudSetup('${esc(c.id)}')">重装</button>
      <button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="cloudRemove('${esc(c.id)}')">移除</button></div></div>`; }).join("");
}
/* v4.0.21 全部电脑: every computer with its state, 设为默认, and on an offline one 「把任务交给…」 (POST
   /api/machines/{id}/handover {to}: its queued tasks, routines, automations, watches, check-ins, webhooks, engine chats,
   小红书 and the default computer move to the picked one). A request for an offline / gone computer already goes to
   the default one by itself (the chat shows 「原电脑「X」离线，已改用「Y」」). */
async function loadAllPcs() {
  const box = $("sAllPcs");
  if (!box) return;
  let ms = [];
  try { ms = await api("GET", "/api/machines"); } catch (e) { box.querySelector(".small").textContent = e.message; return; }
  const state = {};
  await Promise.all(ms.map(async (m) => {
    try { const d = await api("GET", `/api/machines/${encodeURIComponent(m.id)}`); state[m.id] = d.agent && d.agent.ok ? "on" : d.agent && d.agent.paused ? "sleep" : "off"; }
    catch (e) { state[m.id] = "off"; }
  }));
  const chip = (st) => st === "on" ? '<span class="chip ok">在线</span>' : st === "sleep" ? '<span class="chip">休眠</span>' : '<span class="chip bad">离线</span>';
  box.innerHTML = `<div class="rw head"><div class="k">全部电脑 · 默认电脑与离线转移</div><div class="small">发给离线或已删除电脑的消息会自动改用默认电脑</div></div>` +
    ms.map((m) => {
      const others = ms.filter((o) => o.id !== m.id);
      const hand = state[m.id] === "off" && others.length ? `<select class="btn sm" aria-label="把任务交给" onchange="if(this.value){handoverMachine('${esc(m.id)}', this.value);this.value=''}">
          <option value="">把任务交给…</option>${others.map((o) => `<option value="${esc(o.id)}">${esc(o.name || o.id)}${state[o.id] === "on" ? "（在线）" : ""}</option>`).join("")}</select>` : "";
      const wakeBtn = state[m.id] !== "on" ? `<button type="button" class="btn sm primary" onclick="vmOp('start','${esc(m.id)}',this)">开机</button>` : "";
      return `<div class="rw"><div class="k"><div class="mach"><span class="ic">${icon("monitor")}</span><div><b>${esc(m.name || m.id)}</b>${curBadge(m.id)}${m.is_default ? '<span class="curb">默认</span>' : ""}<span class="mono idl">${esc(m.id)}</span></div></div></div>
        <div class="v">${chip(state[m.id])}</div>
        <div class="t">${wakeBtn}${m.is_default ? "" : `<button type="button" class="btn sm ghost" onclick="setDefaultMachine('${esc(m.id)}')">设为默认</button>`}${hand}</div></div>`;
    }).join("");
}
async function setDefaultMachine(id) {
  try { const r = await api("PUT", "/api/default_machine", { machine_id: id }); toast("默认电脑：" + (r.name || id)); loadAllPcs(); }
  catch (e) { toast(e.message); }
}
async function handoverMachine(from, to) {
  const ms = S.machines || [], nm = (id) => ((ms.find((m) => m.id === id) || {}).name || id);
  if (!confirm(`把「${nm(from)}」的排队任务、定时任务、自动化、价格监控、签到等都交给「${nm(to)}」？`)) { loadAllPcs(); return; }
  try {
    const r = await api("POST", `/api/machines/${encodeURIComponent(from)}/handover`, { to });
    if (MID === from) pickMachine(to);
    alert(r.text || `已转移 ${r.total || 0} 项`);
  } catch (e) { toast("没能转移：" + e.message); }
  loadAllPcs(); loadMachines();
}
async function renameMachine(id, cur) {
  const n = prompt("给这台电脑起个名字（留空恢复默认名，如「云电脑 1」）", cur || "");
  if (n === null) return;
  try { const m = await api("PUT", `/api/machines/${encodeURIComponent(id)}/name`, { name: n.trim() }); toast("已改名为「" + m.name + "」"); loadMachines(); if (S.view === "settings") loadSettings(); }
  catch (e) { toast(e.message); }
}
cloudRefresh = async function () {
  let list = [];
  try { list = await api("GET", "/api/cloud"); } catch (e) { return; }
  const box = $("cloudList"); if (!box) return;
  box.innerHTML = cloudRowsHTML(list);
  clearTimeout(cloudRefresh._t);
  if (list.some((c) => !["ready", "error"].includes(c.status))) cloudRefresh._t = setTimeout(cloudRefresh, 4000);
  else loadMachines();
};
loadSettings = async function () {
  const cloudList = await api("GET", "/api/cloud").catch(() => []);
  if (cloudList.some((c) => !["ready", "error"].includes(c.status))) setTimeout(cloudRefresh, 3000);
  const [prof, mems, models, notify, integ, secs, vmnet, machines] = await Promise.all([api("GET", "/api/profile"), api("GET", "/api/memories"), api("GET", "/api/settings/models"),
    api("GET", "/api/settings/notify"), api("GET", "/api/integrations"), api("GET", "/api/secrets"), api("GET", "/api/settings/vm").catch(() => ({})), api("GET", "/api/machines").catch(() => [])]);
  S.profile = prof;
  const dep = await api("GET", "/api/deploy/config").catch(() => ({ config: {} }));
  const revPrefs = await api("GET", "/api/review/prefs").catch(() => null);   // v3.9.92 每日回顾
  const rhosts = await api("GET", "/api/remote-hosts").catch(() => []);
  const bos = await api("GET", "/api/browseros").catch(() => ({ machines: [] }));
  const [skillList, upd, skJob] = await Promise.all([api("GET", "/api/skills").catch(() => []), api("GET", "/api/update").catch(() => null),
    api("GET", "/api/skills/install").catch(() => null)]);
  const travelCfg = await api("GET", "/api/travel/settings").catch(() => null);   // v3.9.40 出行
  S.skillList = skillList; S.skillJob = skJob && Date.now() / 1000 - (skJob.finished || skJob.started || 0) < 1800 ? skJob : null;
  const localM = machines.find((m) => m.provider !== "instabox");
  let localUp = null;
  if (localM) { try { const m = await api("GET", `/api/machines/${localM.id}`); localUp = !!(m.agent && m.agent.ok); } catch (e) { localUp = false; } }
  const mcp = integ.mcp_servers || [];
  // v3.9.27: direct connectors (OAuth / API key / official MCP) and their redirect URI + client settings
  const [connsR, oauthCfg] = await Promise.all([api("GET", "/api/connections").catch(() => ({ connections: [] })),
    api("GET", "/api/oauth/settings").catch(() => ({ providers: {} }))]);
  S.conns = connsR.connections || []; S.oauthCfg = oauthCfg; S.connCatalog = connsR.catalog || {};
  S.wxb = await api("GET", "/api/wxbackup/status").catch(() => null);   // v4.0.94 微信备份 + 115 网盘
  const roles = MODEL_ROLES.filter((r) => ["model", "vision_model", "video_model", "image_model", "omni_model"].includes(r.key));
  const omniSt = await api("GET", "/api/omni/status").catch(() => ({ voices: [] }));
  S.omniProbes = S.omniProbes || {}; if (omniSt.probe) S.omniProbes[omniSt.model || ""] = omniSt.probe;
  const gem = omniSt.gemini || {};   // v3.9.32 Gemini Live
  const provR = await api("GET", "/api/providers").catch(() => ({ providers: [], presets: [] }));   // v3.9.33 供应商
  S.providers = provR.providers || []; S.provPresets = provR.presets || []; S.modelsCfg = models;
  const extra = MODEL_ROLES.filter((r) => !roles.includes(r));
  const mrow = (r) => row(r.label, r.hint, `<div class="mrow">${provSelect(r.key + "_provider", models[r.key + "_provider"])}<select name="${r.key}" data-cur="${esc(models[r.key] || "")}" onchange="pickModelOption(this);paintProbe(this)"></select>
      <button type="button" class="btn sm" onclick="probeModel(this)">探测</button><div class="probe"></div></div>`, "", "top");
  const cloudRows = cloudRowsHTML(cloudList);
  const presets = MCP_PRESETS.map((p) => { const on = mcp.some((m) => m.name === p.name);
    return `<div class="rw mcp"><div class="k"><div class="nm">${esc(p.title)} <span class="tag ${p.secret ? "" : "free"}">${p.secret ? "需 Key" : "免费"}</span></div></div>
      <div class="v"><span class="ds">${esc(p.desc)}</span></div>
      <div class="t">${on ? '<span class="chip ok">已连接</span>' : `<button type="button" class="btn sm" onclick="addPreset('${p.name}')">${icon("plus")}添加</button>`}</div></div>`; }).join("");
  const custom = mcp.filter((m) => !MCP_PRESETS.some((p) => p.name === m.name)).map((m) => { const i = mcp.indexOf(m);
    return `<div class="rw mcp"><div class="k"><div class="nm">${esc(m.name)}</div></div><div class="v"><span class="url">${esc(m.url)}</span><span class="small" id="mcpT${i}"></span></div>
      <div class="t"><span class="chip ok">已连接</span><button class="btn sm" onclick="testMcp(${i})">测试</button><button class="btn sm ghost" style="color:var(--bad)" onclick="delMcp(${i})">删除</button></div></div>`; }).join("");
  const keyOk = !!models.has_key;
  $("settingsPage").innerHTML = `<div class="set">
  <nav class="set-index">${NAV_SECTIONS.map(([id, t], i) =>
    `<a href="#${id}" class="${i ? "" : "on"}" onclick="event.preventDefault();document.getElementById('${id}').scrollIntoView({behavior:'smooth'});this.parentNode.querySelectorAll('a').forEach(a=>a.classList.toggle('on',a===this))">${t}</a>`).join("")}</nav>

  <form class="grp" id="g-model" onsubmit="saveModels(event)"><span id="sModel" hidden></span>
    <div class="grp-h"><h2>${secNo("g-model")}模型</h2>${pill(keyOk, "网关已连接", "未配置")}<span class="sub" id="modelListNote"></span>
      <div class="act"><button type="button" class="btn sm ghost" onclick="fetchModels(true)">刷新列表</button><button class="btn sm primary">保存</button></div></div>
    <div class="grp-d">主模型决定每一步操作，必须能调用工具；它看不了图时再配一个视觉模型。点"探测"会实测工具调用、看图和速度。</div>
    <div class="rows">
      ${row("网关地址", "OpenAI 兼容接口", `<input name="base_url" value="${esc(models.base_url || "")}" placeholder="${esc(models.env_base_url || "https://api.openai.com/v1")}" />`)}
      ${row("API Key", "加密保存在服务器", `<input name="key" type="password" placeholder="${keyOk ? "已设置，留空不修改" : "sk-…"}" autocomplete="off" />`, keyOk ? '<span class="chip ok">已设置</span>' : '<span class="chip">未设置</span>')}
    </div>
    <div class="rows" id="g-prov">${providersHTML()}</div>
    <div class="rows">
      ${roles.map(mrow).join("")}
      <details class="more"><summary>${icon("chev")}更多角色<span class="cnt">${extra.map((r) => r.label).join("、")}</span></summary>${extra.map(mrow).join("")}
        ${PROVIDER_ONLY_SLOTS.map(([k, label, hint]) => row(label, hint, provSelect(k + "_provider", models[k + "_provider"]) + (models[k] ? ` <span class="muted">${esc(models[k])}</span>` : ""))).join("")}</details>
    </div>
    <div class="rows">
      <div class="rw head"><div class="k">生图接口<small>第二个 OpenAI 兼容生图端点：生图 /images/generations，改图 /images/edits</small></div><div>${models.image2_model && models.has_image2_key && models.image2_base_url ? '<span class="chip ok">已配置</span>' : '<span class="chip">未配置</span>'}</div></div>
      ${row("地址", "Base URL，带 /v1", `<input name="image2_base_url" value="${esc(models.image2_base_url || "")}" placeholder="http://192.168.50.188:3500/v1" />`)}
      ${row("API Key", "加密保存在服务器", `<input name="image2_key" type="password" placeholder="${models.has_image2_key ? "已设置，留空不修改" : "Bearer 后面那段"}" autocomplete="off" />`, models.has_image2_key ? '<span class="chip ok">已设置</span>' : '<span class="chip">未设置</span>')}
      ${row("模型", "生图和改图都用它", `<input name="image2_model" value="${esc(models.image2_model || "")}" placeholder="gpt-image-2.5" />`)}
      ${row("默认用", "默认的出错或不可用时自动换另一个", `<div class="segsw"><label><input type="radio" name="image_default" value="custom" ${(models.image_default || (models.image2_model ? "custom" : "gateway")) === "custom" ? "checked" : ""}>生图接口</label><label><input type="radio" name="image_default" value="gateway" ${(models.image_default || (models.image2_model ? "custom" : "gateway")) === "gateway" ? "checked" : ""}>主网关（生图/改图模型）</label></div>`,
        `<button type="button" class="btn sm" onclick="testImage(this)">测试</button>`)}
      <div class="rw out"><div class="k"></div><div class="v"><span class="small" id="imageTestOut"></span></div><div class="t"></div></div>
    </div>
    <div class="rows" id="g-videogen">
      <div class="rw head"><div class="k">生视频接口<small>v3.9.50 AI 生成视频（视频工作台、任务里的 generate_video）：OpenAI 兼容 /chat/completions，如 flow2api</small></div><div>${models.videogen_model ? '<span class="chip ok">已配置</span>' : '<span class="chip">未配置</span>'}</div></div>
      ${row("供应商", "选 Flow2API 这类供应商；留默认就用主网关", provSelect("videogen_model_provider", models.videogen_model_provider))}
      ${row("模型", "填系列名会按时长/横竖屏自动选：omni-1.2-flash（3–15 秒，1–3 张参考图；10 秒 30 积分，15 秒 60）、veo-3.1-lite（4/6/8 秒，每条 10 积分，备选）；也可填完整模型名", `<input name="videogen_model" value="${esc(models.videogen_model || "")}" placeholder="omni-1.2-flash" />`,
        `<button type="button" class="btn sm" onclick="studioOpen()">打开工作台</button>`)}
    </div>
    <div class="rows" id="g-call">
      <div class="rw head"><div class="k">视频通话<small>聊天顶部的电话按钮：和球球语音/视频通话，能看摄像头画面，能把事交给 aiw</small></div><div>${omniSt.enabled || models.omni_model ? '<span class="chip ok">已开启</span>' : '<span class="chip">未开启（先选通话模型或填 Gemini Key）</span>'}</div></div>
      ${row("音色", "Qwen3.5/3.8-Omni 默认 Tina；Cherry 只适用 Qwen3-Omni", `<select name="omni_voice">${[...new Set([models.omni_voice || "Tina", ...(omniSt.voices || ["Tina"])])].map((v) => `<option value="${esc(v)}" ${v === (models.omni_voice || "Tina") ? "selected" : ""}>${esc(v)}</option>`).join("")}</select>`)}
      ${row("模式", "自动：填了 Gemini Key 先连 Gemini Live，再连实时接口，不通就用轮流对话", `<div class="segsw">${[["auto", "自动"], ["realtime", "只用实时"], ["turn", "只用轮流"], ["gemini", "Gemini Live"]].map(([k, t]) => `<label><input type="radio" name="omni_mode" value="${k}" ${(models.omni_mode || "auto") === k ? "checked" : ""}>${t}</label>`).join("")}</div>`)}
      ${row("实时接口地址", "留空自动推算；qwen3.8-omni-flash-realtime 要填业务空间地址", `<input name="omni_realtime_url" value="${esc(models.omni_realtime_url || "")}" placeholder="${esc(omniSt.realtime_url || "wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime")}" />`)}
      ${row("实时接口 Key", "可选，留空用主网关 Key（如百炼 API Key）", `<input name="omni_key" type="password" placeholder="${models.has_omni_key ? "已设置，留空不修改" : "sk-…"}" autocomplete="off" />`, models.has_omni_key ? '<span class="chip ok">已设置</span>' : "")}
      ${row("实时模型", "留空 = 通话模型名加 -realtime", `<input name="omni_realtime_model" value="${esc(models.omni_realtime_model || "")}" placeholder="${esc(omniSt.realtime_model || "qwen3.8-omni-flash-realtime")}" />`)}
      ${row("朗读模型", "可选：通话模型只出文字时（如 qwen3.8-omni-flash）用它把回答读出来，如 qwen3.5-omni-flash；留空由手机/浏览器朗读", `<input name="omni_tts_model" value="${esc(models.omni_tts_model || "")}" placeholder="qwen3.5-omni-flash" />`)}
      ${row("Gemini Key", "Gemini Live：免费层可用，国内需代理；免费层数据会被用于改进产品。在 aistudio.google.com/api-keys 创建", `<input name="omni_gemini_key" type="password" placeholder="${models.has_gemini_key ? "已设置，留空不修改" : "AIza…"}" autocomplete="off" />`, models.has_gemini_key ? '<span class="chip ok">已设置</span>' : '<span class="chip">未设置</span>')}
      ${row("Gemini 模型", "留空 = gemini-4-live（v4.0.4 起；比 gemini-3.8-live 首句快 3 倍多，价格相同）", `<input name="omni_gemini_model" value="${esc(models.omni_gemini_model || "")}" placeholder="gemini-4-live" />`)}
      ${row("Gemini 音色", "预置音色，默认 Puck；gemini-4-live 有 2000+ 个，输入名字或语言搜索", `<input name="omni_gemini_voice" list="gemVoiceList" value="${esc(models.omni_gemini_voice || "")}" placeholder="Puck" autocomplete="off" spellcheck="false" style="max-width:260px" /><datalist id="gemVoiceList">${gemVoiceOptions(gem.voices || ["Puck"], {}, models.omni_gemini_voice)}</datalist><span class="small muted" id="gemVoiceNote"></span>`)}
      ${row("出站代理", "Gemini 连接走的代理，国内必填：http://192.168.1.2:7890 或 socks5://…（socks 需服务器装 python-socks）；留空用环境变量 HTTPS_PROXY", `<input name="omni_proxy" value="${esc(models.omni_proxy || "")}" placeholder="http://127.0.0.1:7890" />`)}
      ${row("Gemini 中转地址", "可选：反向代理/中转的 wss:// 地址，留空直连 Google", `<input name="omni_gemini_url" value="${esc(models.omni_gemini_url || "")}" placeholder="wss://generativelanguage.googleapis.com" />`)}
      ${row("最长通话", "分钟，到点自动挂断", `<input name="omni_max_minutes" value="${esc(models.omni_max_minutes || "30")}" inputmode="numeric" style="max-width:120px" />`)}
      ${row("Gemini 起说灵敏度", "免提时手机会听到自己的回声和环境噪音：默认「低」不容易被误当成说话；「高」= API 默认，更容易打断", `<select name="omni_gemini_vad_start">${[["", "默认（低）"], ["low", "低"], ["high", "高"], ["api", "API 默认（高）"]].map(([k, t]) => `<option value="${k}" ${(models.omni_gemini_vad_start || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("Gemini 断句灵敏度", "高 = 更快判定说完（API 默认）；低 = 允许更长的停顿", `<select name="omni_gemini_vad_end">${[["", "默认（API：高）"], ["high", "高"], ["low", "低"]].map(([k, t]) => `<option value="${k}" ${(models.omni_gemini_vad_end || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("Gemini 静音时长", "毫秒：说完停多久才算一句话结束（100-5000）；留空 = API 默认（约 800）", `<input name="omni_gemini_silence_ms" value="${esc(models.omni_gemini_silence_ms || "")}" inputmode="numeric" placeholder="800" style="max-width:120px" />`)}
      ${row("Gemini 打断（barge-in）", "开 = 你一说话就打断球球（API 默认）；关 = 球球把话说完，免提时回声不会把它打断（v3.9.37）", `<select name="omni_gemini_barge_in">${[["", "自动（开）"], ["on", "开"], ["off", "关（不打断）"]].map(([k, t]) => `<option value="${k}" ${(models.omni_gemini_barge_in || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("Gemini 主动看画面", "Gemini 4 Live：开着摄像头/共享屏幕时，画面有变化且值得提醒就主动开口（会多用 token）；旧模型不支持，不会发送", `<select name="omni_gemini_proactive_video">${[["", `自动（${gem.gemini4 === false ? "当前模型不支持" : "gemini-4 开"}）`], ["on", "开"], ["off", "关"]].map(([k, t]) => `<option value="${k}" ${(models.omni_gemini_proactive_video || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("防回声", "球球说话时手机/浏览器先压住麦克风（只放过明显比回声大的声音），防止免提时自己打断自己；关 = 一直原样发送麦克风", `<select name="omni_echo_gate">${[["", "默认（开）"], ["on", "开"], ["off", "关"]].map(([k, t]) => `<option value="${k}" ${(models.omni_echo_gate || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("通话中控制屏幕", "通话里可直接操作 iPhone 或 Mac。点「教学」只看标注，点「停止操作」取消控屏。跨设备填入需先核对预览。发送或提交前按设置确认，银行和支付界面不操作。", `<select name="omni_screen_control">${[["", "关闭（默认）"], ["on", "开启"], ["off", "关闭"]].map(([k, t]) => `<option value="${k}" ${(models.omni_screen_control || "") === k ? "selected" : ""}>${t}</option>`).join("")}</select>`)}
      ${row("控制屏幕画面帧率", "每秒发几张屏幕画面给通话模型：iPhone 默认 1，Mac 默认 1.5（0.2-2）；上一张还没截完就跳过", `<input name="omni_screen_fps" value="${esc(models.omni_screen_fps || "")}" placeholder="1" inputmode="decimal" style="max-width:80px" /> iPhone　<input name="omni_screen_mac_fps" value="${esc(models.omni_screen_mac_fps || "")}" placeholder="1.5" inputmode="decimal" style="max-width:80px" /> Mac`)}
      ${row("控制屏幕画面上限", "分钟：每通电话最多发多少分钟屏幕画面（1-60，默认 10），超过后只发控件文字", `<input name="omni_screen_minutes" value="${esc(models.omni_screen_minutes || "")}" placeholder="10" inputmode="numeric" style="max-width:120px" />`)}
      ${row("通话时区", "自动跟随手机/浏览器时区（默认东八区 Asia/Shanghai），用于早中晚问候与报时；也可手动固定", `<input name="omni_timezone" list="omniTzList" value="${esc(models.omni_timezone || "")}" placeholder="自动跟随设备（默认 Asia/Shanghai）" style="max-width:260px" /><datalist id="omniTzList">${["Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Tokyo", "Asia/Singapore", "Europe/London", "America/Los_Angeles", "America/New_York"].map((z) => `<option value="${z}"></option>`).join("")}</datalist>`)}
      ${row("通话诊断", "最近的通话时间线：接通了却没回应、语音控制 iPhone / Mac 每一步做了什么，都看这里；服务器日志 docker logs aiw-api 2&gt;&amp;1 | grep aiw.omni", `<button type="button" class="btn sm" onclick="omniCallsDiag()">通话诊断</button>`)}
    </div>
    <div class="rows">
      ${row("深度思考", "关掉可快很多", `<div class="segsw"><label><input type="radio" name="thinking" value="off" ${(models.thinking || "off") === "off" ? "checked" : ""}>关闭</label><label><input type="radio" name="thinking" value="on" ${models.thinking === "on" ? "checked" : ""}>模型默认</label></div>`)}
    </div>
  </form>

  <form class="grp" id="g-web" onsubmit="saveWebTools(event)">
    <div class="grp-h"><h2>${secNo("g-web")}联网工具</h2><span class="sub">读取中…</span></div>
  </form>

  <form class="grp" id="g-home" onsubmit="saveHomeAssistant(event)">
    <div class="grp-h"><h2>${secNo("g-home")}智能家居</h2><span class="sub">读取中…</span></div>
  </form>

  <section class="grp" id="g-pc">
    <div class="grp-h"><h2>${secNo("g-pc")}电脑</h2><span class="sub">Agent 在这些电脑上操作，聊天里随时切换</span></div>
    <div class="rows" id="sAllPcs"><div class="rw head"><div class="k">全部电脑 · 默认电脑与离线转移</div><div class="small">读取中…</div></div></div>
    <form class="rows" id="sVmNet" onsubmit="saveVmNet(event)">
      <div class="rw head"><div class="k">本地虚拟机${localM ? " · " + esc(localM.name) : ""}</div><div>${localUp == null ? '<span class="chip">未配置</span>' : pill(localUp, "已连接", "未连接")}</div></div>
      ${localM ? localNameRow(localM) : ""}
      ${row("IP / 主机名", "留空则用 .env 的 AIW_VM_IP", `<input name="ip" value="${esc(vmnet.ip || "")}" placeholder="${esc(vmnet.env_ip || "192.168.50.x")}" /><span class="mono">当前连接 ${esc(vmnet.agent_endpoint || "-")}</span>`, "", "top")}
      ${row("自动跟随", vmnet.pve ? "PVE 报告新 IP 时自动更新" : "未配置 PVE，不可用", "", `<input type="checkbox" name="auto" ${vmnet.auto ? "checked" : ""} ${vmnet.pve ? "" : "disabled"} aria-label="自动跟随" />`, "sw")}
      <div class="savebar"><span class="note">保存立即生效，不用重启</span>${vmnet.pve ? `<button type="button" class="btn sm" onclick="detectVmIp()">从 PVE 检测</button>` : ""}<button class="btn sm primary">保存</button></div>
    </form>
    <form class="rows" id="sCloud" onsubmit="cloudAdd(event)">
      <div class="rw head"><div class="k">云电脑</div><div>${!cloudList.length ? '<span class="chip">未配置</span>' : cloudList.some((c) => c.status === "ready" && !c.paused) ? `<span class="chip ok">${cloudList.length} 台已连接</span>` : cloudList.every((c) => c.paused) ? `<span class="chip">${cloudList.length} 台 · 暂停中</span>` : '<span class="chip bad">未就绪</span>'}</div></div>
      <div id="cloudList">${cloudRows || ""}</div><div id="mcpCloudList"></div>
      <details class="more" ${cloudList.length ? "" : "open"}><summary>${icon("chev")}添加云电脑<span class="cnt">免费 1 台 · 4 核 8G</span></summary>
        ${row("类型", "InstaBox 装 vm-agent；MCP 云电脑直接把它的工具给 Agent", `<select name="provider" onchange="cloudKind(this.form)"><option value="instabox">InstaBox 兼容（REST）</option><option value="mcp">MCP 云电脑（如 Simular box）</option></select>`)}
        ${row("地址", "可改，不写死", `<input name="api_base" autocomplete="off" placeholder="https://api.instabox.sh" />`)}
        ${row("API Key", "加密保存", `<input name="api_key" type="password" autocomplete="off" placeholder="ibk_…" />`)}
        ${row("名称 / 机器", "", `<div class="inl"><input name="name" value="instabox" placeholder="instabox" /><select name="remote_id" style="flex:1;min-width:140px"><option value="">新建一台</option></select></div>`)}
        <div class="savebar"><span class="note" id="cloudNote">InstaBox：自动装好 LibreCAD、中文字体和 vm-agent</span><button type="button" class="btn sm" id="cloudLookupBtn" onclick="cloudLookup()">读取已有机器</button><button class="btn sm primary">添加</button></div>
      </details>
    </form>
    ${bosSection(bos)}
    <form class="rows" id="sDeploy" onsubmit="depSave(event)">
      <div class="rw head"><div class="k">部署服务器 · 开发好的程序装到这里</div><div>${dep.config.host ? '<span class="chip ok">已设置</span>' : '<span class="chip">未设置</span>'}</div></div>
      ${row("服务器地址", "随时可以换", `<div class="inl"><input name="host" value="${esc(dep.config.host || "")}" placeholder="192.168.50.120 或域名" /><input name="port" value="${esc(dep.config.port || 22)}" style="flex:0 0 80px;min-width:0" aria-label="端口" /></div>`)}
      ${row("用户名", "", `<input name="user" value="${esc(dep.config.user || "root")}" autocomplete="off" />`)}
      ${row("密码", "加密保存在 AIW 服务端，不会发给虚拟机", `<input name="password" type="password" autocomplete="new-password" placeholder="${dep.has_password ? "已保存，留空不修改" : "SSH 密码"}" />`, dep.has_password ? '<span class="chip ok">已保存</span>' : '<span class="chip">未设置</span>')}
      ${row("部署目录", "每个程序一个子文件夹", `<input name="dir" value="${esc(dep.config.dir || "~/apps")}" />`)}
      ${row("用 sudo", "需要 root 权限安装时打开", "", `<input type="checkbox" name="sudo" ${dep.config.sudo ? "checked" : ""} aria-label="sudo" />`, "sw")}
      <div class="savebar"><span class="note" id="depNote">每次部署前都会弹卡片请你允许</span><button type="button" class="btn sm" onclick="depTest()">测试连接</button><button class="btn sm primary">保存</button></div>
    </form>
    <form class="rows" id="sRemote" onsubmit="rhAdd(event)">
      <div class="rw head"><div class="k">运维主机 · 授权 Agent 远程执行命令</div><div>${rhosts.length ? `<span class="chip ok">${rhosts.length} 台已授权</span>` : '<span class="chip">未授权</span>'}</div></div>
      ${rhosts.map((h) => `<div class="rw rhost"><div class="k"><div class="mach"><span class="ic">${icon("monitor")}</span><div><b>${esc(h.name)}</b><span class="mono">${esc(h.user || "root")}@${esc(h.host)}:${esc(h.port || 22)}</span></div></div></div>
        <div class="v"><div class="segsw"><label><input type="radio" name="m_${h.id}" ${h.mode !== "auto" ? "checked" : ""} onchange="rhMode('${h.id}','confirm')">每条都确认</label><label><input type="radio" name="m_${h.id}" ${h.mode === "auto" ? "checked" : ""} onchange="rhMode('${h.id}','auto')">只读免确认</label></div><span class="small" id="rhT_${h.id}">${h.has_password ? "密码已加密保存" : "未保存密码"}</span></div>
        <div class="t"><button type="button" class="btn sm" onclick="rhTest('${h.id}')">测试</button><button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="rhDel('${h.id}')">移除</button></div></div>`).join("")}
      <details class="more" ${rhosts.length ? "" : "open"}><summary>${icon("chev")}添加主机<span class="cnt">PVE、LXC、NAS、服务器</span></summary>
        ${row("名称", "聊天里这样称呼它", `<input name="name" placeholder="如 PVE、LXC102" />`)}
        ${row("地址", "", `<div class="inl"><input name="host" placeholder="192.168.50.200" required /><input name="port" value="22" style="flex:0 0 80px;min-width:0" aria-label="端口" /></div>`)}
        ${row("用户名", "", `<input name="user" value="root" autocomplete="off" />`)}
        ${row("密码", "加密保存在 AIW 服务端，模型和虚拟机都看不到", `<input name="password" type="password" autocomplete="new-password" placeholder="SSH 密码" />`)}
        ${row("执行方式", "改动主机和危险命令（删除、关机、销毁虚拟机）始终要你允许", `<div class="segsw"><label><input type="radio" name="mode" value="confirm" checked>每条都确认</label><label><input type="radio" name="mode" value="auto">只读免确认</label></div>`)}
        <div class="savebar"><span class="note" id="rhNote">Agent 用 remote_exec 工具在这些主机上执行，每次执行都记入收据</span><button class="btn sm primary">授权并测试</button></div>
      </details>
    </form>
  </section>

  ${connSection(mcp)}

  ${wxbSection()}

  <section class="grp" id="g-int"><span id="sInteg" hidden></span>
    <div class="grp-h"><h2>${secNo("g-int")}集成</h2>${mcp.length ? `<span class="chip ok">${mcp.length} 个 MCP 已连接</span>` : '<span class="chip">未配置</span>'}
      <div class="act"><button type="button" class="btn sm ghost" onclick="listTools()">查看可用工具</button></div></div>
    <div class="grp-d">让 Agent 直接调 API，而不是点网页。请求头里可以用 {{secret:名字}} 引用下方加密保存的密钥。</div>
    <div class="rows">
      <div class="rw head"><div class="k">推荐 MCP · 一键添加</div><div></div></div>
      ${presets}
    </div>
    <div class="rows">
      <div class="rw head"><div class="k">自定义 MCP 服务器</div><div></div></div>
      ${custom}
      <form onsubmit="addMcp(event)">${row("添加服务器", "Streamable HTTP", `<div class="inl"><input name="name" placeholder="名称，如 gmail" required style="flex:.6" /><input name="url" placeholder="https://…/mcp" required /></div>
        <div class="inl"><input name="hk" placeholder="请求头名（可空）" style="flex:.6" /><input name="hv" placeholder="值，如 Bearer {{secret:gmail_token}}" /></div>`, `<button class="btn sm primary">添加</button>`, "top")}</form>
      <details class="more"><summary>${icon("chev")}导入 OpenAPI 与 HTTP 工具<span class="cnt">${(integ.http_tools || []).length} 个 HTTP 工具</span></summary>
        <form onsubmit="importOpenAPI(event)">${row("OpenAPI", "", `<div class="inl"><input name="url" placeholder="openapi.json 地址" required /><input name="prefix" placeholder="前缀，如 ha" style="flex:.4" /></div><div class="inl"><input name="base_url" placeholder="API 根地址（可空）" /><input name="auth" placeholder="Authorization（可空）" /></div>`, `<button class="btn sm">导入</button>`, "top")}</form>
        ${row("HTTP 工具", "JSON", `<textarea id="httpTools" rows="5" style="font:12px/1.5 var(--mono)">${esc(JSON.stringify(integ.http_tools || [], null, 2))}</textarea>`, `<button class="btn sm" onclick="saveHttpTools()">保存</button>`, "top")}
      </details>
      <details class="more"><summary>${icon("chev")}密钥<span class="cnt">${secs.length} 个，加密保存，只显示末 4 位</span></summary>
        ${secs.map((s) => row(esc(s.name), "", `<span class="mono">${esc(s.preview)}</span>`, `<button class="btn sm ghost" style="color:var(--bad)" onclick="delSecret('${esc(s.name)}')">删除</button>`)).join("")}
        <form onsubmit="addSecret(event)">${row("新密钥", "", `<div class="inl"><input name="n" placeholder="名字，如 gmail_token" required style="flex:.6" /><input name="v" type="password" placeholder="值" required autocomplete="off" /></div>`, `<button class="btn sm primary">保存</button>`)}</form>
      </details>
      <div id="toolList" class="small" style="padding:0 16px"></div>
    </div>
  </section>

  ${skillSection(skillList)}

  ${typeof travelSettingsHTML === "function" ? travelSettingsHTML(travelCfg, secNo("g-travel")) : ""}

  <form class="grp" id="g-notify" onsubmit="saveNotify(event)"><span id="sNotify" hidden></span>
    <div class="grp-h"><h2>${secNo("g-notify")}通知</h2>${pill(!!(notify.app_online || notify.bark_url || notify.ntfy_url || notify.webhook_url), notify.app_online ? "Aiw 直推在线" : "已配置", "未配置")}
      <div class="act"><button type="button" class="btn sm" onclick="api('POST','/api/settings/notify/test').then(()=>toast('已发送测试通知'))">发送测试</button><button class="btn sm primary">保存</button></div></div>
    <div class="rows">
      ${row("Aiw 原生直推", "巨魔后台保活直连弹窗，支持锁屏语音与断线补拉，不依赖 Bark", "", pill(!!notify.app_online, `已在线 (${notify.app_clients || 1})`, "离线"))}
      ${row("Bark 策略", "避免 Aiw 直推与 Bark 重复弹窗", `<select name="bark_mode"><option value="fallback" ${(notify.bark_mode || "fallback") === "fallback" ? "selected" : ""}>仅 Aiw 离线时用 Bark 兜底（推荐）</option><option value="off" ${notify.bark_mode === "off" ? "selected" : ""}>停用 Bark（纯 Aiw 直推）</option><option value="always" ${notify.bark_mode === "always" ? "selected" : ""}>始终同时发 Bark</option></select>`)}
      ${row("Bark（可选兜底）", "留空即纯 Aiw 直推", `<input name="bark_url" value="${esc(notify.bark_url || "")}" placeholder="https://api.day.app/你的key（可选）" />`)}
      ${row("ntfy 主题", "", `<input name="ntfy_url" value="${esc(notify.ntfy_url || "")}" placeholder="https://ntfy.sh/aiw-xxxx" />`)}
      ${row("Webhook", "POST {title, body}", `<input name="webhook_url" value="${esc(notify.webhook_url || "")}" placeholder="https://…" />`)}
      ${row("点通知打开", "Bark 等推送点开后去哪里", `<select name="link_mode"><option value="app" ${(notify.link_mode || "app") === "app" ? "selected" : ""}>Aiw App（aiw://）</option><option value="web" ${notify.link_mode === "web" ? "selected" : ""}>网页版（需要公网地址）</option></select>`)}
      ${row("公网地址", "网页版链接和推送图标用，如 https://aiw.example.com", `<input name="public_url" value="${esc(notify.public_url || "")}" placeholder="https://你的服务器地址" />`)}
      ${row("浏览器通知", "这台设备", "", `<button type="button" class="btn sm" onclick="Notification.requestPermission().then(p=>toast('浏览器通知：'+p))">允许</button>`)}
    </div>
  </form>

  ${revPrefs ? `<form class="grp" id="g-review" onsubmit="saveReviewPrefs(event)">
    <div class="grp-h"><h2>每日回顾</h2>${pill(!!revPrefs.enabled && !revPrefs.env_disabled, "已开启", "已关闭")}
      <div class="act"><button type="button" class="btn sm" onclick="api('POST','/api/review/run',{}).then((r)=>toast(r.posted ? '已发到聊天' : '今天没有需要你处理的事'))">现在回顾</button><button class="btn sm primary">保存</button></div></div>
    <div class="rows">
      ${row("每晚回顾", "今天做了什么、之前哪里说错了、还剩什么；没事就不发", "", `<input type="checkbox" name="enabled" ${revPrefs.enabled ? "checked" : ""} aria-label="每日回顾" />`, "sw")}
      ${row("时间", "", `<input name="time" type="time" value="${esc(revPrefs.time || "20:00")}" />`)}
      ${row("不再提的话题", "逗号分隔；聊天里说「别再提 X」也会加到这里", `<input name="muted" value="${esc((revPrefs.muted_topics || []).join("，"))}" />`)}
      ${row("日程开始前提醒", "分钟，0 = 不提醒；需要手机 App 打开「读取日历」", `<input name="lead" type="number" min="0" max="180" value="${esc(String(revPrefs.event_lead_min ?? 15))}" />`)}
      ${row("健康小结", "每天这个时间；需要手机 App 打开「读取健康」，只存每天的汇总", `<input name="htime" type="time" value="${esc(revPrefs.health_summary_time && revPrefs.health_summary_time !== "off" ? revPrefs.health_summary_time : "21:30")}" />`, `<input type="checkbox" name="health" ${revPrefs.health_enabled && revPrefs.health_summary_time !== "off" ? "checked" : ""} aria-label="健康小结" />`)}
    </div>
  </form>` : ""}

  <section class="grp" id="g-me"><span id="sMem" hidden></span>
    <div class="grp-h"><h2>${secNo("g-me")}你和记忆</h2></div>
    <form class="rows" onsubmit="saveProfile(event)">
      ${row("你的称呼", "", `<input name="name" value="${esc(prof.name || "")}" placeholder="例如 Jown" />`)}
      ${row("Agent 名字", "", `<input name="agent_name" value="${esc(prof.agent_name || "")}" placeholder="例如 小A" />`)}
      ${row("语气", "", `<input name="tone" value="${esc(prof.tone || "")}" placeholder="例如 简洁、用中文" />`)}
      ${row("关于你", "工作、常用网站、文件放哪", `<textarea name="about" rows="2">${esc(prof.about || "")}</textarea>`, "", "top")}
      ${row("完成时朗读结果", "", "", `<input type="checkbox" ${localStorage.getItem("aiw_tts") === "1" ? "checked" : ""} onchange="localStorage.setItem('aiw_tts', this.checked?'1':'')" aria-label="朗读" />`, "sw")}
      <input type="hidden" name="avatar" value="${esc(prof.avatar || "amber")}" />
      <div class="savebar"><button class="btn sm primary">保存</button></div>
    </form>
    <div class="rows">
      ${row("记忆", "聊天和每个任务都会参考；在聊天里说「记住…」「忘掉…」也行", `<span class="small">${mems.length} 条</span>`, `<button type="button" class="btn sm" onclick="go('memory')">管理记忆 ›</button>`)}
      ${row("Aiw 学到的经验", "做过的任务里遇到的问题和解决办法，下次直接用", "", `<button type="button" class="btn sm" onclick="go('lessons')">查看经验 ›</button>`)}
    </div>
  </section>

  ${updSection(upd)}

  <section class="grp" id="g-about">
    <div class="grp-h"><h2>${secNo("g-about")}关于</h2></div>
    <div class="rows">
      ${row("外观", "深色 / 浅色，默认跟随系统", themeSeg())}
      ${row("服务器", "", `<span class="mono">${esc(location.host)}</span>`, '<span class="chip ok">已连接</span>')}
      ${row("API Token", "保存在这台设备上", "", `<button class="btn sm" onclick="localStorage.removeItem('aiw_token');location.href=location.pathname">更换 Token</button>`)}
      ${row("API 文档", "", "", `<a class="btn sm" href="/docs" target="_blank">打开</a>`)}
      ${row("例程", "按时间自动交给 Agent 的任务", "", `<button class="btn sm" onclick="go('routines')">管理</button>`)}
    </div>
  </section>
  </div>`;
  // the original code looks models up under #sModel; keep that id on the form itself
  const g = $("g-model"); $("sModel").remove(); g.id = "sModel"; g.dataset.anchor = "g-model";
  const idx = document.querySelector('.set-index a[href="#g-model"]'); if (idx) idx.setAttribute("onclick", idx.getAttribute("onclick").replace("'g-model'", "'sModel'"));
  paintIcons($("settingsPage"));
  if (typeof loadWebTools === "function") loadWebTools().catch(() => {});   // v3.9.49 设置 › 联网工具
  if (typeof loadHomeAssistant === "function") loadHomeAssistant().catch(() => {});   // v3.9.94 设置 › 智能家居
  loadGemVoices(false);   // v4.0.4 Gemini 4 Live extended voice library (falls back to the curated list)
  applyProfile();
  fetchModels(false);
  connFilter(S.connCat || "全部");
  updResume();
  loadAllPcs();   // v4.0.21 全部电脑: 默认电脑 + 「把任务交给…」
  checkSkillMachines(); loadSkillUpdates(false);
  if (S.skillJob && !S.skillJob.done) pollSkillJob();
};

/* ======================================================= theme: 跟随系统 / 深色 / 浅色 */
Object.assign(IC, {
  plus: "M12 5v14M5 12h14", sun: "M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10zM12 1v2M12 21v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M1 12h2M21 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4",
  moon: "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z", spark: "M12 3l1.9 5.8L20 10.7l-5 3.9 1.7 6.4L12 17.3 7.3 21l1.7-6.4-5-3.9 6.1-1.9z",
  film: "M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4", doc: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M8 13h8M8 17h6",
  search: "M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16zM21 21l-4.3-4.3", image: "M3 5h18v14H3zM3 16l5-5 4 4 3-3 6 6M15.5 9.5h.01",
  ruler: "M3 17 17 3l4 4L7 21zM7 13l2 2M10 10l2 2M13 7l2 2", cube: "M12 2 21 7v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10", refresh: "M21 12a9 9 0 1 1-3-6.7L21 8M21 3v5h-5",
  code: "M8 6l-6 6 6 6M16 6l6 6-6 6M14 4l-4 16", link: "M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7",
});
function themeMode() { return localStorage.getItem("aiw_theme") || "system"; }
function applyTheme() {
  const m = themeMode();
  const t = m === "system" ? (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark") : m;
  document.documentElement.dataset.theme = t;
  const meta = document.querySelector('meta[name="theme-color"]'); if (meta) meta.content = t === "light" ? "#f6f3ec" : "#0a0a0a";
  const b = $("themeBtn"); if (b) { b.innerHTML = icon(t === "light" ? "moon" : "sun"); b.title = t === "light" ? "切到深色" : "切到浅色"; }
  if (NATIVE) try { NATIVE.postMessage({ op: "theme", theme: t }); } catch (e) {}
}
function setTheme(m) { localStorage.setItem("aiw_theme", m); applyTheme(); document.querySelectorAll(".themeseg input").forEach((i) => { i.checked = i.value === m; }); }
function themeSeg() {
  const m = themeMode();
  return `<div class="segsw themeseg">${[["system", "跟随系统"], ["dark", "深色"], ["light", "浅色"]].map(([v, t]) =>
    `<label><input type="radio" name="theme_ui" value="${v}" ${m === v ? "checked" : ""} onchange="setTheme('${v}')">${t}</label>`).join("")}</div>`;
}
matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (themeMode() === "system") applyTheme(); });
(function addThemeButton() {
  const bell = $("bell"); if (!bell || $("themeBtn")) return;
  bell.insertAdjacentHTML("beforebegin", `<button class="icon" id="themeBtn" aria-label="切换深浅色" onclick="setTheme(document.documentElement.dataset.theme==='light'?'dark':'light')"></button>`);
  applyTheme();
})();

/* ======================================================= composer "+": upload a file or pick installed skills */
S.skills = [];
/* v4.0.38: a skill with "open" is a page in the app (video-studio -> 视频工作台): choosing it opens the page, no token */
function skillOpens(id) {
  const s = (S.skillList || (typeof HK !== "undefined" && HK.list) || []).find((x) => x.id === id) || (id === "video-studio" ? { open: "studio" } : null);
  if (!s || !s.open) return false;
  if (s.open === "studio" && typeof studioOpen === "function") { studioOpen(); return true; }
  return false;
}
async function loadSkillList() { try { S.skillList = await api("GET", "/api/skills"); } catch (e) { S.skillList = S.skillList || []; } return S.skillList; }
(function setupPlus() {
  const clip = document.querySelector('#v-chat .composer button[aria-label="附件"]'); if (!clip) return;
  clip.innerHTML = icon("plus"); clip.setAttribute("aria-label", "添加"); clip.title = "上传文件或选择技能";
  clip.setAttribute("onclick", "togglePlus(event)");
  clip.insertAdjacentHTML("afterend", '<div class="plusmenu" id="plusMenu" role="menu"></div>');
  $("attach").insertAdjacentHTML("afterend", '<div class="skillchips" id="skillChips"></div>');
  document.addEventListener("click", (e) => { const m = $("plusMenu"); if (m && m.classList.contains("open") && !e.target.closest("#plusMenu") && !e.target.closest('#v-chat .composer button[aria-label="添加"]')) m.classList.remove("open"); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { const m = $("plusMenu"); if (m) m.classList.remove("open"); } });
})();
async function togglePlus(e) {
  if (e) e.preventDefault();
  const m = $("plusMenu"); if (m.classList.contains("open")) { m.classList.remove("open"); return; }
  m.innerHTML = `<button role="menuitem" onclick="$('plusMenu').classList.remove('open');$('file').click()"><span class="pi">${icon("clip")}</span><b>上传文件</b><span class="ck"></span><small>图片、PDF、Office 文档，会放到电脑上</small></button>
    <div class="sep"></div><div class="pm-h">技能</div><div id="pmSkills"><div class="small" style="padding:6px 10px">加载中…</div></div>`;
  m.classList.add("open");
  const list = await loadSkillList();
  const btn = (s) => `<button role="menuitemcheckbox" class="${S.skills.includes(s.id) ? "on" : ""}" onclick="pickSkill('${esc(s.id)}')">
      <span class="pi">${icon(IC[s.icon] ? s.icon : "spark")}</span><b>${esc(s.title)}</b><span class="ck">${icon("check")}</span><small>${esc(s.desc || s.path || "")}</small></button>`;
  $("pmSkills").innerHTML = skillGroups(list).map((g) => g.items ? `<details class="pm-pack"><summary><span class="pi">${icon("spark")}</span><b>${esc(g.title)}</b><small>${g.items.length} 个技能</small></summary>${g.items.map(btn).join("")}</details>` : btn(g)).join("")
    + `<button onclick="$('plusMenu').classList.remove('open');go('settings');setTimeout(()=>{const g=document.getElementById('g-skill');g&&g.scrollIntoView()},400)"><span class="pi">${icon("settings")}</span><b>管理技能</b><span class="ck"></span><small>添加你自己装在电脑上的技能</small></button>`;
}
function pickSkill(id) {
  if (!S.skills.includes(id) && skillOpens(id)) { $("plusMenu").classList.remove("open"); return; }   // v4.0.38
  S.skills = S.skills.includes(id) ? S.skills.filter((x) => x !== id) : S.skills.concat(id);
  document.querySelectorAll("#pmSkills button").forEach((b) => { const on = b.getAttribute("onclick") === `pickSkill('${id}')`; if (on) b.classList.toggle("on", S.skills.includes(id)); });
  renderSkillChips(); $("prompt").focus();
}
function renderSkillChips() {
  const name = (id) => ((S.skillList || []).find((s) => s.id === id) || { title: id }).title;
  $("skillChips").innerHTML = S.skills.map((id) => `<span class="skillchip">${icon("spark")}${esc(name(id))}<button onclick="pickSkill('${esc(id)}')" aria-label="移除">${icon("x")}</button></span>`).join("");
}
const _submitPrompt = submitPrompt;
submitPrompt = async function (e) {
  const p = $("prompt");
  if (S.skills.length && p.value.trim() && !/^【技能[:：]/.test(p.value)) {
    p.value = `【技能：${S.skills.join("、")}】\n` + p.value;
    S.skills = []; renderSkillChips();
  }
  return _submitPrompt(e);
};
function skillBadges(root) {
  root.querySelectorAll(".u .bubble").forEach((b) => {
    if (b.dataset.sk) return; b.dataset.sk = "1";
    b.innerHTML = b.innerHTML.replace(/【技能[:：]([^】]+)】\n?/g, (_, names) => names.split(/[、,，\s]+/).filter(Boolean).map((n) => `<span class="sk">⚡ ${n}</span>`).join("") + "<br>");
  });
}
const _renderChat2 = renderChat;
renderChat = function (scroll) { _renderChat2(scroll); const b = $("msgs"); if (b) skillBadges(b); };

/* settings › 技能: built-in list + your own; 安装 runs `npx skills add` on every computer */
const SK_ST = { waiting: "排队", waking: "唤醒中", installing: "安装中", ok: "已装好", failed: "失败" };
function skillSection(list) {
  const job = S.skillJob;
  return `<section class="grp" id="g-skill">
    <div class="grp-h"><h2>${secNo("g-skill")}技能</h2><span class="chip ok">${(list || []).length} 个可用</span></div>
    <div class="grp-d">在对话框点「+」选技能，Agent 会先读电脑上这个技能的 SKILL.md 再动手。新技能填一行就会装到所有电脑的 ~/.claude/skills/。</div>
    <div class="rows">
      <form onsubmit="installSkill(event)">${row("安装技能", "装到所有电脑", `<div class="inl"><input name="src" placeholder="npx skills add openfilm/openfilm，或 owner/repo、GitHub 链接" required ${job && !job.done ? "disabled" : ""} /></div>`,
        `<button class="btn sm primary" ${job && !job.done ? "disabled" : ""}>${job && !job.done ? "安装中…" : "安装"}</button>`, "top")}</form>
      <div id="skJob">${skillJobHtml(job)}</div>
      <div id="skUpd" class="skupd"><span class="small">正在读取技能版本…</span></div>
      ${skillGroups(list).map((g) => g.items ? `<div class="rw"><div class="k">${esc(g.title)}<small>${esc(g.pack)} · ${g.items.length} 个</small></div><div class="v"><details><summary class="small">包含的技能</summary><span class="small mono">${g.items.map((s) => esc(s.id)).join("<br>")}</span></details></div>
        <div class="t"><button class="btn sm ghost" style="color:var(--bad)" onclick="delSkillPack('${esc(g.pack)}', '${esc(g.title)}')">删除整包</button></div></div>` : [g].map((s) => `<div class="rw"><div class="k">${esc(s.title)}<small>${esc(s.id)}</small></div><div class="v"><span class="small">${esc(s.desc || "")}</span>${s.path ? `<span class="mono">${esc(s.path)}</span>` : ""}${s.builtin ? "" : `<span class="skm" data-sk="${esc(s.id)}"><span class="small">正在检查各电脑…</span></span>`}</div>
        <div class="t">${s.builtin ? '<span class="tag">内置</span>' : `${s.source ? `<button class="btn sm ghost" onclick="syncSkill('${esc(s.source)}')" title="${esc(s.source)}">同步</button>` : ""}<button class="btn sm ghost" style="color:var(--bad)" onclick="delSkill('${esc(s.id)}')">删除</button>`}</div></div>`).join("")).join("")}
      <details class="skmanual"><summary class="small">已经手动装好了？只登记文件夹</summary>
      <form onsubmit="addSkill(event)">${row("登记技能", "默认 ~/.claude/skills/名字", `<div class="inl"><input name="id" placeholder="名字，如 pdf-tools" required style="flex:.6" /><input name="path" placeholder="留空 = ~/.claude/skills/名字" /></div><input name="desc" placeholder="一句话说明它能做什么（可选）" />`, `<button class="btn sm">登记</button>`, "top")}</form></details>
    </div></section>`;
}
function skillJobHtml(job) {
  if (!job || !job.machines) return "";
  const ms = Object.entries(job.machines);
  if (job.done && ms.every(([, m]) => m.state === "ok")) return "";  // the skill's own row already shows each computer
  return `<div class="skjob ${job.done ? "done" : ""}"><div class="small">${job.done ? "安装完成" : "正在安装"} · <span class="mono">${esc(job.source)}</span></div>
    ${ms.map(([id, m]) => `<div class="skm-row"><b>${esc(m.name)}</b><span class="chip ${m.state === "ok" ? "ok" : m.state === "failed" ? "bad" : ""}">${SK_ST[m.state] || m.state}</span>
      <span class="small">${m.state === "ok" ? esc((m.skills || []).join("、")) : esc(m.error || "")}</span>
      ${m.log ? `<details><summary class="small">日志</summary><pre class="mono">${esc(m.log)}</pre></details>` : ""}</div>`).join("")}</div>`;
}
async function installSkill(e) {
  e.preventDefault();
  try { S.skillJob = await api("POST", "/api/skills/install", { source: e.target.elements.src.value.trim() }); loadSettings().then(() => { const g = $("g-skill"); g && g.scrollIntoView(); }); pollSkillJob(); }
  catch (err) { toast("安装失败：" + err.message); }
}
async function syncSkill(src) {
  try { S.skillJob = await api("POST", "/api/skills/install", { source: src }); toast("开始同步到所有电脑"); loadSettings(); pollSkillJob(); } catch (err) { toast(err.message); }
}
let skPoll = null;
function pollSkillJob() {
  clearTimeout(skPoll);
  skPoll = setTimeout(async () => {
    try { S.skillJob = await api("GET", "/api/skills/install"); } catch (e) { return; }
    const box = $("skJob"); if (box) box.innerHTML = skillJobHtml(S.skillJob);
    if (S.skillJob && !S.skillJob.done) pollSkillJob(); else if (S.view === "settings") loadSettings();
  }, 2000);
}
/* v3.9.51 检查更新 / 一键更新：内置技能对比 AIW 里的版本，安装的技能对比 GitHub 最新提交，自建技能在各电脑间同步 */
const SKU_KIND = { builtin: "内置", installed: "安装", self: "自建" };
const SKU_ST = { ok: ["最新", "ok"], update: ["有更新", "warn"], sync: ["待同步", "warn"], conflict: ["多处改动", "bad"],
  upstream: ["上游有新版", ""], record: ["待存档", ""], "n/a": ["随安装脚本", ""] };
const SKU_M = { ok: "✓", has: "✓", old: "旧版", missing: "未装", changed: "改过", conflict: "冲突" };
let skuPoll = null;
async function loadSkillUpdates(refresh) {
  const box = $("skUpd"); if (!box) return;
  if (refresh) box.innerHTML = `<span class="small">正在检查每台电脑和 GitHub…</span>`;
  try { S.skUpd = await api("GET", "/api/skills/updates" + (refresh ? "?refresh=1" : "")); }
  catch (e) { box.innerHTML = `<span class="small">检查失败：${esc(e.message)}</span> <button class="btn sm ghost" onclick="loadSkillUpdates(true)">重试</button>`; return; }
  renderSkillUpdates();
  if (S.skUpd.job && !S.skUpd.job.done) pollSkillUpdate();
}
function renderSkillUpdates() {
  const box = $("skUpd"), u = S.skUpd; if (!box || !u) return;
  const job = u.job && !u.job.done ? u.job : null, auto = u.auto || {};
  const act = (u.items || []).filter((i) => ["update", "sync", "conflict", "record"].includes(i.state));
  const when = u.checked_at ? new Date(u.checked_at * 1000).toLocaleString() : "";
  const mname = (id) => ((u.machines || {})[id] || {}).name || id;
  const off = Object.values(u.machines || {}).filter((m) => !m.online).map((m) => m.name);
  const packRows = Object.values(u.packs || {}).map((p) => `<div class="skm-row"><b>${esc(p.title)}<small> 技能包 · ${p.ids.length} 个</small></b>
      <span class="chip ${p.state === "ok" ? "ok" : "warn"}">${p.state === "ok" ? "已装齐" : "不完整"}</span>
      <span class="small">${esc(p.detail || (p.source ? "来自 " + p.source : ""))} ${Object.entries(p.machines || {}).map(([m, n]) => `<span class="chip ${n === p.ids.length ? "ok" : ""}">${esc(mname(m))} ${n}/${p.ids.length}</span>`).join("")}
      ${!job ? `<button class="btn sm ghost" style="color:var(--bad)" onclick="delSkillPack('${esc(p.id)}', '${esc(p.title)}')">删除整包</button>` : ""}</span>
      <details><summary class="small">包含的技能</summary><div class="small mono">${p.ids.map(esc).join("<br>")}</div></details></div>`).join("");
  const rows = packRows + (u.items || []).filter((i) => i.kind !== "pack" && (i.state !== "ok" || i.kind === "self")).map((i) => {
    const st = SKU_ST[i.state] || [i.state, ""]; const js = job && job.items && job.items[i.id];
    const up = i.upstream && i.upstream.ahead ? `<details><summary class="small">上游 ${esc(i.upstream.repo)} 新 ${i.upstream.ahead} 个提交</summary><div class="small">${(i.upstream.msgs || []).map(esc).join("<br>")}</div></details>` : "";
    return `<div class="skm-row"><b>${esc(i.title || i.id)}<small> ${SKU_KIND[i.kind] || ""}</small></b>
      <span class="chip ${js ? (js.state === "ok" ? "ok" : js.state === "failed" ? "bad" : "") : st[1]}">${js ? (SK_ST[js.state] || ({ running: "更新中" })[js.state] || js.state) : st[0]}</span>
      <span class="small">${esc(js && (js.error || js.msg) || i.detail || "")} ${Object.entries(i.machines || {}).map(([m, s]) => `<span class="chip ${s === "ok" || s === "has" || s === "changed" ? "ok" : s === "conflict" ? "bad" : ""}">${esc(mname(m))} ${SKU_M[s] || s}</span>`).join("")}
      ${["update", "sync", "conflict", "record"].includes(i.state) && !job ? `<button class="btn sm ghost" onclick="runSkillUpdate(['${esc(i.id)}'])">更新</button>` : ""}</span>${up}</div>`;
  }).join("");
  box.innerHTML = `<div class="skupd-h"><span class="small">${when ? "上次检查 " + esc(when) : "还没检查过"}${off.length ? " · 未开机：" + off.map(esc).join("、") : ""}</span>
      <span class="sp"></span>
      <label class="small"><input type="checkbox" ${auto.sync_self ? "checked" : ""} onchange="setSkillAuto({sync_self:this.checked})" /> 自建技能每 ${auto.hours || 2} 小时自动同步</label>
      <label class="small"><input type="checkbox" ${auto.update_all ? "checked" : ""} onchange="setSkillAuto({update_all:this.checked})" /> 全部自动更新</label>
      <button class="btn sm" ${job ? "disabled" : ""} onclick="loadSkillUpdates(true)">检查更新</button>
      <button class="btn sm primary" ${job || !act.length ? "disabled" : ""} onclick="runSkillUpdate()">${job ? "更新中…" : act.length ? `一键更新（${act.length}）` : "一键更新"}</button></div>
    ${rows || `<div class="small">${when ? "所有技能都是最新的。" : ""}</div>`}`;
}
async function delSkillPack(owner, title) {   /* v3.9.56 */
  if (!confirm(`把「${title}」的全部技能从每台开着的电脑上移走？（会先放进 ~/.claude/.aiw-skill-backup/，可以找回）`)) return;
  try { const r = await api("DELETE", "/api/skills/pack?owner=" + encodeURIComponent(owner)); toast(`已移走 ${(r.removed || []).length} 个技能` + ((r.offline || []).length ? `；没开机的：${r.offline.join("、")}` : "")); await loadSkillList(); loadSkillUpdates(true); if (typeof render === "function" && S.view === "settings") render(); }
  catch (e) { toast(e.message); }
}
/* v3.9.56: skills of one pack (front matter owner: system-pack/…) are shown together */
function skillGroups(list) {
  const out = [], packs = {};
  for (const s of list || []) {
    if (!s.pack) { out.push(s); continue; }
    if (!packs[s.pack]) { packs[s.pack] = { pack: s.pack, title: ((S.skUpd && S.skUpd.packs && S.skUpd.packs[s.pack]) || {}).title || s.pack.split("/").pop() + " 技能包", items: [] }; out.push(packs[s.pack]); }
    packs[s.pack].items.push(s);
  }
  return out;
}
async function runSkillUpdate(ids) {
  try { const j = await api("POST", "/api/skills/update", ids ? { ids } : {}); S.skUpd = { ...(S.skUpd || {}), job: j }; renderSkillUpdates(); pollSkillUpdate(); }
  catch (e) { toast(e.message); }
}
function pollSkillUpdate() {
  clearTimeout(skuPoll);
  skuPoll = setTimeout(async () => {
    let j; try { j = await api("GET", "/api/skills/update"); } catch (e) { return; }
    S.skUpd = { ...(S.skUpd || {}), job: j }; renderSkillUpdates();
    if (j && !j.done) pollSkillUpdate();
    else { const bad = Object.values((j && j.items) || {}).filter((x) => x.state === "failed").length; toast(bad ? `${bad} 个技能没更新成功` : "技能已更新"); loadSkillUpdates(false); checkSkillMachines(); }
  }, 2500);
}
async function setSkillAuto(c) {
  try { const a = await api("PUT", "/api/settings/skills_auto", c); S.skUpd = { ...(S.skUpd || {}), auto: a }; renderSkillUpdates(); } catch (e) { toast(e.message); }
}
async function checkSkillMachines() {
  if (!document.querySelector(".skm[data-sk]")) return;
  let r = {}; try { r = await api("GET", "/api/skills/check"); } catch (e) { return; }
  document.querySelectorAll(".skm[data-sk]").forEach((el) => {
    const id = el.dataset.sk;
    el.innerHTML = Object.values(r).map((m) => m.offline ? `<span class="chip">${esc(m.name)} · 未开机</span>`
      : (m.has || []).includes(id) ? `<span class="chip ok">${esc(m.name)} ✓</span>` : `<span class="chip bad">${esc(m.name)} 未装</span>`).join("") || "";
  });
}
async function addSkill(e) {
  e.preventDefault(); const f = e.target.elements;
  const mine = (S.skillList || []).filter((s) => !s.builtin);
  const id = f.id.value.trim();
  mine.push({ id, title: id, path: f.path.value.trim() || `~/.claude/skills/${id}`, desc: f.desc.value.trim() });
  try { S.skillList = await api("PUT", "/api/skills/custom", mine); toast("已登记"); loadSettings(); } catch (err) { toast("登记失败：" + err.message); }
}
async function delSkill(id) {
  if (!confirm("从列表删除 " + id + "？（电脑上的文件夹不会删）")) return;
  const mine = (S.skillList || []).filter((s) => !s.builtin && s.id !== id);
  S.skillList = await api("PUT", "/api/skills/custom", mine); loadSettings();
}

/* ======================================================= settings › 连接器 */
// v3.9.27: every connector connects directly — no relay. kind:
//   oauth      official remote MCP + OAuth (discovery, dynamic registration, PKCE); some also take an API key (alt)
//   native     aiw's own Google / Microsoft tools with your OAuth client (高级 › OAuth 客户端)
//   rest_oauth vendor REST API + OAuth (your client), preset tools
//   token      official remote MCP with an API key;  rest_token  vendor REST API with an API key
//   mcp_url    the vendor's own official MCP address from its open platform
const SI = (slug) => `https://cdn.jsdelivr.net/npm/simple-icons@13/icons/${slug}.svg`;
const CONNECTORS = [
  { id: "gmail", name: "Gmail", cat: "办公", logo: "gmail", kind: "native", provider: "google", desc: "读邮件、搜邮件、起草和发送（Google 官方 API）" },
  { id: "gcal", name: "Google 日历", cat: "办公", logo: "googlecalendar", kind: "native", provider: "google", desc: "查日程、建会议、改日程" },
  { id: "gdrive", name: "Google 云端硬盘", cat: "文件", logo: "googledrive", kind: "native", provider: "google", desc: "搜索、下载、上传文件" },
  { id: "github", name: "GitHub", cat: "开发", logo: "github", kind: "oauth", provider: "github", alt: { url: "https://api.githubcopilot.com/mcp/", header: "Bearer", keyName: "个人访问令牌 ghp_… / github_pat_…", keyUrl: "https://github.com/settings/personal-access-tokens" }, desc: "仓库、Issue、PR、代码搜索（官方 MCP）" },
  { id: "notion", name: "Notion", cat: "办公", logo: "notion", kind: "oauth", desc: "读写页面和数据库（官方 MCP）" },
  { id: "slack", name: "Slack", cat: "沟通", logo: "slack", kind: "oauth", provider: "slack", desc: "读频道、发消息、搜聊天记录（官方 MCP，需自建 Slack App）" },
  { id: "outlook", name: "Outlook", cat: "办公", logo: "", letter: "O", color: "#0a64d6", kind: "native", provider: "microsoft", desc: "Outlook 邮件和日历（Microsoft Graph，个人和工作账号）" },
  { id: "onepassword", name: "1Password", cat: "安全", logo: "1password", kind: "rest_token", keyName: "1Password Connect 令牌", keyUrl: "https://developer.1password.com/docs/connect/get-started/", baseName: "Connect 服务地址 https://…", desc: "按需读取登录信息（1Password Connect，自托管）" },
  { id: "asana", name: "Asana", cat: "项目", logo: "asana", kind: "oauth", provider: "asana", desc: "任务、项目、评论（官方 MCP）" },
  { id: "box", name: "Box", cat: "文件", logo: "box", kind: "rest_oauth", provider: "box", desc: "企业文件搜索和读取（Box API）" },
  { id: "calendly", name: "Calendly", cat: "办公", logo: "calendly", kind: "rest_token", keyName: "Personal Access Token", keyUrl: "https://calendly.com/integrations/api_webhooks", desc: "预约链接和日程" },
  { id: "canva", name: "Canva", cat: "设计", logo: "canva", kind: "rest_oauth", provider: "canva", desc: "列出、导出设计（Canva Connect API）" },
  { id: "dropbox", name: "Dropbox", cat: "文件", logo: "dropbox", kind: "rest_oauth", provider: "dropbox", desc: "文件搜索、读取、分享链接" },
  { id: "adobe", name: "Adobe 创意工具", cat: "设计", logo: "", letter: "A", color: "#eb1000", kind: "oauth", preset: "adobe", loginName: "Adobe", desc: "Photoshop、Lightroom、Illustrator、Firefly、Premiere、Express、InDesign、Stock（Adobe 官方 MCP，50+ 工具；结果图片自动存成任务文件并放到电脑上）" },
  { id: "figma", name: "Figma", cat: "设计", logo: "figma", kind: "rest_token", keyName: "Personal access token（figd_…）", keyUrl: "https://www.figma.com/developers/api#access-tokens", desc: "读取设计稿、导出切图" },
  { id: "linear", name: "Linear", cat: "项目", logo: "linear", kind: "oauth", alt: { url: "https://mcp.linear.app/mcp", header: "Bearer", keyName: "Linear API Key（lin_api_…）", keyUrl: "https://linear.app/settings/account/security" }, desc: "Issue、项目、周期（官方 MCP）" },
  { id: "jira", name: "Jira / Confluence", cat: "项目", logo: "jira", kind: "oauth", desc: "工单和文档（Atlassian 官方 MCP）" },
  { id: "trello", name: "Trello", cat: "项目", logo: "trello", kind: "rest_token", keyName: "Token", key2Name: "API Key", keyUrl: "https://trello.com/power-ups/admin", desc: "看板和卡片" },
  { id: "todoist", name: "Todoist", cat: "项目", logo: "todoist", kind: "rest_token", keyName: "API Token", keyUrl: "https://app.todoist.com/app/settings/integrations/developer", desc: "待办和提醒" },
  { id: "feishu", name: "飞书", cat: "沟通", logo: "", letter: "飞", color: "#3370ff", kind: "mcp_url", desc: "消息、文档、多维表格（飞书开放平台生成的官方 MCP 地址）" },
  { id: "dingtalk", name: "钉钉", cat: "沟通", logo: "", letter: "钉", color: "#1a7cff", kind: "mcp_url", desc: "消息和待办（钉钉开放平台生成的官方 MCP 地址）" },
  { id: "huggingface", name: "Hugging Face", cat: "开发", logo: "huggingface", kind: "token", url: "https://huggingface.co/mcp", header: "Bearer", keyName: "Access Token（hf_…）", keyUrl: "https://huggingface.co/settings/tokens", desc: "搜模型、数据集、Spaces" },
  { id: "supabase", name: "Supabase", cat: "开发", logo: "supabase", kind: "token", url: "https://mcp.supabase.com/mcp", header: "Bearer", keyName: "Personal Access Token（sbp_…）", keyUrl: "https://supabase.com/dashboard/account/tokens", desc: "数据库查询、表结构、项目" },
  { id: "stripe", name: "Stripe", cat: "开发", logo: "stripe", kind: "oauth", alt: { url: "https://mcp.stripe.com", header: "Bearer", keyName: "Restricted Key（rk_… 推荐只读）", keyUrl: "https://dashboard.stripe.com/apikeys" }, desc: "订单、客户、退款查询（官方 MCP）" },
  { id: "firecrawl", name: "Firecrawl", cat: "开发", logo: "", letter: "F", color: "#ff6a00", kind: "token", url: "https://mcp.firecrawl.dev/{{secret:conn_firecrawl}}/v2/mcp", keyName: "Firecrawl API Key（fc-…）", keyUrl: "https://www.firecrawl.dev/app/api-keys", desc: "整站抓取、网页转 Markdown" },
  { id: "pan115", name: "115 网盘", cat: "文件", logo: "", letter: "115", color: "#2777f8", kind: "qr115", desc: "微信加密备份的目标网盘：用 115 App 扫码登录（不用开放平台 AppID），登录信息只加密存在 aiw 服务器；文件从手机直传，不经过服务器" },
  { id: "tavily", name: "Tavily", cat: "开发", logo: "", letter: "T", color: "#3b5bdb", kind: "token", url: "https://mcp.tavily.com/mcp/?tavilyApiKey={{secret:conn_tavily}}", keyName: "Tavily API Key（tvly-…）", keyUrl: "https://app.tavily.com", desc: "面向 AI 的联网搜索" },
];
const CONN_CATS = ["全部", "已连接", "办公", "文件", "沟通", "项目", "设计", "开发", "安全"];
const CONN_ST = { ok: ["ok", "已连接"], pending: ["", "等待授权"], needs_client: ["bad", "需要 OAuth 客户端"], needs_reauth: ["bad", "需要重新授权"], error: ["bad", "连接失败"] };
const connLogo = (c) => `<span class="lg">${c.logo ? `<img src="${SI(c.logo)}" alt="" loading="lazy" onerror="this.outerHTML='<span>${esc(c.name[0])}</span>'">` : `<span style="color:${c.color || "#333"}">${esc(c.letter || c.name[0])}</span>`}</span>`;
// the connection record behind a connector (native Google services share one record "google")
function connRec(c) {
  const all = S.conns || [];
  if (c.kind === "native") return all.find((r) => r.id === c.provider && ((r.services || []).includes(c.id) || (r.legacy_services || []).includes(c.id)));
  return all.find((r) => r.id === c.id);
}
function connState(c, mcp) {
  if (["token", "mcp_url"].includes(c.kind) || (c.alt && mcp.some((m) => m.name === c.id))) {
    if (mcp.some((m) => m.name === c.id)) return { st: "ok", via: "mcp" };
  }
  const r = connRec(c);
  if (!r) return { st: "" };
  if (c.kind === "native" && r.status === "ok" && !(r.services || []).includes(c.id)) return { st: "needs_reauth", msg: r.status_msg, rec: r };
  return { st: r.status || "", msg: r.status_msg, rec: r };
}
function connSection(mcp) {
  const states = Object.fromEntries(CONNECTORS.map((c) => [c.id, connState(c, mcp)]));
  const n = CONNECTORS.filter((c) => states[c.id].st === "ok").length;
  const nBad = CONNECTORS.filter((c) => ["needs_reauth", "error"].includes(states[c.id].st)).length;
  const keyForm = (c, k) => `<div class="inl"><input type="password" autocomplete="off" placeholder="${esc(k.keyName)}" id="ck_${c.id}" /><button type="button" class="btn sm primary" onclick="connSave('${c.id}')">测试并连接</button></div>
         <span class="small">加密保存在服务器，只用来调 ${esc(c.name)} 的官方接口。<a href="${esc(k.keyUrl)}" target="_blank" rel="noopener">去生成 →</a></span>`;
  const rows = CONNECTORS.map((c) => {
    const s = states[c.id]; const connected = s.st === "ok";
    let form = "";
    if (c.kind === "qr115") form = pan115Form(s.rec);
    else if (c.kind === "token") form = keyForm(c, c);
    else if (c.kind === "mcp_url") form = `<div class="inl"><input type="password" autocomplete="off" placeholder="https://…（开放平台生成的 MCP 地址）" id="ck_${c.id}" /><button type="button" class="btn sm primary" onclick="connSave('${c.id}')">测试并连接</button></div>
         <span class="small">在 ${esc(c.name)} 开放平台创建应用并开通官方 MCP 服务，把生成的地址粘到这里（地址里含你的凭证，加密保存）。</span>`;
    else if (c.kind === "rest_token") form = `${c.baseName ? `<input autocomplete="off" placeholder="${esc(c.baseName)}" id="cb_${c.id}" />` : ""}${c.key2Name ? `<input type="password" autocomplete="off" placeholder="${esc(c.key2Name)}" id="ck2_${c.id}" />` : ""}
         <div class="inl"><input type="password" autocomplete="off" placeholder="${esc(c.keyName)}" id="ck_${c.id}" /><button type="button" class="btn sm primary" onclick="connSaveRest('${c.id}')">保存并连接</button></div>
         <span class="small">直连 ${esc(c.name)} 官方 API，密钥加密保存。<a href="${esc(c.keyUrl)}" target="_blank" rel="noopener">去生成 →</a></span>`;
    else {
      const prov = c.provider && (S.oauthCfg.providers || {})[c.provider];
      const needClient = ["native", "rest_oauth"].includes(c.kind) && prov && !prov.configured;
      form = `<div class="inl">${c.id === "gmail" ? `<label class="small"><input type="checkbox" id="csend_gmail" /> 允许直接发送（多申请 gmail.send）</label>` : ""}<button type="button" class="btn sm primary" onclick="connOAuth('${c.id}')">${needClient ? "先填 OAuth 客户端" : `用 ${esc(c.provider ? (prov && prov.name) || c.name : c.loginName || c.name)} 账号登录`}</button></div>
         <span class="small">${c.kind === "oauth" ? "官方远程 MCP，浏览器里登录授权，token 加密保存、自动刷新。" : `用你自己的 ${esc((prov && prov.name) || "")} OAuth 客户端直连官方 API（在下面「高级」里填）。`}${s.msg ? " · " + esc(s.msg) : ""}</span>
         ${c.alt ? `<details class="more"><summary>${icon("chev")}或者用 API Key</summary>${keyForm(c, c.alt)}</details>` : ""}${c.preset ? connPresetForm(c, s.rec) : ""}`;
    }
    const chip = s.st && s.st !== "ok" ? `<span class="chip ${CONN_ST[s.st] ? CONN_ST[s.st][0] : ""}">${esc(s.msg && s.st === "needs_reauth" ? s.msg : (CONN_ST[s.st] || ["", s.st])[1])}</span>` : connected ? '<span class="chip ok">已连接</span>' : "";
    const act = c.kind === "qr115" ? (s.rec ? `<button type="button" class="btn sm" onclick="pan115Refresh()">刷新</button>${connected ? "" : `<button type="button" class="btn sm primary" onclick="this.closest('.conn').classList.add('open');pan115Login()">重新扫码</button>`}<button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="pan115Disconnect()">断开</button>`
        : `<button type="button" class="link" onclick="this.closest('.conn').classList.toggle('open')">连接</button>`)
      : connected ? `<button type="button" class="btn sm" onclick="connTest('${c.id}')">测试</button><button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="connRemove('${c.id}')">断开</button>`
      : s.st === "needs_reauth" ? `<button type="button" class="btn sm primary" onclick="connOAuth('${c.id}')">重新授权</button><button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="connRemove('${c.id}')">删除</button>`
      : `<button type="button" class="link" onclick="this.closest('.conn').classList.toggle('open');const i=document.getElementById('ck_${c.id}');i&&i.focus()">连接</button>`;
    return `<div class="conn ${connected ? "is-on" : ""}" data-cat="${c.cat}" data-name="${esc(c.name.toLowerCase())}" id="cn_${c.id}">${connLogo(c)}
      <div class="nm">${esc(c.name)}${chip}</div>
      <div class="t">${act}</div>
      <div class="ds" id="cs_${c.id}">${esc(c.kind === "qr115" && s.rec ? pan115Line(s.rec) : c.desc)}</div>
      <div class="form">${form}</div></div>`; }).join("");
  const custom = (S.conns || []).filter((r) => r.connector === "mcp");
  const cfg = S.oauthCfg || { providers: {} };
  const provRows = Object.entries(cfg.providers || {}).map(([pid, p]) => `<div class="rw"><div class="k">${esc(p.name)}${p.configured ? ' <span class="chip ok">已配置</span>' : ""}<div class="small">${esc(p.help || "")}${p.console ? ` <a href="${esc(p.console)}" target="_blank" rel="noopener">打开控制台 →</a>` : ""}</div></div>
      <div class="v"><div class="inl"><input name="cid_${pid}" autocomplete="off" placeholder="client_id" value="${esc(p.client_id || "")}" /><input name="csec_${pid}" type="password" autocomplete="new-password" placeholder="${p.has_secret ? "client_secret 已保存，留空不改" : "client_secret"}" /></div></div></div>`).join("");
  return `<section class="grp" id="g-conn">
    <div class="grp-h"><h2>${secNo("g-conn")}连接器</h2>${n ? `<span class="chip ok">${n} 个已连接</span>` : '<span class="chip">未连接</span>'}${nBad ? `<span class="chip bad">${nBad} 个需要重新授权</span>` : ""}</div>
    <div class="grp-d">每个连接器都直连官方服务（官方远程 MCP + OAuth、官方 API + 你自己的 OAuth 客户端或 API Key），不经过任何第三方中转。token 加密保存在 aiw 服务器，模型看不到。发邮件、建日程、上传文件这类写操作执行前都会弹卡片请你允许。</div>
    <div class="rows"><div class="connfilter">${CONN_CATS.map((c) => `<button type="button" data-c="${c}" onclick="connFilter('${c}')">${c}</button>`).join("")}<input placeholder="搜索连接器" oninput="connFilter(S.connCat||'全部', this.value)" /></div>
    <div id="connList">${rows}</div></div>
    <form class="rows" onsubmit="connAddMcp(event)">
      <div class="rw head"><div class="k">自定义 MCP 服务器（URL）</div><div>${custom.length ? `<span class="chip ok">${custom.length} 个</span>` : ""}</div></div>
      ${custom.map((r) => `<div class="rw"><div class="k"><b>${esc(r.name)}</b><span class="mono">${esc(r.mcp_url || "")}</span></div><div class="v"><span class="chip ${(CONN_ST[r.status] || [""])[0]}">${esc((CONN_ST[r.status] || ["", r.status])[1])}</span></div>
        <div class="t">${r.status !== "ok" ? `<button type="button" class="btn sm primary" onclick="connReauth('${r.id}')">授权</button>` : ""}<button type="button" class="btn sm ghost" style="color:var(--bad)" onclick="connDelete('${r.id}')">删除</button></div></div>`).join("")}
      <details class="more"><summary>${icon("chev")}添加 MCP 服务器<span class="cnt">需要登录时自动走 OAuth</span></summary>
        ${row("地址", "https:// 开头的远程 MCP（Streamable HTTP 或 SSE）", `<input name="url" placeholder="https://example.com/mcp" required />`)}
        ${row("名称", "", `<input name="name" placeholder="如 sentry" />`)}
        ${row("API Key", "服务用固定密钥时填（作为 Bearer），否则留空走 OAuth", `<input name="bearer" type="password" autocomplete="new-password" />`)}
        ${row("client_id / secret", "服务不支持动态注册时，填你在它那里注册的客户端", `<div class="inl"><input name="client_id" autocomplete="off" placeholder="client_id" /><input name="client_secret" type="password" autocomplete="new-password" placeholder="client_secret（可选）" /></div>`)}
        <div class="savebar"><span class="note" id="mcpAddNote">回调地址：<span class="mono">${esc(cfg.redirect_uri || "")}</span></span><button class="btn sm primary">连接</button></div>
      </details>
    </form>
    <form class="rows" onsubmit="connImportOpenAPI(event)">
      <div class="rw head"><div class="k">导入 OpenAPI（URL / JSON / YAML）</div><div></div></div>
      <details class="more"><summary>${icon("chev")}导入 OpenAPI 文档<span class="cnt">每个接口变成一个工具</span></summary>
        ${row("文档地址", "或者在下面粘贴", `<input name="url" placeholder="https://api.example.com/openapi.json" />`)}
        ${row("文档内容", "JSON 或 YAML", `<textarea name="spec" rows="4" placeholder="openapi: 3.0.0 …"></textarea>`)}
        ${row("前缀 / API Key", "按文档的 securitySchemes 自动放进请求头或查询参数", `<div class="inl"><input name="prefix" placeholder="acme" /><input name="api_key" type="password" autocomplete="new-password" placeholder="API Key（可选）" /></div>`)}
        <div class="savebar"><span class="note" id="oaNote">GET 直接调用，其它方法执行前请你允许</span><button class="btn sm primary">导入</button></div>
      </details>
    </form>
    <form class="rows" id="connAdv" onsubmit="connSaveAdv(event)">
      <details class="more" ${(S.conns || []).some((r) => r.status === "needs_client") ? "open" : ""}><summary>${icon("chev")}高级 · OAuth 回调地址和客户端<span class="cnt">Google、Microsoft 等需要你自己的 OAuth 客户端</span></summary>
        ${row("公网地址", "aiw 有公网 https 域名时填（Cloudflare Tunnel / Tailscale Funnel / 自有域名）；留空用本机回环地址", `<input name="public_url" placeholder="https://aiw.example.com" value="${esc(cfg.public_url || "")}" />`)}
        ${row("要登记的重定向 URI", "在各家开发者控制台创建 OAuth 客户端时，把这个地址填进「重定向 URI / Callback URL」", `<span class="mono" id="connRedirect">${esc(cfg.redirect_uri || "")}</span>`)}
        ${row("连接器代理", "连接器的授权和调用走这个代理（http:// / socks5://），比如从国内访问 Adobe；单个连接器里填的优先", `<input name="conn_proxy" autocomplete="off" placeholder="留空 = 不用代理（或环境变量 HTTPS_PROXY）" value="${esc(cfg.proxy || "")}" />`)}
        ${provRows}
        <div class="savebar"><span class="note">client_secret 加密保存；用回环地址时，授权完跳到 127.0.0.1 打不开也没关系：把地址栏的完整地址粘回连接器里点「完成授权」</span><button class="btn sm primary">保存</button></div>
      </details>
    </form></section>`;
}
// v3.9.41: Adobe 创意工具 (official hosted MCP): proxy, scopes, when the tools are offered, and a guest try
function connPresetForm(c, rec) {
  const cat = (S.connCatalog || {})[c.id] || {}; rec = rec || {};
  const scopes = (rec.scopes && rec.scopes.length ? rec.scopes : cat.scopes || []).join(" ");
  return `<details class="more"><summary>${icon("chev")}代理和高级</summary>
    <span class="small">${esc(cat.help || "")}${rec.scope_note ? " · " + esc(rec.scope_note) : ""}</span>
    <input autocomplete="off" id="cpx_${c.id}" placeholder="代理（可选）：http://192.168.50.1:7890 或 socks5://…；留空用「高级」里的连接器代理" value="${esc(rec.proxy || "")}" />
    <input autocomplete="off" id="csc_${c.id}" placeholder="权限范围（scope）" value="${esc(scopes)}" />
    <label class="small"><input type="checkbox" id="cexp_${c.id}" ${rec.expose === "always" ? "checked" : ""} /> 每个任务都带上这些工具（默认只在修图、海报、视频这类任务里出现，省 token）</label>
    <div class="inl">${rec.id ? `<button type="button" class="btn sm" onclick="connPresetSave('${c.id}')">保存设置</button>` : ""}<button type="button" class="btn sm ghost" onclick="connOAuth('${c.id}', {guest: true})">试试免登录模式</button></div></details>`;
}
function connPresetOpts(id) {
  const o = {}; const px = $("cpx_" + id), sc = $("csc_" + id), ex = $("cexp_" + id);
  if (px) o.proxy = px.value.trim(); if (sc && sc.value.trim()) o.scopes = sc.value.trim(); if (ex) o.expose = ex.checked ? "always" : "auto";
  return o;
}
async function connPresetSave(id) {
  const st = $("cs_" + id);
  try { await api("PATCH", `/api/connections/${id}`, connPresetOpts(id)); toast("已保存"); loadSettings(); }
  catch (err) { st.textContent = "保存失败：" + err.message; st.style.color = "var(--bad)"; }
}
function connFilter(cat, q) {
  S.connCat = cat; q = (q == null ? (document.querySelector(".connfilter input") || {}).value || "" : q).trim().toLowerCase();
  document.querySelectorAll(".connfilter button").forEach((b) => b.classList.toggle("on", b.dataset.c === cat));
  document.querySelectorAll("#connList .conn").forEach((r) => {
    const ok = (cat === "全部" || (cat === "已连接" ? r.classList.contains("is-on") : r.dataset.cat === cat)) && (!q || r.dataset.name.includes(q));
    r.style.display = ok ? "" : "none";
  });
}
function connSpec(c) {   // token / mcp_url / API-key alternative of an OAuth connector -> a classic mcp_servers entry
  const secret = "conn_" + c.id; const k = c.alt || c;
  if (c.kind === "mcp_url") return { name: c.id, url: `{{secret:${secret}}}`, headers: {} };
  if (k.url.includes("{{secret:")) return { name: c.id, url: k.url, headers: {} };
  return { name: c.id, url: k.url, headers: { Authorization: `${k.header || "Bearer"} {{secret:${secret}}}` } };
}
async function connSave(id) {
  const c = CONNECTORS.find((x) => x.id === id); const v = ($("ck_" + id).value || "").trim(); const st = $("cs_" + id);
  if (!v) { toast(c.kind === "mcp_url" ? "先粘贴 MCP 地址" : "先填 " + (c.alt || c).keyName); return; }
  if (c.kind === "mcp_url" && !/^https:\/\//.test(v)) { toast("MCP 地址要以 https:// 开头"); return; }
  try {
    st.textContent = "连接测试中…";
    await api("PUT", `/api/secrets/conn_${id}`, { value: v });
    const sp = connSpec(c);
    const t = await api("POST", "/api/integrations/mcp/test", { url: sp.url, headers: sp.headers });
    if (!t.tools.length) throw new Error("没有返回任何工具，检查一下密钥或地址");
    const cur = ((await api("GET", "/api/integrations")).mcp_servers || []).filter((m) => m.name !== id);
    cur.push(sp); await api("PUT", "/api/integrations", { mcp_servers: cur });
    toast(`${c.name} 已连接 · ${t.tools.length} 个工具`); loadSettings();
  } catch (err) { st.textContent = "连接失败：" + err.message; st.style.color = "var(--bad)"; await api("DELETE", `/api/secrets/conn_${id}`).catch(() => {}); }
}
async function connSaveRest(id) {
  const c = CONNECTORS.find((x) => x.id === id); const st = $("cs_" + id);
  const body = { connector: id, token: ($("ck_" + id).value || "").trim() };
  if (c.key2Name) body.key = ($("ck2_" + id).value || "").trim();
  if (c.baseName) body.base_url = ($("cb_" + id).value || "").trim();
  if (!body.token) { toast("先填 " + c.keyName); return; }
  try { await api("POST", "/api/connections", body); const t = await api("POST", `/api/connections/${id}/test`); toast(`${c.name} 已连接 · ${(t.tools || []).length} 个工具`); loadSettings(); }
  catch (err) { st.textContent = "连接失败：" + err.message; st.style.color = "var(--bad)"; }
}
// OAuth: the authorize page opens in a new tab; the callback page closes itself and we poll the record
async function connOAuthResult(r, label, st) {
  if (r.status === "ok") { toast(`${label} 已连接`); loadSettings(); return; }
  if (r.status === "needs_client") {
    if (st) { st.textContent = r.message || "需要 OAuth 客户端"; st.style.color = "var(--bad)"; }
    const adv = document.querySelector("#connAdv details"); if (adv) { adv.open = true; adv.scrollIntoView({ behavior: "smooth", block: "start" }); }
    toast(`先在「高级」里填 ${r.provider || label} 的 OAuth 客户端（重定向 URI：${r.redirect_uri || ""}）`); return;
  }
  if (r.status !== "authorize") { if (st) { st.textContent = r.message || "连接失败"; st.style.color = "var(--bad)"; } return; }
  const w = window.open(r.authorize_url, "_blank");
  if (!w) location.href = r.authorize_url;
  if (st) {
    // v4.0.44: with the loopback callback the last page usually does not open (aiw is on another machine):
    // paste its address here instead of opening an SSH tunnel
    const loop = /^http:\/\/(127\.0\.0\.1|localhost)[:/]/.test(r.redirect_uri || "");
    if (loop) {
      st.innerHTML = `在新页面里登录并授权。最后跳到 <span class="mono">127.0.0.1</span> 打不开时，复制地址栏里的完整地址，粘到这里：
        <span class="inl"><input id="cp_${esc(r.id)}" autocomplete="off" placeholder="http://127.0.0.1:…/api/oauth/callback?state=…&code=…" />
        <button type="button" class="btn sm primary" onclick="connPasteCallback('${esc(r.id)}','${esc(label)}')">完成授权</button></span>`;
    } else st.textContent = "在新页面里登录并授权…（回调地址 " + (r.redirect_uri || "") + "）";
  }
  const t0 = Date.now();
  const poll = async () => {
    let lst = {}; try { lst = await api("GET", "/api/connections"); } catch (e) { return; }
    const rec = (lst.connections || []).find((x) => x.id === r.id);
    if (rec && rec.status === "ok" && rec.has_token) { toast(`${label} 已连接`); loadSettings(); return; }
    if (rec && rec.status === "error") { if (st) { st.textContent = rec.status_msg || "授权失败"; st.style.color = "var(--bad)"; } return; }
    if (Date.now() - t0 < 5 * 60 * 1000) setTimeout(poll, 2000);
  };
  setTimeout(poll, 2000);
}
async function connPasteCallback(cid, label) {
  const i = $("cp_" + cid); const url = ((i && i.value) || "").trim();
  if (!url) { toast("先粘贴授权后那个页面的地址"); return; }
  try {
    const r = await api("POST", "/api/oauth/callback-paste", { url });
    if (r.retry_url) { window.open(r.retry_url, "_blank"); toast("权限范围有变，请在新页面里再授权一次"); return; }
    toast(`${r.name || label} 已连接`); loadSettings();
  } catch (err) { toast("授权失败：" + err.message); }
}
async function connOAuth(id, extra) {
  const c = CONNECTORS.find((x) => x.id === id); const st = $("cs_" + id); st.style.color = "";
  const body = { connector: id, ...(c.preset ? connPresetOpts(id) : {}), ...(extra || {}) }; const send = $("csend_gmail"); if (id === "gmail" && send && send.checked) body.send_mail = true;
  try { await connOAuthResult(await api("POST", "/api/connections", body), c.name, st); } catch (err) { st.textContent = "连接失败：" + err.message; st.style.color = "var(--bad)"; }
}
async function connReauth(cid) { try { await connOAuthResult(await api("GET", `/api/connections/${cid}/start`), cid, $("mcpAddNote")); } catch (err) { toast(err.message); } }
async function connDelete(cid) { if (!confirm("删除这个连接？会同时撤销授权。")) return; await api("DELETE", `/api/connections/${cid}`).catch((e) => toast(e.message)); loadSettings(); }
async function connAddMcp(e) {
  e.preventDefault(); const f = e.target.elements; const note = $("mcpAddNote");
  const body = { type: "mcp", url: f.url.value.trim(), name: f.name.value.trim(), bearer: f.bearer.value.trim(), client_id: f.client_id.value.trim(), client_secret: f.client_secret.value };
  try { note.textContent = "探测中…"; await connOAuthResult(await api("POST", "/api/connections", body), body.name || body.url, note); } catch (err) { note.textContent = "失败：" + err.message; }
}
async function connImportOpenAPI(e) {
  e.preventDefault(); const f = e.target.elements; const note = $("oaNote");
  const body = { url: f.url.value.trim() || null, spec: f.spec.value.trim() || null, prefix: f.prefix.value.trim(), api_key: f.api_key.value.trim() || null };
  if (!body.url && !body.spec) { toast("填文档地址或粘贴内容"); return; }
  try { const r = await api("POST", "/api/integrations/openapi", body); toast(`已导入 ${r.imported} 个工具`); loadSettings(); } catch (err) { note.textContent = "导入失败：" + err.message; }
}
async function connSaveAdv(e) {
  e.preventDefault(); const f = e.target.elements; const providers = {};
  Object.keys((S.oauthCfg || {}).providers || {}).forEach((pid) => {
    const id = (f["cid_" + pid].value || "").trim(), sec = f["csec_" + pid].value || "";
    const old = S.oauthCfg.providers[pid];
    if (id !== (old.client_id || "") || sec) providers[pid] = { client_id: id, client_secret: sec };
  });
  try { S.oauthCfg = await api("PUT", "/api/oauth/settings", { public_url: f.public_url.value.trim(), proxy: f.conn_proxy.value.trim(), providers }); toast("已保存 · 重定向 URI " + S.oauthCfg.redirect_uri); loadSettings(); }
  catch (err) { toast("保存失败：" + err.message); }
}
async function connTest(id) {
  const c = CONNECTORS.find((x) => x.id === id); const st = $("cs_" + id); st.textContent = "测试中…"; st.style.color = "";
  const s = connState(c, (await api("GET", "/api/integrations")).mcp_servers || []);
  try {
    if (s.via === "mcp") { const sp = connSpec(c); const t = await api("POST", "/api/integrations/mcp/test", { url: sp.url, headers: sp.headers }); st.textContent = `可用 · ${t.tools.length} 个工具：${t.tools.slice(0, 6).join("、")}${t.tools.length > 6 ? "…" : ""}`; return; }
    const t = await api("POST", `/api/connections/${s.rec.id}/test`);
    if (!t.ok) throw new Error(t.message || t.status);
    st.textContent = `可用 · ${t.tools.length} 个工具：${t.tools.slice(0, 6).join("、")}${t.tools.length > 6 ? "…" : ""}`;
  } catch (err) { st.textContent = "不可用：" + err.message; st.style.color = "var(--bad)"; }
}
async function connRemove(id) {
  const c = CONNECTORS.find((x) => x.id === id); if (!confirm(`断开 ${c.name}？会同时撤销授权。`)) return;
  const integ = (await api("GET", "/api/integrations")).mcp_servers || [];
  if (integ.some((m) => m.name === id)) {
    await api("PUT", "/api/integrations", { mcp_servers: integ.filter((m) => m.name !== id) }); await api("DELETE", `/api/secrets/conn_${id}`).catch(() => {});
  }
  const r = connRec(c);
  if (r) await api("DELETE", `/api/connections/${r.id}${c.kind === "native" ? "?service=" + id : ""}`).catch(() => {});
  toast(`已断开 ${c.name}`); loadSettings();
}
/* ======================================================= 连接器 › 115 网盘（v4.0.94，扫码登录） */
const fmtBytes = (n) => { n = Number(n) || 0; const u = ["B", "KB", "MB", "GB", "TB", "PB"]; let i = 0; while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; } return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${u[i]}`; };
function pan115Line(r) {
  const a = r.account || {};
  return [a.user_name || "115 账号", a.is_vip ? "VIP" : "", r.space_total ? `剩余 ${fmtBytes(r.space_remain)} / ${fmtBytes(r.space_total)}` : "",
    r.login_app_label ? `登录为「${r.login_app_label}」` : ""].filter(Boolean).join(" · ");
}
function pan115Form(rec) {
  const w = S.wxb || {}; const apps = w.login_apps || [{ id: "alipaymini", label: "115生活 · 支付宝小程序端" }];
  const cur = (rec && rec.login_app) || w.default_login_app || "alipaymini";
  return `<div class="inl"><select id="p115app">${apps.map((a) => `<option value="${esc(a.id)}" ${a.id === cur ? "selected" : ""}>${esc(a.label)}</option>`).join("")}</select>
      <button type="button" class="btn sm primary" onclick="pan115Login()">扫码登录</button></div>
    <span class="small">115 同一类设备只能有一个在线：aiw 用上面这个端登录，不会把你的 115 App（iOS/安卓）和网页挤下线。用 115 App「扫一扫」扫码后在 App 里确认。</span>
    <div id="p115qr" class="small"></div>`;
}
async function pan115Login() {
  const box = $("p115qr"); if (!box) return;
  clearTimeout(pan115Login._t); pan115Login._gen = (pan115Login._gen || 0) + 1; const gen = pan115Login._gen;
  box.textContent = "正在向 115 要二维码…";
  let r; try { r = await api("POST", "/api/wxbackup/115/login", { app: ($("p115app") || {}).value || "" }); } catch (e) { box.textContent = "失败：" + e.message; return; }
  box.innerHTML = `<img src="${esc(r.qrcode_png)}" alt="115 登录二维码" style="width:180px;height:180px;image-rendering:pixelated;display:block;margin:8px 0" /><span id="p115st">用 115 App 扫一扫，然后在 App 里确认登录（登录为「${esc(r.app_label)}」）</span>`;
  const poll = async () => {
    if (gen !== pan115Login._gen || !$("p115st")) return;
    let st; try { st = await api("GET", `/api/wxbackup/115/login/${encodeURIComponent(r.uid)}`); } catch (e) { st = { status: "waiting" }; }
    if (gen !== pan115Login._gen || !$("p115st")) return;
    if (st.message) $("p115st").textContent = st.message;
    if (st.status === "ok") { toast("115 网盘已连接"); loadSettings(); return; }
    if (["expired", "canceled", "error"].includes(st.status)) { $("p115st").innerHTML = esc(st.message || "二维码失效") + ` <button type="button" class="link" onclick="pan115Login()">重新获取</button>`; return; }
    pan115Login._t = setTimeout(poll, 800);
  };
  poll();
}
async function pan115Refresh() {
  try { await api("GET", "/api/wxbackup/115/account?refresh=1"); toast("已刷新"); } catch (e) { toast(e.message); }
  loadSettings();
}
async function pan115Disconnect() {
  if (!confirm("断开 115 网盘？会删除服务器上保存的 115 登录信息，微信备份随之暂停；115 上已传的文件不受影响。")) return;
  await api("DELETE", "/api/wxbackup/115").catch((e) => toast(e.message)); toast("已断开 115 网盘"); loadSettings();
}
/* ======================================================= settings › 微信备份（只读；在 iPhone 设置 › 进阶 › 微信备份 里操作） */
function wxbSection() {
  const w = S.wxb || {}; const c = w.connector; const d = w.device || null; const f = w.files || {};
  const st = { running: ["live", "正在备份"], waiting: ["", "等待时机"], error: ["bad", "出错了"], done: ["ok", "已完成"], idle: ["", "空闲"] };
  const s = d ? (st[d.state] || ["", d.state || "未知"]) : ["", "手机还没上报"];
  const p = (d && d.progress) || {};
  const pct = p.total_bytes ? Math.min(100, Math.round(100 * p.done_bytes / p.total_bytes)) : 0;
  const when = (t) => t ? new Date(t * 1000).toLocaleString() : "还没有";
  const cond = (d && d.conditions) || {};
  return `<section class="grp" id="g-wxb">
    <div class="grp-h"><h2>${secNo("g-wxb")}微信备份</h2><span class="chip ${s[0]}">${esc(s[1])}</span>${c ? (c.status === "ok" ? '<span class="chip ok">115 已连接</span>' : '<span class="chip bad">115 需要重新扫码</span>') : '<span class="chip">115 未连接</span>'}</div>
    <div class="grp-d">iPhone 上把微信聊天记录（全部账号的数据库）和图片、语音、视频、文件加密后，在「充电 + Wi‑Fi」时直传 115 网盘，支持断点续传。这里只读；开关、目录、恢复密钥在 iPhone「设置 › 进阶 › 微信备份」。服务器不保存任何微信数据，只保存 115 登录信息和已传文件的清单。</div>
    <div class="rows">
      ${row("115 网盘", "在上面「连接器 › 115 网盘」扫码", esc(c ? pan115Line(c) : "未连接"))}
      ${d ? row("状态", d.next_reason ? esc(d.next_reason) : "", `${esc(s[1])}${d.phase ? " · " + esc(d.phase) : ""}${d.enabled === false ? "（未开启）" : ""}${d.paused ? "（已暂停）" : ""}`) : ""}
      ${d && d.state === "running" ? row("进度", `${p.done_files || 0}/${p.total_files || 0} 个文件`, `<div class="mrow"><progress max="100" value="${pct}" style="width:180px"></progress> ${fmtBytes(p.done_bytes)} / ${fmtBytes(p.total_bytes)}${d.speed_bps ? ` · ${fmtBytes(d.speed_bps)}/s` : ""}</div>`) : ""}
      ${d ? row("条件", "只在充电 + Wi‑Fi 时自动跑", `${cond.charging ? "充电中" : "未充电"} · ${cond.wifi ? "Wi‑Fi" : "无 Wi‑Fi"}${d.lock_only ? ` · ${cond.locked ? "已锁屏" : "未锁屏"}（仅锁屏时）` : ""}`) : ""}
      ${row("上次成功", "", esc(when(d && d.last_success)))}
      ${d && d.last_error ? row("失败原因", "", `<span style="color:var(--bad)">${esc(d.last_error)}</span>`) : ""}
      ${row("已备份", d && d.folder ? `115 目录「${esc(d.folder)}」` : "", `${f.count || 0} 个加密文件 · ${fmtBytes(f.bytes)}${f.last ? ` · 最近 ${esc(when(f.last))}` : ""}`)}
      ${d && d.kcv ? row("密钥指纹", "恢复时用 tools/wxbackup/restore.py + 恢复密钥", `<span class="mono">${esc(String(d.kcv).slice(0, 8))}</span>`) : ""}
      ${d ? row("手机", "", `${esc(d.device || "")}${d.received_at ? ` · ${esc(when(d.received_at))} 上报` : ""}`) : ""}
    </div></section>`;
}
// recommended MCP presets that are now connectors don't show twice
for (let i = MCP_PRESETS.length - 1; i >= 0; i--) if (CONNECTORS.some((c) => c.id === MCP_PRESETS[i].name)) MCP_PRESETS.splice(i, 1);

/* ======================================================= settings › 在线更新 */
const short = (v) => (v || "").slice(0, 7) || "—";
const UPD_STEPS = [["connect", "连接服务器"], ["pull", "拉取新镜像"], ["recreate", "重建容器"], ["start", "等待启动"], ["verify", "校验版本"]];
function updVerdict(cur, gh) {
  const img = (gh && gh.image || {}).sha, head = (gh && gh.head || {}).sha;
  if (!img) return gh && gh.error ? '<span class="chip">GitHub 连不上</span>' : '<span class="chip">未知</span>';
  if (cur && cur === img) return head && head !== img ? '<span class="chip live">已是最新镜像 · 新提交构建中</span>' : '<span class="chip ok">与 GitHub 一致</span>';
  return '<span class="chip live">有新版本</span>';
}
function updSection(u) {
  u = u || { config: {}, github: {} };
  const c = u.config || {}, gh = u.github || {};
  const img = gh.image || {}, head = gh.head || {};
  return `<form class="grp" id="g-upd" onsubmit="updSave(event)">
    <div class="grp-h"><h2>${secNo("g-upd")}在线更新</h2><span id="updVerdict">${updVerdict(u.current, gh)}</span>
      <div class="act"><button type="button" class="btn sm ghost" onclick="updRefresh()">${icon("refresh")}检查</button><button type="button" class="btn sm primary" id="updGo" onclick="updStart()">在线更新</button></div></div>
    <div class="grp-d">通过 SSH 登录 Docker 主机，在安装目录执行 <span class="mono">docker compose pull && docker compose up -d --force-recreate</span>，再用 <span class="mono">docker exec ${esc(c.container || "aiw-api")} printenv AIW_VERSION</span> 核对版本。更新时页面会断开约半分钟，进度会自动接上。</div>
    <div class="rows">
      <div class="upd-ver">
        <div><small>当前运行</small><b id="updCur">${esc(short(u.current))}</b><span>${u.current === "dev" ? "本地构建，没有版本号" : "AIW_VERSION"}</span></div>
        <div><small>GitHub 最新镜像</small><b id="updGh">${esc(short(img.sha))}</b><span>${head.message ? esc(head.message) : gh.error ? "读取失败：" + esc(gh.error) : ""}${gh.building ? " · 新镜像构建中" : ""}</span></div>
      </div>
      <div class="upd-steps" id="updSteps">${UPD_STEPS.map(([k, t]) => `<div class="s" data-k="${k}"><i></i>${t}</div>`).join("")}</div>
      <div class="upd-res" id="updRes"></div>
      <pre class="upd-log" id="updLog"></pre>
    </div>
    <div class="rows">
      ${row("服务器地址", "Docker 主机的 IP 或域名", `<div class="inl"><input name="host" value="${esc(c.host || "")}" placeholder="192.168.50.102" /><input name="port" value="${esc(c.port || 22)}" style="flex:0 0 80px;min-width:0" aria-label="端口" /></div>`)}
      ${row("用户名", "", `<input name="user" value="${esc(c.user || "root")}" autocomplete="off" />`)}
      ${row("密码", "加密保存在服务器", `<input name="password" type="password" autocomplete="new-password" placeholder="${u.has_password ? "已保存，留空不修改" : "SSH 密码"}" />`, u.has_password ? '<span class="chip ok">已保存</span>' : '<span class="chip">未设置</span>')}
      ${row("安装目录", "docker-compose.yml 所在的文件夹", `<input name="dir" value="${esc(c.dir || "~/docker/aiw")}" />`)}
      ${row("容器名", "", `<input name="container" value="${esc(c.container || "aiw-api")}" />`)}
      ${row("用 sudo", "用户不在 docker 组时打开", "", `<input type="checkbox" name="sudo" ${c.sudo ? "checked" : ""} aria-label="sudo" />`, "sw")}
      <div class="savebar"><span class="note" id="updNote"></span><button type="button" class="btn sm" onclick="updTest()">测试连接</button><button class="btn sm primary">保存</button></div>
    </div></form>`;
}
function depForm() { const e = $("sDeploy").elements; return { host: e.host.value, port: e.port.value, user: e.user.value, dir: e.dir.value, sudo: e.sudo.checked, password: e.password.value }; }
async function depSave(e) { if (e) e.preventDefault(); const r = await api("PUT", "/api/deploy/config", depForm()); $("sDeploy").elements.password.value = ""; toast("已保存"); return r; }
async function depTest() {
  $("depNote").textContent = "连接中…";
  try { await depSave(); const r = await api("POST", "/api/deploy/test"); $("depNote").textContent = `连接成功 · ${r.dir} · ${r.system} · ${r.docker}`; }
  catch (err) { $("depNote").textContent = err.message; }
}
function updForm() { const e = $("g-upd").elements; return { host: e.host.value, port: e.port.value, user: e.user.value, dir: e.dir.value, container: e.container.value, sudo: e.sudo.checked, password: e.password.value }; }
async function updSave(e) { if (e) e.preventDefault(); const r = await api("PUT", "/api/update/config", updForm()); $("g-upd").elements.password.value = ""; toast("已保存"); return r; }
async function updTest() {
  $("updNote").textContent = "连接中…";
  try { await updSave(); const r = await api("POST", "/api/update/test"); $("updNote").textContent = `连接成功 · ${r.dir} · ${r.compose.length ? r.compose.join(" ") : "没找到 compose 文件"} · 运行中 ${short(r.version)}`; }
  catch (err) { $("updNote").textContent = err.message; }
}
async function updRefresh() { const u = await api("GET", "/api/update"); $("updVerdict").innerHTML = updVerdict(u.current, u.github); $("updCur").textContent = short(u.current); $("updGh").textContent = short((u.github.image || {}).sha); return u; }
function updPaint(step, err) {
  const ks = UPD_STEPS.map((x) => x[0]); const at = ks.indexOf(step);
  document.querySelectorAll("#updSteps .s").forEach((el, i) => {
    el.className = "s" + (at < 0 ? "" : i < at ? " done" : i === at ? (err ? " err" : " cur") : "");
    el.querySelector("i").innerHTML = i < at ? icon("check") : i === at && err ? icon("x") : "";
  });
}
function updAllDone() { document.querySelectorAll("#updSteps .s").forEach((el) => { el.className = "s done"; el.querySelector("i").innerHTML = icon("check"); }); }
async function updStart() {
  if (!confirm("开始在线更新？AIW 会重启，大约半分钟连不上。")) return;
  $("updRes").className = "upd-res"; $("updRes").textContent = ""; $("updLog").textContent = "";
  updPaint("connect"); $("updGo").disabled = true;
  try { await updSave(); const j = await api("POST", "/api/update/start"); localStorage.setItem("aiw_upd", JSON.stringify({ t: j.started_at, target: j.target })); updPoll(); }
  catch (err) { updPaint("connect", true); updResult("bad", err.message); $("updGo").disabled = false; }
}
function updResult(kind, html) { const r = $("updRes"); if (!r) return; r.className = "upd-res " + kind; r.innerHTML = html; }
function updResume() { const j = JSON.parse(localStorage.getItem("aiw_upd") || "null"); if (j && Date.now() / 1000 - j.t < 900) { $("updGo").disabled = true; updPoll(); } }
let _updTimer = null, _updMiss = 0;
async function updPoll() {
  clearTimeout(_updTimer); if (!$("g-upd")) return;
  let st;
  try { st = await api("GET", "/api/update/status"); _updMiss = 0; }
  catch (err) {
    _updMiss++;
    updResult("warn", _updMiss > 2 ? "AIW 正在重启，等它回来…" : "读取进度中…");
    if (_updMiss > 90) { updResult("bad", "等了太久还没恢复：" + esc(err.message)); $("updGo").disabled = false; localStorage.removeItem("aiw_upd"); return; }
    _updTimer = setTimeout(updPoll, 2000); return;
  }
  $("updLog").textContent = st.log || ""; $("updLog").scrollTop = 1e9;
  if (!st.done) { updPaint(st.step || "connect"); updResult("", ""); _updTimer = setTimeout(updPoll, 2000); return; }
  localStorage.removeItem("aiw_upd"); $("updGo").disabled = false;
  if (st.rc !== 0) { updPaint(st.step || "pull", true); updResult("bad", `更新失败（退出码 ${st.rc}），看下面的日志。`); return; }
  updAllDone();
  const u = await updRefresh().catch(() => null);
  const img = u && u.github && u.github.image ? u.github.image.sha : "";
  const got = st.version || "";
  if (got && img && got === img) updResult("ok", `${icon("check")}已更新到 <b class="mono">${esc(short(got))}</b>，与 GitHub 最新镜像一致。<button type="button" class="btn sm" style="margin-left:auto" onclick="location.reload()">刷新页面</button>`);
  else if (got && img) updResult("warn", `已更新到 <b class="mono">${esc(short(got))}</b>，GitHub 最新镜像是 <b class="mono">${esc(short(img))}</b>${u.github.building ? "（新镜像还在构建，几分钟后再更新一次）" : ""}。`);
  else updResult("warn", `更新完成，容器版本 ${esc(short(got))}。没读到 GitHub 版本，无法对比。`);
}

/* ======================================================= AtomCode mouse effects (see ui.css) */
(function mouseFx() {
  if (matchMedia("(hover: none), (pointer: coarse), (prefers-reduced-motion: reduce)").matches) return;
  const au = document.createElement("div"); au.className = "aurora"; au.setAttribute("aria-hidden", "true"); document.body.appendChild(au);
  const SPOT = ".rows, .curcard, .bubble.result, .plusmenu, .upd-ver > div";
  let x = -400, y = -400, raf = 0, lit = null;
  const paint = () => {
    raf = 0;
    au.style.setProperty("--mx", x + "px"); au.style.setProperty("--my", y + "px");
    const el = document.elementFromPoint(x, y); const card = el && el.closest ? el.closest(SPOT) : null;
    if (lit && lit !== card) lit.classList.remove("lit");
    if (card) {
      card.classList.add("spot", "lit"); lit = card;
      const r = card.getBoundingClientRect(); card.style.setProperty("--sx", x - r.left + "px"); card.style.setProperty("--sy", y - r.top + "px");
    } else lit = null;
  };
  addEventListener("pointermove", (e) => { if (e.pointerType !== "mouse") return; x = e.clientX; y = e.clientY; au.classList.add("on"); if (!raf) raf = requestAnimationFrame(paint); }, { passive: true });
  document.addEventListener("pointerleave", () => { au.classList.remove("on"); if (lit) lit.classList.remove("lit"); lit = null; });
  addEventListener("blur", () => au.classList.remove("on"));
})();

/* ---------- mobile: viewfinder (direction A) — the live computer on top of the chat while a task runs */
const NARROW = window.matchMedia("(max-width:760px)");
function mobileViewfinder() {
  const chat = $("v-chat"); if (!chat) return;
  let vf = $("mvf");
  const live = liveTask();
  // the task view on a phone: the computer on top, the steps below (always, not only while the task runs)
  const want = NARROW.matches && S.view === "chat" && !!(live || (S.thread && S.thread.id));
  const frame = document.querySelector("#deskPane .deskframe, #mvf .deskframe");
  if (!want) {
    if (vf) { if (frame && frame.parentNode !== $("deskPane")) { $("deskPane").appendChild(frame); deskLoaded.small = null; if (S.view === "chat") loadDesktop(); } vf.remove(); }
    return;
  }
  if (!vf) {
    chat.insertAdjacentHTML("afterbegin", `<div id="mvf"><div class="mvf-screen"></div>
      <div class="mvf-bar" onclick="if(event.target.closest('button'))return;mvfFold()"><span class="mvf-dot"></span><div class="mvf-now"><small></small><span></span></div>
      <button class="mvf-take" onclick="mvfTake()">${icon("hand")}<span class="tk">接管</span></button>
      <button class="mvf-eye" onclick="mvfFold()" aria-label="显示电脑画面">${icon("monitor")}<span class="lb">画面</span></button></div></div>`);
    vf = $("mvf");
    if (frame) vf.querySelector(".mvf-screen").appendChild(frame);
    deskLoaded.small = null; loadDesktop();
  }
  // folded (just the slim status bar) unless the user opened the screen, or is driving it
  const fold = localStorage.getItem("aiw_mvf_fold") === "1" && !S.take;
  vf.classList.toggle("fold", fold);
  vf.classList.toggle("taking", !!S.take);
  vf.querySelector(".tk").textContent = S.take ? "交还" : "接管";
  vf.querySelector(".mvf-eye .lb").textContent = fold ? "画面" : "收起";
  vf.querySelector(".mvf-eye").setAttribute("aria-label", fold ? "显示电脑画面" : "隐藏电脑画面");
  const c = document.querySelector("#msgs .curcard .st.cur .tx");
  const lastS = document.querySelector("#msgs .work:last-of-type .steplist .s:last-child") || [...document.querySelectorAll("#msgs .steplist .s")].pop();
  const st = live ? (S.evs[live.id] || []).find((e) => e.type === "task.started") : null;
  vf.querySelector(".mvf-now small").textContent = (lastS ? lastS.querySelector("b").textContent + " · " : "") + (st ? mmss(Date.now() / 1000 - st.ts) : "");
  vf.querySelector(".mvf-now span").textContent = c ? c.textContent : live ? (document.querySelector("#msgs .work .head .grow") || { textContent: "工作中…" }).textContent : "电脑画面 · 任务没在运行";
}
// taking over needs the screen: open it first
function mvfTake() { if (!S.take) localStorage.setItem("aiw_mvf_fold", "0"); toggleTakeover(); setTimeout(() => { mobileViewfinder(); if (typeof deskTouch === "function") deskTouch(); }, 50); }
function mvfFold() { localStorage.setItem("aiw_mvf_fold", localStorage.getItem("aiw_mvf_fold") === "1" ? "0" : "1"); mobileViewfinder(); }
const _patchChatVF = patchChat;
patchChat = function () { _patchChatVF(); mobileViewfinder(); };
NARROW.addEventListener("change", mobileViewfinder);
const _goVF = go;
go = function (v) { const r = _goVF.apply(this, arguments); setTimeout(mobileViewfinder, 0); return r; };
setInterval(() => { if ($("mvf")) mobileViewfinder(); }, 1000);

/* ---------- composer: round amber start / stop button (direction A), pause beside the hint */
const _setBusyA = setComposerBusy;
setComposerBusy = function (t) {
  _setBusyA(t);
  const h = $("composerHint");
  if (t && LIVE.includes(t.status) && t.session_id) {
    const paused = t.status === "paused" || t.status === "takeover";
    h.innerHTML = `<span>${paused ? "已暂停 · 新消息会排队" : "工作中 · 新消息会排队"}</span><button class="btn xs" onclick="ctl('${t.session_id}','${paused ? "resume" : "pause"}')">${paused ? "继续" : "暂停"}</button>`;
  }
  mobileViewfinder();
};

/* ---------- BrowserOS (per computer) */
function bosSection(bos) {
  const ms = (bos && bos.machines) || [];
  const on = ms.filter((m) => m.enabled).length;
  const st = (m) => { const s = m.seen || {};
    if (!s.at) return '<span class="chip">未检测</span>';
    if (!s.installed) return '<span class="chip">未安装</span>';
    if (s.agent_old) return '<span class="chip warn">已安装 · vm-agent 需更新</span>';
    return s.running ? `<span class="chip ok">运行中${s.version ? " · " + esc(s.version) : ""}</span>` : `<span class="chip">已安装 · 未运行</span>`; };
  const note = (m) => { const s = m.seen || {};
    if (s.agent_old) return "BrowserOS 已装好，但这台电脑的 vm-agent 太旧，用不了它。在这台电脑的终端里跑下面这行更新：";
    return m.enabled ? "任务里优先用 BrowserOS 按元素操作网页" : s.installed ? "已关闭，任务只用截图点击" : ""; };
  const rows = ms.map((m) => { const s = m.seen || {}; const id = esc(m.id);
    return `<div class="rw"><div class="k"><div class="mach"><span class="ic">${icon("monitor")}</span><div><b>${esc(m.name)}</b><span class="mono">${m.cloud ? "云电脑" : "本地"}</span></div></div></div>
      <div class="v">${st(m)}<span class="small" id="bosT_${id}">${esc(note(m))}</span><div id="bosC_${id}">${m.command ? bosCmd(m.command) : ""}</div></div>
      <div class="t">${s.installed && !s.agent_old ? `<input type="checkbox" ${m.enabled ? "checked" : ""} onchange="bosToggle('${id}',this.checked)" aria-label="在这台电脑上使用 BrowserOS" />`
        : `<button type="button" class="btn sm" onclick="bosInstall('${id}')">${s.installed ? "重装" : "安装"}</button>`}</div></div>`; }).join("");
  return `<div class="rows" id="sBos">
      <div class="rw head"><div class="k">BrowserOS · 按网页元素操作，省 token、少点错</div><div>${on ? `<span class="chip ok">${on} 台已开启</span>` : '<span class="chip">未开启</span>'}</div></div>
      ${rows || '<div class="rw"><div class="k small">还没有电脑</div></div>'}
      <div class="savebar"><span class="note" id="bosNote">装好后默认开启；网站登录要在 BrowserOS 里登一次（接管桌面）。只支持 x86 电脑。</span><button type="button" class="btn sm" onclick="bosRefresh()">重新检测</button></div>
    </div>`;
}
/* the one-line command for the computer's own terminal (接管桌面 › 终端, or ssh); no password goes through Aiw */
function bosCmd(cmd) {
  return `<div class="bos-cmd"><code>${esc(cmd)}</code><button type="button" class="btn sm" onclick="bosCopy(this)" data-cmd="${esc(cmd)}">复制</button></div>
    <span class="small">打开「接管桌面」里的终端粘贴运行，输一次这台电脑的密码；跑完回来点「重新检测」。</span>`;
}
function bosCopy(btn) {
  const text = btn.getAttribute("data-cmd") || "";
  const done = () => toast("已复制命令");
  if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(done, () => {}); return; }
  const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  try { document.execCommand("copy"); done(); } catch (e) { toast("复制失败，请手动选中命令"); }
  ta.remove();
}
/* what a failed install says: the script's own error line (+ a couple of lines before it), never curl's progress meter */
function bosInstallMsg(r) {
  if (r.need_sudo) return "需要这台电脑的 sudo 密码。Aiw 不经手密码：在这台电脑的终端里跑下面这行即可：";
  if (r.ok && r.agent_old) return "BrowserOS 已装好，但这台电脑的 vm-agent 太旧，用不了它。在这台电脑的终端里跑下面这行更新：";
  const d = (r.detail || []).filter(Boolean).slice(-2);
  return "安装没有完成：" + (r.error || "未知原因") + (d.length ? " · " + d.join(" · ") : "");
}
async function bosRefresh() { $("bosNote").textContent = "检测中…"; try { await api("GET", "/api/browseros?refresh_now=true"); loadSettings(); } catch (err) { $("bosNote").textContent = err.message; } }
async function bosToggle(id, on) {
  try { await api("PUT", `/api/browseros/${encodeURIComponent(id)}`, { enabled: on }); toast(on ? "已开启 BrowserOS" : "已关闭 BrowserOS，任务改用截图点击");
    const el = $("bosT_" + id); if (el) el.textContent = on ? "任务里优先用 BrowserOS 按元素操作网页" : "已关闭，任务只用截图点击"; }
  catch (err) { toast(err.message); }
}
async function bosInstall(id) {
  if (!confirm("在这台电脑上安装 BrowserOS？要下载约 200 MB，几分钟。已经装好的话只检查并启动它。")) return;
  const el = $("bosT_" + id), box = $("bosC_" + id);
  if (el) el.textContent = "安装中，几分钟…"; if (box) box.innerHTML = "";
  try { const r = await api("POST", `/api/browseros/${encodeURIComponent(id)}/install`);
    if (r.ok && !r.agent_old) { toast("BrowserOS 已装好并开启"); loadSettings(); return; }
    if (el) el.textContent = bosInstallMsg(r);
    if (box && r.command) box.innerHTML = bosCmd(r.command); }
  catch (err) { if (el) el.textContent = err.message; }
}

/* ---------- 运维主机 */
async function rhAdd(e) {
  e.preventDefault(); const f = e.target.elements;
  const body = { name: f.name.value, host: f.host.value, port: f.port.value, user: f.user.value, password: f.password.value, mode: f.mode.value };
  $("rhNote").textContent = "保存中…";
  try { const h = await api("POST", "/api/remote-hosts", body); $("rhNote").textContent = "已授权，连接测试中…";
    try { const r = await api("POST", `/api/remote-hosts/${h.id}/test`); toast("连接成功：" + (r.output || "").split("\n")[0]); } catch (err) { toast(err.message); }
    loadSettings(); }
  catch (err) { $("rhNote").textContent = err.message; }
}
async function rhTest(id) {
  const el = $("rhT_" + id); if (el) el.textContent = "连接中…";
  try { const r = await api("POST", `/api/remote-hosts/${id}/test`); if (el) el.textContent = "连接成功 · " + (r.output || "").split("\n").slice(0, 3).join(" · "); }
  catch (err) { if (el) el.textContent = err.message; }
}
async function rhMode(id, mode) { try { await api("PUT", `/api/remote-hosts/${id}`, { mode }); toast(mode === "auto" ? "只读命令不再询问" : "每条命令都会请你确认"); } catch (err) { toast(err.message); } }
async function rhDel(id) { if (!confirm("移除这台主机的授权？保存的密码会一起删除。")) return; await api("DELETE", `/api/remote-hosts/${id}`); toast("已移除"); loadSettings(); }


/* ---- 云电脑：地址不写死；MCP 云电脑（任意 Streamable HTTP MCP 桌面，例如 https://mcp.box.simular.ai/mcp） */
const CLOUD_KIND = {
  instabox: { base: "https://api.instabox.sh", key: "ibk_…", name: "instabox", note: "InstaBox：自动装好 LibreCAD、中文字体和 vm-agent" },
  mcp: { base: "https://mcp.box.simular.ai/mcp", key: "Bearer 密钥，例如 cb_…（不需要可留空）", name: "box", note: "MCP 云电脑：不装 vm-agent，它的工具（shell、浏览器、桌面）会出现在每个任务里" },
};
function cloudKind(f) {
  const k = CLOUD_KIND[f.provider.value] || CLOUD_KIND.instabox;
  f.api_base.placeholder = k.base; f.api_key.placeholder = k.key;
  if (!f.name.value || Object.values(CLOUD_KIND).some((x) => x.name === f.name.value)) f.name.value = k.name;
  f.remote_id.style.display = f.provider.value === "mcp" ? "none" : "";
  const lb = $("cloudLookupBtn"); if (lb) lb.style.display = f.provider.value === "mcp" ? "none" : "";
  $("cloudNote").textContent = k.note;
}
cloudLookup = async function () {
  const f = $("sCloud"); const key = f.api_key.value.trim();
  if (!key) return toast("先填 API Key");
  $("cloudNote").textContent = "读取中…";
  try {
    const r = await api("POST", "/api/cloud/instabox/machines", { api_key: key, api_base: f.api_base.value.trim() });
    f.remote_id.innerHTML = `<option value="">新建一台</option>` + r.machines.map((m) => `<option value="${esc(m.id)}" ${m.in_use ? "disabled" : ""}>${esc(m.name)} · ${esc(m.state)} · ${m.spec ? m.spec.vcpus + "核 " + Math.round(m.spec.memMiB / 1024) + "G" : ""}${m.in_use ? "（已添加）" : ""}</option>`).join("");
    const free = r.machines.find((m) => !m.in_use); if (free) f.remote_id.value = free.id;
    $("cloudNote").textContent = `账号 ${r.account}：${r.machines.length} 台机器。选好机器后点「添加」才会保存`;
  } catch (e) { $("cloudNote").textContent = "读取失败：" + e.message; }
};
cloudAdd = async function (e) {
  e.preventDefault(); const f = e.target; const btn = f.querySelector("button.primary");
  const mcp = f.provider.value === "mcp";
  if (!mcp && !f.api_key.value.trim()) { $("cloudNote").textContent = "先填 API Key"; return; }
  if (mcp && !f.api_base.value.trim()) { $("cloudNote").textContent = "先填 MCP 地址"; return; }
  btn.disabled = true; $("cloudNote").textContent = mcp ? "连接中…" : "添加中…";
  try {
    const r = await api("POST", "/api/cloud", { provider: f.provider.value, name: f.name.value.trim(), api_key: f.api_key.value.trim(),
      api_base: f.api_base.value.trim(), remote_id: mcp ? "" : f.remote_id.value });
    f.api_key.value = "";
    if (mcp) { $("cloudNote").textContent = `已连接「${r.title}」：${r.tools} 个工具，任务里可直接用`; toast("已添加"); mcpCloudRefresh(); }
    else { $("cloudNote").textContent = `已保存为「${r.name}」，正在安装（约 3-6 分钟），完成后点该行的「使用」`; toast("已添加，正在安装"); cloudRefresh(); loadMachines(); }
  } catch (err) { $("cloudNote").textContent = "添加失败：" + err.message; toast("添加失败：" + err.message); }
  finally { btn.disabled = false; }
};
async function mcpCloudRefresh() {
  const box = $("mcpCloudList"); if (!box) return;
  const list = await api("GET", "/api/cloud/mcp").catch(() => []);
  box.innerHTML = list.map((m) => `<div class="rw"><div class="k">${esc(m.title)}<div class="note">MCP 云电脑</div></div>
    <div class="inl" style="align-items:center"><span class="mono" style="flex:1;min-width:0;overflow-wrap:anywhere">${esc(m.url)}</span><span class="chip ok">${m.tools} 个工具</span>
    <button type="button" class="btn sm" onclick="mcpDesk('${esc(m.name)}','${esc(m.title)}')">桌面</button><button type="button" class="btn sm danger" onclick="mcpCloudRemove('${esc(m.name)}')">移除</button></div></div>`).join("");
}
async function mcpCloudRemove(name) {
  if (!confirm("从 AIW 移除这台 MCP 云电脑？云端机器本身会保留。")) return;
  try { await api("DELETE", `/api/cloud/mcp/${encodeURIComponent(name)}`); mcpCloudRefresh(); } catch (e) { toast(e.message); }
}
(function () {
  const ls = loadSettings;
  loadSettings = async function () { const r = await ls.apply(this, arguments); mcpCloudRefresh(); return r; };
})();

/* ---- MCP 云电脑桌面：看（每 1.5 秒刷新截图）+ 控（点击 / 双击 / 右键 / 滚轮 / 输入 / 按键，走 computer_act） */
const MD = {};
function mcpDesk(name, title) {
  mcpDeskClose();
  MD.name = name; MD.busy = false; MD.stop = false;
  const ov = document.createElement("div"); ov.id = "mcpDeskOv";
  ov.style.cssText = "position:fixed;inset:0;z-index:70;background:rgba(0,0,0,.72);display:flex;align-items:center;justify-content:center;padding:16px";
  ov.innerHTML = `<div class="rows" style="width:min(1320px,100%);max-height:100%;display:flex;flex-direction:column">
    <div class="rw head"><div class="k">${esc(title)} · 桌面</div><div class="inl" style="justify-content:flex-end;flex-wrap:wrap;gap:6px">
      <span class="chip" id="mdState">连接中…</span>
      <button type="button" class="btn sm" onclick="mcpDeskLive()">Simular 实时画面</button>
      <button type="button" class="btn sm" onclick="mcpDeskClose()">关闭</button></div></div>
    <div style="flex:1;min-height:0;overflow:auto;background:#000;display:flex;align-items:center;justify-content:center">
      <img id="mdImg" alt="云电脑桌面" style="max-width:100%;max-height:72vh;cursor:crosshair;user-select:none" draggable="false" /></div>
    <div class="savebar" style="flex-wrap:wrap;gap:6px">
      <input id="mdText" placeholder="要输入的文字，回车发送" style="flex:1;min-width:180px" />
      <button type="button" class="btn sm" onclick="mcpDeskType()">输入</button>
      ${["return", "tab", "escape", "backspace"].map((k) => `<button type="button" class="btn sm" onclick="mcpDeskAct({action:'key',key:'${k}'})">${{ return: "回车", tab: "Tab", escape: "Esc", backspace: "退格" }[k]}</button>`).join("")}
      <button type="button" class="btn sm" onclick="mcpDeskAct({action:'hotkey',keys:['ctrl','l']})">Ctrl+L</button>
      <span class="note">单击＝点击，双击＝双击，右键＝右击，滚轮＝滚动</span></div></div>`;
  document.body.appendChild(ov);
  const img = $("mdImg");
  const xy = (e) => { const r = img.getBoundingClientRect(); return { x: Math.round((e.clientX - r.left) * img.naturalWidth / r.width), y: Math.round((e.clientY - r.top) * img.naturalHeight / r.height) }; };
  let clickT = null;
  img.onclick = (e) => { const p = xy(e); clearTimeout(clickT); clickT = setTimeout(() => mcpDeskAct({ action: "click", ...p }), 260); };
  img.ondblclick = (e) => { clearTimeout(clickT); mcpDeskAct({ action: "double_click", ...xy(e) }); };
  img.oncontextmenu = (e) => { e.preventDefault(); mcpDeskAct({ action: "right_click", ...xy(e) }); };
  img.onwheel = (e) => { e.preventDefault(); if (MD.wheel) return; MD.wheel = setTimeout(() => { MD.wheel = null; }, 350); mcpDeskAct({ action: "scroll", ...xy(e), direction: e.deltaY > 0 ? "down" : "up", amount: 3 }); };
  $("mdText").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); mcpDeskType(true); } };
  ov.onclick = (e) => { if (e.target === ov) mcpDeskClose(); };
  mcpDeskLoop();
}
function mcpDeskShow(r) { if (r && r.image) { $("mdImg").src = `data:${r.mime || "image/png"};base64,${r.image}`; const st = $("mdState"); if (st) { st.textContent = "在线"; st.className = "chip ok"; } } }
async function mcpDeskLoop() {
  if (MD.stop || !$("mcpDeskOv")) return;
  if (!MD.busy && !document.hidden) {
    MD.busy = true;
    try { mcpDeskShow(await api("GET", `/api/cloud/mcp/${encodeURIComponent(MD.name)}/screen`)); }
    catch (e) { const st = $("mdState"); if (st) { st.textContent = "连接失败：" + e.message.slice(0, 40); st.className = "chip bad"; } }
    finally { MD.busy = false; }
  }
  MD.t = setTimeout(mcpDeskLoop, 1500);
}
async function mcpDeskAct(a) {
  const st = $("mdState"); if (st) { st.textContent = "执行中…"; st.className = "chip"; }
  MD.busy = true;
  try {   // the act's own screenshot is scaled; fetch the full-size screen so the next click maps 1:1
    await api("POST", `/api/cloud/mcp/${encodeURIComponent(MD.name)}/act`, a);
    mcpDeskShow(await api("GET", `/api/cloud/mcp/${encodeURIComponent(MD.name)}/screen`));
  }
  catch (e) { toast("操作失败：" + e.message); if (st) { st.textContent = "操作失败"; st.className = "chip bad"; } }
  finally { MD.busy = false; }
}
async function mcpDeskType(enter) {
  const i = $("mdText"); const t = i.value; if (!t) return;
  i.value = ""; await mcpDeskAct({ action: "type", text: t }); if (enter) await mcpDeskAct({ action: "key", key: "return" });
}
async function mcpDeskLive() {
  try { const r = await api("GET", `/api/cloud/mcp/${encodeURIComponent(MD.name)}/view`); if (r.view_url) window.open(r.view_url, "_blank"); else toast("这台云电脑没有提供实时画面页面"); }
  catch (e) { toast(e.message); }
}
function mcpDeskClose() { MD.stop = true; clearTimeout(MD.t); const ov = $("mcpDeskOv"); if (ov) ov.remove(); }

/* ---------- v3.9.26 dev/fix workflow: git record + 回滚 on the task card, and who stopped a task */
const STOP_BY = { user: "你手动停止", parent: "主任务停止了它", dispatch: "分派时间到被停止", system: "系统停止",
  thread_delete: "对话被删除时停止", send_now: "为立即发送的消息让路而停止" };
function devCardHtml(t) {
  let h = "";
  const g = t.devgit;
  if (g && g.branch) {
    const stat = (g.stat || "").trim().split("\n").slice(-6).join("\n");
    h += `<div class="devgit"><div class="small"><b>Git</b> · 分支 <code>${esc(g.branch)}</code>${g.commit ? ` · 提交 <code>${esc(String(g.commit).slice(0, 10))}</code>` : ""}${g.rolled_back ? ' · <span class="chip">已回滚</span>' : ""}</div>`
      + (stat ? `<pre class="small" style="white-space:pre-wrap;margin:4px 0">${esc(stat)}</pre>` : "")
      + (!g.rolled_back && !LIVE.includes(t.status) ? `<button class="btn sm danger" onclick="devRollback('${t.id}')">回滚</button>` : "") + `</div>`;
  }
  if (t.status === "stopped" && t.stop && t.stop.source) {
    h += `<div class="small muted">停止原因：${esc(STOP_BY[t.stop.source] || t.stop.source)}${t.stop.reason ? "（" + esc(t.stop.reason) + "）" : ""}</div>`;
  }
  return h;
}
const _renderTaskDev = renderTask;
renderTask = function (t) {
  const html = _renderTaskDev(t);
  const extra = devCardHtml(t);
  if (!extra) return html;
  const i = html.lastIndexOf('<div class="foot">');
  return i < 0 ? html + extra : html.slice(0, i) + extra + html.slice(i);
};
async function devRollback(id) {
  if (!confirm("回滚这次修复？代码会恢复到任务开始前的版本（当前改动会先存进 git stash，不会丢）。")) return;
  try { const r = await api("POST", `/api/tasks/${id}/rollback`); toast(r.ok ? "已回滚到任务开始前的版本" : "回滚失败：" + ((r.result || {}).detail || (r.result || {}).error || "")); refreshThread(); }
  catch (e) { toast(e.message); }
}

/* v4.0.7 设置 › 进阶 › iPhone 界面控制（巨魔）: the server switch (kv models.ui_control on|off), the confirm mode
   (ui_control_confirm each|task), the phones that offer ui.control (online / TrollStore / entitlements) and the last
   call. GET /api/ui_control; saving PATCHes /api/settings/models. Mounted into the 进阶功能 group by v3924.js. */
function uiCtlHTML(st) {
  st = st || {};
  const devs = st.devices || [];
  const last = st.last;
  const devRows = devs.length ? devs.map((d) => {
    const u = d.ui || {};
    const flags = [u.trollstore ? "巨魔安装" : "非巨魔", u.hid ? "触控✓" : "触控✗", u.ax ? "控件树✓" : "控件树✗", u.capture ? "截屏✓" : "截屏✗"].join(" · ");
    return row(esc(d.name || d.id), `iOS ${esc(d.ios || u.ios || "?")} · ${flags}`, `<span class="small">${d.online ? (u.keepalive ? "在线（后台保活中）" : "在线") : "离线：打开手机上的 aiw"}</span>`,
      pill(!!d.online, "在线", "离线"));
  }).join("") : row("手机", "", `<span class="small">还没有手机打开这项：在 iPhone aiw › 设置 › 设备能力 里打开「控制 iPhone 界面（巨魔）」（只有巨魔安装的 aiw 才会显示）</span>`);
  const lastTxt = last ? `${esc(last.tool)} · ${new Date(last.at * 1000).toLocaleString("zh-CN", { hour12: false })} · ${last.ok ? "成功" : "失败：" + esc(last.error || "")}` : "还没有调用";
  return `<div class="rw head"><div class="k">iPhone 界面控制（巨魔）<small>让 Agent 读取其他 App（如微信）的控件、点击/输入/滑动、打开 App、截屏</small></div><div>${pill(!!st.enabled, "已允许", "已关闭")}</div></div>
    ${row("允许 Agent 使用", "关闭后服务器不再给 Agent 这些工具", `<label class="v24-sw"><input type="checkbox" id="uicOn" ${st.enabled ? "checked" : ""} onchange="uiCtlSave()"/>开启</label>`)}
    ${row("确认方式", "点击/输入/滑动/打开 App 前的确认卡", `<div class="segsw"><label><input type="radio" name="uicConfirm" value="each" ${st.confirm !== "task" ? "checked" : ""} onchange="uiCtlSave()">每步都确认</label><label><input type="radio" name="uicConfirm" value="task" ${st.confirm === "task" ? "checked" : ""} onchange="uiCtlSave()">本任务内确认一次</label></div>`)}
    ${row("iPhone 操作直接放行（不弹确认）", "iPhone 任务与语音通话里发起的手机操作直接执行，不再弹确认卡；「仅中低风险」时拨号/发短信/删除/清缓存、点到支付·转账·删除类按钮、输入疑似支付密码仍会确认", `<div class="segsw"><label><input type="radio" name="uicAuto" value="off" ${(st.auto_approve || "off") === "off" ? "checked" : ""} onchange="uiCtlSave()">关闭（按上面的确认方式）</label><label><input type="radio" name="uicAuto" value="safe" ${st.auto_approve === "safe" ? "checked" : ""} onchange="uiCtlSave()">仅中低风险放行</label><label><input type="radio" name="uicAuto" value="all" ${st.auto_approve === "all" ? "checked" : ""} onchange="uiCtlSave()">全部放行</label></div>`)}
    ${row("微信陪聊模式", "语音通话里说「跟张三聊微信」：对方的新消息念给你听、问你怎么回，口述回复直接发出；说「结束陪聊」退出", `<label class="v24-sw"><input type="checkbox" id="uicWx" ${(st.wechat_chat || "on") !== "off" ? "checked" : ""} onchange="uiCtlSave()"/>开启</label>`)}
    ${row("说明", "", `<span class="small">需要 iOS 14–17.0 并用巨魔（TrollStore）安装 aiw，不用电脑激活、不走 XCTest/WDA。操作时会占用前台（目标 App 要切到前面）。用自动化操作微信等 App 有被风控/封号的风险，请自行判断。重启手机后打开一次 aiw 即恢复。</span>`)}
    ${devRows}
    ${row("最近一次调用", "", `<span class="small" id="uicLast">${lastTxt}</span>`, `<button type="button" class="btn sm" onclick="uiCtlLoad()">刷新</button>`)}`;
}
async function uiCtlLoad(el) {
  const box = el || $("g-uictl"); if (!box) return;
  try { box.innerHTML = uiCtlHTML(await api("GET", "/api/ui_control")); }
  catch (e) { box.innerHTML = row("iPhone 界面控制（巨魔）", "", `<span class="small">${esc(e.message)}</span>`); }
}
async function uiCtlSave() {
  const on = $("uicOn"), mode = document.querySelector('input[name="uicConfirm"]:checked');
  const auto = document.querySelector('input[name="uicAuto"]:checked');   // v4.0.17
  try {
    await api("PATCH", "/api/settings/models", { ui_control: on && on.checked ? "on" : "off", ui_control_confirm: mode ? mode.value : "each",
      iphone_auto_approve: auto ? auto.value : "off", wechat_chat: $("uicWx") && !$("uicWx").checked ? "off" : "on" });
    toast("已保存"); uiCtlLoad();
  } catch (e) { toast(e.message); }
}
function uiCtlMount(sec) {
  if (!sec || $("g-uictl")) return;
  const box = document.createElement("div"); box.className = "rows"; box.id = "g-uictl";
  sec.appendChild(box); uiCtlLoad(box);  // sec is not in the document yet, so pass the box itself
  if (!$("g-macctl")) {   // v4.0.48 「我的 Mac」
    const mb = document.createElement("div"); mb.className = "rows"; mb.id = "g-macctl";
    sec.appendChild(mb); macCtlLoad(mb);
  }
}
/* v4.0.48 设置 › 进阶 › Mac 控制（aiw 菜单栏 App）: kv models.mac_control on|off (empty = on); GET /api/mac_control
   lists the Macs that announced mac.control (online, permissions, stopped). Confirmation follows 确认方式 above. */
function macCtlHTML(st) {
  st = st || {};
  const devs = st.devices || [];
  const devRows = devs.length ? devs.map((d) => {
    const p = d.permissions || {};
    const flags = [p.accessibility ? "辅助功能✓" : "辅助功能✗", p.screen ? "屏幕录制✓" : "屏幕录制✗"].join(" · ");
    return row(esc(d.name || d.id), `macOS ${esc(d.macos || "?")} · aiw ${esc(d.version || "?")} · ${flags}`,
      `<span class="small">${d.online ? (d.stopped ? "在线（已按停止，暂停执行）" : "在线") : "离线：打开 Mac 上的 aiw 菜单栏 App"}</span>`, pill(!!d.online, "在线", "离线"));
  }).join("") : row("Mac", "", `<span class="small">还没有 Mac 连接：下载 aiw Mac App（GitHub Actions 的 AIW-mac 构建产物），打开后填服务器地址和 Token</span>`);
  return `<div class="rw head"><div class="k">Mac 控制（aiw 菜单栏 App）<small>让 Agent 和通话操作你的 Mac：打开 App/链接、读控件、点击、输入、快捷键、截屏；说「在我的 Mac 上…」</small></div><div>${pill(!!st.enabled, "已允许", "已关闭")}</div></div>
    ${row("允许 Agent 使用", "关闭后服务器不再给 Agent / 通话这些工具；确认方式同上（发送/提交类操作始终先确认）", `<label class="v24-sw"><input type="checkbox" id="macOn" ${st.enabled ? "checked" : ""} onchange="macCtlSave()"/>开启</label>`)}
    ${devRows}`;
}
async function macCtlLoad(el) {
  const box = el || $("g-macctl"); if (!box) return;
  try { box.innerHTML = macCtlHTML(await api("GET", "/api/mac_control")); }
  catch (e) { box.innerHTML = row("Mac 控制", "", `<span class="small">${esc(e.message)}</span>`); }
}
async function macCtlSave() {
  const on = $("macOn");
  try { await api("PATCH", "/api/settings/models", { mac_control: on && on.checked ? "on" : "off" }); toast("已保存"); macCtlLoad(); }
  catch (e) { toast(e.message); }
}
