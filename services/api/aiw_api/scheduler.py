"""Background scheduler: routines (scheduled agent tasks) and page watches
(change / text appears / price below a threshold; 京东/淘宝 price watches in shopwatch.py), with de-duplicated alerts
and exponential back-off on fetch failures."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time

import httpx

from . import cron

log = logging.getLogger("aiw.scheduler")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36 AIW-Watch"
PRICE_RE = re.compile(r"(?:[$¥￥€£]|USD|CNY|RMB)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)|([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:元|块|USD|CNY)")


def page_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def find_price(text: str) -> float | None:
    for m in PRICE_RE.finditer(text):
        v = (m.group(1) or m.group(2) or "").replace(",", "")
        try:
            f = float(v)
        except ValueError:
            continue
        if f > 0:
            return f
    return None


def evaluate(watch: dict, text: str) -> tuple[bool, str, str]:
    """-> (triggered, new_value, message). Only a transition triggers, so alerts never repeat."""
    mode, val = watch.get("mode") or "change", (watch.get("value") or "").strip()
    h = hashlib.sha256(text.encode()).hexdigest()
    if mode == "contains":
        present = val.lower() in text.lower()
        was = watch.get("last_value") == "present"
        return present and not was, "present" if present else "absent", f"页面出现了「{val}」"
    if mode == "price_below":
        price = find_price(text)
        if price is None:
            return False, "no-price", ""
        limit = float(val or 0)
        prev = watch.get("last_value")
        prev_below = prev not in (None, "", "no-price") and float(prev) < limit
        return price < limit and not prev_below, str(price), f"价格 {price:g} 低于 {limit:g}"
    first = not watch.get("last_hash")
    return (not first and h != watch.get("last_hash")), h, "页面内容有变化"


class Scheduler:
    def __init__(self, store, sessions, notifier, tick: float = 20.0):
        self.store, self.sessions, self.notifier, self.tick = store, sessions, notifier, tick
        self.bots = None
        self.automation = None   # v4.0.0 automation.Automation: direct replay of a one-command recipe
        self._task: asyncio.Task | None = None
        self.extra_ticks: list = []   # v3.9.24: async fn(now) run each tick (自动签到)
        try:
            self.store._x("ALTER TABLE routines ADD COLUMN bot TEXT")
        except Exception:  # noqa: BLE001  already there
            pass
        try:  # 京东/淘宝 watches keep their own columns on the watches table
            from . import shopwatch
            shopwatch.ensure_columns(store)
            shopwatch.bind(scheduler=self)   # a price-watch question's 立即重试 runs the check through here
        except Exception as e:  # noqa: BLE001
            log.warning("shop watch columns: %s", e)

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()

    async def _loop(self):
        while True:
            try:
                await self.run_due()
            except Exception as e:  # noqa: BLE001
                log.warning("scheduler tick failed: %s", e)
            await asyncio.sleep(self.tick)

    async def run_due(self, now: float | None = None):
        now = now or time.time()
        for r in self.store.all("routines", "enabled=1 AND next_run IS NOT NULL AND next_run<=?", (now,), "next_run ASC"):
            await self.fire_routine(r, now)
        for w in self.store.all("watches", "enabled=1 AND (next_check IS NULL OR next_check<=?)", (now,), "created_at ASC"):
            await self.check_watch(w, now)
        try:  # 小红书运营 sessions at random times inside the active window
            from . import xhs
            await xhs.tick(self, now)
        except Exception as e:  # noqa: BLE001
            log.warning("xhs tick failed: %s", e)
        for fn in list(self.extra_ticks):
            try:
                await fn(now)
            except Exception as e:  # noqa: BLE001
                log.warning("extra tick failed: %s", e)

    async def fire_routine(self, r: dict, now: float | None = None, advance: bool = True) -> dict:
        now = now or time.time()
        if advance:
            try:
                nxt = cron.next_run(r["schedule"], now)
            except ValueError:
                nxt = None
            self.store.update("routines", r["id"], last_run=now, next_run=nxt)
        else:
            self.store.update("routines", r["id"], last_run=now)
        bot = str(r.get("bot") or "").strip()
        if bot and self.bots is not None:
            tid = str(r.get("thread_id") or "")
            c = self.bots.conv(tid) if tid.startswith("bc-") else None
            if not c or c.get("bot") != bot:
                c = self.bots.create(bot, f"⏰ {r['name']}", machine_id=r.get("machine_id") or "")
            m = self.bots.send(c["id"], r["prompt"], "user")
            self.store.update("routines", r["id"], last_task_id=m["id"], thread_id=c["id"])
            return {"bot": bot, "conv_id": c["id"], "thread_id": c["id"], "task": {"id": m["id"], "thread_id": c["id"]}}
        auto = getattr(self, "automation", None)
        if auto is not None and r.get("automation_id"):   # v4.0.0: a one-command recipe runs without the model
            try:
                res = await auto.fire(r)
            except Exception as e:  # noqa: BLE001
                log.warning("automation direct run: %s", e)
                res = None
            if res is not None:
                return res
        if str(r.get("machine_id") or "").startswith("iphone:"):   # v4.0.22: phone ready (online, not locked)?
            from . import phone_schedule as _psch
            early = await _psch.before_phone_routine(self, r)
            if early is not None:
                return early
        res = await self.sessions.submit(r["prompt"], r.get("machine_id") or None, thread_id=r.get("thread_id"),
                                         source="routine", title=f"⏰ {r['name']}")
        self.store.update("routines", r["id"], last_task_id=res["task"]["id"], thread_id=res["task"]["thread_id"])
        return res

    async def check_watch(self, w: dict, now: float | None = None, manual: bool = False, progress=None) -> dict:
        now = now or time.time()
        if (w.get("mode") or "") == "shop":   # 京东/淘宝/天猫: read on an AIW computer's logged-in Chrome
            from . import shopwatch
            if progress is not None:   # v6: 立即检查 streams its stages to the card
                return await shopwatch.check(self, w, now, manual=manual, progress=progress)
            return await shopwatch.check(self, w, now, manual=manual)
        interval = max(5, int(w.get("interval_min") or 60)) * 60
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
                r = await c.get(w["url"])
                r.raise_for_status()
            text = page_text(r.text)
            hit, value, msg = evaluate(w, text)
            fields = dict(last_checked=now, next_check=now + interval, fail_count=0, last_error=None, last_value=value)
            if (w.get("mode") or "change") == "change":
                fields["last_hash"] = value
                fields["last_value"] = text[:200]
            if hit:
                fields["triggered_at"] = now
                await self.notifier.notify("watch", f"追踪提醒：{w['name']}", f"{msg}\n{w['url']}", link=w["url"])
            self.store.update("watches", w["id"], **fields)
            return {"ok": True, "triggered": hit, "value": fields["last_value"]}
        except Exception as e:  # noqa: BLE001
            fails = int(w.get("fail_count") or 0) + 1
            backoff = interval * (2 ** min(fails, 5))
            self.store.update("watches", w["id"], last_checked=now, next_check=now + backoff, fail_count=fails,
                              last_error=f"{type(e).__name__}: {e}"[:300])
            if fails == 3:
                await self.notifier.notify("watch_error", f"追踪失败：{w['name']}", f"连续 3 次读取失败：{e}", link=w["url"])
            return {"ok": False, "error": str(e)}
