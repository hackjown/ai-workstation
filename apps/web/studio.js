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

  const st = document.createElement("style");
  st.textContent = `
  .stu-ov{position:fixed;inset:0;z-index:60;background:var(--bg,#0a0a0a);overflow:auto;-webkit-overflow-scrolling:touch}
  .stu-ov .wrap{max-width:1100px;margin:0 auto;padding:18px 16px 90px}
  .stu-ov .top{display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap}
  .stu-ov .top h2{flex:1;margin:0;font-size:20px;min-width:160px}
  .stu-ov .box{border:1px solid var(--line,rgba(127,127,127,.25));border-radius:12px;padding:14px;margin:12px 0}
  .stu-ov .box>h3{margin:0 0 8px;font-size:15px}
  .stu-note{font-size:12px;opacity:.78}
  .stu-warn{padding:10px 12px;border-radius:10px;background:rgba(220,60,60,.12);margin:10px 0;font-size:13px}
  .stu-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
  .stu-slot,.stu-seg{border:1px solid var(--line,rgba(127,127,127,.25));border-radius:12px;padding:12px;display:flex;flex-direction:column;gap:8px}
  .stu-slot .hd,.stu-seg .hd{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
  .stu-slot .tag{font-weight:600;color:var(--accent,#c87618)}
  .stu-slot input.id{flex:1;min-width:80px}
  .stu-ov textarea{width:100%;min-height:90px;font-size:13px;line-height:1.5}
  .stu-seg textarea{min-height:160px}
  .stu-main{width:100%;aspect-ratio:16/9;object-fit:contain;background:rgba(127,127,127,.08);border-radius:8px}
  .stu-ph{width:100%;aspect-ratio:16/9;border-radius:8px;background:rgba(127,127,127,.08);display:flex;align-items:center;justify-content:center;font-size:12px;opacity:.7}
  .stu-th{display:flex;gap:6px;flex-wrap:wrap}
  .stu-th .t{position:relative}
  .stu-th img{width:54px;height:54px;object-fit:cover;border-radius:6px;cursor:pointer;border:2px solid transparent}
  .stu-th img.on{border-color:var(--accent,#c87618)}
  .stu-th .x{position:absolute;top:-6px;right:-6px;width:18px;height:18px;border-radius:9px;border:0;background:#000a;color:#fff;font-size:12px;line-height:18px;padding:0;cursor:pointer}
  .stu-bar{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .stu-bar label.fl{cursor:pointer}
  .stu-bar label.fl input{display:none}
  .stu-seg video,.stu-vid video{width:100%;max-height:520px;border-radius:8px;background:#000}
  .stu-err{font-size:12px;color:var(--bad,#e05050);white-space:pre-wrap;word-break:break-all}
  .stu-list a{display:block;padding:10px 12px;border-radius:10px;border:1px solid var(--line,rgba(127,127,127,.25));margin:8px 0;cursor:pointer}
  .stu-open{margin:6px 0 10px}
  .stu-vid{margin:6px 0 10px;max-width:560px}
  /* v4.0.34: the app's global input/select rules (width:100%, checkbox = switch) broke these rows */
  .stu-ov input:not([type=checkbox]):not([type=radio]),.stu-ov select{width:auto;min-width:0;min-height:36px;padding:6px 10px;font-size:14px}
  .stu-ov select{padding-right:30px}
  .stu-ov textarea{box-sizing:border-box;padding:10px 12px}
  .stu-slot .hd{flex-wrap:nowrap}
  .stu-slot .hd input.id{flex:1 1 60px;width:0}
  .stu-slot .hd .btn{flex:none}
  .stu-slot .hd select{flex:0 0 auto}
  .stu-segs{display:flex;flex-direction:column;gap:14px}
  .stu-seg{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px 16px;padding:14px}
  .stu-seg>.hd{grid-column:1/-1}
  .stu-seg .hd input.ttl{flex:1 1 160px;font-weight:600}
  .stu-seg .hd input.sec{width:70px;flex:none}
  .stu-seg .hd .x{flex:none}
  .stu-seg .col{display:flex;flex-direction:column;gap:8px;min-width:0}
  .stu-seg .lbl{font-size:12px;font-weight:600;opacity:.85;margin-top:2px}
  .stu-send{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
  .stu-send .c{border:1px solid var(--line,rgba(127,127,127,.25));border-radius:10px;padding:6px;display:flex;flex-direction:column;gap:4px;min-width:0}
  .stu-send .c img,.stu-send .c .e{width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px;background:rgba(127,127,127,.08)}
  .stu-send .c .e{display:flex;align-items:center;justify-content:center;font-size:11px;opacity:.6;text-align:center;padding:4px;box-sizing:border-box}
  .stu-send .c .n{font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .stu-ov .stu-send .c select.msel{width:100%;font-size:12px;min-height:30px;padding:4px 24px 4px 8px}
  .stu-send .c .btn{width:100%;justify-content:center}
  .stu-ov .stu-slot .stu-bar select.msel{max-width:100%}
  .stu-send .c .n b{color:var(--accent,var(--acc,#c87618));margin-right:3px}
  .stu-pick{display:grid;grid-template-columns:auto minmax(0,1fr) auto minmax(0,1fr);gap:8px;align-items:center;font-size:13px}
  .stu-ov .stu-pick select{width:100%}
  .stu-board{width:100%;aspect-ratio:16/9;object-fit:contain;background:rgba(127,127,127,.08);border-radius:8px;cursor:zoom-in}
  .stu-imgpick{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 10px}
  .stu-ov .stu-imgpick input{flex:1 1 220px}
  .stu-tip{font-size:12px;padding:8px 10px;border-radius:8px;background:var(--accBg,rgba(200,118,24,.12))}
  .stu-ov .stu-refs{display:flex;flex-wrap:wrap;gap:8px 14px}
  .stu-ov .stu-refs label{display:inline-flex;align-items:center;gap:6px;margin:0;font-size:13px;cursor:pointer}
  .stu-ov details.man>summary{cursor:pointer;font-size:12px;opacity:.8}
  @media (max-width:820px){.stu-seg{grid-template-columns:minmax(0,1fr)}.stu-ov .wrap{padding:12px 10px 80px}.stu-grid{grid-template-columns:minmax(0,1fr)!important}.stu-pick{grid-template-columns:auto minmax(0,1fr)}.stu-ov .box{padding:10px}.stu-seg{padding:10px}}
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
  window.studioOpen = async function (pid) {
    if (pid) return studioLoad(pid);
    const o = ov();
    o.innerHTML = `<div class="wrap"><div class="top"><button class="btn sm" onclick="studioClose()">‹ 返回</button><h2>视频工作台</h2></div><div class="muted">加载中…</div></div>`;
    let r;
    try { r = await api("GET", "/api/studio"); } catch (e) { toast(e.message); return; }
    CUR = null;
    o.innerHTML = `<div class="wrap"><div class="top"><button class="btn sm" onclick="studioClose()">‹ 返回</button><h2>视频工作台</h2>
      <button class="btn sm primary" onclick="studioNew()">新建片段工作台</button></div>
      <div class="stu-note">复刻视频任务交付的「复刻_….json」文件下有「在视频工作台打开」按钮；也可以新建一个空工作台，自己加角色和片段，一段一段生成 3–15 秒的视频。</div>
      <div class="stu-list">${(r.projects || []).map((p) => `<a onclick="studioOpen('${Q(p.id)}')"><b>${Q(p.title)}</b>
        <div class="stu-note">${p.slots} 个槽位 · ${p.segments} 段 · 已生成 ${p.videos} 条视频 · ${when(p.updated_at)}</div></a>`).join("") || '<div class="stu-note" style="margin-top:12px">还没有工作台。</div>'}</div></div>`;
  };
  window.studioNew = async function () {
    const t = prompt("工作台名称", "视频片段"); if (t === null) return;
    const portrait = confirm("竖屏 9:16？（取消 = 横屏 16:9）");
    try { const v = await api("POST", "/api/studio", { title: t, aspect: portrait ? "9:16" : "16:9" }); render(v); } catch (e) { toast(e.message); }
  };
  async function studioFrom(path) {
    ov().innerHTML = `<div class="wrap"><div class="top"><button class="btn sm" onclick="studioClose()">‹ 返回</button><h2>视频工作台</h2></div><div class="muted">正在读取复刻文件…</div></div>`;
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

  /* ---------------- actions */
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
    const img = s.image ? `<img class="stu-main" src="${Q(artUrl(s.image))}" onclick="window.open('${Q(artUrl(s.image))}')"/>`
      : `<div class="stu-ph">${s.busy ? '<span class="spin"></span>&nbsp;生成中…' : "还没有图：写好提示词点「生成」，或上传自己的图"}</div>`;
    const hist = s.images.length > 1 ? `<div class="stu-th">${s.images.map((x, i) => `<img src="${Q(artUrl(x.path))}" class="${i === s.current ? "on" : ""}" title="${x.from === "upload" ? "上传" : Q(x.model || "")}" onclick="stuSlotPick('${Q(s.slot)}',${i})"/>`).join("")}</div>` : "";
    const refs = s.refs.length ? `<div class="stu-note">参考图（生成时一起发给生图模型）：</div><div class="stu-th">${s.refs.map((p, i) => `<span class="t"><img src="${Q(artUrl(p))}"/><button class="x" title="移除" onclick="stuSlotDropRef('${Q(s.slot)}',${i})">×</button></span>`).join("")}</div>` : "";
    return `<div class="stu-slot">
      <div class="hd"><span class="tag">${Q(s.slot)}</span>
        <input class="id" value="${Q(s.id)}" onchange="stuSlotSave('${Q(s.slot)}','id',this.value)"/>
        <select onchange="stuSlotSave('${Q(s.slot)}','role',this.value)">${ROLES.map(([k, t]) => `<option value="${k}" ${k === s.role ? "selected" : ""}>${t}</option>`).join("")}</select>
        <select title="生图画幅" onchange="stuSlotSave('${Q(s.slot)}','aspect',this.value)">${ASPECTS.map((a) => `<option ${a === s.aspect ? "selected" : ""}>${a}</option>`).join("")}</select>
        <button class="btn sm" title="删除槽位" onclick="stuSlotDel('${Q(s.slot)}')">✕</button></div>
      ${img}${hist}
      <textarea id="stuP-${Q(s.slot)}" placeholder="生图提示词" onchange="stuSlotSave('${Q(s.slot)}','prompt',this.value)">${Q(s.prompt)}</textarea>
      ${refs}
      <div class="stu-bar">
        ${modelSel(CUR, s.image_pick, `stuSlotModel('${Q(s.slot)}',this.value)`)}
        <button class="btn sm primary" ${s.busy ? "disabled" : ""} onclick="stuSlotGen('${Q(s.slot)}')">${s.busy ? '<span class="spin"></span> 生成中' : s.image ? "重新生成" : "生成"}</button>
        ${s.refs.length < 3 ? `<label class="btn sm fl">+ 参考图<input type="file" accept="image/*" multiple onchange="stuSlotFile('${Q(s.slot)}','ref',this)"/></label>` : ""}
        <label class="btn sm fl">用自己的图<input type="file" accept="image/*" onchange="stuSlotFile('${Q(s.slot)}','image',this)"/></label>
      </div>
      ${s.error ? `<div class="stu-err">${Q(s.error)}</div>` : ""}</div>`;
  }
  function segHTML(g, v) {
    const sl = (k) => v.slots.find((s) => s.slot === k);
    const id = Q(g.id);
    const auto = g.refs === null || g.refs === undefined;
    const busy = g.status === "running" || g.status === "queued";
    // v4.0.36 three fixed places: 1 lead, 2 scene, 3 storyboard (drawn from 1 + 2); each with its model + 生成
    const place = (k, n, what) => {
      const s = k ? sl(k) : null;
      if (!s) return `<div class="c"><div class="e">这段提示词里没有${what}</div><div class="n"><b>${n}</b>${what}</div></div>`;
      return `<div class="c">${s.image ? `<img src="${Q(artUrl(s.image))}" onclick="window.open('${Q(artUrl(s.image))}')"/>` : `<div class="e">${s.busy ? '<span class="spin"></span>' : "还没生成"}</div>`}
        <div class="n"><b>${n}</b>${what} ${Q(s.id)}</div>
        ${modelSel(v, s.image_pick, `stuSlotModel('${Q(s.slot)}',this.value)`)}
        <button class="btn sm ${s.image ? "" : "primary"}" ${s.busy ? "disabled" : ""} onclick="stuSlotGen('${Q(s.slot)}')">${s.busy ? "生成中" : s.image ? "重新生成" : "生成"}</button></div>`;
    };
    const needs = g.board_needs || [];
    const boardCell = `<div class="c">${g.board_image ? `<img src="${Q(artUrl(g.board_image))}" onclick="window.open('${Q(artUrl(g.board_image))}')"/>` : `<div class="e">${g.board_busy ? '<span class="spin"></span>' : needs.length ? "先生成 1 和 2" : "还没生成"}</div>`}
        <div class="n"><b>3</b>故事看板</div>
        ${modelSel(v, g.board_pick, `stuBoardModel('${id}',this.value)`)}
        <button class="btn sm ${g.board_image ? "" : "primary"}" ${g.board_busy || needs.length ? "disabled" : ""} title="${needs.length ? "先生成" + Q(needs.join("和")) : "用第 1、2 张和这段的其他角色图画看板"}" onclick="stuBoardGen('${id}')">${g.board_busy ? "生成中" : g.board_image ? "重新生成" : "生成看板"}</button></div>`;
    const send = place(g.plan_lead, 1, "主角") + place(g.plan_scene, 2, "场景") + boardCell;
    const sendNote = !auto ? `手动挑选：${g.send.map((k) => k === BOARD ? "故事看板" : Q(k)).join("、") || "无"}`
      : g.board_image ? "发给视频：1 主角 + 2 场景 + 3 看板" : `还没有看板，现在发给视频：${g.send.map((k) => Q(k)).join("、") || "无"}`;
    const stale = g.board_stale ? `<div class="stu-tip">主角或场景图换过了，看板还是用旧图画的，建议重新生成看板。</div>` : "";
    const used = v.slots.filter((s) => g.uses.includes(s.slot));
    const opt = (k, roles) => `<option value="">自动</option>` + used.filter((s) => roles.includes(s.role)).map((s) => `<option value="${Q(s.slot)}" ${g[k] === s.slot ? "selected" : ""}>${Q(s.slot)} ${Q(s.id)}</option>`).join("");
    const pick = auto ? `<div class="stu-pick">第 1 张主角 <select onchange="stuSegSave('${id}','lead',this.value)">${opt("lead", ["lead", "supporting", "character", "group"])}</select>
        第 2 张场景 <select onchange="stuSegSave('${id}','scene',this.value)">${opt("scene", ["scene", "prop"])}</select></div>` : "";
    const boxes = (g.board_image ? [{ slot: BOARD, id: "故事看板" }] : []).concat(v.slots.filter((s) => s.image));
    const manual = `<details class="man" ${auto ? "" : "open"}><summary>手动挑选参考图</summary><div class="stu-refs" id="stuR-${id}" style="margin-top:6px">
      <label><input type="checkbox" data-auto ${auto ? "checked" : ""} onchange="stuSegRefs('${id}')"/>自动</label>
      ${boxes.map((s) => `<label><input type="checkbox" data-slot="${Q(s.slot)}" ${g.send.includes(s.slot) ? "checked" : ""} ${auto ? "disabled" : ""} onchange="stuSegRefs('${id}')"/>${s.slot === BOARD ? "故事看板" : Q(s.slot) + " " + Q(s.id)}</label>`).join("")}</div></details>`;
    const tip = !g.board_image && g.uses.length > v.max_refs ? `<div class="stu-tip">这段用到 ${g.uses.length} 个角色/场景，超过 ${v.max_refs} 张：按 1 → 2 → 3 生成，配角和群像会画进看板里。</div>` : "";
    const board = g.board_image ? `<img class="stu-board" src="${Q(artUrl(g.board_image))}" onclick="window.open('${Q(artUrl(g.board_image))}')"/>`
      : `<div class="stu-ph">${g.board_busy ? '<span class="spin"></span>&nbsp;正在画故事看板…' : (g.board_needs || []).length ? "先生成左边的 1 主角、2 场景，再生成故事看板" : "点左边第 3 张的「生成看板」，或上传自己的"}</div>`;
    const bh = g.boards.length > 1 ? `<div class="stu-th">${g.boards.map((x, i) => `<img src="${Q(artUrl(x.path))}" class="${i === g.board ? "on" : ""}" title="${x.from === "upload" ? "上传" : Q(x.model || "")}" onclick="stuBoardPick('${id}',${i})"/>`).join("")}</div>` : "";
    const vid = g.current >= 0 && g.videos[g.current] ? `<video controls playsinline preload="metadata" src="${Q(artUrl(g.videos[g.current].path))}"></video>
      <div class="stu-bar"><a class="btn sm" href="${Q(artUrl(g.videos[g.current].path, true))}" download onclick="return stuSave('${Q(g.videos[g.current].path)}')">${NATIVE ? "存到相册" : "下载"}</a>
      ${g.videos.length > 1 ? g.videos.map((x, i) => `<button class="btn sm ${i === g.current ? "primary" : ""}" onclick="stuSegPick('${id}',${i})">第 ${i + 1} 版</button>`).join("") : ""}</div>` : "";
    return `<div class="stu-seg">
      <div class="hd"><input class="ttl" value="${Q(g.title)}" onchange="stuSegSave('${id}','title',this.value)"/>
        <input class="sec" type="number" min="3" max="15" value="${g.seconds}" onchange="stuSegSave('${id}','seconds',+this.value)"/><span>秒</span>
        <select onchange="stuSegSave('${id}','orientation',this.value)"><option value="portrait" ${g.orientation === "portrait" ? "selected" : ""}>竖屏</option><option value="landscape" ${g.orientation === "landscape" ? "selected" : ""}>横屏</option></select>
        <button class="btn sm x" title="删除这一段" onclick="stuSegDel('${id}')">✕</button></div>
      <div class="col">
        <textarea id="stuS-${id}" placeholder="视频提示词，用 @图片1 这样引用上面的角色和场景" onchange="stuSegSave('${id}','prompt',this.value)">${Q(g.prompt)}</textarea>
        <div class="stu-note">用到：${g.uses.length ? g.uses.map((x) => Q(x)).join("、") : "无"}${g.missing.length ? ` · <span style="color:${g.board_image ? "inherit" : "var(--bad,#e05050)"}">${g.board_image ? "按看板" : "只按文字"}：${g.missing.map((x) => Q(x)).join("、")}</span>` : ""}${g.model ? ` · ${Q(g.model)}` : ""}${g.credits != null ? ` · 约 ${g.credits} 积分` : ""}</div>
        ${tip}
        <div class="lbl">参考图（按顺序：1 主角 → 2 场景 → 3 用前两张画的故事看板）</div>
        <div class="stu-send">${send}</div>
        <div class="stu-note">${sendNote}</div>${stale}
        ${pick}${manual}
      </div>
      <div class="col">
        <div class="lbl">故事看板</div>
        ${board}${bh}
        <div class="stu-bar"><label class="btn sm fl">上传看板<input type="file" accept="image/*" onchange="stuBoardFile('${id}',this)"/></label>
          ${g.board_image ? `<button class="btn sm" onclick="stuBoardPick('${id}',-1)">不用看板</button>` : ""}</div>
        ${g.board_error ? `<div class="stu-err">${Q(g.board_error)}</div>` : ""}
        <div class="lbl">视频</div>
        ${vid}
        <div class="stu-bar"><button class="btn sm primary" ${busy || !v.video_ready ? "disabled" : ""} title="${g.credits != null ? "每次约 " + g.credits + " 积分" : ""}" onclick="stuSegGen('${id}')">${busy ? '<span class="spin"></span> ' + STATUS[g.status] : g.videos.length ? "重新生成视频" : "生成视频"}</button>
          ${g.status === "done" ? '<span class="chip ok">已生成</span>' : ""}${g.status === "failed" ? '<span class="chip bad">失败</span>' : ""}</div>
        ${g.error ? `<div class="stu-err">${Q(g.error)}</div>` : ""}
      </div></div>`;
  }
  function render(v) {
    CUR = v;
    const o = ov();
    const lg = v.log || [];
    const ok = (k) => lg.filter((x) => x.kind === k && x.ok).length, bad = (k) => lg.filter((x) => x.kind === k && !x.ok).length;
    const secs = lg.filter((x) => x.kind === "video" && x.ok).reduce((a, x) => a + (x.seconds || 0), 0);
    const y = o.scrollTop;
    o.innerHTML = `<div class="wrap">
      <div class="top"><button class="btn sm" onclick="studioOpen()">‹ 全部</button><h2>${Q(v.title)}</h2>
        <button class="btn sm" onclick="stuRename()">改名</button><button class="btn sm danger" onclick="stuDelete()">删除</button><button class="btn sm" onclick="studioClose()">关闭</button></div>
      ${!v.image_ready.length ? '<div class="stu-warn">没有配置生图接口：设置 → 模型 → 生图接口（如 Flow2API · gemini-nano-banana-3）。</div>' : ""}
      ${!v.video_ready ? '<div class="stu-warn">没有配置生视频接口：设置 → 模型 → 生视频接口（如 Flow2API · omni-1.2-flash）。</div>' : ""}
      <div class="stu-note">生图：${Q(v.image_ready.join(" → ") || "未配置")} · 生视频：${v.video_ready ? Q(v.video_ready.model + "（" + (v.video_ready.endpoint || "") + "）") : "未配置"} ·
        已生成 ${ok("image")} 张图、${ok("video")} 段视频（共 ${secs} 秒，视频约用 ${v.credits_used || 0} Flow 积分${v.credits_unknown ? `，另有 ${v.credits_unknown} 段模型未知未计` : ""}）${bad("image") + bad("video") ? `，失败 ${bad("image") + bad("video")} 次` : ""}</div>
      <div class="box"><h3>① 角色和场景（先把图定下来，视频才不会白做）</h3>
        ${(v.image_eps || []).length ? `<div class="stu-imgpick"><span class="lbl">生图模型</span>
          <select id="stuImgEp" onchange="$('stuImgModel').value='';stuImgPick()">${v.image_eps.map((e, i) => `<option value="${Q(e.id)}" ${(v.image_pick.ep ? v.image_pick.ep === e.id : i === 0) ? "selected" : ""}>${Q(e.model)}（${Q(e.name)}）</option>`).join("")}</select>
          <input id="stuImgModel" list="stuImgList" placeholder="换模型名（可空，如 gemini-nano-banana-3-portrait）" value="${Q(v.image_pick.model || "")}" onchange="stuImgPick()"/>
          <datalist id="stuImgList">${["gpt-image-2.6", "gpt-image-2", "gemini-nano-banana-3", "gemini-nano-banana-3-portrait", "gemini-nano-banana-3-landscape", "gemini-3.1-flash-image"].map((m) => `<option value="${m}">`).join("")}</datalist>
          <span class="stu-note">角色图和故事看板都用它画；出错时自动换另一个接口</span></div>` : ""}
        <div class="stu-note" style="margin-bottom:8px">主角/配角可以「+ 参考图」上传演员照片，生成时会保持脸和发型；满意的图会作为这个槽位的参考图用于所有片段。</div>
        <div class="stu-grid">${v.slots.map(slotHTML).join("")}</div>
        <div class="stu-bar" style="margin-top:10px"><button class="btn sm" onclick="stuSlotAdd()">+ 角色/场景</button></div></div>
      <div class="box"><h3>② 片段（每段 3–15 秒，一次生成一段）</h3>
        <div class="stu-note" style="margin-bottom:8px">每段最多 3 张参考图：有故事看板时发 主角 + 场景 + 看板，配角和群像按看板里的造型；没有看板时按 主角 → 配角 → 场景 → 群像 自动挑，也可以手动挑。提示词里的 @图片N 会换成「参考图1/2/3」。片段排队依次生成，间隔一会儿，避免触发风控。</div>
        <div class="stu-segs">${v.segments.map((g) => segHTML(g, v)).join("")}</div>
        <div class="stu-bar" style="margin-top:10px"><button class="btn sm" onclick="stuSegAdd()">+ 片段</button></div></div>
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
