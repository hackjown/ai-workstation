/* v3.9.31 视频通话 (omni realtime voice + video call, like 豆包): a full-screen call view over /ws/omni-call.
   Microphone -> AudioWorklet (ScriptProcessor where there is none) -> 16 kHz pcm16 chunks of 40 ms; camera -> canvas
   -> JPEG (quality 0.6, long edge ≤720) at most once a second and only when the picture changed (or every 5 s);
   the model's 24 kHz pcm16 plays through a scheduled AudioBuffer queue, cut at once on speech_started / 打断.
   echoCancellation is asked for in getUserMedia so the model does not hear itself. Server messages: ready (mode
   badge 实时 / 轮流), audio, transcript (live captions; speak=true -> read out with speechSynthesis), speech_started,
   tool, error, ended. The transcript is saved to the 小秘 chat by the server at hang-up.
   v3.9.36 (no mic audio from iPhone Safari): the AudioContext is created and resume()d synchronously inside the tap
   that opens the call (before any await - iOS forgets the user gesture after one), and reused; a silent buffer unlocks
   playback. If it is still not "running" (or iOS interrupts it later), a 「点一下开始声音」 overlay resumes it on the
   next tap; any tap in the call also resumes it. (v3.9.36 also had a mic level meter and a no-samples warning text;
   v3.9.38 removed both.) The downsampler keeps its
   fractional position across 128-sample worklet blocks so 48 kHz / 44.1 kHz both give exact 16 kHz. start says
   client "web"; mute / unmute is told to the server so a muted mic is not reported as broken.
   v3.9.37 (every answer cut off mid-sentence on a phone on speaker: its own playback reached the mic, Gemini's VAD
   took it for the user and sent interrupted): an echo gate (callEchoGate) sits between the downsampler and the socket.
   While the answer plays (and 300 ms after the queue drains) each 40 ms chunk goes out as zeros, unless the mic is
   clearly louder than the echo - RMS > max(0.06, 3 x the echo level measured during playback) for >= 200 ms - which is a
   real barge-in: then the held chunks and what follows go out as they are. echoCancellation is still asked for. The
   server's ready.echo_gate (setting 防回声 / omni_echo_gate) or localStorage aiw_call_echo_gate = "off" turns it off.
   After each answer a {"type":"client_audio","event":"turn"} report (echo level, threshold, gated seconds,
   barge-ins) goes to the server's 通话诊断 timeline.
   v3.9.38 (the user asked for no reminder texts on the call screen): no mic level meter, no mic warnings, no tool /
   ready / non-fatal error notes. Only an error that ends the call is shown (as the call closes), plus the minimal
   「点一下开始声音」 button, which a real tap needs (audio unlock, or rebuilding a mic that stopped delivering samples for
   6 s). The server's no_mic and the client's own mic checks are logged (console + client_audio to 通话诊断) only. Each
   client_audio report carries its own why (= its event). */
const CALL = { ws: null, ctx: null, mic: null, cam: null, node: null, src: null, sink: null, sources: new Set(), next: 0,
  muted: false, video: true, facing: "user", frameT: null, pingT: null, clockT: null, micT: null, t0: 0, ended: false,
  lastThumb: null, lastSent: 0, caps: { user: "", assistant: "" }, mode: "", wake: null, opening: false,
  samples: 0, lastSample: 0, lastVoice: 0, audioAt: 0, micStall: false, lastErr: "", gate: null, gateOn: true };

const CALL_MIC_STALL_MS = 6000;   // v3.9.38: no mic samples this long -> offer the tap (logged, no text)

const CALL_ECHO_HOLD_MS = 300;   // v3.9.37: the gate stays shut this long after the answer queue drains (room echo)

Object.assign(IC, {
  phone: "M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z",
  hangup: "M10.7 13.3a16 16 0 0 0 3.4 2.6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2v3a2 2 0 0 1-2.2 2A19.8 19.8 0 0 1 3.1 4.2 2 2 0 0 1 5.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L9 9.8M23 1 1 23",
  micoff: "M1 1l22 22M9 9v3a3 3 0 0 0 5.1 2.1M15 9.3V5a3 3 0 0 0-5.9-.6M17 16.9A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.1 1.2M12 19v3",
  camoff: "M1 1l22 22M21 21H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h3m3-3h6l2 3h4a2 2 0 0 1 2 2v9.3M14.1 14.1a3 3 0 1 1-4.2-4.2",
  flip: "M3 12a9 9 0 0 1 15-6.7L21 8M21 3v5h-5M21 12a9 9 0 0 1-15 6.7L3 16M3 21v-5h5",
});
document.querySelectorAll("#hsheet [data-hi], #callBtn [data-hi]").forEach((el) => { el.innerHTML = icon(el.dataset.hi); });

const CALL_WORKLET = `class P extends AudioWorkletProcessor{process(i){const c=i[0]&&i[0][0];if(c)this.port.postMessage(c.slice(0));return true}}registerProcessor("aiw-mic",P);`;

/* v3.9.36: must run synchronously inside a user tap (no await before it): creates / resumes the one AudioContext of
   the call and plays one silent sample, which is what lets iOS Safari run the mic worklet and play the answer. */
function callUnlockAudio() {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  if (!CALL.ctx || CALL.ctx.state === "closed") {
    try { CALL.ctx = new AC({ latencyHint: "interactive" }); } catch (e) { CALL.ctx = new AC(); }
    CALL.ctx.onstatechange = callCtxState;
  }
  const ctx = CALL.ctx;
  try { const p = ctx.resume(); if (p && p.catch) p.catch(() => {}); } catch (e) { /* old Safari */ }
  try {
    const b = ctx.createBuffer(1, 1, ctx.sampleRate); const s = ctx.createBufferSource();
    s.buffer = b; s.connect(ctx.destination); s.start(0);
  } catch (e) { /* nothing to unlock */ }
  return ctx;
}

function callCtxState() {   // iOS: "interrupted" (a phone call, Siri, another app's audio), "suspended" (no gesture)
  const ctx = CALL.ctx;
  if (!ctx || CALL.ended || ctx.onstatechange !== callCtxState) return;
  if (ctx.state === "running") { callAudioGate(false); return; }
  if (ctx.state === "closed") return;
  setTimeout(() => {   // try once on our own; iOS often lets an interrupted context resume after the interruption
    if (!CALL.ctx || CALL.ended || CALL.ctx.state === "running") return;
    try { CALL.ctx.resume().catch(() => {}); } catch (e) { /* no */ }
    setTimeout(() => { if (CALL.ctx && !CALL.ended && CALL.ctx.state !== "running") callAudioGate(true); }, 400);
  }, 300);
}

/* the tap-to-start-audio overlay: a real tap is what iOS needs to resume the context */
function callAudioGate(on) {   // v3.9.38: one minimal button, always the same words
  const v = $("callView"); if (!v) return;
  let g = $("callGate");
  if (!on) { if (g) g.remove(); return; }
  if (!g) {
    g = document.createElement("button"); g.id = "callGate"; g.className = "call-gate"; g.type = "button";
    g.onclick = (e) => { e.stopPropagation(); callGateTap(); };
    v.appendChild(g);
  }
  g.innerHTML = `${icon("mic")}<span>点一下开始声音</span>`;
}

function callGateTap() {
  const ctx = callUnlockAudio();   // synchronous, inside the tap
  if (!ctx) return;
  const stale = CALL.audioAt && Date.now() - Math.max(CALL.lastSample, CALL.audioAt) > CALL_MIC_STALL_MS;
  const dead = CALL.mic && CALL.mic.getAudioTracks().some((t) => t.readyState === "ended");
  if (CALL.mic && (stale || dead || !CALL.node)) {
    // the context runs but the mic delivers nothing: rebuild the graph on a fresh context made in this tap
    try { CALL.node && CALL.node.disconnect(); CALL.src && CALL.src.disconnect(); } catch (e) { /* gone */ }
    if (CALL.samples === 0 || stale) {
      try { ctx.onstatechange = null; ctx.close().catch(() => {}); } catch (e) { /* closed */ }
      CALL.ctx = null; callUnlockAudio();
    }
    CALL.sources.clear(); CALL.next = 0;   // the answer queue was timed on the old context
    const reopen = dead ? navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } })
      .then((m) => { CALL.mic = m; }) : Promise.resolve();
    reopen.then(() => callAudio()).catch((e) => callEnd("麦克风打不开：" + e.message));
  }
  setTimeout(() => { if (CALL.ctx && CALL.ctx.state === "running") callAudioGate(false); }, 250);
}

function callTapResume() {   // any tap in the call: resume a suspended / interrupted context
  if (CALL.ctx && CALL.ctx.state !== "running" && CALL.ctx.state !== "closed") callUnlockAudio();
}

/* v4.0.11: 通话方式选择卡片（语音通话 / 视频通话）；通话中仍可随时开关摄像头互切 */
function openCallPicker() {
  if (CALL.ws || CALL.opening) return;
  const old = document.querySelector(".tmodal-bg"); if (old) old.remove();
  const bg = document.createElement("div"); bg.className = "tmodal-bg";
  bg.innerHTML = `<div class="tmodal" role="dialog" aria-label="选择通话方式">
    <div class="tmodal-h"><span>选择通话方式</span><button type="button" class="tmodal-x" aria-label="取消">✕</button></div>
    <div class="tmodal-cards">
      <button type="button" class="tmodal-card" data-call="voice">
        <div class="tmodal-ic">🎙️</div>
        <div class="tmodal-t">语音通话</div>
        <div class="tmodal-d">实时聊天或语音操控 iPhone / 电脑，通话中可随时打开视频</div>
      </button>
      <button type="button" class="tmodal-card" data-call="video">
        <div class="tmodal-ic">📹</div>
        <div class="tmodal-t">视频通话</div>
        <div class="tmodal-d">开启摄像头和声音实时交流，通话中可随时切回语音</div>
      </button>
      <button type="button" class="tmodal-card" data-call="translate">
        <div class="tmodal-ic">🌐</div>
        <div class="tmodal-t">实时翻译（同声传译）</div>
        <div class="tmodal-d">Gemini 4 Live 原声克隆同传 · 支持麦克风、标签页音频和面对面双语</div>
      </button>
    </div>
  </div>`;
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  bg.onclick = (e) => { if (e.target === bg) close(); };
  bg.querySelector(".tmodal-x").onclick = close;
  bg.querySelector('[data-call="voice"]').onclick = () => { close(); openCall(false); };
  bg.querySelector('[data-call="video"]').onclick = () => { close(); openCall(true); };
  bg.querySelector('[data-call="translate"]').onclick = () => { close(); if (window.openLiveTranslate) window.openLiveTranslate(); };
  document.addEventListener("keydown", onKey);
  document.body.appendChild(bg);
}

async function openCall(video = true) {
  if (CALL.ws || CALL.opening) return;
  callUnlockAudio();   // v3.9.36: before the first await, while the tap still counts
  CALL.opening = true;
  let st;
  try { st = await api("GET", "/api/omni/status"); } catch (e) { CALL.opening = false; callDropCtx(); return toast("读不到通话设置：" + e.message); }
  CALL.opening = false;
  if (!st.enabled) {
    callDropCtx();
    return modal(`<div class="callnote"><h3>${icon("phone")} 视频通话还没开</h3><div class="muted">${esc(st.message || "先设置通话模型")}</div>
      <div class="row gap"><button class="btn primary" onclick="closeOverlays();go('settings');setTimeout(()=>{const el=document.getElementById('g-call');if(el)el.scrollIntoView({behavior:'smooth'})},400)">去设置</button><button class="btn" onclick="closeOverlays()">取消</button></div></div>`);
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) { callDropCtx(); return toast("这个浏览器不能用麦克风（需要 HTTPS 或 localhost）"); }
  CALL.video = video; CALL.ended = false; CALL.muted = false; CALL.gateOn = true; CALL.playEndAt = 0; CALL.facing = "user"; CALL.caps = { user: "", assistant: "" };
  Object.assign(CALL, { samples: 0, lastSample: 0, lastVoice: 0, audioAt: 0, micStall: false, lastErr: "" });
  callView(st);
  try {
    CALL.mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
  } catch (e) { callEnd("没有麦克风权限：" + (e.message || e.name)); return; }
  if (video) await callCamera(true);
  try { await callAudio(); } catch (e) { callEnd("麦克风打不开：" + e.message); return; }
  if (CALL.ended) return;
  CALL.mic.getAudioTracks().forEach((t) => { t.onended = () => { if (!CALL.ended) { callLog("mic track ended"); callAudioGate(true); } }; });
  CALL.micT = setInterval(callMicCheck, 1000);
  callConnect(st);
  try { CALL.wake = await navigator.wakeLock.request("screen"); } catch (e) { /* not supported */ }
}

function callDropCtx() {
  if (CALL.ctx && !CALL.ws) { try { CALL.ctx.onstatechange = null; CALL.ctx.close().catch(() => {}); } catch (e) { /* closed */ } CALL.ctx = null; }
}

function callView(st) {
  let el = $("callView");
  if (!el) { el = document.createElement("div"); el.id = "callView"; document.body.appendChild(el); }
  el.innerHTML = `<video id="callVideo" playsinline muted autoplay></video>
    <div class="call-orb" id="callOrb"><span class="mate" id="callMate" role="img" aria-label="球球"></span></div>
    <div class="call-top"><span class="call-badge" id="callBadge">连接中…</span><span class="call-clock" id="callClock">00:00</span><span class="call-badge" id="callWx" hidden></span></div>
    <section id="screenPanel" hidden aria-label="屏幕控制">
      <div class="screen-row"><span id="screenStatus" role="status"></span><button id="screenTeach">教学</button>
        <button id="screenStop">停止操作</button></div>
      <div id="screenPreview" hidden>
        <div id="screenPicture" hidden><img id="screenShot" alt="设备画面"/><span id="screenMark"></span></div>
        <p id="screenHint"></p><p id="screenDraft"></p>
        <div class="screen-row"><button id="screenDismiss">收起</button><button id="screenFill">确认填入，不发送</button></div>
      </div>
    </section>
    <div class="call-caps" id="callCaps" onclick="callInterrupt()" title="点一下打断"><div class="cap-u" id="capU"></div><div class="cap-a" id="capA">正在接通…</div></div>
    <div class="call-bar">
      <button class="cbtn" id="callMute" onclick="callMute()" aria-label="静音">${icon("mic")}</button>
      <button class="cbtn${CALL.video ? "" : " off"}" id="callCam" onclick="callCamToggle()" aria-label="摄像头">${icon(CALL.video ? "video" : "camoff")}</button>
      <button class="cbtn" id="callFlip" onclick="callFlip()" aria-label="切换前后摄像头" hidden>${icon("flip")}</button>
      <button class="cbtn end" onclick="callHangup()" aria-label="挂断">${icon("hangup")}</button>
    </div>`;
  el.classList.add("on");
  el.onpointerdown = callTapResume;   // v3.9.36
  document.body.classList.add("in-call");
  try { if (window.AiwMate && AiwMate.create) { CALL.mate = AiwMate.create($("callMate"), { eyeScale: 1.7 }); callMood("01"); } } catch (e) { CALL.mate = null; }
  CALL.t0 = Date.now();
  CALL.clockT = setInterval(() => { const s = Math.floor((Date.now() - CALL.t0) / 1000); const c = $("callClock"); if (c) c.textContent = `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`; }, 1000);
  if (navigator.mediaDevices.enumerateDevices) navigator.mediaDevices.enumerateDevices().then((d) => { if (d.filter((x) => x.kind === "videoinput").length > 1) { const b = $("callFlip"); if (b) b.hidden = false; } }).catch(() => {});
}

async function callCamera(on) {
  if (CALL.cam) { CALL.cam.getTracks().forEach((t) => t.stop()); CALL.cam = null; }
  clearInterval(CALL.frameT); CALL.frameT = null;
  const v = $("callVideo");
  if (!on) { if (v) v.srcObject = null; $("callView").classList.remove("cam"); return; }
  try {
    CALL.cam = await navigator.mediaDevices.getUserMedia({ video: { facingMode: CALL.facing, width: { ideal: 1280 }, height: { ideal: 720 } } });
  } catch (e) {   // v3.9.38: no note - the call goes on by voice, the button shows the camera is off
    callLog("camera failed: " + (e.message || e.name)); CALL.video = false;
    const b = $("callCam"); if (b) { b.innerHTML = icon("camoff"); b.classList.add("off"); }
    return;
  }
  v.srcObject = CALL.cam; v.classList.toggle("mirror", CALL.facing === "user");
  $("callView").classList.add("cam");
  CALL.lastThumb = null; CALL.lastSent = 0;
  CALL.frameT = setInterval(callFrame, 1000);
}

function callFrame() {
  const v = $("callVideo");
  if (!CALL.ws || CALL.ws.readyState !== 1 || !v || !v.videoWidth) return;
  // cheap change check on a 16x9 grey thumbnail: a still picture goes out every 5 s only
  const th = document.createElement("canvas"); th.width = 16; th.height = 9;
  const tc = th.getContext("2d"); tc.drawImage(v, 0, 0, 16, 9);
  const px = tc.getImageData(0, 0, 16, 9).data; const g = [];
  for (let i = 0; i < px.length; i += 4) g.push((px[i] + px[i + 1] + px[i + 2]) / 3);
  const diff = CALL.lastThumb ? g.reduce((s, x, i) => s + Math.abs(x - CALL.lastThumb[i]), 0) / g.length : 999;
  if (diff < 6 && Date.now() - CALL.lastSent < 5000) return;
  CALL.lastThumb = g;
  const k = Math.min(1, 720 / Math.max(v.videoWidth, v.videoHeight));
  const c = document.createElement("canvas"); c.width = Math.round(v.videoWidth * k); c.height = Math.round(v.videoHeight * k);
  c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
  c.toBlob((b) => {
    if (!b || !CALL.ws || CALL.ws.readyState !== 1) return;
    const r = new FileReader();
    r.onload = () => { const d = String(r.result).split(",")[1]; if (d && d.length < 250000) { CALL.ws.send(JSON.stringify({ type: "frame", data: d })); CALL.lastSent = Date.now(); } };
    r.readAsDataURL(b);
  }, "image/jpeg", 0.6);
}

/* v3.9.36: a downsampler to 16 kHz that keeps its fractional read position between calls, so 128-sample worklet
   blocks at 48 kHz (ratio 3) and 44.1 kHz (ratio 2.75625) lose nothing; chunks of 640 samples (40 ms) go to onChunk. */
function callDownsampler(rate, onChunk, size = 640) {
  const ratio = rate / 16000;
  let raw = new Float32Array(0), pos = 0, out = new Float32Array(size), k = 0;
  return (f32) => {
    const m = new Float32Array(raw.length + f32.length); m.set(raw); m.set(f32, raw.length); raw = m;
    while (pos + ratio <= raw.length) {
      const a = Math.floor(pos), b = Math.max(a + 1, Math.floor(pos + ratio)); let s = 0;
      for (let j = a; j < b; j++) s += raw[j];
      out[k++] = s / (b - a); pos += ratio;
      if (k === size) { onChunk(out); out = new Float32Array(size); k = 0; }
    }
    const used = Math.floor(pos); raw = raw.slice(used); pos -= used;
  };
}

/* v3.9.37 echo gate. feed(chunk, playing) -> the chunks to send now (Float32Array[]; [] = hold).
   Not playing (or gate off): the chunk as it is (plus any held chunks). Playing: the echo level is learned from the
   quiet chunks (fast during the first 300 ms of each answer); a chunk above thr = min(cap, max(floor, factor x echo))
   is held; once held chunks reach sustainMs it is a real barge-in: the held chunks and everything after go out as they
   are until it is quiet (below thr/2) for releaseMs or the answer stops. A loud run shorter than sustainMs, and every
   quiet chunk, goes out as zeros of the same length, so the stream keeps its timing. */
function callEchoGate(opt) {
  const o = Object.assign({ on: true, floor: 0.06, factor: 3, cap: 0.5, sustainMs: 200, warmMs: 300, releaseMs: 600, chunkMs: 40 }, opt || {});
  const st = { on: o.on !== false, echo: 0, thr: o.floor, gatedMs: 0, barges: 0, open: false, loudMs: 0, quietMs: 0, playMs: 0, held: [] };
  const zeros = (a) => a.map((c) => new Float32Array(c.length));
  const feed = (f32, playing) => {
    let sq = 0; for (let i = 0; i < f32.length; i++) sq += f32[i] * f32[i];
    const rms = Math.sqrt(sq / Math.max(1, f32.length));
    if (!st.on || !playing) {   // the answer is over: let everything through, a held start of speech included
      const out = st.held.concat([f32]);
      st.held = []; st.open = false; st.loudMs = 0; st.quietMs = 0; st.playMs = 0;
      return out;
    }
    st.playMs += o.chunkMs;
    st.thr = Math.min(o.cap, Math.max(o.floor, o.factor * st.echo));
    if (st.open) {   // barge-in in progress
      if (rms > st.thr * 0.5) st.quietMs = 0; else st.quietMs += o.chunkMs;
      if (st.quietMs < o.releaseMs) return [f32];
      st.open = false; st.loudMs = 0; st.quietMs = 0;
    }
    const warm = st.playMs <= o.warmMs;
    if (!warm && rms > st.thr) {
      st.held.push(f32); st.loudMs += o.chunkMs;
      if (st.loudMs >= o.sustainMs) {
        st.open = true; st.barges++; st.quietMs = 0;
        const out = st.held; st.held = []; st.loudMs = 0;
        return out;
      }
      return [];
    }
    st.echo += (rms - st.echo) * (warm ? 0.3 : 0.1);
    const out = zeros(st.held.concat([f32]));
    st.gatedMs += o.chunkMs * out.length; st.held = []; st.loudMs = 0;
    return out;
  };
  feed.stats = st;
  return feed;
}

function callPlaying() {   // v3.9.37: the model's answer is (or was a moment ago) coming out of the speaker
  const ctx = CALL.ctx;
  const q = ctx && CALL.sources.size ? (CALL.next - ctx.currentTime) * 1000 : -1e9;
  if (q > -CALL_ECHO_HOLD_MS) return true;
  if (window.speechSynthesis && speechSynthesis.speaking) return true;
  return Date.now() - (CALL.playEndAt || 0) < CALL_ECHO_HOLD_MS;
}

function callGateSend(f32) {   // downsampler -> echo gate -> socket
  if (!CALL.gate) { callSendPcm(f32); return; }
  for (const c of CALL.gate(f32, callPlaying())) callSendPcm(c);
}

function callGateReport(event, why) {   // v3.9.38: why is this report's own reason
  const g = CALL.gate && CALL.gate.stats;
  if (!CALL.ws || CALL.ws.readyState !== 1) return;
  const r = { type: "client_audio", event, why: why || event, gate: !!(g && g.on), rate: CALL.ctx ? CALL.ctx.sampleRate : 0 };
  if (g) Object.assign(r, { echo: +g.echo.toFixed(4), thr: +g.thr.toFixed(4), gated_s: +(g.gatedMs / 1000).toFixed(1), barges: g.barges });
  try { CALL.ws.send(JSON.stringify(r)); } catch (e) { /* closed */ }
}

async function callAudio() {
  const ctx = CALL.ctx && CALL.ctx.state !== "closed" ? CALL.ctx : callUnlockAudio();
  if (!ctx) throw new Error("这个浏览器没有 Web Audio");
  CALL.ctx = ctx;
  // resume() can stay pending forever on iOS without a gesture: never wait on it for long
  if (ctx.state !== "running") await Promise.race([ctx.resume().catch(() => {}), new Promise((r) => setTimeout(r, 600))]);
  CALL.src = ctx.createMediaStreamSource(CALL.mic);
  const push = callDownsampler(ctx.sampleRate, callGateSend);
  let gateOff = false; try { gateOff = localStorage.getItem("aiw_call_echo_gate") === "off"; } catch (e) { /* private mode */ }
  CALL.gate = callEchoGate({ on: CALL.gateOn && !gateOff });
  const feed = (f32) => {   // "are samples arriving at all" (v3.9.38: no level meter)
    const now = Date.now(); CALL.samples += f32.length; CALL.lastSample = now;
    let pk = 0; for (let i = 0; i < f32.length; i++) { const v = f32[i]; if (v > pk) pk = v; else if (-v > pk) pk = -v; }
    if (pk > 1e-4) CALL.lastVoice = now;
    push(f32);
  };
  if (ctx.audioWorklet && window.AudioWorkletNode) {
    const url = URL.createObjectURL(new Blob([CALL_WORKLET], { type: "application/javascript" }));
    try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
    CALL.node = new AudioWorkletNode(ctx, "aiw-mic", { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1, channelCountMode: "explicit" });
    CALL.node.port.onmessage = (e) => feed(e.data);
  } else {
    CALL.node = ctx.createScriptProcessor(2048, 1, 1);
    CALL.node.onaudioprocess = (e) => feed(e.inputBuffer.getChannelData(0));
  }
  CALL.sink = ctx.createGain(); CALL.sink.gain.value = 0;   // keep the graph pulling without playing the mic back
  CALL.src.connect(CALL.node); CALL.node.connect(CALL.sink); CALL.sink.connect(ctx.destination);
  CALL.audioAt = Date.now();
  if (ctx.state !== "running") callAudioGate(true);
}

function callLog(msg) {   // v3.9.38: what used to be a note on screen - console only (the server keeps its own diag)
  try { console.info("[aiw call] " + msg); } catch (e) { /* no console */ }
}

function callMicCheck() {   // every second: samples stopped (or never came) for 6 s -> log it and offer the tap, no text
  if (CALL.ended || !CALL.audioAt || CALL.muted) return;
  const stall = Date.now() - Math.max(CALL.lastSample, CALL.audioAt) > CALL_MIC_STALL_MS;
  if (stall && !CALL.micStall) {
    CALL.micStall = true; callLog("no mic samples for 6 s"); callGateReport("mic", "no mic samples 6s");
    callAudioGate(true);   // a real tap is what rebuilds the graph on iOS
  } else if (!stall && CALL.micStall) {
    CALL.micStall = false; callGateReport("mic", "mic samples back");
    if (CALL.ctx && CALL.ctx.state === "running") callAudioGate(false);
  }
}

function callSendPcm(f32) {
  if (CALL.muted || !CALL.ws || CALL.ws.readyState !== 1) return;
  const b = new Uint8Array(f32.length * 2); const dv = new DataView(b.buffer);
  for (let i = 0; i < f32.length; i++) { const s = Math.max(-1, Math.min(1, f32[i])); dv.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true); }
  let bin = ""; for (let i = 0; i < b.length; i++) bin += String.fromCharCode(b[i]);
  CALL.ws.send(JSON.stringify({ type: "audio", data: btoa(bin) }));
}

function callConnect(st) {
  const ws = new WebSocket(wsUrl("/ws/omni-call"));
  CALL.ws = ws;
  ws.onopen = () => {
    let tz = "";
    try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (_) {}
    ws.send(JSON.stringify({ type: "start", video: CALL.video, client: "web", tz, ua: String(navigator.userAgent || "").slice(0, 160) }));
    if (CALL.muted) ws.send(JSON.stringify({ type: "mute", on: true }));
    CALL.pingT = setInterval(() => { if (ws.readyState === 1) ws.send(JSON.stringify({ type: "ping" })); }, 10000);
  };
  ws.onmessage = (ev) => { let m; try { m = JSON.parse(ev.data); } catch (e) { return; } callOn(m); };
  ws.onclose = () => { if (!CALL.ended) callEnd(CALL.mode ? "" : "通话没接通"); };
}

/* v4.0.17 the call's 球球 follows the call: 01 接通中, 02 聆听, 31 听你说, 30 思考, 32 办事, 39 说话, 34 出错 (mate-map ids) */
function callMood(id) {
  if (!CALL.mate || CALL.moodId === id) return;
  CALL.moodId = id;
  try { CALL.mate.set(id); } catch (e) { /* the face is decoration */ }
}

function callOn(m) {
  if (m.type === "ready") {
    callMood("02");
    CALL.mode = m.mode;
    if (m.screen_control) callScreenState({ state: "ready" });
    if (m.echo_gate === false) { CALL.gateOn = false; if (CALL.gate) CALL.gate.stats.on = false; }   // v3.9.37 防回声 off
    callGateReport("start", "start");
    $("callBadge").textContent = ({ realtime: "实时", gemini: "Gemini" }[m.mode] || "轮流") + " · " + (m.model || "");
    if (m.note) callLog("ready note: " + m.note);   // v3.9.38: not on screen (it is in 通话诊断)
    $("capA").textContent = "已接通，说话吧";
  } else if (m.type === "audio") {
    callPlay(m.data);
  } else if (m.type === "speech_started") {
    callStopPlayback();
  } else if (m.type === "transcript") {
    if (m.role === "user") { CALL.caps.user = m.text; $("capU").textContent = m.text; if (m.final) $("capA").textContent = ""; callMood(m.final ? "30" : "31"); }
    else { CALL.caps.assistant = m.text; $("capA").textContent = m.text; if (m.final && m.speak) callSpeak(m.text); }
  } else if (m.type === "screen_state") {
    callScreenState(m);
  } else if (m.type === "tool") {
    callLog(`tool ${m.name} ${m.status}${m.text ? ": " + m.text : ""}`);   // v3.9.38: no toast during the call
    if (m.status === "running" && !CALL.sources.size) callMood("32");
  } else if (m.type === "error") {
    // v3.9.38: only an error that ends the call is shown - before ready / disabled at once, otherwise when "ended"
    // arrives; no_mic and the rest are logged (the server keeps them in 通话诊断)
    callLog(`error ${m.code || ""} ${m.message || ""}`);
    if (m.code === "no_mic") {   // the server heard nothing from us: only the audio unlock may need a tap
      if (CALL.ctx && CALL.ctx.state !== "running") callAudioGate(true);
    } else if (!CALL.mode || m.code === "disabled") callEnd(m.message || "通话没接通");
    else CALL.lastErr = m.message || "";
    if (m.code !== "no_mic") callMood("34");
  } else if (m.type === "wechat_chat") {   // v4.0.19 微信陪聊模式: 「陪聊中：张三」 while it runs
    const b = $("callWx");
    if (b) {
      const on = m.state === "active" || m.state === "paused";
      b.hidden = !on;
      b.textContent = on ? (m.state === "paused" ? "陪聊暂停：" : "陪聊中：") + (m.contact || "") : "";
    }
    callLog(`wechat_chat ${m.state} ${m.contact || ""} ${m.paused || ""}`);
  } else if (m.type === "ended") {
    const r = m.reason || "";
    callEnd(r !== "hangup" && r !== "disconnect" ? CALL.lastErr : "");
  }
}

function callPlay(b64) {
  const ctx = CALL.ctx; if (!ctx) return;
  const bin = atob(b64); const n = bin.length >> 1; if (!n) return;
  const buf = ctx.createBuffer(1, n, 24000); const ch = buf.getChannelData(0);
  for (let i = 0; i < n; i++) { let v = bin.charCodeAt(i * 2) | (bin.charCodeAt(i * 2 + 1) << 8); if (v >= 0x8000) v -= 0x10000; ch[i] = v / 0x8000; }
  const s = ctx.createBufferSource(); s.buffer = buf; s.connect(ctx.destination);
  const at = Math.max(ctx.currentTime + 0.04, CALL.next);
  s.start(at); CALL.next = at + buf.duration;
  CALL.sources.add(s);
  s.onended = () => {
    CALL.sources.delete(s);
    if (!CALL.sources.size) { CALL.playEndAt = Date.now(); $("callView")?.classList.remove("talking"); callGateReport("turn", "turn"); callMood("02"); }
  };
  $("callView").classList.add("talking");
  callMood("39");
}

function callStopPlayback() {
  CALL.sources.forEach((s) => { try { s.stop(); } catch (e) { /* already stopped */ } });
  const was = CALL.sources.size > 0;
  CALL.sources.clear(); CALL.next = 0;
  if (was) CALL.playEndAt = Date.now();   // v3.9.37: the room still rings for a moment - the gate holds 300 ms more
  if (window.speechSynthesis) speechSynthesis.cancel();
  $("callView")?.classList.remove("talking");
  callMood("31");   // barge-in: the user is talking
}

function callSpeak(text) {   // the model gave no audio for this answer (text-only model, no 朗读模型): the browser reads it
  if (!window.speechSynthesis || !text) return;
  const u = new SpeechSynthesisUtterance(text); u.lang = "zh-CN"; u.rate = 1.05;
  speechSynthesis.speak(u);
}

function callInterrupt() {
  callStopPlayback();
  if (CALL.ws && CALL.ws.readyState === 1) CALL.ws.send(JSON.stringify({ type: "interrupt" }));
}

function callMute() {
  CALL.muted = !CALL.muted;
  const b = $("callMute"); b.innerHTML = icon(CALL.muted ? "micoff" : "mic"); b.classList.toggle("off", CALL.muted);
  if (CALL.ws && CALL.ws.readyState === 1) CALL.ws.send(JSON.stringify({ type: "mute", on: CALL.muted }));
  if (!CALL.muted) CALL.audioAt = Date.now();   // fresh 6 s before the mic stall check
}

async function callCamToggle() {
  CALL.video = !CALL.video;
  const b = $("callCam"); b.innerHTML = icon(CALL.video ? "video" : "camoff"); b.classList.toggle("off", !CALL.video);
  await callCamera(CALL.video);
  if (CALL.ws && CALL.ws.readyState === 1) CALL.ws.send(JSON.stringify({ type: "video", on: CALL.video }));
}

async function callFlip() {
  CALL.facing = CALL.facing === "user" ? "environment" : "user";
  if (CALL.video) await callCamera(true);
}

function callScreenState(m) {
  const device = id => ({ mac: "Mac", iphone: "iPhone" }[id] || "");
  const send = action => {
    if (CALL.ws && CALL.ws.readyState === 1) {
      CALL.ws.send(JSON.stringify({type:"screen_command", action, enabled:!m.teaching, token:m.token}));
      if (action === "stop") $("screenStatus").textContent = "停止中…";
      if (action === "fill") $("screenFill").disabled = true;
    }
  };
  $("screenPanel").hidden = false;
  const status = {confirm:"待口头确认", paused:"已暂停", stopped:"已停止", filled:"已输入，请核对",
    expired:"未确认填入，请重看", transfer:"跨端填入"}[m.state] || (m.teaching ? "只读教学" : "屏幕控制");
  $("screenStatus").textContent = [device(m.device), status].filter(Boolean).join(" · ");
  $("screenTeach").textContent = m.teaching ? "退出教学" : "教学";
  $("screenTeach").onclick = () => send("teaching");
  $("screenStop").onclick = () => send("stop");
  const transfer = m.state === "transfer", guide = m.state === "guide";
  $("screenPreview").hidden = !transfer && !guide;
  $("screenPicture").hidden = !guide;
  $("screenShot").removeAttribute("src");
  if (guide) {
    $("screenShot").src = "data:image/jpeg;base64," + m.jpeg;
    $("screenMark").style.left = (m.nx / 10) + "%";
    $("screenMark").style.top = (m.ny / 10) + "%";
  }
  $("screenHint").textContent = transfer ? [device(m.target), m.app, m.field].join(" · ") : m.hint || "";
  $("screenDraft").textContent = transfer ? m.text : "";
  $("screenDismiss").textContent = transfer ? "取消" : "收起";
  $("screenDismiss").onclick = () => send("dismiss");
  $("screenFill").hidden = !transfer;
  $("screenFill").disabled = false;
  $("screenFill").onclick = () => send("fill");
}

function callHangup() {
  if (CALL.ws && CALL.ws.readyState === 1) {
    CALL.ws.send(JSON.stringify({ type: "hangup" }));
    setTimeout(() => { if (!CALL.ended) callEnd(); }, 2500);   // the server answers "ended" after saving the transcript
  } else callEnd();
}

function callEnd(msg) {
  if (CALL.ended) return;
  CALL.ended = true;
  callStopPlayback();
  [CALL.frameT, CALL.pingT, CALL.clockT, CALL.micT].forEach((t) => clearInterval(t));
  [CALL.mic, CALL.cam].forEach((s) => s && s.getTracks().forEach((t) => t.stop()));
  try { CALL.node && CALL.node.disconnect(); CALL.src && CALL.src.disconnect(); } catch (e) { /* gone */ }
  if (CALL.ctx) { CALL.ctx.onstatechange = null; CALL.ctx.close().catch(() => {}); }
  if (CALL.ws && CALL.ws.readyState <= 1) CALL.ws.close();
  if (CALL.wake) CALL.wake.release().catch(() => {});
  try { CALL.mate && CALL.mate.destroy(); } catch (e) { /* gone */ }
  CALL.mate = null; CALL.moodId = "";
  Object.assign(CALL, { ws: null, ctx: null, mic: null, cam: null, node: null, src: null, sink: null, wake: null, mode: "", micT: null, audioAt: 0 });
  const el = $("callView"); if (el) { el.classList.remove("on", "cam", "talking"); el.innerHTML = ""; el.onpointerdown = null; }
  document.body.classList.remove("in-call");
  if (msg) toast(msg);
}
