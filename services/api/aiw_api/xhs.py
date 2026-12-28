"""小红书运营: likes, comments on posts by people with similar interests, replies to comments on the user's own
posts, and publishing, done by the agent in the logged-in Chrome of an AIW computer.

Rules this module enforces server-side (the model cannot talk its way past them)
  * Daily caps per action (likes 30, comments on others 8, replies 20, posts 1 by default), counted per local day
    (AIW_TZ, default Asia/Shanghai) in table xhs_actions.
  * Approval: every post and every comment on someone else's post is a draft (table xhs_drafts) that the user
    approves, edits or skips, through the L3 confirmation card + push (xhs_review) or the queue in
    设置 › 小红书运营. Replies to comments on the user's own posts need approval too unless auto_reply is on.
    Likes need no approval but are capped.
  * The gate (guard) wraps the task's ToolExecutor: no typing, form filling, Enter, 发送/发布 click or shell-driven
    browser input unless a draft the user approved is armed with xhs_begin, and then only that draft's text.
  * Warnings: a captcha, verification, rate-limit or account warning on the page (detected by xhs_probe.py through
    Chrome's DevTools port, or reported by the agent with xhs_warning) stops all activity, notifies the user and pauses
    everything for 24 hours. Captchas are never solved automatically.
  * Scheduling: tick() (called by the scheduler) plans a few sessions a day at random times inside the active window,
    never on a fixed schedule, and starts each as an agent task (source "xhs") with its own random length.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from .social import ledger
from .social.content import REVIEW

log = logging.getLogger("aiw.xhs")

SOURCE = "xhs"
SKILL_ID = "xhs"
KINDS = ("like", "comment", "reply", "post")
KIND_CN = {"like": "点赞", "comment": "评论别人的笔记", "reply": "回复我笔记下的评论", "post": "发布笔记"}
DEFAULT_CAPS = {"like": 30, "comment": 8, "reply": 20, "post": 1}
HARD_CAPS = {"like": 100, "comment": 30, "reply": 60, "post": 3}     # the settings page cannot go above these
PAUSE_S = 24 * 3600
REVIEW_TIMEOUT_S = 1800
TOKEN_TTL_S = 120
PROBE_SRC = Path(__file__).with_name("xhs_probe.py")
REMOTE = "$HOME/.config/aiw/xhs/probe.py"

DEFAULTS: dict = {
    "enabled": False, "machine_id": None, "persona": "", "keywords": [], "tone": "真诚、口语化、简短，像普通用户聊天",
    "nurture_focus": "",
    "caps": dict(DEFAULT_CAPS), "window": {"start": "09:30", "end": "22:30"},
    "schedule": {"sessions_min": 4, "sessions_max": 7, "float_min": 55, "float_max": 90},
    "actions": {"like": True, "comment": True, "reply": True, "post": True}, "auto_reply": False,
}

LINK_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(com|cn|net|top|xyz|cc|io|me)\b|xhslink", re.I)
AD_RE = re.compile(r"加\s*(我|v|V|微|薇|威)|vx|v信|wx|微信|薇信|qq|QQ群|私信我|私我|私聊|滴滴我|主页有|看我主页|进群|拉群|代购|返现|优惠券|领券|"
                   r"低价|包邮|下单|链接|二维码|扫码|淘宝|拼多多|闲鱼|抖音号|互关|互粉|互赞|回关|关注我", re.I)
OFF_TOPIC_KW_RE = re.compile(
    r"ai\s*编程|vibecoding|vibe\s*coding|claude\s*code|cursor|copilot|程序员|写代码|代码|docker|python|javascript|"
    r"前端|后端|运维|算法刷题|游戏攻略|原神|王者|穿搭|美妆|口红|明星八卦|二次元",
    re.I,
)
HK_INS_CTX_RE = re.compile(r"港险|香港保险|香港储蓄|储蓄险|分红险|多币种|美元保单|保诚|友邦|宏利|安盛|万通|富通", re.I)
NEG_INS_RE = re.compile(
    r"后悔了|都是坑|真正的坑|千万别买|别买|劝退|踩大坑|割韭菜|骗局|智商税|前五年.{0,8}动不了|根本动不了|被坑了|坑死",
    re.I,
)
NOTE_ID_RE = re.compile(r"/(?:explore|search_result|discovery/item)/([a-f0-9]{16,32})", re.I)
WARN_KINDS = ("captcha", "verify", "rate_limit", "account_warning")
WARN_CN = {"captcha": "验证码/滑块", "verify": "安全验证", "rate_limit": "操作频繁限制", "account_warning": "账号警告/限制",
           "other": "异常提示"}
# url / document title / dialog + toast text -> what the page shows. Body text is not used for the softer words:
# a post about 违规停车 must not pause the account.
CAPTCHA_URL = re.compile(r"captcha|/website-login/verify|/verify|security-check|sec\.xiaohongshu|/risk", re.I)
CAPTCHA_TXT = re.compile(r"滑块|拖动.{0,6}(滑块|完成|拼图)|请完成(安全)?验证|安全验证|人机验证|(?:输入|填写|图形|安全)验证码|向右滑动|点击.{0,6}验证|captcha", re.I)
VERIFY_TXT = re.compile(r"身份验证|验证身份|手机号验证|短信验证|二次验证|请先验证")
RATE_TXT = re.compile(r"操作(过于)?频繁|访问(过于)?频繁|请求(过于)?频繁|太频繁|稍后再试|休息一下|请求太快|操作太快|评论(过于)?频繁|"
                      r"今日.{0,6}(已达|上限)|次数(已达)?上限|too many|rate limit", re.I)
ACCOUNT_TXT = re.compile(r"账号(异常|存在(安全)?风险|已被(封|限|禁)|违规|被限制|功能受限)|封禁|封号|禁言|限流|违反.{0,6}社区(规范|公约)|"
                         r"社区规范|违规(内容|行为|提醒)|功能(已被)?限制|暂时无法(评论|点赞|发布)|账号.{0,4}冻结|申诉")
BODY_STRONG = re.compile(r"请通过(安全)?验证|请完成(安全)?验证|账号已被(封禁|限制)|操作过于频繁")
LOGIN_URL = re.compile(r"/login|website-login(?!/(captcha|verify))|passport", re.I)
LOGIN_TXT = re.compile(r"扫码登录|登录后(推荐|查看|即可)|手机号登录|小红书.{0,4}APP.{0,4}扫码|使用小红书.{0,6}扫码|可用.{0,8}小红书.{0,8}扫码|请先登录|立即登录")

# what the gate looks for
SEND_RE = re.compile(r"^\s*(发送|发布|发表|提交|评论|回复|send|post|publish)\s*$", re.I)
SEND_LOOSE = re.compile(r"发送|发布笔记|发表|发布$|^发布|提交")
LIKE_RE = re.compile(r"^\s*(赞|点赞|喜欢|like)\s*$|点赞|like-wrapper|爱心", re.I)
ENTER_KEYS = re.compile(r"(^|\+)(enter|return|kp_enter)$", re.I)
SHELL_INPUT_RE = re.compile(r"xdotool|ydotool|9222|devtools|dispatchKeyEvent|dispatchMouseEvent|Input\.(insert|dispatch)|"
                            r"playwright|puppeteer|selenium|pyautogui|chrome-remote|wtype|xte\b", re.I)
BOS_SHELL_RE = re.compile(r"\b(9110|9210)\b|/mcp(?![\w.-])", re.I)   # BrowserOS's DevTools / MCP: around the gates
READ_TOOLS = {"screenshot", "scroll", "move", "files_list", "files_read", "read_image", "update_plan", "ask_user",
              "request_takeover", "remember", "done", "fail", "browser_back", "browser_forward", "send_file", "files_write"}


# ----------------------------------------------------------------------------- tables
def ensure_tables(store) -> None:
    store._x("CREATE TABLE IF NOT EXISTS xhs_drafts (id TEXT PRIMARY KEY, kind TEXT, status TEXT, target_url TEXT, "
             "target_title TEXT, target_excerpt TEXT, target_author TEXT, title TEXT, text TEXT, original_text TEXT, "
             "media TEXT, task_id TEXT, auto INTEGER DEFAULT 0, source TEXT, note TEXT, created_at REAL, decided_at REAL, "
             "sent_at REAL, sent_url TEXT)")
    store._x("CREATE TABLE IF NOT EXISTS xhs_actions (id TEXT PRIMARY KEY, day TEXT, kind TEXT, draft_id TEXT, "
             "target_url TEXT, task_id TEXT, created_at REAL)")
    ledger.migrate(store)
    store._x("CREATE INDEX IF NOT EXISTS ix_xhs_actions_day ON xhs_actions(day, kind)")
    store._x("CREATE INDEX IF NOT EXISTS ix_xhs_drafts_status ON xhs_drafts(status, created_at)")


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("AIW_TZ", "Asia/Shanghai"))
    except Exception:  # noqa: BLE001
        return None


def local(ts: Optional[float] = None) -> datetime:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), _tz())


def day_key(ts: Optional[float] = None) -> str:
    return local(ts).strftime("%Y-%m-%d")


# ----------------------------------------------------------------------------- settings
def _hm(s: str, dflt: str) -> str:
    m = re.match(r"^\s*(\d{1,2})[:：](\d{2})\s*$", str(s or ""))
    if not m or int(m.group(1)) > 24 or int(m.group(2)) > 59:
        return dflt
    return f"{min(int(m.group(1)), 23 if int(m.group(2)) else 24):02d}:{m.group(2)}"


def _social_xhs_account(store) -> Optional[dict]:
    """Return the first active Xiaohongshu account configured in the Social Ops Center, if any."""
    try:
        rows = store._x("SELECT id, config FROM social_accounts WHERE platform='xhs' ORDER BY created_at LIMIT 1")
        if rows:
            cfg = json.loads(rows[0]["config"] or "{}")
            cfg["id"] = rows[0]["id"]
            return cfg
    except Exception:
        pass
    return None


def settings(store) -> dict:
    raw = store.kv_get("xhs_settings", {}) or {}
    s = json.loads(json.dumps(DEFAULTS))
    for k, v in raw.items():
        if isinstance(v, dict) and isinstance(s.get(k), dict):
            s[k].update(v)
        else:
            s[k] = v
    # Inherit machine / persona / default keywords from the unified Social Studio XHS account when unset
    acc = _social_xhs_account(store)
    if acc:
        if acc.get("machine"):
            s["machine_id"] = acc["machine"]
        if not (s.get("persona") or "").strip() and acc.get("persona"):
            s["persona"] = str(acc["persona"]).strip()[:600]
        if not s.get("keywords") and acc.get("topics"):
            kws: list[str] = []
            for ln in str(acc["topics"]).splitlines():
                head = re.split(r"[｜|\-—，,（(：:？?]", ln.strip())[0].strip()
                # Skip long article titles; only keep concise 2-10 char search terms
                if 2 <= len(head) <= 10 and head not in kws:
                    kws.append(head)
                if len(kws) >= 6:
                    break
            s["keywords"] = kws
        # Publishing is handled deterministically by Social Studio; nurture handles like/comment/reply only
        s["actions"]["post"] = False
    return s


def save_settings(store, body: dict) -> dict:
    s = settings(store)
    for k in ("enabled", "auto_reply"):
        if k in body:
            s[k] = bool(body[k])
    for k in ("persona", "tone", "nurture_focus"):
        if k in body:
            s[k] = str(body[k] or "").strip()[:600]
    if "machine_id" in body:
        s["machine_id"] = body["machine_id"] or None
    if "keywords" in body:
        kw = body["keywords"]
        if isinstance(kw, str):
            kw = re.split(r"[,，、;；\n]+", kw)
        s["keywords"] = [k.strip()[:20] for k in kw if str(k).strip()][:30]
    if isinstance(body.get("caps"), dict):
        for k in KINDS:
            if k in body["caps"]:
                try:
                    s["caps"][k] = max(0, min(HARD_CAPS[k], int(body["caps"][k])))
                except (TypeError, ValueError):
                    pass
    if isinstance(body.get("actions"), dict):
        for k in KINDS:
            if k in body["actions"]:
                s["actions"][k] = bool(body["actions"][k])
    if isinstance(body.get("window"), dict):
        s["window"] = {"start": _hm(body["window"].get("start"), s["window"]["start"]),
                       "end": _hm(body["window"].get("end"), s["window"]["end"])}
    if isinstance(body.get("schedule"), dict):
        sc = body["schedule"]
        cur = s.get("schedule") or dict(DEFAULTS["schedule"])
        def _clamp(v, lo, hi, dflt):
            try:
                return max(lo, min(hi, int(v)))
            except (TypeError, ValueError):
                return dflt
        smin = _clamp(sc.get("sessions_min", cur.get("sessions_min", 4)), 1, 10, 4)
        smax = _clamp(sc.get("sessions_max", cur.get("sessions_max", 7)), smin, 12, max(smin, 7))
        fmin = _clamp(sc.get("float_min", cur.get("float_min", 55)), 20, 100, 55)
        fmax = _clamp(sc.get("float_max", cur.get("float_max", 90)), fmin, 100, max(fmin, 90))
        s["schedule"] = {"sessions_min": smin, "sessions_max": smax, "float_min": fmin, "float_max": fmax}
    store.kv_set("xhs_settings", s)
    store.kv_set("xhs_plan", {})          # re-plan today's random sessions with the new window/caps/schedule
    store.kv_set("xhs_daily_budget", {})  # re-roll today's floating targets with the new caps/float range
    return s


def default_machine(store) -> Optional[str]:
    """Prefer the local VM (home IP) over a cloud box (datacenter IP, more likely to be flagged)."""
    ms = store.machines()
    for m in ms:
        if (m.get("provider") or "") != "instabox":
            return m["id"]
    return ms[0]["id"] if ms else None


def machine_of(store) -> Optional[str]:
    return settings(store).get("machine_id") or default_machine(store)


# ----------------------------------------------------------------------------- counts and caps
def counts(store, day: Optional[str] = None) -> dict:
    ensure_tables(store)
    rows = store._x("SELECT kind, COUNT(*) AS n FROM xhs_actions WHERE day=? GROUP BY kind", (day or day_key(),))
    out = {k: 0 for k in KINDS}
    for r in rows:
        out[r["kind"]] = int(r["n"])
    return out


def reserved(store, kind: str) -> int:
    """Drafts that will use today's cap if sent: pending + approved, not yet sent, made today."""
    ensure_tables(store)
    start = local().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    r = store._x("SELECT COUNT(*) AS n FROM xhs_drafts WHERE kind=? AND status IN ('pending','approved') AND created_at>=?",
                 (kind, start))
    return int(r[0]["n"]) if r else 0


def daily_budget(store, now: Optional[float] = None, rng: Optional[random.Random] = None) -> dict:
    """Today's randomized anti-AI target budget (floating between float_min% and float_max% of each cap),
    persisted per local day so daily volume varies naturally and doesn't hit the exact ceiling every day."""
    now = now or time.time()
    today = day_key(now)
    s = settings(store)
    caps = {k: int((s.get("caps") or {}).get(k, 0)) for k in KINDS}
    sc = s.get("schedule") or DEFAULTS["schedule"]
    fmin = max(20, min(100, int(sc.get("float_min", 55))))
    fmax = max(fmin, min(100, int(sc.get("float_max", 90))))
    sig = f"{caps['like']}:{caps['comment']}:{caps['reply']}:{caps['post']}:{fmin}:{fmax}"
    saved = store.kv_get("xhs_daily_budget") or {}
    if saved.get("day") == today and saved.get("sig") == sig and isinstance(saved.get("targets"), dict):
        return {k: min(caps[k], int(saved["targets"].get(k, caps[k]))) for k in KINDS}
    rng = rng or random.Random()
    targets: dict[str, int] = {}
    for k in KINDS:
        cap = caps[k]
        if cap <= 0:
            targets[k] = 0
        elif k == "post" or cap <= 2:
            targets[k] = cap
        else:
            lo = max(1, int(round(cap * fmin / 100.0)))
            hi = max(lo, min(cap, int(round(cap * fmax / 100.0))))
            # Avoid always hitting the exact ceiling when cap >= 4 and fmax < 100
            if hi >= cap and fmax < 100 and cap >= 4:
                hi = cap - 1
            targets[k] = rng.randint(lo, max(lo, hi))
    store.kv_set("xhs_daily_budget", {"day": today, "sig": sig, "targets": targets})
    return targets


def budget_remaining(store, kind: str, include_reserved: bool = False, now: Optional[float] = None) -> int:
    """Remaining allowance against today's randomized daily target (always <= remaining() hard cap)."""
    target = int(daily_budget(store, now).get(kind, 0))
    cap = int(settings(store)["caps"].get(kind, 0))
    lim = min(cap, target)
    used = counts(store, day_key(now)).get(kind, 0) + (reserved(store, kind) if include_reserved else 0)
    used += store._x("SELECT count(*) n FROM xhs_drafts WHERE status IN ('sending','uncertain') "
                     "AND kind=? AND claim_day=?", (kind, day_key(now)))[0]["n"]
    return max(0, lim - used)


def remaining(store, kind: str, include_reserved: bool = False) -> int:
    cap = int(settings(store)["caps"].get(kind, 0))
    used = counts(store).get(kind, 0) + (reserved(store, kind) if include_reserved else 0)
    used += store._x("SELECT count(*) n FROM xhs_drafts WHERE status IN ('sending','uncertain') "
                     "AND kind=? AND claim_day=?", (kind, day_key()))[0]["n"]
    return max(0, cap - used)


def record(store, kind: str, draft_id: Optional[str] = None, target_url: str = "", task_id: Optional[str] = None,
           now: Optional[float] = None) -> dict:
    ensure_tables(store)
    return store.insert("xhs_actions", {"day": day_key(now), "kind": kind, "draft_id": draft_id,
                                        "target_url": (target_url or "")[:500], "task_id": task_id,
                                        "created_at": now or time.time()})


def can_act(store, kind: str, for_draft: bool = False) -> Optional[str]:
    """None when allowed, else the reason (in Chinese, shown to the model and the user)."""
    s = settings(store)
    p = pause_state(store)
    if p:
        return f"小红书运营已暂停到 {local(p['until']).strftime('%m-%d %H:%M')}（{p.get('reason', '')}），现在不能做任何操作"
    if not s["actions"].get(kind, False):
        return f"设置里关掉了「{KIND_CN[kind]}」"
    if remaining(store, kind, include_reserved=for_draft) <= 0:
        return f"今天的「{KIND_CN[kind]}」已到上限 {s['caps'].get(kind, 0)}"
    return None


# ----------------------------------------------------------------------------- pause
def pause_state(store, now: Optional[float] = None) -> Optional[dict]:
    p = store.kv_get("xhs_pause") or None
    if not p:
        return None
    if float(p.get("until") or 0) <= (now or time.time()):
        return None
    return p


async def trigger_pause(store, notifier, kind: str, detail: str = "", url: str = "", hours: float = 24,
                        sessions=None, task_id: Optional[str] = None, now: Optional[float] = None) -> dict:
    now = now or time.time()
    until = now + hours * 3600
    p = {"until": until, "kind": kind, "reason": WARN_CN.get(kind, kind), "detail": (detail or "")[:300],
         "url": url, "at": now, "task_id": task_id}
    store.kv_set("xhs_pause", p)
    if notifier:
        try:
            await notifier.notify("xhs_warning", f"小红书运营已暂停 {hours:g} 小时：{p['reason']}",
                                  (f"页面出现了{p['reason']}，所有自动操作已停止，{local(until).strftime('%m-%d %H:%M')} 前不会再动。"
                                   f"不会自动处理验证码。需要的话请在接管桌面里自己处理。{(' 详情：' + detail[:200]) if detail else ''}"),
                                  task_id=task_id, link=url or None)
        except Exception as e:  # noqa: BLE001
            log.warning("xhs notify failed: %s", e)
    if sessions is not None:
        await stop_live(sessions, except_task=task_id)
    return p


def resume(store) -> None:
    store.kv_set("xhs_pause", None)
    store.kv_set("xhs_plan", {})


async def stop_live(sessions, except_task: Optional[str] = None) -> int:
    n = 0
    for s in list(getattr(sessions, "live", {}).values()):
        t = s.task
        if t.id == except_task:
            continue
        if (t.source or "") == SOURCE and s.runner and not s.runner.done():
            s.control.stop()
            n += 1
    return n


# ----------------------------------------------------------------------------- page state
CREATOR_HOME = "https://creator.xiaohongshu.com/creator/home"
CREATOR_PUBLISH_IMAGE = "https://creator.xiaohongshu.com/publish/publish?from=menu&target=image"
CREATOR_PUBLISH_VIDEO = "https://creator.xiaohongshu.com/publish/publish?from=menu&target=video"
CREATOR_MANAGE = "https://creator.xiaohongshu.com/new/note-manager"


def classify(snap: dict) -> str:
    """xhs_probe snapshot -> ok | unavailable | login | captcha | verify | rate_limit | account_warning | no_browser | no_tab."""
    if not snap or snap.get("error"):
        return "no_browser"
    if not snap.get("url"):
        return "no_tab"
    url, title = snap.get("url") or "", snap.get("title") or ""
    alerts = " ".join(snap.get("alerts") or [])
    head = f"{title} {alerts}"
    body = snap.get("text") or ""
    if (re.search(r"/404(?:\b|\?)|error_code=300031", url, re.I)
            or re.search(r"当前笔记暂时无法浏览|你访问的页面不见了|请打开小红书\s*App\s*扫码查看|该笔记已被删除|笔记不见了", f"{head} {body[:600]}", re.I)):
        return "unavailable"
    if LOGIN_URL.search(url) or LOGIN_TXT.search(head) or snap.get("qr_login"):
        return "login"
    if re.search(r"接收短信|短信验证|手机验证|实名认证|身份验证|为确保是本人操作|请输入当前手机号", head):
        return "verify"
    if CAPTCHA_URL.search(url) or CAPTCHA_TXT.search(head) or snap.get("captcha_frame"):
        return "captcha"
    if RATE_TXT.search(head):
        return "rate_limit"
    if ACCOUNT_TXT.search(head):
        return "account_warning"
    if VERIFY_TXT.search(head):
        return "verify"
    if BODY_STRONG.search(body):
        return "rate_limit" if "频繁" in BODY_STRONG.search(body).group(0) else "captcha"
    return "ok"


def owner_matches(expected: str, snap: dict, expected_name: str = "") -> bool:
    """Match Xiaohongshu 24-char UID, custom red_id (小红书号), or nickname."""
    def _n(v: str) -> str:
        return (v or "").strip().lstrip("@").casefold()
    wants = {w for w in (_n(expected), _n(expected_name)) if w}
    if not wants:
        return True
    obs = {o for o in (_n(snap.get("owner") or ""), _n(snap.get("owner_red_id") or ""), _n(snap.get("owner_name") or "")) if o}
    if not obs:
        return True
    return bool(wants & obs)


def probe_command(sub: str = "state", extra: str = "") -> str:
    import shlex
    src = PROBE_SRC.read_bytes()
    b64 = base64.b64encode(src).decode()
    digest = hashlib.sha1(src).hexdigest()
    arg = f" {shlex.quote(extra)}" if extra else ""
    return (f'mkdir -p "$HOME/.config/aiw/xhs" && f="{REMOTE}" && '
            f'if [ "$(sha1sum "$f" 2>/dev/null | cut -d" " -f1)" != "{digest}" ]; then '
            f"echo '{b64}' | base64 -d > \"$f.tmp\" && mv \"$f.tmp\" \"$f\"; fi && python3 \"$f\" {shlex.quote(sub)}{arg}")


async def probe(computer, sub: str = "state", extra: str = "", timeout: float = 20) -> dict:
    # Backwards compatibility if called as probe(computer, 15)
    if isinstance(sub, (int, float)):
        timeout = float(sub)
        sub = "state"
    try:
        # Always target the user's logged-in local Chrome DevTools port (9222), never a dead BrowserOS port
        r = await computer.execute("shell.exec", {"command": probe_command(sub, extra),
                                                  "timeout": timeout}, timeout=timeout + 10)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    res = getattr(r, "result", None) or {}
    for line in reversed((res.get("stdout") or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {"error": str(res.get("stderr") or getattr(r, "error", None) or "no output")[-300:]}


async def open_creator(computer, url: str = CREATOR_PUBLISH_IMAGE) -> dict:
    return await probe(computer, "open", url, timeout=20)


async def open_main(computer, url: str = "https://www.xiaohongshu.com/explore") -> dict:
    return await probe(computer, "open", url, timeout=20)


async def publish_workflow(computer, account: dict, job: dict, assets: list[str], on_step=None) -> dict:
    """Run the 3-phase deterministic Xiaohongshu CDP publish/draft workflow with live checkpoints."""
    from .social.content import extract_hashtags, strip_hashtags
    raw_text = job.get("text") or ""
    tags = extract_hashtags(raw_text)
    body_plain = strip_hashtags(raw_text) if tags else raw_text
    payload: dict[str, Any] = {
        "kind": job.get("kind") or "post",
        "title": (job.get("title") or "").strip()[:20],
        "body": body_plain,
        "hashtags": tags,
        "files": ["~/workspace/uploads/social-" + k for k in (assets or [])],
        "identity": account.get("identity") or "",
        "account_name": account.get("name") or "",
        "steps": [],
    }

    def _emit(stage: str, steps: list[str], extra: dict | None = None):
        if on_step:
            try:
                on_step(stage, steps, extra or {})
            except Exception:
                pass

    def _b64(d: dict) -> str:
        return base64.b64encode(json.dumps(d, ensure_ascii=False).encode("utf-8")).decode("ascii")

    _emit("uploading", ["preflight:start"])
    r1 = await probe(computer, "wf_upload", _b64(payload), timeout=65)
    if not r1.get("ok"):
        return r1
    payload["steps"] = list(r1.get("steps") or [])

    _emit("filling", payload["steps"])
    r2 = await probe(computer, "wf_fill", _b64(payload), timeout=120)
    if not r2.get("ok"):
        return r2
    payload["steps"] = list(r2.get("steps") or [])
    payload["tags_mounted"] = list(r2.get("tags_mounted") or [])

    _emit("submitting", payload["steps"], {"tags_mounted": payload["tags_mounted"]})
    return await probe(computer, "wf_submit", _b64(payload), timeout=75)


async def check_page(store, notifier, computer, sessions=None, task_id: Optional[str] = None, *,
                     sub: str = "state") -> tuple[str, dict]:
    """Look at the xiaohongshu tab. A warning pauses everything; a login wall records quiet status (no takeover spam)."""
    snap = await probe(computer, sub)
    st = classify(snap)
    if st in WARN_KINDS:
        await trigger_pause(store, notifier, st, " ".join(snap.get("alerts") or [])[:200] or snap.get("title", ""),
                            snap.get("url", ""), sessions=sessions, task_id=task_id)
    elif st == "login":
        store.kv_set("xhs_nurture_note", "本地 VM Chrome 尚未登录小红书主站（www.xiaohongshu.com），请在运营工作台点「打开主站扫码」登录一次")
    return st, snap


def _bname(store, mid) -> str:
    from . import browseros as _bos
    return _bos.browser_name(store, mid)


async def notify_pending_comments(store, notifier, count: int, sample_title: str = "", sample_text: str = "",
                                  task_id: Optional[str] = None, *, force: bool = False) -> None:
    """Push an iPhone/Web notification when Xiaohongshu nurture drafts comments for user approval,
    deep-linking directly to the unified 运营 → 小红书 → 评论与互动 approval tab."""
    if not notifier or count <= 0:
        return
    now = time.time()
    last = float(store.kv_get("xhs_comment_notified_at") or 0)
    if not force and now - last < 25:
        return
    store.kv_set("xhs_comment_notified_at", now)
    acc = _social_xhs_account(store)
    deep = f"social/{acc['id']}?tab=inbox" if acc and acc.get("id") else "social/xhs?tab=inbox"
    title = f"小红书有 {count} 条评论待你审核授权"
    preview = (sample_text or "").strip().replace("\n", " ")[:60]
    where = f"《{sample_title[:24]}》" if sample_title else ""
    body = f"{where}{'：' if where and preview else ''}{preview or '点击进入运营评论页审核通过或修改后发出'}"
    try:
        await notifier.notify("social_comment", title, body[:180], task_id=task_id, deep=deep, level="timeSensitive")
    except Exception as e:  # noqa: BLE001
        log.warning("xhs comment notify failed: %s", e)


async def notify_login(store, notifier, task_id: Optional[str] = None) -> None:
    key = f"xhs_login_notified:{day_key()}"
    if store.kv_get(key) or not notifier:
        return
    store.kv_set(key, True)
    mid = machine_of(store)
    m = store.machine(mid) if mid else None
    await notifier.notify("xhs_login", "小红书需要登录一次",
                          f"「{(m or {}).get('name') or mid}」上的 {_bname(store, mid)} 还没登录小红书。打开 Aiw → 电脑 → 接管，在 {_bname(store, mid)} 里用小红书 App "
                          "扫一次二维码即可（登录状态会保存在这台电脑的浏览器里）。", task_id=task_id)


# ----------------------------------------------------------------------------- drafts
def _norm(t: str) -> str:
    return re.sub(r"[\s\W_]+", "", (t or "").lower())


def check_text(store, kind: str, text: str, title: str = "", target_title: str = "", target_excerpt: str = "") -> Optional[str]:
    t = (text or "").strip()
    if not t:
        return "草稿是空的"
    if LINK_RE.search(t) or LINK_RE.search(title or ""):
        return "草稿里不能有链接或网址"
    if AD_RE.search(t) or AD_RE.search(title or ""):
        return "草稿像广告或引流（微信/私信/互关/购买链接之类），不允许"
    if kind in ("comment", "reply"):
        ctx = f"{target_title} {target_excerpt} {t}"
        if HK_INS_CTX_RE.search(ctx) and NEG_INS_RE.search(t):
            return "香港保险/香港储蓄相关评论必须保持正面、理性、建设性的长期主义立场，禁止使用「后悔/都是坑/根本动不了/劝退」等负面表述；请重写或跳过该帖"
    lim = {"comment": 200, "reply": 200, "post": 1000}[kind]
    if len(t) > lim:
        return f"太长了（{len(t)} 字，上限 {lim}）"
    if kind == "post" and len(title or "") > 20:
        return "笔记标题最多 20 个字"
    n = _norm(t)
    if kind != "post" and len(n) < 4:
        return "评论太短，像机器人；根据笔记内容写一句具体的话"
    ensure_tables(store)
    for r in store._x("SELECT text FROM xhs_drafts WHERE kind=? AND status NOT IN ('failed','skipped') ORDER BY created_at DESC LIMIT 300", (kind,)):
        o = _norm(r["text"])
        if o and (o == n or difflib.SequenceMatcher(None, o, n).ratio() > 0.8):
            return "和以前写过的一条几乎一样；每条都要根据这篇笔记的内容重新写，不要套模板"
    return None


def draft_view(d: dict) -> dict:
    d = dict(d)
    try:
        d["media"] = json.loads(d.get("media") or "[]")
    except ValueError:
        d["media"] = []
    return d


def create_draft(store, kind: str, text: str, target_url: str = "", target_title: str = "", target_excerpt: str = "",
                 target_author: str = "", title: str = "", media: Optional[list] = None, task_id: Optional[str] = None,
                 source: str = "agent", approved: bool = False, *, parent_id="", owner_id="", machine="", social_id="",
                 verified_parent=False) -> dict:
    """-> {"draft": row} or {"error": reason}. Replies are auto-approved when auto_reply is on."""
    if kind not in ("comment", "reply", "post"):
        return {"error": f"unknown kind {kind}"}
    why = can_act(store, kind, for_draft=True)
    if why:
        return {"error": why}
    why = check_text(store, kind, text, title, target_title=target_title, target_excerpt=target_excerpt)
    if why:
        return {"error": why}
    if kind != "post" and not (target_url or "").strip():
        return {"error": "评论/回复要给出目标笔记的链接 target_url"}
    auto = bool(kind == "reply" and verified_parent and parent_id and owner_id and settings(store).get("auto_reply")
                and not REVIEW.search(text + " " + (target_excerpt or "")))
    if parent_id and store._x("SELECT id FROM xhs_drafts WHERE owner_id=? AND parent_id=? AND status NOT IN ('failed','skipped')",
                              (owner_id, parent_id)):
        return {"error": "该评论已有回复或待处理草稿"}
    if kind == "comment":
        nid = _note_id_of(target_url)
        if nid and store._x(
            "SELECT id FROM xhs_drafts WHERE kind='comment' AND target_url LIKE ? AND status NOT IN ('failed','skipped') LIMIT 1",
            (f"%/{nid}%",),
        ):
            return {"error": "这篇笔记已经起草过评论了，换一篇笔记再写，不要对同一篇笔记重复起草"}
    status = "approved" if (auto or approved) else "pending"
    row = store.insert("xhs_drafts", {
        "kind": kind, "status": status, "target_url": (target_url or "")[:500], "target_title": (target_title or "")[:120],
        "target_excerpt": (target_excerpt or "")[:300], "target_author": (target_author or "")[:60], "title": (title or "")[:40],
        "text": text.strip(), "original_text": text.strip(), "media": json.dumps(media or [], ensure_ascii=False),
        "parent_id": parent_id, "owner_id": owner_id, "machine": machine, "social_id": social_id,
        "task_id": task_id, "auto": 1 if auto else 0, "source": source,
        "decided_at": time.time() if status == "approved" else None})
    return {"draft": draft_view(row)}


def decide(store, did: str, action: str, text: Optional[str] = None, title: Optional[str] = None) -> dict:
    ensure_tables(store)
    d = store.get("xhs_drafts", did)
    if not d:
        return {"error": "not found"}
    if d["status"] not in ("pending", "approved"):
        return {"error": f"这条草稿已经是 {d['status']}"}
    fields: dict[str, Any] = {}
    if text is not None and text.strip() and text.strip() != d["text"]:
        why = check_text(store, d["kind"], text, title if title is not None else d.get("title") or "")
        if why and "几乎一样" not in why:
            return {"error": why}
        fields["text"] = text.strip()
    if title is not None and d["kind"] == "post":
        fields["title"] = title.strip()[:40]
    if action == "approve":
        fields.update(status="approved", decided_at=time.time())
    elif action == "skip":
        fields.update(status="skipped", decided_at=time.time())
    elif action != "edit":
        return {"error": f"unknown action {action}"}
    if action == "edit":
        fields.update(status="pending", decided_at=None, auto=0)
    if d.get("social_id"):
        return {"error": "运营中心的排期不可在此改动"}
    with store.lock, store.db:
        changed = store.db.execute("UPDATE xhs_drafts SET " + ",".join(f"{k}=?" for k in fields)
                                   + " WHERE id=? AND status IN ('pending','approved') AND text=? AND title=?",
                                   (*fields.values(), did, d["text"], d["title"])).rowcount
    if not changed:
        return {"error": "草稿状态已变化，请刷新"}
    _wake(d.get("task_id"))
    if action == "approve":
        add_soon_slot(store)
    return {"draft": draft_view(store.get("xhs_drafts", did))}


def drafts(store, status: Optional[str] = None, limit: int = 100) -> list[dict]:
    ensure_tables(store)
    if status:
        sts = tuple(status.split(","))
        rows = store.all("xhs_drafts", f"status IN ({','.join('?' * len(sts))})", sts, limit=limit)
    else:
        rows = store.all("xhs_drafts", limit=limit)
    return [draft_view(r) for r in rows]


# a review call waits on these; the queue page wakes it when the user decides drafts one by one
_waiters: dict[str, asyncio.Event] = {}


def _wake(task_id: Optional[str]) -> None:
    ev = _waiters.get(task_id or "")
    if ev:
        ev.set()


# ----------------------------------------------------------------------------- scheduling
def _window(s: dict, day: datetime) -> tuple[float, float]:
    def at(hm: str) -> float:
        h, m = (int(x) for x in hm.split(":"))
        base = day.replace(hour=0, minute=0, second=0, microsecond=0)
        return (base + timedelta(hours=h, minutes=m)).timestamp()
    a, b = at(s["window"]["start"]), at(s["window"]["end"])
    if b <= a:
        b += 86400
    return a, b


def in_window(s: dict, now: Optional[float] = None) -> bool:
    now = now or time.time()
    d = local(now)
    for off in (0, -1):
        a, b = _window(s, d + timedelta(days=off))
        if a <= now < b:
            return True
    return False


def plan_day(s: dict, now: float, rng: Optional[random.Random] = None) -> list[float]:
    """Stratified random session start times spread across today's active window (e.g. 09:30-22:30):
    defaults to 4-7 random sessions per day, spread across uneven buckets with random minutes/seconds
    and >= 45 min spacing so nothing ever runs on a fixed clock or burns the whole day in one shot."""
    rng = rng or random.Random()
    a, b = _window(s, local(now))
    if now >= b:
        a, b = _window(s, local(now) + timedelta(days=1))
    start = max(a, now + rng.uniform(180, 1200))
    if start >= b - 900:
        return []
    caps = s.get("caps") or {}
    load = sum(int(caps.get(k, 0)) for k in KINDS if (s.get("actions") or {}).get(k))
    if load <= 0:
        return []
    sc = s.get("schedule") or DEFAULTS["schedule"]
    smin = max(1, min(10, int(sc.get("sessions_min", 4))))
    smax = max(smin, min(12, int(sc.get("sessions_max", 7))))
    span = b - 900 - start
    min_gap = 45 * 60
    max_fit = max(1, int(span // min_gap) + 1)
    # Scale down gracefully if only part of the day's window remains
    full_span = max(3600.0, (b - a) - 900.0)
    frac = min(1.0, span / full_span)
    want_lo = max(1, int(round(smin * frac)))
    want_hi = max(want_lo, int(round(smax * frac)))
    n = min(max_fit, rng.randint(want_lo, want_hi))
    if n <= 1:
        return [start + rng.uniform(0, min(span, 1800))]
    # Stratified buckets across [start, b - 900] with random jitter inside each bucket
    bucket = span / n
    times: list[float] = []
    for i in range(n):
        lo = start + i * bucket + (bucket * 0.08 if i > 0 else 0)
        hi = start + (i + 1) * bucket - (bucket * 0.08 if i < n - 1 else 0)
        if times:
            lo = max(lo, times[-1] + min_gap)
        if lo > hi:
            if times and times[-1] + min_gap <= b - 900:
                times.append(min(b - 900, times[-1] + min_gap + rng.uniform(0, 600)))
            continue
        times.append(rng.uniform(lo, hi))
    return sorted(times)


def session_slice(store, rng: Optional[random.Random] = None, slots_left: int = 1, manual: bool = False) -> dict[str, int]:
    """Compute a natural, human-sized per-session target slice from today's randomized daily budget.
    Never dumps the full day's budget into a single session — even on manual runs."""
    rng = rng or random.Random()
    s = settings(store)
    sc = s.get("schedule") or DEFAULTS["schedule"]
    smin = max(2, int(sc.get("sessions_min", 4)))
    # Even if triggered manually (slots_left=1), treat it as 1 slice out of >= 3 sessions
    effective_slots = max(slots_left, max(3, smin - 1)) if manual else max(1, slots_left)
    per_session_max = {"like": 7, "comment": 2, "reply": 5}
    out: dict[str, int] = {}
    for k in ("like", "comment", "reply"):
        if not (s.get("actions") or {}).get(k):
            out[k] = 0
            continue
        r = budget_remaining(store, k, include_reserved=k != "like")
        if r <= 0:
            out[k] = 0
            continue
        if effective_slots == 1:
            out[k] = min(r, per_session_max[k])
        else:
            share = r / effective_slots * rng.uniform(0.65, 1.35)
            # For comments, occasionally do 0 on browse+like-only sessions when several slots remain
            if k == "comment" and effective_slots >= 3 and r < effective_slots and rng.random() < 0.3:
                out[k] = 0
            else:
                out[k] = max(1, min(r, per_session_max[k], int(round(share)) or 1))
    return out


def session_prompt(store, rng: Optional[random.Random] = None, slots_left: int = 1,
                   targets: Optional[dict[str, int]] = None) -> tuple[str, int, int]:
    """-> (prompt, max_steps, timeout_s) for one short, human-like nurture session."""
    rng = rng or random.Random()
    if targets is None:
        targets = session_slice(store, rng=rng, slots_left=slots_left)
    approved = [d for d in drafts(store, "approved", 50) if not d.get("social_id")]
    minutes = rng.choice((8, 10, 12, 15, 18))
    steps = max(34, min(56, int(minutes * 3.0) + 10))
    lines = [f"【技能：{SKILL_ID}】小红书互动养号会话（本轮轻度互动约 {minutes} 分钟，完成本轮小目标立即收尾，不要拖长，更不要一次把当天额度刷满）。",
             "重要规则：",
             "1. 严禁使用 BrowserOS（禁止 bos_*），也不要用 browser_navigate 或在地址栏打字输网址（容易丢字符搜成 Google）！",
             "2. 浏览列表必须用 xhs_browse(keyword)（直接返回笔记标题与完整链接），打开某篇笔记阅读正文必须用 xhs_open(url)，点赞直接调用 xhs_like(post_url, post_title)（自动通过 9222 Chrome CDP 真实点亮红心并核验）；调用 xhs_draft 时必须传入完整的 target_url（绝对不要截断 xsec_token），同一篇笔记只起草 1 条评论。",
             "3. 【垂直领域铁律】本账号严格只围绕 xhs_status.keywords 与 persona 对应的垂直领域互动！绝对不要受全局用户记忆中的其他兴趣影响（严禁搜索、点赞或评论 AI 编程、VibeCoding、开发技术、Docker、游戏、泛娱乐等无关内容）。每次浏览都从 xhs_status.keywords 里挑选 2-3 个关键词调用 xhs_browse(keyword)。",
             "4. 【正面建设性立场铁律】本账号面向内地客户做香港保险、香港储蓄与家庭长期规划的正面口碑建设：凡涉及香港保险、香港储蓄险、多币种配置、香港医疗与教育的笔记，评论必须正面、理性、建设性、体现长期主义视角（例如肯定多币种分散、长期复利、保单规划灵活性，或从「长钱长配、短钱留活」的角度理性交流）；严禁写负面劝退/踩坑/唱衰言论（如「后悔了」「都是坑」「前五年根本动不了」「别买」等）——遇到情绪化唱衰的帖子直接跳过不评论；同时严格合规，不硬推销、不留任何联系方式。",
             "5. 如果某篇笔记返回 404 /「当前笔记暂时无法浏览」/「请打开小红书App扫码查看」/ skipped=true，这只是单篇笔记仅限 App 查看或已删除，不是账号风控！绝对不要调用 xhs_warning，直接跳过这篇继续打开下一篇笔记。",
             "6. 不要在 /notification 通知页反复点旧卡片死循环（如果打开 1 次没有新评论就直接跳过）；如果未登录主站，直接 done 说明即可，绝不发起桌面接管。",
             "先调用 xhs_status 看设置、今日随机浮动目标、本轮小目标和待发送草稿。"]
    s_now = settings(store)
    focus = (s_now.get("nurture_focus") or "").strip()
    if focus:
        lines.append(f"【本周复盘调整·优先抓流量的热点养号方向】：{focus}")
    if approved:
        lines.append(f"先处理 {len(approved)} 条已批准的草稿：对每条评论/回复直接调用 xhs_send_approved(id)（一键通过 9222 Chrome CDP 打开笔记、精准输入并点击发送核验）。")
    goals = []
    if targets.get("like"):
        goals.append(f"浏览兴趣相近的笔记，真正读过后点赞 {targets['like']} 篇（达到即止）")
    if targets.get("comment"):
        goals.append(f"挑 {targets['comment']} 篇真正有话可说的笔记起草评论（达到即止）")
    if targets.get("reply"):
        goals.append(f"顺手看一眼通知页，若我笔记下有新评论则最多起草 {targets['reply']} 条回复（无新评论直接跳过）")
    rng.shuffle(goals)
    if goals:
        lines.append("本轮小目标（分批次模拟真人，完成即收尾，绝对不要超额）：" + "；".join(goals) + "。")
    else:
        lines.append("今日随机目标已达成，本次只需处理待发草稿（如有）后直接调用 done 收尾即可。")
    lines.append("本轮评论/回复草稿最后一起用 xhs_review 送审，完成后直接调用 done 结束（本任务不需要写任何文件或代码）。遇到验证码、验证、频繁提示或账号警告立即调用 xhs_warning 并结束。")
    return "\n".join(lines), steps, minutes * 60 + 240


def active_xhs_task(store, sessions=None) -> Optional[dict]:
    """Return currently running/waiting/queued XHS nurture task metadata (id, status, thread_id, step, started_at)."""
    if sessions is not None:
        for s in list(getattr(sessions, "live", {}).values()):
            if (s.task.source or "") == SOURCE and s.runner and not s.runner.done():
                t = store.get("tasks", s.task.id) or {}
                step = 0
                if t.get("session_id"):
                    r = store._x("SELECT MAX(step) AS st FROM agent_events WHERE session_id=?", (t["session_id"],))
                    step = int((r[0]["st"] if r and r[0]["st"] is not None else 0))
                return {
                    "id": s.task.id,
                    "status": t.get("status") or "running",
                    "thread_id": t.get("thread_id") or "",
                    "started_at": t.get("created_at") or 0,
                    "updated_at": t.get("updated_at") or 0,
                    "step": step,
                }
    rows = store._x(
        "SELECT id, status, thread_id, session_id, created_at, updated_at FROM tasks "
        "WHERE source=? AND status IN ('running','queued','waiting','waiting_input','waiting_confirm','takeover') "
        "ORDER BY created_at DESC LIMIT 1",
        (SOURCE,),
    )
    if not rows:
        return None
    t = rows[0]
    step = 0
    if t.get("session_id"):
        r = store._x("SELECT MAX(step) AS st FROM agent_events WHERE session_id=?", (t["session_id"],))
        step = int((r[0]["st"] if r and r[0]["st"] is not None else 0))
    return {
        "id": t["id"],
        "status": t["status"],
        "thread_id": t.get("thread_id") or "",
        "started_at": t.get("created_at") or 0,
        "updated_at": t.get("updated_at") or 0,
        "step": step,
    }


def live_xhs_task(sessions) -> bool:
    for s in list(getattr(sessions, "live", {}).values()):
        if (s.task.source or "") == SOURCE and s.runner and not s.runner.done():
            return True
    st = sessions.store
    return bool(st._x("SELECT id FROM tasks WHERE source=? AND status='queued' LIMIT 1", (SOURCE,)))


def add_soon_slot(store, now: Optional[float] = None) -> None:
    """Approved drafts are sent immediately via CDP when possible; if queued, ensure a slot exists soon."""
    now = now or time.time()
    s = settings(store)
    if not s.get("enabled") or pause_state(store, now):
        return
    t = now + random.uniform(300, 1500)
    if not in_window(s, t):
        return
    plan = store.kv_get("xhs_plan") or {}
    slots = [x for x in plan.get("slots") or [] if x > now]
    if any(x - now < 3600 for x in slots):
        return
    plan.setdefault("day", day_key(now))
    plan["slots"] = sorted(slots + [t])
    store.kv_set("xhs_plan", plan)


async def start_session(store, sessions, reason: str = "", slots_left: int = 1, title: str = "", *,
                        require_login_check: bool = True, manual: bool = False) -> dict:
    mid = machine_of(store)
    if not mid:
        raise RuntimeError("没有可用的电脑")
    if require_login_check:
        try:
            comp = sessions.computer(mid)
            snap = await probe(comp, "state_main", timeout=18)
            st = classify(snap)
            if st in WARN_KINDS:
                await trigger_pause(store, None, st, snap.get("title", ""), snap.get("url", ""), sessions=sessions)
                raise RuntimeError(f"小红书主站触发{WARN_CN.get(st, st)}，已暂停 24 小时")
            if st in ("login", "no_browser"):
                msg = ("本地 VM Chrome 尚未登录小红书主站（www.xiaohongshu.com），请先在运营工作台点「打开主站扫码」登录一次"
                       if st == "login" else "本地 VM Chrome 未运行或未开启 9222 调试端口")
                store.kv_set("xhs_nurture_note", msg)
                raise RuntimeError(msg)
            store.kv_set("xhs_nurture_note", "")
        except RuntimeError:
            raise
        except Exception:
            pass
    targets = session_slice(store, slots_left=slots_left, manual=manual)
    prompt, steps, secs = session_prompt(store, slots_left=slots_left, targets=targets)
    res = await sessions.submit(prompt, mid, source=SOURCE, max_steps=steps, timeout_s=secs,
                                title=title or "📕 小红书互动养号")
    tid = (res.get("task") or {}).get("id") if isinstance(res, dict) else None
    if tid:
        task_state(tid)["session_limits"] = dict(targets)
        task_state(tid)["session_done"] = {"like": 0, "comment": 0, "reply": 0}
    return res


async def tick(sched, now: Optional[float] = None) -> Optional[dict]:
    """Called on every scheduler tick. Starts at most one nurture session when one is due."""
    store, sessions = sched.store, sched.sessions
    now = now or time.time()
    ensure_tables(store)
    store._x("UPDATE xhs_drafts SET status='failed',note='浏览器未领取，已失效' "
             "WHERE status='approved' AND social_id!='' AND created_at<?", (now-1800,))
    store._x("UPDATE xhs_drafts SET status='uncertain',claim='',note='执行中断，需人工核实' "
             "WHERE status='sending' AND decided_at<?", (now-3600,))
    s = settings(store)
    if not s.get("enabled") or pause_state(store, now):
        return None
    # Ensure today's randomized daily target budget is rolled
    daily_budget(store, now)
    plan = store.kv_get("xhs_plan") or {}
    if plan.get("day") != day_key(now):
        slots_new = plan_day(s, now)
        plan = {"day": day_key(now), "slots": slots_new, "total": len(slots_new), "done": 0}
        store.kv_set("xhs_plan", plan)
    slots = sorted(plan.get("slots") or [])
    due = [x for x in slots if x <= now]
    if not due:
        return None
    if not in_window(s, now):
        plan["slots"] = [x for x in slots if x > now]
        store.kv_set("xhs_plan", plan)
        return None
    # If today's randomized floating targets are all fulfilled (and no approved drafts waiting), rest for the day
    has_work = any(budget_remaining(store, k, include_reserved=k != "like", now=now) > 0
                   for k in ("like", "comment", "reply") if (s.get("actions") or {}).get(k))
    has_approved = any(not d.get("social_id") for d in drafts(store, "approved", 20))
    if not has_work and not has_approved:
        plan["slots"] = []
        store.kv_set("xhs_plan", plan)
        return None
    mid = machine_of(store)
    if live_xhs_task(sessions) or (mid and sessions.busy_session(mid)):
        # the computer is busy: try again a little later, still inside the window
        plan["slots"] = [x for x in slots if x > now] + ([now + random.uniform(600, 1800)] if in_window(s, now + 1800) else [])
        store.kv_set("xhs_plan", plan)
        return None
    plan["slots"] = [x for x in slots if x > now]
    plan["done"] = int(plan.get("done") or 0) + 1
    plan["last"] = now
    store.kv_set("xhs_plan", plan)
    try:
        return await start_session(store, sessions, slots_left=len(plan["slots"]) + 1, manual=False)
    except Exception as e:  # noqa: BLE001
        log.warning("xhs nurture session skipped: %s", e)
        return None


# ----------------------------------------------------------------------------- agent tools
def is_xhs_task(task) -> bool:
    if (getattr(task, "source", "") or "") == SOURCE:
        return True
    try:
        from agent_runtime import skills as _sk
        names = [n.lower() for n in _sk.picked(task.prompt) + _sk.auto(task.prompt)]
        return SKILL_ID in names or "小红书运营" in names
    except Exception:  # noqa: BLE001
        return False


def task_state(task_id: str) -> dict:
    return _STATE.setdefault(task_id, {"armed": None, "like_tokens": [], "typed": False, "stopped": False, "url_by_nid": {}})


_STATE: dict[str, dict] = {}
_SEND_LOCK: Optional[asyncio.Lock] = None


def _send_lock() -> asyncio.Lock:
    global _SEND_LOCK
    if _SEND_LOCK is None:
        _SEND_LOCK = asyncio.Lock()
    return _SEND_LOCK


def _note_id_of(url: str) -> str:
    m = NOTE_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _remember_url(state: dict, url: str) -> None:
    nid = _note_id_of(url)
    if not nid or not url:
        return
    cache = state.setdefault("url_by_nid", {})
    prev = cache.get(nid) or ""
    if len(url) >= len(prev):
        cache[nid] = url


def _heal_url(state: dict, url: str) -> str:
    nid = _note_id_of(url)
    if not nid:
        return url
    cached = (state.get("url_by_nid") or {}).get(nid) or ""
    return cached if len(cached) > len(url or "") else url


async def send_approved_draft(store, sessions, notifier, did: str, task_id: str = "xhs-auto-send") -> dict:
    """Deterministically send one approved Xiaohongshu comment/reply via local VM 9222 Chrome CDP."""
    ensure_tables(store)
    async with _send_lock():
        d = store.get("xhs_drafts", did)
        if not d:
            return {"ok": False, "error": "草稿不存在"}
        if d["status"] != "approved":
            return {"ok": False, "error": f"草稿状态为 {d['status']}，无需发送"}
        if d["kind"] not in ("comment", "reply"):
            return {"ok": False, "error": "仅支持评论/回复自动发送"}
        if d.get("social_id"):
            return {"ok": False, "error": "运营中心任务由独立发布流处理"}
        why = can_act(store, d["kind"])
        if why:
            return {"ok": False, "error": why}
        if d["kind"] == "reply" and not d.get("parent_id"):
            with store.lock, store.db:
                store.db.execute("UPDATE xhs_drafts SET status='failed', note=? WHERE id=? AND status='approved'",
                                 ("缺少原评论 ID（无法精确定位回复），已跳过", did))
            return {"ok": False, "error": "缺少原评论 ID，无法自动回复"}
        mid = d.get("machine") or machine_of(store)
        if not mid:
            return {"ok": False, "error": "没有可用的电脑"}
        if not ledger.claim(store, d, task_id):
            return {"ok": False, "error": "草稿已被领取或超出今日额度"}
        try:
            comp = sessions.computer(mid)
            payload = {
                "target_url": d["target_url"],
                "text": d["text"],
                "kind": d["kind"],
                "parent_id": d.get("parent_id") or "",
            }
            b64 = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
            res = await probe(comp, "send_comment", b64, timeout=45)
        except Exception as e:  # noqa: BLE001
            ledger.settle(store, did, task_id, "failed", note=f"CDP 通信异常: {str(e)[:120]}")
            return {"ok": False, "error": str(e)[:160]}
        st_page = res.get("state") or ""
        if st_page in WARN_KINDS:
            await trigger_pause(store, notifier, st_page, " ".join(res.get("alerts") or [])[:200],
                                res.get("url") or d["target_url"], sessions=sessions, task_id=task_id)
            ledger.settle(store, did, task_id, "uncertain" if res.get("sent") else "failed",
                          note=f"触发页面限制 ({st_page})")
            return {"ok": False, "state": st_page, "error": res.get("error") or f"触发 {st_page}"}
        if res.get("ok") and res.get("sent"):
            note = "已通过 CDP 发出并核实上墙" if res.get("verified") else "已通过 CDP 发出"
            ledger.settle(store, did, task_id, "sent", res.get("url") or d["target_url"], note)
            log.info("xhs comment sent via CDP: %s (%s)", did, note)
            return {"ok": True, "sent": True, "verified": bool(res.get("verified")), "id": did, "note": note}
        err = res.get("error") or "自动发送失败"
        ledger.settle(store, did, task_id, "failed", note=err[:240])
        log.warning("xhs comment send failed: %s -> %s", did, err)
        return {"ok": False, "sent": False, "id": did, "error": err}


async def _dispatch_approved_batch(store, sessions, notifier, dids: list[str]) -> None:
    for did in dids:
        try:
            await send_approved_draft(store, sessions, notifier, did)
            await asyncio.sleep(2.5)
        except Exception as e:  # noqa: BLE001
            log.warning("xhs auto-dispatch %s failed: %s", did, e)


def _schema(name: str, desc: str, props: dict, req: list) -> dict:
    return {"name": name, "description": desc, "parameters": {"type": "object", "properties": props, "required": req}}


def task_tools(store, notifier, task, computer, confirm, sessions=None) -> dict:
    """Extra agent tools for a 小红书运营 task."""
    ensure_tables(store)
    st = task_state(task.id)
    tools: dict = {}

    def tool(name, desc, props, req, max_result=1600):
        def deco(fn):
            fn.needs_confirm = lambda a: False   # the tools gate themselves; xhs_review raises its own card
            fn.max_result = max_result
            tools[name] = (_schema(name, desc, props, req), fn)
            return fn
        return deco

    async def page_ok() -> Optional[str]:
        stt, snap = await check_page(store, notifier, computer, sessions, task.id, sub="state_main")
        if stt in WARN_KINDS:
            st["stopped"] = True
            return (f"STOP: 页面出现{WARN_CN[stt]}。已暂停所有小红书操作 24 小时并通知用户。不要尝试处理验证码，"
                    "不要再点任何东西，立即调用 done 说明情况。")
        if stt == "login":
            st["stopped"] = True
            store.kv_set("xhs_nurture_note", "小红书主站未登录，请先在运营工作台点「打开主站扫码」登录一次")
            return ("NEED_LOGIN: 这台电脑的 Chrome 尚未登录小红书主站。不要调用 request_takeover 弹窗打扰用户，"
                    "直接调用 done 说明「本地 VM Chrome 尚未登录小红书主站，请在运营工作台扫码登录后重试」即可。")
        return None

    @tool("xhs_status", "小红书运营: settings (persona, keywords, tone, which actions are on, auto_reply), today's counts and "
          "remaining caps, pause state, drafts approved and waiting to be sent, and whether the browser tab shows a login wall "
          "or a warning. Call it first in every session.", {}, [], max_result=3000)
    async def xhs_status(a: dict) -> str:
        s = settings(store)
        stt, snap = await check_page(store, notifier, computer, sessions, task.id, sub="state_main")
        out = {"persona": s["persona"], "keywords": s["keywords"], "tone": s["tone"], "actions": s["actions"],
               "auto_reply": s["auto_reply"], "caps": s["caps"], "daily_budget": daily_budget(store),
               "done_today": counts(store),
               "remaining": {k: budget_remaining(store, k, include_reserved=k != "like") for k in KINDS},
               "session_limits": st.get("session_limits") or {},
               "session_done": st.get("session_done") or {},
               "paused": pause_state(store), "page": stt, "page_url": snap.get("url"),
               "visible_comments": snap.get("visible_comments", [])[:10] if snap.get("owner") and snap.get("author") == snap.get("owner") else [],
               "approved_to_send": [{"id": d["id"], "kind": d["kind"], "target_url": d["target_url"],
                                     "target_title": d["target_title"]} for d in drafts(store, "approved", 30) if ledger.active(store, d, task.prompt)],
               "pending_review": len(drafts(store, "pending", 100))}
        if stt in WARN_KINDS:
            st["stopped"] = True
            out["STOP"] = "页面出现警告/验证，已暂停 24 小时并通知用户，立即 done。"
        if stt == "login":
            st["stopped"] = True
            out["NEED_LOGIN"] = "本地 VM Chrome 尚未登录小红书主站，不要调用 request_takeover，直接调用 done 提示用户在运营工作台点「打开主站扫码」即可。"
        return json.dumps(out, ensure_ascii=False)

    @tool("xhs_browse", "Open xiaohongshu.com search feed directly via 9222 Chrome CDP (never types in address bar) "
          "and return a clean JSON list of visible notes (title, author, likes, full url). ONLY use keywords matching "
          "xhs_status.keywords (the account's vertical); never search off-topic tech/AI/entertainment keywords.",
          {"keyword": {"type": "string", "description": "从 xhs_status.keywords 选择的垂直领域搜索关键词"}}, [], max_result=3200)
    async def xhs_browse(a: dict) -> str:
        s = settings(store)
        allowed_kws = [k.strip() for k in (s.get("keywords") or []) if str(k).strip()]
        kw = str(a.get("keyword") or "").strip()[:40]
        profile_txt = " ".join(allowed_kws) + " " + str(s.get("persona") or "")
        if kw and OFF_TOPIC_KW_RE.search(kw) and not OFF_TOPIC_KW_RE.search(profile_txt):
            return (f"REFUSED: 关键词「{kw}」偏离当前账号垂直定位！严禁搜索 AI编程/开发/泛娱乐 等无关内容"
                    f"（不要把全局用户记忆带入小红书养号），请仅从 xhs_status.keywords（{', '.join(allowed_kws[:8]) or '港漂, 香港储蓄险, 香港教育'}）中选择。")
        if not kw and allowed_kws:
            kw = random.choice(allowed_kws)
        res = await probe(computer, "feed", kw, timeout=30)
        st_page = res.get("state") or classify(res)
        if st_page in WARN_KINDS:
            await trigger_pause(store, notifier, st_page, res.get("url", ""), res.get("url", ""), sessions=sessions, task_id=task.id)
            st["stopped"] = True
            return f"STOP: 页面出现{WARN_CN.get(st_page, st_page)}，已暂停 24 小时，立即 done。"
        if st_page == "login":
            st["stopped"] = True
            store.kv_set("xhs_nurture_note", "小红书主站未登录，请在运营工作台点「打开主站扫码」登录一次")
            return "NEED_LOGIN: 小红书主站未登录，不要发起接管，直接 done 提示用户扫码。"
        items = res.get("items") or []
        for it in items:
            _remember_url(st, it.get("url") or "")
        return json.dumps({"keyword": kw, "url": res.get("url", ""), "items": items}, ensure_ascii=False)

    @tool("xhs_open", "Navigate 9222 Chrome directly to a xiaohongshu.com note URL via CDP and return its title, author, "
          "full body description, and visible comments so you can truly read it before liking or commenting.",
          {"url": {"type": "string"}}, ["url"], max_result=3200)
    async def xhs_open(a: dict) -> str:
        u = _heal_url(st, str(a.get("url") or "").strip())
        if not u.startswith("http") or "xiaohongshu.com" not in u:
            return "REFUSED: 请提供完整的 https://www.xiaohongshu.com/... 链接"
        _remember_url(st, u)
        res = await probe(computer, "nav_main", u, timeout=25)
        st_page = res.get("state") or classify(res)
        if st_page == "unavailable" or res.get("skipped"):
            return json.dumps({
                "skipped": True,
                "url": res.get("url", u),
                "reason": "该笔记暂时无法在网页端浏览（404 / 仅限 App 查看），非账号风控！请直接跳过这篇，不要调用 xhs_warning，继续用 xhs_open 打开列表里的下一篇笔记。",
            }, ensure_ascii=False)
        if st_page in WARN_KINDS:
            await trigger_pause(store, notifier, st_page, res.get("title", ""), res.get("url", ""), sessions=sessions, task_id=task.id)
            st["stopped"] = True
            return f"STOP: 页面出现{WARN_CN.get(st_page, st_page)}，已暂停 24 小时，立即 done。"
        if st_page == "login":
            st["stopped"] = True
            store.kv_set("xhs_nurture_note", "小红书主站未登录，请在运营工作台点「打开主站扫码」登录一次")
            return "NEED_LOGIN: 小红书主站未登录，不要发起接管，直接 done 提示用户扫码。"
        final_url = _heal_url(st, res.get("url") or u)
        _remember_url(st, final_url)
        return json.dumps({
            "url": final_url,
            "title": res.get("note_title") or res.get("title", ""),
            "author": res.get("author_name") or res.get("author", ""),
            "author_id": res.get("author", ""),
            "description": (res.get("description") or "")[:1200],
            "comments": (res.get("comments") or [])[:8],
            "visible_comments": (res.get("visible_comments") or [])[:8],
        }, ensure_ascii=False)

    @tool("xhs_like", "Like the currently opened xiaohongshu note via 9222 Chrome CDP (verifies heart SVG icon toggled to #liked) "
          "and counts toward today's like cap. Always call xhs_open(post_url) first to read the note before liking.",
          {"post_url": {"type": "string"}, "post_title": {"type": "string"}}, ["post_url"])
    async def xhs_like(a: dict) -> str:
        why = can_act(store, "like")
        if why:
            return f"REFUSED: {why}。不要点赞。"
        slim = (st.get("session_limits") or {}).get("like")
        sdone = int((st.get("session_done") or {}).get("like", 0))
        if slim is not None and sdone >= int(slim):
            return f"REFUSED: 本轮养号点赞小目标已完成（{sdone}/{slim}，分批模拟真人更安全），请勿继续点赞，直接进入送审或 done 收尾。"
        if slim is not None and budget_remaining(store, "like") <= 0:
            return "REFUSED: 今日随机浮动点赞目标已达成（刻意不打满上限，规避 AI 特征），请直接收尾。"
        bad = await page_ok()
        if bad:
            return bad
        url = _heal_url(st, str(a.get("post_url") or ""))
        if store._x("SELECT id FROM xhs_actions WHERE kind='like' AND target_url=? LIMIT 1", (url[:500],)):
            return "REFUSED: 这篇笔记已经点过赞了。"
        click_res = await probe(computer, "click_like", timeout=15)
        if click_res.get("ok") is False or (click_res.get("ok") is True and not click_res.get("liked")):
            return (f"FAILED: 点赞未生效（{click_res.get('reason') or click_res.get('error') or '请先用 xhs_open 打开笔记详情页'}），"
                    "本次未计入额度。")
        if click_res.get("ok") is True and click_res.get("already_liked"):
            return f"OK: 这篇笔记本来就已点过赞（未重复消耗额度），继续浏览下一篇即可。"
        record(store, "like", target_url=url, task_id=task.id)
        st["like_tokens"].append(time.time())
        if slim is not None:
            st.setdefault("session_done", {})["like"] = sdone + 1
            left_s = max(0, int(slim) - (sdone + 1))
            if click_res.get("ok") is True:
                return f"OK: 已通过 CDP 真实点亮红心并核验成功（本轮已完成 {sdone + 1}/{slim}，本轮还剩 {left_s} 个）。"
            return f"OK: 可以点赞这一篇（本轮已完成 {sdone + 1}/{slim}）。"
        if click_res.get("ok") is True:
            return f"OK: 已通过 CDP 真实点亮红心并核验成功（今日剩余 {remaining(store, 'like')} 个），继续阅读下一篇即可。"
        return f"OK: 可以点赞这一篇（今日剩余 {remaining(store, 'like')} 个）。点一次爱心，然后继续正常浏览。"

    @tool("xhs_send_approved", "Deterministically send ONE approved comment/reply draft via 9222 Chrome CDP "
          "(opens target_url, types exact approved text, clicks 发送, verifies comment appeared, and records it as sent). "
          "Use this instead of manual clicking for approved comments/replies.",
          {"id": {"type": "string"}}, ["id"])
    async def xhs_send_approved(a: dict) -> str:
        did = str(a.get("id") or "").strip()
        if not did:
            return "REFUSED: 缺少草稿 id"
        r = await send_approved_draft(store, sessions, notifier, did, task_id=task.id)
        if r.get("state") in WARN_KINDS:
            st["stopped"] = True
            return f"STOP: 发送时触发 {r['state']}，已暂停 24 小时，立即 done。"
        if r.get("ok"):
            return f"OK: 草稿 {did} 已成功发出（{r.get('note', '')}），无需再调用 xhs_sent。"
        return f"FAILED: 草稿 {did} 未能发出（{r.get('error', '')}），已记录状态，继续处理下一条即可。"

    @tool("xhs_draft", "Save a draft for the user to approve. kind=comment (on someone else's post), reply (to a comment on "
          "the user's own post) or post (a new note). Write it fresh from THIS post's actual content and the persona/tone, "
          "like a real person: specific, short, no links, no ads, no emoji spam, never a template or a repeat. "
          "target_excerpt = 1-2 sentences you read in the post (or the comment you reply to). Nothing is sent by this tool.",
          {"kind": {"type": "string", "enum": ["comment", "reply", "post"]}, "text": {"type": "string"},
           "target_url": {"type": "string"}, "target_title": {"type": "string"}, "target_excerpt": {"type": "string"},
           "target_author": {"type": "string"}, "parent_id": {"type":"string","description":"原评论 ID，须与当前自有笔记下的评论一致"}, "title": {"type": "string", "description": "post title, ≤20 chars"},
           "media": {"type": "array", "items": {"type": "string"}, "description": "post images/video paths on this computer"}},
          ["kind", "text"])
    async def xhs_draft(a: dict) -> str:
        k_draft = str(a.get("kind") or "")
        if k_draft == "post" and ledger.managed(store, task.machine_id):
            return "REFUSED: 笔记发布已合并到运营工作台，请从运营中心创建并发布；本会话仅用于点赞、评论和回复互动"
        if k_draft in ("comment", "reply"):
            slim = (st.get("session_limits") or {}).get(k_draft)
            sdone = int((st.get("session_done") or {}).get(k_draft, 0))
            if slim is not None and sdone >= int(slim):
                return f"REFUSED: 本轮「{KIND_CN[k_draft]}」小目标已完成（{sdone}/{slim}，分批模拟真人更安全），请直接调用 xhs_review 送审收尾。"
            if slim is not None and budget_remaining(store, k_draft, include_reserved=True) <= 0:
                return f"REFUSED: 今日「{KIND_CN[k_draft]}」随机浮动目标已达成（刻意不打满上限），请直接送审收尾。"
        parent = str(a.get("parent_id") or "")[:100]
        snap = await probe(computer, "state_main") if k_draft == "reply" else {}
        owner = str(snap.get("owner") or "")
        question = next((r["content"] for r in snap.get("visible_comments", []) if r["comment_id"] == parent), "")
        verified = (classify(snap) == "ok" and question and not REVIEW.search(question)
                    and ledger.parent(snap, a.get("target_url") or "", parent, owner))
        healed_url = _heal_url(st, str(a.get("target_url") or ""))
        r = create_draft(store, k_draft, str(a.get("text") or ""), healed_url,
                         a.get("target_title") or "", a.get("target_excerpt") or "", a.get("target_author") or "",
                         a.get("title") or "", [str(m) for m in (a.get("media") or [])], task_id=task.id,
                         parent_id=parent, owner_id=owner, verified_parent=verified, machine=task.machine_id)
        if r.get("error"):
            return f"REFUSED: {r['error']}"
        if k_draft in ("comment", "reply") and (st.get("session_limits") or {}).get(k_draft) is not None:
            st.setdefault("session_done", {})[k_draft] = int((st.get("session_done") or {}).get(k_draft, 0)) + 1
        d = r["draft"]
        if d["status"] == "approved":
            return f"SAVED {d['id']} (auto-approved reply: call xhs_begin with this id to send it)"
        pend_n = len(drafts(store, "pending", 100))
        await notify_pending_comments(store, notifier, pend_n, d.get("target_title") or "", d.get("text") or "", task_id=task.id)
        return f"SAVED {d['id']} (pending; call xhs_review when you have drafted this session's batch)"

    @tool("xhs_review", "Send this session's pending drafts to the user for approval (L3 card + push; the user can edit, "
          "approve or skip each one, or approve all). Waits up to 30 min. Returns which drafts were approved (with the final "
          "text, maybe edited) and which were skipped. Drafts not decided in time stay in the user's queue.",
          {"ids": {"type": "array", "items": {"type": "string"}}}, [], max_result=4000)
    async def xhs_review(a: dict) -> str:
        ids = [str(i) for i in (a.get("ids") or [])]
        mine = [d for d in drafts(store, "pending", 200) if d["task_id"] == task.id and (not ids or d["id"] in ids)]
        if not mine:
            return "没有待审核的草稿。"
        await notify_pending_comments(
            store, notifier, len(mine),
            mine[0].get("target_title") or "", mine[0].get("text") or "",
            task_id=task.id, force=True,
        )
        payload = {"kind": "xhs_review", "confirm_timeout_s": REVIEW_TIMEOUT_S, "count": len(mine),
                   "drafts": [{"id": d["id"], "kind": d["kind"], "kind_cn": KIND_CN[d["kind"]], "target_title": d["target_title"],
                               "target_url": d["target_url"], "target_excerpt": d["target_excerpt"], "title": d["title"],
                               "text": d["text"]} for d in mine]}
        reason = f"小红书：{len(mine)} 条草稿等你审核（可逐条编辑/跳过，允许 = 全部按原文通过）"
        ev = _waiters.setdefault(task.id, asyncio.Event())
        ids_set = {d["id"] for d in mine}

        def undecided() -> list:
            return [d for d in drafts(store, "pending", 200) if d["id"] in ids_set]

        card = asyncio.ensure_future(confirm("xhs_review", payload, _decision(reason)))
        try:
            while True:
                ev.clear()
                waiter = asyncio.ensure_future(ev.wait())
                done, _ = await asyncio.wait({card, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if card in done:
                    waiter.cancel()
                    ok = bool(card.result())
                    left = undecided()
                    if ok:
                        for d in left:
                            decide(store, d["id"], "approve")
                    elif left and _card_answered(sessions, task.id):
                        for d in left:
                            decide(store, d["id"], "skip")
                    break
                if not undecided():       # every draft was decided in the queue page
                    card.cancel()
                    break
        finally:
            _waiters.pop(task.id, None)
        rows = [store.get("xhs_drafts", i) for i in ids_set]
        ok_rows = [r for r in rows if r and r["status"] == "approved"]
        sent_rows = [r for r in rows if r and r["status"] in ("sent", "sending")]
        skip_rows = [r for r in rows if r and r["status"] == "skipped"]
        wait_rows = [r for r in rows if r and r["status"] == "pending"]
        next_hint = (
            "对每条 approved 的评论/回复直接调用 xhs_send_approved(id) 一键发出并核验；already_sent 的已由系统自动发出无需重发；skipped 的不要发。"
            if ok_rows else
            ("所有已批准草稿均已由系统自动发出，无需重复发送，直接调用 done 收尾即可。" if sent_rows else "没有待发草稿，可直接调用 done 收尾。")
        )
        return json.dumps({"approved": [{"id": r["id"], "kind": r["kind"], "target_url": r["target_url"],
                                         "edited": r["text"] != r["original_text"]} for r in ok_rows],
                           "already_sent": [r["id"] for r in sent_rows],
                           "skipped": [r["id"] for r in skip_rows], "still_pending": [r["id"] for r in wait_rows],
                           "next": next_hint},
                          ensure_ascii=False)

    @tool("xhs_begin", "Arm ONE approved draft for sending. Returns the exact text (and title/media for a post) to type. "
          "Only while a draft is armed can you type into the comment box / editor and click 发送/发布, and only that text. "
          "After sending call xhs_sent (or xhs_failed).", {"id": {"type": "string"}}, ["id"])
    async def xhs_begin(a: dict) -> str:
        d = store.get("xhs_drafts", str(a.get("id") or ""))
        if not d:
            return "REFUSED: 没有这条草稿。"
        if d["status"] != "approved":
            return f"REFUSED: 这条草稿是 {d['status']}，只有用户批准的才能发。"
        why = can_act(store, d["kind"])
        if why:
            return f"REFUSED: {why}"
        bad = await page_ok()
        if bad:
            return bad
        if d["kind"] == "post" and not d.get("social_id") and ledger.managed(store, task.machine_id):
            return "REFUSED: 笔记发布已由运营中心管理，请在运营工作台发布"
        if not ledger.active(store, d, task.prompt):
            return "REFUSED: 运营中心任务已失效或账号已暂停"
        if st.get("armed") or (d["machine"] and d["machine"] != task.machine_id):
            return "REFUSED: 已有执行中的草稿或不是指定电脑"
        if d["kind"] == "reply" and not (d["parent_id"] and d["owner_id"]):
            return "REFUSED: 缺少原评论或账号标识，请人工处理"
        if d["owner_id"]:
            snap = await probe(computer, "state_main" if d["kind"] != "post" else "state")
            if snap.get("owner") != d["owner_id"] or (d["kind"] == "reply" and not ledger.parent(
                    snap, d["target_url"], d["parent_id"], d["owner_id"])):
                return "REFUSED: 请先打开正确账号和原评论，核对后再提交"
        if not ledger.claim(store, d, task.id):
            return "REFUSED: 草稿已被领取、已更改或超过额度"
        st.update(armed=draft_view(d), typed=False, submitted=False, prompt=task.prompt)
        out = {"id": d["id"], "kind": d["kind"], "text": d["text"]}
        if d["kind"] == "post":
            out.update(title=d["title"], media=draft_view(d)["media"],
                       how="打开 https://creator.xiaohongshu.com/publish/publish ，上传图文（或视频），用文件对话框选上面的 media 文件"
                           "（ctrl+L 输入路径），填标题和正文，检查预览后点发布。")
        else:
            out.update(target_url=d["target_url"], parent_id=d["parent_id"], target_excerpt=d["target_excerpt"],
                       how=("打开 target_url，先滚动读一会儿，点评论框" + ("里那条评论的「回复」" if d["kind"] == "reply" else "") +
                            "，用 type 输入上面的 text（原样，一字不改），停顿几秒再点发送。"))
        return json.dumps(out, ensure_ascii=False)

    @tool("xhs_sent", "Report that the armed draft was sent (counts toward today's cap). Give the post/comment URL if shown.",
          {"id": {"type": "string"}, "url": {"type": "string"}}, ["id"])
    async def xhs_sent(a: dict) -> str:
        arm = st.get("armed")
        did = str(a.get("id") or "")
        if not arm or arm["id"] != did:
            return "REFUSED: 这条草稿没有用 xhs_begin 打开。"
        st["armed"] = None
        state, snap = await check_page(store, notifier, computer, sessions, task.id,
                                       sub="state_main" if arm["kind"] != "post" else "state")
        verified = state == "ok" and st.get("typed") and st.get("submitted") and ledger.verified(arm, snap)
        status = "sent" if verified else "uncertain"
        if not ledger.settle(store, did, task.id, status, snap.get("url", "") if verified else "", "" if verified else "未核实，禁止自动重发"):
            return "REFUSED: 该任务已结束"
        return "OK: 已回读并核实" if verified else "待核实：请人工核对，不得重发。"

    @tool("xhs_failed", "The armed draft could not be sent (post deleted, comments closed, …). It is not counted.",
          {"id": {"type": "string"}, "reason": {"type": "string"}}, ["id"])
    async def xhs_failed(a: dict) -> str:
        did = str(a.get("id") or "")
        if not st.get("armed") or st["armed"]["id"] != did:
            return "REFUSED: 未领取这条草稿"
        st["armed"] = None
        ledger.settle(store, did, task.id, "uncertain" if st.get("submitted") else "failed", note=str(a.get("reason") or ""))
        return "OK"

    @tool("xhs_warning", "Call IMMEDIATELY when the page shows a captcha/slider, a verification, a 'too frequent' message or any "
          "account warning/restriction. Stops all 小红书 activity for 24 h and notifies the user. Never try to solve it.",
          {"kind": {"type": "string", "enum": ["captcha", "verify", "rate_limit", "account_warning", "other"]},
           "detail": {"type": "string"}}, ["kind"])
    async def xhs_warning(a: dict) -> str:
        k = str(a.get("kind") or "other")
        detail = str(a.get("detail") or "")
        # Never pause 24h for a single unavailable/404/App-only post!
        if re.search(r"404|暂时无法浏览|扫码查看|300031|页面不见了|仅限\s*App", detail, re.I):
            return "SKIP: 这只是单篇笔记无法在网页端浏览（404 / 仅限 App 查看），不是账号风控，无需暂停！请直接跳过这篇去浏览下一篇笔记。"
        try:
            snap = await probe(computer, "state_main", timeout=10)
            if classify(snap) == "unavailable":
                return "SKIP: 当前只是单篇笔记 404 / 无法在网页端浏览，不是账号风控，无需暂停！请直接跳过这篇去浏览下一篇笔记。"
        except Exception:
            pass
        await trigger_pause(store, notifier, k if k in WARN_CN else "other", detail,
                            sessions=sessions, task_id=task.id)
        st["stopped"] = True
        st["armed"] = None
        return "STOPPED: 已暂停 24 小时并通知用户。不要再操作页面，立即调用 done。"

    return tools


def _decision(reason: str):
    from tool_router import Decision, RiskLevel
    return Decision(RiskLevel.L3, reason)


def _card_answered(sessions, task_id: str) -> bool:
    """True when the confirm came back from the user (reject) rather than a timeout. The session clears its future
    either way, so the flag is set by answer hooks when available; default to 'answered' only if the task's status
    shows it was not a timeout. We cannot tell for sure, so a False keeps drafts pending (the safe side)."""
    return bool(_REJECTED.pop(task_id, False))


_REJECTED: dict[str, bool] = {}


def note_confirm_answer(sessions, session_id: str, approve: bool) -> None:
    """Called by the confirm route: remembers an explicit reject so xhs_review skips the batch (a timeout keeps it)."""
    live = getattr(sessions, "live", {}).get(session_id)
    if live and not approve and (live.confirm_info or {}).get("tool") == "xhs_review":
        _REJECTED[live.task.id] = True


# ----------------------------------------------------------------------------- the gate
def gate(store, state: dict, name: str, args: dict) -> Optional[str]:
    """Why this tool call is refused in a 小红书 task, or None."""
    args = args or {}
    if state.get("stopped") or pause_state(store):
        if name in READ_TOOLS or name.startswith("xhs_"):
            return None
        return "小红书运营已因页面警告暂停：不要再操作页面，调用 done。"
    armed = state.get("armed")
    allowed = ""
    if armed:
        allowed = [armed.get("title"), armed.get("text"), *(armed.get("media") or [])]
    if name == "shell":
        cmd = str(args.get("command") or "")
        if (SHELL_INPUT_RE.search(cmd) and "aiw/xhs/probe.py" not in cmd) or BOS_SHELL_RE.search(cmd):
            return "小红书任务里不能用 shell 去驱动浏览器或模拟输入；用 browser_* / type 工具，发送内容要先经用户批准（xhs_begin）。"
        return None
    if name == "type":
        text = str(args.get("text") or "")
        if _is_path(text):
            return None
        if armed and text.strip() and text.strip() in allowed:
            state["typed"] = state.get("typed") or text.strip() == armed.get("text")
            return None
        if not armed:
            return "没有已批准并用 xhs_begin 打开的草稿时不能输入文字（评论/回复/笔记必须先经用户批准）。搜索请用 browser_navigate 打开搜索结果链接。"
        return "只能原样输入 xhs_begin 返回的已批准内容，不能改写或另写。"
    if name == "browser_fill":
        text = str(args.get("text") or "")
        if _is_path(text):
            return None
        if armed and text.strip() and text.strip() in allowed:
            state["typed"] = state.get("typed") or text.strip() == armed.get("text")
            return None
        return "browser_fill 只能填入 xhs_begin 返回的已批准内容。搜索请用 browser_navigate 打开 https://www.xiaohongshu.com/search_result?keyword=…"
    if name == "keypress":
        keys = str(args.get("keys") or args.get("key") or "")
        if any(ENTER_KEYS.search(k.strip()) for k in re.split(r"[\s,]+", keys) if k.strip()) and not armed:
            return "没有已批准的草稿时不能按回车（可能直接发出评论）。"
        if re.search(r"ctrl\+v|shift\+insert", keys, re.I) and not armed:
            return "没有已批准的草稿时不能粘贴文字。"
        return None
    if name == "browser_click":
        text = str(args.get("text") or "")
        if SEND_RE.search(text) or (SEND_LOOSE.search(text) and len(text) <= 8):
            if not armed:
                return "发送/发布按钮只能在用户批准的草稿（xhs_begin）输入后点击。"
            if not state.get("typed"):
                return "先原样输入已批准的内容，再点发送/发布。"
            return None
        if LIKE_RE.search(text):
            return _like_token(state)
        return None
    if name == "click_element":
        target = str(args.get("target") or "")
        if re.search(r"发送|发布|发表|提交|send|post\b|publish", target, re.I) and not (armed and state.get("typed")):
            return "发送/发布按钮只能在用户批准的草稿（xhs_begin）输入后点击。"
        if re.search(r"点赞|爱心|赞|like|heart", target, re.I):
            return _like_token(state)
        return None
    return None


# a like button in an accessibility snapshot is often 'button "赞 128"' or an unnamed heart icon with a count
LIKE_LOOSE = re.compile(r"^\s*(赞|点赞|喜欢|like|liked|已赞)\b|^\s*(赞|点赞|喜欢)\s*\d|点赞|爱心|heart|like-wrapper", re.I)


def _media_ok(files: list, media: list) -> Optional[str]:
    """Every file to upload must be one of the approved draft's media (same path, or same file name when one side
    is written with ~ or a different home)."""
    import os.path as op
    allowed = [str(m).strip() for m in media or [] if str(m).strip()]
    for f in files or []:
        f = str(f).strip()
        hit = any(f == m or op.expanduser(f) == op.expanduser(m)
                  or (op.basename(f) == op.basename(m) and (f.endswith(m.lstrip("~")) or m.endswith(f.lstrip("~"))
                                                            or "/" not in f or "/" not in m))
                  for m in allowed)
        if not hit:
            return f"只能上传已批准草稿里的文件（{', '.join(allowed) or '没有'}），{f} 不在其中。"
    return None


async def gate_bos(executor, store, state: dict, name: str, args: dict) -> tuple[Optional[str], dict]:
    """gate() for a BrowserOS (bos_*) call: refs resolved to element text, then judged as the classic call."""
    from tool_router import browseros as bos
    a = dict(args or {})
    if state.get("stopped") or pause_state(store):
        if name in bos.READ_ONLY or (name == "bos_tabs" and a.get("action") in ("list", "active", "close")):
            return None, a
        return "小红书运营已因页面警告暂停：不要再操作页面，调用 done。", a
    armed = state.get("armed")
    if name == "bos_upload":
        if not armed:
            return "没有已批准并用 xhs_begin 打开的草稿时不能上传文件。", a
        why = _media_ok(a.get("files") or ([a["file"]] if a.get("file") else []), armed.get("media") or [])
        if why:
            return why, a
        a = await bos.annotate(executor, name, a)
        return None, a
    why, a = await bos.gate_bos(executor, name, a, lambda n, ca: _async(gate(store, state, n, ca)), bool(armed))
    if why:
        return why, a
    if name == "bos_act" and str(a.get("kind") or "") in bos.CLICK_KINDS:
        label = (a.get("_labels") or {}).get(str(a.get("ref") or ""), "")
        if LIKE_LOOSE.search(label) and not LIKE_RE.search(label):   # gate() already took a token for strict matches
            return _like_token(state), a
    return None, a


async def _async(v):
    return v


def bos_page_step(name: str, args: dict) -> bool:
    """bos calls after which the page may show a warning: navigation, opening a page, clicks, scrolling."""
    a = args or {}
    if name == "bos_navigate":
        return True
    if name == "bos_tabs":
        return a.get("action") == "new"
    if name == "bos_act":
        return str(a.get("kind") or "") in ("click", "check", "uncheck", "select", "press", "scroll", "dialog_accept",
                                            "dialog_dismiss")
    return False


def _is_path(text: str) -> bool:
    t = text.strip()
    return bool(re.match(r"^(~|/home/|/tmp/|/root/)[^\n]{0,300}$", t)) and "\n" not in t


def _like_token(state: dict) -> Optional[str]:
    now = time.time()
    toks = [t for t in state.get("like_tokens") or [] if now - t < TOKEN_TTL_S]
    if not toks:
        state["like_tokens"] = []
        return "点赞前先调用 xhs_like（计入每日上限），返回 OK 后再点这一篇的爱心。"
    toks.pop(0)
    state["like_tokens"] = toks
    return None


def guard(executor, store, state: dict, notifier=None, computer=None, sessions=None, task_id: Optional[str] = None) -> None:
    """Wrap a task's ToolExecutor.run with gate(); after page-changing steps, look for warnings on the page."""
    from tool_router import Decision, RiskLevel
    from tool_router.executor import ToolOutcome
    orig = executor.run
    counter = {"n": 0}

    async def run(name: str, args: dict, intent: str = ""):
        page_step = name in ("browser_click", "browser_navigate", "browser_open", "click", "click_element", "scroll")
        if name.startswith("bos_"):   # BrowserOS: judged as the classic click/typing it amounts to
            why, args = await gate_bos(executor, store, state, name, args)
            page_step = bos_page_step(name, args)
        else:
            why = gate(store, state, name, args)
        if why:
            return ToolOutcome(name, None, False, Decision(RiskLevel.L4, why), error=f"forbidden by policy: {why}")
        arm = state.get("armed")
        if arm and arm.get("kind") and not name.startswith("xhs_"):
            if arm.get("social_id") and not ledger.active(store, arm, state.get("prompt", "")):
                return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "运营授权失效"), error="账号已暂停或策略已更改")
            label = (args.get("_labels") or {}).get(str(args.get("ref") or ""), "") if name == "bos_act" else (
                args.get("text") or args.get("target") or "") if name in ("browser_click", "click_element") else ""
            submit = bool(re.search(r"发送|发布|提交|发表|send|publish|post\b", label, re.I) or
                          (state.get("typed") and ENTER_KEYS.search(str(args.get("keys") or args.get("key") or ""))))
            if submit:
                snap = await probe(computer)
                row = store.get("xhs_drafts", arm["id"])
                if (state.get("submitted") or not state.get("typed") or not row or row["status"] != "sending"
                        or not ledger.active(store, row, state.get("prompt", ""))
                        or row["claim"] != task_id or classify(snap) != "ok" or not ledger.target(arm, snap)):
                    return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "目标或状态不匹配"), error="请核对目标或接管")
                state["submitted"] = True
        out = await orig(name, args, intent)
        if page_step and computer is not None:
            counter["n"] += 1
            if name != "scroll" or counter["n"] % 4 == 0:
                try:
                    stt, _snap = await check_page(store, notifier, computer, sessions, task_id)
                    if stt in WARN_KINDS:
                        state["stopped"] = True
                        state["armed"] = None
                        out.success = False
                        out.error = (out.error or "") + f" | STOP: 页面出现{WARN_CN[stt]}，已暂停所有小红书操作 24 小时并通知用户。立即调用 done。"
                except Exception as e:  # noqa: BLE001
                    log.debug("xhs page check failed: %s", e)
        return out

    executor.run = run


# ----------------------------------------------------------------------------- routes
def overview(store, sessions=None) -> dict:
    ensure_tables(store)
    s = settings(store)
    now = time.time()
    # Ensure today's randomized daily budget and multi-slot random schedule are ready to display
    budget = daily_budget(store, now)
    plan = store.kv_get("xhs_plan") or {}
    if s.get("enabled") and not pause_state(store, now) and plan.get("day") != day_key(now):
        slots_new = plan_day(s, now)
        plan = {"day": day_key(now), "slots": slots_new, "total": len(slots_new), "done": 0}
        store.kv_set("xhs_plan", plan)
    ms = store.machines()
    next_slots = [x for x in sorted(plan.get("slots") or []) if x > now]
    return {"settings": s, "managed": ledger.managed(store, machine_of(store)), "machine_id": machine_of(store), "default_machine": default_machine(store),
            "nurture_note": store.kv_get("xhs_nurture_note") or "",
            "active_task": active_xhs_task(store, sessions),
            "machines": [{"id": m["id"], "name": m.get("name") or m["id"], "cloud": (m.get("provider") or "") == "instabox"} for m in ms],
            "counts": counts(store), "caps": s["caps"], "daily_budget": budget,
            "sessions_today": int(plan.get("total") or (int(plan.get("done") or 0) + len(next_slots))),
            "sessions_done": int(plan.get("done") or 0),
            "pause": pause_state(store),
            "next_runs": next_slots[:8], "in_window": in_window(s),
            "uncertain": [x for x in drafts(store, "uncertain") if not x["social_id"]],
            "pending": drafts(store, "pending", 100),
            "approved": [x for x in drafts(store, "approved", 50) if not x["social_id"]],
            "recent": [d for d in drafts(store, None, 40) if d["status"] in ("sent", "skipped", "failed")][:20]}


def mount(app, store, sessions, notifier, auth) -> None:
    from fastapi import Depends, HTTPException
    ensure_tables(store)
    dep = [Depends(auth)]
    _orig_answer = sessions.answer_confirm

    def answer_confirm(sid: str, approve: bool, *rest) -> bool:   # an explicit 拒绝 on the review card skips the batch
        try:
            note_confirm_answer(sessions, sid, approve)
        except Exception:  # noqa: BLE001
            pass
        return _orig_answer(sid, approve, *rest)   # rest: scope ("task" = 本任务内都允许)
    sessions.answer_confirm = answer_confirm

    @app.get("/api/xhs", dependencies=dep)
    async def xhs_get():
        return overview(store, sessions)

    @app.put("/api/xhs/settings", dependencies=dep)
    async def xhs_put(body: dict):
        return save_settings(store, body or {})

    @app.get("/api/xhs/drafts", dependencies=dep)
    async def xhs_drafts(status: Optional[str] = None):
        return drafts(store, status)

    @app.post("/api/xhs/drafts/batch", dependencies=dep)
    async def xhs_batch(body: dict):
        action = str((body or {}).get("action") or "approve")
        out = []
        to_send: list[str] = []
        for did in (body or {}).get("ids") or []:
            r = decide(store, str(did), action)
            out.append(r)
            d = r.get("draft")
            if action == "approve" and d and d.get("kind") in ("comment", "reply") and not d.get("social_id"):
                to_send.append(d["id"])
        if to_send and not pause_state(store):
            asyncio.create_task(_dispatch_approved_batch(store, sessions, notifier, to_send))
        return {"results": out, "dispatching": to_send}

    @app.post("/api/xhs/drafts/{did}", dependencies=dep)
    async def xhs_decide(did: str, body: dict):
        action = str((body or {}).get("action") or "edit")
        r = decide(store, did, action, body.get("text"), body.get("title"))
        if r.get("error"):
            raise HTTPException(400, r["error"])
        d = r["draft"]
        if action == "approve" and d.get("kind") in ("comment", "reply") and not d.get("social_id") and not pause_state(store):
            asyncio.create_task(_dispatch_approved_batch(store, sessions, notifier, [d["id"]]))
        return d

    @app.post("/api/xhs/post", dependencies=dep)
    async def xhs_post(body: dict):
        """The user's own note (text + media from uploads) -> an approved post draft, sent at the next session;
        or {"brief": "..."} -> a task now that drafts it for review."""
        body = body or {}
        if body.get("brief") and not body.get("text"):
            mid = machine_of(store)
            if not mid:
                raise HTTPException(400, "没有可用的电脑")
            media = [str(m) for m in body.get("media") or []]
            prompt = (f"【技能：{SKILL_ID}】按用户的要求起草一篇小红书笔记（不要发布）：{str(body['brief'])[:1500]}\n"
                      + (f"可用的图片/视频：{', '.join(media)}\n" if media else "")
                      + "先 xhs_status，写好标题（≤20 字）和正文后用 xhs_draft kind=post（media 填上面的文件）保存，"
                        "再 xhs_review 送审；批准后按 xhs_begin 的说明在 creator.xiaohongshu.com 发布并 xhs_sent。")
            return await sessions.submit(prompt, mid, source=SOURCE, max_steps=120, timeout_s=3600, title="📕 小红书起草笔记")
        r = create_draft(store, "post", str(body.get("text") or ""), title=str(body.get("title") or ""),
                         media=[str(m) for m in body.get("media") or []], source="user", approved=True)
        if r.get("error"):
            raise HTTPException(400, r["error"])
        add_soon_slot(store)
        return r["draft"]

    @app.post("/api/xhs/resolve/{did}", dependencies=dep)
    async def resolve(did: str, body: dict):
        status = body.get("status")
        if (store.get("xhs_drafts", did) or {}).get("social_id"):
            raise HTTPException(409, "请在运营中心核实结果")
        if status not in ("sent", "failed") or not ledger.settle(store, did, "", status, note="人工核实"):
            raise HTTPException(409, "仅可核实未决草稿")
        return {"ok": True}

    @app.post("/api/xhs/run", dependencies=dep)
    async def xhs_run():
        if pause_state(store):
            raise HTTPException(409, "已暂停（页面出现过警告），到期前不能运行；可以先点「解除暂停」")
        if live_xhs_task(sessions):
            raise HTTPException(409, "已经有一个小红书互动养号会话在进行")
        try:
            plan = store.kv_get("xhs_plan") or {}
            now = time.time()
            left = len([x for x in (plan.get("slots") or []) if x > now]) + 1
            return await start_session(store, sessions, slots_left=left, manual=True)
        except (RuntimeError, KeyError) as e:
            raise HTTPException(409, str(e))

    @app.post("/api/xhs/stop", dependencies=dep)
    async def xhs_stop():
        n = await stop_live(sessions)
        return {"ok": True, "stopped": n}

    @app.post("/api/xhs/pause", dependencies=dep)
    async def xhs_pause(body: dict):
        hours = float((body or {}).get("hours") or 24)
        return await trigger_pause(store, None, "other", "用户手动暂停", hours=hours, sessions=sessions)

    @app.delete("/api/xhs/pause", dependencies=dep)
    async def xhs_resume():
        resume(store)
        return {"ok": True}
