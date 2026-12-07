/* v4.0.24 通话记录 (例程 page): calls recorded by 巨魔录音机 on the iPhone, transcribed + summarised by aiw
   (services/api/aiw_api/callrec.py). List with time, who, length, summary; search; click for the full transcript and
   to-dos. Also shows whether the 连接器「Google 云端硬盘」is connected (v4.0.25: reused, no own authorisation), the transcription
   model taken from 设置 › 模型, and what the phone reported (folder, 巨魔录音机进程).
   The switch itself is on the iPhone: aiw App › 设置 › 📱 手机自动化 / 例程 › 通话录音转文字. */
(function () {
  let q = "";
  let tab = "records";   // "records" | "drive"
  let dq = "";
  const when = (ts) => { if (!ts) return ""; const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
  const whenISO = (s) => { if (!s) return ""; const d = new Date(s); if (isNaN(d.getTime())) return String(s).slice(0, 16);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
  const dur = (s) => { s = Math.round(s || 0); if (!s) return "—"; return s >= 60 ? `${Math.floor(s / 60)}分${s % 60}秒` : `${s}秒`; };
  const fsize = (b) => { b = Number(b || 0); if (b >= 1024 * 1024) return (b / 1024 / 1024).toFixed(1) + " MB";
    if (b >= 1024) return Math.round(b / 1024) + " KB"; return b + " B"; };
  const audioUrl = (fid, download) => {
    const tok = (typeof TOKEN !== "undefined" && TOKEN) ? TOKEN : (localStorage.getItem("aiw_token") || "");
    const qs = [];
    if (tok) qs.push("token=" + encodeURIComponent(tok));
    if (download) qs.push("download=1");
    return `/api/callrec/drive/files/${encodeURIComponent(fid)}/audio` + (qs.length ? "?" + qs.join("&") : "");
  };

  function card() {
    const page = document.querySelector("#v-routines .page");
    if (!page || document.getElementById("callRecCard")) return;
    const el = document.createElement("div");
    el.className = "card"; el.id = "callRecCard";
    el.innerHTML = `<div class="heading">📞 通话记录</div>
      <div class="muted">巨魔录音机在 iPhone 上录下的电话 / FaceTime / 微信通话，aiw 自动转文字、写摘要和待办；录音原文件存到你的 Google 云盘「aiw 通话录音/年-月」，
        可直接在这里在线播放、下载或删除。开关在 iPhone aiw App › 设置 › 通话录音转文字。</div>
      <div id="crGoogle" class="muted small" style="margin-top:6px"></div>
      <div id="crDevices" class="muted small" style="margin-top:4px"></div>
      <div class="row gap" style="margin-top:10px;align-items:center">
        <button type="button" class="btn sm primary" id="crTabRec">通话记录</button>
        <button type="button" class="btn sm" id="crTabDrive">☁️ 云盘录音文件</button>
        <span id="crDriveSummary" class="muted small" style="margin-left:auto"></span>
      </div>
      <div id="crPaneRec">
        <form id="crSearch" onsubmit="return false" style="display:flex;gap:6px;margin-top:8px">
          <input name="q" placeholder="搜索 对方、摘要、待办、转写内容" style="flex:1" />
          <button class="btn">搜索</button>
        </form>
        <div id="crList" class="list" style="margin-top:6px"></div>
      </div>
      <div id="crPaneDrive" hidden>
        <form id="crDriveSearch" onsubmit="return false" style="display:flex;gap:6px;margin-top:8px">
          <input name="dq" placeholder="按文件名搜索 Google 云盘录音" style="flex:1" />
          <button class="btn">搜索</button>
          <button type="button" class="btn" id="crDriveRefresh">刷新</button>
        </form>
        <div id="crDriveList" class="list" style="margin-top:6px"></div>
      </div>`;
    page.appendChild(el);
    const setTab = (t) => {
      tab = t;
      el.querySelector("#crTabRec").classList.toggle("primary", t === "records");
      el.querySelector("#crTabDrive").classList.toggle("primary", t === "drive");
      el.querySelector("#crPaneRec").hidden = t !== "records";
      el.querySelector("#crPaneDrive").hidden = t !== "drive";
      if (t === "drive") loadDrive(); else load();
    };
    el.querySelector("#crTabRec").onclick = () => setTab("records");
    el.querySelector("#crTabDrive").onclick = () => setTab("drive");
    el.querySelector("#crSearch").onsubmit = (e) => { e.preventDefault(); q = e.target.q.value.trim(); load(); return false; };
    el.querySelector("#crDriveSearch").onsubmit = (e) => { e.preventDefault(); dq = e.target.dq.value.trim(); loadDrive(); return false; };
    el.querySelector("#crDriveRefresh").onclick = () => loadDrive();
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
      <div id="crHistory" style="margin-top:4px"></div>
      <div id="crSplit" style="margin-top:4px"></div>
      <div style="margin-top:4px"><button class="btn sm" id="crTestAsr" type="button">测试转写</button> <button class="btn sm" id="crCleanErr" type="button">清理错误记录</button> <span id="crTestOut" class="muted small"></span></div>`;
    localBox(s);
    historyBox(s);
    splitBox(s);
    const cb = document.getElementById("crCleanErr");
    if (cb) cb.onclick = async () => {
      if (!confirm("确定清理所有之前转换失败/报错的通话记录？（不会删除 Google 云盘里的录音文件）")) return;
      cb.disabled = true;
      try {
        const r = await api("POST", "/api/callrec/cleanup_failed", {});
        toast(`已清理 ${r.deleted || 0} 条错误通话记录`);
        load();
      } catch (e) { toast("清理失败：" + e.message); }
      cb.disabled = false;
    };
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
  function historyBox(s) {
    const box = document.getElementById("crHistory"); if (!box) return;
    const hm = s.history_mode || "all";
    const hd = Number(s.history_archive_days || 0);
    const curVal = hm === "from_now" ? "from_now" : (hm === "days" ? `days:${hd || 1}` : "all");
    const cutText = hm === "from_now" && s.history_cutoff_ts ? `（切分时间：${when(s.history_cutoff_ts)}，之前仅转存云盘并删除，之后的新通话正常转写摘要）`
      : hm === "days" ? `（${hd || 1} 天前的历史录音仅转存云盘并删除，最近的新通话正常转写摘要）`
      : "（所有录音都会完整转写并生成摘要）";
    box.innerHTML = `历史旧录音策略：<select id="crHistSel">
        <option value="all" ${curVal === "all" ? "selected" : ""}>全部录音都转写并写摘要</option>
        <option value="from_now" ${curVal === "from_now" ? "selected" : ""}>此刻之前的历史录音仅转存删除，新通话转写摘要（推荐）</option>
        <option value="days:1" ${curVal === "days:1" ? "selected" : ""}>1 天前的历史录音仅转存删除</option>
        <option value="days:3" ${curVal === "days:3" ? "selected" : ""}>3 天前的历史录音仅转存删除</option>
        <option value="days:7" ${curVal === "days:7" ? "selected" : ""}>7 天前的历史录音仅转存删除</option>
      </select> <span class="muted small">${esc(cutText)}</span>`;
    box.querySelector("#crHistSel").onchange = async (e) => {
      const v = e.target.value;
      const body = v === "from_now" ? { history_mode: "from_now" }
        : v.startsWith("days:") ? { history_mode: "days", history_archive_days: Number(v.split(":")[1] || 1) }
        : { history_mode: "all" };
      try { await api("PUT", "/api/callrec/settings", body); toast("已更新历史录音策略"); status(); }
      catch (err) { toast(err.message); }
    };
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

  function renderBubbles(d) {
    const otherName = (d.counterpart || "").trim() || "对方";
    let turns = Array.isArray(d.dialogue) && d.dialogue.length ? d.dialogue : [];
    if (!turns.length && d.transcript) {
      turns = String(d.transcript).split(/\r?\n/).map((ln) => ln.trim()).filter(Boolean).map((ln) => {
        const m = ln.match(/^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)?([^：:\n]{1,24})[：:]\s*(.*)$/);
        if (m) {
          const lbl = m[1].trim(), low = lbl.toLowerCase(), body = m[2].trim();
          if (["我", "本机", "机主", "me", "self", "说话人a", "a"].includes(low)) return { role: "me", speaker: "我", text: body };
          if (["对方", "来电者", "other", "remote", "说话人b", "b"].includes(low) || lbl === otherName) return { role: "other", speaker: otherName, text: body };
        }
        return { role: "unknown", speaker: "", text: ln };
      });
    }
    if (!turns.length) return `<div class="muted small">（还没有转写）</div>`;
    return `<div style="display:flex;flex-direction:column;gap:8px;margin-top:6px">` + turns.map((t) => {
      if (t.role === "me") {
        return `<div style="display:flex;flex-direction:column;align-items:flex-end">
          <div style="font-size:11px;color:#247ef5;font-weight:600;margin-bottom:2px">${esc(t.speaker || "我")}</div>
          <div style="background:#247ef5;color:#fff;padding:7px 11px;border-radius:14px;max-width:82%;white-space:pre-wrap;line-height:1.45">${esc(t.text)}</div>
        </div>`;
      }
      if (t.role === "other") {
        return `<div style="display:flex;flex-direction:column;align-items:flex-start">
          <div style="font-size:11px;color:#e8751f;font-weight:600;margin-bottom:2px">${esc(t.speaker || otherName)}</div>
          <div style="background:#e8751f;color:#fff;padding:7px 11px;border-radius:14px;max-width:82%;white-space:pre-wrap;line-height:1.45">${esc(t.text)}</div>
        </div>`;
      }
      return `<div style="background:rgba(128,128,128,.12);padding:7px 11px;border-radius:10px;white-space:pre-wrap;line-height:1.45">${esc(t.text)}</div>`;
    }).join("") + `</div>`;
  }

  function renderDetail(full, d, row) {
    const fid = d.drive_id || "";
    const otherName = (d.counterpart || "").trim() || "对方";
    const addedSet = new Set(d.reminders_added || []);
    const player = fid ? `<div style="margin:8px 0">
        <audio controls preload="none" src="${esc(audioUrl(fid, false))}" style="width:100%;max-width:520px"></audio>
        <div class="row gap wrap" style="margin-top:6px">
          <a class="btn sm" href="${esc(audioUrl(fid, true))}" download="${esc(d.file_name || "recording.m4a")}">下载录音</a>
          ${d.drive_link ? `<a class="btn sm" href="${esc(d.drive_link)}" target="_blank" rel="noopener">Google 云盘打开</a>` : ""}
          <button type="button" class="btn sm" data-del-drive="${esc(fid)}" data-rid="${esc(d.id)}">仅删云盘录音</button>
          <button type="button" class="btn sm danger" data-del-all="${esc(d.id)}">删除记录和云盘录音</button>
        </div>
      </div>` : `<div class="row gap wrap" style="margin:6px 0">
        ${d.drive_link ? `<a class="btn sm" href="${esc(d.drive_link)}" target="_blank" rel="noopener">Google 云盘打开</a>` : ""}
        <button type="button" class="btn sm danger" data-del-rec="${esc(d.id)}">删除这条记录</button>
      </div>`;
    const todosHtml = (d.todos || []).length ? `<div style="margin:8px 0;padding:8px 10px;border-radius:10px;background:rgba(232,117,31,.08)">
      <b>对方交代给你的事（${d.todos.length}）</b>
      <div class="muted small">可在 iPhone 详情页点「加入提醒事项」或「全部加入」写入 iOS 提醒事项</div>
      <ul style="margin:6px 0 0 18px">${d.todos.map((t) => `<li>${esc(t)}${addedSet.has(t) ? ' <span class="chip ok">已加入提醒事项</span>' : ""}</li>`).join("")}</ul>
    </div>` : "";
    full.innerHTML = `${player}
      ${todosHtml}
      <div class="row gap" style="margin-top:8px;align-items:center">
        <b>通话内容</b>
        <span class="small" style="color:#e8751f">● ${esc(otherName)}</span>
        <span class="small" style="color:#247ef5">● 我</span>
        <button type="button" class="btn sm" data-swap="${esc(d.id)}" style="margin-left:auto">⇄ 交换归属</button>
      </div>
      ${renderBubbles(d)}`;
    const bSwap = full.querySelector("[data-swap]");
    if (bSwap) bSwap.onclick = async () => {
      bSwap.disabled = true;
      try {
        const upd = await api("POST", `/api/callrec/items/${encodeURIComponent(d.id)}/swap_speakers`, {});
        toast("已交换双方归属");
        renderDetail(full, upd, row);
        const sumEl = row.querySelector(".cr-sum");
        if (sumEl && upd.summary) sumEl.textContent = upd.summary;
      } catch (e) { toast("交换失败：" + e.message); bSwap.disabled = false; }
    };
    const bDrive = full.querySelector("[data-del-drive]");
    if (bDrive) bDrive.onclick = async () => {
      if (!confirm("确定从 Google 云盘永久删除这个录音文件？（文字记录会保留）")) return;
      bDrive.disabled = true;
      try { await api("DELETE", `/api/callrec/drive/files/${encodeURIComponent(fid)}`); toast("已从 Google 云盘删除录音"); load(); }
      catch (e) { toast("删除失败：" + e.message); bDrive.disabled = false; }
    };
    const bAll = full.querySelector("[data-del-all]");
    if (bAll) bAll.onclick = async () => {
      if (!confirm("确定同时删除这条通话记录以及 Google 云盘上的录音文件？")) return;
      bAll.disabled = true;
      try { await api("DELETE", `/api/callrec/items/${encodeURIComponent(d.id)}?delete_drive=1`); toast("已删除记录和云盘录音"); load(); }
      catch (e) { toast("删除失败：" + e.message); bAll.disabled = false; }
    };
    const bRec = full.querySelector("[data-del-rec]");
    if (bRec) bRec.onclick = async () => {
      if (!confirm("确定删除这条通话记录？")) return;
      bRec.disabled = true;
      try { await api("DELETE", `/api/callrec/items/${encodeURIComponent(d.id)}`); toast("已删除记录"); load(); }
      catch (e) { toast("删除失败：" + e.message); bRec.disabled = false; }
    };
  }

  async function load() {
    const box = document.getElementById("crList"); if (!box) return;
    let r; try { r = await api("GET", `/api/callrec/items?limit=100&q=${encodeURIComponent(q)}`); } catch (e) { box.innerHTML = ""; return; }
    box.innerHTML = (r.items || []).map((it) => `<div class="item cr-item" data-id="${esc(it.id)}" style="cursor:pointer"><div class="iconbox sm">📞</div><div class="grow">
        <div><b>${esc(it.counterpart || "未知对方")}</b> ${it.app ? `<span class="chip">${esc(it.app)}</span>` : ""} ${it.direction ? `<span class="chip">${esc(it.direction)}</span>` : ""}
          <span class="muted small">${when(it.recorded_at)} · ${dur(it.duration)}${it.topic ? " · " + esc(it.topic) : ""}</span></div>
        <div class="cr-sum">${it.summary ? esc(it.summary) : `<span class="muted">${esc(it.error || "处理中…")}</span>`}</div>
        ${it.snippet ? `<div class="muted small">${esc(it.snippet)}</div>` : ""}
        <div class="cr-full" hidden></div></div></div>`).join("")
      || `<div class="empty">${q ? "没有找到" : "还没有通话记录。在 iPhone aiw App 里打开「通话录音转文字」后，挂断的电话会出现在这里。"}</div>`;
    box.querySelectorAll(".cr-item").forEach((row) => row.onclick = async (ev) => {
      if (ev.target.closest("a,button,audio")) return;
      const full = row.querySelector(".cr-full");
      if (!full.hidden) { full.hidden = true; return; }
      try {
        const d = await api("GET", `/api/callrec/items/${row.dataset.id}`);
        renderDetail(full, d, row);
        full.hidden = false;
      } catch (e) { toast(e.message); }
    });
  }

  async function loadDrive() {
    const box = document.getElementById("crDriveList");
    const sum = document.getElementById("crDriveSummary");
    if (!box) return;
    box.innerHTML = `<div class="muted small" style="padding:8px 0">正在读取 Google 云盘录音列表…</div>`;
    try {
      const r = await api("GET", `/api/callrec/drive/files?limit=150&q=${encodeURIComponent(dq)}`);
      const files = r.files || [];
      if (sum) sum.textContent = files.length ? `共 ${files.length} 个文件 · ${fsize(r.total_bytes || 0)}` : "";
      box.innerHTML = files.map((f) => `<div class="item cr-dfile" data-fid="${esc(f.id)}"><div class="iconbox sm">🎵</div><div class="grow">
          <div><b>${esc(f.counterpart ? f.counterpart + " · " + f.name : f.name)}</b> ${f.app ? `<span class="chip">${esc(f.app)}</span>` : ""}</div>
          <div class="muted small">${whenISO(f.created_time)} · ${fsize(f.size)}${f.duration ? " · " + dur(f.duration) : ""} · ${esc(f.folder || "aiw 通话录音")}</div>
          ${f.summary ? `<div class="small" style="margin-top:2px">${esc(f.summary)}</div>` : ""}
          <div class="cr-dplayer" hidden style="margin-top:6px"></div>
          <div class="row gap wrap" style="margin-top:6px">
            <button type="button" class="btn sm primary" data-play="${esc(f.id)}">播放</button>
            <a class="btn sm" href="${esc(audioUrl(f.id, true))}" download="${esc(f.name || "recording.m4a")}">下载</a>
            ${f.web_link ? `<a class="btn sm" href="${esc(f.web_link)}" target="_blank" rel="noopener">云盘打开</a>` : ""}
            <button type="button" class="btn sm danger" data-del="${esc(f.id)}" data-name="${esc(f.name)}">删除</button>
          </div>
        </div></div>`).join("")
        || `<div class="empty">${dq ? "没有匹配的云盘录音文件" : "Google 云盘「aiw 通话录音」里还没有文件"}</div>`;
      box.querySelectorAll("[data-play]").forEach((b) => b.onclick = () => {
        const row = b.closest(".cr-dfile");
        const holder = row.querySelector(".cr-dplayer");
        if (!holder.hidden) {
          const au = holder.querySelector("audio"); if (au) au.pause();
          holder.hidden = true; b.textContent = "播放"; return;
        }
        // Pause any other playing Drive audio row
        box.querySelectorAll(".cr-dplayer audio").forEach((a) => a.pause());
        holder.innerHTML = `<audio controls autoplay src="${esc(audioUrl(b.dataset.play, false))}" style="width:100%;max-width:520px"></audio>`;
        holder.hidden = false; b.textContent = "收起播放器";
      });
      box.querySelectorAll("[data-del]").forEach((b) => b.onclick = async () => {
        if (!confirm(`确定从 Google 云盘永久删除「${b.dataset.name}」？`)) return;
        b.disabled = true;
        try {
          await api("DELETE", `/api/callrec/drive/files/${encodeURIComponent(b.dataset.del)}`);
          toast("已从 Google 云盘删除");
          loadDrive();
        } catch (e) { toast("删除失败：" + e.message); b.disabled = false; }
      });
    } catch (e) {
      if (sum) sum.textContent = "";
      box.innerHTML = `<div class="empty">读取失败：${esc(e.message || String(e))}</div>`;
    }
  }

  function init() { card(); status(); load(); }
  const orig = window.loadRoutines;
  if (typeof orig === "function") window.loadRoutines = async function () { const r = await orig.apply(this, arguments); try { init(); } catch (e) { /* ignore */ } return r; };
  document.addEventListener("DOMContentLoaded", () => { try { card(); } catch (e) { /* ignore */ } });
})();
