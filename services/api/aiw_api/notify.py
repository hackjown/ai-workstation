"""Notifications: stored in the DB (bell in the web console), fanned out to open
consoles over /ws/events, and optionally pushed to the phone via Bark (iOS),
ntfy, or a generic webhook configured in Settings.

3.8 deep links: every push carries the item it is about, so tapping it opens Aiw right there.
  path (deep_path):  task/<task_id>            a task finished / failed / needs you (confirm, question, form)
                     takeover/<machine>?task=<id>  a takeover request (opens the task in takeover)
                     monitor/<watch_id>        a price / page watch alert or failure
                     chat[?m=<message id>]     briefings, 小红书运营 notices, tests, anything else
  Bark `url`:  aiw://<path> (the iOS app, which registers the aiw scheme) by default; with link mode "web"
               (设置 › 通知 or AIW_PUSH_LINK=web) the web console instead: <public url>/open/<path>, which the
               server redirects to /?open=<path> for the web app to route. Public url: 设置 › 通知 or AIW_PUBLIC_URL.
  Bark `group` by subject (任务 / 需要你 / 价格监控 / 小红书 / Aiw), `icon` = <public url>/icon-180.png when a public
  url is set, `level=timeSensitive` for things waiting on you. ntfy gets the same link as Click, webhooks as fields.
  3.9.0 Bark `sound`: a spoken (female voice) ringtone per kind of push, e.g. 请授权 for a confirmation. The .caf files
  are in apps/web/sounds/ (served at <server>/sounds/<name>.caf); upload them once in Bark › 设置 › 铃声 › 上传铃声.
  设置 › 通知 "bark_sound": "off" (or AIW_BARK_SOUND=0) sends no sound parameter (Bark's default chime).
  3.9.17: the uploaded voice ringtones sit in Bark's Library/Sounds with iOS data protection "complete", so iOS cannot
  read them while the phone is LOCKED: a locked phone got the push with no sound at all (no fallback chime). Default
  is now "builtin": a sound bundled inside Bark (always readable) per kind; "voice" keeps the spoken ringtones (rings
  only while the phone is unlocked); "off" sends none. "bark_critical": "on" sends confirm / input as critical alerts
  (ring even in silent mode, volume "bark_volume" 1-10).
  3.9.17 delivery: Bark is called with POST JSON (title / body in the body, not the URL path: a "/" in a news
  summary became a path separator and the push was dropped), the reply is checked (HTTP 200 and code 200), one retry,
  and every attempt is kept in kv "push_log" (GET /api/settings/notify/log). A scheduled routine's result is
  timeSensitive, so iOS 定时推送摘要 / 专注模式 does not hold it back."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("aiw.notify")


TASK_KINDS = ("done", "failed", "confirm", "input")
WAITING_KINDS = ("confirm", "input")
WATCH_KINDS = ("watch", "watch_error")
GROUPS = {"done": "任务", "failed": "任务", "confirm": "需要你", "input": "需要你", "watch": "价格监控",
          "watch_error": "价格监控", "xhs_warning": "小红书", "xhs_login": "小红书",
          "social": "自媒体运营", "social_comment": "自媒体运营", "social_review": "自媒体运营",
          "review": "每日回顾", "callrec_todo": "通话提醒", "reply": "消息", "checkin": "自动签到",
          "event": "日程", "health": "健康", "muse_auth_expired": "登录授权", "connector": "登录授权"}


# push -> the voice ringtone (file name without .caf in apps/web/sounds/, bundled into AIW.app), and what it says
SOUNDS = {
    "shouquan": ("aiw-shouquan", "请授权"),             # confirm: approve an action
    "tianxie": ("aiw-tianxie", "请填写资料"),           # input: a form to fill
    "jieguan": ("aiw-jieguan", "请接管桌面"),           # input: a takeover (captcha, login)
    "kazhu": ("aiw-kazhu", "任务卡住了，请处理"),        # input: a stuck task waiting for 继续 / 停止
    "huida": ("aiw-huida", "有问题需要你回答"),          # input: the agent asks a question (and its reminder)
    "wancheng": ("aiw-wancheng", "任务完成"),           # done: regular computer/desktop task done
    "zidonghua": ("aiw-zidonghua", "自动化执行完成"),    # done: automation / phone routine finished
    "shibai": ("aiw-shibai", "任务失败了"),             # failed: task or routine failed
    "jiangjia": ("aiw-jiangjia", "价格提醒"),           # watch: a price / page watch fired
    "xiadan": ("aiw-xiadan", "商品已提交订单"),          # watch: auto-order submitted
    "jiankong": ("aiw-jiankong", "监控出错了"),         # watch_error
    "xiaohongshu": ("aiw-xiaohongshu", "小红书需要你处理"),
    "yy_shenhe": ("aiw-yunying-shenhe", "运营有新稿件待审核"),     # social: new draft pending review
    "yy_pinglun": ("aiw-yunying-pinglun", "运营有评论需要你审核"),  # social_comment: comment/reply awaiting approval
    "yy_fabu": ("aiw-yunying-fabu", "作品已发布成功"),             # social: post published & verified
    "yy_yanzheng": ("aiw-yunying-yanzheng", "运营触发验证，请处理"),# social: SMS/captcha/login guard triggered
    "yy_fupan": ("aiw-yunying-fupan", "今日运营复盘已生成"),       # social: daily ops report generated
    "tonghua": ("aiw-tonghua", "有新的通话待办"),        # callrec_todo: action item extracted from call recording
    "yinqing": ("aiw-yinqing", "引擎有新回复"),          # reply: Cue / Muse / Codex / Claude / etc.
    "qunliao": ("aiw-qunliao", "引擎群聊有新消息"),      # reply: bot group chat
    "huifu": ("aiw-huifu", "球球回复你了"),             # reply: main chat reply
    "qiandao": ("aiw-qiandao", "自动签到完成"),          # checkin: daily auto check-in summary
    "richeng": ("aiw-richeng", "日程快开始了"),          # event: calendar lead reminder
    "huigu": ("aiw-huigu", "每日回顾已生成"),            # review: daily review ready
    "jiankang": ("aiw-jiankang", "今日健康小结"),        # health: daily health summary
    "denglu": ("aiw-denglu", "登录已过期，请重新授权"),   # muse_auth_expired / connector reauth
    "tixing": ("aiw-tixing", "小秘提醒"),               # anything else (general notices, tests)
}


# 3.9.17: sounds bundled in the Bark app (they play on a locked phone), per voice key
BUILTIN = {"shouquan": "alarm", "tianxie": "multiwayinvitation", "jieguan": "alarm", "kazhu": "alarm",
           "huida": "multiwayinvitation", "wancheng": "glass", "zidonghua": "glass", "shibai": "descent",
           "jiangjia": "bell", "xiadan": "bell", "jiankong": "descent", "xiaohongshu": "bell",
           "yy_shenhe": "bell", "yy_pinglun": "multiwayinvitation", "yy_fabu": "glass",
           "yy_yanzheng": "alarm", "yy_fupan": "newsflash",
           "tonghua": "bell", "yinqing": "glass", "qunliao": "glass", "huifu": "newsflash",
           "qiandao": "glass", "richeng": "bell", "huigu": "newsflash", "jiankang": "newsflash",
           "denglu": "alarm", "tixing": "newsflash"}


def sound_mode(cfg: dict) -> str:
    """"builtin" (default) | "voice" | "off". Old values: "on" -> builtin, "0"/"false" -> off."""
    if os.environ.get("AIW_BARK_SOUND", "1") == "0":
        return "off"
    v = str(cfg.get("bark_sound") or os.environ.get("AIW_BARK_SOUND_MODE") or "builtin").strip().lower()
    if v in ("off", "0", "false", "none"):
        return "off"
    return "voice" if v == "voice" else "builtin"


def builtin_sound_for(kind: str, title: str = "", path: str = "") -> str:
    voice = sound_for(kind, title, path)
    key = next((k for k, (n, _t) in SOUNDS.items() if n == voice), "tixing")
    return BUILTIN[key]


_ENGINE_TITLE_HINTS = ("cue", "muse", "codex", "claude", "grok", "codebuddy", "antigravity", "agent", "引擎")


def sound_for(kind: str, title: str = "", path: str = "") -> str:
    """Choose the distinct spoken Chinese ringtone (.caf basename) for each notification kind/title/path."""
    k = str(kind or "").strip().lower()
    t = str(title or "")
    tl = t.lower()
    p = str(path or "")
    if k == "confirm":
        key = "shouquan"
    elif k == "input":
        key = ("jieguan" if p.startswith("takeover/") or "接管" in t or "人工验证" in t else
               "tianxie" if "填写" in t or "资料" in t else
               "kazhu" if "卡住" in t else "huida")
    elif k == "done":
        key = "zidonghua" if ("自动化" in t or "例程" in t) else "wancheng"
    elif k == "watch":
        key = "xiadan" if ("订单已提交" in t or "正在下单" in t) else "jiangjia"
    elif k == "reply":
        if "群聊" in t or "group=" in p or p.startswith("bots/group"):
            key = "qunliao"
        elif p.startswith("bots") or any(h in tl for h in _ENGINE_TITLE_HINTS):
            key = "yinqing"
        else:
            key = "huifu"
    elif k in ("muse_auth_expired", "connector"):
        key = "denglu"
    elif k == "social_comment":
        key = "yy_pinglun"
    elif k == "social_review":
        key = "yy_shenhe"
    elif k == "social":
        if "tab=inbox" in p or any(w in t for w in ("评论", "回复", "收件箱")):
            key = "yy_pinglun"
        elif any(w in t for w in ("发布成功", "已发布", "已核实", "提交发布")):
            key = "yy_fabu"
        elif any(w in t for w in ("验证", "风控", "暂停", "滑块", "扫码", "登录", "未完成", "结果未知")):
            key = "yy_yanzheng"
        elif "tab=report" in p or any(w in t for w in ("复盘", "日报", "近 7 天")):
            key = "yy_fupan"
        else:
            key = "yy_shenhe"
    else:
        key = {
            "failed": "shibai",
            "watch_error": "jiankong",
            "xhs_warning": "xiaohongshu",
            "xhs_login": "xiaohongshu",
            "callrec_todo": "tonghua",
            "checkin": "qiandao",
            "event": "richeng",
            "review": "huigu",
            "health": "jiankang",
        }.get(k, "")
        if not key:
            if any(w in t for w in ("已过期", "重新登录", "重新授权")):
                key = "denglu"
            else:
                key = "tixing"
    return SOUNDS[key][0]


def deep_path(kind: str, task_id: Optional[str] = None, watch_id: Optional[str] = None,
              message_id: Optional[str] = None) -> str:
    """The in-app place a notification is about (no scheme): see the module docstring."""
    if kind in TASK_KINDS and task_id:
        return f"task/{quote(task_id, safe='')}"
    if kind in WATCH_KINDS and watch_id:
        return f"monitor/{quote(watch_id, safe='')}"
    return "chat" + (f"?m={quote(message_id, safe='')}" if message_id else "")


def link_settings(cfg: dict) -> tuple[str, str]:
    """(mode "app" | "web", public url without a trailing slash; "" when not set)."""
    pub = (cfg.get("public_url") or os.environ.get("AIW_PUBLIC_URL") or "").strip().rstrip("/")
    mode = (cfg.get("link_mode") or os.environ.get("AIW_PUSH_LINK") or "app").strip().lower()
    if mode not in ("app", "web"):
        mode = "app"
    if mode == "web" and not pub:
        mode = "app"   # no address to open in a browser: the app link is the only one that can work
    return mode, pub


def app_url(path: str) -> str:
    return "aiw://" + path


def web_url(pub: str, path: str) -> Optional[str]:
    return f"{pub}/open/{path}" if pub else None


def bark_params(title: str, kind: str, path: str, cfg: dict, level: Optional[str] = None) -> dict:
    """url / group / icon / level / sound for one push (shared by the POST body and the GET fallback)."""
    mode, pub = link_settings(cfg)
    params = {"url": web_url(pub, path) if mode == "web" else app_url(path), "group": GROUPS.get(kind, "Aiw")}
    if pub:
        params["icon"] = f"{pub}/icon-180.png"
    if level:
        params["level"] = level
    elif kind in WAITING_KINDS:
        params["level"] = "timeSensitive"
        if str(cfg.get("bark_critical") or "").lower() in ("on", "1", "true"):
            params["level"] = "critical"
            params["volume"] = str(max(1, min(10, int(cfg.get("bark_volume") or 5))))
    sm = sound_mode(cfg)
    if sm == "voice":
        params["sound"] = sound_for(kind, title, path)
    elif sm == "builtin":
        params["sound"] = builtin_sound_for(kind, title, path)
    return params


def bark_request(bark: str, title: str, body: str, kind: str, path: str, cfg: dict,
                 level: Optional[str] = None) -> tuple[str, dict]:
    """The Bark GET (fallback): <key url>?title=..&body=.. with url / group / icon / level / sound. Title and body
    are query parameters, never path segments (a "/" in them broke the route)."""
    params = {"title": title, "body": body[:500] or " ", **bark_params(title, kind, path, cfg, level)}
    return bark.rstrip("/"), params


def bark_post(bark: str, title: str, body: str, kind: str, path: str, cfg: dict,
              level: Optional[str] = None) -> tuple[str, dict]:
    """3.9.17 the Bark POST: <key url> with a JSON body (any text, any length up to 1000 chars)."""
    return bark.rstrip("/"), {"title": title, "body": (body or " ")[:1000], **bark_params(title, kind, path, cfg, level)}


def _bark_ok(r) -> bool:
    if r.status_code != 200:
        return False
    try:
        return int((r.json() or {}).get("code", 200)) == 200
    except Exception:  # noqa: BLE001  a self-hosted proxy may answer plain text
        return True


class Notifier:
    def __init__(self, store, secrets=None):
        self.store, self.secrets = store, secrets
        self.subscribers: set = set()      # WebSockets of open consoles (web + iOS)
        self.app_subscribers: set = set()  # WebSockets of native Aiw iOS/mobile apps (?client=ios)
        try:
            self.store._x("ALTER TABLE notifications ADD COLUMN deep TEXT")
        except Exception:  # noqa: BLE001  already exists
            pass

    def register(self, ws, client: str = "") -> None:
        self.subscribers.add(ws)
        if str(client or "").strip().lower() in ("ios", "app", "iphone", "ipad"):
            self.app_subscribers.add(ws)

    def unregister(self, ws) -> None:
        self.subscribers.discard(ws)
        self.app_subscribers.discard(ws)

    def has_app_online(self) -> bool:
        return bool(self.app_subscribers)

    def enrich(self, row: dict, deep: Optional[str] = None, level: Optional[str] = None) -> dict:
        """Attach rich iOS direct-push metadata (deep, group, level, sound) to a notification row."""
        kind = str(row.get("kind") or "")
        title = str(row.get("title") or "")
        path = deep or str(row.get("deep") or "").strip() or deep_path(
            kind, row.get("task_id"), None, None
        )
        eff_level = level or ("timeSensitive" if (kind in WAITING_KINDS or kind in ("callrec_todo", "review", "muse_auth_expired", "social_comment", "social_review")) else "active")
        return {
            **row,
            "deep": path,
            "group": GROUPS.get(kind, "Aiw"),
            "level": eff_level,
            "sound": sound_for(kind, title, path),
        }

    def missed_since(self, since_ts: float, limit: int = 20) -> list[dict]:
        """Unread notifications created after `since_ts` (capped to last 24h) for iOS reconnect catch-up."""
        import time as _t
        floor = max(float(since_ts or 0), _t.time() - 86400.0)
        if since_ts <= 0:
            return []
        rows = self.store._x(
            "SELECT * FROM notifications WHERE read=0 AND created_at>? ORDER BY created_at ASC LIMIT ?",
            (floor, max(1, min(int(limit or 20), 50))),
        )
        return [self.enrich(r) for r in rows]

    async def broadcast(self, msg: dict) -> int:
        """Fan out to all connected consoles; returns how many native Aiw app sockets received it."""
        dead = []
        app_delivered = 0
        for ws in list(self.subscribers):
            try:
                await ws.send_json(msg)
                if ws in self.app_subscribers:
                    app_delivered += 1
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.unregister(ws)
        return app_delivered

    async def notify(self, kind: str, title: str, body: str = "", task_id=None, thread_id=None, link=None,
                     push: bool = True, deep: Optional[str] = None, watch_id: Optional[str] = None,
                     message_id: Optional[str] = None, level: Optional[str] = None) -> dict:
        """deep: the in-app path when the caller knows better (a takeover); else built from kind + ids. A watch alert
        (kind watch / watch_error) finds its watch by the page link when watch_id is not given."""
        if not deep:
            if kind in WATCH_KINDS and not watch_id and link:
                try:
                    r = self.store._x("SELECT id FROM watches WHERE url=? ORDER BY created_at DESC LIMIT 1", (link,))
                    watch_id = r[0]["id"] if r else None
                except Exception:  # noqa: BLE001
                    watch_id = None
            deep = deep_path(kind, task_id, watch_id, message_id)
        row_data = {"kind": kind, "title": title, "body": (body or "")[:2000],
                    "task_id": task_id, "thread_id": thread_id, "link": link, "deep": deep, "read": 0}
        try:
            n = self.store.insert("notifications", row_data)
        except Exception:  # noqa: BLE001  fallback if a test store lacks deep column
            row_data.pop("deep", None)
            n = self.store.insert("notifications", row_data)
        n = self.enrich(n, deep=deep, level=level)
        app_delivered = await self.broadcast({"kind": "notification", "notification": n})
        if push:
            asyncio.create_task(self._push(title, body or "", kind, deep, level=level, app_delivered=app_delivered))
        return n

    def _log_push(self, entry: dict):
        try:
            import time as _t
            logs = (self.store.kv_get("push_log", []) or [])[-49:]
            logs.append({"at": _t.time(), **entry})
            self.store.kv_set("push_log", logs)
        except Exception as e:  # noqa: BLE001
            log.warning("push log: %s", e)

    async def _bark(self, c, bark: str, title: str, body: str, kind: str, deep: str, cfg: dict, level=None) -> bool:
        """POST JSON, check the reply, retry once (POST then the GET form); every attempt goes to push_log."""
        last = ""
        for attempt in range(2):
            try:
                u, payload = bark_post(bark, title, body, kind, deep, cfg, level)
                r = await c.post(u, json=payload)
                if _bark_ok(r):
                    self._log_push({"kind": kind, "title": title[:60], "ok": True, "via": "post", "try": attempt + 1,
                                    "sound": payload.get("sound"), "level": payload.get("level")})
                    return True
                last = f"POST {r.status_code} {r.text[:200]}"
                u, params = bark_request(bark, title, body, kind, deep, cfg, level)
                r = await c.get(u, params=params)
                if _bark_ok(r):
                    self._log_push({"kind": kind, "title": title[:60], "ok": True, "via": "get", "try": attempt + 1,
                                    "sound": params.get("sound"), "level": params.get("level")})
                    return True
                last += f" | GET {r.status_code} {r.text[:200]}"
            except Exception as e:  # noqa: BLE001
                last = f"{type(e).__name__}: {e}"
            if attempt == 0:
                await asyncio.sleep(3)
        log.warning("bark push failed: %s (%s)", last, title)
        self._log_push({"kind": kind, "title": title[:60], "ok": False, "error": last[:400]})
        return False

    async def _push(self, title: str, body: str, kind: str = "", deep: str = "chat",
                    level: Optional[str] = None, app_delivered: int = 0):
        cfg = self.store.kv_get("notify", {}) or {}
        bark = cfg.get("bark_url") or (self.secrets.get("bark_url") if self.secrets else None)
        bark_mode = str(cfg.get("bark_mode") or "fallback").strip().lower()
        if bark_mode not in ("fallback", "always", "off"):
            bark_mode = "fallback"
        ntfy = cfg.get("ntfy_url")
        hook = cfg.get("webhook_url")
        mode, pub = link_settings(cfg)
        click = web_url(pub, deep) if mode == "web" else app_url(deep)
        if app_delivered > 0 and bark_mode in ("fallback", "off") and deep != "open":
            self._log_push({"kind": kind, "title": title[:60], "ok": True, "via": "ios_direct",
                            "app_clients": app_delivered, "skipped_bark": bool(bark)})
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                should_bark = bool(bark) and bark_mode != "off" and (
                    bark_mode == "always" or app_delivered <= 0 or deep == "open"
                )
                if should_bark:
                    await self._bark(c, bark, title, body, kind, deep, cfg, level)
                if ntfy:
                    await c.post(ntfy, params={"title": title}, headers={"Click": click}, content=body[:2000].encode())
                if hook:
                    await c.post(hook, json={"title": title, "body": body, "kind": kind, "deep": deep,
                                             "app_url": app_url(deep), "web_url": web_url(pub, deep), "url": click})
        except Exception as e:  # noqa: BLE001
            log.warning("push failed: %s", e)
