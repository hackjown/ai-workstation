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

    def eval(self, expr: str, timeout: float = 10):
        self.ids += 1
        mid = self.ids
        self.send(json.dumps({"id": mid, "method": "Runtime.evaluate",
                              "params": {"expression": expr, "returnByValue": True}}))
        end = time.time() + timeout
        while time.time() < end:
            msg = json.loads(self.recv())
            if msg.get("id") == mid:
                return ((msg.get("result") or {}).get("result") or {}).get("value")
        raise TimeoutError("eval")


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


def _navigate_creator(target_url: str = "https://creator.douyin.com/creator-micro/home") -> dict:
    """Open or navigate a tab to creator.douyin.com via Chrome DevTools /json/new."""
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=4) as r:  # noqa: S310
            tabs = json.loads(r.read().decode())
    except Exception as e:
        return {"error": f"devtools not reachable: {e}"}
    creator = [t for t in tabs if t.get("type") == "page" and _host_matches(t.get("url", ""), CREATOR_HOSTS)]
    if creator:
        tab = creator[0]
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


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    if cmd == "open":
        target = sys.argv[2] if len(sys.argv) > 2 else "https://creator.douyin.com/creator-micro/home"
        print(json.dumps(_navigate_creator(target), ensure_ascii=False))
        return
    if cmd != "state":
        print(json.dumps({"error": "usage: probe.py [state|open <url>]"}))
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
