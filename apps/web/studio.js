/* v3.9.50 视频工作台 (v4.0.34: 故事看板 per clip, layout fixed, iOS embed) (loaded after app.js + ui.js).
   A 复刻视频 deliverable (复刻_<名>.json / .md) -> slots (主角/配角/群像/场景: prompt + the user's reference photos ->
   「生成」 = 生图接口, e.g. Nano Banana 3 via flow2api) -> segments (one 3-15 s clip each: prompt with @图片N + up to 3
   slot pictures -> 「生成视频」 = 生视频接口, e.g. Omni 1.2 Flash). Also empty projects for standalone clips.
   Also: every .mp4/.mov/.webm file card gets an inline player, and 复刻_*.json/.md cards a 「在视频工作台打开」 button. */
"use strict";
(function () {
  const Q = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ROLES = [["lead", "主角"], ["supporting", "配角"], ["group", "群像"], ["scene", "场景"], ["prop", "道具"], ["character", "人物"]];
  const ASPECTS = ["16:9", "9:16", "3:4", "4:3", "1:1"];
  const STATUS = { idle: "", queued: "排队中（一次只生成一段）", running: "生成中…通常 1–5 分钟", done: "已生成", failed: "失败" };
  let CUR = null, POLL = null;
  const BOARD = "看板";
  // v4.0.34: inside the iOS app (WKWebView, ?embed=ios) 关闭 and 下载 go to the app (window.webkit.messageHandlers.studio)
  const NATIVE = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.studio;
  const toApp = (m) => { try { NATIVE.postMessage(m); return true; } catch (e) { return false; } };

  // v4.0.37 restyled on the AIW tokens (ui.css: --bg/--panel/--line/--acc, mono meta, near-square corners). In the
  // iOS app the page is the studio alone: the app shell is hidden, the body never scrolls sideways, inputs are 16 px
  // (WKWebView zooms into smaller ones, and the zoomed page then slides left and right) and pinch zoom is off.
  const EMBED = /[?&]embed=ios\b/.test(location.search) || !!NATIVE;
  if (EMBED) {
    document.documentElement.classList.add("stu-embed");
    const vp = document.querySelector('meta[name="viewport"]');
    if (vp) vp.setAttribute("content", "width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover");
  }
  const st = document.createElement("style");
  st.textContent = `
  .stu-ov{position:fixed;inset:0;z-index:60;background:var(--bg);color:var(--text);overflow-x:hidden;overflow-y:auto;
    -webkit-overflow-scrolling:touch;overscroll-behavior:contain;font:14px/1.55 var(--sans,inherit)}
  /* v4.0.39 tap a picture: it opens full screen over the studio (no new window); pinch / double-tap / wheel zoom */
  .stu-zoom{position:fixed;inset:0;z-index:80;background:rgba(0,0,0,.92);display:flex;align-items:center;justify-content:center;
    overflow:hidden;touch-action:none;user-select:none;-webkit-user-select:none}
  .stu-zoom img{max-width:100vw;max-height:100vh;object-fit:contain;transform-origin:0 0;will-change:transform;-webkit-user-drag:none}
  .stu-zoom .x{position:absolute;top:calc(12px + env(safe-area-inset-top,0px));right:14px;z-index:2;width:38px;height:38px;border-radius:50%;
    border:0;background:rgba(255,255,255,.16);color:#fff;font-size:22px;line-height:38px;text-align:center;cursor:pointer}
  .stu-zoom .h{position:absolute;bottom:calc(14px + env(safe-area-inset-bottom,0px));left:0;right:0;text-align:center;color:rgba(255,255,255,.55);font-size:12px}
  .stu-ov img[onclick]{cursor:zoom-in}
  .stu-ov *{box-sizing:border-box;min-width:0}
  .stu-ov img,.stu-ov video{max-width:100%;display:block}
  html.stu-embed,html.stu-embed body{overflow:hidden!important;position:fixed;inset:0;width:100%;height:100%;overscroll-behavior:none}
  html.stu-embed body>*:not(#stuOv):not(#stuZoom):not(.toast):not(#toast){display:none!important}
  html.stu-embed .stu-ov{touch-action:pan-y}
  html.stu-embed .stu-hide-embed{display:none!important}

  /* top bar: like the app's #top */
  .stu-top{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:10px;padding:calc(10px + env(safe-area-inset-top,0px)) 20px 10px;
    background:var(--glass,var(--bg));backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
  html.stu-embed .stu-top{padding-top:10px}
  .stu-top .tt{flex:1;display:flex;flex-direction:column;min-width:0}
  .stu-top .tt b{font-size:16px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .stu-top .tt span{font:500 12px var(--mono);color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .stu-top .acts{display:flex;gap:6px;flex:none}
  .stu-body{max-width:1240px;margin:0 auto;padding:18px 20px 96px;display:flex;flex-direction:column;gap:16px}

  .stu-ov .stu-stats{display:flex;flex-wrap:wrap;gap:6px}
  .stu-ov .stu-stats .chip{white-space:nowrap}
  .stu-tabs{display:flex;gap:6px;position:sticky;top:61px;z-index:4;background:var(--bg);padding:6px 0}
  html.stu-embed .stu-tabs{top:57px}
  .stu-tabs button{flex:none;display:inline-flex;align-items:center;gap:8px;padding:7px 14px;border-radius:var(--r-sm);border:1px solid var(--line2);
    background:transparent;color:var(--mute);font:600 13px var(--sans);cursor:pointer}
  .stu-tabs button i{font:600 12px var(--mono);font-style:normal;color:var(--dim)}
  .stu-tabs button.on{background:var(--text);color:var(--bg);border-color:var(--text)}
  .stu-tabs button.on i{color:var(--bg);opacity:.7}

  .stu-sec{display:flex;flex-direction:column;gap:12px}
  .stu-sh{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;flex-wrap:wrap}
  .stu-sh h3{margin:0;font-size:16px;font-weight:700}
  .stu-sh h3 em{font:600 12px var(--mono);font-style:normal;color:var(--acc);margin-right:8px}
  .stu-sh p{margin:4px 0 0;color:var(--mute);font-size:12px;line-height:18px;max-width:760px}
  .stu-note{font-size:12px;line-height:18px;color:var(--mute)}
  .stu-meta{font:500 12px/18px var(--mono);color:var(--dim);word-break:break-all}
  .stu-warn{padding:10px 12px;border-radius:var(--r-md);background:var(--badBg);border:1px solid var(--badLine);color:var(--bad);font-size:13px}
  .stu-tip{font-size:12px;line-height:18px;padding:8px 10px;border-radius:var(--r-md);background:var(--accBg);border:1px solid var(--accLine);color:var(--text)}
  .stu-err{font-size:12px;color:var(--bad);white-space:pre-wrap;word-break:break-all;background:var(--badBg);border:1px solid var(--badLine);border-radius:var(--r-md);padding:7px 10px}
  .stu-lbl{font:600 12px var(--mono);color:var(--dim);letter-spacing:.02em;text-transform:uppercase;display:flex;align-items:center;gap:8px}
  .stu-lbl::after{content:"";flex:1;height:1px;background:var(--line)}

  .stu-ov input:not([type=checkbox]):not([type=radio]),.stu-ov select,.stu-ov textarea{width:100%;min-height:36px;padding:6px 10px;font-size:14px;border-radius:var(--r-input)}
  .stu-ov select{padding-right:30px;text-overflow:ellipsis}
  .stu-ov textarea{min-height:96px;line-height:1.55;padding:10px 12px;resize:vertical}
  .stu-ov .btn{white-space:nowrap}
  .stu-ov .btn.ic{width:32px;padding:0;flex:none}
  .stu-bar{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .stu-bar label.fl{cursor:pointer}
  .stu-bar label.fl input{display:none}

  /* ① slots */
  .stu-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
  .stu-slot{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);display:flex;flex-direction:column;overflow:hidden}
  .stu-slot .pic{position:relative;background:var(--panel2);border-bottom:1px solid var(--line)}
  .stu-slot .pic img,.stu-slot .pic .e{width:100%;aspect-ratio:4/3;object-fit:contain;cursor:zoom-in}
  .stu-slot .pic .e{display:flex;align-items:center;justify-content:center;gap:8px;color:var(--dim);font-size:12px;padding:12px;text-align:center;cursor:default}
  .stu-slot .pic .tag{position:absolute;top:8px;left:8px}
  .stu-slot .pic .del{position:absolute;top:8px;right:8px;background:var(--glass)}
  .stu-slot .in{padding:12px;display:flex;flex-direction:column;gap:8px}
  .stu-slot .r2{display:grid;grid-template-columns:minmax(0,1fr) 84px 76px;gap:6px}
  .stu-ov .stu-slot textarea{min-height:76px;font-size:13px}
  .stu-th{display:flex;gap:6px;flex-wrap:wrap}
  .stu-th .t{position:relative}
  .stu-th img{width:44px;height:44px;object-fit:cover;border-radius:var(--r-sm);cursor:pointer;border:1px solid var(--line2)}
  .stu-th img.on{border:2px solid var(--acc)}
  .stu-th .x{position:absolute;top:-6px;right:-6px;width:18px;height:18px;border-radius:9px;border:1px solid var(--line2);background:var(--panel);color:var(--text);font-size:12px;line-height:16px;padding:0;cursor:pointer}
  .stu-slot .gen{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px}
  .stu-slot .gen .btn{min-height:36px}

  /* ② clips */
  .stu-segs{display:flex;flex-direction:column;gap:16px}
  .stu-seg{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);overflow:hidden}
  .stu-seg>.hd{display:flex;gap:8px;align-items:center;padding:10px 14px;border-bottom:1px solid var(--line);background:var(--panel3,var(--panel))}
  .stu-seg>.hd .no{font:700 12px var(--mono);color:var(--acc);flex:none}
  .stu-ov .stu-seg>.hd input.ttl{flex:1;font-weight:600;border-color:transparent;background:transparent;padding-left:4px}
  .stu-ov .stu-seg>.hd input.ttl:hover,.stu-ov .stu-seg>.hd input.ttl:focus{border-color:var(--line2);background:var(--bg)}
  .stu-ov .stu-seg>.hd input.sec{width:64px;flex:none}
  .stu-ov .stu-seg>.hd select{width:auto;flex:none}
  .stu-seg>.hd .u{color:var(--mute);font-size:13px;flex:none}
  .stu-seg>.bd{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);gap:0}
  .stu-seg .col{display:flex;flex-direction:column;gap:10px;padding:14px;min-width:0}
  .stu-seg .col+.col{border-left:1px solid var(--line);background:var(--bg)}
  .stu-ov .stu-seg textarea{min-height:150px;font-size:13px}

  .stu-flow{display:grid;grid-template-columns:minmax(0,1fr) 14px minmax(0,1fr) 14px minmax(0,1fr);align-items:start;gap:4px}
  .stu-flow .ar{align-self:center;margin-top:-60px;text-align:center;color:var(--dim);font:600 12px var(--mono)}
  .stu-flow .c{border:1px solid var(--line);border-radius:var(--r-md);padding:6px;display:flex;flex-direction:column;gap:6px;background:var(--bg)}
  .stu-flow .c.on{border-color:var(--accLine)}
  .stu-flow .c img,.stu-flow .c .e{width:100%;aspect-ratio:1;object-fit:cover;border-radius:var(--r-sm);background:var(--panel2);cursor:zoom-in}
  .stu-flow .c .e{display:flex;align-items:center;justify-content:center;font-size:12px;color:var(--dim);text-align:center;padding:6px;cursor:default}
  .stu-flow .c .n{font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--mute)}
  .stu-flow .c .n b{font:700 12px var(--mono);color:var(--acc);margin-right:4px}
  .stu-ov .stu-flow select.msel{font-size:12px;min-height:30px;padding:3px 24px 3px 8px;background-position:right 6px center}
  .stu-flow .c .btn{width:100%;min-height:30px;padding:4px 6px;font-size:12px}
  .stu-pick{display:grid;grid-template-columns:auto minmax(0,1fr) auto minmax(0,1fr);gap:6px 8px;align-items:center;font-size:12px;color:var(--mute)}
  .stu-ov details.man>summary{cursor:pointer;font-size:12px;color:var(--mute)}
  .stu-ov .stu-refs{display:flex;flex-wrap:wrap;gap:8px 14px;margin-top:8px}
  .stu-ov .stu-refs label{display:inline-flex;align-items:center;gap:6px;margin:0;font-size:13px;cursor:pointer}

  .stu-src{width:100%;max-height:260px;background:#000;border-radius:var(--r-md);display:block}
  .stu-board{width:100%;aspect-ratio:16/9;object-fit:contain;background:var(--panel2);border:1px solid var(--line);border-radius:var(--r-md);cursor:zoom-in}
  .stu-ph{width:100%;aspect-ratio:16/9;border-radius:var(--r-md);border:1px dashed var(--line2);display:flex;align-items:center;justify-content:center;gap:8px;font-size:12px;color:var(--dim);text-align:center;padding:12px}
  .stu-ph.v{aspect-ratio:auto;min-height:120px}
  .stu-seg video,.stu-vid video{width:100%;max-height:560px;border-radius:var(--r-md);background:#000;border:1px solid var(--line)}
  .stu-go{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .stu-go .btn.primary{min-height:40px;padding:8px 18px}

  .stu-imgpick{display:grid;grid-template-columns:minmax(0,320px) minmax(0,320px);gap:8px}
  @media (max-width:600px){.stu-imgpick{grid-template-columns:minmax(0,1fr)}}
  .stu-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:10px}
  .stu-list a{display:flex;flex-direction:column;gap:4px;padding:14px 16px;border-radius:var(--r-lg);border:1px solid var(--line);background:var(--panel);cursor:pointer;text-decoration:none}
  .stu-list a:hover{border-color:var(--accLine)}
  .stu-list a b{font-size:15px}
  .stu-open{margin:6px 0 10px}
  .stu-vid{margin:6px 0 10px;max-width:560px}

  @media (max-width:900px){
    .stu-seg>.bd{grid-template-columns:minmax(0,1fr)}
    .stu-seg .col+.col{border-left:0;border-top:1px solid var(--line)}
  }
  @media (max-width:600px){
    .stu-top{padding-left:12px;padding-right:12px;gap:8px}
    .stu-top .acts .btn{padding:5px 9px}
    .stu-body{padding:12px 12px 90px;gap:12px}
    .stu-tabs{top:57px}
    .stu-grid{grid-template-columns:minmax(0,1fr)}
    .stu-seg>.hd{flex-wrap:wrap;padding:10px}
    .stu-ov .stu-seg>.hd input.ttl{order:-1}
    .stu-seg .col{padding:10px}
    .stu-flow{grid-template-columns:minmax(0,1fr);gap:6px}
    .stu-flow .ar{display:none}
    .stu-flow .c{display:grid;grid-template-columns:76px minmax(0,1fr);grid-auto-rows:auto;column-gap:10px;row-gap:6px;align-items:center}
    .stu-flow .c img,.stu-flow .c .e{grid-row:1/span 3;width:76px;height:76px;aspect-ratio:auto;font-size:11px}
    .stu-flow .c .btn{min-height:34px}
    .stu-ov .stu-seg>.hd .no{order:-2}
    .stu-ov .stu-seg>.hd input.ttl{flex:1 1 calc(100% - 40px)}
    .stu-pick{grid-template-columns:auto minmax(0,1fr)}
    .stu-ov input:not([type=checkbox]):not([type=radio]),.stu-ov select,.stu-ov textarea{font-size:16px}
    .stu-ov .stu-flow select.msel{font-size:16px;min-height:34px}
  }
  html.stu-embed .stu-ov input:not([type=checkbox]):not([type=radio]),html.stu-embed .stu-ov select,html.stu-embed .stu-ov textarea{font-size:16px}
  `;
  document.head.appendChild(st);

  /* ---------------- file cards in the chat / task view */
  function cardPath(a) {
    const href = a.getAttribute("href") || "";
    return decodeURIComponent((href.match(/[?&]path=([^&]+)/) || [])[1] || "");
  }
  function cardName(a) { const b = a.querySelector("b"); return ((b && b.textContent) || a.getAttribute("download") || "").trim(); }
  function markCards() {
    document.querySelectorAll("a.filecard:not([data-stu])").forEach((a) => {
      a.dataset.stu = "1";
      const name = cardName(a), path = cardPath(a);
      if (!path) return;
      if (/\.(mp4|mov|webm|m4v)$/i.test(name) || /\.(mp4|mov|webm|m4v)$/i.test(path)) {
        const d = document.createElement("div"); d.className = "stu-vid";
        d.innerHTML = `<video controls preload="metadata" playsinline src="${Q(artUrl(path))}"></video>`;
        a.insertAdjacentElement("afterend", d);
      } else if (/^复刻_.*\.(json|md)$/i.test(name.split("/").pop())) {
        const d = document.createElement("div"); d.className = "stu-open";
        d.innerHTML = `<button type="button" class="btn sm primary">在视频工作台打开：生图 → 生成视频</button>`;
        d.firstChild.onclick = (e) => { e.preventDefault(); e.stopPropagation(); studioFrom(path); };
        a.insertAdjacentElement("afterend", d);
      }
    });
  }
  new MutationObserver(() => markCards()).observe(document.documentElement, { childList: true, subtree: true });

  /* ---------------- overlay */
  function ov() {
    let o = $("stuOv");
    if (!o) { o = document.createElement("div"); o.id = "stuOv"; o.className = "stu-ov"; document.body.appendChild(o); }
    return o;
  }
  window.studioClose = function () { if (NATIVE && toApp({ close: true })) return; const o = $("stuOv"); if (o) o.remove(); CUR = null; clearTimeout(POLL); };
  window.stuSave = function (path) {   // 下载: the iOS app saves it to Photos; the browser downloads it
    if (NATIVE) { toApp({ save: new URL(artUrl(path, true), location.href).href, name: path.split("/").pop() }); return false; }
    return true;
  };
  // the sticky bar on every studio page; 关闭 is the app's own back button inside the iOS app
  const topBar = (back, title, meta, acts) => `<div class="stu-top">${back}
    <div class="tt"><b>${title}</b>${meta ? `<span>${meta}</span>` : ""}</div><div class="acts">${acts || ""}
    <button class="btn sm stu-hide-embed" onclick="studioClose()">关闭</button></div></div>`;
  let TAB = "segs";
  window.stuTab = (t) => { TAB = t; if (CUR) render(CUR); };
  window.studioOpen = async function (pid) {
    if (pid) return studioLoad(pid);
    const o = ov();
    o.innerHTML = topBar("", "视频工作台", "", "") + `<div class="stu-body"><div class="stu-note">加载中…</div></div>`;
    let r;
    try { r = await api("GET", "/api/studio"); } catch (e) { toast(e.message); return; }
    CUR = null;
    o.innerHTML = topBar("", "视频工作台", `${(r.projects || []).length} 个工作台`, `<button class="btn sm primary" onclick="studioNew()">新建</button>`) + `<div class="stu-body">
      <div class="stu-sh"><div><h3><em>00</em>全部工作台</h3><p>复刻视频任务交付的「复刻_….json」文件下有「在视频工作台打开」按钮；也可以新建一个空工作台，自己加角色和片段，一段一段生成 3–15 秒的视频。</p></div></div>
      <div class="stu-list">${(r.projects || []).map((p) => `<a onclick="studioOpen('${Q(p.id)}')"><b>${Q(p.title)}</b>
        <span class="stu-meta">${p.slots} 个角色/场景 · ${p.segments} 段 · ${p.videos} 条视频 · ${when(p.updated_at)}</span></a>`).join("") || '<div class="stu-note">还没有工作台。</div>'}</div></div>`;
  };
  window.studioNew = async function () {
    const t = prompt("工作台名称", "视频片段"); if (t === null) return;
    const portrait = confirm("竖屏 9:16？（取消 = 横屏 16:9）");
    try { const v = await api("POST", "/api/studio", { title: t, aspect: portrait ? "9:16" : "16:9" }); render(v); } catch (e) { toast(e.message); }
  };
  async function studioFrom(path) {
    ov().innerHTML = topBar("", "视频工作台", "", "") + `<div class="stu-body"><div class="stu-note">正在读取复刻文件…</div></div>`;
    try { render(await api("POST", "/api/studio", { source: path })); } catch (e) { toast(e.message); studioClose(); }
  }
  async function studioLoad(pid) {
    try { render(await api("GET", "/api/studio/" + pid)); } catch (e) { toast(e.message); }
  }
  const P = () => "/api/studio/" + CUR.id;
  const SP = (slot) => P() + "/slots/" + encodeURIComponent(slot);
  async function call(m, url, body) {
    try { render(await api(m, url, body)); } catch (e) { toast(e.message); }
  }
  function fileData(file) {
    return new Promise((ok, bad) => { const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = bad; r.readAsDataURL(file); });
  }

  // v4.0.39 picture viewer inside the studio: tap = open over the page, × / tap the dark area / Esc / back = close,
  // pinch or double-tap (wheel on desktop) to zoom, drag to pan when zoomed. Lives outside #stuOv so a re-render keeps it.
  window.stuZoom = function (src) {
    stuZoomClose();
    const box = document.createElement("div");
    box.id = "stuZoom"; box.className = "stu-zoom";
    box.innerHTML = `<button class="x" aria-label="关闭">×</button><img alt=""/><div class="h">双指或双击放大，点空白处关闭</div>`;
    const img = box.querySelector("img"); img.src = src;
    document.body.appendChild(box);
    let k = 1, x = 0, y = 0, base = null;
    const apply = () => { img.style.transform = `translate(${x}px,${y}px) scale(${k})`; };
    const clamp = () => {
      if (k <= 1) { k = 1; x = 0; y = 0; return; }
      const w = img.offsetWidth, h = img.offsetHeight, mx = (w * k - w), my = (h * k - h);
      x = Math.min(Math.max(x, -mx), 0); y = Math.min(Math.max(y, -my), 0);
    };
    // zoom about a point given in viewport coordinates
    const zoomAt = (nk, cx, cy) => {
      nk = Math.min(Math.max(nk, 1), 6);
      const r = img.getBoundingClientRect(), ox = r.left - x, oy = r.top - y;
      const px = (cx - ox - x) / k, py = (cy - oy - y) / k;
      x = cx - ox - px * nk; y = cy - oy - py * nk; k = nk; clamp(); apply();
    };
    const dist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
    const mid = (t) => [(t[0].clientX + t[1].clientX) / 2, (t[0].clientY + t[1].clientY) / 2];
    let lastTap = 0, moved = false;
    box.addEventListener("touchstart", (e) => {
      moved = false;
      if (e.touches.length === 2) base = { d: dist(e.touches), k };
      else if (e.touches.length === 1) base = { px: e.touches[0].clientX - x, py: e.touches[0].clientY - y };
    }, { passive: true });
    box.addEventListener("touchmove", (e) => {
      e.preventDefault(); moved = true;
      if (e.touches.length === 2 && base && base.d) { const [cx, cy] = mid(e.touches); zoomAt(base.k * dist(e.touches) / base.d, cx, cy); }
      else if (e.touches.length === 1 && base && base.px !== undefined && k > 1) {
        x = e.touches[0].clientX - base.px; y = e.touches[0].clientY - base.py; clamp(); apply();
      }
    }, { passive: false });
    box.addEventListener("touchend", (e) => {
      if (e.touches.length === 1) base = { px: e.touches[0].clientX - x, py: e.touches[0].clientY - y };
      if (e.touches.length || moved) return;
      const t = e.changedTouches[0], now = Date.now();
      if (e.target === img && now - lastTap < 300) { e.preventDefault(); k > 1 ? (k = 1, clamp(), apply()) : zoomAt(2.5, t.clientX, t.clientY); lastTap = 0; }
      else lastTap = now;
    });
    box.addEventListener("dblclick", (e) => { if (e.target === img) { k > 1 ? (k = 1, clamp(), apply()) : zoomAt(2.5, e.clientX, e.clientY); } });
    box.addEventListener("wheel", (e) => { e.preventDefault(); zoomAt(k * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e.clientX, e.clientY); }, { passive: false });
    let drag = null;
    img.addEventListener("mousedown", (e) => { if (k > 1) { e.preventDefault(); drag = { px: e.clientX - x, py: e.clientY - y }; } });
    box.addEventListener("mousemove", (e) => { if (drag) { moved = true; x = e.clientX - drag.px; y = e.clientY - drag.py; clamp(); apply(); } });
    box.addEventListener("mouseup", () => { drag = null; });
    box.addEventListener("click", (e) => { if (e.target !== img && !moved) stuZoomClose(); moved = false; });
    box.querySelector(".x").addEventListener("click", (e) => { e.stopPropagation(); stuZoomClose(); });
    history.pushState({ stuZoom: 1 }, "");
  };
  function stuZoomClose(fromPop) {
    const b = document.getElementById("stuZoom"); if (!b) return;
    b.remove();
    if (!fromPop && history.state && history.state.stuZoom) history.back();
  }
  window.stuZoomClose = stuZoomClose;
  window.addEventListener("keydown", (e) => { if (e.key === "Escape" && document.getElementById("stuZoom")) { e.stopPropagation(); stuZoomClose(); } }, true);
  window.addEventListener("popstate", () => stuZoomClose(true));

  /* ---------------- actions */
  // v4.0.38 参考视频: upload a clip, the segment becomes an Omni video edit of it
  window.stuSrcFile = async (sid, input) => {
    const f = (input.files || [])[0]; input.value = "";
    if (!f) return;
    if (f.size > 60 * 1024 * 1024) { toast("视频超过 60MB，先剪短或压缩"); return; }
    toast("上传参考视频…");
    try { render(await api("POST", P() + "/segments/" + sid + "/source", { data: await fileData(f), name: f.name })); } catch (e) { toast(e.message); }
  };
  window.stuSrcDel = (sid) => { if (confirm("去掉参考视频？这一段会改回按提示词和参考图生成。")) call("DELETE", P() + "/segments/" + sid + "/source"); };
  window.stuSlotSave = (slot, k, v) => call("PATCH", SP(slot), { [k]: v });
  window.stuSlotGen = (slot) => { const ta = $("stuP-" + slot); call("POST", SP(slot) + "/generate", { prompt: ta ? ta.value : undefined }); };
  window.stuSlotPick = (slot, i) => call("PATCH", SP(slot), { current: i });
  window.stuSlotDropRef = (slot, i) => call("PATCH", SP(slot), { drop_ref: i });
  window.stuSlotDel = (slot) => { if (confirm("删除这个槽位？")) call("DELETE", SP(slot)); };
  window.stuSlotFile = async (slot, kind, input) => {
    const files = [...(input.files || [])]; input.value = "";
    for (const f of files) {
      try { render(await api("POST", SP(slot) + (kind === "ref" ? "/refs" : "/image"), { data: await fileData(f) })); } catch (e) { toast(e.message); break; }
    }
  };
  window.stuSlotAdd = () => {
    const id = prompt("名字（例如 女主、配角B、酒吧）"); if (!id) return;
    const role = /场景|地点|空景|店|街|房|室/.test(id) ? "scene" : /配角/.test(id) ? "supporting" : "lead";
    call("POST", P() + "/slots", { id, role });
  };
  window.stuSegSave = (sid, k, v) => call("PATCH", P() + "/segments/" + sid, { [k]: v });
  window.stuSegRefs = (sid) => {
    const box = $("stuR-" + sid); const auto = box.querySelector("input[data-auto]");
    if (auto && auto.checked) return call("PATCH", P() + "/segments/" + sid, { refs: null });
    const picked = [...box.querySelectorAll("input[data-slot]:checked")].map((x) => x.dataset.slot);
    if (picked.length > (CUR.max_refs || 3)) { toast(`最多 ${CUR.max_refs || 3} 张参考图`); return render(CUR); }
    call("PATCH", P() + "/segments/" + sid, { refs: picked });
  };
  window.stuSegGen = (sid) => {
    const ta = $("stuS-" + sid), g = CUR.segments.find((x) => x.id === sid);
    const go = async () => { if (ta && ta.value !== g.prompt) await api("PATCH", P() + "/segments/" + sid, { prompt: ta.value }); call("POST", P() + "/segments/" + sid + "/generate"); };
    if (g.missing && g.missing.length && !confirm(g.board_image ? `${g.missing.join("、")} 没有单独的参考图，会按故事看板里的造型。继续生成？`
      : `${g.missing.join("、")} 没有参考图（没生成或超过 3 张），会只按文字描述。可以先「生成故事看板」把它们画进看板。继续生成？`)) return;
    go();
  };
  window.stuBoardGen = (sid) => { const ta = $("stuS-" + sid); call("POST", P() + "/segments/" + sid + "/board/generate", { prompt: ta ? ta.value : undefined }); };
  window.stuBoardFile = async (sid, input) => {
    const f = (input.files || [])[0]; input.value = ""; if (!f) return;
    try { render(await api("POST", P() + "/segments/" + sid + "/board", { data: await fileData(f) })); } catch (e) { toast(e.message); }
  };
  window.stuBoardPick = (sid, i) => call("PATCH", P() + "/segments/" + sid, { board: i });
  window.stuSegPick = (sid, i) => call("PATCH", P() + "/segments/" + sid, { current: i });
  window.stuSegDel = (sid) => { if (confirm("删除这一段？")) call("DELETE", P() + "/segments/" + sid); };
  window.stuSegAdd = () => call("POST", P() + "/segments", { prompt: "", seconds: 10 });
  // v4.0.36 a 生图模型 select for one picture (a slot, or a clip's storyboard): "" = the workstation's pick
  function modelSel(v, pick, onchange) {
    const cur = pick && (pick.ep || pick.model) ? `${pick.ep || ""}|${pick.model || ""}` : "";
    const base = v.image_ready && v.image_ready[0] ? v.image_ready[0] : "未配置";
    const opts = [["", `默认 · ${base}`]].concat((v.image_eps || []).map((e) => [`${e.id}|`, e.model]));
    if (v.image_pick && v.image_pick.model) opts.push([`${v.image_pick.ep || ""}|${v.image_pick.model}`, v.image_pick.model]);
    if (cur && !opts.some((o) => o[0] === cur)) opts.push([cur, pick.model || cur]);
    return `<select class="msel" title="生图模型（默认 = 工作台顶部选的）" onchange="${onchange}">${opts.map(([k, t]) => `<option value="${Q(k)}" ${k === cur ? "selected" : ""}>${Q(t)}</option>`).join("")}</select>`;
  }
  const pickOf = (val) => { const [ep, model] = String(val || "").split("|"); return { ep: ep || "", model: model || "" }; };
  window.stuSlotModel = (slot, val) => call("PATCH", SP(slot), { image_pick: pickOf(val) });
  window.stuBoardModel = (sid, val) => call("PATCH", P() + "/segments/" + sid, { board_pick: pickOf(val) });
  window.stuImgPick = () => {   // v4.0.35 生图模型: endpoint + optional model name
    const ep = $("stuImgEp"), md = $("stuImgModel");
    call("PATCH", P(), { image_pick: { ep: ep ? ep.value : "", model: md ? md.value.trim() : "" } });
  };
  window.stuRename = () => { const t = prompt("名称", CUR.title); if (t) call("PATCH", P(), { title: t }); };
  window.stuDelete = async () => { if (!confirm("删除整个工作台（图片和视频一起删）？")) return; try { await api("DELETE", P()); studioOpen(); } catch (e) { toast(e.message); } };

  /* ---------------- render */
  function slotHTML(s) {
    const big = s.image ? `<img src="${Q(artUrl(s.image))}" onclick="stuZoom('${Q(artUrl(s.image))}')\"/>`
      : `<div class="e">${s.busy ? '<span class="spin"></span> 生成中…' : "还没有图：写好提示词点「生成」，或上传自己的图"}</div>`;
    const hist = s.images.length > 1 ? `<div class="stu-th">${s.images.map((x, i) => `<img src="${Q(artUrl(x.path))}" class="${i === s.current ? "on" : ""}" title="${x.from === "upload" ? "上传" : Q(x.model || "")}" onclick="stuSlotPick('${Q(s.slot)}',${i})"/>`).join("")}</div>` : "";
    const refs = s.refs.length ? `<div class="stu-note">参考照片（生成时一起发给生图模型）</div><div class="stu-th">${s.refs.map((p, i) => `<span class="t"><img src="${Q(artUrl(p))}"/><button class="x" title="移除" onclick="stuSlotDropRef('${Q(s.slot)}',${i})">×</button></span>`).join("")}</div>` : "";
    return `<div class="stu-slot">
      <div class="pic">${big}<span class="chip live nodot tag">${Q(s.slot)}</span>
        <button class="btn sm ic del" title="删除" onclick="stuSlotDel('${Q(s.slot)}')">✕</button></div>
      <div class="in">
        <div class="r2"><input value="${Q(s.id)}" placeholder="名字" onchange="stuSlotSave('${Q(s.slot)}','id',this.value)"/>
          <select onchange="stuSlotSave('${Q(s.slot)}','role',this.value)">${ROLES.map(([k, t]) => `<option value="${k}" ${k === s.role ? "selected" : ""}>${t}</option>`).join("")}</select>
          <select title="生图画幅" onchange="stuSlotSave('${Q(s.slot)}','aspect',this.value)">${ASPECTS.map((a) => `<option ${a === s.aspect ? "selected" : ""}>${a}</option>`).join("")}</select></div>
        ${hist}
        <textarea id="stuP-${Q(s.slot)}" placeholder="生图提示词" onchange="stuSlotSave('${Q(s.slot)}','prompt',this.value)">${Q(s.prompt)}</textarea>
        ${refs}
        <div class="gen">${modelSel(CUR, s.image_pick, `stuSlotModel('${Q(s.slot)}',this.value)`)}
          <button class="btn sm primary" ${s.busy ? "disabled" : ""} onclick="stuSlotGen('${Q(s.slot)}')">${s.busy ? '<span class="spin"></span> 生成中' : s.image ? "重新生成" : "生成"}</button></div>
        <div class="stu-bar">
          ${s.refs.length < 3 ? `<label class="btn sm fl">+ 参考照片<input type="file" accept="image/*" multiple onchange="stuSlotFile('${Q(s.slot)}','ref',this)"/></label>` : ""}
          <label class="btn sm fl">用自己的图<input type="file" accept="image/*" onchange="stuSlotFile('${Q(s.slot)}','image',this)"/></label>
        </div>
        ${s.error ? `<div class="stu-err">${Q(s.error)}</div>` : ""}</div></div>`;
  }
  function segHTML(g, v) {
    const sl = (k) => v.slots.find((s) => s.slot === k);
    const id = Q(g.id);
    const auto = g.refs === null || g.refs === undefined;
    const busy = g.status === "running" || g.status === "queued";
    // v4.0.36 three fixed places: 1 lead, 2 scene, 3 storyboard (drawn from 1 + 2); each with its model + 生成
    const place = (k, n, what) => {
      const s = k ? sl(k) : null;
      if (!s) return `<div class="c"><div class="e">提示词里没有${what}</div><div class="n"><b>${n}</b>${what}</div></div>`;
      return `<div class="c ${s.image ? "on" : ""}">${s.image ? `<img src="${Q(artUrl(s.image))}" onclick="stuZoom('${Q(artUrl(s.image))}')\"/>` : `<div class="e">${s.busy ? '<span class="spin"></span>' : "还没生成"}</div>`}
        <div class="n"><b>${n}</b>${what} ${Q(s.id)}</div>
        ${modelSel(v, s.image_pick, `stuSlotModel('${Q(s.slot)}',this.value)`)}
        <button class="btn sm ${s.image ? "" : "primary"}" ${s.busy ? "disabled" : ""} onclick="stuSlotGen('${Q(s.slot)}')">${s.busy ? "生成中" : s.image ? "重新生成" : "生成"}</button></div>`;
    };
    const needs = g.board_needs || [];
    const boardCell = `<div class="c ${g.board_image ? "on" : ""}">${g.board_image ? `<img src="${Q(artUrl(g.board_image))}" onclick="stuZoom('${Q(artUrl(g.board_image))}')\"/>` : `<div class="e">${g.board_busy ? '<span class="spin"></span>' : needs.length ? "先生成 1 和 2" : "还没生成"}</div>`}
        <div class="n"><b>3</b>故事看板</div>
        ${modelSel(v, g.board_pick, `stuBoardModel('${id}',this.value)`)}
        <button class="btn sm ${g.board_image ? "" : "primary"}" ${g.board_busy || needs.length ? "disabled" : ""} title="${needs.length ? "先生成" + Q(needs.join("和")) : "用第 1、2 张和这段的其他角色图画看板"}" onclick="stuBoardGen('${id}')">${g.board_busy ? "生成中" : g.board_image ? "重新生成" : "生成看板"}</button></div>`;
    const send = place(g.plan_lead, 1, "主角") + '<div class="ar">→</div>' + place(g.plan_scene, 2, "场景") + '<div class="ar">→</div>' + boardCell;
    const sendNote = !auto ? `手动挑选：${g.send.map((k) => k === BOARD ? "故事看板" : Q(k)).join("、") || "无"}`
      : g.board_image ? "发给视频：1 主角 + 2 场景 + 3 看板" : `还没有看板，现在发给视频：${g.send.map((k) => Q(k)).join("、") || "无"}`;
    const stale = g.board_stale ? `<div class="stu-tip">主角或场景图换过了，看板还是用旧图画的，建议重新生成看板。</div>` : "";
    const used = v.slots.filter((s) => g.uses.includes(s.slot));
    const opt = (k, roles) => `<option value="">自动</option>` + used.filter((s) => roles.includes(s.role)).map((s) => `<option value="${Q(s.slot)}" ${g[k] === s.slot ? "selected" : ""}>${Q(s.slot)} ${Q(s.id)}</option>`).join("");
    const pick = auto ? `<div class="stu-pick">第 1 张主角 <select onchange="stuSegSave('${id}','lead',this.value)">${opt("lead", ["lead", "supporting", "character", "group"])}</select>
        第 2 张场景 <select onchange="stuSegSave('${id}','scene',this.value)">${opt("scene", ["scene", "prop"])}</select></div>` : "";
    const boxes = (g.board_image ? [{ slot: BOARD, id: "故事看板" }] : []).concat(v.slots.filter((s) => s.image));
    const manual = `<details class="man" ${auto ? "" : "open"}><summary>手动挑选参考图</summary><div class="stu-refs" id="stuR-${id}">
      <label><input type="checkbox" data-auto ${auto ? "checked" : ""} onchange="stuSegRefs('${id}')"/>自动</label>
      ${boxes.map((s) => `<label><input type="checkbox" data-slot="${Q(s.slot)}" ${g.send.includes(s.slot) ? "checked" : ""} ${auto ? "disabled" : ""} onchange="stuSegRefs('${id}')"/>${s.slot === BOARD ? "故事看板" : Q(s.slot) + " " + Q(s.id)}</label>`).join("")}</div></details>`;
    const tip = !g.board_image && g.uses.length > v.max_refs ? `<div class="stu-tip">这段用到 ${g.uses.length} 个角色/场景，超过 ${v.max_refs} 张：按 1 → 2 → 3 生成，配角和群像会画进看板里。</div>` : "";
    const board = g.board_image ? `<img class="stu-board" src="${Q(artUrl(g.board_image))}" onclick="stuZoom('${Q(artUrl(g.board_image))}')\"/>`
      : `<div class="stu-ph">${g.board_busy ? '<span class="spin"></span> 正在画故事看板…' : (g.board_needs || []).length ? "先生成 1 主角、2 场景，再生成故事看板" : "点第 3 张的「生成看板」，或上传自己的"}</div>`;
    const bh = g.boards.length > 1 ? `<div class="stu-th">${g.boards.map((x, i) => `<img src="${Q(artUrl(x.path))}" class="${i === g.board ? "on" : ""}" title="${x.from === "upload" ? "上传" : Q(x.model || "")}" onclick="stuBoardPick('${id}',${i})"/>`).join("")}</div>` : "";
    const vid = g.current >= 0 && g.videos[g.current] ? `<video controls playsinline preload="metadata" src="${Q(artUrl(g.videos[g.current].path))}"></video>
      <div class="stu-bar"><a class="btn sm" href="${Q(artUrl(g.videos[g.current].path, true))}" download onclick="return stuSave('${Q(g.videos[g.current].path)}')">${NATIVE ? "存到相册" : "下载"}</a>
      ${g.videos.length > 1 ? g.videos.map((x, i) => `<button class="btn sm ${i === g.current ? "primary" : ""}" onclick="stuSegPick('${id}',${i})">第 ${i + 1} 版</button>`).join("") : ""}</div>` : "";
    const no = String(v.segments.indexOf(g) + 1).padStart(2, "0");
    return `<div class="stu-seg">
      <div class="hd"><span class="no">${no}</span><input class="ttl" value="${Q(g.title)}" onchange="stuSegSave('${id}','title',this.value)"/>
        <input class="sec" type="number" min="3" max="15" value="${g.seconds}" onchange="stuSegSave('${id}','seconds',+this.value)"/><span class="u">秒</span>
        <select onchange="stuSegSave('${id}','orientation',this.value)"><option value="portrait" ${g.orientation === "portrait" ? "selected" : ""}>竖屏</option><option value="landscape" ${g.orientation === "landscape" ? "selected" : ""}>横屏</option></select>
        <button class="btn sm ic" title="删除这一段" onclick="stuSegDel('${id}')">✕</button></div>
      <div class="bd"><div class="col">
        <div class="stu-lbl">提示词</div>
        <textarea id="stuS-${id}" placeholder="视频提示词，用 @图片1 这样引用角色和场景" onchange="stuSegSave('${id}','prompt',this.value)">${Q(g.prompt)}</textarea>
        <div class="stu-meta">用到 ${g.uses.length ? g.uses.map((x) => Q(x)).join(" ") : "无"}${g.missing.length ? ` · <span style="color:${g.board_image ? "inherit" : "var(--bad)"}">${g.board_image ? "按看板" : "只按文字"} ${g.missing.map((x) => Q(x)).join(" ")}</span>` : ""}${g.model ? ` · ${Q(g.model)}` : ""}${g.credits != null ? ` · 约 ${g.credits} 积分` : ""}</div>
        ${tip}
        <div class="stu-lbl">参考图 1 主角 → 2 场景 → 3 看板</div>
        <div class="stu-flow">${send}</div>
        <div class="stu-note">${sendNote}</div>${stale}
        ${pick}${manual}
      </div>
      <div class="col">
        <div class="stu-lbl">故事看板</div>
        ${board}${bh}
        <div class="stu-bar"><label class="btn sm fl">上传看板<input type="file" accept="image/*" onchange="stuBoardFile('${id}',this)"/></label>
          ${g.board_image ? `<button class="btn sm ghost" onclick="stuBoardPick('${id}',-1)">不用看板</button>` : ""}</div>
        ${g.board_error ? `<div class="stu-err">${Q(g.board_error)}</div>` : ""}
        <div class="stu-lbl">参考视频（可选）</div>
        ${g.source_video ? `<video class="stu-src" controls playsinline muted preload="metadata" src="${Q(artUrl(g.source_video))}"></video>
          <div class="stu-tip">有参考视频：按它的动作和镜头生成，把里面的人换成上面的 1 主角、2 场景（看板不发）。最长 10 秒；视频里有人说话会被 Google 拒绝。</div>` : ""}
        <div class="stu-bar"><label class="btn sm fl">${g.source_video ? "换参考视频" : "+ 上传参考视频"}<input type="file" accept="video/mp4,video/quicktime,video/webm,video/*" onchange="stuSrcFile('${id}',this)"/></label>
          ${g.source_video ? `<button class="btn sm ghost" onclick="stuSrcDel('${id}')">去掉参考视频</button>` : ""}</div>
        <div class="stu-lbl">视频</div>
        ${vid || `<div class="stu-ph v">${busy ? '<span class="spin"></span> ' + STATUS[g.status] : "还没有视频"}</div>`}
        <div class="stu-go"><button class="btn primary" ${busy || !v.video_ready ? "disabled" : ""} title="${g.credits != null ? "每次约 " + g.credits + " 积分" : ""}" onclick="stuSegGen('${id}')">${busy ? '<span class="spin"></span> ' + STATUS[g.status] : g.videos.length ? "重新生成视频" : g.source_video ? "按参考视频生成" : "生成视频"}</button>
          ${g.credits != null ? `<span class="stu-meta">约 ${g.credits} 积分</span>` : ""}
          ${g.status === "done" ? '<span class="chip ok">已生成</span>' : ""}${g.status === "failed" ? '<span class="chip bad">失败</span>' : ""}</div>
        ${g.error ? `<div class="stu-err">${Q(g.error)}</div>` : ""}
      </div></div></div>`;
  }
  let TAB_ID = null;
  function render(v) {
    if (TAB_ID !== v.id) { TAB_ID = v.id; TAB = v.slots.some((x) => x.image) ? "segs" : "slots"; }
    CUR = v;
    const o = ov();
    const lg = v.log || [];
    const ok = (k) => lg.filter((x) => x.kind === k && x.ok).length, bad = (k) => lg.filter((x) => x.kind === k && !x.ok).length;
    const secs = lg.filter((x) => x.kind === "video" && x.ok).reduce((a, x) => a + (x.seconds || 0), 0);
    const y = o.scrollTop;
    const meta = `生图 ${v.image_ready[0] || "未配置"} · 生视频 ${v.video_ready ? v.video_ready.model : "未配置"}`;
    const ready = v.slots.filter((x) => x.image).length;
    const imgPick = (v.image_eps || []).length ? `<div class="stu-imgpick">
          <select id="stuImgEp" title="默认生图接口" onchange="$('stuImgModel').value='';stuImgPick()">${v.image_eps.map((e, i) => `<option value="${Q(e.id)}" ${(v.image_pick.ep ? v.image_pick.ep === e.id : i === 0) ? "selected" : ""}>${Q(e.model)}（${Q(e.name)}）</option>`).join("")}</select>
          <input id="stuImgModel" list="stuImgList" placeholder="换模型名（可空）" value="${Q(v.image_pick.model || "")}" onchange="stuImgPick()"/>
          <datalist id="stuImgList">${["gpt-image-2.6", "gpt-image-2", "gemini-nano-banana-3", "gemini-nano-banana-3-portrait", "gemini-nano-banana-3-landscape", "gemini-3.1-flash-image"].map((m) => `<option value="${m}">`).join("")}</datalist></div>` : "";
    const slots = `<div class="stu-sec"><div class="stu-sh"><div><h3><em>01</em>角色和场景</h3>
          <p>先把图定下来，视频才不会白做。主角/配角可以上传演员照片做参考；满意的图会作为这个槽位的参考图用于所有片段。每张图可以单独选生图模型，「默认」用下面这个。</p></div>
          <button class="btn sm" onclick="stuSlotAdd()">+ 角色/场景</button></div>
        ${imgPick ? `<div class="stu-lbl">默认生图模型</div>${imgPick}` : ""}
        <div class="stu-grid">${v.slots.map(slotHTML).join("")}</div></div>`;
    const segs = `<div class="stu-sec"><div class="stu-sh"><div><h3><em>02</em>片段</h3>
          <p>每段 3–15 秒，参考图按 1 主角 → 2 场景 → 3 故事看板 发给视频模型，配角和群像画进看板里。提示词里的 @图片N 会换成「参考图1/2/3」。片段排队依次生成，间隔一会儿，避免触发风控。</p></div>
          <button class="btn sm" onclick="stuSegAdd()">+ 片段</button></div>
        <div class="stu-segs">${v.segments.map((g) => segHTML(g, v)).join("") || '<div class="stu-ph v">还没有片段</div>'}</div></div>`;
    o.innerHTML = topBar(`<button class="btn sm" onclick="studioOpen()">‹ 全部</button>`, Q(v.title), Q(meta),
      `<button class="btn sm ghost" onclick="stuRename()">改名</button><button class="btn sm danger" onclick="stuDelete()">删除</button>`) + `<div class="stu-body">
      ${!v.image_ready.length ? '<div class="stu-warn">没有配置生图接口：设置 → 模型 → 生图接口（如 Flow2API · gemini-nano-banana-3）。</div>' : ""}
      ${!v.video_ready ? '<div class="stu-warn">没有配置生视频接口：设置 → 模型 → 生视频接口（如 Flow2API · omni-1.2-flash）。</div>' : ""}
      <div class="stu-stats"><span class="chip nodot">图 ${ok("image")} 张</span><span class="chip nodot">视频 ${ok("video")} 段 · ${secs} 秒</span>
        <span class="chip live nodot">约 ${v.credits_used || 0} Flow 积分${v.credits_unknown ? ` · ${v.credits_unknown} 段未计` : ""}</span>
        ${bad("image") + bad("video") ? `<span class="chip bad nodot">失败 ${bad("image") + bad("video")} 次</span>` : ""}</div>
      <div class="stu-tabs"><button class="${TAB === "slots" ? "on" : ""}" onclick="stuTab('slots')">角色和场景 <i>${ready}/${v.slots.length}</i></button>
        <button class="${TAB === "segs" ? "on" : ""}" onclick="stuTab('segs')">片段 <i>${v.segments.length}</i></button></div>
      ${TAB === "slots" ? slots : segs}
    </div>`;
    o.scrollTop = y;
    clearTimeout(POLL);
    if (v.slots.some((s) => s.busy) || v.segments.some((g) => g.status === "running" || g.status === "queued")) {
      const tick = async () => {
        if (!CUR || CUR.id !== v.id || !$("stuOv")) return;
        const ae = document.activeElement;   // never re-render under the user's typing
        if (ae && $("stuOv").contains(ae) && /TEXTAREA|INPUT|SELECT/.test(ae.tagName)) { POLL = setTimeout(tick, 3000); return; }
        try { render(await api("GET", "/api/studio/" + v.id)); } catch (e) { POLL = setTimeout(tick, 8000); }
      };
      POLL = setTimeout(tick, 4000);
    }
  }

  // #studio, #studio/<id>, #studio/from/<复刻 file path> (the iOS app opens these in a WKWebView)
  if (/^#studio/.test(location.hash)) setTimeout(() => {
    const h = location.hash.split("/");
    if (h[1] === "from" && h[2]) studioFrom(decodeURIComponent(h.slice(2).join("/")));
    else studioOpen(h[1] || "");
  }, 800);
})();
