#!/usr/bin/env python3
"""抖音创作者中心 page probe. Runs ON the local VM (stdlib only) against the logged-in Chrome's
DevTools port (--remote-debugging-port=9222, or BrowserOS CDP). Shipped to ~/.config/aiw/douyin/probe.py.

  probe.py state   Inspects the active creator.douyin.com (preferred) or douyin.com tab:
                   url, title, logged-in Douyin ID / nickname, alerts/captcha/QR walls,
                   visible works (on content/manage) and visible comments (on interactive/comment).
                   Strictly read-only: never clicks or types.

Prints one JSON object.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import time
import urllib.request
from urllib.parse import urlparse

CDP = os.environ.get("VM_AGENT_CDP", "http://127.0.0.1:9222")
CREATOR_HOSTS = ("creator.douyin.com",)
DOUYIN_HOSTS = ("creator.douyin.com", "douyin.com", "iesdouyin.com")


class WS:
    """Minimal RFC 6455 client (stdlib only, same protocol as xhs_probe.py)."""

    def __init__(self, url: str, timeout: float = 10):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = self.sock.recv(4096)
            if not c:
                raise ConnectionError("handshake failed")
            head += c
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("handshake refused")
        self.buf = head.split(b"\r\n\r\n", 1)[1]
        self.ids = 0

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            c = self.sock.recv(65536)
            if not c:
                raise ConnectionError("closed")
            self.buf += c
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, data, op: int = 1):
        data = data.encode() if isinstance(data, str) else data
        n = len(data)
        hdr = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else
                                    bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else
                                    bytes([0x80 | 127]) + struct.pack(">Q", n))
        mask = os.urandom(4)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        parts = b""
        while True:
            b1, b2 = self._read(2)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 9:
                self.send(data, op=10)
                continue
            if op == 8:
                raise ConnectionError("closed by peer")
            parts += data
            if b1 & 0x80:
                return parts.decode(errors="replace")

    def call(self, method: str, params: dict | None = None, timeout: float = 15) -> dict:
        self.ids += 1
        mid = self.ids
        self.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            msg = json.loads(self.recv())
            if msg.get("method") == "Page.javascriptDialogOpening":
                # Auto-accept "Leave site?" (beforeunload) or alert dialogs so navigation never hangs
                self.ids += 1
                self.send(json.dumps({"id": self.ids, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result") or {}
        raise TimeoutError(method)

    def eval(self, expr: str, timeout: float = 10):
        res = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=timeout)
        return (res.get("result") or {}).get("value")

    def click_xy(self, x: float, y: float):
        x, y = float(x), float(y)
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        self.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})

    def press_key(self, key: str, code: str, vk: int, modifiers: int = 0):
        p = {"key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers}
        self.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **p})
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", **p})

    def insert_text(self, text: str):
        if text:
            self.call("Input.insertText", {"text": text})

    def select_all_delete(self):
        self.press_key("a", "KeyA", 65, modifiers=2)
        time.sleep(0.06)
        self.press_key("Backspace", "Backspace", 8)
        time.sleep(0.06)


STATE_JS = r"""
(() => {
  const vis = el => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0.05;
  };
  const T = el => (el && (el.innerText || el.textContent) || '').replace(/\s+/g, ' ').trim();
  const bodyText = (document.body ? document.body.innerText : '') || '';

  const alerts = [];
  const q = '[role=dialog],[role=alert],[aria-modal=true],[class*="toast"],[class*="Toast"],[class*="modal"],[class*="Modal"],' +
            '[class*="dialog"],[class*="Dialog"],[class*="captcha"],[class*="verify"],[class*="secsdk"],[class*="notice"],[class*="login"]';
  for (const el of document.querySelectorAll(q)) {
    if (alerts.length >= 12) break;
    if (!vis(el)) continue;
    const t = T(el);
    if (t && t.length < 400 && !alerts.includes(t)) alerts.push(t);
  }

  const frames = [...document.querySelectorAll('iframe')].filter(vis).map(f => f.src || '');
  const captcha = frames.some(s => /captcha|verify|secsdk|baxia|rmc\.bytedance/i.test(s)) ||
    [...document.querySelectorAll('#captcha_container, [id*="captcha"], [class*="captcha-verify"], [class*="secsdk-captcha"], [class*="slider-verify"]')].some(el => {
      if (!vis(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width >= 80 && r.height >= 80;
    });

  const qr = [...document.querySelectorAll('[class*="qrcode"], [class*="qr-code"], [class*="scan-login"], img[alt*="二维码"], canvas[class*="qr"]')].some(vis) ||
    /扫码登录|抖音扫码|打开抖音\s*扫一扫/.test(bodyText.slice(0, 1200));

  // Extract Douyin ID (抖音号) and nickname from creator center header/sidebar/body
  let owner = '';
  let owner_name = '';
  const idMatch = bodyText.match(/抖音号[：:\s]*([A-Za-z0-9_.\-]{2,64})/);
  if (idMatch) owner = idMatch[1].trim();
  const nameEl = document.querySelector('[class*="name-"][class*="avatar"], [class*="user-name"], [class*="nick-name"], [class*="author-name"], [class*="creator-name"], header [class*="name"]');
  if (nameEl && vis(nameEl)) owner_name = T(nameEl).slice(0, 60);

  // Also check localStorage / sessionStorage for cached creator profile (read-only)
  if (!owner || !owner_name) {
    try {
      for (const st of [localStorage, sessionStorage]) {
        for (let i = 0; i < Math.min(st.length, 60); i++) {
          const k = st.key(i) || '';
          if (!/user|creator|account|info|profile/i.test(k)) continue;
          const v = st.getItem(k) || '';
          if (v.length > 50000) continue;
          if (!owner) {
            const m = v.match(/"(?:unique_id|short_id|douyin_id)"\s*:\s*"([^"]{2,64})"/);
            if (m) owner = m[1];
          }
          if (!owner_name) {
            const m2 = v.match(/"(?:nickname|nick_name|name)"\s*:\s*"([^"]{1,60})"/);
            if (m2) owner_name = m2[1];
          }
        }
      }
    } catch (_) {}
  }

  // Parse numeric count like "1.2万" -> 12000
  const parseNum = raw => {
    if (!raw) return null;
    const s = String(raw).replace(/[,，\s]/g, '');
    const m = s.match(/^(\d+(?:\.\d+)?)(万|w|W|千|k|K)?$/);
    if (!m) return null;
    let n = parseFloat(m[1]);
    if (m[2] === '万' || m[2] === 'w' || m[2] === 'W') n *= 10000;
    else if (m[2] === '千' || m[2] === 'k' || m[2] === 'K') n *= 1000;
    return Math.round(n);
  };

  // Scrape visible works on creator.douyin.com/creator-micro/content/manage
  const works = [];
  if (location.href.includes('creator.douyin.com') && /content\/manage|content\/post|video/.test(location.href)) {
    const cards = [...document.querySelectorAll('[class*="video-card"], [class*="content-card"], [class*="item-card"], [class*="work-item"], [class*="article-card"], tbody tr')].filter(vis);
    for (const card of cards.slice(0, 30)) {
      const txt = T(card);
      if (!txt || txt.length < 4) continue;
      const a = card.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="item_id="]');
      const href = a ? (a.href || '') : '';
      let item_id = '';
      const im = href.match(/\/(?:video|note)\/(\d+)/) || href.match(/item_id=(\d+)/);
      if (im) item_id = im[1];
      const titleEl = card.querySelector('[class*="title"], [class*="desc"], [class*="content-text"], a');
      const title = T(titleEl || card).slice(0, 140);
      const extractMetric = re => {
        const mm = txt.match(re);
        return mm ? parseNum(mm[1]) : null;
      };
      const views = extractMetric(/(?:播放|浏览)[量数]?\s*[:：]?\s*(\d+(?:\.\d+)?[万wWkK千]?)/);
      const likes = extractMetric(/(?:点赞|赞)[量数]?\s*[:：]?\s*(\d+(?:\.\d+)?[万wWkK千]?)/);
      const comments = extractMetric(/评论[量数]?\s*[:：]?\s*(\d+(?:\.\d+)?[万wWkK千]?)/);
      const favorites = extractMetric(/收藏[量数]?\s*[:：]?\s*(\d+(?:\.\d+)?[万wWkK千]?)/);
      const isDraft = /草稿/.test(txt);
      const isReview = /审核中|发布中|处理中/.test(txt);
      works.push({
        item_id, url: href, title,
        status: isDraft ? 'draft' : (isReview ? 'reviewing' : 'published'),
        views, likes, comments, favorites
      });
    }
  }

  // Scrape visible comments on creator.douyin.com/creator-micro/interactive/comment
  const visible_comments = [];
  if (location.href.includes('creator.douyin.com') && /comment|interactive/.test(location.href)) {
    const rows = [...document.querySelectorAll('[class*="comment-item"], [class*="comment-card"], [class*="comment-row"], [data-comment-id], [class*="list-item"]')].filter(vis);
    for (const el of rows.slice(0, 80)) {
      const txt = T(el);
      if (!txt || txt.length < 2) continue;
      const cid = el.getAttribute('data-comment-id') || el.getAttribute('data-id') || el.id || '';
      const authorEl = el.querySelector('[class*="user-name"], [class*="author"], [class*="nick"], [class*="name"]');
      const contentEl = el.querySelector('[class*="content"], [class*="comment-text"], [class*="text-"]');
      const author = T(authorEl || {}).slice(0, 60);
      const content = T(contentEl || el).slice(0, 400);
      if (!content) continue;
      const linkEl = el.querySelector('a[href*="/video/"], a[href*="/note/"]');
      const post = linkEl ? (linkEl.href || '').split('?')[0] : 'all';
      const answered = /已回复|作者赞过|作者回复/.test(txt);
      visible_comments.push({
        comment_id: cid || ('dy_' + (author + ':' + content).slice(0, 64)),
        post,
        author: author || '抖音用户',
        content,
        answered
      });
    }
  }

  return JSON.stringify({
    owner, owner_name, url: location.href, title: (document.title || '').slice(0, 120),
    alerts, text: bodyText.slice(0, 4000), captcha_frame: captcha, qr_login: qr,
    works, visible_comments
  });
})()
"""


def _host_matches(url: str, hosts: tuple[str, ...]) -> bool:
    h = (urlparse(url or "").hostname or "").lower()
    return any(h == d or h.endswith("." + d) for d in hosts)


def _navigate_creator(target_url: str = "https://creator.douyin.com/creator-micro/home", *, activate: bool = True) -> dict:
    """Open or navigate a tab to creator.douyin.com via Chrome DevTools /json/new."""
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        return {"error": f"devtools not reachable: {e}"}
    creator = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    if creator:
        tab = creator[0]
        if activate:
            try:
                urllib.request.urlopen(CDP + "/json/activate/" + tab["id"], timeout=4).read()  # noqa: S310
            except Exception:
                pass
        return {"opened": True, "reused": True, "url": tab.get("url", "")}
    from urllib.parse import quote
    try:
        req = urllib.request.Request(CDP + "/json/new?" + quote(target_url, safe=":/?&="), method="PUT")
        with urllib.request.urlopen(req, timeout=6) as r:  # noqa: S310
            created = json.loads(r.read().decode())
        return {"opened": True, "reused": False, "url": created.get("url", target_url)}
    except Exception:
        try:
            with urllib.request.urlopen(CDP + "/json/new?" + quote(target_url, safe=":/?&="), timeout=6) as r:  # noqa: S310
                created = json.loads(r.read().decode())
            return {"opened": True, "reused": False, "url": created.get("url", target_url)}
        except Exception as e:
            return {"error": f"failed to open tab: {e}"}


def _upload_files(raw_files: list[str]) -> dict:
    """Attach local files directly to the creator.douyin.com <input type="file"> via CDP DOM.setFileInputFiles."""
    abs_files = []
    for p in raw_files or []:
        ap = os.path.abspath(os.path.expanduser(str(p).strip()))
        if not os.path.isfile(ap):
            return {"error": f"file not found: {ap}"}
        abs_files.append(ap)
    if not abs_files:
        return {"error": "no files specified"}
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        return {"error": f"devtools not reachable: {e}"}
    creator = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    if not creator:
        return {"error": "no creator.douyin.com tab open"}
    tab = creator[0]
    try:
        ws = WS(tab["webSocketDebuggerUrl"])
        doc = ws.call("DOM.getDocument", {"depth": -1, "pierce": True})
        root_id = (doc.get("root") or {}).get("nodeId")
        if not root_id:
            return {"error": "DOM root unavailable"}
        q = ws.call("DOM.querySelectorAll", {"nodeId": root_id, "selector": 'input[type="file"]'})
        node_ids = q.get("nodeIds") or []
        if not node_ids:
            return {"error": "no input[type=file] found on current page; navigate to upload page first", "url": tab.get("url", "")}
        want_video = any(f.lower().endswith(".mp4") for f in abs_files)
        chosen = node_ids[0]
        for nid in node_ids:
            try:
                attrs = (ws.call("DOM.getAttributes", {"nodeId": nid}).get("attributes") or [])
                amap = dict(zip(attrs[0::2], attrs[1::2]))
                acc = (amap.get("accept") or "").lower()
                if want_video and ("video" in acc or "mp4" in acc):
                    chosen = nid
                    break
                if not want_video and ("image" in acc or "jpg" in acc or "png" in acc):
                    chosen = nid
                    break
            except Exception:
                continue
        ws.call("DOM.setFileInputFiles", {"nodeId": chosen, "files": abs_files})
        return {"uploaded": True, "files": abs_files, "count": len(abs_files), "url": tab.get("url", "")}
    except Exception as e:
        return {"error": f"upload failed: {e}", "url": tab.get("url", "")}


def _probe_state(ws: WS) -> dict:
    try:
        return json.loads(ws.eval(STATE_JS) or "{}")
    except Exception as e:
        return {"error": str(e)[:200], "alerts": [], "text": ""}


def _classify_snap(snap: dict) -> str:
    url = snap.get("url") or ""
    title = snap.get("title") or ""
    alerts = " ".join(snap.get("alerts") or [])
    head = f"{title} {alerts}"
    body = snap.get("text") or ""
    import re as _re
    if _re.search(r"接收短信|短信验证|手机验证|实名认证|身份验证|为确保是本人操作|请输入当前手机号", head):
        return "verify"
    if _re.search(r"captcha|verify|secsdk|baxia", url, _re.I) or _re.search(r"安全验证|滑动验证|滑块|拼图|验证码|人机验证|拖动滑块", head) or snap.get("captcha_frame"):
        return "captcha"
    if _re.search(r"操作过于频繁|操作频繁|频率过快|请稍后再试|触发频控|风控", head):
        return "rate_limit"
    if _re.search(r"账号异常|涉嫌违规|功能已受限|禁言|封禁|违禁|处罚", head):
        return "account_warning"
    if _re.search(r"需要验证", head):
        return "verify"
    if _re.search(r"操作过于频繁|触发频控", body):
        return "rate_limit"
    if _re.search(r"拖动滑块完成拼图|请完成安全验证", body):
        return "captcha"
    if _re.search(r"/login|/passport", url, _re.I) or _re.search(r"扫码登录|登录抖音|请先登录", head) or snap.get("qr_login"):
        return "login"
    return "ok"


def _owner_ok(expected_id: str, expected_name: str, snap: dict) -> bool:
    def _n(v: str) -> str:
        return (v or "").strip().lstrip("@").casefold()
    wants = {w for w in (_n(expected_id), _n(expected_name)) if w}
    if not wants:
        return True
    obs = {o for o in (_n(snap.get("owner") or ""), _n(snap.get("owner_name") or "")) if o}
    if not obs:
        return True
    return bool(wants & obs)


def _publish_workflow(payload: dict, phase: str = "all") -> dict:
    """Deterministic Douyin Creator Center publish/draft workflow via Chrome CDP.
    Supports full run (`phase='all'`) or 3 live-checkpointed phases (`upload`, `fill`, `submit`)."""
    steps: list[str] = list(payload.get("steps") or [])
    kind = payload.get("kind") or "post"
    title = (payload.get("title") or "").strip()[:30]
    body = (payload.get("body") or "").strip()
    hashtags = [str(t).strip().lstrip("#") for t in (payload.get("hashtags") or []) if str(t).strip().lstrip("#")]
    raw_files = payload.get("files") or []
    identity = str(payload.get("identity") or "")
    account_name = str(payload.get("account_name") or "")

    abs_files = []
    if phase in ("all", "upload"):
        for p in raw_files:
            ap = os.path.abspath(os.path.expanduser(str(p).strip()))
            if not os.path.isfile(ap):
                return {"ok": False, "submitted": False, "step": "files", "error": f"本地素材不存在: {ap}", "steps": steps}
            abs_files.append(ap)
        if not abs_files:
            return {"ok": False, "submitted": False, "step": "files", "error": "缺少素材文件", "steps": steps}
    is_video = any(str(f).lower().endswith(".mp4") for f in (abs_files or raw_files))
    upload_url = (
        "https://creator.douyin.com/creator-micro/content/upload"
        if is_video else
        "https://creator.douyin.com/creator-micro/content/upload?default-tab=3"
    )

    # 1. Connect to creator.douyin.com page tab
    if phase in ("all", "upload"):
        nav_res = _navigate_creator(upload_url)
        if nav_res.get("error"):
            return {"ok": False, "submitted": False, "step": "connect", "state": "no_browser", "error": nav_res["error"], "steps": steps}
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "submitted": False, "step": "connect", "state": "no_browser", "error": str(e), "steps": steps}
    creator = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    if not creator:
        return {"ok": False, "submitted": False, "step": "connect", "state": "no_tab", "error": "未找到抖音创作者中心标签页", "steps": steps}
    # Prefer the publish editor tab during fill/submit if multiple creator tabs exist
    post_tabs = [t for t in creator if "/content/post/" in t.get("url", "") or "/content/upload" in t.get("url", "")]
    tab = (post_tabs[0] if post_tabs else creator[0]) if phase in ("fill", "submit") else creator[0]
    ws = WS(tab["webSocketDebuggerUrl"], timeout=20)
    try:
        ws.call("Page.enable")
    except Exception:
        pass
    try:
        ws.call("Page.bringToFront")
    except Exception:
        pass
    try:
        ws.call("Page.handleJavaScriptDialog", {"accept": True}, timeout=2)
    except Exception:
        pass
    try:
        ws.call("Browser.setPermission", {
            "permission": {"name": "geolocation"},
            "setting": "denied",
            "origin": "https://creator.douyin.com",
        })
    except Exception:
        pass

    if phase in ("all", "upload"):
        # Pre-flight login / captcha / account check
        snap = _probe_state(ws)
        st = _classify_snap(snap)
        if st != "ok":
            return {"ok": False, "submitted": False, "step": "preflight", "state": st, "url": snap.get("url", ""),
                    "alerts": snap.get("alerts") or [], "error": f"页面状态异常: {st}", "steps": steps}
        if not _owner_ok(identity, account_name, snap):
            return {"ok": False, "submitted": False, "step": "preflight", "state": "wrong_account",
                    "error": f"当前登录账号（{snap.get('owner') or snap.get('owner_name')}）与配置（{account_name} / {identity}）不一致", "steps": steps}
        steps.append("preflight:ok")

        # 2. Navigate to upload page (suppress beforeunload "Leave site?" dialogs first; fallback to a fresh tab)
        try:
            ws.eval("(() => { try { window.onbeforeunload = null; window.addEventListener('beforeunload', e => { e.stopImmediatePropagation(); }, true); } catch(_) {} return 1; })()", timeout=5)
        except Exception:
            pass
        try:
            ws.call("Page.navigate", {"url": upload_url}, timeout=20)
        except Exception as e:
            try:
                from urllib.parse import quote as _quote
                req = urllib.request.Request(CDP + "/json/new?" + _quote(upload_url, safe=":/?&="), method="PUT")
                with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310
                    new_tab = json.loads(r.read().decode())
                ws = WS(new_tab["webSocketDebuggerUrl"], timeout=20)
                try:
                    ws.call("Page.enable")
                    ws.call("Page.bringToFront")
                except Exception:
                    pass
                steps.append("navigate:fresh_tab")
            except Exception as e2:
                return {"ok": False, "submitted": False, "step": "navigate", "error": f"打开上传页失败: {e} / {e2}", "steps": steps}

        chosen_input = None
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.0)
            snap = _probe_state(ws)
            st = _classify_snap(snap)
            if st != "ok":
                return {"ok": False, "submitted": False, "step": "navigate", "state": st, "url": snap.get("url", ""),
                        "alerts": snap.get("alerts") or [], "error": f"上传页触发 {st}", "steps": steps}
            try:
                doc = ws.call("DOM.getDocument", {"depth": -1, "pierce": True})
                root_id = (doc.get("root") or {}).get("nodeId")
                if not root_id:
                    continue
                q = ws.call("DOM.querySelectorAll", {"nodeId": root_id, "selector": 'input[type="file"]'})
                nids = q.get("nodeIds") or []
                if not nids:
                    continue
                chosen_input = nids[0]
                for nid in nids:
                    try:
                        attrs = ws.call("DOM.getAttributes", {"nodeId": nid}).get("attributes") or []
                        acc = dict(zip(attrs[0::2], attrs[1::2])).get("accept", "").lower()
                        if is_video and ("video" in acc or "mp4" in acc):
                            chosen_input = nid
                            break
                        if not is_video and ("image" in acc or "jpg" in acc or "png" in acc):
                            chosen_input = nid
                            break
                    except Exception:
                        continue
                break
            except Exception:
                continue
        if not chosen_input:
            return {"ok": False, "submitted": False, "step": "upload_input", "error": "上传页未加载出文件上传控件", "steps": steps}

        try:
            ws.call("DOM.setFileInputFiles", {"nodeId": chosen_input, "files": abs_files})
        except Exception as e:
            return {"ok": False, "submitted": False, "step": "upload_inject", "error": f"注入素材失败: {e}", "steps": steps}
        steps.append(f"upload:{len(abs_files)} file(s)")
        if phase == "upload":
            return {"ok": True, "phase": "upload", "steps": steps}

    mounted_tags: list[str] = list(payload.get("tags_mounted") or [])
    if phase in ("all", "fill"):
        # 3. Wait for publish editor page & upload completion
        EDITOR_CHECK_JS = r"""
        (() => {
          const titleEl = document.querySelector('input[placeholder*="标题"]') || document.querySelector('.container-sGoJ9f input[type="text"]');
          const bodyEl = document.querySelector('.zone-container[contenteditable="true"]') || document.querySelector('[data-slate-editor="true"]') || document.querySelector('[contenteditable="true"]');
          const txt = (document.body ? document.body.innerText : '') || '';
          const uploading = txt.includes('取消上传') || /上传中\s*\d+%/.test(txt);
          const reupload = txt.includes('重新上传');
          const submitBtn = [...document.querySelectorAll('button')].find(b => {
            const t = (b.innerText || '').trim();
            return t === '发布' || t === '暂存离开';
          });
          return JSON.stringify({
            url: location.href,
            has_title: !!titleEl,
            has_body: !!bodyEl,
            has_submit: !!submitBtn,
            uploading,
            reupload,
          });
        })()
        """
        editor_t0 = time.time()
        editor_seen_at = 0.0
        ready = False
        while time.time() - editor_t0 < 120:
            time.sleep(1.2)
            try:
                st_now = _classify_snap(_probe_state(ws))
                if st_now != "ok":
                    return {"ok": False, "submitted": False, "step": "wait_editor", "state": st_now,
                            "error": f"等待上传完成时触发 {st_now}", "steps": steps}
                info = json.loads(ws.eval(EDITOR_CHECK_JS) or "{}")
                if info.get("has_title") and info.get("has_body") and info.get("has_submit"):
                    if not editor_seen_at:
                        editor_seen_at = time.time()
                    if (info.get("reupload") or not info.get("uploading")) and (time.time() - editor_seen_at >= 2.5):
                        ready = True
                        break
            except Exception:
                continue
        if not ready:
            return {"ok": False, "submitted": False, "step": "wait_editor", "error": "等待视频上传/发布表单超时（120秒）", "steps": steps}
        steps.append(f"editor_ready:{round(time.time() - editor_t0, 1)}s")

        # Dismiss any onboarding "我知道了" tooltip if present
        try:
            ws.eval(r"""(() => { for (const b of document.querySelectorAll('button')) { if ((b.innerText||'').trim()==='我知道了') b.click(); } })()""")
        except Exception:
            pass

        # 4. Fill Title (max 30 chars)
        TITLE_POS_JS = r"""
        (() => {
          const el = document.querySelector('input[placeholder*="标题"]') || document.querySelector('.container-sGoJ9f input[type="text"]');
          if (!el) return JSON.stringify({ok:false});
          el.scrollIntoView({block:'center'});
          const r = el.getBoundingClientRect();
          return JSON.stringify({ok:true, x:r.left+r.width/2, y:r.top+r.height/2});
        })()
        """
        tpos = json.loads(ws.eval(TITLE_POS_JS) or "{}")
        if not tpos.get("ok"):
            return {"ok": False, "submitted": False, "step": "title", "error": "找不到作品标题输入框", "steps": steps}
        ws.click_xy(tpos["x"], tpos["y"])
        time.sleep(0.15)
        ws.select_all_delete()
        ws.insert_text(title)
        time.sleep(0.25)
        got_title = ws.eval(r"""(() => { const el = document.querySelector('input[placeholder*="标题"]') || document.querySelector('.container-sGoJ9f input[type="text"]'); return el ? el.value : ''; })()""") or ""
        if title and got_title.strip() != title:
            ws.eval(
                f"(() => {{ const el = document.querySelector('input[placeholder*=\"标题\"]') || document.querySelector('.container-sGoJ9f input[type=\"text\"]');"
                f"if (!el) return; const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
                f"s.call(el, {json.dumps(title)}); el.dispatchEvent(new Event('input', {{bubbles:true}})); el.dispatchEvent(new Event('change', {{bubbles:true}})); }})()"
            )
            time.sleep(0.2)
        steps.append("title:ok")

        # 5. Fill Body + Mount every #话题 as a Douyin blue topic tag
        BODY_POS_JS = r"""
        (() => {
          const el = document.querySelector('.zone-container[contenteditable="true"]') || document.querySelector('[data-slate-editor="true"]') || document.querySelector('[contenteditable="true"]');
          if (!el) return JSON.stringify({ok:false});
          el.scrollIntoView({block:'center'});
          const r = el.getBoundingClientRect();
          return JSON.stringify({ok:true, x:r.left+Math.min(60, r.width/3), y:r.top+Math.min(28, r.height/2)});
        })()
        """
        bpos = json.loads(ws.eval(BODY_POS_JS) or "{}")
        if not bpos.get("ok"):
            return {"ok": False, "submitted": False, "step": "body", "error": "找不到作品简介输入框", "steps": steps}
        ws.click_xy(bpos["x"], bpos["y"])
        time.sleep(0.15)
        ws.select_all_delete()
        body_lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        for idx, ln in enumerate(body_lines):
            if idx > 0:
                ws.press_key("Enter", "Enter", 13)
                time.sleep(0.06)
            ws.insert_text(ln)
            time.sleep(0.08)

        mounted_tags = []
        MOVE_END_JS = r"""
        (() => {
          const el = document.querySelector('.zone-container[contenteditable="true"]') || document.querySelector('[data-slate-editor="true"]') || document.querySelector('[contenteditable="true"]');
          if (!el) return '';
          el.focus();
          try {
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            sel.removeAllRanges();
            sel.addRange(range);
          } catch (_) {}
          return (el.innerText || '').replace(/\u200b/g, '');
        })()
        """
        POPUP_CHECK_JS = r"""
        ((tag) => {
          const vis = el => {
            if (!el || !el.getBoundingClientRect) return false;
            const r = el.getBoundingClientRect();
            if (r.width < 40 || r.height < 18) return false;
            const s = getComputedStyle(el);
            return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0.1;
          };
          const popups = [...document.querySelectorAll('[class*="mention"],[class*="popover"],[class*="suggest"],[class*="topic-list"],[class*="hashTag"],[role="listbox"]')].filter(vis);
          for (const box of popups) {
            const t = (box.innerText || '').replace(/\s+/g, ' ').trim();
            if (t.includes('#' + tag) || t.includes(tag)) return JSON.stringify({open: true});
          }
          return JSON.stringify({open: false});
        })(%s)
        """
        if hashtags:
            if body_lines:
                ws.press_key("Enter", "Enter", 13)
                time.sleep(0.1)
            for tag in hashtags:
                cur_txt = ws.eval(MOVE_END_JS) or ""
                if cur_txt and not cur_txt[-1].isspace():
                    ws.press_key(" ", "Space", 32)
                    time.sleep(0.08)
                ws.insert_text("#" + tag)
                time.sleep(0.85)
                pop = json.loads(ws.eval(POPUP_CHECK_JS % json.dumps(tag)) or "{}")
                if pop.get("open"):
                    # Enter accepts the highlighted Douyin topic cleanly without clicking arbitrary DOM nodes
                    ws.press_key("Enter", "Enter", 13)
                    time.sleep(0.35)
                else:
                    ws.press_key(" ", "Space", 32)
                    time.sleep(0.25)
                after_txt = ws.eval(MOVE_END_JS) or ""
                if after_txt and not after_txt[-1].isspace():
                    ws.press_key(" ", "Space", 32)
                    time.sleep(0.1)
                mounted_tags.append("#" + tag)

        # Read-back verification: ensure no hashtag got mashed together (e.g. #tagAtagB)
        VERIFY_FIELDS_JS = r"""
        (() => {
          const tEl = document.querySelector('input[placeholder*="标题"]') || document.querySelector('.container-sGoJ9f input[type="text"]');
          const bEl = document.querySelector('.zone-container[contenteditable="true"]') || document.querySelector('[data-slate-editor="true"]') || document.querySelector('[contenteditable="true"]');
          return JSON.stringify({
            title: tEl ? (tEl.value || '').trim() : '',
            body: bEl ? (bEl.innerText || '').replace(/\u200b/g, '').trim() : '',
          });
        })()
        """
        vf = json.loads(ws.eval(VERIFY_FIELDS_JS) or "{}")
        import re as _re_tag
        tags_ok = all(bool(_re_tag.search(r"#" + _re_tag.escape(t) + r"(?:\s|$)", vf.get("body") or "")) for t in hashtags)
        if hashtags and not tags_ok:
            # Clean fallback rewrite using Space finalization only
            ws.click_xy(bpos["x"], bpos["y"])
            time.sleep(0.15)
            ws.select_all_delete()
            for idx, ln in enumerate(body_lines):
                if idx > 0:
                    ws.press_key("Enter", "Enter", 13)
                    time.sleep(0.06)
                ws.insert_text(ln)
                time.sleep(0.08)
            if body_lines:
                ws.press_key("Enter", "Enter", 13)
                time.sleep(0.08)
            for tag in hashtags:
                ws.eval(MOVE_END_JS)
                ws.insert_text("#" + tag)
                time.sleep(0.25)
                ws.press_key(" ", "Space", 32)
                time.sleep(0.25)
            vf = json.loads(ws.eval(VERIFY_FIELDS_JS) or "{}")
            steps.append("tags:clean_retry")

        if title and not (vf.get("title") or "").strip():
            return {"ok": False, "submitted": False, "step": "verify_fields", "error": "标题填入校验失败（页面标题框仍为空），已中止发布", "steps": steps}
        if (body or hashtags) and not (vf.get("body") or "").strip():
            return {"ok": False, "submitted": False, "step": "verify_fields", "error": "简介/话题填入校验失败（页面简介框仍为空），已中止发布", "steps": steps}

        steps.append(f"body+tags:{len(mounted_tags)}")
        if phase == "fill":
            return {"ok": True, "phase": "fill", "steps": steps, "tags_mounted": mounted_tags,
                    "title_verified": vf.get("title", ""), "body_len": len(vf.get("body", ""))}

    # 6. Wait for submit button enabled & click ONCE
    # Pre-submit guard: never publish if title or description is unexpectedly empty
    if title or body:
        pre_vf = json.loads(ws.eval(
            r"""(() => {
              const tEl = document.querySelector('input[placeholder*="标题"]') || document.querySelector('.container-sGoJ9f input[type="text"]');
              const bEl = document.querySelector('.zone-container[contenteditable="true"]') || document.querySelector('[data-slate-editor="true"]') || document.querySelector('[contenteditable="true"]');
              return JSON.stringify({
                title: tEl ? (tEl.value || '').trim() : '',
                body: bEl ? (bEl.innerText || '').replace(/\u200b/g, '').trim() : '',
              });
            })()"""
        ) or "{}")
        if title and not pre_vf.get("title"):
            return {"ok": False, "submitted": False, "step": "pre_submit_check", "error": "发布前校验发现标题框为空，已中止点击发布", "steps": steps}
        if body and not pre_vf.get("body"):
            return {"ok": False, "submitted": False, "step": "pre_submit_check", "error": "发布前校验发现简介框为空，已中止点击发布", "steps": steps}

    action_label = "暂存离开" if kind == "draft" else "发布"
    BTN_POS_JS = (
        "(() => {"
        f"  const label = {json.dumps(action_label)};"
        "  const btns = [...document.querySelectorAll('button')].filter(b => {"
        "    const r = b.getBoundingClientRect();"
        "    return r.width > 20 && r.height > 14 && (b.innerText || '').trim() === label;"
        "  });"
        "  if (!btns.length) return JSON.stringify({found:false});"
        "  const b = btns.find(x => x.type === 'submit') || btns[0];"
        "  b.scrollIntoView({block:'center'});"
        "  const r = b.getBoundingClientRect();"
        "  const txt = (document.body ? document.body.innerText : '') || '';"
        "  const busy = txt.includes('智能推荐封面生成中') || txt.includes('取消上传') || /上传中\\s*\\d+%/.test(txt);"
        "  return JSON.stringify({found:true, disabled:!!b.disabled || b.getAttribute('aria-disabled')==='true', busy, x:r.left+r.width/2, y:r.top+r.height/2});"
        "})()"
    )
    btn_pos = None
    wait_end = time.time() + 25
    while time.time() < wait_end:
        bp = json.loads(ws.eval(BTN_POS_JS) or "{}")
        if bp.get("found") and not bp.get("disabled") and not bp.get("busy"):
            btn_pos = bp
            break
        if bp.get("found") and not bp.get("disabled") and time.time() + 5 >= wait_end:
            btn_pos = bp
            break
        time.sleep(1.0)
    if not btn_pos:
        return {"ok": False, "submitted": False, "step": "submit_btn", "error": f"找不到可点击的「{action_label}」按钮", "steps": steps}

    # Final pre-submit safety check
    snap_pre = _probe_state(ws)
    st_pre = _classify_snap(snap_pre)
    if st_pre != "ok":
        return {"ok": False, "submitted": False, "step": "pre_submit", "state": st_pre,
                "alerts": snap_pre.get("alerts") or [], "error": f"提交前触发 {st_pre}", "steps": steps}

    time.sleep(1.2)
    ws.click_xy(btn_pos["x"], btn_pos["y"])
    steps.append(f"submit:{action_label}")

    # Wait up to 12s for redirect / toast / captcha
    submit_toast = ""
    redirected = False
    for _ in range(12):
        time.sleep(1.0)
        snap_post = _probe_state(ws)
        st_post = _classify_snap(snap_post)
        if st_post in ("captcha", "verify", "rate_limit", "account_warning"):
            return {"ok": False, "submitted": True, "step": "post_submit", "state": st_post,
                    "url": snap_post.get("url", ""), "alerts": snap_post.get("alerts") or [],
                    "error": f"点击{action_label}后触发 {st_post}", "steps": steps}
        cur_url = snap_post.get("url") or ""
        if "/content/manage" in cur_url or ("/content/post/" not in cur_url and "/content/upload" not in cur_url):
            redirected = True
            break
        alerts_txt = " ".join(snap_post.get("alerts") or [])
        if any(k in alerts_txt for k in ("发布成功", "已保存", "草稿", "提交成功")):
            submit_toast = alerts_txt[:120]
            redirected = True
            break
        if any(k in alerts_txt for k in ("请设置封面", "封面", "不能为空", "失败", "超出", "违规")):
            submit_toast = alerts_txt[:160]
            # Wait a moment to be sure it's not transient
            if "失败" in alerts_txt or "请设置" in alerts_txt or "不能为空" in alerts_txt:
                return {"ok": False, "submitted": False, "step": "submit_rejected",
                        "error": f"抖音页面提示：{submit_toast}", "steps": steps}

    # 7. Verify on content/manage
    manage_url = "https://creator.douyin.com/creator-micro/content/manage"
    matched_work = None
    try:
        if "/content/manage" not in (ws.eval("location.href") or ""):
            ws.call("Page.navigate", {"url": manage_url})
        time.sleep(4.0)
        msnap = _probe_state(ws)
        norm_title = "".join(title.split())
        for w in msnap.get("works") or []:
            wt = "".join((w.get("title") or "").split())
            if norm_title and wt and (norm_title in wt or wt in norm_title):
                matched_work = w
                break
    except Exception:
        pass
    steps.append("verify:found" if matched_work else ("verify:redirected" if redirected else "verify:pending"))

    status = ("stored" if kind == "draft" else "published") if (matched_work or redirected) else "reviewing"
    return {
        "ok": True,
        "submitted": True,
        "verified": bool(matched_work or redirected),
        "status": status,
        "title_filled": title,
        "tags_mounted": mounted_tags,
        "toast": submit_toast,
        "work": matched_work or {},
        "steps": steps,
    }


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    if cmd == "open":
        target = sys.argv[2] if len(sys.argv) > 2 else "https://creator.douyin.com/creator-micro/home"
        print(json.dumps(_navigate_creator(target), ensure_ascii=False))
        return
    if cmd == "upload":
        raw = sys.argv[2] if len(sys.argv) > 2 else "[]"
        try:
            files = json.loads(raw) if raw.strip().startswith("[") else [raw]
        except ValueError:
            files = [raw]
        print(json.dumps(_upload_files(files), ensure_ascii=False))
        return
    if cmd in ("publish", "wf_upload", "wf_fill", "wf_submit"):
        raw = sys.argv[2] if len(sys.argv) > 2 else ""
        try:
            payload = json.loads(base64.b64decode(raw).decode("utf-8"))
        except Exception as e:
            print(json.dumps({"ok": False, "submitted": False, "error": f"invalid payload: {e}"}, ensure_ascii=False))
            return
        phase = "all" if cmd == "publish" else cmd.split("_", 1)[1]
        print(json.dumps(_publish_workflow(payload, phase=phase), ensure_ascii=False))
        return
    if cmd in ("check_manage", "check_comments"):
        target_url = (
            "https://creator.douyin.com/creator-micro/interactive/comment"
            if cmd == "check_comments" else
            "https://creator.douyin.com/creator-micro/content/manage"
        )
        path_key = "/interactive/comment" if cmd == "check_comments" else "/content/manage"
        nav = _navigate_creator(target_url, activate=False)
        if nav.get("error"):
            print(json.dumps({"error": nav["error"]}, ensure_ascii=False))
            return
        try:
            with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
                tabs = json.loads(r.read().decode())
            creator = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), CREATOR_HOSTS)]
            if not creator:
                print(json.dumps({"url": "", "tabs": 0}, ensure_ascii=False))
                return
            ws = WS(creator[0]["webSocketDebuggerUrl"], timeout=15)
            try:
                ws.call("Page.enable")
                ws.eval("(() => { try { window.onbeforeunload = null; } catch(_) {} })()", timeout=3)
                if path_key not in (ws.eval("location.href") or ""):
                    ws.call("Page.navigate", {"url": target_url}, timeout=15)
                    time.sleep(3.5)
                else:
                    time.sleep(1.0)
            except Exception:
                pass
            snap = _probe_state(ws)
            print(json.dumps(snap, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"error": str(e)[:200]}, ensure_ascii=False))
        return
    if cmd != "state":
        print(json.dumps({"error": "usage: probe.py [state|open|upload|publish|wf_upload|wf_fill|wf_submit|check_manage|check_comments]"}))
        return
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310 - local DevTools only
            tabs = json.loads(r.read().decode())
    except Exception as e:
        print(json.dumps({"error": f"devtools not reachable: {e}"}))
        sys.exit(3)

    page_tabs = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), DOUYIN_HOSTS)]
    if not page_tabs:
        print(json.dumps({"url": "", "tabs": 0}))
        return

    # Prefer creator.douyin.com tabs over regular douyin.com tabs
    creator_tabs = [t for t in page_tabs if _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    chosen = creator_tabs[0] if creator_tabs else page_tabs[0]
    try:
        ws = WS(chosen["webSocketDebuggerUrl"])
        snap = json.loads(ws.eval(STATE_JS) or "{}")
    except Exception as e:
        snap = {"url": chosen.get("url"), "title": chosen.get("title"), "alerts": [], "text": "", "eval_error": str(e)[:200]}
    snap["tabs"] = len(page_tabs)
    print(json.dumps(snap, ensure_ascii=False))


if __name__ == "__main__":
    main()
