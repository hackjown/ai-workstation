#!/usr/bin/env python3
"""小红书 page probe & deterministic Creator Center publish workflow.
Runs ON the AIW local VM (stdlib only) against the logged-in Chrome's DevTools port
(--remote-debugging-port=9222, or BrowserOS CDP). Shipped to ~/.config/aiw/xhs/probe.py.

Subcommands:
  state          Inspect creator.xiaohongshu.com (preferred) or xiaohongshu.com tab.
  open <url>     Open or activate a creator.xiaohongshu.com tab.
  wf_upload <b>  Phase 1: preflight + open publish page + CDP DOM.setFileInputFiles.
  wf_fill <b>    Phase 2: wait editor ready + fill title/body + mount #话题 + verify.
  wf_submit <b>  Phase 3: pre-submit check + click 发布/暂存离开 once + verify note-manager.
  publish <b>    Run all 3 phases in one shot.
  check_manage   Navigate note-manager and return latest notes snapshot.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.request
from urllib.parse import quote, urlparse

CDP = os.environ.get("VM_AGENT_CDP", "http://127.0.0.1:9222")
CREATOR_HOSTS = ("creator.xiaohongshu.com",)
MAIN_HOSTS = ("www.xiaohongshu.com", "xiaohongshu.com", "xhslink.com")
HOSTS = ("creator.xiaohongshu.com", "xiaohongshu.com", "xhslink.com")


class WS:
    """Minimal RFC 6455 client (stdlib only)."""

    def __init__(self, url: str, timeout: float = 15):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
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
        hdr = bytes([0x80 | op]) + (
            bytes([0x80 | n]) if n < 126 else
            bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else
            bytes([0x80 | 127]) + struct.pack(">Q", n)
        )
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
        if res.get("exceptionDetails"):
            ex = res["exceptionDetails"]
            msg = (ex.get("exception") or {}).get("description") or ex.get("text") or "JS exception"
            raise RuntimeError(str(msg)[:240])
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
            '[class*="dialog"],[class*="Dialog"],[class*="captcha"],[class*="verify"],[class*="notice"],[class*="tip-"],[class*="login-container"]';
  const isNote = el => {
    const c = (typeof el.className === 'string' ? el.className : '') + ' ' + (el.id || '');
    return /note|comment|feed|mask/i.test(c) || !!el.querySelector('#noteContainer,[class*="note-"],[class*="comment"],[class*="feeds"]');
  };
  for (const el of document.querySelectorAll(q)) {
    if (alerts.length >= 12) break;
    if (!vis(el) || isNote(el)) continue;
    const t = T(el);
    if (t && t.length < 400 && !alerts.includes(t)) alerts.push(t);
  }

  const frames = [...document.querySelectorAll('iframe')].filter(vis).map(f => f.src || '');
  const captcha = frames.some(s => /captcha|verify|sec\./i.test(s)) ||
    [...document.querySelectorAll('[class*="captcha"] canvas, [class*="slider-verify"], #red-captcha')].some(el => {
      if (!vis(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width >= 80 && r.height >= 80;
    });

  const uid = el => (el?.href || '').split('/user/profile/')[1]?.split('?')[0] || '';
  let owner = uid(document.querySelector('a[href*="/user/profile/"].active-user, .user-avatar a[href*="/user/profile/"], .user.side-bar-component a[href*="/user/profile/"], .user-info .avatar-parent[href*="/user/profile/"]'));
  let owner_red_id = '';
  let owner_name = '';

  const redMatch = bodyText.match(/小红书号[：:\s]*([A-Za-z0-9_.\-]{2,64})/);
  if (redMatch) owner_red_id = redMatch[1].trim();
  const nameEl = document.querySelector('.account-name, .user-name, .name-box, [class*="user-name"], [class*="account-name"], [class*="nick-name"]');
  if (nameEl && vis(nameEl)) owner_name = T(nameEl).slice(0, 60);

  if (!owner || !owner_name || !owner_red_id) {
    try {
      for (const st of [localStorage, sessionStorage]) {
        for (let i = 0; i < Math.min(st.length, 60); i++) {
          const k = st.key(i) || '';
          if (!/user|creator|account|info|profile|red/i.test(k)) continue;
          const v = st.getItem(k) || '';
          if (v.length > 60000) continue;
          if (!owner) {
            const m = v.match(/"(?:userId|user_id|uid)"\s*:\s*"([a-f0-9]{20,32})"/i);
            if (m) owner = m[1];
          }
          if (!owner_red_id) {
            const m2 = v.match(/"(?:redId|red_id)"\s*:\s*"([^"]{2,64})"/i);
            if (m2) owner_red_id = m2[1];
          }
          if (!owner_name) {
            const m3 = v.match(/"(?:nickname|nick_name|userName|name)"\s*:\s*"([^"]{1,60})"/i);
            if (m3) owner_name = m3[1];
          }
        }
      }
    } catch (_) {}
  }

  const sidebarLoginBtn = [...document.querySelectorAll('.side-bar button, .side-bar a, .side-bar-component button, .login-btn')].some(el => vis(el) && /^登录$/.test(T(el)));
  const qr = [...document.querySelectorAll('[class*="qrcode"], [class*="qr-code"], img[class*="qr"]')].some(vis) ||
    /扫码登录|打开小红书.*扫一扫|APP扫码|登录后查看搜索结果/.test(bodyText.slice(0, 1200)) ||
    (!owner && sidebarLoginBtn && !location.hostname.includes('creator.'));

  const author = uid(document.querySelector('#noteContainer .author a[href*="/user/profile/"], .author-wrapper a[href*="/user/profile/"]'));
  const author_name = T(document.querySelector('#noteContainer .author-wrapper .username, .author-wrapper .username, #noteContainer .author .name, .author-wrapper .name') || {}).slice(0, 60);
  const note_title = T(document.querySelector('#detail-title, #noteContainer .title, .note-content .title') || {}).slice(0, 120);
  const description = T(document.querySelector('#detail-desc, #noteContainer .desc, .note-content .desc, .note-scroller .desc') || {});
  // Detect note media format & engagement metrics for viral pattern learning
  const noteScope = document.querySelector('#noteContainer, .note-container, .note-detail-mask') || document;
  const hasVideo = [...noteScope.querySelectorAll('video')].some(vis);
  const media_type = hasVideo ? 'video' : 'image';
  let image_count = 0;
  const fracEl = noteScope.querySelector('.fraction, [class*="fraction"]');
  const fracM = T(fracEl || {}).match(/(\d+)\s*\/\s*(\d+)/);
  if (fracM) {
    image_count = parseInt(fracM[2], 10) || 0;
  } else if (!hasVideo) {
    const slides = noteScope.querySelectorAll('.swiper-slide:not(.swiper-slide-duplicate), [class*="slider-item"], .img-container img');
    image_count = slides.length || (noteScope.querySelector('img[src*="xhscdn"]') ? 1 : 0);
  }
  const parseMetric = s => {
    const m = String(s || '').replace(/,/g, '').trim().match(/^(\d+(?:\.\d+)?)\s*(万|w|k|千)?$/i);
    if (!m) return 0;
    let v = parseFloat(m[1]);
    const u = (m[2] || '').toLowerCase();
    if (u === '万' || u === 'w') v *= 10000;
    else if (u === 'k' || u === '千') v *= 1000;
    return Math.round(v);
  };
  const engageScope = noteScope.querySelector('.engage-bar, .interact-container, .interaction-container') || noteScope;
  const note_likes = parseMetric(T(engageScope.querySelector('.like-wrapper .count, [class*="like"] .count') || {}));
  const note_collects = parseMetric(T(engageScope.querySelector('.collect-wrapper .count, [class*="collect"] .count') || {}));
  const note_comments_count = parseMetric(T(engageScope.querySelector('.chat-wrapper .count, [class*="chat"] .count') || {}));
  const coverImg = noteScope.querySelector('.swiper-slide:not(.swiper-slide-duplicate) img[src*="xhscdn"], img[src*="xhscdn"]');
  const cover_url = (coverImg && (coverImg.currentSrc || coverImg.src)) ? String(coverImg.currentSrc || coverImg.src).slice(0, 400) : '';
  const slide_urls = [...noteScope.querySelectorAll('.swiper-slide:not(.swiper-slide-duplicate) img[src*="xhscdn"], .img-container img[src*="xhscdn"]')]
    .map(im => String(im.currentSrc || im.src || '').slice(0, 400))
    .filter((u, i, arr) => u && arr.indexOf(u) === i)
    .slice(0, 4);
  const id = el => el?.id?.replace(/^comment-/, '') || '';
  const rows = [...document.querySelectorAll('.comment-item[id]')].filter(vis).slice(0, 100);
  const comments = rows.map(id), mine = [], answered = [];
  for (const el of rows) {
    if (!owner || uid(el.querySelector('a[href*="/user/profile/"]')) !== owner) continue;
    const parent = id(el.closest('.parent-comment')?.querySelector('.comment-item[id]'));
    if (parent && parent !== id(el)) answered.push(parent);
    mine.push({text: T(el.querySelector('.content') || {}), parent});
  }
  const replying = id(document.activeElement?.closest('.comment-item[id]')) ||
    document.activeElement?.closest('[data-reply-id]')?.getAttribute('data-reply-id') || '';
  const visible_comments = rows.filter(el => uid(el.querySelector('a[href*="/user/profile/"]')) !== owner)
    .map(el => ({
      comment_id: id(el),
      content: T(el.querySelector('.content') || {}).slice(0, 400),
      author: T(el.querySelector('.name') || {}).slice(0, 60),
      answered: answered.includes(id(el))
    }));

  // Scrape works + real views/comments/likes/favorites/shares on creator.xiaohongshu.com/new/note-manager
  const works = [];
  if (location.href.includes('creator.xiaohongshu.com') && /note-manager|note\/list/.test(location.href)) {
    const parseNum = s => {
      const m = String(s || '').replace(/,/g, '').trim().match(/^(\d+(?:\.\d+)?)\s*(万|w|k|千)?$/i);
      if (!m) return null;
      let v = parseFloat(m[1]);
      const u = (m[2] || '').toLowerCase();
      if (u === '万' || u === 'w') v *= 10000;
      else if (u === 'k' || u === '千') v *= 1000;
      return Math.round(v);
    };
    const cards = [...document.querySelectorAll('.note-card, [class*="note-item"], tr')].filter(vis).slice(0, 30);
    for (const card of cards) {
      const txt = T(card);
      if (!txt || txt.length < 4) continue;
      const titleEl = card.querySelector('.note-card__title, [class*="title"], .title, a[href*="/explore/"], a[href*="note"]');
      const title = T(titleEl || card).slice(0, 120);
      const a = card.querySelector('a[href*="/explore/"]');
      const href = a ? a.href : '';
      let item_id = '';
      const idM = href.match(/\/explore\/([a-f0-9]+)/i);
      if (idM) item_id = idM[1];
      if (!item_id) {
        try {
          const imp = card.getAttribute('data-impression') || '';
          const nm = imp.match(/"noteId"\s*:\s*"([a-f0-9]{16,32})"/i);
          if (nm) item_id = nm[1];
        } catch (_) {}
      }
      const statEls = [...card.querySelectorAll('.note-card__stat')];
      const nums = statEls.map(el => parseNum(T(el))).filter(v => v !== null);
      const isDraft = /草稿/.test(txt);
      const isReview = /审核中|发布中|处理中/.test(txt);
      if (title && !works.some(w => (item_id && w.item_id === item_id) || w.title === title)) {
        const w = {
          item_id,
          url: href || (item_id ? ('https://www.xiaohongshu.com/explore/' + item_id) : ''),
          title,
          status: isDraft ? 'draft' : (isReview ? 'reviewing' : 'published'),
        };
        // Verified Xiaohongshu Creator Center .note-card__stat order: [views, comments, likes, favorites, shares]
        if (nums.length >= 4) {
          w.views = nums[0];
          w.comments = nums[1];
          w.likes = nums[2];
          w.favorites = nums[3];
          if (nums.length >= 5) w.shares = nums[4];
        }
        works.push(w);
      }
    }
  }

  return JSON.stringify({
    owner, owner_red_id, owner_name, author, author_name, note_title, description,
    media_type, image_count, note_likes, note_collects, note_comments_count, cover_url, slide_urls,
    comments, mine, answered, replying,
    visible_comments, works, url: location.href, title: (note_title || document.title || '').slice(0, 120),
    alerts, text: bodyText.slice(0, 3500), captcha_frame: captcha, qr_login: qr,
  });
})()
"""


def _host_matches(url: str, hosts: tuple[str, ...]) -> bool:
    h = (urlparse(url or "").hostname or "").lower()
    return any(h == d or h.endswith("." + d) for d in hosts)


def _is_main_xhs(url: str) -> bool:
    return _host_matches(url, MAIN_HOSTS) and not _host_matches(url, CREATOR_HOSTS)


def _navigate_creator(target_url: str = "https://creator.xiaohongshu.com/publish/publish?from=menu&target=image") -> dict:
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        return {"error": f"devtools not reachable: {e}"}
    want_creator = _host_matches(target_url, CREATOR_HOSTS)
    matched = [
        t for t in tabs
        if t.get("type") == "page" and (
            _host_matches(t.get("url", ""), CREATOR_HOSTS) if want_creator else _is_main_xhs(t.get("url", ""))
        )
    ]
    if matched:
        tab = matched[0]
        try:
            urllib.request.urlopen(CDP + "/json/activate/" + tab["id"], timeout=4).read()  # noqa: S310
        except Exception:
            pass
        return {"opened": True, "reused": True, "url": tab.get("url", "")}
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
    if (re.search(r"/404(?:\b|\?)|error_code=300031", url, re.I)
            or re.search(r"当前笔记暂时无法浏览|你访问的页面不见了|请打开小红书\s*App\s*扫码查看|该笔记已被删除|笔记不见了", f"{head} {body[:600]}", re.I)):
        return "unavailable"
    if (re.search(r"/login|/signin", url, re.I)
            or re.search(r"登录后查看|扫码登录|登录小红书|请先登录|手机号登录|可用.{0,8}小红书.{0,8}扫码", head)
            or snap.get("qr_login")):
        return "login"
    if re.search(r"接收短信|短信验证|手机验证|实名认证|身份验证|为确保是本人操作|请输入当前手机号", head):
        return "verify"
    if (re.search(r"captcha|verify|sec\.", url, re.I)
            or re.search(r"安全验证|滑动验证|滑块|拼图|人机验证|拖动滑块|(?:输入|填写|图形|安全)验证码", head)
            or snap.get("captcha_frame")):
        return "captcha"
    if re.search(r"操作过于频繁|操作频繁|频率过快|请稍后再试|触发频控|风控", head):
        return "rate_limit"
    if re.search(r"账号异常|涉嫌违规|功能已受限|禁言|封禁|违禁|处罚", head):
        return "account_warning"
    if re.search(r"需要验证", head):
        return "verify"
    if re.search(r"操作过于频繁|触发频控", body):
        return "rate_limit"
    if re.search(r"拖动滑块完成拼图|请完成安全验证", body):
        return "captcha"
    return "ok"


def _owner_ok(expected_id: str, expected_name: str, snap: dict) -> bool:
    def _n(v: str) -> str:
        return (v or "").strip().lstrip("@").casefold()
    wants = {w for w in (_n(expected_id), _n(expected_name)) if w}
    if not wants:
        return True
    obs = {o for o in (_n(snap.get("owner") or ""), _n(snap.get("owner_red_id") or ""), _n(snap.get("owner_name") or "")) if o}
    if not obs:
        return True
    return bool(wants & obs)


def _fit_xhs_body(body: str, hashtags: list[str], max_total: int = 990) -> str:
    """Keep Xiaohongshu body + trailing #hashtags within Xiaohongshu's 1000-char editor cap,
    trimming cleanly at paragraph/sentence boundaries while preserving all hashtags."""
    clean = (body or "").strip()
    if not clean:
        return ""
    tag_cost = sum(len(t) + 2 for t in (hashtags or [])) + (2 if hashtags else 0)
    budget = max(120, max_total - tag_cost)
    if len(clean) <= budget:
        return clean
    cut = clean[:budget]
    for sep in ("\n\n", "\n", "。", "！", "？", "；"):
        idx = cut.rfind(sep)
        if idx >= int(budget * 0.65):
            return cut[: idx + (1 if sep in ("。", "！", "？") else 0)].strip()
    return cut.rstrip("，,、；;：: ") + "…"


def _find_xhs_submit_btn(ws: WS, label: str) -> dict:
    """Find 发布 / 暂存离开 button, piercing Xiaohongshu's closed shadow root `<xhs-publish-btn>` via CDP DOM."""
    try:
        doc = ws.call("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=10)
        root = doc.get("root") or {}

        def _text_of(n: dict) -> str:
            parts = []
            if n.get("nodeType") == 3:
                parts.append(n.get("nodeValue") or "")
            for ch in n.get("children") or []:
                parts.append(_text_of(ch))
            for sr in n.get("shadowRoots") or []:
                parts.append(_text_of(sr))
            return "".join(parts)

        found_node = None

        def _walk(n: dict, inside_host: bool = False):
            nonlocal found_node
            if found_node is not None:
                return
            name = (n.get("nodeName") or "").upper()
            in_h = inside_host or name == "XHS-PUBLISH-BTN"
            if in_h and name == "BUTTON":
                txt = re.sub(r"\s+", "", _text_of(n))
                if txt == label:
                    found_node = n
                    return
            for sr in n.get("shadowRoots") or []:
                _walk(sr, in_h)
            for ch in n.get("children") or []:
                _walk(ch, in_h)

        _walk(root)
        if found_node and found_node.get("nodeId"):
            attrs_list = found_node.get("attributes") or []
            attrs = dict(zip(attrs_list[0::2], attrs_list[1::2]))
            cls = attrs.get("class") or ""
            disabled = ("disabled" in attrs) or (attrs.get("aria-disabled") == "true") or ("loading" in cls)
            bm = ws.call("DOM.getBoxModel", {"nodeId": found_node["nodeId"]}, timeout=6)
            quad = (bm.get("model") or {}).get("border") or (bm.get("model") or {}).get("content") or []
            if len(quad) >= 8:
                xs = [quad[0], quad[2], quad[4], quad[6]]
                ys = [quad[1], quad[3], quad[5], quad[7]]
                w = max(xs) - min(xs)
                h = max(ys) - min(ys)
                if w > 10 and h > 10:
                    return {
                        "found": True,
                        "disabled": disabled,
                        "x": (min(xs) + max(xs)) / 2.0,
                        "y": (min(ys) + max(ys)) / 2.0,
                        "via": "shadow_dom",
                    }
    except Exception:
        pass

    # Fallback: light DOM button search
    BTN_POS_JS = (
        "(() => {"
        f"  const label = {json.dumps(label)};"
        "  const btns = [...document.querySelectorAll('button')].filter(b => {"
        "    const r = b.getBoundingClientRect();"
        "    return r.width > 20 && r.height > 14 && (b.innerText || '').replace(/\\s+/g,'') === label;"
        "  });"
        "  if (!btns.length) return JSON.stringify({found:false});"
        "  const b = btns[0];"
        "  b.scrollIntoView({block:'center'});"
        "  const r = b.getBoundingClientRect();"
        "  return JSON.stringify({found:true, disabled:!!b.disabled || b.getAttribute('aria-disabled')==='true', x:r.left+r.width/2, y:r.top+r.height/2, via:'light_dom'});"
        "})()"
    )
    try:
        return json.loads(ws.eval(BTN_POS_JS) or "{}")
    except Exception:
        return {"found": False}


def _publish_workflow(payload: dict, phase: str = "all") -> dict:
    """Deterministic Xiaohongshu Creator Center publish/draft workflow via Chrome CDP."""
    steps: list[str] = list(payload.get("steps") or [])
    kind = payload.get("kind") or "post"
    title = (payload.get("title") or "").strip()[:20]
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
        "https://creator.xiaohongshu.com/publish/publish?from=menu&target=video"
        if is_video else
        "https://creator.xiaohongshu.com/publish/publish?from=menu&target=image"
    )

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
        return {"ok": False, "submitted": False, "step": "connect", "state": "no_tab", "error": "未找到小红书创作者中心标签页", "steps": steps}
    pub_tabs = [t for t in creator if "/publish/" in t.get("url", "")]
    tab = (pub_tabs[0] if pub_tabs else creator[0]) if phase in ("fill", "submit") else creator[0]
    ws = WS(tab["webSocketDebuggerUrl"], timeout=20)
    for m, p in (("Page.enable", {}), ("Page.bringToFront", {}), ("Page.handleJavaScriptDialog", {"accept": True})):
        try:
            ws.call(m, p, timeout=3)
        except Exception:
            pass
    try:
        ws.call("Browser.setPermission", {
            "permission": {"name": "geolocation"},
            "setting": "denied",
            "origin": "https://creator.xiaohongshu.com",
        })
    except Exception:
        pass

    if phase in ("all", "upload"):
        snap = _probe_state(ws)
        st = _classify_snap(snap)
        if st != "ok":
            return {"ok": False, "submitted": False, "step": "preflight", "state": st, "url": snap.get("url", ""),
                    "alerts": snap.get("alerts") or [], "error": f"页面状态异常: {st}", "steps": steps}
        if not _owner_ok(identity, account_name, snap):
            return {"ok": False, "submitted": False, "step": "preflight", "state": "wrong_account",
                    "error": f"当前登录小红书账号（{snap.get('owner_name') or snap.get('owner_red_id') or snap.get('owner')}）与配置（{account_name} / {identity}）不一致", "steps": steps}
        steps.append("preflight:ok")

        try:
            ws.eval("(() => { try { window.onbeforeunload = null; window.addEventListener('beforeunload', e => { e.stopImmediatePropagation(); }, true); } catch(_) {} return 1; })()", timeout=5)
        except Exception:
            pass
        try:
            ws.call("Page.navigate", {"url": upload_url}, timeout=20)
        except Exception as e:
            try:
                req = urllib.request.Request(CDP + "/json/new?" + quote(upload_url, safe=":/?&="), method="PUT")
                with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310
                    new_tab = json.loads(r.read().decode())
                ws = WS(new_tab["webSocketDebuggerUrl"], timeout=20)
                ws.call("Page.enable")
                ws.call("Page.bringToFront")
                steps.append("navigate:fresh_tab")
            except Exception as e2:
                return {"ok": False, "submitted": False, "step": "navigate", "error": f"打开小红书发布页失败: {e} / {e2}", "steps": steps}

        # Wait for publish page, ensure 上传图文 / 上传视频 tab is active, then inject files via CDP
        tab_label = "上传视频" if is_video else "上传图文"
        chosen_input = None
        deadline = time.time() + 30
        tab_clicked = False
        while time.time() < deadline:
            time.sleep(1.0)
            snap = _probe_state(ws)
            st = _classify_snap(snap)
            if st != "ok":
                return {"ok": False, "submitted": False, "step": "navigate", "state": st, "url": snap.get("url", ""),
                        "alerts": snap.get("alerts") or [], "error": f"发布页触发 {st}", "steps": steps}
            if not tab_clicked:
                try:
                    tpos = json.loads(ws.eval(
                        f"(() => {{ const el = [...document.querySelectorAll('span,div,button')].find(x => (x.innerText||'').trim()==={json.dumps(tab_label)} && x.getBoundingClientRect().width>20 && x.getBoundingClientRect().height>14 && x.getBoundingClientRect().height<70); if(!el) return JSON.stringify({{ok:false}}); const r=el.getBoundingClientRect(); return JSON.stringify({{ok:true,x:r.left+r.width/2,y:r.top+r.height/2}}); }})()"
                    ) or "{}")
                    if tpos.get("ok"):
                        ws.click_xy(tpos["x"], tpos["y"])
                        tab_clicked = True
                        time.sleep(0.8)
                except Exception:
                    pass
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
                        if not is_video and ("image" in acc or "jpg" in acc or "png" in acc or "jpeg" in acc):
                            chosen_input = nid
                            break
                    except Exception:
                        continue
                break
            except Exception:
                continue
        if not chosen_input:
            return {"ok": False, "submitted": False, "step": "upload_input", "error": "小红书发布页未加载出上传控件", "steps": steps}

        try:
            ws.call("DOM.setFileInputFiles", {"nodeId": chosen_input, "files": abs_files})
        except Exception as e:
            return {"ok": False, "submitted": False, "step": "upload_inject", "error": f"注入素材失败: {e}", "steps": steps}
        steps.append(f"upload:{len(abs_files)} file(s)")
        if phase == "upload":
            return {"ok": True, "phase": "upload", "steps": steps}

    mounted_tags: list[str] = list(payload.get("tags_mounted") or [])
    if phase in ("all", "fill"):
        EDITOR_CHECK_JS = r"""
        (() => {
          const tEl = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], input.d-text, .d-text input');
          const bEl = document.querySelector('#post-textarea, .ql-editor[contenteditable="true"], .tiptap[contenteditable="true"], .ProseMirror[contenteditable="true"], [contenteditable="true"]');
          const txt = (document.body ? document.body.innerText : '') || '';
          const uploading = /上传中\s*\d+%|转码中/.test(txt);
          const shadowHost = document.querySelector('xhs-publish-btn');
          const submitBtn = shadowHost || [...document.querySelectorAll('button')].find(b => {
            const t = (b.innerText || '').replace(/\s+/g, '');
            return t === '发布' || t === '暂存离开';
          });
          return JSON.stringify({has_title: !!tEl, has_body: !!bEl, has_submit: !!submitBtn, uploading});
        })()
        """
        t0 = time.time()
        seen_at = 0.0
        ready = False
        while time.time() - t0 < 90:
            time.sleep(1.2)
            try:
                st_now = _classify_snap(_probe_state(ws))
                if st_now != "ok":
                    return {"ok": False, "submitted": False, "step": "wait_editor", "state": st_now,
                            "error": f"等待上传完成时触发 {st_now}", "steps": steps}
                info = json.loads(ws.eval(EDITOR_CHECK_JS) or "{}")
                if info.get("has_title") and info.get("has_body") and info.get("has_submit"):
                    if not seen_at:
                        seen_at = time.time()
                    if not info.get("uploading") and (time.time() - seen_at >= 2.2):
                        ready = True
                        break
            except Exception:
                continue
        if not ready:
            return {"ok": False, "submitted": False, "step": "wait_editor", "error": "等待小红书图文表单就绪超时", "steps": steps}
        steps.append(f"editor_ready:{round(time.time() - t0, 1)}s")

        # Fill Title (<= 20 chars)
        TITLE_POS_JS = r"""
        (() => {
          const el = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .d-text input');
          if (!el) return JSON.stringify({ok:false});
          el.scrollIntoView({block:'center'});
          const r = el.getBoundingClientRect();
          return JSON.stringify({ok:true, x:r.left+r.width/2, y:r.top+r.height/2});
        })()
        """
        tpos = json.loads(ws.eval(TITLE_POS_JS) or "{}")
        if not tpos.get("ok"):
            return {"ok": False, "submitted": False, "step": "title", "error": "找不到小红书标题输入框", "steps": steps}
        ws.click_xy(tpos["x"], tpos["y"])
        time.sleep(0.15)
        ws.select_all_delete()
        ws.insert_text(title)
        time.sleep(0.25)
        got_title = ws.eval(r"""(() => { const el = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .d-text input'); return el ? el.value : ''; })()""") or ""
        if title and got_title.strip() != title:
            ws.eval(
                f"(() => {{ const el = document.querySelector('input[placeholder*=\"填写标题\"], input[placeholder*=\"标题\"], .d-text input');"
                f"if (!el) return; const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
                f"s.call(el, {json.dumps(title)}); el.dispatchEvent(new Event('input', {{bubbles:true}})); el.dispatchEvent(new Event('change', {{bubbles:true}})); }})()"
            )
            time.sleep(0.2)
        steps.append("title:ok")

        # Fill Body + Mount every #话题 cleanly
        BODY_SEL = '#post-textarea, .ql-editor[contenteditable="true"], .tiptap[contenteditable="true"], .ProseMirror[contenteditable="true"], [contenteditable="true"]'
        BODY_POS_JS = f"""
        (() => {{
          const el = document.querySelector({json.dumps(BODY_SEL)});
          if (!el) return JSON.stringify({{ok:false}});
          el.scrollIntoView({{block:'center'}});
          const r = el.getBoundingClientRect();
          return JSON.stringify({{ok:true, x:r.left+Math.min(60, r.width/3), y:r.top+Math.min(28, r.height/2)}});
        }})()
        """
        bpos = json.loads(ws.eval(BODY_POS_JS) or "{}")
        if not bpos.get("ok"):
            return {"ok": False, "submitted": False, "step": "body", "error": "找不到小红书正文输入框", "steps": steps}
        ws.click_xy(bpos["x"], bpos["y"])
        time.sleep(0.15)
        ws.select_all_delete()
        fit_body = _fit_xhs_body(body, hashtags)
        if len(fit_body) < len(body):
            steps.append(f"body:fit_{len(fit_body)}")
        body_lines = [ln.strip() for ln in fit_body.splitlines() if ln.strip()]
        for idx, ln in enumerate(body_lines):
            if idx > 0:
                ws.press_key("Enter", "Enter", 13)
                time.sleep(0.06)
            ws.insert_text(ln)
            time.sleep(0.08)

        MOVE_END_JS = f"""
        (() => {{
          const el = document.querySelector({json.dumps(BODY_SEL)});
          if (!el) return '';
          el.focus();
          try {{
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            sel.removeAllRanges();
            sel.addRange(range);
          }} catch (_) {{}}
          return (el.innerText || '').replace(/\\u200b/g, '');
        }})()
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
          const popups = [...document.querySelectorAll('#creator-editor-topic-container, [class*="topic-list"], [class*="mention"], [class*="popover"], [class*="suggest"], [role="listbox"]')].filter(vis);
          for (const box of popups) {
            const t = (box.innerText || '').replace(/\s+/g, ' ').trim();
            if (t.includes('#' + tag) || t.includes(tag)) return JSON.stringify({open: true});
          }
          return JSON.stringify({open: false});
        })(%s)
        """
        mounted_tags = []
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

        VERIFY_JS = f"""
        (() => {{
          const tEl = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .d-text input');
          const bEl = document.querySelector({json.dumps(BODY_SEL)});
          return JSON.stringify({{
            title: tEl ? (tEl.value || '').trim() : '',
            body: bEl ? (bEl.innerText || '').replace(/\\u200b/g, '').trim() : '',
          }});
        }})()
        """
        vf = json.loads(ws.eval(VERIFY_JS) or "{}")
        tags_ok = all(bool(re.search(r"#" + re.escape(t) + r"(?:\s|$|\[话题\])", vf.get("body") or "")) for t in hashtags)
        if hashtags and not tags_ok:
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
            vf = json.loads(ws.eval(VERIFY_JS) or "{}")
            steps.append("tags:clean_retry")

        if title and not (vf.get("title") or "").strip():
            return {"ok": False, "submitted": False, "step": "verify_fields", "error": "标题填入校验失败（标题框为空），已中止发布", "steps": steps}
        if (body or hashtags) and not (vf.get("body") or "").strip():
            return {"ok": False, "submitted": False, "step": "verify_fields", "error": "正文/话题填入校验失败（正文框为空），已中止发布", "steps": steps}
        steps.append(f"body+tags:{len(mounted_tags)}")
        if phase == "fill":
            return {"ok": True, "phase": "fill", "steps": steps, "tags_mounted": mounted_tags}

    # Phase 3: Pre-submit check + click 发布/暂存离开 ONCE + verify note-manager
    BODY_SEL = '#post-textarea, .ql-editor[contenteditable="true"], .tiptap[contenteditable="true"], .ProseMirror[contenteditable="true"], [contenteditable="true"]'
    if title or body:
        pre_vf = json.loads(ws.eval(
            f"""(() => {{
              const tEl = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .d-text input');
              const bEl = document.querySelector({json.dumps(BODY_SEL)});
              return JSON.stringify({{
                title: tEl ? (tEl.value || '').trim() : '',
                body: bEl ? (bEl.innerText || '').replace(/\\u200b/g, '').trim() : '',
              }});
            }})()"""
        ) or "{}")
        if title and not pre_vf.get("title"):
            return {"ok": False, "submitted": False, "step": "pre_submit_check", "error": "发布前校验发现标题框为空，已中止点击发布", "steps": steps}
        if body and not pre_vf.get("body"):
            return {"ok": False, "submitted": False, "step": "pre_submit_check", "error": "发布前校验发现正文框为空，已中止点击发布", "steps": steps}

    action_label = "暂存离开" if kind == "draft" else "发布"
    btn_pos = None
    wait_end = time.time() + 20
    while time.time() < wait_end:
        bp = _find_xhs_submit_btn(ws, action_label)
        if bp.get("found") and not bp.get("disabled"):
            btn_pos = bp
            break
        time.sleep(1.0)
    if not btn_pos:
        return {"ok": False, "submitted": False, "step": "submit_btn", "error": f"找不到可点击的「{action_label}」按钮", "steps": steps}

    snap_pre = _probe_state(ws)
    st_pre = _classify_snap(snap_pre)
    if st_pre != "ok":
        return {"ok": False, "submitted": False, "step": "pre_submit", "state": st_pre,
                "alerts": snap_pre.get("alerts") or [], "error": f"提交前触发 {st_pre}", "steps": steps}

    time.sleep(1.2)
    ws.click_xy(btn_pos["x"], btn_pos["y"])
    steps.append(f"submit:{action_label}")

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
        if "/note-manager" in cur_url or "/publish/success" in cur_url:
            redirected = True
            break
        alerts_txt = " ".join(snap_post.get("alerts") or [])
        if any(k in alerts_txt for k in ("发布成功", "已保存", "草稿", "提交成功")):
            submit_toast = alerts_txt[:120]
            redirected = True
            break
        if any(k in alerts_txt for k in ("不能为空", "失败", "超出", "违规", "敏感")):
            submit_toast = alerts_txt[:160]
            return {"ok": False, "submitted": False, "step": "submit_rejected",
                    "error": f"小红书页面提示：{submit_toast}", "steps": steps}

    manage_url = "https://creator.xiaohongshu.com/new/note-manager"
    matched_work = None
    try:
        if "/note-manager" not in (ws.eval("location.href") or ""):
            ws.call("Page.navigate", {"url": manage_url}, timeout=15)
        time.sleep(3.5)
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
        target = sys.argv[2] if len(sys.argv) > 2 else "https://creator.xiaohongshu.com/publish/publish?from=menu&target=image"
        print(json.dumps(_navigate_creator(target), ensure_ascii=False))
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
    if cmd == "check_manage":
        manage_url = "https://creator.xiaohongshu.com/new/note-manager"
        nav = _navigate_creator(manage_url)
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
                if "/note-manager" not in (ws.eval("location.href") or ""):
                    ws.call("Page.navigate", {"url": manage_url}, timeout=15)
                for _ in range(8):
                    time.sleep(1.0)
                    snap = _probe_state(ws)
                    if snap.get("works") or _classify_snap(snap) != "ok":
                        break
                print(json.dumps(snap, ensure_ascii=False))
                return
            except Exception:
                pass
            print(json.dumps(_probe_state(ws), ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"error": str(e)[:200]}, ensure_ascii=False))
        return
    if cmd == "state_main":
        try:
            with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
                tabs = json.loads(r.read().decode())
        except Exception as e:
            print(json.dumps({"error": f"devtools not reachable: {e}"}))
            sys.exit(3)
        main_tabs = [t for t in tabs if t.get("type") == "page" and _is_main_xhs(t.get("url", ""))]
        if not main_tabs:
            nav = _navigate_creator("https://www.xiaohongshu.com/explore")
            if nav.get("error"):
                print(json.dumps({"error": nav["error"]}))
                return
            time.sleep(2.5)
            with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
                tabs = json.loads(r.read().decode())
            main_tabs = [t for t in tabs if t.get("type") == "page" and _is_main_xhs(t.get("url", ""))]
        if not main_tabs:
            print(json.dumps({"url": "", "tabs": 0}))
            return
        try:
            ws = WS(main_tabs[0]["webSocketDebuggerUrl"], timeout=12)
            snap = json.loads(ws.eval(STATE_JS) or "{}")
        except Exception as e:
            snap = {"url": main_tabs[0].get("url"), "title": main_tabs[0].get("title"), "alerts": [], "text": "", "eval_error": str(e)[:200]}
        snap["tabs"] = len(main_tabs)
        print(json.dumps(snap, ensure_ascii=False))
        return
    if cmd in ("nav_main", "feed", "viral_feed", "click_like", "send_comment"):
        try:
            with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
                tabs = json.loads(r.read().decode())
        except Exception as e:
            print(json.dumps({"ok": False, "error": f"devtools not reachable: {e}"}))
            sys.exit(3)
        main_tabs = [t for t in tabs if t.get("type") == "page" and _is_main_xhs(t.get("url", ""))]
        if not main_tabs:
            nav = _navigate_creator("https://www.xiaohongshu.com/explore")
            if nav.get("error"):
                print(json.dumps({"ok": False, "error": nav["error"]}))
                return
            time.sleep(2.5)
            with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
                tabs = json.loads(r.read().decode())
            main_tabs = [t for t in tabs if t.get("type") == "page" and _is_main_xhs(t.get("url", ""))]
        if not main_tabs:
            print(json.dumps({"ok": False, "error": "no xiaohongshu.com tab"}))
            return
        tab = main_tabs[0]
        try:
            urllib.request.urlopen(CDP + "/json/activate/" + tab["id"], timeout=4).read()  # noqa: S310
        except Exception:
            pass
        ws = WS(tab["webSocketDebuggerUrl"], timeout=18)
        for m, p in (("Page.enable", {}), ("Page.bringToFront", {})):
            try:
                ws.call(m, p, timeout=3)
            except Exception:
                pass
        if cmd == "nav_main":
            target = (sys.argv[2] if len(sys.argv) > 2 else "https://www.xiaohongshu.com/explore").strip()
            if not target.startswith("http"):
                target = "https://www.xiaohongshu.com/explore"
            # If a note card matching this note_id is visible in the current feed, click it in-page first
            # (preserves Vue router's live xsec_token and avoids Xiaohongshu's /404 redirect!).
            opened_in_page = False
            nid_m = re.search(r"/(?:explore|search_result|discovery/item)/([a-f0-9]{16,32})", target, re.I)
            if nid_m:
                nid = nid_m.group(1)
                CLICK_CARD_JS = (
                    "((nid) => {"
                    "  const closeBtn = document.querySelector('.close-circle, .close-box, [class*=\"close-mask\"]');"
                    "  if (closeBtn && closeBtn.getBoundingClientRect().width > 0) closeBtn.click();"
                    "  const a = [...document.querySelectorAll('a[href]')].find(el => (el.getAttribute('href')||'').includes(nid) && el.getBoundingClientRect().width > 20 && el.getBoundingClientRect().height > 20);"
                    "  if (!a) return JSON.stringify({ok:false});"
                    "  a.scrollIntoView({block:'center'});"
                    "  const r = a.getBoundingClientRect();"
                    "  return JSON.stringify({ok:true, x:r.left+r.width/2, y:r.top+r.height/2});"
                    f"}})({json.dumps(nid)})"
                )
                try:
                    cpos = json.loads(ws.eval(CLICK_CARD_JS, timeout=6) or "{}")
                    if cpos.get("ok"):
                        time.sleep(0.25)
                        ws.click_xy(cpos["x"], cpos["y"])
                        time.sleep(2.4)
                        opened_in_page = True
                except Exception:
                    pass
            if not opened_in_page:
                # Prefer /explore/<nid>?... over /search_result/<nid>?... to avoid SPA redirect destroying JS context
                nav_url = target
                if nid_m and "/search_result/" in nav_url:
                    nav_url = nav_url.replace("/search_result/", "/explore/", 1)
                try:
                    ws.call("Page.navigate", {"url": nav_url}, timeout=16)
                except Exception as e:
                    print(json.dumps({"ok": False, "error": str(e)[:200]}, ensure_ascii=False))
                    return
                time.sleep(1.8)
            # Poll up to ~8s for SPA hydration so xhs_open returns real note_title / description / comments
            snap = {}
            st = "ok"
            for attempt in range(8):
                if attempt > 0:
                    time.sleep(0.9)
                snap = _probe_state(ws)
                if snap.get("error"):
                    continue
                st = _classify_snap(snap)
                if st != "ok":
                    break
                if snap.get("note_title") or snap.get("description") or snap.get("visible_comments") or "/notification" in (snap.get("url") or ""):
                    break
            if st == "unavailable":
                # Auto-close or step back so the tab doesn't sit stuck on /404
                try:
                    ws.eval("(() => { try { history.back(); } catch(_) {} })()", timeout=4)
                    time.sleep(1.0)
                except Exception:
                    pass
                print(json.dumps({"ok": False, "skipped": True, "state": "unavailable", "url": snap.get("url", target),
                                  "reason": "当前笔记暂时无法浏览（404 / 仅限App查看），已自动返回，请跳过这篇"}, ensure_ascii=False))
                return
            snap["ok"] = not bool(snap.get("error"))
            snap["state"] = st
            snap["opened_in_page"] = opened_in_page
            print(json.dumps(snap, ensure_ascii=False))
            return
        if cmd in ("feed", "viral_feed"):
            kw = (sys.argv[2] if len(sys.argv) > 2 else "").strip()
            url = (
                "https://www.xiaohongshu.com/search_result?keyword=" + quote(kw) + "&source=web_search_result_notes"
                if kw else "https://www.xiaohongshu.com/explore"
            )
            try:
                ws.call("Page.navigate", {"url": url}, timeout=16)
            except Exception as e:
                print(json.dumps({"ok": False, "error": str(e)[:200]}, ensure_ascii=False))
                return
            FEED_JS = r"""
            (() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 40 && r.height > 40;
              };
              const T = el => (el && (el.innerText || el.textContent) || '').replace(/\s+/g, ' ').trim();
              const out = [];
              const seen = new Set();
              const cards = [...document.querySelectorAll('section.note-item, [class*="note-item"], [class*="feed-card"], a.cover')].filter(vis);
              for (const card of cards) {
                const links = card.matches('a') ? [card] : [...card.querySelectorAll('a[href]')];
                const xsecLink = links.find(x => (x.href || '').includes('xsec_token'));
                const coverLink = links.find(x => /xiaohongshu\.com\/(?:explore|search_result|discovery)\//.test(x.href || ''));
                const a = xsecLink || coverLink;
                const href = a ? (a.href || '') : '';
                if (!href || !/xiaohongshu\.com\/(?:explore|search_result|discovery)\//.test(href)) continue;
                const idm = href.match(/\/(?:explore|search_result|discovery\/item)\/([a-f0-9]{16,32})/i);
                const note_id = idm ? idm[1] : '';
                const key = note_id || href.split('?')[0];
                if (seen.has(key)) continue;
                seen.add(key);
                const titleEl = card.querySelector('.title, a.title, [class*="title"], span');
                const authorEl = card.querySelector('.author .name, [class*="author"] [class*="name"], [class*="nickname"]');
                const likeEl = card.querySelector('.like-wrapper .count, [class*="like"] .count, [class*="count"]');
                const isVideo = Boolean(card.querySelector('.play-icon, [class*="play-icon"], video, use[href*="play"]'));
                const title = T(titleEl || card).slice(0, 80);
                if (!title) continue;
                const likesTxt = T(likeEl || {}).slice(0, 20);
                const lm = likesTxt.replace(/,/g, '').match(/^(\d+(?:\.\d+)?)\s*(万|w|k|千)?$/i);
                let likesNum = 0;
                if (lm) {
                  likesNum = parseFloat(lm[1]);
                  const u = (lm[2] || '').toLowerCase();
                  if (u === '万' || u === 'w') likesNum *= 10000;
                  else if (u === 'k' || u === '千') likesNum *= 1000;
                  likesNum = Math.round(likesNum);
                }
                const coverImg = card.querySelector('img');
                const coverUrl = (coverImg && (coverImg.currentSrc || coverImg.src)) ? String(coverImg.currentSrc || coverImg.src).slice(0, 400) : '';
                out.push({
                  note_id,
                  title,
                  author: T(authorEl || {}).slice(0, 40),
                  likes: likesTxt,
                  likes_num: likesNum,
                  is_video: isVideo,
                  cover_url: coverUrl,
                  url: href
                });
                if (out.length >= 24) break;
              }
              return JSON.stringify({url: location.href, items: out});
            })()
            """
            # Poll up to 11s so Xiaohongshu search results hydrate past gray skeleton cards
            snap = {}
            st = "ok"
            fdata = {"url": url, "items": []}
            for attempt in range(11):
                time.sleep(1.0 if attempt > 0 else 1.8)
                snap = _probe_state(ws)
                st = _classify_snap(snap)
                if st != "ok":
                    break
                try:
                    fdata = json.loads(ws.eval(FEED_JS, timeout=10) or "{}")
                except Exception:
                    fdata = {"url": snap.get("url") or url, "items": []}
                if fdata.get("items"):
                    break

            sort_applied = "default"
            if cmd == "viral_feed" and st == "ok" and kw:
                # Click Xiaohongshu's "筛选" -> "最多点赞" to surface genuine high-like viral posts!
                FIND_FILTER_JS = r"""
                (() => {
                  const vis = el => { if(!el) return false; const r=el.getBoundingClientRect(); return r.width>18 && r.height>14 && r.top<360; };
                  const T = el => (el && (el.innerText || el.textContent) || '').replace(/\s+/g, '').trim();
                  const f = [...document.querySelectorAll('div,span,button')].find(el => vis(el) && T(el) === '筛选');
                  if (!f) return JSON.stringify({ok: false});
                  const r = f.getBoundingClientRect();
                  return JSON.stringify({ok: true, x: r.left + r.width/2, y: r.top + r.height/2});
                })()
                """
                FIND_POPULAR_JS = r"""
                (() => {
                  const vis = el => { if(!el) return false; const r=el.getBoundingClientRect(); return r.width>24 && r.height>14; };
                  const T = el => (el && (el.innerText || el.textContent) || '').replace(/\s+/g, '').trim();
                  const el = [...document.querySelectorAll('div,span,li,button,a')].find(e => vis(e) && T(e) === '最多点赞');
                  if (!el) return JSON.stringify({ok: false});
                  const r = el.getBoundingClientRect();
                  return JSON.stringify({ok: true, x: r.left + r.width/2, y: r.top + r.height/2});
                })()
                """
                try:
                    fpos = json.loads(ws.eval(FIND_FILTER_JS, timeout=6) or "{}")
                    if fpos.get("ok"):
                        # Hover + click 筛选 so popover opens reliably in Xiaohongshu Vue UI
                        ws.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fpos["x"], "y": fpos["y"]}, timeout=3)
                        time.sleep(0.45)
                        ppos = json.loads(ws.eval(FIND_POPULAR_JS, timeout=6) or "{}")
                        if not ppos.get("ok"):
                            ws.click_xy(fpos["x"], fpos["y"])
                            time.sleep(0.55)
                            ppos = json.loads(ws.eval(FIND_POPULAR_JS, timeout=6) or "{}")
                        if ppos.get("ok"):
                            ws.click_xy(ppos["x"], ppos["y"])
                            sort_applied = "最多点赞"
                            time.sleep(2.4)
                            # Re-read sorted viral cards + one gentle scroll for deeper pool
                            try:
                                f1 = json.loads(ws.eval(FEED_JS, timeout=10) or "{}")
                                items_map = {it["note_id"] or it["url"]: it for it in (f1.get("items") or [])}
                                ws.eval("window.scrollBy(0, 880)", timeout=4)
                                time.sleep(1.2)
                                f2 = json.loads(ws.eval(FEED_JS, timeout=10) or "{}")
                                for it in (f2.get("items") or []):
                                    items_map.setdefault(it["note_id"] or it["url"], it)
                                if items_map:
                                    fdata["items"] = sorted(items_map.values(), key=lambda x: int(x.get("likes_num") or 0), reverse=True)
                                    fdata["url"] = f2.get("url") or f1.get("url") or fdata.get("url")
                            except Exception:
                                pass
                except Exception:
                    pass
            print(json.dumps({"ok": st == "ok", "state": st, "sort_applied": sort_applied,
                              "url": fdata.get("url") or snap.get("url") or url,
                              "items": fdata.get("items") or []}, ensure_ascii=False))
            return
        if cmd == "click_like":
            LIKE_JS = r"""
            (() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width > 8 && r.height > 8 && cs.visibility !== 'hidden' && cs.display !== 'none';
              };
              const scope = document.querySelector('#noteContainer, .note-container, .note-detail-mask, .interaction-container, .engage-bar-container, .engage-bar') || document;
              const sels = [
                '.engage-bar .interact-container .like-wrapper',
                '.interact-container .like-wrapper',
                '.engage-bar .like-wrapper',
                '.like-wrapper',
                '[class*="like-wrapper"]'
              ];
              let btn = null;
              for (const s of sels) {
                const cand = [...scope.querySelectorAll(s)].filter(vis);
                if (cand.length) { btn = cand[0]; break; }
              }
              if (!btn) return JSON.stringify({ok: false, reason: 'like_button_not_found', url: location.href});
              // On Xiaohongshu Web, even UNLIKED buttons have class "like-wrapper like-active"!
              // True liked state is indicated by <use href="#liked"> (vs unliked "#like_b" / "#like") or red SVG color.
              const useEl = btn.querySelector('use');
              const svgEl = btn.querySelector('svg');
              const href = (useEl ? (useEl.getAttribute('href') || useEl.getAttribute('xlink:href') || '') : '').trim().toLowerCase();
              const cls = (btn.className || '');
              const already = href === '#liked' || /#liked\b/.test(href) || /\bis-liked\b|\bliked\b/i.test(cls);
              const targetEl = (svgEl && vis(svgEl)) ? svgEl : btn;
              const r = targetEl.getBoundingClientRect();
              const cnt = (btn.querySelector('.count')?.textContent || '').trim();
              return JSON.stringify({
                ok: true,
                already_liked: already,
                use_href: href,
                count: cnt,
                x: Math.round(r.left + r.width / 2),
                y: Math.round(r.top + r.height / 2),
                url: location.href
              });
            })()
            """
            try:
                info = json.loads(ws.eval(LIKE_JS, timeout=8) or "{}")
            except Exception as e:
                info = {"ok": False, "reason": str(e)[:120]}
            if not info.get("ok"):
                print(json.dumps(info, ensure_ascii=False))
                return
            if info.get("already_liked"):
                print(json.dumps({"ok": True, "liked": True, "already_liked": True,
                                  "use_href": info.get("use_href", ""), "url": info.get("url", "")}, ensure_ascii=False))
                return
            cx, cy = float(info["x"]), float(info["y"])
            ws.click_xy(cx, cy)
            time.sleep(1.0)
            try:
                after = json.loads(ws.eval(LIKE_JS, timeout=8) or "{}")
            except Exception:
                after = {}
            if not after.get("already_liked"):
                # Retry click once in case modal focus absorbed the first click
                ws.click_xy(cx, cy)
                time.sleep(1.0)
                try:
                    after = json.loads(ws.eval(LIKE_JS, timeout=8) or "{}")
                except Exception:
                    after = {}
            toggled = bool(after.get("already_liked"))
            print(json.dumps({
                "ok": toggled,
                "liked": toggled,
                "already_liked": False,
                "before_href": info.get("use_href", ""),
                "after_href": after.get("use_href", ""),
                "reason": "" if toggled else f"click_did_not_toggle (href={after.get('use_href', '')})",
                "url": after.get("url") or info.get("url", ""),
            }, ensure_ascii=False))
            return
        if cmd == "send_comment":
            raw = sys.argv[2] if len(sys.argv) > 2 else ""
            try:
                payload = json.loads(base64.b64decode(raw).decode("utf-8"))
            except Exception as e:
                print(json.dumps({"ok": False, "sent": False, "error": f"invalid payload: {e}"}, ensure_ascii=False))
                return
            target = str(payload.get("target_url") or "").strip()
            text = str(payload.get("text") or "").strip()
            kind = str(payload.get("kind") or "comment").strip()
            parent_id = str(payload.get("parent_id") or "").strip()
            if not target.startswith("http") or "xiaohongshu.com" not in target:
                print(json.dumps({"ok": False, "sent": False, "error": "缺少有效的 target_url"}, ensure_ascii=False))
                return
            if not text:
                print(json.dumps({"ok": False, "sent": False, "error": "评论内容为空"}, ensure_ascii=False))
                return
            # Navigate to target note if not already open on that note
            cur_url = ws.eval("location.href") or ""
            nid_m = re.search(r"/(?:explore|search_result|discovery/item)/([a-f0-9]{16,32})", target, re.I)
            nid = nid_m.group(1) if nid_m else ""
            already_on = bool(nid and nid in cur_url and ws.eval("!!document.querySelector('#noteContainer, .note-container, .engage-bar')"))
            if not already_on:
                opened_in_page = False
                if nid:
                    CLICK_CARD_JS = (
                        "((nid) => {"
                        "  const closeBtn = document.querySelector('.close-circle, .close-box, [class*=\"close-mask\"]');"
                        "  if (closeBtn && closeBtn.getBoundingClientRect().width > 0) closeBtn.click();"
                        "  const a = [...document.querySelectorAll('a[href]')].find(el => (el.getAttribute('href')||'').includes(nid) && el.getBoundingClientRect().width > 20 && el.getBoundingClientRect().height > 20);"
                        "  if (!a) return JSON.stringify({ok:false});"
                        "  a.scrollIntoView({block:'center'});"
                        "  const r = a.getBoundingClientRect();"
                        "  return JSON.stringify({ok:true, x:r.left+r.width/2, y:r.top+r.height/2});"
                        f"}})({json.dumps(nid)})"
                    )
                    try:
                        cpos = json.loads(ws.eval(CLICK_CARD_JS, timeout=6) or "{}")
                        if cpos.get("ok"):
                            time.sleep(0.25)
                            ws.click_xy(cpos["x"], cpos["y"])
                            time.sleep(2.4)
                            opened_in_page = True
                    except Exception:
                        pass
                if not opened_in_page:
                    try:
                        ws.call("Page.navigate", {"url": target}, timeout=16)
                    except Exception as e:
                        print(json.dumps({"ok": False, "sent": False, "error": f"打开笔记失败: {e}"}, ensure_ascii=False))
                        return
                    time.sleep(3.0)
            snap = _probe_state(ws)
            st = _classify_snap(snap)
            if st == "unavailable":
                try:
                    ws.eval("(() => { try { history.back(); } catch(_) {} })()", timeout=4)
                except Exception:
                    pass
                print(json.dumps({"ok": False, "sent": False, "state": "unavailable", "url": snap.get("url", target),
                                  "error": "目标笔记暂时无法浏览（404 / 仅限App查看 / 链接 token 已失效）"}, ensure_ascii=False))
                return
            if st != "ok":
                print(json.dumps({"ok": False, "sent": False, "state": st, "url": snap.get("url", target),
                                  "alerts": snap.get("alerts") or [], "error": f"页面状态异常: {st}"}, ensure_ascii=False))
                return
            # If replying to a specific comment, click its 回复 button first
            if kind == "reply" and parent_id:
                REPLY_BTN_JS = (
                    "((pid) => {"
                    "  const row = document.getElementById('comment-' + pid) || document.querySelector('[id*=\"' + pid + '\"]');"
                    "  if (!row) return JSON.stringify({ok:false, reason:'comment_not_found'});"
                    "  row.scrollIntoView({block:'center'});"
                    "  const btn = row.querySelector('.reply, .reply-icon, [class*=\"reply\"]') || [...row.querySelectorAll('span,div,button')].find(x => (x.innerText||'').trim()==='回复');"
                    "  if (!btn) return JSON.stringify({ok:false, reason:'reply_btn_not_found'});"
                    "  const r = btn.getBoundingClientRect();"
                    "  return JSON.stringify({ok:true, x:Math.round(r.left+r.width/2), y:Math.round(r.top+r.height/2)});"
                    f"}})({json.dumps(parent_id)})"
                )
                rpos = json.loads(ws.eval(REPLY_BTN_JS, timeout=6) or "{}")
                if not rpos.get("ok"):
                    print(json.dumps({"ok": False, "sent": False, "error": f"找不到目标回复评论 ({rpos.get('reason', '')})"}, ensure_ascii=False))
                    return
                ws.click_xy(rpos["x"], rpos["y"])
                time.sleep(0.6)
            # Activate comment input box
            ACTIVATE_BOX_JS = r"""
            (() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width > 12 && r.height > 12 && cs.visibility !== 'hidden' && cs.display !== 'none';
              };
              const scope = document.querySelector('#noteContainer, .note-container, .engage-bar-container, .engage-bar') || document;
              const trigger = scope.querySelector('.engage-bar .inner-when-not-active, .inner-when-not-active, .not-active');
              if (vis(trigger)) {
                const r = trigger.getBoundingClientRect();
                return JSON.stringify({ok: true, mode: 'trigger', x: Math.round(r.left+r.width/2), y: Math.round(r.top+r.height/2)});
              }
              const ta = scope.querySelector('#content-textarea, p.content-input[contenteditable="true"], [contenteditable="true"]');
              if (vis(ta)) {
                const r = ta.getBoundingClientRect();
                return JSON.stringify({ok: true, mode: 'textarea', x: Math.round(r.left+r.width/2), y: Math.round(r.top+r.height/2)});
              }
              return JSON.stringify({ok: false, reason: 'comment_box_not_found'});
            })()
            """
            bpos = json.loads(ws.eval(ACTIVATE_BOX_JS, timeout=8) or "{}")
            if not bpos.get("ok"):
                print(json.dumps({"ok": False, "sent": False, "error": "找不到评论输入框（可能该笔记已关闭评论）"}, ensure_ascii=False))
                return
            ws.click_xy(bpos["x"], bpos["y"])
            time.sleep(0.55)
            # Ensure #content-textarea is focused, clear any leftover, insert exact approved text
            TA_POS_JS = r"""
            (() => {
              const ta = document.querySelector('#content-textarea, p.content-input[contenteditable="true"], .engage-bar [contenteditable="true"]');
              if (!ta) return JSON.stringify({ok: false});
              ta.focus();
              const r = ta.getBoundingClientRect();
              return JSON.stringify({ok: true, x: Math.round(r.left+Math.min(40, r.width/2)), y: Math.round(r.top+r.height/2), cur: (ta.innerText||'').trim()});
            })()
            """
            tpos = json.loads(ws.eval(TA_POS_JS, timeout=6) or "{}")
            if not tpos.get("ok"):
                print(json.dumps({"ok": False, "sent": False, "error": "评论输入区未激活"}, ensure_ascii=False))
                return
            ws.click_xy(tpos["x"], tpos["y"])
            time.sleep(0.15)
            if tpos.get("cur"):
                ws.select_all_delete()
            ws.insert_text(text)
            time.sleep(0.5)
            got_txt = (ws.eval("(() => (document.querySelector('#content-textarea, p.content-input[contenteditable=\"true\"]')?.innerText || '').trim())()") or "").strip()
            if not got_txt:
                print(json.dumps({"ok": False, "sent": False, "error": "评论文字未能输入到输入框"}, ensure_ascii=False))
                return
            # Locate and click enabled 发送 button
            SEND_BTN_JS = r"""
            (() => {
              const scope = document.querySelector('.engage-bar-container, .engage-bar, #noteContainer') || document;
              const btns = [...scope.querySelectorAll('button, .btn')].filter(b => {
                const r = b.getBoundingClientRect();
                const t = (b.innerText || '').replace(/\s+/g, '');
                return r.width > 20 && r.height > 14 && (t === '发送' || /\bsubmit\b/.test(b.className || ''));
              });
              if (!btns.length) return JSON.stringify({ok: false, reason: 'send_btn_not_found'});
              const b = btns[0];
              const disabled = !!b.disabled || b.getAttribute('aria-disabled') === 'true' || /\bgray\b|\bdisabled\b/.test(b.className || '');
              const r = b.getBoundingClientRect();
              return JSON.stringify({ok: true, disabled, x: Math.round(r.left+r.width/2), y: Math.round(r.top+r.height/2)});
            })()
            """
            spos = json.loads(ws.eval(SEND_BTN_JS, timeout=6) or "{}")
            if not spos.get("ok") or spos.get("disabled"):
                time.sleep(0.6)
                spos = json.loads(ws.eval(SEND_BTN_JS, timeout=6) or "{}")
            if not spos.get("ok") or spos.get("disabled"):
                print(json.dumps({"ok": False, "sent": False, "error": "发送按钮不可用或未找到"}, ensure_ascii=False))
                return
            ws.click_xy(spos["x"], spos["y"])
            # Wait and verify comment appeared in DOM (or input cleared with no error toast)
            norm_needle = re.sub(r"\s+", "", text)[:16]
            verified = False
            cleared = False
            toast = ""
            snap_after = {}
            st_after = "ok"
            for _ in range(5):
                time.sleep(1.0)
                snap_after = _probe_state(ws)
                st_after = _classify_snap(snap_after)
                if st_after in ("captcha", "verify", "rate_limit", "account_warning"):
                    print(json.dumps({"ok": False, "sent": True, "verified": False, "state": st_after,
                                      "alerts": snap_after.get("alerts") or [], "error": f"发送后触发 {st_after}"}, ensure_ascii=False))
                    return
                alerts_txt = " ".join(snap_after.get("alerts") or [])
                if any(k in alerts_txt for k in ("失败", "违规", "禁言", "频繁", "敏感", "不能")):
                    toast = alerts_txt[:160]
                    print(json.dumps({"ok": False, "sent": False, "verified": False, "toast": toast,
                                      "error": f"小红书提示：{toast}"}, ensure_ascii=False))
                    return
                dom_check = json.loads(ws.eval(
                    f"(() => {{"
                    f"  const needle = {json.dumps(norm_needle)};"
                    f"  const items = [...document.querySelectorAll('.comment-item .content, .note-text, [class*=\"comment\"] .content')].map(x => (x.innerText||'').replace(/\\s+/g,''));"
                    f"  const found = !!needle && items.some(s => s.includes(needle));"
                    f"  const ta = document.querySelector('#content-textarea');"
                    f"  const empty = !ta || !(ta.innerText || '').trim();"
                    f"  return JSON.stringify({{found, empty}});"
                    f"}})()"
                ) or "{}")
                if dom_check.get("found"):
                    verified = True
                    cleared = True
                    break
                if dom_check.get("empty"):
                    cleared = True
            print(json.dumps({
                "ok": bool(verified or cleared),
                "sent": bool(verified or cleared),
                "verified": bool(verified),
                "cleared": bool(cleared),
                "url": snap_after.get("url") or target,
                "toast": toast,
            }, ensure_ascii=False))
            return
    if cmd != "state":
        print(json.dumps({"error": "usage: probe.py [state|state_main|nav_main|feed|click_like|send_comment|open|publish|wf_upload|wf_fill|wf_submit|check_manage]"}))
        return

    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        print(json.dumps({"error": f"devtools not reachable: {e}"}))
        sys.exit(3)
    page_tabs = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), HOSTS)]
    if not page_tabs:
        print(json.dumps({"url": "", "tabs": 0, "main_state": "no_tab", "main_url": ""}))
        return
    creator_tabs = [t for t in page_tabs if _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    main_tabs = [t for t in page_tabs if _is_main_xhs(t.get("url", ""))]
    chosen = creator_tabs[0] if creator_tabs else page_tabs[0]
    try:
        ws = WS(chosen["webSocketDebuggerUrl"])
        snap = json.loads(ws.eval(STATE_JS) or "{}")
    except Exception as e:
        snap = {"url": chosen.get("url"), "title": chosen.get("title"), "alerts": [], "text": "", "eval_error": str(e)[:200]}
    snap["tabs"] = len(page_tabs)
    # Also inspect main xiaohongshu.com tab status if open (for unified nurture status)
    if main_tabs:
        if main_tabs[0]["id"] == chosen["id"]:
            snap["main_state"] = _classify_snap(snap)
            snap["main_url"] = snap.get("url") or ""
        else:
            try:
                ws_m = WS(main_tabs[0]["webSocketDebuggerUrl"], timeout=8)
                msnap = json.loads(ws_m.eval(STATE_JS) or "{}")
                snap["main_state"] = _classify_snap(msnap)
                snap["main_url"] = msnap.get("url") or main_tabs[0].get("url") or ""
            except Exception:
                snap["main_state"] = "no_tab"
                snap["main_url"] = main_tabs[0].get("url") or ""
    else:
        snap["main_state"] = "no_tab"
        snap["main_url"] = ""
    print(json.dumps(snap, ensure_ascii=False))


if __name__ == "__main__":
    main()
