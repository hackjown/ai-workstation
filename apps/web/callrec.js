/* v4.0.24 通话记录 (例程 page): calls recorded by 巨魔录音机 on the iPhone, transcribed + summarised by aiw
   (services/api/aiw_api/callrec.py). List with time, who, length, summary; search; click for the full transcript and
   to-dos. Also shows whether the 连接器「Google 云端硬盘」is connected (v4.0.25: reused, no own authorisation), the transcription
   model taken from 设置 › 模型, and what the phone reported (folder, 巨魔录音机进程).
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
    // v4.0.25: the Drive copy uses the 设置 › 连接器「Google 云端硬盘」connector; no authorisation on this page
    const go = s.drive || s.google || {};
    const st = go.can_upload ? '<span class="chip ok">Google 云端硬盘：已连接</span>'
      : go.message ? `<span class="chip">${esc(go.message)}</span>`
      : '<span class="chip">Google 云端硬盘：未连接（去 设置 › 连接器 连接）</span>';
    const asr = s.asr || {};
    g.innerHTML = `${st}
      <div>转写模型：<code>${esc(asr.model || "")}</code>（${asr.mode === "local" ? "云电脑本地 " + esc(asr.provider || "") : asr.field && asr.field.indexOf("omni_model") >= 0 ? "设置 › 模型 › 通话模型" : "主模型的供应商"}）· 摘要/待办模型：<code>${esc(s.summary_model || "")}</code>（设置 › 模型 › 主模型）</div>
      ${s.ffmpeg ? "" : ' <span class="chip">服务器没有 ffmpeg：长录音无法切段转写</span>'}
      <div id="crLocal" style="margin-top:4px"></div>
      <div id="crSplit" style="margin-top:4px"></div>
      <div style="margin-top:4px"><button class="btn sm" id="crTestAsr" type="button">测试转写</button> <span id="crTestOut" class="muted small"></span></div>`;
    localBox(s);
    splitBox(s);
    // v4.0.26 测试转写: 1 s of built-in silence -> the gateway's HTTP status + error as is
    const tb = document.getElementById("crTestAsr");
    if (tb) tb.onclick = async () => {
      const out = document.getElementById("crTestOut"); out.textContent = "测试中…"; tb.disabled = true;
      try {
        const r = await api("POST", "/api/callrec/test_asr", {});
        if (r.mode === "local") {   // v4.0.27: 1 s of built-in silence through the cloud machine's FunASR
          out.textContent = r.ok ? `✅ 本地转写正常（总耗时 ${r.ms} ms，其中模型推理 ${(r.asr_s || 0).toFixed(1)} s，云电脑 ${r.provider || r.host}）`
            : `❌ ${r.error || "失败"}（${r.ms} ms）`;
        } else {
          const att = (r.attempts || []).map((a) => `${a.variant}: HTTP ${a.status}${a.code ? " " + a.code : ""}${a.message ? " " + a.message : ""}`).join("；");
          out.textContent = (r.ok ? `✅ 正常（HTTP 200，${r.ms} ms，${r.variant}）` : `❌ ${r.error || "失败"}`) + (att ? ` ［${att}］` : "");
        }
      } catch (e) { out.textContent = "测试接口调用失败：" + e.message; }
      tb.disabled = false;
    };
    const devs = Object.entries(s.devices || {});
    dv.innerHTML = devs.map(([id, d]) => {
      const w = d.watchdog || {}; const ll = w.last_launch || {};
      const svc = w.installed === false ? "未安装巨魔录音机" : w.running === true ? "巨魔录音机服务运行中" : w.running === false ? "巨魔录音机服务没在运行" : "未检查";
      return `<div>📱 ${esc(id)} · ${d.enabled ? "已开启" : "未开启"} · 目录 ${esc((d.dir || {}).path || "没找到")}（${(d.dir || {}).files || 0} 个录音）
        · <span class="chip ${w.running ? "ok" : ""}">${esc(svc)}</span>${ll.at ? ` · 上次拉起 ${esc(ll.at.replace("T", " ").slice(0, 19))} ${ll.ok ? "成功" : "失败"}` : ""}
        ${w.deferred ? ` · ${esc(w.deferred)}` : ""} · 待处理 ${d.pending || 0}${d.split ? ` · ${esc(d.split)}` : ""}</div>`;
    }).join("") || "还没有 iPhone 上报状态";
  }

  // v4.0.27 转写方式: 云电脑本地（FunASR）/ 主模型供应商 omni; machine; local install state + 安装/更新本地转写
  const LSTATE = { ready: "就绪", installing: "安装中", failed: "安装失败", none: "未安装", no_machine: "没有云电脑" };
  let lTimer = null;
  function localBox(s) {
    const box = document.getElementById("crLocal"); if (!box || !s.asr_modes) return;
    const loc = s.local || {}; const isLocal = s.asr_mode_effective === "local";
    const modes = (s.asr_modes || []).map((m) => `<option value="${esc(m.id)}" ${m.id === s.asr_mode_effective ? "selected" : ""}>${esc(m.label)}</option>`).join("");
    const ms = (loc.machines || []).map((m) => `<option value="${esc(m.id)}" ${m.id === loc.machine_pref ? "selected" : ""}>${esc(m.name)}${m.ready ? "" : "（未就绪）"}</option>`).join("");
    box.innerHTML = `转写方式：<select id="crMode">${modes}</select>
      ${isLocal ? ` · 云电脑：<select id="crMachine"><option value="">自动（第一台可用）</option>${ms}</select>
        · <label><input type="checkbox" id="crFallback" ${loc.fallback_omni ? "checked" : ""}/> 本地失败时改用 omni</label>
        <div id="crLocalSt" class="small" style="margin-top:4px"></div>
        <div style="margin-top:4px"><button class="btn sm" id="crInstall" type="button">安装/更新本地转写</button>
          <button class="btn sm" id="crLocalRefresh" type="button">刷新状态</button></div>
        <div class="muted small">录音传到云电脑用 FunASR（paraformer-zh + 标点 + cam++ 说话人分离）转成「说话人A/说话人B」逐字稿（录音带分声道时两路分别转写，标成「我/对方」），转完立即删除云电脑上的临时文件；
          第一次要安装（下载约 2.3 GB，10-30 分钟）。失败时录音留在手机上按退避重试，不会自动改用 omni（除非勾选上面的回退）。</div>` : ""}`;
    const put = async (b) => { try { await api("PUT", "/api/callrec/settings", b); status(); } catch (e) { toast(e.message); } };
    box.querySelector("#crMode").onchange = (e) => put({ asr_mode: e.target.value });
    if (!isLocal) return;
    box.querySelector("#crMachine").onchange = (e) => put({ local_machine: e.target.value });
    box.querySelector("#crFallback").onchange = (e) => put({ local_fallback_omni: e.target.checked });
    showLocal(loc.status || {});
    const mq = () => (loc.machine_pref ? `&machine=${encodeURIComponent(loc.machine_pref)}` : "");
    box.querySelector("#crLocalRefresh").onclick = async (ev) => {
      ev.target.disabled = true;
      try { showLocal(await api("GET", `/api/callrec/local?refresh=1${mq()}`)); } catch (e) { toast(e.message); }
      ev.target.disabled = false;
    };
    box.querySelector("#crInstall").onclick = async (ev) => {
      ev.target.disabled = true;
      const cur = (document.getElementById("crLocalSt") || {}).dataset || {};
      try { showLocal(await api("POST", "/api/callrec/local/install", { machine: loc.machine_pref || "", update: cur.state === "ready" })); }
      catch (e) { toast(e.message); }
      ev.target.disabled = false;
    };
    clearInterval(lTimer);
    lTimer = setInterval(async () => {   // the server keeps reading the machine while it installs
      const el = document.getElementById("crLocalSt"); if (!el) { clearInterval(lTimer); return; }
      if (el.dataset.state !== "installing") return;
      try { showLocal(await api("GET", `/api/callrec/local?${mq().slice(1)}`)); } catch (e) { /* ignore */ }
    }, 15000);
  }
  // v4.0.27 分声道（我/对方）: how the last recording was split, 交换我/对方, the 保留通道 hint
  function splitBox(s) {
    const box = document.getElementById("crSplit"); if (!box || !s.split) return;
    const sp = s.split; const last = sp.last || {}; const src = last.src || {};
    const mode = last.mode === "files" ? `检测到分声道：两个分通道文件分开转写（我 = ${esc(src.me || "")}，对方 = ${esc(src.other || "")}）`
      : last.mode === "stereo" ? `检测到分声道：双声道文件左右分开转写（我 = ${esc(src.me || "")}，对方 = ${esc(src.other || "")}）`
      : last.mode === "mono" ? "最近一次录音没有分声道：整段转写（说话人A/B）" : "还没有转写过录音";
    box.innerHTML = `分声道（我/对方）：<span class="chip ${last.mode === "files" || last.mode === "stereo" ? "ok" : ""}">${mode}</span>
      ${(last.notes || []).map((n) => ` <span class="chip">⚠️ ${esc(n)}</span>`).join("")}
      · <label><input type="checkbox" id="crSwap" ${sp.swap ? "checked" : ""}/> 交换我/对方</label>
      <div class="muted small">${esc(sp.hint || "")}</div>`;
    box.querySelector("#crSwap").onchange = async (e) => {
      try { await api("PUT", "/api/callrec/settings", { swap_channels: e.target.checked }); status(); } catch (err) { toast(err.message); }
    };
  }
  function showLocal(st) {
    const el = document.getElementById("crLocalSt"); if (!el) return;
    el.dataset.state = st.state || "";
    const i = st.info || {};
    el.innerHTML = `本地转写：<span class="chip ${st.state === "ready" ? "ok" : ""}">${esc(LSTATE[st.state] || "未知（点刷新状态）")}</span>
      ${st.detail && st.state !== "ready" ? ` ${esc(st.detail)}` : ""}${st.error ? ` <span class="muted">${esc(st.error)}</span>` : ""}
      ${st.asleep ? ' <span class="muted">（云电脑休眠中，显示上次状态）</span>' : ""}
      ${i.free_gb != null ? ` <span class="muted">· 剩余磁盘 ${i.free_gb} GB · 内存 ${i.mem_gb} GB · 模型 ${i.models_mb || 0} MB</span>` : ""}`;
    const b = document.getElementById("crInstall"); if (b) b.disabled = st.state === "installing";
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
