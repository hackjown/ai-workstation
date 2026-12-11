/* v3.9.50 视频工作台 (loaded after app.js + ui.js).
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
  .stu-refs label{display:inline-flex;align-items:center;gap:4px;margin-right:10px;font-size:13px}
  .stu-refs input{width:auto}
  .stu-seg video,.stu-vid video{width:100%;max-height:520px;border-radius:8px;background:#000}
  .stu-err{font-size:12px;color:var(--bad,#e05050);white-space:pre-wrap;word-break:break-all}
  .stu-list a{display:block;padding:10px 12px;border-radius:10px;border:1px solid var(--line,rgba(127,127,127,.25));margin:8px 0;cursor:pointer}
  .stu-open{margin:6px 0 10px}
  .stu-vid{margin:6px 0 10px;max-width:560px}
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
  window.studioClose = function () { const o = $("stuOv"); if (o) o.remove(); CUR = null; clearTimeout(POLL); };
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
    if (g.missing && g.missing.length && !confirm(`${g.missing.join("、")} 没有参考图（没生成或超过 3 张），会只按文字描述。继续生成？`)) return;
    go();
  };
  window.stuSegPick = (sid, i) => call("PATCH", P() + "/segments/" + sid, { current: i });
  window.stuSegDel = (sid) => { if (confirm("删除这一段？")) call("DELETE", P() + "/segments/" + sid); };
  window.stuSegAdd = () => call("POST", P() + "/segments", { prompt: "", seconds: 10 });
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
        <button class="btn sm primary" ${s.busy ? "disabled" : ""} onclick="stuSlotGen('${Q(s.slot)}')">${s.busy ? '<span class="spin"></span> 生成中' : s.image ? "重新生成" : "生成"}</button>
        ${s.refs.length < 3 ? `<label class="btn sm fl">+ 参考图<input type="file" accept="image/*" multiple onchange="stuSlotFile('${Q(s.slot)}','ref',this)"/></label>` : ""}
        <label class="btn sm fl">用自己的图<input type="file" accept="image/*" onchange="stuSlotFile('${Q(s.slot)}','image',this)"/></label>
      </div>
      ${s.error ? `<div class="stu-err">${Q(s.error)}</div>` : ""}</div>`;
  }
  function segHTML(g, v) {
    const withPic = v.slots.filter((s) => s.image);
    const auto = g.refs === null || g.refs === undefined;
    const refsBox = `<div class="stu-refs" id="stuR-${Q(g.id)}"><label><input type="checkbox" data-auto ${auto ? "checked" : ""} onchange="stuSegRefs('${Q(g.id)}')"/>自动挑选</label>
      ${withPic.map((s) => `<label><input type="checkbox" data-slot="${Q(s.slot)}" ${g.send.includes(s.slot) ? "checked" : ""} ${auto ? "disabled" : ""} onchange="stuSegRefs('${Q(g.id)}')"/>${Q(s.slot)} ${Q(s.id)}</label>`).join("")}</div>`;
    const vid = g.current >= 0 && g.videos[g.current] ? `<video controls playsinline preload="metadata" src="${Q(artUrl(g.videos[g.current].path))}"></video>
      <div class="stu-bar"><a class="btn sm" href="${Q(artUrl(g.videos[g.current].path, true))}" download>下载</a>
      ${g.videos.length > 1 ? g.videos.map((x, i) => `<button class="btn sm ${i === g.current ? "primary" : ""}" onclick="stuSegPick('${Q(g.id)}',${i})">第 ${i + 1} 版</button>`).join("") : ""}</div>` : "";
    const busy = g.status === "running" || g.status === "queued";
    return `<div class="stu-seg">
      <div class="hd"><b style="flex:1"><input value="${Q(g.title)}" onchange="stuSegSave('${Q(g.id)}','title',this.value)" style="width:100%"/></b>
        <input type="number" min="3" max="15" value="${g.seconds}" style="width:64px" onchange="stuSegSave('${Q(g.id)}','seconds',+this.value)"/> 秒
        <select onchange="stuSegSave('${Q(g.id)}','orientation',this.value)"><option value="portrait" ${g.orientation === "portrait" ? "selected" : ""}>竖屏</option><option value="landscape" ${g.orientation === "landscape" ? "selected" : ""}>横屏</option></select>
        <button class="btn sm" title="删除这一段" onclick="stuSegDel('${Q(g.id)}')">✕</button></div>
      <textarea id="stuS-${Q(g.id)}" placeholder="视频提示词，用 @图片1 这样引用上面的角色和场景" onchange="stuSegSave('${Q(g.id)}','prompt',this.value)">${Q(g.prompt)}</textarea>
      <div class="stu-note">用到：${g.uses.length ? g.uses.map((x) => Q(x)).join("、") : "无"} · 发送参考图（最多 ${v.max_refs}）：${g.send.length ? g.send.map((x) => Q(x)).join("、") : "无"}
        ${g.missing.length ? ` · <span style="color:var(--bad,#e05050)">只按文字：${g.missing.map((x) => Q(x)).join("、")}</span>` : ""}${g.model ? ` · 模型 ${Q(g.model)}` : ""}${g.credits != null ? ` · 约 ${g.credits} 积分` : ""}</div>
      ${refsBox}
      <div class="stu-bar"><button class="btn sm primary" ${busy || !v.video_ready ? "disabled" : ""} title="${g.credits != null ? "每次约 " + g.credits + " 积分" : ""}" onclick="stuSegGen('${Q(g.id)}')">${busy ? '<span class="spin"></span> ' + STATUS[g.status] : g.videos.length ? "重新生成视频" : "生成视频"}</button>
        ${g.status === "done" ? '<span class="chip ok">已生成</span>' : ""}${g.status === "failed" ? '<span class="chip bad">失败</span>' : ""}</div>
      ${g.error ? `<div class="stu-err">${Q(g.error)}</div>` : ""}
      ${vid}</div>`;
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
        <div class="stu-note" style="margin-bottom:8px">主角/配角可以「+ 参考图」上传演员照片，生成时会保持脸和发型；满意的图会作为这个槽位的参考图用于所有片段。</div>
        <div class="stu-grid">${v.slots.map(slotHTML).join("")}</div>
        <div class="stu-bar" style="margin-top:10px"><button class="btn sm" onclick="stuSlotAdd()">+ 角色/场景</button></div></div>
      <div class="box"><h3>② 片段（每段 3–15 秒，一次生成一段）</h3>
        <div class="stu-note" style="margin-bottom:8px">提示词里的 @图片N 会换成「参考图1/2/3」并按顺序附上对应的图；超过 3 个时按 主角 → 配角 → 场景 → 群像 自动挑，也可以自己勾选。片段排队依次生成，间隔一会儿，避免触发风控。</div>
        <div class="stu-grid" style="grid-template-columns:repeat(auto-fill,minmax(420px,1fr))">${v.segments.map((g) => segHTML(g, v)).join("")}</div>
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

  if (/^#studio/.test(location.hash)) setTimeout(() => studioOpen((location.hash.split("/")[1]) || ""), 800);
})();
