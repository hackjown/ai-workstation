/* v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate) over /ws/live-translate:
   - 同声传译（听译）+ 面对面双语模式
   - 音频输入支持：🎤 麦克风 或 🖥️ 浏览器标签页/屏幕音频（看外语视频、开英文会议直接实时双语字幕 + 原声克隆配音）
   - 支持原声克隆（默认）/ 预置音色、语音+字幕 / 仅字幕、自定义术语表、一键复制到剪贴板 / 保存到小秘聊天。 */
(function () {
  const TR_WORKLET = `class P extends AudioWorkletProcessor{process(i){const c=i[0]&&i[0][0];if(c)this.port.postMessage(c.slice(0));return true}}registerProcessor("aiw-tr-in",P);`;

  const MIGRATE_LANG = (c) => {
    const k = String(c || "").toLowerCase();
    if (k === "auto") return "auto";
    if (k === "zh-cn" || k === "zh") return "zh-Hans";
    if (k === "zh-tw" || k === "zh-hk") return "zh-Hant";
    if (k === "yue-hk") return "yue";
    return c || "zh-Hans";
  };

  const STATE = {
    ws: null, ctx: null, stream: null, src: null, node: null, sink: null,
    sources: new Set(), nextPlay: 0, running: false, connecting: false, switching: false,
    mode: "simultaneous",          // "simultaneous" | "face_to_face"
    inputKind: "mic",              // "mic" | "tab"
    langA: MIGRATE_LANG(localStorage.getItem("aiw_tr_langA") || "zh-Hans"),
    langB: MIGRATE_LANG(localStorage.getItem("aiw_tr_langB") || "en"),
    myLang: MIGRATE_LANG(localStorage.getItem("aiw_tr_my") || "zh-Hans"),
    peerLang: MIGRATE_LANG(localStorage.getItem("aiw_tr_peer") || "en"),
    f2fAuto: true,
    activeSide: "a",
    voice: localStorage.getItem("aiw_tr_voice") || "original",
    audioOut: true,
    muted: false,
    glossary: localStorage.getItem("aiw_tr_glossary") || "",
    style: localStorage.getItem("aiw_tr_style") || "",
    languages: [],
    voices: ["original", "Puck", "Kore", "Aoede", "Zephyr", "Charon"],
    turns: [],
    liveSource: "",
    liveTranslation: "",
    liveSide: "a",
    liveSrcLang: "",
    liveTargetLang: "",
    seconds: 0,
    clockT: null,
    pingT: null,
    rsPos: 0,
    rsTail: new Float32Array(0),
    pcmBuf: [],
    pcmLen: 0,
    playEndAt: 0,
    echoGateOn: true,
    echoLevel: 0,
  };

  function langName(code) {
    if (String(code || "").toLowerCase() === "auto") return "任意外语";
    const f = STATE.languages.find((l) => l.code.toLowerCase() === String(code || "").toLowerCase());
    return f ? f.name : code;
  }

  function isAutoBidir() {
    if (STATE.mode === "face_to_face") {
      return STATE.f2fAuto && STATE.myLang.toLowerCase() !== STATE.peerLang.toLowerCase();
    }
    return STATE.langA !== "auto" && STATE.langA.toLowerCase() !== STATE.langB.toLowerCase();
  }

  function effectiveLangA() {
    return STATE.mode === "face_to_face" ? STATE.myLang : STATE.langA;
  }

  function effectiveLangB() {
    return STATE.mode === "face_to_face" ? STATE.peerLang : STATE.langB;
  }

  function effectiveTarget() {
    return STATE.mode === "face_to_face" ? (STATE.activeSide === "a" ? STATE.peerLang : STATE.myLang) : STATE.langB;
  }

  function persist() {
    localStorage.setItem("aiw_tr_langA", STATE.langA);
    localStorage.setItem("aiw_tr_langB", STATE.langB);
    localStorage.setItem("aiw_tr_my", STATE.myLang);
    localStorage.setItem("aiw_tr_peer", STATE.peerLang);
    localStorage.setItem("aiw_tr_voice", STATE.voice);
    localStorage.setItem("aiw_tr_glossary", STATE.glossary);
    localStorage.setItem("aiw_tr_style", STATE.style);
  }

  function wsUrl(path) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const tok = (typeof TOKEN !== "undefined" && TOKEN) ? TOKEN : (localStorage.getItem("aiw_token") || "");
    return `${proto}//${location.host}${path}${tok ? "?token=" + encodeURIComponent(tok) : ""}`;
  }

  function b64FromInt16(int16) {
    const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
    let bin = "";
    const step = 8192;
    for (let i = 0; i < bytes.length; i += step) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(bin);
  }

  function float32FromB64PCM16(b64) {
    const bin = atob(b64);
    const n = Math.floor(bin.length / 2);
    const out = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      let lo = bin.charCodeAt(i * 2);
      let hi = bin.charCodeAt(i * 2 + 1);
      let v = (hi << 8) | lo;
      if (v >= 0x8000) v -= 0x10000;
      out[i] = v / 32768;
    }
    return out;
  }

  function stopPlayback() {
    STATE.sources.forEach((s) => { try { s.stop(); } catch (e) { /* ok */ } });
    STATE.sources.clear();
    STATE.nextPlay = 0;
    STATE.playEndAt = 0;
  }

  function playPCM24k(b64) {
    if (!STATE.audioOut || !STATE.ctx || STATE.ctx.state === "closed") return;
    if (STATE.ctx.state === "suspended") { try { STATE.ctx.resume(); } catch (e) { /* ok */ } }
    const f32 = float32FromB64PCM16(b64);
    if (!f32.length) return;
    const buf = STATE.ctx.createBuffer(1, f32.length, 24000);
    buf.getChannelData(0).set(f32);
    const src = STATE.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(STATE.ctx.destination);
    const now = STATE.ctx.currentTime;
    const startAt = Math.max(now + 0.02, STATE.nextPlay);
    STATE.nextPlay = startAt + buf.duration;
    STATE.playEndAt = Date.now() + Math.max(0, (STATE.nextPlay - now) * 1000);
    STATE.sources.add(src);
    src.onended = () => STATE.sources.delete(src);
    src.start(startAt);
  }

  function sendWS(obj) {
    if (STATE.ws && STATE.ws.readyState === 1) {
      STATE.ws.send(JSON.stringify(obj));
    }
  }

  function commitLive() {
    const s = STATE.liveSource.trim();
    const t = STATE.liveTranslation.trim();
    if (s || t) {
      const tgt = STATE.liveTargetLang || effectiveTarget();
      const srcL = STATE.liveSrcLang || (isAutoBidir() ? (STATE.liveSide === "a" ? effectiveLangA() : effectiveLangB()) : "");
      STATE.turns.push({ side: STATE.liveSide, src_lang: srcL, target: tgt, source: s, translation: t });
    }
    STATE.liveSource = "";
    STATE.liveTranslation = "";
    STATE.liveSrcLang = "";
    STATE.liveTargetLang = "";
  }

  function pushAudioFloat(samples, inRate) {
    if (STATE.muted || !STATE.ws || STATE.ws.readyState !== 1) return;
    const combined = new Float32Array(STATE.rsTail.length + samples.length);
    combined.set(STATE.rsTail, 0);
    combined.set(samples, STATE.rsTail.length);
    const step = inRate / 16000;
    const out = [];
    let pos = STATE.rsPos;
    while (pos + 1 < combined.length) {
      const i = Math.floor(pos);
      const frac = pos - i;
      const v = combined[i] + (combined[i + 1] - combined[i]) * frac;
      const c = Math.max(-1, Math.min(1, v));
      out.push(Math.round(c * 32767));
      pos += step;
    }
    const consumed = Math.min(combined.length, Math.floor(pos));
    STATE.rsTail = combined.subarray(consumed).slice(0);
    STATE.rsPos = pos - consumed;
    for (let i = 0; i < out.length; i++) STATE.pcmBuf.push(out[i]);
    while (STATE.pcmBuf.length >= 640) {
      const chunk = new Int16Array(STATE.pcmBuf.splice(0, 640));
      // Simple echo suppression for speaker mic only (never gate browser tab audio!)
      if (STATE.inputKind === "mic" && STATE.echoGateOn && STATE.audioOut && Date.now() < STATE.playEndAt + 250) {
        let sq = 0;
        for (let k = 0; k < chunk.length; k++) { const f = chunk[k] / 32768; sq += f * f; }
        const rms = Math.sqrt(sq / chunk.length);
        STATE.echoLevel += (rms - STATE.echoLevel) * 0.15;
        if (rms < Math.max(0.06, STATE.echoLevel * 2.5)) {
          chunk.fill(0);
        }
      }
      sendWS({ type: "audio", data: b64FromInt16(chunk) });
    }
  }

  async function openAudioGraph() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) throw new Error("浏览器不支持 Web Audio");
    if (!STATE.ctx || STATE.ctx.state === "closed") {
      try { STATE.ctx = new AC({ latencyHint: "interactive" }); } catch (e) { STATE.ctx = new AC(); }
    }
    if (STATE.ctx.state === "suspended") await STATE.ctx.resume();

    if (STATE.inputKind === "tab") {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
        throw new Error("当前浏览器不支持捕获标签页/屏幕音频（请用桌面 Chrome / Edge）");
      }
      const ds = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true });
      // Stop video track immediately; keep only audio track for live translation
      ds.getVideoTracks().forEach((t) => t.stop());
      const aTracks = ds.getAudioTracks();
      if (!aTracks.length) {
        ds.getTracks().forEach((t) => t.stop());
        throw new Error("未勾选「同时分享标签页音频」：请重新选择标签页并勾选底部音频开关");
      }
      aTracks[0].onended = () => { if (STATE.running) stopSession("标签页音频分享已停止"); };
      STATE.stream = new MediaStream(aTracks);
    } else {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error("这个浏览器不能用麦克风（需要 HTTPS 或 localhost）");
      }
      STATE.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
    }

    STATE.rsPos = 0;
    STATE.rsTail = new Float32Array(0);
    STATE.pcmBuf = [];
    STATE.src = STATE.ctx.createMediaStreamSource(STATE.stream);
    const rate = STATE.ctx.sampleRate;

    if (STATE.ctx.audioWorklet) {
      const blob = new Blob([TR_WORKLET], { type: "application/javascript" });
      const url = URL.createObjectURL(blob);
      try {
        await STATE.ctx.audioWorklet.addModule(url);
        const node = new AudioWorkletNode(STATE.ctx, "aiw-tr-in");
        node.port.onmessage = (ev) => pushAudioFloat(ev.data, rate);
        STATE.node = node;
      } finally {
        URL.revokeObjectURL(url);
      }
    } else {
      const node = STATE.ctx.createScriptProcessor(2048, 1, 1);
      node.onaudioprocess = (ev) => pushAudioFloat(ev.inputBuffer.getChannelData(0), rate);
      STATE.node = node;
    }
    const zeroGain = STATE.ctx.createGain();
    zeroGain.gain.value = 0;
    STATE.sink = zeroGain;
    STATE.src.connect(STATE.node);
    STATE.node.connect(zeroGain);
    zeroGain.connect(STATE.ctx.destination);
  }

  function closeAudioGraph() {
    stopPlayback();
    try { STATE.node && STATE.node.disconnect(); } catch (e) { /* ok */ }
    try { STATE.src && STATE.src.disconnect(); } catch (e) { /* ok */ }
    try { STATE.sink && STATE.sink.disconnect(); } catch (e) { /* ok */ }
    if (STATE.stream) { STATE.stream.getTracks().forEach((t) => t.stop()); STATE.stream = null; }
    STATE.node = null; STATE.src = null; STATE.sink = null;
  }

  async function startSession() {
    if (STATE.running || STATE.connecting) return;
    persist();
    STATE.muted = false;
    STATE.connecting = true;
    setError("");
    setStatus("正在连接 Gemini 4 Live Translate…");
    renderControls();
    try {
      await openAudioGraph();
    } catch (e) {
      STATE.connecting = false;
      setError(e.message || String(e));
      setStatus("未开始");
      renderControls();
      return;
    }

    const ws = new WebSocket(wsUrl("/ws/live-translate"));
    STATE.ws = ws;
    ws.onopen = () => {
      sendWS({
        type: "start",
        mode: STATE.mode,
        target: effectiveTarget(),
        lang_a: effectiveLangA(),
        lang_b: effectiveLangB(),
        auto_bidir: isAutoBidir(),
        side: STATE.mode === "face_to_face" ? STATE.activeSide : "a",
        voice: STATE.voice,
        audio_out: STATE.audioOut,
        glossary: STATE.glossary,
        style: STATE.style,
      });
    };
    ws.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === "ready") {
        STATE.connecting = false;
        STATE.running = true;
        STATE.switching = false;
        STATE.echoGateOn = m.echo_gate !== false;
        STATE.seconds = 0;
        clearInterval(STATE.clockT);
        STATE.clockT = setInterval(() => { STATE.seconds += 1; updateClock(); }, 1000);
        clearInterval(STATE.pingT);
        STATE.pingT = setInterval(() => sendWS({ type: "ping" }), 15000);
        setStatus(STATE.inputKind === "tab" ? "🖥️ 标签页音频同传中" : "🎤 麦克风同传中");
        renderControls();
      } else if (m.type === "switched") {
        STATE.switching = false;
        setStatus(STATE.inputKind === "tab" ? "🖥️ 标签页音频同传中" : "🎤 麦克风同传中");
        renderControls();
      } else if (m.type === "audio") {
        playPCM24k(m.data);
      } else if (m.type === "speech_started") {
        stopPlayback();
      } else if (m.type === "source") {
        STATE.liveSide = m.side || STATE.activeSide;
        if (m.src_lang) STATE.liveSrcLang = m.src_lang;
        if (m.target) STATE.liveTargetLang = m.target;
        if (m.text) STATE.liveSource = m.text;
        renderStream();
      } else if (m.type === "translation") {
        STATE.liveSide = m.side || STATE.activeSide;
        if (m.src_lang) STATE.liveSrcLang = m.src_lang;
        if (m.target) STATE.liveTargetLang = m.target;
        if (m.text) STATE.liveTranslation = m.text;
        renderStream();
      } else if (m.type === "turn_complete") {
        if (m.side) STATE.liveSide = m.side;
        if (m.src_lang) STATE.liveSrcLang = m.src_lang;
        if (m.target) STATE.liveTargetLang = m.target;
        commitLive();
        renderStream();
      } else if (m.type === "saved") {
        toast(m.count ? `已保存 ${m.count} 条双语记录到小秘聊天` : "没有可保存的翻译内容");
      } else if (m.type === "error") {
        STATE.switching = false;
        setError(m.message || "翻译出错");
        renderControls();
      } else if (m.type === "ended") {
        stopSession();
      }
    };
    ws.onerror = () => {
      if (STATE.connecting || STATE.running) setError("实时翻译 WebSocket 连接失败");
    };
    ws.onclose = () => {
      if (STATE.ws === ws) stopSession();
    };
  }

  function stopSession(note) {
    clearInterval(STATE.clockT); STATE.clockT = null;
    clearInterval(STATE.pingT); STATE.pingT = null;
    const ws = STATE.ws; STATE.ws = null;
    if (ws && ws.readyState === 1) {
      try { ws.send(JSON.stringify({ type: "stop" })); } catch (e) { /* ok */ }
    }
    if (ws && ws.readyState < 2) { try { ws.close(); } catch (e) { /* ok */ } }
    closeAudioGraph();
    commitLive();
    STATE.running = false;
    STATE.connecting = false;
    STATE.switching = false;
    setStatus(note || "已停止");
    renderControls();
    renderStream();
  }

  function applySettings() {
    persist();
    if (!STATE.running) return;
    STATE.switching = true;
    stopPlayback();
    commitLive();
    setStatus("正在切换语言/设置…");
    renderControls();
    sendWS({
      type: "set_target",
      target: effectiveTarget(),
      lang_a: effectiveLangA(),
      lang_b: effectiveLangB(),
      auto_bidir: isAutoBidir(),
      side: STATE.mode === "face_to_face" ? STATE.activeSide : "a",
      voice: STATE.voice,
      audio_out: STATE.audioOut,
      glossary: STATE.glossary,
      style: STATE.style,
    });
  }

  function setStatus(s) { const el = document.getElementById("trStatus"); if (el) el.textContent = s; }
  function setError(s) {
    const el = document.getElementById("trErr");
    if (!el) return;
    el.textContent = s || "";
    el.hidden = !s;
  }
  function updateClock() {
    const el = document.getElementById("trClock");
    if (el) el.textContent = `${String(Math.floor(STATE.seconds / 60)).padStart(2, "0")}:${String(STATE.seconds % 60).padStart(2, "0")}`;
  }

  function renderControls() {
    const btn = document.getElementById("trMainBtn");
    if (btn) {
      btn.textContent = STATE.connecting ? "连接中…" : STATE.switching ? "切换中…" : STATE.running ? "⏹ 停止翻译" : "🎙️ 开始实时翻译";
      btn.className = "btn " + (STATE.running ? "danger" : "primary");
      btn.disabled = STATE.connecting;
    }
    const mute = document.getElementById("trMuteBtn");
    if (mute) {
      mute.textContent = STATE.muted ? "🔇 已静音" : "🎤 静音";
      mute.disabled = !STATE.running;
    }
    const aout = document.getElementById("trAudioOutBtn");
    if (aout) aout.textContent = STATE.audioOut ? "🔊 语音+字幕" : "💬 仅字幕";
    const f2fBar = document.getElementById("trF2fBar");
    const simBar = document.getElementById("trSimBar");
    if (f2fBar && simBar) {
      f2fBar.hidden = STATE.mode !== "face_to_face";
      simBar.hidden = STATE.mode === "face_to_face";
    }
    const simHint = document.getElementById("trSimHint");
    if (simHint) {
      simHint.textContent = isAutoBidir()
        ? `自动双向：说${langName(STATE.langA)}译${langName(STATE.langB)}，说${langName(STATE.langB)}译${langName(STATE.langA)}`
        : `单向听译：任意外语 → ${langName(STATE.langB)}`;
    }
    const btnA = document.getElementById("trSideA");
    const btnB = document.getElementById("trSideB");
    const btnAuto = document.getElementById("trF2fAuto");
    if (btnAuto) {
      btnAuto.textContent = STATE.f2fAuto ? "✨ 自动双向" : "手动切换";
      btnAuto.classList.toggle("primary", STATE.f2fAuto);
    }
    if (btnA && btnB) {
      btnA.textContent = `我说话（${langName(STATE.myLang)} → ${langName(STATE.peerLang)}）`;
      btnB.textContent = `对方说话（${langName(STATE.peerLang)} → ${langName(STATE.myLang)}）`;
      btnA.classList.toggle("primary", !STATE.f2fAuto && STATE.activeSide === "a");
      btnB.classList.toggle("primary", !STATE.f2fAuto && STATE.activeSide === "b");
    }
  }

  function dirChip(side, srcLang, target) {
    if (STATE.mode === "face_to_face") {
      return side === "a"
        ? `<span class="chip" style="background:rgba(36,126,245,.15);color:#247ef5">我</span>`
        : `<span class="chip" style="background:rgba(232,117,31,.15);color:#e8751f">对方</span>`;
    }
    if (srcLang && target) {
      const style = side === "b"
        ? "background:rgba(36,126,245,.15);color:#247ef5"
        : "background:rgba(240,160,48,.18);color:#c87618";
      return `<span class="chip" style="${style}">${esc(langName(srcLang))} → ${esc(langName(target))}</span>`;
    }
    return "";
  }

  function renderStream() {
    const box = document.getElementById("trStream");
    if (!box) return;
    const rows = STATE.turns.map((t) => {
      const tag = dirChip(t.side, t.src_lang, t.target);
      return `<div style="padding:10px 12px;border-radius:12px;background:var(--surface-2,rgba(128,128,128,.08));margin-bottom:8px">
        ${tag ? `<div style="margin-bottom:4px">${tag}</div>` : ""}
        ${t.source ? `<div class="muted small">${esc(t.source)}</div>` : ""}
        ${t.translation ? `<div style="font-size:16px;font-weight:600;margin-top:4px;line-height:1.45">${esc(t.translation)}</div>` : ""}
      </div>`;
    });
    if (STATE.liveSource || STATE.liveTranslation) {
      const tag = dirChip(STATE.liveSide, STATE.liveSrcLang, STATE.liveTargetLang || effectiveTarget());
      rows.push(`<div style="padding:10px 12px;border-radius:12px;background:rgba(240,160,48,.10);border:1px solid rgba(240,160,48,.45);margin-bottom:8px">
        <div style="margin-bottom:4px;display:flex;align-items:center;gap:6px">${tag}<span class="small" style="color:#c87618;font-weight:600">● 实时翻译中</span></div>
        ${STATE.liveSource ? `<div class="muted small">${esc(STATE.liveSource)}</div>` : ""}
        ${STATE.liveTranslation ? `<div style="font-size:16px;font-weight:600;margin-top:4px;line-height:1.45">${esc(STATE.liveTranslation)}</div>` : `<div class="muted small" style="margin-top:4px">正在翻译…</div>`}
      </div>`);
    }
    box.innerHTML = rows.join("") || `<div class="empty" style="padding:40px 12px">
      选择「🎤 麦克风」或「🖥️ 标签页/屏幕音频」，点击下方「开始实时翻译」。<br/>
      <span class="muted small">Gemini 4 Live Translate 默认启用原声克隆（保留说话人音色与语速），首句延迟 &lt; 2 秒。</span>
    </div>`;
    box.scrollTop = box.scrollHeight;
  }

  async function openLiveTranslate() {
    let st;
    try { st = await api("GET", "/api/translate/status"); }
    catch (e) { return toast("读取实时翻译状态失败：" + e.message); }
    if (!st.enabled) {
      return modal(`<div class="callnote"><h3>🌐 实时翻译未配置</h3><div class="muted">${esc(st.message || "请先配置 Gemini API Key")}</div>
        <div class="row gap" style="margin-top:12px"><button class="btn primary" onclick="closeOverlays();go('settings')">去设置</button><button class="btn" onclick="closeOverlays()">取消</button></div></div>`);
    }
    STATE.languages = st.languages || [];
    STATE.voices = st.voices || STATE.voices;

    const old = document.getElementById("liveTranslateOverlay");
    if (old) old.remove();

    const langOpts = (sel) => STATE.languages.map((l) => `<option value="${esc(l.code)}" ${l.code === sel ? "selected" : ""}>${esc(l.name)}（${esc(l.native)}）</option>`).join("");
    const voiceOpts = () => STATE.voices.slice(0, 12).map((v) => `<option value="${esc(v)}" ${v === STATE.voice ? "selected" : ""}>${v === "original" ? "原声克隆（推荐）" : esc(v)}</option>`).join("");

    const wrap = document.createElement("div");
    wrap.id = "liveTranslateOverlay";
    wrap.className = "tmodal-bg";
    wrap.innerHTML = `<div class="tmodal" role="dialog" aria-label="实时翻译" style="width:min(760px,95vw);max-height:92vh;display:flex;flex-direction:column">
      <div class="tmodal-h">
        <span>🌐 实时翻译 · <code>${esc(st.model || "gemini-4-live-translate")}</code></span>
        <div class="row gap" style="align-items:center">
          <span id="trStatus" class="muted small">未开始</span>
          <span id="trClock" class="muted small" style="font-variant-numeric:tabular-nums">00:00</span>
          <button type="button" class="tmodal-x" id="trCloseBtn" aria-label="关闭">✕</button>
        </div>
      </div>

      <div style="padding:10px 14px;border-bottom:1px solid var(--border,rgba(128,128,128,.2));display:flex;flex-direction:column;gap:8px">
        <div class="row gap wrap" style="align-items:center">
          <div class="row gap">
            <button type="button" class="btn sm ${STATE.mode === "simultaneous" ? "primary" : ""}" id="trModeSim">同声传译（听译）</button>
            <button type="button" class="btn sm ${STATE.mode === "face_to_face" ? "primary" : ""}" id="trModeF2f">面对面双语</button>
          </div>
          <label class="small" style="margin-left:auto">音源：
            <select id="trInputKind">
              <option value="mic" ${STATE.inputKind === "mic" ? "selected" : ""}>🎤 麦克风</option>
              <option value="tab" ${STATE.inputKind === "tab" ? "selected" : ""}>🖥️ 标签页/屏幕音频</option>
            </select>
          </label>
          <label class="small">音色：
            <select id="trVoice">${voiceOpts()}</select>
          </label>
          <button type="button" class="btn sm" id="trAudioOutBtn">${STATE.audioOut ? "🔊 语音+字幕" : "💬 仅字幕"}</button>
        </div>

        <div id="trSimBar" class="row gap wrap" style="align-items:center">
          <select id="trLangA"><option value="auto" ${STATE.langA === "auto" ? "selected" : ""}>任意外语（单向）</option>${langOpts(STATE.langA)}</select>
          <button type="button" class="btn sm" id="trSwapSim">⇄</button>
          <select id="trLangB">${langOpts(STATE.langB)}</select>
          <span id="trSimHint" class="small muted"></span>
        </div>

        <div id="trF2fBar" class="row gap wrap" style="align-items:center" hidden>
          <select id="trMyLang">${langOpts(STATE.myLang)}</select>
          <button type="button" class="btn sm" id="trSwapLang">⇄</button>
          <select id="trPeerLang">${langOpts(STATE.peerLang)}</select>
          <button type="button" class="btn sm primary" id="trF2fAuto">✨ 自动双向</button>
          <button type="button" class="btn sm" id="trSideA"></button>
          <button type="button" class="btn sm" id="trSideB"></button>
        </div>

        <details>
          <summary class="small muted" style="cursor:pointer">术语表与翻译风格（可选）</summary>
          <div style="display:flex;gap:8px;margin-top:6px;flex-wrap:wrap">
            <input id="trStyle" placeholder="风格（如：商务正式 / 日常口语）" value="${esc(STATE.style)}" style="flex:1;min-width:180px" />
            <input id="trGlossary" placeholder="专有名词/术语（如：Aiw, 球球, InstaBox）" value="${esc(STATE.glossary)}" style="flex:2;min-width:220px" />
            <button type="button" class="btn sm" id="trApplyGloss">应用</button>
          </div>
        </details>
        <div id="trErr" class="small" style="color:#d93025" hidden></div>
      </div>

      <div id="trStream" style="flex:1;overflow-y:auto;padding:12px 14px;min-height:240px;max-height:52vh"></div>

      <div style="padding:10px 14px;border-top:1px solid var(--border,rgba(128,128,128,.2));display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <button type="button" class="btn primary" id="trMainBtn">🎙️ 开始实时翻译</button>
        <button type="button" class="btn" id="trMuteBtn" disabled>🎤 静音</button>
        <button type="button" class="btn" id="trClearBtn">清空</button>
        <button type="button" class="btn" id="trCopyBtn" style="margin-left:auto">复制双语</button>
        <button type="button" class="btn" id="trSaveBtn">保存到聊天</button>
      </div>
    </div>`;

    document.body.appendChild(wrap);

    const closeAll = () => {
      stopSession();
      wrap.remove();
    };
    wrap.querySelector("#trCloseBtn").onclick = closeAll;
    wrap.querySelector("#trModeSim").onclick = () => {
      STATE.mode = "simultaneous";
      wrap.querySelector("#trModeSim").classList.add("primary");
      wrap.querySelector("#trModeF2f").classList.remove("primary");
      renderControls(); applySettings();
    };
    wrap.querySelector("#trModeF2f").onclick = () => {
      STATE.mode = "face_to_face";
      wrap.querySelector("#trModeF2f").classList.add("primary");
      wrap.querySelector("#trModeSim").classList.remove("primary");
      renderControls(); applySettings();
    };
    wrap.querySelector("#trInputKind").onchange = (e) => {
      const wasRunning = STATE.running;
      STATE.inputKind = e.target.value;
      if (wasRunning) { stopSession(); startSession(); }
    };
    wrap.querySelector("#trVoice").onchange = (e) => { STATE.voice = e.target.value; applySettings(); };
    wrap.querySelector("#trAudioOutBtn").onclick = () => {
      STATE.audioOut = !STATE.audioOut;
      if (!STATE.audioOut) stopPlayback();
      sendWS({ type: "audio_out", enabled: STATE.audioOut });
      renderControls();
    };
    wrap.querySelector("#trLangA").onchange = (e) => {
      STATE.langA = e.target.value;
      if (STATE.langA !== "auto" && STATE.langA === STATE.langB) {
        STATE.langB = STATE.langA === "zh-Hans" ? "en" : "zh-Hans";
        wrap.querySelector("#trLangB").value = STATE.langB;
      }
      renderControls(); applySettings();
    };
    wrap.querySelector("#trLangB").onchange = (e) => {
      STATE.langB = e.target.value;
      if (STATE.langA !== "auto" && STATE.langA === STATE.langB) {
        STATE.langA = STATE.langB === "zh-Hans" ? "en" : "zh-Hans";
        wrap.querySelector("#trLangA").value = STATE.langA;
      }
      renderControls(); applySettings();
    };
    wrap.querySelector("#trSwapSim").onclick = () => {
      if (STATE.langA === "auto") {
        STATE.langA = STATE.langB === "zh-Hans" ? "en" : "zh-Hans";
      } else {
        const t = STATE.langA; STATE.langA = STATE.langB; STATE.langB = t;
      }
      wrap.querySelector("#trLangA").value = STATE.langA;
      wrap.querySelector("#trLangB").value = STATE.langB;
      renderControls(); applySettings();
    };
    wrap.querySelector("#trMyLang").onchange = (e) => { STATE.myLang = e.target.value; renderControls(); applySettings(); };
    wrap.querySelector("#trPeerLang").onchange = (e) => { STATE.peerLang = e.target.value; renderControls(); applySettings(); };
    wrap.querySelector("#trSwapLang").onclick = () => {
      const t = STATE.myLang; STATE.myLang = STATE.peerLang; STATE.peerLang = t;
      wrap.querySelector("#trMyLang").value = STATE.myLang;
      wrap.querySelector("#trPeerLang").value = STATE.peerLang;
      renderControls(); applySettings();
    };
    wrap.querySelector("#trF2fAuto").onclick = () => {
      STATE.f2fAuto = !STATE.f2fAuto; renderControls();
      if (STATE.running) applySettings(); else if (STATE.f2fAuto) startSession();
    };
    wrap.querySelector("#trSideA").onclick = () => {
      STATE.f2fAuto = false; STATE.activeSide = "a"; renderControls();
      if (STATE.running) applySettings(); else startSession();
    };
    wrap.querySelector("#trSideB").onclick = () => {
      STATE.f2fAuto = false; STATE.activeSide = "b"; renderControls();
      if (STATE.running) applySettings(); else startSession();
    };
    wrap.querySelector("#trApplyGloss").onclick = () => {
      STATE.style = wrap.querySelector("#trStyle").value.trim();
      STATE.glossary = wrap.querySelector("#trGlossary").value.trim();
      applySettings();
      toast("已应用术语表与风格");
    };
    wrap.querySelector("#trMainBtn").onclick = () => { if (STATE.running) stopSession(); else startSession(); };
    wrap.querySelector("#trMuteBtn").onclick = () => {
      STATE.muted = !STATE.muted;
      sendWS({ type: "mute", muted: STATE.muted });
      renderControls();
    };
    wrap.querySelector("#trClearBtn").onclick = () => {
      STATE.turns = []; STATE.liveSource = ""; STATE.liveTranslation = ""; renderStream();
    };
    wrap.querySelector("#trCopyBtn").onclick = async () => {
      commitLive(); renderStream();
      if (!STATE.turns.length) return toast("还没有翻译内容");
      const txt = STATE.turns.map((t) => `${t.source ? "原文：" + t.source + "\n" : ""}译文：${t.translation}`).join("\n\n");
      try { await navigator.clipboard.writeText(txt); toast("已复制双语记录"); } catch (e) { toast("复制失败"); }
    };
    wrap.querySelector("#trSaveBtn").onclick = () => {
      commitLive(); renderStream();
      if (!STATE.turns.length) return toast("还没有可保存的翻译内容");
      if (STATE.running) {
        sendWS({ type: "save", items: STATE.turns });
      } else {
        toast("请先保持连接时保存，或点「复制双语」");
      }
    };

    renderControls();
    renderStream();
  }

  window.openLiveTranslate = openLiveTranslate;
})();
