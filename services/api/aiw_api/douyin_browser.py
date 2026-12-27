"""Personal Douyin account browser automation (creator.douyin.com on local VM Chrome).

Reuses the social center's durable `social_jobs` outbox and account fences while executing
through the user's logged-in local VM Chrome (no enterprise Open Platform App / mini-program needed).

Safety invariants:
  * Never auto-solves captchas, sliders, SMS/security verification, or login walls.
  * Any captcha/verify/rate-limit/account-warning immediately pauses Douyin browser ops for 24 h and notifies the user.
  * For publish/draft/reply tasks, outbound typing/uploading/submit clicks require an armed `social_jobs` item via `douyin_begin`.
  * Once a submit click occurred, failure never auto-retries; it settles as `uncertain` until verified.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("aiw.douyin")

SOURCE = "douyin"
TZ = ZoneInfo("Asia/Shanghai")
PROBE_SRC = Path(__file__).with_name("douyin_probe.py")
REMOTE = "$HOME/.config/aiw/douyin/probe.py"
CREATOR_HOME = "https://creator.douyin.com/creator-micro/home"
CREATOR_UPLOAD_VIDEO = "https://creator.douyin.com/creator-micro/content/upload"
CREATOR_UPLOAD_IMAGE = "https://creator.douyin.com/creator-micro/content/post/image"
CREATOR_MANAGE = "https://creator.douyin.com/creator-micro/content/manage"
CREATOR_COMMENTS = "https://creator.douyin.com/creator-micro/interactive/comment"

WARN_KINDS = ("captcha", "verify", "rate_limit", "account_warning")
WARN_CN = {
    "captcha": "滑块/图形验证",
    "verify": "账号安全验证",
    "rate_limit": "操作过于频繁提示",
    "account_warning": "账号异常/受限提示",
    "other": "平台风控提示",
}

CAPTCHA_URL = re.compile(r"captcha|verify|secsdk|rmc\.bytedance", re.I)
CAPTCHA_TXT = re.compile(r"滑块验证|滑动拼图|安全验证|人机验证|拖动滑块|图形验证码|完成验证|请完成下列验证")
RATE_TXT = re.compile(r"操作(?:过于)?频繁|发布太频繁|评论太频繁|请稍后再试|触发风控|休息一下")
ACCOUNT_TXT = re.compile(r"账号异常|违反社区自律公约|已被禁言|封禁|涉嫌违规|限制发布|限制评论|功能已被限制")
VERIFY_TXT = re.compile(r"身份验证|短信验证|实名认证|二次验证|手机验证码|账号保护")
LOGIN_URL = re.compile(r"creator\.douyin\.com/?$|/login|passport\.douyin\.com|sso\.douyin", re.I)
LOGIN_TXT = re.compile(r"扫码登录|抖音扫码|验证码登录|密码登录|登录创作者服务平台|立即登录")
BODY_STRONG = re.compile(r"操作过于频繁，请稍后再试|请完成安全验证|拖动下方滑块完成拼图")

SUBMIT_CLICK = re.compile(r"发布|立即发布|存草稿|保存草稿|发送|回复|确认发布|publish|send", re.I)
ENTER_KEYS = re.compile(r"^(?:return|enter|kp_enter)$", re.I)
BLOCKED_SHELL = re.compile(r"xdotool|ydotool|playwright|selenium|puppeteer|9222/json", re.I)
READ_TOOLS = {"done", "request_takeover", "wait", "screenshot", "browser_snapshot", "screen_read", "browser_read"}

_TASK_STATE: dict[str, dict[str, Any]] = {}


def local(ts: Optional[float] = None) -> datetime:
    return datetime.fromtimestamp(ts or time.time(), TZ)


def day_key(ts: Optional[float] = None) -> str:
    return local(ts).strftime("%Y-%m-%d")


def task_state(task_id: str) -> dict[str, Any]:
    return _TASK_STATE.setdefault(task_id, {"armed": None, "typed": False, "submitted": False, "stopped": False})


def clear_task_state(task_id: str) -> None:
    _TASK_STATE.pop(task_id, None)


def is_douyin_task(task) -> bool:
    if (getattr(task, "source", None) or "") == SOURCE:
        return True
    p = getattr(task, "prompt", None) or ""
    if "【技能：douyin】" in p or "【技能:douyin】" in p:
        return True
    try:
        from agent_runtime import skills as _sk
        names = [n.lower() for n in _sk.picked(p) + _sk.auto(p)]
        return SOURCE in names or "抖音个人号运营" in names
    except Exception:  # noqa: BLE001
        return False


def pause_state(store, now: Optional[float] = None) -> Optional[dict]:
    p = store.kv_get("douyin_pause")
    if not isinstance(p, dict):
        return None
    if float(p.get("until") or 0) <= (now or time.time()):
        store.kv_set("douyin_pause", None)
        return None
    return p


def resume(store) -> None:
    store.kv_set("douyin_pause", None)


async def stop_live(sessions, except_task: Optional[str] = None) -> int:
    n = 0
    for s in list(getattr(sessions, "live", {}).values()):
        t = s.task
        if t.id == except_task:
            continue
        if (getattr(t, "source", None) or "") == SOURCE and s.runner and not s.runner.done():
            s.control.stop()
            n += 1
    return n


async def trigger_pause(store, notifier, kind: str, detail: str = "", url: str = "", hours: float = 24,
                        sessions=None, task_id: Optional[str] = None, now: Optional[float] = None) -> dict:
    now = now or time.time()
    until = now + hours * 3600
    p = {
        "until": until,
        "kind": kind,
        "reason": WARN_CN.get(kind, kind),
        "detail": (detail or "")[:300],
        "url": url,
        "at": now,
        "task_id": task_id,
    }
    store.kv_set("douyin_pause", p)
    if notifier:
        try:
            await notifier.notify(
                "social",
                f"抖音运营已暂停 {hours:g} 小时：{p['reason']}",
                (f"页面出现了{p['reason']}，已停止所有本地 VM 抖音自动操作，{local(until).strftime('%m-%d %H:%M')} 前不会再动。"
                 f"不会自动处理验证码。请在本地 VM 接管桌面处理后手动恢复。{(' 详情：' + detail[:200]) if detail else ''}"),
                task_id=task_id,
                link=url or None,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("douyin notify failed: %s", e)
    if sessions is not None:
        await stop_live(sessions, except_task=task_id)
    return p


async def notify_login(store, notifier, task_id: Optional[str] = None) -> None:
    key = f"douyin_login_notified:{day_key()}"
    if store.kv_get(key) or not notifier:
        return
    store.kv_set(key, time.time())
    try:
        await notifier.notify(
            "social",
            "抖音创作者中心需要扫码登录",
            "请在本地 VM 的 Chrome 打开 https://creator.douyin.com 并用手机抖音扫码登录，完成后自动恢复运营。",
            task_id=task_id,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("douyin login notify failed: %s", e)


def classify(snap: dict) -> str:
    """douyin_probe snapshot -> ok | login | captcha | verify | rate_limit | account_warning | no_browser | no_tab."""
    if not snap or snap.get("error"):
        return "no_browser"
    if not snap.get("url"):
        return "no_tab"
    url, title = snap.get("url") or "", snap.get("title") or ""
    alerts = " ".join(snap.get("alerts") or [])
    head = f"{title} {alerts}"
    body = snap.get("text") or ""
    if CAPTCHA_URL.search(url) or CAPTCHA_TXT.search(head) or snap.get("captcha_frame"):
        return "captcha"
    if RATE_TXT.search(head):
        return "rate_limit"
    if ACCOUNT_TXT.search(head):
        return "account_warning"
    if VERIFY_TXT.search(head):
        return "verify"
    m = BODY_STRONG.search(body)
    if m:
        return "rate_limit" if "频繁" in m.group(0) else "captcha"
    if LOGIN_URL.search(url) or LOGIN_TXT.search(head) or snap.get("qr_login"):
        return "login"
    return "ok"


def owner_matches(expected: str, snap: dict) -> bool:
    """Verify the logged-in Douyin account matches configured identity (抖音号 or nickname).
    If the current subpage (e.g. upload view) doesn't display the sidebar ID, allow when no mismatch is observed."""
    exp = (expected or "").strip().casefold()
    if not exp:
        return True
    obs_id = (snap.get("owner") or "").strip().casefold()
    obs_name = (snap.get("owner_name") or "").strip().casefold()
    if not obs_id and not obs_name:
        return True
    return exp in (obs_id, obs_name)


def probe_command(sub: str = "state", extra: str = "") -> str:
    src = PROBE_SRC.read_bytes()
    b64 = base64.b64encode(src).decode()
    digest = hashlib.sha1(src).hexdigest()
    arg = f" {shlex.quote(extra)}" if extra else ""
    return (
        f'mkdir -p "$HOME/.config/aiw/douyin" && f="{REMOTE}" && '
        f'if [ "$(sha1sum "$f" 2>/dev/null | cut -d" " -f1)" != "{digest}" ]; then '
        f"echo '{b64}' | base64 -d > \"$f.tmp\" && mv \"$f.tmp\" \"$f\"; fi && "
        f'python3 "$f" {shlex.quote(sub)}{arg}'
    )


async def probe(computer, sub: str = "state", extra: str = "", timeout: float = 20) -> dict:
    try:
        from . import browseros as _bos
        cmd = _bos.probe_env(computer) + probe_command(sub, extra)
        r = await computer.execute("shell.exec", {"command": cmd, "timeout": timeout}, timeout=timeout + 10)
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


async def open_creator(computer, url: str = CREATOR_HOME) -> dict:
    return await probe(computer, "open", url, timeout=20)


async def check_page(store, notifier, computer, sessions=None, task_id: Optional[str] = None) -> tuple[str, dict]:
    snap = await probe(computer)
    st = classify(snap)
    if st in WARN_KINDS:
        await trigger_pause(
            store, notifier, st,
            " ".join(snap.get("alerts") or [])[:200] or snap.get("title", ""),
            snap.get("url", ""),
            sessions=sessions, task_id=task_id,
        )
    elif st == "login":
        await notify_login(store, notifier, task_id)
    return st, snap


def _match_work(job: dict, works: list[dict]) -> Optional[dict]:
    title = "".join((job.get("title") or "").split())
    item_id = str((job.get("receipt") or {}).get("item_id") or "")
    for w in works or []:
        if item_id and str(w.get("item_id") or "") == item_id:
            return w
        wt = "".join((w.get("title") or "").split())
        if title and wt and (title in wt or wt in title):
            return w
    return None


def _media_paths(assets: list[str]) -> list[str]:
    return ["~/workspace/uploads/social-" + k for k in (assets or [])]


def _text_matches(armed: dict, typed_text: str) -> bool:
    s = "".join((typed_text or "").split())
    if not s:
        return True
    allowed_parts = [
        "".join((armed.get("title") or "").split()),
        "".join((armed.get("text") or "").split()),
        "".join(((armed.get("title") or "") + (armed.get("text") or "")).split()),
    ]
    return any(p and (s in p or p in s) for p in allowed_parts)


def _schema(name: str, desc: str, props: dict, req: list) -> dict:
    return {"name": name, "description": desc, "parameters": {"type": "object", "properties": props, "required": req}}


def task_tools(store, notifier, task, computer, confirm, sessions, social=None) -> dict:
    """Install Douyin personal-account browser tools for a local VM task."""
    st = task_state(task.id)
    tools: dict = {}

    def _tool(name: str, desc: str, props: dict, req: list[str], max_result: int = 1600):
        def deco(fn):
            fn.needs_confirm = lambda a: False
            fn.max_result = max_result
            tools[name] = (_schema(name, desc, props, req), fn)
            return fn
        return deco

    def _social():
        return social

    @_tool(
        "douyin_status",
        "Check local VM Chrome login/page status on creator.douyin.com and any active pause. Always call first.",
        {}, [],
    )
    async def douyin_status(_a: dict) -> str:
        paused = pause_state(store)
        if paused:
            st["stopped"] = True
            return json.dumps({
                "paused": True,
                "reason": paused["reason"],
                "until": local(paused["until"]).strftime("%Y-%m-%d %H:%M"),
                "next": "抖音运营已暂停，不要操作页面，直接调用 done。",
            }, ensure_ascii=False)
        state, snap = await check_page(store, notifier, computer, sessions, task.id)
        if state in WARN_KINDS:
            st["stopped"] = True
            return json.dumps({
                "page": state, "alerts": snap.get("alerts") or [],
                "next": "触发平台风控/验证提示，已自动暂停 24 小时。不要处理验证码，直接调用 done。",
            }, ensure_ascii=False)
        out = {
            "page": state,
            "url": snap.get("url") or "",
            "owner": snap.get("owner") or "",
            "owner_name": snap.get("owner_name") or "",
            "works_count": len(snap.get("works") or []),
            "comments_count": len(snap.get("visible_comments") or []),
        }
        if state == "login":
            out["next"] = "当前未登录，请调用 request_takeover 请用户在本地 VM Chrome 扫码登录 https://creator.douyin.com，登录完成后再继续。"
        elif state == "no_tab":
            out["next"] = "Chrome 已运行但还没打开抖音创作者中心，请用 browser_navigate 打开 https://creator.douyin.com/creator-micro/home 再检查。"
        elif state == "no_browser":
            out["next"] = "本地 VM Chrome 尚未就绪或未开启调试端口，请先打开 Chrome 访问 https://creator.douyin.com。"
        else:
            out["next"] = "页面正常，按任务指示调用 douyin_begin / 同步评论或数据。"
        return json.dumps(out, ensure_ascii=False)

    @_tool(
        "douyin_begin",
        "Arm ONE approved social_jobs item for execution on creator.douyin.com. Returns exact title, text, media file paths, and steps.",
        {"job_id": {"type": "string"}}, ["job_id"],
    )
    async def douyin_begin(a: dict) -> str:
        if pause_state(store) or st.get("stopped"):
            return "REFUSED: 抖音运营当前处于暂停状态。"
        svc = _social()
        if svc is None:
            return "REFUSED: 运营中心服务不可用。"
        jid = str(a.get("job_id") or "").strip()
        try:
            j = svc.job(jid)
            acc = svc.account(j["account"])
        except Exception as e:
            return f"REFUSED: {e}"
        if acc["platform"] != "douyin" or not acc.get("machine"):
            return "REFUSED: 该账号不是抖音个人号浏览器模式。"
        if acc["machine"] != task.machine_id:
            return "REFUSED: 当前电脑不是该账号绑定的本地 VM。"
        if j["status"] not in ("working", "reviewing"):
            return f"REFUSED: 任务状态为 {j['status']}，不可执行。"
        from .social.queue import allowed
        if acc["version"] != j["fence"] or not allowed(acc, j["kind"], j["automatic"]):
            return "REFUSED: 账号已暂停或策略已变更，禁止提交。"
        if st.get("armed") and st["armed"]["id"] != jid:
            return "REFUSED: 已有正在执行的任务，一次只能执行一条。"
        state, snap = await check_page(store, notifier, computer, sessions, task.id)
        if state in WARN_KINDS:
            st["stopped"] = True
            return f"REFUSED: 页面出现 {WARN_CN.get(state, state)}，已暂停 24 小时，请立即 done。"
        if state == "login":
            return "REFUSED: 未登录抖音创作者中心，请调用 request_takeover 让用户扫码登录。"
        if state == "ok" and not owner_matches(acc["identity"], snap):
            return f"REFUSED: 当前登录抖音号（{snap.get('owner') or snap.get('owner_name')}）与账号配置（{acc['identity']}）不一致，禁止串号操作。"

        paths = _media_paths(j["assets"])
        is_video = any(p.endswith(".mp4") for p in paths)
        st.update(armed={**j, "media_paths": paths, "account_identity": acc["identity"]}, typed=False, submitted=False)
        out: dict[str, Any] = {
            "id": j["id"],
            "kind": j["kind"],
            "title": j["title"],
            "text": j["text"],
            "media": paths,
        }
        if j["kind"] in ("post", "draft"):
            target_url = CREATOR_UPLOAD_VIDEO if is_video else CREATOR_UPLOAD_IMAGE
            action_word = "存草稿" if j["kind"] == "draft" else "发布"
            out["upload_url"] = target_url
            out["how"] = (
                f"1. 打开 {target_url}；"
                f"2. 上传 media 中的文件（{'1 个 MP4 视频' if is_video else '全部图片，按顺序'}）；"
                f"3. 等待上传处理完成，原样填入 title 和 text（简介/描述），不要擅自改写；"
                f"4. 停顿几秒核对预览，只点击一次「{action_word}」；"
                f"5. 完成后打开 {CREATOR_MANAGE} 核实作品已出现，再调用 douyin_done。"
            )
        else:
            origin = j.get("origin") or {}
            out["target_url"] = CREATOR_COMMENTS
            out["post"] = origin.get("post") or ""
            out["parent_comment"] = origin.get("comment") or ""
            out["how"] = (
                f"1. 打开 {CREATOR_COMMENTS}（或对应作品页）；"
                f"2. 找到目标评论并点「回复」，原样输入 text，一字不改；"
                f"3. 停顿 2-5 秒后只点击一次「发送/回复」；"
                f"4. 看到回复出现后调用 douyin_done。"
            )
        return json.dumps(out, ensure_ascii=False)

    @_tool(
        "douyin_done",
        "Report completion of the armed Douyin job after verifying in creator.douyin.com.",
        {
            "job_id": {"type": "string"},
            "url": {"type": "string"},
            "item_id": {"type": "string"},
            "stored": {"type": "boolean"},
            "evidence": {"type": "string"},
        },
        ["job_id"],
    )
    async def douyin_done(a: dict) -> str:
        arm = st.get("armed")
        jid = str(a.get("job_id") or "").strip()
        if not arm or arm["id"] != jid:
            return "REFUSED: 请先调用 douyin_begin 打开该任务。"
        svc = _social()
        st["armed"] = None
        state, snap = await check_page(store, notifier, computer, sessions, task.id)
        if state in WARN_KINDS:
            st["stopped"] = True
            if svc:
                svc.finish(jid, "reviewing", "uncertain", note=f"提交过程触发{WARN_CN.get(state, state)}，请人工核实")
            return "STOPPED: 触发风控提示，任务已标为结果未知，请立即 done。"

        matched = _match_work(arm, snap.get("works") or [])
        item_id = str(a.get("item_id") or (matched or {}).get("item_id") or "").strip()
        url = str(a.get("url") or (matched or {}).get("url") or snap.get("url") or "").strip()
        stored = bool(a.get("stored") or arm["kind"] == "draft" or (matched or {}).get("status") == "draft")
        evidence = str(a.get("evidence") or "").strip()

        verified = state == "ok" and (
            (st.get("typed") and st.get("submitted"))
            or matched is not None
        )
        if not svc:
            return "OK"

        final_status = ("stored" if stored else "published") if verified else "uncertain"
        receipt: dict[str, Any] = {
            "mode": "browser",
            "url": url,
            "evidence": evidence or ("已在创作者中心核实" if verified else "未确认提交回执，请人工核对，禁止重发"),
        }
        if item_id:
            receipt["item_id"] = item_id
            receipt["post"] = item_id
        if matched:
            for k in ("views", "likes", "comments", "favorites"):
                if isinstance(matched.get(k), int) and matched[k] >= 0:
                    store._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?", ("$." + k, matched[k], jid))

        ok = svc.finish(jid, "reviewing", final_status, receipt, note="" if verified else "未核实，禁止自动重发")
        if not ok:
            svc.finish(jid, "working", final_status, receipt, note="" if verified else "未核实，禁止自动重发")
        if verified and final_status == "published" and arm["kind"] == "post":
            try:
                acc = svc.account(arm["account"])
                if acc.get("read_comments"):
                    svc.watch(acc["id"], item_id or "all", 0)
            except Exception:
                pass
        return "OK: 已核实并登记完成" if verified else "待核实：已标记为结果未知，禁止自动重发。"

    @_tool(
        "douyin_failed",
        "Report that the armed Douyin job failed and could not be submitted.",
        {"job_id": {"type": "string"}, "reason": {"type": "string"}},
        ["job_id"],
    )
    async def douyin_failed(a: dict) -> str:
        arm = st.get("armed")
        jid = str(a.get("job_id") or "").strip()
        if not arm or arm["id"] != jid:
            return "REFUSED: 未领取该任务。"
        st["armed"] = None
        svc = _social()
        if svc:
            final_status = "uncertain" if st.get("submitted") else "failed"
            note = str(a.get("reason") or ("提交后状态不明，禁止重发" if st.get("submitted") else "执行失败"))[:200]
            if not svc.finish(jid, "reviewing", final_status, note=note):
                svc.finish(jid, "working", final_status, note=note)
        return "OK"

    @_tool(
        "douyin_warning",
        "Call IMMEDIATELY when any captcha, slider, SMS verification, rate limit, or account warning appears. Never solve it.",
        {"kind": {"type": "string", "enum": ["captcha", "verify", "rate_limit", "account_warning", "other"]},
         "detail": {"type": "string"}},
        ["kind"],
    )
    async def douyin_warning(a: dict) -> str:
        k = str(a.get("kind") or "other")
        await trigger_pause(store, notifier, k if k in WARN_CN else "other", str(a.get("detail") or ""),
                            sessions=sessions, task_id=task.id)
        st["stopped"] = True
        st["armed"] = None
        return "STOPPED: 已暂停抖音自动运营 24 小时并通知用户。不要再碰页面，立即调用 done。"

    @_tool(
        "douyin_sync_comments",
        "Ingest visible comments read from creator.douyin.com/creator-micro/interactive/comment into the social inbox.",
        {
            "account_id": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "comment_id": {"type": "string"},
                        "post": {"type": "string"},
                        "author": {"type": "string"},
                        "content": {"type": "string"},
                        "answered": {"type": "boolean"},
                    },
                    "required": ["comment_id", "content"],
                },
            },
        },
        ["account_id", "items"],
    )
    async def douyin_sync_comments(a: dict) -> str:
        svc = _social()
        if not svc:
            return "REFUSED: 运营中心服务不可用。"
        acc = svc.account(str(a.get("account_id") or ""))
        if acc["platform"] != "douyin" or acc.get("machine") != task.machine_id:
            return "REFUSED: 账号或绑定电脑不匹配。"
        rows = a.get("items") or []
        added = 0
        by_post: dict[str, list[dict]] = {}
        for r in rows:
            p = str(r.get("post") or "all").strip() or "all"
            by_post.setdefault(p, []).append(r)
        for p, group in by_post.items():
            added += svc.ingest(acc, p, 0, group, synced=True)
        return json.dumps({"ok": True, "added": added}, ensure_ascii=False)

    @_tool(
        "douyin_report_metrics",
        "Update views/likes/comments/favorites on published Douyin works scraped from creator.douyin.com/creator-micro/content/manage.",
        {
            "account_id": {"type": "string"},
            "works": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "item_id": {"type": "string"},
                        "url": {"type": "string"},
                        "views": {"type": "integer"},
                        "likes": {"type": "integer"},
                        "comments": {"type": "integer"},
                        "favorites": {"type": "integer"},
                    },
                },
            },
        },
        ["account_id", "works"],
    )
    async def douyin_report_metrics(a: dict) -> str:
        svc = _social()
        if not svc:
            return "REFUSED: 运营中心服务不可用。"
        acc = svc.account(str(a.get("account_id") or ""))
        if acc["platform"] != "douyin" or acc.get("machine") != task.machine_id:
            return "REFUSED: 账号或绑定电脑不匹配。"
        works = a.get("works") or []
        updated = 0
        for j in svc.jobs(acc["id"]):
            if j["kind"] != "post" or j["status"] not in ("published", "reviewing"):
                continue
            m = _match_work(j, works)
            if not m:
                continue
            for k in ("views", "likes", "comments", "favorites"):
                if isinstance(m.get(k), int) and m[k] >= 0:
                    store._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?", ("$." + k, m[k], j["id"]))
            updated += 1
        return json.dumps({"ok": True, "updated": updated}, ensure_ascii=False)

    return tools


def _is_path(text: str) -> bool:
    t = (text or "").strip()
    return bool(re.match(r"^(~|/home/|/tmp/|/root/)[^\n]{0,300}$", t)) and "\n" not in t


def _media_ok(files: list, media: list) -> Optional[str]:
    import os.path as op
    allowed_paths = [str(m).strip() for m in (media or []) if str(m).strip()]
    for f in files or []:
        f = str(f).strip()
        hit = any(
            f == m or op.expanduser(f) == op.expanduser(m)
            or (op.basename(f) == op.basename(m) and ("/" not in f or "/" not in m or f.endswith(m.lstrip("~")) or m.endswith(f.lstrip("~"))))
            for m in allowed_paths
        )
        if not hit:
            return f"只能上传已核准任务里的素材文件（{', '.join(allowed_paths) or '无'}），{f} 不在其中。"
    return None


def gate(store, st: dict, name: str, args: dict) -> Optional[str]:
    """Return refusal reason for a Douyin browser tool call, or None if allowed."""
    args = args or {}
    if name.startswith("douyin_") or name in READ_TOOLS:
        return None
    if st.get("stopped") or pause_state(store):
        return "抖音运营已暂停，停止所有页面操作，请直接调用 done。"
    if name == "shell":
        cmd = str(args.get("command") or "")
        if BLOCKED_SHELL.search(cmd) and "aiw/douyin/probe.py" not in cmd:
            return "抖音任务中禁止用 shell 模拟浏览器输入；请使用 browser_* / type 工具并先调用 douyin_begin。"
        return None

    armed = st.get("armed")
    if name in ("type", "browser_fill", "browser_type"):
        txt = str(args.get("text") or args.get("value") or "")
        if _is_path(txt):
            if not armed:
                return "没有调用 douyin_begin 领取已批准任务时不能选择上传文件。"
            why = _media_ok([txt], armed.get("media_paths") or [])
            return why
        if not armed:
            return "没有调用 douyin_begin 领取已批准任务时不能向页面输入正文或回复。"
        if not _text_matches(armed, txt):
            return "只能原样输入 douyin_begin 返回的已批准标题或正文，不能擅自改写。"
        st["typed"] = True
        return None

    if name == "keypress":
        keys = str(args.get("keys") or args.get("key") or "")
        if any(ENTER_KEYS.search(k.strip()) for k in re.split(r"[\s,]+", keys) if k.strip()) and not armed:
            return "没有领取已批准任务时不能按回车提交。"
        if re.search(r"ctrl\+v|shift\+insert", keys, re.I) and not armed:
            return "没有领取已批准任务时不能粘贴文字。"
        return None

    if name in ("browser_upload", "upload_file", "bos_upload"):
        if not armed:
            return "没有调用 douyin_begin 领取已批准任务时不能上传文件。"
        files = args.get("files") or args.get("paths") or ([args["file"]] if args.get("file") else [args["path"]] if args.get("path") else [])
        return _media_ok(files, armed.get("media_paths") or [])

    if name in ("browser_click", "click_element"):
        label = str(args.get("text") or args.get("target") or args.get("label") or "").strip()
        if label and SUBMIT_CLICK.search(label) and len(label) <= 12:
            if not armed:
                return "发布/存草稿/发送按钮只能在 douyin_begin 领取任务并输入内容后点击。"
            if not st.get("typed"):
                return "请先原样填入已批准的标题/正文，再点击发布/存草稿/发送。"
            if st.get("submitted"):
                return "本次任务已经点击过一次提交按钮，严禁重复点击！请前往作品管理页核实后调用 douyin_done。"
            return None

    return None


def guard(executor, store, st: dict, notifier=None, computer=None, sessions=None, task_id: Optional[str] = None, social=None) -> None:
    """Wrap ToolExecutor.run with gate(), fence checks before submit, and post-step captcha/warning checks."""
    from tool_router import Decision, RiskLevel
    from tool_router.executor import ToolOutcome

    orig = executor.run
    counter = {"n": 0}

    async def run(name: str, args: dict, intent: str = ""):
        args = args or {}
        page_step = name in ("browser_click", "browser_navigate", "browser_open", "click", "click_element", "scroll")
        why = gate(store, st, name, args)
        if why:
            return ToolOutcome(name, None, False, Decision(RiskLevel.L4, why), error=f"forbidden by policy: {why}")

        armed = st.get("armed")
        if armed and not name.startswith("douyin_"):
            label = str(args.get("text") or args.get("target") or args.get("label") or "").strip()
            is_submit = bool(
                (name in ("browser_click", "click_element") and label and SUBMIT_CLICK.search(label) and len(label) <= 12)
                or (name == "keypress" and st.get("typed") and armed.get("kind") == "reply"
                    and any(ENTER_KEYS.search(k.strip()) for k in re.split(r"[\s,]+", str(args.get("keys") or args.get("key") or "")) if k.strip()))
            )
            if is_submit:
                if st.get("submitted"):
                    return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "严禁重复提交"), error="已点击过提交，禁止重复发布")
                if social is not None:
                    try:
                        from .social.queue import allowed
                        j = social.job(armed["id"])
                        acc = social.account(j["account"])
                        if j["status"] not in ("working", "reviewing") or acc["version"] != j["fence"] or not allowed(acc, j["kind"], j["automatic"]):
                            return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "运营授权已失效"), error="账号已暂停或策略已变更")
                    except Exception:
                        return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "任务状态异常"), error="无法核验运营任务状态")
                if computer is not None:
                    state, snap = await check_page(store, notifier, computer, sessions, task_id)
                    if state != "ok" or not owner_matches(armed.get("account_identity", ""), snap):
                        return ToolOutcome(name, None, False, Decision(RiskLevel.L4, "账号或页面状态不匹配"), error="请核对登录账号或接管处理")
                st["submitted"] = True

        out = await orig(name, args, intent)
        if page_step and computer is not None:
            counter["n"] += 1
            if name != "scroll" or counter["n"] % 4 == 0:
                try:
                    stt, _ = await check_page(store, notifier, computer, sessions, task_id)
                    if stt in WARN_KINDS:
                        st["stopped"] = True
                except Exception:
                    pass
        return out

    executor.run = run
