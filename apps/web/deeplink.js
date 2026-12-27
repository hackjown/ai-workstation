/* 3.8 push deep links on the web. A Bark / ntfy push in "web" link mode opens <public url>/open/<path>; the server
   redirects that to /?open=<path> and this file routes it (the iOS app gets the same paths as aiw://<path>):
     task/<id>                     the task's own view (its thread)
     takeover/<machine>?task=<id>  that task's view, then the desktop takeover
     monitor/<watch id>            追踪, the watch highlighted (立即检查 on its row)
     chat[?m=<message id>]         the chat home, scrolled to that message when m is given (v3.9.14)
   window.aiwOpen(path) is the same router for anything else in the page. */
"use strict";
(function () {
  function parse(path) {
    const [p, q] = String(path || "").replace(/^\/+/, "").split("?");
    return { parts: p.split("/").filter(Boolean).map(decodeURIComponent), q: new URLSearchParams(q || "") };
  }
  async function threadOf(taskId) {
    const t = await api("GET", `/api/tasks/${encodeURIComponent(taskId)}`);
    return (t && (t.thread_id || (t.task || {}).thread_id)) || null;
  }
  async function aiwOpen(path) {
    const { parts, q } = parse(path), kind = parts[0] || "chat";
    try {
      if (kind === "task" || kind === "takeover") {
        const taskId = kind === "task" ? parts[1] : q.get("task");
        if (kind === "takeover" && parts[1] && typeof pickMachine === "function") { try { pickMachine(parts[1]); } catch (e) { /* ignore */ } }
        const tid = taskId ? await threadOf(taskId) : null;
        if (!tid) { if (kind === "takeover") { go("computer"); return; } throw new Error("找不到这个任务"); }
        await openThread(tid);
        if (kind === "takeover" && typeof toggleTakeover === "function") setTimeout(() => { if (!S.take) toggleTakeover(); }, 1200);
        return;
      }
      if (kind === "bots") {   // v3.9.57 bots?c=<conversation>
        if (q.get("c")) { BT.cid = q.get("c"); localStorage.setItem("aiw_bot_conv", q.get("c")); }
        if (q.get("g")) { BT.cid = null; BT.gid = null; localStorage.setItem("aiw_bot_conv", "g:" + q.get("g")); }   // v3.9.61 群聊
        go("bots"); return;
      }
      if (kind === "social") {
        const t = q.get("tab") || "";
        if (/^[a-f0-9]{32}$/.test(parts[1] || "")) {
          await socialOpen(parts[1], false, "", t); return;
        }
        const plat = ["douyin", "xhs", "wechat"].includes(parts[1] || "") ? parts[1] : "";
        await socialOpen("", false, plat, t); return;
      }
      if (kind === "xhs") {
        await socialOpen("", false, "xhs", q.get("tab") || "inbox"); return;
      }
      if (kind === "monitor") {
        go("tracking");
        const id = parts[1];
        for (let i = 0; i < 20 && id; i++) {   // the list loads async
          await new Promise((r) => setTimeout(r, 150));
          const b = document.querySelector(`#v-tracking [onclick*="'${CSS.escape(id)}'"]`);
          const row = b && b.closest(".item, .row, .card");
          if (row) { row.classList.add("deep-hit"); row.scrollIntoView({ block: "center", behavior: "smooth" }); return; }
        }
        return;
      }
      // chat (and anything unknown): the chat home at the newest message, or at ?m=<message id> (v3.9.14 search)
      go("home");
      if (typeof hShowChat === "function") hShowChat();
      if (q.get("m") && typeof hJumpTo === "function") setTimeout(() => hJumpTo(q.get("m")), 250);
    } catch (e) { if (typeof toast === "function") toast("没能打开通知里的内容：" + e.message); }
  }
  window.aiwOpen = aiwOpen;
  // v3.9.92: an aiw://… link inside a chat message (每日回顾's 原任务) opens in place on the web
  document.addEventListener("click", (e) => {
    const a = e.target && e.target.closest && e.target.closest('a[href^="aiw://"]');
    if (!a) return;
    e.preventDefault();
    aiwOpen(a.getAttribute("href").replace(/^aiw:\/\//i, ""));
  });
  const open = new URLSearchParams(location.search).get("open");
  if (open) {
    history.replaceState(null, "", location.pathname + location.hash);   // a reload must not route again
    setTimeout(() => aiwOpen(open), 400);   // after app.js / home.js have booted
  }
})();
