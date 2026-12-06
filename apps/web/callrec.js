/* v4.0.24 通话记录 (例程 page): calls recorded by 巨魔录音机 on the iPhone, transcribed + summarised by aiw
   (services/api/aiw_api/callrec.py). List with time, who, length, summary; search; click for the full transcript and
   to-dos. Also shows the Google 云盘 authorisation (drive.file only) and what the phone reported (folder, 巨魔录音机进程).
   The switch itself is on the iPhone: aiw App › 设置 › 📱 手机自动化 / 例程 › 通话录音转文字. */
(function () {
  let q = "";
  const when = (ts) => { if (!ts) return ""; const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
  const dur = (s) => { s = Math.round(s || 0); if (!s) return "—"; return s >= 60 ? `${Math.floor(s / 60)}分${s % 60}秒` : `${s}秒`; };

  function card() {
    const page = document.querySelector("#v-routines .page");
    if (!page || document.getElementById("callRecCard")) return;
    const el = document.createElement("div");
    el.className = "card"; el.id = "callRecCard";
    el.innerHTML = `<div class="heading">📞 通话记录</div>
      <div class="muted">巨魔录音机在 iPhone 上录下的电话 / FaceTime / 微信通话，aiw 自动转文字、写摘要和待办；录音原文件存到你的 Google 云盘「aiw 通话录音/年-月」，
        转写、摘要都保存好并且云盘文件大小和 MD5 核对一致后，才从手机删除。开关在 iPhone aiw App › 设置 › 📱 手机自动化 / 例程 › 通话录音转文字。</div>
      <div id="crGoogle" class="muted small" style="margin-top:6px"></div>
      <div id="crDevices" class="muted small" style="margin-top:4px"></div>
      <form id="crSearch" onsubmit="return false" style="display:flex;gap:6px;margin-top:8px">
        <input name="q" placeholder="搜索 对方、摘要、待办、转写内容" style="flex:1" />
        <button class="btn">搜索</button>
      </form>
      <div id="crList" class="list" style="margin-top:6px"></div>`;
    page.appendChild(el);
    el.querySelector("#crSearch").onsubmit = (e) => { e.preventDefault(); q = e.target.q.value.trim(); load(); return false; };
  }

  async function status() {
    const g = document.getElementById("crGoogle"); const dv = document.getElementById("crDevices"); if (!g) return;
    let s; try { s = await api("GET", "/api/callrec/settings"); } catch (e) { g.textContent = "服务器版本太旧，没有通话记录接口"; return; }
    const go = s.google || {};
    const st = go.connected ? '<span class="chip ok">Google 云盘已授权（仅 drive.file）</span>'
      : go.has_client ? '<span class="chip">Google 云盘未授权</span>' : '<span class="chip">缺少 Google OAuth 客户端（设置 › 连接器 › 高级）</span>';
    g.innerHTML = `${st} <button class="btn sm" id="crAuth" ${go.has_client ? "" : "disabled"}>${go.connected ? "重新授权" : "授权 Google 云盘"}</button>
      <span>重定向地址 <code>${esc(go.redirect_uri || "")}</code></span>
      ${s.ffmpeg ? "" : ' <span class="chip">服务器没有 ffmpeg：长录音无法切段转写</span>'}`;
    g.querySelector("#crAuth").onclick = async () => {
      try { const r = await api("POST", "/api/callrec/google/connect");
        if (r.authorize_url) window.open(r.authorize_url, "_blank"); else toast(r.message || "先填 Google OAuth 客户端"); }
      catch (e) { toast(e.message); } };
    const devs = Object.entries(s.devices || {});
    dv.innerHTML = devs.map(([id, d]) => {
      const w = d.watchdog || {}; const ll = w.last_launch || {};
      const svc = w.installed === false ? "未安装巨魔录音机" : w.running === true ? "巨魔录音机服务运行中" : w.running === false ? "巨魔录音机服务没在运行" : "未检查";
      return `<div>📱 ${esc(id)} · ${d.enabled ? "已开启" : "未开启"} · 目录 ${esc((d.dir || {}).path || "没找到")}（${(d.dir || {}).files || 0} 个录音）
        · <span class="chip ${w.running ? "ok" : ""}">${esc(svc)}</span>${ll.at ? ` · 上次拉起 ${esc(ll.at.replace("T", " ").slice(0, 19))} ${ll.ok ? "成功" : "失败"}` : ""}
        ${w.deferred ? ` · ${esc(w.deferred)}` : ""} · 待处理 ${d.pending || 0}</div>`;
    }).join("") || "还没有 iPhone 上报状态";
  }

  async function load() {
    const box = document.getElementById("crList"); if (!box) return;
    let r; try { r = await api("GET", `/api/callrec/items?limit=100&q=${encodeURIComponent(q)}`); } catch (e) { box.innerHTML = ""; return; }
    box.innerHTML = (r.items || []).map((it) => `<div class="item cr-item" data-id="${esc(it.id)}" style="cursor:pointer"><div class="iconbox sm">📞</div><div class="grow">
        <div><b>${esc(it.counterpart || "未知对方")}</b> ${it.app ? `<span class="chip">${esc(it.app)}</span>` : ""}
          <span class="muted small">${when(it.recorded_at)} · ${dur(it.duration)}${it.topic ? " · " + esc(it.topic) : ""}</span></div>
        <div>${it.summary ? esc(it.summary) : `<span class="muted">${esc(it.error || "处理中…")}</span>`}</div>
        ${it.snippet ? `<div class="muted small">${esc(it.snippet)}</div>` : ""}
        <div class="cr-full" hidden></div></div></div>`).join("")
      || `<div class="empty">${q ? "没有找到" : "还没有通话记录。在 iPhone aiw App 里打开「通话录音转文字」后，挂断的电话会出现在这里。"}</div>`;
    box.querySelectorAll(".cr-item").forEach((row) => row.onclick = async (ev) => {
      if (ev.target.closest("a,button")) return;
      const full = row.querySelector(".cr-full");
      if (!full.hidden) { full.hidden = true; return; }
      try {
        const d = await api("GET", `/api/callrec/items/${row.dataset.id}`);
        full.innerHTML = `${(d.todos || []).length ? `<div><b>待办</b><ul>${d.todos.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></div>` : ""}
          ${d.drive_link ? `<div><a href="${esc(d.drive_link)}" target="_blank" rel="noopener">在 Google 云盘打开录音</a>（${esc(d.drive_folder)}）</div>` : ""}
          <div><b>全文</b></div><div style="white-space:pre-wrap">${esc(d.transcript || "（还没有转写）")}</div>`;
        full.hidden = false;
      } catch (e) { toast(e.message); }
    });
  }

  function init() { card(); status(); load(); }
  const orig = window.loadRoutines;
  if (typeof orig === "function") window.loadRoutines = async function () { const r = await orig.apply(this, arguments); try { init(); } catch (e) { /* ignore */ } return r; };
  document.addEventListener("DOMContentLoaded", () => { try { card(); } catch (e) { /* ignore */ } });
})();
