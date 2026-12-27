"""AI Workstation API (spec §24).

    uvicorn aiw_api.main:app --host 0.0.0.0 --port 8000

REST (see README "API" for the full list)
  POST /api/tasks                      {prompt, machine_id?, thread_id?, max_steps?, isolated?} -> task + session (or queued)
  GET  /api/tasks                      activity list;  POST /api/tasks/{id}/retry;  DELETE /api/tasks/{id}
  GET  /api/threads | /api/threads/{id}  conversations with their tasks, plans, files
  /api/routines  /api/watches  /api/memories  /api/profile  /api/settings/*  /api/secrets  /api/integrations
  /api/notifications  /api/uploads  /api/agent/answer
  /api/chat (history) · POST /api/chat/send (SSE: user/route/delta/message/task/done) · /api/chat/messages/{id}/answer|to_task
  GET  /api/tasks/{id}
  POST /api/sessions                   {task_id}
  GET  /api/sessions/{id}              session + events + artifacts
  GET  /api/machines | /api/machines/{id}
  PUT  /api/machines/{id}/name          -> rename (display name shared by web + iOS; "" = default 云电脑 N)
  POST /api/machines/{id}/start|stop|restart|snapshot|restore
  GET  /api/machines/{id}/desktop      -> noVNC URL (proxied through this API)
  GET  /api/machines/{id}/screenshot   -> PNG
  POST /api/agent/pause|resume|stop|takeover   {session_id}
  POST /api/agent/confirm              {session_id, approve, scope?: "task"}
WebSocket
  /ws/session/{session_id}             live agent events
  /ws/desktop/{machine_id}             VNC websocket proxy (noVNC connects here)
  /api/connections, /api/oauth/*       v3.9.27 direct connectors (oauth/routes.py); /ws/device phone bridge
  /api/callrec/*                       v4.0.24 通话录音转文字 (callrec.py): TrollRecorder files -> transcript, summary, Drive
  POST /api/chat/device_result         v3.9.28 手机快通道: a result the phone app produced on its own -> chat history
                                       (phone-only requests run as fast tasks: phone_fast.py, no cloud wake, no queue)
v3.9.29 devflow fixes from task-68b: dev/fix route prefers a strong model (autoroute.dev.model / models.dev_model, then
models.fallback before a flash main model, thinking on, warning on flash), files_patch tool (files.patch), unexecuted-script
detection, bare source names + parent contract, copy snapshots for untracked/platform-repo sources, concrete stuck
messages, requirement-derived acceptance checks (verify_html req_checks + done gate), generator_cmd_fast.
v3.9.30 Codex-style dev loop (agent_runtime/devloop.py): read_file/grep/glob/todo_write tools, explore-before-edit,
todos from acceptance items with verification before done, receipt outcomes, fast generator first, compaction persisted
as kv task_devmem:<task> for continuations, stuck -> explore, step budget -> ask, dev blocklist + no confirm pop-ups,
flash only for compaction (models.summary_model). Auto-on for the dev skill, coding requests, fixes and dev-routed runs.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import quote
import contextlib
from contextlib import asynccontextmanager
from typing import Optional, Union

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from websockets.asyncio.client import connect as ws_connect

from agent_runtime import redact as _rd
from . import cron
from . import providers as _pv
from . import desktop_view
from . import uploads as _uploads
from .config import Settings
from .crypto import SecretBox
from .integrations import load_tools, openapi_to_tools
from .notify import Notifier
from .scheduler import Scheduler
from .sessions import SessionManager
from .store import Store

log = logging.getLogger("aiw.api")
CHECK_TIMEOUT_S = int(os.environ.get("AIW_WATCH_CHECK_TIMEOUT_S", "240"))


def _json_safe(o):
    """Anything -> plain JSON values (NaN/inf -> None, unknown types -> str): a response that can always be sent."""
    if isinstance(o, dict):
        return {str(k): _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [_json_safe(v) for v in o]
    if isinstance(o, float):
        return o if o == o and o not in (float("inf"), float("-inf")) else None
    if o is None or isinstance(o, (str, int, bool)):
        return o
    return str(o)


def _target_fields(row: dict) -> dict:
    """v4.0.8: a task row says where it runs - target "iphone" + machine_name 「我的 iPhone」 for an iPhone task."""
    from . import phone_target as _pt
    if _pt.is_phone(row.get("machine_id")):
        row["target"], row["machine_name"] = "iphone", _pt.LABEL
    return row


class TaskIn(BaseModel):
    prompt: str
    machine_id: str = "ai-linux-001"
    thread_id: Optional[str] = None
    max_steps: Optional[int] = None   # None = AIW_TASK_MAX_STEPS (default 0: no step budget)
    timeout_s: Optional[float] = None  # None = AIW_TASK_TIMEOUT (default 0: no time budget)
    isolated: bool = False
    new_task: bool = False             # 3.8.5: a message in a thread continues its task unless this is set
    model: Optional[str] = None        # v3.9.24: the user's model for this task (beats 模型路由)
    effort: Optional[str] = None       # v3.9.24: off | low | medium | high

class ContinueIn(BaseModel):          # 3.8.5: 继续 / 我已经上传了 / 补充要求 / 修改任务
    text: str = ""
    attachments: list = []
    machine_id: Optional[str] = None

class EditIn(BaseModel):
    prompt: str

class Answer(BaseModel):
    session_id: str
    text: str

class ThreadIn(BaseModel):
    title: str = ""

class ThreadPatch(BaseModel):
    title: Optional[str] = None
    archived: Optional[bool] = None

class RoutineIn(BaseModel):
    name: str
    prompt: str
    schedule: str
    machine_id: Optional[str] = None
    bot: Optional[str] = None
    enabled: bool = True

class WatchIn(BaseModel):
    name: str = ""
    url: str
    mode: str = "change"          # change | contains | price_below | shop (京东/淘宝/天猫, see shopwatch.py)
    value: str = ""               # shop: target price
    interval_min: int = 60
    enabled: bool = True
    quantity: int = 1             # shop only from here on
    sku: str = ""
    address_note: str = ""
    auto_order: bool = False
    machine_id: Optional[str] = None

class MemoryIn(BaseModel):
    text: str

class SecretIn(BaseModel):
    value: str

class UploadIn(BaseModel):
    name: str
    content_b64: str
    machine_id: str = "ai-linux-001"
    local_only: bool = False      # a chat attachment: kept on the API host only (the chat reads it; a task uploads it)
    thread_id: Optional[str] = None   # 3.8.5: which conversation / task the file is for (kept with the upload)
    task_id: Optional[str] = None

class OpenAPIIn(BaseModel):
    url: Optional[str] = None
    spec: Optional[Union[dict, str]] = None   # v3.9.27: dict, or pasted JSON / YAML text
    base_url: Optional[str] = None
    prefix: str = ""
    headers: dict = {}
    api_key: Optional[str] = None             # v3.9.27: stored in the vault, wired by securitySchemes
    limit: Optional[int] = None

class SessionIn(BaseModel):
    task_id: str

class Ctl(BaseModel):
    session_id: str

class Confirm(BaseModel):
    session_id: str
    approve: bool
    scope: Optional[str] = None   # "task": also allow the rest of this task's confirmations (not payments/posts)

class Snap(BaseModel):
    name: str


_HOST_RE = __import__("re").compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _vm_endpoints(ip: str) -> dict:
    return {"agent_endpoint": f"ws://{ip}:{os.environ.get('VM_AGENT_PORT', '8765')}",
            "desktop_endpoint": f"http://{ip}:{os.environ.get('AIW_NOVNC_PORT', '6080')}"}


def _set_vm_ip(store, mid: str, ip: str) -> dict:
    """Point a machine at a new address: the agent WebSocket and the noVNC proxy both follow."""
    m = store.machine(mid)
    if not m:
        raise KeyError(mid)
    m = {**m, **_vm_endpoints(ip), "ip": ip}
    store.upsert_machine(m)
    store.set_machine_status(mid, m.get("status") or "unknown", ip)
    return m


# An exported task log is shared for debugging: passwords the agent wrote into scripts (ssh.connect(password=...),
# sshpass -p, user:pass@host URLs, API keys) are masked so the file can be sent to anyone.
_SECRET_RES = [
    (re.compile(r"""(?i)\b(password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key)(\s*["']?\s*[:=]\s*)(["']?)([^"'\s,;)}\]]{2,})"""),
     lambda m: m.group(1) + m.group(2) + m.group(3) + "***"),
    (re.compile(r"(sshpass\s+-p\s*)(['\"]?)[^\s'\"]+\2"), lambda m: m.group(1) + m.group(2) + "***" + m.group(2)),
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/\s@]+:)([^@\s/]+)@", re.I), lambda m: m.group(1) + "***@"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{8})[A-Za-z0-9_-]{12,}"), lambda m: m.group(1) + "***"),
    (re.compile(r"(?i)(Authorization\s*[:=]\s*[\"']?Bearer\s+)[A-Za-z0-9._-]+"), lambda m: m.group(1) + "***"),
]


def _redact(obj):
    if isinstance(obj, str):
        for rx, fn in _SECRET_RES:
            obj = rx.sub(fn, obj)
        return obj
    if isinstance(obj, dict):
        return {k: ("***" if isinstance(v, str) and re.search(r"(?i)^(password|passwd|secret|token|api_?key)$", str(k)) else _redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _apply_saved_vm_ip(store, settings) -> None:
    """The address saved in 设置 beats AIW_VM_IP from .env, so a new DHCP lease needs no .env edit or restart."""
    net = store.kv_get("vm_net", {}) or {}
    if net.get("ip") and settings.machines:
        _set_vm_ip(store, settings.machines[0].id, net["ip"])


def build_app(settings: Optional[Settings] = None, llm_factory=None, computer_factory=None, vm_runtime=None) -> FastAPI:
    settings = settings or Settings()
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
    store = Store(settings.db_path)
    for m in settings.machines:
        store.upsert_machine({"id": m.id, "name": m.name or m.id, "provider": m.provider,
                              "provider_vm_id": m.provider_vm_id, "agent_endpoint": m.agent_endpoint,
                              "desktop_endpoint": m.desktop_http})
    _apply_saved_vm_ip(store, settings)
    secrets = SecretBox(store, os.path.dirname(settings.db_path) or ".")
    notifier = Notifier(store, secrets)

    if vm_runtime is None and settings.pve_enabled:
        from vm_runtime import ProxmoxProvider, VMRuntime
        vm_runtime = VMRuntime(ProxmoxProvider(), {m.id: m.provider_vm_id for m in settings.machines})
    sessions = SessionManager(store, settings, llm_factory, computer_factory, notifier=notifier, secrets=secrets,
                              vm_runtime=vm_runtime)
    scheduler = Scheduler(store, sessions, notifier)
    from .cloud import CloudError, CloudManager
    cloud = CloudManager(store, secrets, settings.agent_token, on_change=sessions.drop_computer)
    sessions.cloud = cloud

    @asynccontextmanager
    async def lifespan(_app):
        try:   # v3.9.17: plaintext passwords already in the database -> vault + ***
            n = sessions.redact_stored()
            if n:
                log.info("redacted passwords in %d stored task(s)", n)
        except Exception as e:  # noqa: BLE001
            log.warning("redact stored prompts: %s", e)
        try:
            await sessions.recover_interrupted(requeue=settings.resume_interrupted)
        except Exception as e:  # noqa: BLE001
            log.warning("recovery failed: %s", e)
        if settings.scheduler_enabled:
            scheduler.start()
        try:
            await app.state.v3924.on_start()
        except Exception as e:  # noqa: BLE001
            log.warning("v3924 start: %s", e)
        try:   # v3.9.88: groups a restart interrupted carry on from the step in hand; PR watches start again
            bg = getattr(app.state, "bot_groups", None)
            if bg:
                await bg.recover()
        except Exception as e:  # noqa: BLE001
            log.warning("groups recover: %s", e)
        for e in cloud.list():  # a setup interrupted by an API restart carries on
            if e.get("status") in ("adding", "creating", "installing"):
                cloud.start_setup(e["id"])
        skill_auto = None
        if settings.scheduler_enabled and os.environ.get("AIW_SKILL_AUTO", "1") != "0":   # v3.9.51 自建技能自动同步
            from . import skillupdate as _su
            skill_auto = asyncio.create_task(_su.auto_loop(app.state.skillupd, store.kv_get))
        yield
        if skill_auto:
            skill_auto.cancel()
        await scheduler.stop()
        await app.state.social.close()
        try:
            await app.state.v3924.on_stop()
        except Exception as e:  # noqa: BLE001
            log.warning("v3924 stop: %s", e)
        for s in sessions.live.values():
            try:
                s.control.stop("system", "API shutting down")   # v3.9.26: stop source
            except TypeError:
                s.control.stop()

    app = FastAPI(title="AI Workstation API", version="1.1.0", lifespan=lifespan)
    app.state.store, app.state.sessions, app.state.settings = store, sessions, settings
    app.state.cloud = cloud
    app.state.scheduler, app.state.notifier, app.state.secrets = scheduler, notifier, secrets

    # ------------------------------------------------------------- auth
    def _ok(token: Optional[str]) -> bool:
        return not settings.api_token or (bool(token) and hmac.compare_digest(token, settings.api_token))

    def auth(request: Request):
        h = request.headers.get("Authorization", "")
        tok = h[7:] if h.startswith("Bearer ") else request.cookies.get("aiw_token") or request.query_params.get("token")
        if not _ok(tok):
            raise HTTPException(401, "unauthorized")

    def ws_token(ws: WebSocket) -> Optional[str]:
        return ws.query_params.get("token") or ws.cookies.get("aiw_token")

    # v3.9.27: direct connectors (OAuth core, /api/connections, /api/oauth/callback) + the phone device bridge
    from .oauth import migrate_relays
    from .oauth import routes as _oauth_routes
    try:   # pre-3.9.27 third-party relay MCP servers -> "需要重新授权（已改为直连）"
        moved = migrate_relays(store, secrets)
        if moved:
            log.info("relay connectors moved to re-auth: %s", moved)
    except Exception as e:  # noqa: BLE001
        log.warning("relay migration: %s", e)
    _oauth_routes.mount(app, store, secrets, notifier, auth)
    from . import wxbackup as _wxb   # v4.0.94 微信加密备份 + 连接器「115 网盘」(扫码登录): /api/wxbackup/*
    _wxb.mount(app, store, secrets, notifier, auth, conns=app.state.connections)
    from . import device_bridge as _devb
    app.state.devices = _devb.hub_for(store, notifier)
    _devb.mount(app, app.state.devices, auth, lambda ws: _ok(ws_token(ws)))
    from . import studio as _studio   # v3.9.50 视频工作台: 复刻视频 -> pictures (生图接口) + clips (生视频接口)
    _studio.mount(app, settings, sessions, auth)
    from . import xhs   # 小红书运营: settings, approval queue, pause (/api/xhs/*)
    xhs.mount(app, store, sessions, notifier, auth)
    from . import remote_input   # 3.8.4: takeover input straight to the VM (/ws/input/{mid}, /api/machines/{mid}/input)
    remote_input.mount(app, store, sessions, auth, lambda ws: _ok(ws_token(ws)))
    from . import share as _share   # 3.9.13: read-only share links /s/<code> for designer and pano pages
    _share.mount(app, settings, auth)
    from . import browseros   # BrowserOS neo per computer (/api/browseros*)
    browseros.mount(app, store, sessions, auth)
    from . import travel as _travel   # v3.9.40 出行: /api/travel/settings (机票平台开关, 缓存), /api/travel/cards/{task}
    _travel.mount(app, store, auth)
    from . import chat as _chat   # the persistent 小秘 chat (/api/chat*): routing, task cards, escalations in the chat
    chat = _chat.Chat(store, sessions, notifier, settings, secrets)
    app.state.chat = chat
    from .social import routes as social_routes
    social_routes.mount(app, auth, chat)
    _chat.mount(app, chat, auth)
    from . import machine_fallback as _mfb   # v4.0.21: the default computer (kv default_machine, else the first)
    from . import bots as _bots   # v3.9.57 引擎对话: agy (then Codex) sessions the user or AIW 管家 talks to
    app.state.bots = _bots.Bots(store, sessions, notifier, llm=lambda: chat.llm("chat"),
                                default_machine=lambda: (_mfb.configured_default(store, settings)
                                                         or (settings.machines[0].id if settings.machines else "ai-linux-001")),
                                secrets=secrets)
    scheduler.bots = app.state.bots
    scheduler.extra_ticks.append(app.state.bots.cloud_tick)
    _bots.mount(app, app.state.bots, auth, chat)
    from . import bot_groups as _groups   # v3.9.61 引擎群聊 (worktree per engine, 管家 merges) + 派活 from the chat
    app.state.bot_groups = _groups.Groups(app.state.bots, chat)
    chat.engines = _groups.Dispatch(app.state.bots, app.state.bot_groups, chat)
    _groups.report_takeover(app.state.bots, chat)
    _groups.mount(app, app.state.bot_groups, auth)
    from . import memory as _memory   # long-term memory: profile / facts / decisions for the chat and every task
    mem = _memory.Memory(store, sessions, llm=chat.llm)
    chat.memory = mem
    sessions.memory = mem
    app.state.memory = mem
    _memory.mount(app, mem, auth)
    from . import lessons as _lessons   # 3.8.5 self-evolution: Aiw 学到的经验 (/api/lessons)
    # a test's scripted llm_factory has no small model: lessons then learn by the built-in rules only
    lessons = _lessons.Lessons(store, llm=None if llm_factory else chat.llm)
    sessions.lessons = lessons
    app.state.lessons = lessons
    _lessons.mount(app, lessons, auth)
    from . import worklog as _worklog, review as _review   # v3.9.92 每日回顾 + 主动纠错
    wl = _worklog.Worklog(store, llm=None if llm_factory else chat.llm)
    sessions.worklog = wl
    chat.worklog = wl
    rv = _review.Review(store, wl, chat, notifier, mem, llm=None if llm_factory else chat.llm)
    chat.review = rv
    app.state.worklog, app.state.review = wl, rv
    scheduler.extra_ticks.append(rv.tick)
    from . import device_review as _dr   # v3.9.92: calendar / reminders / health through the existing device bridge
    rv.device = _dr.DeviceReview(store, app.state.devices, notifier, chat)
    app.state.device_review = rv.device
    scheduler.extra_ticks.append(rv.device.tick)
    _review.mount(app, rv, auth)
    _uploads.ensure_table(store)
    from . import search as _search   # v3.9.14: in-app search (/api/search) + session_search for the chat and tasks
    srch = _search.Search(store)
    chat.search = srch
    sessions.search = srch
    app.state.search = srch
    _search.mount(app, srch, auth)
    from . import greeting as _greeting   # 球球播报 on the home screen (/api/greeting)
    _greeting.mount(app, store, chat, mem, auth)
    from . import v3924 as _v3924   # v3.9.24: routing, review, webhooks, usage, apps, prompts, context, teach, remote, 签到
    ext24 = _v3924.mount(app, store, sessions, scheduler, notifier, secrets, settings, chat, auth)
    app.state.v3924 = ext24
    if getattr(ext24, "checkin", None) is not None and getattr(app.state, "bots", None) is not None:
        ext24.checkin.bots = app.state.bots
        app.state.bots.listeners.append(ext24.checkin.on_bot_event)
    from . import automation as _auto   # v4.0.0 任务变自动化: /api/tasks/{id}/automate, /api/automations, make_automation
    automation = _auto.Automation(store, sessions, scheduler, secrets, notifier)
    automation.chat = chat
    # v4.0.3: the one-step repair model (a test's scripted llm_factory has none: repair is then skipped)
    automation.llm = None if llm_factory else (lambda: chat.llm("small"))
    sessions.automation = automation
    scheduler.automation = automation
    sessions.listeners.append(automation.on_task_event)
    _auto.mount(app, automation, auth)
    app.state.automation = automation
    from . import phone_schedule as _psch   # v4.0.22 手机定时操作 + 演示学习: /api/phone/*, final screen of phone routines
    app.state.phone_recordings = _psch.install(
        app, store, sessions, scheduler, automation, chat, auth,
        vision=None if llm_factory else (lambda: sessions._vision_llm() or chat.llm("small")))
    from . import callrec as _callrec   # v4.0.24 通话录音转文字: /api/callrec/* (TrollRecorder -> transcript, summary, Drive)
    _callrec.mount(app, store, secrets, chat, auth)
    from . import omni_call as _omni   # v3.9.31: 视频通话 (/ws/omni-call, /api/omni/status, /api/omni/probe)
    _omni.setup_logging()   # v3.9.35: the call's lifecycle (aiw.omni, INFO) shows in docker logs
    _omni.mount(app, store, secrets, chat, auth, lambda ws: _ok(ws_token(ws)))
    from . import live_translate as _live_tr   # v4.0.29: Gemini 4 Live Translate (/ws/live-translate, /api/translate/status)
    _live_tr.mount(app, store, secrets, chat, auth, lambda ws: _ok(ws_token(ws)))
    _pv.mount(app, store, secrets, auth)   # v3.9.33: 设置 › 模型 › 供应商 (/api/providers)
    from . import dsweb as _dsweb   # v3.9.49: DeepSeek 联网工具 (/api/web-tools): web_search / web_fetch / doc_ask
    _dsweb.mount(app, store, secrets, auth)
    from . import home_assistant as _ha   # v3.9.94: 智能家居 (/api/home-assistant): chat + call control of HA devices
    _ha.mount(app, store, secrets, auth)

    # ------------------------------------------------------------- tasks

    @app.post("/api/tasks", dependencies=[Depends(auth)])
    async def create_task(body: TaskIn):
        if not body.prompt.strip():
            raise HTTPException(400, "empty prompt")
        from . import phone_target as _pt
        req_mid = body.machine_id
        from . import machine_fallback as _mf
        # v4.0.31: continuing an existing thread must stay on that thread's own computer/phone unless the user
        # explicitly asks to switch devices (e.g. names a different computer or explicitly names iPhone/手机).
        thread_own_mid = None
        if body.thread_id and not body.new_task:
            prev_tasks = [t for t in store.thread_tasks(body.thread_id) if not t.get("parent_id") and t.get("machine_id")]
            if prev_tasks:
                thread_own_mid = prev_tasks[-1].get("machine_id")
        if thread_own_mid and not _pt.is_phone(thread_own_mid):
            named = _pt.named_machine(store, body.prompt)
            if named:
                req_mid = named
            elif not _pt.explicit_phone(body.prompt):
                # Keep VM threads pinned to their VM even if client sent global "auto:..." or sticky "iphone:..."
                req_mid = thread_own_mid
        elif thread_own_mid and _pt.is_phone(thread_own_mid):
            if not _pt.needs_computer(body.prompt) and not _pt.named_machine(store, body.prompt):
                req_mid = thread_own_mid
        if _pt.is_auto(req_mid) or _pt.is_phone(req_mid):
            default_mid = (_mf.configured_default(store, settings) or (store.machines()[0]["id"] if store.machines() else (settings.machines[0].id if settings.machines else "ai-linux-001")))
            req_mid, _ = _pt.resolve_target(store, body.prompt, req_mid, fallback_machine=default_mid)
            req_mid = req_mid or default_mid
        phone = _pt.is_phone(req_mid)
        fb = None
        if phone:   # v4.0.8 「我的 iPhone」: a reserved id (iphone:<device_id>), checked against the phone's ui.control
            err = _pt.check(store, req_mid)
            if err:
                raise HTTPException(400, err)
        else:   # v4.0.21: an unknown / offline computer -> the default one (never 404 "machine not found")
            try:
                req_mid, fb = await _mf.resolve(sessions, req_mid or _mf.configured_default(store, settings), settings)
            except _mf.NoMachineOnline as e:
                raise HTTPException(503, str(e))
            if not req_mid:
                raise HTTPException(503, "没有在线的电脑")
        try:
            mid, notice = req_mid, None
            if phone:
                pass   # the user picked the phone: no role routing to a computer
            elif not body.thread_id or body.new_task:   # aiw-roles-1: a new task goes to the computer whose role fits it
                try:
                    from . import roles as _roles
                    mid, notice = await _roles.pick_live(sessions, body.prompt.strip(), mid)   # v3.9.3: cooldown -> backup
                    mid = mid or req_mid
                except Exception as e:  # noqa: BLE001
                    logging.getLogger("aiw").warning("roles: %s", e)
            else:   # v3.9.19: 继续 on a cooling cloud computer goes to the backup instead of failing
                try:
                    from . import roles as _roles
                    prev = [t for t in store.thread_tasks(body.thread_id) if not t.get("parent_id")]
                    own = (prev[-1].get("machine_id") if prev else None) or mid
                    if own and not _pt.is_phone(own) and not _pt.named_machine(store, body.prompt):
                        mid = own
                    mid2, notice = await _roles.continue_live(sessions, mid)
                    if notice:
                        mid = mid2
                except Exception as e:  # noqa: BLE001
                    logging.getLogger("aiw").warning("roles continue: %s", e)
            res = await sessions.submit(body.prompt.strip(), mid, body.thread_id, max_steps=body.max_steps,
                                        timeout_s=body.timeout_s, isolated=body.isolated, link_thread=not body.new_task,
                                        model=body.model, effort=body.effort,
                                        context_extra=(_roles.CONTINUE_ON_BACKUP if notice and notice.get("continue") else None),
                                        machine_note=fb)
            if notice:
                res = {**res, "backup_vm": notice, "notice": _roles.notice_text(notice)}
            if fb:
                res = {**res, "machine_fallback": fb, "notice": (fb["text"] + "。" + res["notice"]) if res.get("notice") else fb["text"]}
            return res
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @app.get("/api/tasks", dependencies=[Depends(auth)])
    async def list_tasks(limit: int = 50, status: Optional[str] = None):
        rows = store.recent_tasks(min(limit, 200), status)
        threads = {}
        for r in rows:
            if r.get("thread_id") and r["thread_id"] not in threads:
                threads[r["thread_id"]] = (store.thread(r["thread_id"]) or {}).get("title")
            r["thread_title"] = threads.get(r.get("thread_id"))
            r["plan"] = json.loads(r["plan"]) if r.get("plan") else None
            _target_fields(r)
        return rows

    @app.get("/api/tasks/{task_id}", dependencies=[Depends(auth)])
    async def get_task(task_id: str):
        t = store.task(task_id)
        if not t:
            raise HTTPException(404)
        t["plan"] = json.loads(t["plan"]) if t.get("plan") else None
        _target_fields(t)
        t["route"] = store.kv_get(f"task_route:{task_id}")          # v3.9.24: model / effort this run used
        t["model_pick"] = store.kv_get(f"task_model:{task_id}")
        return t

    @app.post("/api/tasks/{task_id}/retry", dependencies=[Depends(auth)])
    async def retry_task(task_id: str):
        try:
            return await sessions.retry(task_id)
        except KeyError:
            raise HTTPException(404)

    @app.post("/api/tasks/{task_id}/continue", dependencies=[Depends(auth)])
    async def continue_task(task_id: str, body: ContinueIn = Body(default=ContinueIn())):
        """继续 the SAME task (3.8.5): its plan, steps done, files and attachments go with it. While it runs, the
        words are an added instruction (or the answer to its open question)."""
        from . import phone_target as _pt
        if body.machine_id and _pt.is_phone(body.machine_id):
            err = _pt.check(store, body.machine_id)
            if err:
                raise HTTPException(400, err)
        fb = None
        if body.machine_id and not _pt.is_phone(body.machine_id):   # v4.0.21: stale / offline computer -> the default
            from . import machine_fallback as _mf
            try:
                body.machine_id, fb = await _mf.resolve_request(sessions, body.machine_id, settings)
            except _mf.NoMachineOnline as e:
                raise HTTPException(503, str(e))
            if _pt.is_auto(body.machine_id):
                body.machine_id = _pt.auto_fallback(body.machine_id)
        try:
            res = await sessions.continue_task(task_id, body.text, body.attachments, body.machine_id)
            if fb and isinstance(res, dict):
                res = {**res, "machine_fallback": fb, "notice": fb["text"]}
            return res
        except KeyError:
            raise HTTPException(404)
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/tasks/{task_id}/instruct", dependencies=[Depends(auth)])
    async def instruct_task(task_id: str, body: ContinueIn):
        """补充要求 while the task runs (a stopped task is continued with the words)."""
        if not store.task(task_id):
            raise HTTPException(404)
        try:
            res = await sessions.instruct(task_id, body.text)
        except ValueError as e:
            raise HTTPException(400, str(e))
        sessions._link_attachments(body.attachments, task_id, (store.task(task_id) or {}).get("thread_id"))
        return res

    @app.post("/api/tasks/{task_id}/edit", dependencies=[Depends(auth)])
    async def edit_task(task_id: str, body: EditIn):
        """修改任务: new instructions for the same task, re-run with its history, files and attachments."""
        try:
            return await sessions.edit_task(task_id, body.prompt)
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/tasks/{task_id}/runs", dependencies=[Depends(auth)])
    async def task_runs(task_id: str):
        """Every run of one task (root first) + its attachments: the task page shows them as one task."""
        from . import continuation as _cont
        if not store.task(task_id):
            raise HTTPException(404)
        runs = _cont.chain(store, task_id)
        root = runs[0] if runs else store.task(task_id)
        ups = _uploads.for_task(store, [r["id"] for r in runs], root.get("thread_id"), [r.get("prompt") or "" for r in runs])
        return {"root": root["id"], "instructions": _cont.instructions(store, root), "runs": runs,
                "attachments": [{"name": u["name"], "size": u["size"], "vm_path": f"~/workspace/uploads/{u['name']}",
                                 "kind": u.get("kind")} for u in ups]}

    @app.delete("/api/tasks/{task_id}", dependencies=[Depends(auth)])
    async def cancel_task(task_id: str, purge: bool = False):
        if purge:
            return await purge_task(task_id)
        if sessions.cancel_queued(task_id):
            return {"cancelled": True}
        live = sessions.live_for_task(task_id)
        if live and live.runner and not live.runner.done():
            await sessions.control(live.id, "stop")
            return {"stopped": True}
        raise HTTPException(409, "task is not queued or running")

    @app.post("/api/tasks/{task_id}/purge", dependencies=[Depends(auth)])
    async def purge_task(task_id: str):
        """v4.0.12: permanently delete a single task (stopping it first if active) and purge its memory & lessons."""
        t = store.task(task_id)
        if not t:
            raise HTTPException(404, "task not found")
        sessions.cancel_queued(task_id)
        live = sessions.live_for_task(task_id)
        if live and live.runner and not live.runner.done():
            await sessions.control(live.id, "stop")
        res = store.delete_task(task_id, purge_memory=True)
        await sessions._event_all({"kind": "task_deleted", "task_id": task_id, "thread_id": res.get("thread_id")})
        return res

    @app.post("/api/threads/{tid}/purge_tasks", dependencies=[Depends(auth)])
    async def purge_thread_tasks(tid: str):
        """v4.0.12: delete all finished/queued tasks inside a thread (e.g. the persistent iPhone thread) and purge their memory."""
        if not store.thread(tid):
            raise HTTPException(404, "thread not found")
        tasks = store.thread_tasks(tid, limit=500)
        deleted, mems, les = 0, 0, 0
        for t in tasks:
            live = sessions.live_for_task(t["id"])
            if live and live.runner and not live.runner.done():
                continue
            r = store.delete_task(t["id"], purge_memory=True)
            if r.get("deleted"):
                deleted += r.get("deleted_tasks", 1)
                mems += r.get("purged_memories", 0)
                les += r.get("purged_lessons", 0)
        await sessions._event_all({"kind": "thread_purged", "thread_id": tid, "deleted": deleted})
        return {"deleted": deleted, "purged_memories": mems, "purged_lessons": les, "thread_id": tid}

    @app.post("/api/tasks/{task_id}/rollback", dependencies=[Depends(auth)])
    async def rollback_task(task_id: str):
        """v3.9.26 回滚 a dev_fix task: git back to the HEAD recorded when it started (the aiw/<task> branch is kept,
        the tree before the rollback is stashed: nothing is lost)."""
        from . import devflow as _dfa
        try:
            res = await _dfa.rollback(sessions, task_id)
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        await sessions._event_all({"kind": "task", "task": store.task(task_id)})
        return res

    @app.get("/api/tasks/{task_id}/devflow", dependencies=[Depends(auth)])
    async def task_devflow(task_id: str):
        """v3.9.26: intent, task contract, git record and stop source of a task."""
        from . import devflow as _dfa
        t = store.task(task_id)
        if not t:
            raise HTTPException(404)
        return {"intent": store.kv_get(f"task_intent:{task_id}"), "contract": store.kv_get(f"task_contract:{task_id}"),
                "git": _dfa.git_state(store, task_id), "stop": store.kv_get(f"task_stop:{task_id}")}

    @app.post("/api/tasks/{task_id}/send_now", dependencies=[Depends(auth)])
    async def send_now(task_id: str, body: dict = Body(default={})):
        """立即发送 a queued message: starts it when its computer is idle, else puts it first in the queue
        ({"stop_current": true} also stops the task the computer is busy with, so it starts right after)."""
        try:
            return await sessions.send_now(task_id, bool((body or {}).get("stop_current")))
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.get("/api/tasks/{task_id}/receipts", dependencies=[Depends(auth)])
    async def receipts(task_id: str):
        t = store.task(task_id)
        if not t:
            raise HTTPException(404)
        sid = t.get("session_id")
        out, cur = [], None
        for a in (store.actions(sid) if sid else []):
            st = a.get("status") or ""
            res = a.get("result") or {}
            if st.startswith("policy"):
                cur = {"action": a["action_type"], "payload": a.get("payload"), "level": res.get("level"),
                       "reason": res.get("reason"), "ok": None, "error": None, "duration_ms": None, "at": a["created_at"]}
                out.append(cur)
            elif st.startswith("result") and cur is not None:
                cur.update(ok=st.endswith("True"), error=res.get("error"), duration_ms=res.get("duration_ms"))
        files = [a for a in store.artifacts(sid) if a["kind"] == "file"] if sid else []
        return {"task": t, "actions": out, "files": files}

    @app.get("/api/tasks/{task_id}/export", dependencies=[Depends(auth)])
    async def export_task(task_id: str):
        """Everything needed to debug a run, no screenshots or secrets: task, model steps with timing, tool results."""
        base = await receipts(task_id)
        sid = base["task"].get("session_id")
        steps = []
        for e in (store.events(sid, limit=2000) if sid else []):
            d = e.get("data") if isinstance(e.get("data"), dict) else {}
            d = {k: v for k, v in d.items() if k not in ("screenshot", "screenshot_b64", "image", "content_b64")}
            steps.append({"type": e.get("type"), "step": e.get("step"), "at": e.get("ts"), **d})
        settings = store.kv_get("models", {}) or {}
        # v3.9.17: the task's vault values, and any password still written in its prompt (task-833: task.prompt and the
        # task.started event kept "密码<明文>" because the old patterns only knew password=)
        known = sessions.task_secret_values(task_id)
        for r in [base["task"]] + list(store.continuations(base["task"].get("continues") or task_id) or []):
            known += [c["value"] for c in _rd.extract((r or {}).get("prompt") or "")[1]]
        return _rd.mask_obj(_redact({"exported_at": time.time(), "server_version": os.environ.get("AIW_VERSION", "dev")[:7], "task": base["task"], "models": {k: v for k, v in settings.items() if "key" not in k.lower()},
                        "events": steps, "receipts": base["actions"], "files": [f.get("path") for f in base["files"]]}), known)

    # ------------------------------------------------------------- threads
    def _thread_full(tid: str) -> dict:
        th = store.thread(tid)
        if not th:
            raise HTTPException(404)
        tasks = store.thread_tasks(tid)
        for t in tasks:
            if t.get("continues"):   # 3.8.5: a 继续 / 修改 run of the task above (shown as the same task)
                t["run_mode"] = (store.kv_get(f"task_run:{t['id']}", {}) or {}).get("mode") or "continue"
            sid = t.get("session_id")
            t["files"] = [a for a in store.artifacts(sid) if a["kind"] == "file"] if sid else []
            live = sessions.live.get(sid) if sid else None
            t["live"] = bool(live and live.runner and not live.runner.done())
            t["pending_confirm"] = live.confirm_info if live else None
            t["pending_question"] = live.question_info if live else None
            if t.get("status") == "queued":   # why it waits (iOS / web show it under the queued message)
                t["queue"] = sessions.queue_info(t)
            with contextlib.suppress(Exception):   # v3.9.26: dev_fix git record (回滚), stop source, intent
                g = store.kv_get(f"task_git:{t['id']}")
                if g and g.get("branch"):
                    t["devgit"] = {k: g.get(k) for k in ("branch", "commit", "stat", "base", "rolled_back", "committed")}
                st = store.kv_get(f"task_stop:{t['id']}")
                if st:
                    t["stop"] = st
                it = store.kv_get(f"task_intent:{t['id']}")
                if it:
                    t["intent"] = it.get("intent")
            kids = sessions.children_view(t["id"])
            if kids:   # pieces this task dispatched to other computers (each with its own thread)
                t["children"] = kids
        if th.get("parent_thread_id"):
            pt = store.thread(th["parent_thread_id"]) or {}
            th["parent_title"] = pt.get("title")
        roots = [t for t in tasks if not t.get("continues")]
        instr = {r["id"]: store.kv_get(f"task_instructions:{r['id']}") for r in roots}
        ups = [{"name": u["name"], "size": u["size"], "vm_path": f"~/workspace/uploads/{u['name']}", "task_id": u.get("task_id")}
               for u in _uploads.thread_uploads(store, tid)]
        return {**th, "tasks": tasks, "queue_held": tid in sessions.held_threads, "attachments": ups,
                "instructions": {k: v for k, v in instr.items() if v}}   # 修改任务: the task's current instructions

    @app.get("/api/threads", dependencies=[Depends(auth)])
    async def threads(archived: bool = False):
        return store.threads(archived)

    @app.post("/api/threads", dependencies=[Depends(auth)])
    async def new_thread(body: ThreadIn):
        return store.create_thread(body.title)

    @app.get("/api/threads/{tid}", dependencies=[Depends(auth)])
    async def get_thread(tid: str):
        return _thread_full(tid)

    @app.patch("/api/threads/{tid}", dependencies=[Depends(auth)])
    async def patch_thread(tid: str, body: ThreadPatch):
        if not store.thread(tid):
            raise HTTPException(404)
        store.update_thread(tid, body.title, body.archived)
        return store.thread(tid)

    @app.delete("/api/threads/{tid}", dependencies=[Depends(auth)])
    async def del_thread(tid: str):
        for t in store.thread_tasks(tid):  # stop what is still queued or running before its records go
            if not sessions.cancel_queued(t["id"]):
                live = sessions.live_for_task(t["id"])
                if live and live.runner and not live.runner.done():
                    await sessions.control(live.id, "stop", source="thread_delete", reason="对话被删除")
        for t in store.thread_tasks(tid):   # child threads of dispatched pieces go with their parent
            await sessions.stop_children(t["id"], source="thread_delete", reason="对话被删除")
            for c in store.children(t["id"]):
                if c.get("thread_id"):
                    sessions.held_threads.discard(c["thread_id"])
                    store.delete_thread(c["thread_id"])
        sessions.held_threads.discard(tid)
        store.delete_thread(tid)
        return {"ok": True}

    @app.post("/api/threads/{tid}/queue/resume", dependencies=[Depends(auth)])
    async def resume_queue(tid: str):
        await sessions.resume_queue(tid)
        return _thread_full(tid)


    @app.post("/api/sessions", dependencies=[Depends(auth)])
    async def create_session(body: SessionIn):
        """Re-run an existing task in a new session."""
        t = store.task(body.task_id)
        if not t:
            raise HTTPException(404)
        r = await sessions.retry(t["id"])
        return {"session_id": r["session_id"], **r}

    @app.get("/api/sessions/{sid}", dependencies=[Depends(auth)])
    async def get_session(sid: str):
        s = store.session(sid)
        if not s:
            raise HTTPException(404)
        live = sessions.live.get(sid)
        return {**s, "control": live.control.state.value if live else None,
                "pending_confirm": live.confirm_info if live else None,
                "pending_question": live.question_info if live else None,
                "events": store.events(sid), "artifacts": store.artifacts(sid)}

    @app.get("/api/sessions/{sid}/replay", dependencies=[Depends(auth)])
    async def replay(sid: str):
        """Step-by-step replay: each screenshot with the decision that followed it."""
        if not store.session(sid):
            raise HTTPException(404)
        frames, cur = [], None
        for ev in store.events(sid, limit=5000):
            d = ev["data"]
            if ev["type"] == "agent.observation" and d.get("artifact"):
                cur = {"step": ev["step"], "ts": ev["ts"], "shot": d["artifact"], "tool": None, "args": None, "thought": None, "ok": None}
                frames.append(cur)
            elif ev["type"] == "agent.decision" and cur is not None:
                cur.update(tool=d.get("tool"), args=d.get("args"), thought=(d.get("thought") or "")[:400])
            elif ev["type"] == "agent.action_result" and cur is not None:
                cur.update(ok=d.get("success"), error=d.get("error"))
        return {"session_id": sid, "frames": frames}

    # ------------------------------------------------------------- agent control

    for op in ("pause", "resume", "stop", "takeover"):
        async def _ctl(body: Ctl, _op=op):
            try:
                return await sessions.control(body.session_id, _op)
            except KeyError:
                raise HTTPException(404, "session not live")
        app.post(f"/api/agent/{op}", dependencies=[Depends(auth)])(_ctl)


    @app.post("/api/agent/confirm", dependencies=[Depends(auth)])
    async def confirm(body: Confirm):
        try:
            args = (body.session_id, body.approve) + ((body.scope,) if body.scope else ())
            return {"answered": sessions.answer_confirm(*args)}
        except KeyError:
            raise HTTPException(404, "session not live")

    @app.post("/api/agent/answer", dependencies=[Depends(auth)])
    async def answer(body: Answer):
        try:
            return {"answered": sessions.answer_question(body.session_id, body.text)}
        except KeyError:
            raise HTTPException(404, "session not live")

    # ------------------------------------------------------------- routines (scheduled tasks)
    @app.get("/api/routines", dependencies=[Depends(auth)])
    async def routines():
        return store.all("routines", order="created_at ASC")

    def _routine_fields(body: RoutineIn) -> dict:
        try:
            cron.validate(body.schedule)
            nxt = cron.next_run(body.schedule, time.time())
        except ValueError as e:
            raise HTTPException(400, str(e))
        bot = (body.bot or "").strip().lower() or None
        if bot:
            from . import bots as _bots_mod
            if bot not in _bots_mod.ENGINES:
                raise HTTPException(400, f"没有这个引擎：{bot}")
        return {"name": body.name, "prompt": body.prompt, "schedule": body.schedule.strip(),
                "machine_id": body.machine_id, "bot": bot, "enabled": 1 if body.enabled else 0, "next_run": nxt if body.enabled else None}

    @app.post("/api/routines", dependencies=[Depends(auth)])
    async def add_routine(body: RoutineIn):
        return store.insert("routines", _routine_fields(body))

    @app.put("/api/routines/{rid}", dependencies=[Depends(auth)])
    async def put_routine(rid: str, body: RoutineIn):
        if not store.get("routines", rid):
            raise HTTPException(404)
        store.update("routines", rid, **_routine_fields(body))
        return store.get("routines", rid)

    @app.delete("/api/routines/{rid}", dependencies=[Depends(auth)])
    async def del_routine(rid: str):
        store.delete("routines", rid)
        return {"ok": True}

    @app.post("/api/routines/{rid}/run", dependencies=[Depends(auth)])
    async def run_routine(rid: str):
        r = store.get("routines", rid)
        if not r:
            raise HTTPException(404)
        return await scheduler.fire_routine(r, time.time(), advance=False)

    # v3.9.50: the brief's weather (brief_weather.py): city, which routines get it, and the text itself
    @app.get("/api/settings/weather", dependencies=[Depends(auth)])
    async def get_weather_cfg():
        from . import brief_weather as _bw
        return _bw.cfg(store)

    @app.put("/api/settings/weather", dependencies=[Depends(auth)])
    async def put_weather_cfg(body: dict):
        from . import brief_weather as _bw
        return _bw.save(store, body or {})

    @app.get("/api/weather/today", dependencies=[Depends(auth)])
    async def weather_today():
        from . import brief_weather as _bw
        return {"city": _bw.cfg(store).get("city"), "text": await _bw.today_text(store)}

    # ------------------------------------------------------------- watches (page tracking)
    @app.get("/api/watches", dependencies=[Depends(auth)])
    async def watches():
        rows = store.all("watches", order="created_at ASC")
        from . import shopwatch
        if any(w.get("mode") == shopwatch.MODE for w in rows):
            rows = shopwatch.repair_titles(store, rows)   # v8: never show JD's generic site title as the name
            # v8: errors stored by earlier versions in English ('probe failed: timeout after 160s') read in Chinese
            rows = [{**w, "last_error": shopwatch.cn_error(w.get("last_error")) if w.get("last_error") else w.get("last_error"),
                     "status_note": shopwatch.cn_error(w.get("status_note")) if w.get("status_note") else w.get("status_note")}
                    if w.get("mode") == shopwatch.MODE else w for w in rows]
        return rows

    def _watch_fields(body: WatchIn) -> dict:
        from . import shopwatch
        if body.mode == shopwatch.MODE or (body.mode == "price_below" and shopwatch.is_shop_url(body.url)):
            shopwatch.ensure_columns(store)
            try:
                f = shopwatch.watch_fields(body.model_dump(), default_machine=shopwatch.default_machine(store) or
                                           (settings.machines[0].id if settings.machines else None))
            except ValueError as e:
                raise HTTPException(400, str(e))
            if f.get("machine_id") and not store.machine(f["machine_id"]):
                mid = shopwatch.resolve_machine(store, f["machine_id"])   # 3.8.2: a name ('本地vm') works too
                if not mid:
                    raise HTTPException(400, f"没有这台电脑：{f['machine_id']}")
                f["machine_id"] = mid
            return f
        if not body.name:
            raise HTTPException(400, "name is required")
        if body.mode not in ("change", "contains", "price_below"):
            raise HTTPException(400, "mode must be change, contains or price_below")
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(400, "url must start with http(s)://")
        if body.mode == "price_below":
            try:
                float(body.value)
            except ValueError:
                raise HTTPException(400, "price threshold must be a number")
        return {"name": body.name, "url": body.url, "mode": body.mode, "value": body.value,
                "interval_min": max(5, body.interval_min), "enabled": 1 if body.enabled else 0}

    @app.post("/api/watches", dependencies=[Depends(auth)])
    async def add_watch(body: WatchIn):
        w = store.insert("watches", _watch_fields(body))
        return w

    @app.put("/api/watches/{wid}", dependencies=[Depends(auth)])
    async def put_watch(wid: str, body: WatchIn):
        if not store.get("watches", wid):
            raise HTTPException(404)
        f = _watch_fields(body)
        if f.get("mode") == "shop":  # a changed target or link starts a fresh transition, never a stale order
            f.update(below=0, fail_count=0)
        store.update("watches", wid, **f, next_check=None)
        return store.get("watches", wid)

    @app.delete("/api/watches/{wid}", dependencies=[Depends(auth)])
    async def del_watch(wid: str):
        store.delete("watches", wid)
        return {"ok": True}

    CHECK_JOBS: dict[str, dict] = {}   # v6: 立即检查 jobs (job id -> stage, stages, result), newest 50 kept

    async def _run_check(wid: str, w: dict, job: Optional[dict] = None) -> tuple[dict, int]:
        def on_stage(ev: dict):
            if job is not None:
                job.update(stage=ev.get("stage"), label=ev.get("label"), updated_at=time.time())
                job["stages"].append({"stage": ev.get("stage"), "label": ev.get("label"),
                                      "at_ms": int((time.time() - job["started_at"]) * 1000)})
        # always a JSON body (the user saw an empty reply from curl): a crash or a hang becomes {"ok": false, ...}
        try:
            coro = scheduler.check_watch(w, manual=True, progress=on_stage) if job is not None else \
                scheduler.check_watch(w, manual=True)
            res = await asyncio.wait_for(coro, timeout=CHECK_TIMEOUT_S)
            status = (res.get("result") or {}).get("status") or ("ok" if res.get("ok") else res.get("waiting") or "error")
            body = {**res, "status": status, "note": res.get("note") or (res.get("result") or {}).get("note") or res.get("error") or ""}
            code = 200
        except asyncio.TimeoutError:
            log.warning("watch check %s timed out after %ss", wid, CHECK_TIMEOUT_S)
            body = {"ok": False, "status": "timeout", "note": f"检查超过 {CHECK_TIMEOUT_S} 秒没有结束（电脑或浏览器没响应）",
                    "error": "timeout"}
            code = 200
        except Exception as e:  # noqa: BLE001
            log.exception("watch check %s failed", wid)
            body = {"ok": False, "status": "error", "note": "检查时服务器出错，详情见服务器日志", "error": f"{type(e).__name__}: {e}"[:300]}
            code = 500
        try:
            body["watch"] = store.get("watches", wid)
        except Exception:  # noqa: BLE001
            body["watch"] = None
        body.setdefault("probe_version", (body.get("diag") or {}).get("probe_version"))
        body["server_version"] = os.environ.get("AIW_VERSION", "dev")[:7]
        return _json_safe(body), code

    @app.post("/api/watches/{wid}/check", dependencies=[Depends(auth)])
    async def check_watch(wid: str, request: Request):
        w = store.get("watches", wid)
        if not w:
            raise HTTPException(404)
        if request.query_params.get("async") in ("1", "true", "yes"):
            # v6: answer at once with a job id; GET .../check/{job} shows the stage until it is done
            running = next((j for j in CHECK_JOBS.values() if j["watch_id"] == wid and j["state"] == "running"), None)
            if running:
                return JSONResponse(_json_safe({"ok": True, "job": {k: v for k, v in running.items() if not k.startswith("_")}}))
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "watch_id": wid, "state": "running", "stage": "start", "label": "开始检查",
                   "stages": [{"stage": "start", "label": "开始检查", "at_ms": 0}], "started_at": time.time(),
                   "updated_at": time.time(), "result": None}
            CHECK_JOBS[jid] = job
            for old in sorted(CHECK_JOBS.values(), key=lambda j: j["started_at"])[:-50]:
                CHECK_JOBS.pop(old["id"], None)

            async def runner():
                body, code = await _run_check(wid, w, job)
                job.update(state="done", result=body, code=code, finished_at=time.time(), stage="done",
                           label="完成：" + _check_summary(body))
                job["stages"].append({"stage": "done", "label": job["label"],
                                      "at_ms": int((job["finished_at"] - job["started_at"]) * 1000)})
            job["_task"] = asyncio.ensure_future(runner())
            return {"ok": True, "job": {k: v for k, v in job.items() if not k.startswith("_")}}
        body, code = await _run_check(wid, w)
        return JSONResponse(body, status_code=code)

    def _check_summary(body: dict) -> str:
        r = body.get("result") or {}
        if r.get("status") == "ok" and r.get("effective") is not None:
            from . import shopwatch as _sw
            return _sw.price_line(r) or "正常"
        if body.get("ok") and not r:
            return "触发提醒" if body.get("triggered") else "没有新变化"
        return str(body.get("note") or body.get("status") or "失败")[:120]

    @app.get("/api/watches/{wid}/check/{jid}", dependencies=[Depends(auth)])
    async def check_job(wid: str, jid: str):
        job = CHECK_JOBS.get(jid)
        if not job or job["watch_id"] != wid:
            raise HTTPException(404, "没有这个检查（服务器重启过？）")
        return JSONResponse(_json_safe({k: v for k, v in job.items() if not k.startswith("_")}))

    @app.get("/api/watches/{wid}/diag", dependencies=[Depends(auth)])
    async def watch_diag(wid: str):
        from . import shopwatch as _sw
        if not store.get("watches", wid):
            raise HTTPException(404)
        d = _sw.get_diag(store, wid)
        if not d:
            raise HTTPException(404, "还没有诊断信息：点一次「立即检查」")
        return JSONResponse(_json_safe(d))

    @app.get("/api/watches/{wid}/diag.jpg", dependencies=[Depends(auth)])
    async def watch_diag_shot(wid: str):
        from . import shopwatch as _sw
        p = _sw.diag_shot_path(sessions, wid)
        if not store.get("watches", wid) or not p.exists():
            raise HTTPException(404)
        return FileResponse(str(p), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------- memory + profile
    # /api/memories* lives in memory.py (kinds, superseded, search); mounted next to the chat above

    @app.get("/api/profile", dependencies=[Depends(auth)])
    async def get_profile():
        return store.kv_get("profile", {}) or {}

    @app.put("/api/profile", dependencies=[Depends(auth)])
    async def put_profile(body: dict):
        allowed = {k: str(v)[:500] for k, v in body.items() if k in ("name", "agent_name", "tone", "about", "avatar")}
        store.kv_set("profile", allowed)
        return allowed

    # ------------------------------------------------------------- settings: models, notifications
    @app.get("/api/settings/models", dependencies=[Depends(auth)])
    async def get_models():
        m = store.kv_get("models", {}) or {}
        return {**m, "env_model": os.environ.get("OPENAI_MODEL"), "env_base_url": os.environ.get("OPENAI_BASE_URL"),
                "has_key": bool(secrets.get("openai_api_key") or os.environ.get("OPENAI_API_KEY")),
                "has_image2_key": bool(secrets.get("image2_api_key") or os.environ.get("AIW_IMAGE2_API_KEY")),
                "has_omni_key": bool(secrets.get("omni_realtime_key")),
                "has_gemini_key": bool(secrets.get("omni_gemini_key") or os.environ.get("GEMINI_API_KEY")
                                       or os.environ.get("GOOGLE_API_KEY"))}

    @app.put("/api/settings/models", dependencies=[Depends(auth)])
    async def put_models(body: dict):
        """The web form. v3.9.15: keys the form does not send keep their value (it used to blank chat_model,
        small_model and embed_model, which only the API sets)."""
        m = dict(store.kv_get("models", {}) or {})
        for k in MODEL_KEYS:
            if k in body:
                m[k] = str(body.get(k) or "").strip() or None
        if m.get("image_default") not in (None, "gateway", "custom"):
            raise HTTPException(400, "image_default must be gateway or custom")
        _check_omni(m)
        _check_providers(m)
        if m.get("image2_base_url"):
            m["image2_base_url"] = m["image2_base_url"].rstrip("/")
        store.kv_set("models", m)
        return m

    # v3.9.15: image2_* = the second image endpoint (its key is the secret image2_api_key); image_default picks which
    # of the two is tried first (gateway | custom), the other is the fallback
    MODEL_KEYS = ("model", "vision_model", "vision_fallback", "fallback", "subagent_model", "image_model", "video_model",
                  "base_url", "thinking", "chat_model", "chat_engine", "small_model", "embed_model",
                  "image2_base_url", "image2_model", "image_default",
                  # v3.9.50 生视频接口: a video model family (omni-1.2-flash, veo-3.1-fast) or exact name
                  "videogen_model",
                  # v3.9.31 视频通话: the omni model (empty = calls off), its voice, the realtime endpoint / model, the
                  # model that reads a text-only omni model's answers aloud, auto|realtime|turn, max minutes a call
                  "omni_model", "omni_voice", "omni_realtime_url", "omni_realtime_model", "omni_tts_model", "omni_mode",
                  "omni_max_minutes",
                  # v3.9.32 Gemini Live backend: model, prebuilt voice, relay base URL (optional), outbound proxy for the
                  # Gemini connection (http/https/socks; its key is the secret omni_gemini_key)
                  "omni_gemini_model", "omni_gemini_voice", "omni_gemini_url", "omni_proxy",
                  # v3.9.35 Gemini automatic activity detection: start / end sensitivity (low | high; start also api =
                  # the API default; empty start = low, empty end = API default) and silence ms (empty = API default)
                  "omni_gemini_vad_start", "omni_gemini_vad_end", "omni_gemini_silence_ms",
                  # v3.9.37 echo: Gemini barge-in (auto | on | off = activityHandling NO_INTERRUPTION) and the
                  # clients' echo gate (on | off; empty = on)
                  "omni_gemini_barge_in", "omni_echo_gate",
                  # v4.0.4 Gemini 4 Live Proactive Video (auto | on | off; empty = auto = on for gemini-4* video calls)
                  "omni_gemini_proactive_video",
                  # v4.0.7 iPhone 界面控制（巨魔）: on | off (empty = on) and each | task (empty = each)
                  "ui_control", "ui_control_confirm",
                  # v4.0.17 iPhone 操作直接放行（不弹确认）: off | safe (仅中低风险) | all (全部); empty = off
                  "iphone_auto_approve",
                  # v4.0.19 微信陪聊模式（语音通话里 wechat_chat 工具）: on | off; empty = on
                  "wechat_chat",
                  # v4.0.48 「我的 Mac」 (on | off; empty = on) and 通话中控制屏幕 (aiw 版 Skydive): omni_screen_control
                  # on | off (empty = off), iPhone / Mac frames per second while the call controls a screen, and the
                  # most minutes of screen video one call sends (then the model only gets the element tree)
                  "mac_control", "omni_screen_control", "omni_screen_fps", "omni_screen_mac_fps", "omni_screen_minutes",
                  "omni_timezone",
                  # v3.9.33 model provider list: "<slot>_provider" = a provider id per model slot (empty = 默认)
                  *_pv.PROVIDER_FIELDS)

    @app.post("/api/image/test", dependencies=[Depends(auth)])
    async def image_test(body: dict | None = None):
        """v3.9.15 设置 → 生图接口 → 测试: one small picture from each endpoint (or only body.which), in chain order."""
        import time as _t
        from agent_runtime import image_edit as _ie
        from .sessions import image_cfg_from
        cfg = image_cfg_from(store.kv_get("models", {}) or {}, secrets, store)
        if not cfg:
            return {"ok": False, "error": "没有配置生图模型", "results": []}
        which = (body or {}).get("which")
        out = []
        for p in cfg["chain"]:
            if which and p["id"] != which:
                continue
            t0 = _t.time()
            try:
                imgs = await _ie.generate(p["base_url"], p["key"], p["model"], "一个红色的圆，白色背景，极简", "1024x1024", 1, 180)
                out.append({"id": p["id"], "name": p["name"], "model": p["model"], "ok": True, "bytes": len(imgs[0]),
                            "ms": int((_t.time() - t0) * 1000)})
            except Exception as e:  # noqa: BLE001
                out.append({"id": p["id"], "name": p["name"], "model": p["model"], "ok": False, "error": str(e)[:300],
                            "ms": int((_t.time() - t0) * 1000)})
        return {"ok": any(r["ok"] for r in out), "default": cfg["default"], "results": out}

    @app.patch("/api/settings/models", dependencies=[Depends(auth)])
    async def patch_models(body: dict):
        """3.8.9: change only the keys given (the iOS 主模型思考 switch sends {"thinking": "on"|"off"}); the same kv
        'models' the web form saves with PUT, so the other settings stay as they are."""
        m = dict(store.kv_get("models", {}) or {})
        for k in MODEL_KEYS:
            if k in body:
                v = str(body.get(k) or "").strip() or None
                if k == "thinking" and v not in (None, "on", "off"):
                    raise HTTPException(400, "thinking must be on or off")
                m[k] = v
        _check_omni(m)
        _check_providers(m)
        store.kv_set("models", m)
        return m

    def _check_providers(m: dict) -> None:
        """v3.9.33: a *_provider field names an existing provider (or default / empty)."""
        ids = {p["id"] for p in _pv.stored(store)}
        for f in _pv.PROVIDER_FIELDS:
            v = m.get(f)
            if v and v != _pv.DEFAULT_ID and v not in ids:
                raise HTTPException(400, f"{f}: 没有 id 为 {v} 的供应商")
            if v == _pv.DEFAULT_ID:
                m[f] = None

    def _check_omni(m: dict) -> None:
        """v3.9.31: omni_mode is auto | realtime | turn (v3.9.32: | gemini); omni_max_minutes a number of minutes
        (1-240); v3.9.32: omni_proxy an http(s):// or socks4/5(h):// URL."""
        if m.get("omni_mode") not in (None, "auto", "realtime", "turn", "gemini"):
            raise HTTPException(400, "omni_mode must be auto, realtime, turn or gemini")
        if m.get("omni_proxy") and not re.match(r"^(https?|socks5h?|socks4a?)://[^\s/]+", m["omni_proxy"]):
            raise HTTPException(400, "omni_proxy must look like http://host:port or socks5://host:port")
        if m.get("omni_max_minutes") is not None:
            try:
                if not 1 <= float(m["omni_max_minutes"]) <= 240:
                    raise ValueError
            except ValueError:
                raise HTTPException(400, "omni_max_minutes must be 1-240")
        # v3.9.35 Gemini VAD
        for k, ok in (("omni_gemini_vad_start", ("low", "high", "api")), ("omni_gemini_vad_end", ("low", "high", "api"))):
            if m.get(k) is not None:
                m[k] = str(m[k]).strip().lower() or None
                if m[k] is not None and m[k] not in ok:
                    raise HTTPException(400, f"{k} must be low, high or api (empty = default)")
        for k, ok in (("omni_gemini_barge_in", ("auto", "on", "off")), ("omni_echo_gate", ("on", "off")),   # v3.9.37
                      ("omni_gemini_proactive_video", ("auto", "on", "off")),   # v4.0.4
                      ("ui_control", ("on", "off")), ("ui_control_confirm", ("each", "task")),   # v4.0.7
                      ("iphone_auto_approve", ("off", "safe", "all")),   # v4.0.17
                      ("wechat_chat", ("on", "off")),   # v4.0.19
                      ("mac_control", ("on", "off")), ("omni_screen_control", ("on", "off"))):   # v4.0.48
            if m.get(k) is not None:
                m[k] = str(m[k]).strip().lower() or None
                if m[k] is not None and m[k] not in ok:
                    raise HTTPException(400, f"{k} must be {', '.join(ok)} (empty = default)")
        if m.get("omni_gemini_voice") and (len(m["omni_gemini_voice"]) > 80 or not re.match(r"^[\w .\-]+$", m["omni_gemini_voice"])):
            raise HTTPException(400, "omni_gemini_voice: a preset voice name (v4.0.4: gemini-4-live has 2000+)")
        for k, lo, hi in (("omni_screen_fps", 0.2, 2.0), ("omni_screen_mac_fps", 0.2, 2.0),   # v4.0.48
                          ("omni_screen_minutes", 1, 60)):
            if m.get(k) is not None and str(m[k]).strip() != "":
                try:
                    if not lo <= float(m[k]) <= hi:
                        raise ValueError
                    m[k] = str(float(m[k])) if k != "omni_screen_minutes" else str(int(float(m[k])))
                except ValueError:
                    raise HTTPException(400, f"{k} must be {lo}-{hi} (empty = default)")
            elif k in m and m[k] is not None:
                m[k] = None
        if m.get("omni_timezone") is not None:
            tz_v = str(m["omni_timezone"]).strip()
            if not tz_v or tz_v.lower() == "auto":
                m["omni_timezone"] = None
            else:
                from zoneinfo import ZoneInfo
                try:
                    ZoneInfo(tz_v)
                except Exception:
                    raise HTTPException(400, f"无效的时区名称: {tz_v}（示例：Asia/Shanghai）")
                m["omni_timezone"] = tz_v
        if m.get("omni_gemini_silence_ms") is not None:
            try:
                if not 100 <= int(float(m["omni_gemini_silence_ms"])) <= 5000:
                    raise ValueError
                m["omni_gemini_silence_ms"] = str(int(float(m["omni_gemini_silence_ms"])))
            except ValueError:
                raise HTTPException(400, "omni_gemini_silence_ms must be 100-5000 (empty = API default)")

    @app.post("/api/models/probe", dependencies=[Depends(auth)])
    async def probe_model(body: dict):
        """Check what a model can really do through this gateway: tool calls with arguments, and vision."""
        from .probe import probe
        m = store.kv_get("models", {}) or {}
        model = (body.get("model") or "").strip()
        if not model:
            raise HTTPException(400, "model required")
        # v3.9.33: the slot's provider (body.provider, else body.slot's *_provider, else by model name)
        pid = body.get("provider")
        if pid is None and body.get("slot") in _pv.SLOTS:
            pid = m.get(body["slot"] + "_provider") or ""
        if pid is None:
            c = _pv.model_conn(store, secrets, model, m)
        else:
            c = _pv.conn(store, secrets, pid, m)
        base = ((body.get("base_url") if c["default"] else None) or c["base_url"]).rstrip("/")
        key = c["key"]
        if not key:
            return {"model": model, "error": "no API key", "provider": c["id"]}
        res = await (probe(base, key, model, proxy=c["proxy"]) if c.get("proxy") else probe(base, key, model))
        res["provider"] = c["id"]
        probes = store.kv_get("model_probes", {}) or {}
        probes[model] = res
        store.kv_set("model_probes", probes)
        return res

    @app.post("/api/vision/test", dependencies=[Depends(auth)])
    @app.get("/api/vision/test", dependencies=[Depends(auth)])
    async def vision_test():
        """3.8.8 health check: the probe's red-47 image read against each model of the current vision chain."""
        import httpx
        from llm_router.vision import classify, no_vision_text, vision_chain
        from .probe import probe_vision
        m = store.kv_get("models", {}) or {}
        probes = store.kv_get("model_probes", {}) or {}
        chain = vision_chain(m, probes)
        main = m.get("model") or os.environ.get("OPENAI_MODEL") or ""
        names = chain or ([main] if main else [])
        conns = {n: _pv.model_conn(store, secrets, n, m, "vision_model" if n == m.get("vision_model") else
                                   "vision_fallback" if n == m.get("vision_fallback") else "model" if n == main else "")
                 for n in names}   # v3.9.33: each model through its own provider
        key = any(c["key"] for c in conns.values()) or secrets.get("openai_api_key") or os.environ.get("OPENAI_API_KEY")
        out = {"chain": chain, "main_looks": not chain, "missing": no_vision_text(m, probes), "results": []}
        if not key:
            return {**out, "ok": False, "error": "no API key"}
        if not names:
            return {**out, "ok": False, "error": out["missing"] or "没有配置视觉模型"}
        for n in names:
            cn = conns[n]
            base, key = cn["base_url"], cn["key"]
            async with httpx.AsyncClient(timeout=60, **_pv.httpx_kw(cn)) as c:
                r = await probe_vision(c, base + "/chat/completions", key, n)
                if r.get("error"):
                    e = classify(RuntimeError(r["error"] + " " + base), n)
                    r.update(kind=e.kind, status=e.status, host=e.host, message=e.tool_text())
                elif not r["vision"]:
                    r.update(kind="model", message=f"{n} 回答了但没认出图（{r.get('answer', '')}）：可能不是视觉模型")
                out["results"].append(r)
        out["ok"] = any(r["vision"] for r in out["results"])
        out["working"] = next((r["model"] for r in out["results"] if r["vision"]), None)
        return out

    @app.get("/api/models/probes", dependencies=[Depends(auth)])
    async def model_probes():
        return store.kv_get("model_probes", {}) or {}

    @app.get("/api/models", dependencies=[Depends(auth)])
    async def list_models():
        """Model ids offered by the OpenAI-compatible gateway, for the picker. v3.9.33: "groups" = one entry per
        enabled provider ({provider, name, models, error?}, the default first; fetched in parallel, cached in kv
        provider_models for name -> provider lookups); "models" stays the default provider's list."""
        m = store.kv_get("models", {}) or {}
        conns = [_pv.default_conn(store, secrets, m)] + [
            _pv.conn(store, secrets, p["id"], m) for p in _pv.stored(store) if p.get("enabled") is not False]

        async def one(c):
            g = {"provider": c["id"], "name": c["name"], "models": []}
            if not c["key"]:
                return {**g, "error": "no API key"}
            try:
                g["models"] = await _pv.list_models(c, _pv.TRANSPORT)
            except Exception as e:  # noqa: BLE001
                g["error"] = str(e)[:300]
            return g
        groups = list(await asyncio.gather(*(one(c) for c in conns)))
        cache = store.kv_get(_pv.MODELS_KV, {}) or {}
        for g in groups:
            if g["models"]:
                cache[g["provider"]] = g["models"]
        store.kv_set(_pv.MODELS_KV, cache)
        d = groups[0]
        out = {"models": d["models"], "groups": groups}
        if d.get("error"):
            out["error"] = d["error"]
        return out

    # ------------------------------------------------------------- settings: VM address
    def _main_mid() -> str:
        return settings.machines[0].id if settings.machines else "ai-linux-001"

    def _repoint(ip: str) -> dict:
        mid = _main_mid()
        if sessions.busy_session(mid):
            raise HTTPException(409, "有任务正在运行，先停止任务再改 IP")
        m = _set_vm_ip(store, mid, ip)
        sessions.drop_computer(mid)  # the next call opens a WebSocket to the new address
        return m

    @app.get("/api/settings/vm", dependencies=[Depends(auth)])
    async def get_vm_net():
        net = store.kv_get("vm_net", {}) or {}
        m = store.machine(_main_mid()) or {}
        return {"ip": net.get("ip"), "auto": bool(net.get("auto")), "env_ip": os.environ.get("AIW_VM_IP"),
                "agent_endpoint": m.get("agent_endpoint"), "pve": bool(vm_runtime)}

    @app.put("/api/settings/vm", dependencies=[Depends(auth)])
    async def put_vm_net(body: dict):
        ip = str(body.get("ip") or "").strip()
        if ip and not _HOST_RE.match(ip):
            raise HTTPException(400, "IP 或主机名格式不对")
        net = {"ip": ip or None, "auto": bool(body.get("auto"))}
        target = ip or os.environ.get("AIW_VM_IP") or "127.0.0.1"   # empty = back to .env
        m = _repoint(target)
        store.kv_set("vm_net", net)
        return {**net, "agent_endpoint": m["agent_endpoint"]}

    @app.post("/api/settings/vm/detect", dependencies=[Depends(auth)])
    async def detect_vm_ip():
        """Ask Proxmox (qemu-guest-agent) for the VM's current IPv4."""
        _need_vm()
        st = await vm_runtime.status(_main_mid())
        if not st.ip:
            raise HTTPException(404, "PVE 没有返回 IP：虚拟机要开机，并安装 qemu-guest-agent")
        return {"ip": st.ip}

    async def _follow_pve_ip(mid: str, ip: Optional[str]) -> None:
        net = store.kv_get("vm_net", {}) or {}
        m = store.machine(mid) or {}
        if (net.get("auto") and ip and mid == _main_mid() and not sessions.busy_session(mid)
                and _vm_endpoints(ip)["agent_endpoint"] != m.get("agent_endpoint")):
            _set_vm_ip(store, mid, ip)
            sessions.drop_computer(mid)
            store.kv_set("vm_net", {**net, "ip": ip})

    # ------------------------------------------------------------- cloud computers (InstaBox)
    @app.get("/api/cloud", dependencies=[Depends(auth)])
    async def cloud_list():
        names = {m["id"]: m for m in store.machines()}
        out = []
        for c in cloud.list():   # the display name (云电脑 N or the user's own) wins over the name typed when adding
            m = names.get(c["id"]) or {}
            out.append({**c, "raw_name": c.get("name"), "name": m.get("name") or c.get("name"),
                        "default_name": m.get("default_name"), "custom_name": m.get("custom_name"), "order": m.get("order")})
        return out

    @app.post("/api/cloud/instabox/machines", dependencies=[Depends(auth)])
    async def cloud_remote_machines(body: dict):
        """The machines an InstaBox key can see, so 设置 can offer 'use an existing one'."""
        from .cloud import InstaBox
        from .cloud import norm_base
        key = str(body.get("api_key") or "").strip()
        if not key:
            raise HTTPException(400, "api_key required")
        try:
            ib = InstaBox(key, base=norm_base(body.get("api_base")))
            me, ms = await ib.me(), await ib.machines()
        except CloudError as e:
            raise HTTPException(400, str(e))
        used = {e.get("remote_id") for e in cloud.entries().values()}
        return {"account": me.get("email") or me.get("login"), "allowed_specs": me.get("allowedSpecs"),
                "machines": [{"id": m["id"], "name": m.get("name"), "state": m.get("state"),
                              "template": (m.get("template") or {}).get("id"), "spec": m.get("spec"),
                              "in_use": m["id"] in used} for m in ms]}

    @app.post("/api/cloud", dependencies=[Depends(auth)])
    async def cloud_add(body: dict):
        prov = str(body.get("provider") or "instabox")
        if prov == "mcp":
            return await mcp_cloud_add(body)
        if prov != "instabox":
            raise HTTPException(400, "provider 只能是 instabox 或 mcp")
        try:
            return await cloud.add(str(body.get("name") or "").strip() or "instabox", str(body.get("api_key") or ""),
                                   str(body.get("remote_id") or "").strip() or None, body.get("api_base"))
        except CloudError as e:
            raise HTTPException(400, str(e))

    # --- MCP 云电脑 (any Streamable-HTTP MCP desktop, e.g. https://mcp.box.simular.ai/mcp). It is not a vm-agent
    # machine: it is saved as an MCP server flagged cloud=true, so every task gets its tools as mcp_<name>_*.
    def _mcp_clouds() -> list:
        return [m for m in (store.kv_get("mcp_servers", []) or []) if m.get("cloud")]

    @app.get("/api/cloud/mcp", dependencies=[Depends(auth)])
    async def mcp_cloud_list():
        return [{"name": m["name"], "title": m.get("title") or m["name"], "url": m["url"], "tools": m.get("tools", 0),
                 "added": m.get("added")} for m in _mcp_clouds()]

    async def mcp_cloud_add(body: dict):
        import re as _re
        from .integrations import MCPClient
        url = str(body.get("api_base") or body.get("url") or "").strip()
        if not _re.match(r"^https?://[^\s/]+", url):
            raise HTTPException(400, "填 MCP 地址，例如 https://mcp.box.simular.ai/mcp")
        title = str(body.get("name") or "").strip() or "box"
        slug = (_re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_") or "box")[:20]
        servers = store.kv_get("mcp_servers", []) or []
        names, n, base = {m.get("name") for m in servers}, 2, slug
        while slug in names:
            slug, n = f"{base}{n}", n + 1
        key = str(body.get("api_key") or "").strip()
        headers = {"Authorization": "Bearer {{secret:mcpcloud_%s}}" % slug} if key else {}
        try:
            tools = await MCPClient(url, {"Authorization": "Bearer " + key} if key else {}).list_tools()
        except Exception as e:  # noqa: BLE001 - shown to the user
            raise HTTPException(400, f"连不上这个 MCP 地址：{str(e)[:200]}")
        if key:
            secrets.put(f"mcpcloud_{slug}", key)
        entry = {"name": slug, "title": title, "url": url, "headers": headers, "cloud": True,
                 "tools": len(tools), "added": int(time.time())}
        store.kv_set("mcp_servers", servers + [entry])
        return {k: v for k, v in entry.items() if k != "headers"}

    _mcp_cc: dict = {}

    def _mcp_cloud_client(name: str):
        from .integrations import MCPClient
        m = next((x for x in _mcp_clouds() if x.get("name") == name), None)
        if not m:
            raise HTTPException(404, "没有这台 MCP 云电脑")
        key = m["url"] + json.dumps(m.get("headers") or {}, sort_keys=True)
        c = _mcp_cc.get(name)
        if not c or c[0] != key:
            c = (key, MCPClient(secrets.expand(m["url"]), {k: secrets.expand(v) for k, v in (m.get("headers") or {}).items()}))
            _mcp_cc[name] = c
        return c[1]

    async def _mcp_cloud_call(name: str, tool: str, args: dict) -> dict:
        cl = _mcp_cloud_client(name)
        try:
            return await cl.call(tool, args)
        except Exception as e:  # noqa: BLE001 - a dropped MCP session: start a new one once
            cl.session_id = None
            try:
                return await cl.call(tool, args)
            except Exception:  # noqa: BLE001
                raise HTTPException(502, f"云电脑没有响应：{str(e)[:200]}")

    @app.get("/api/cloud/mcp/{name}/screen", dependencies=[Depends(auth)])
    async def mcp_cloud_screen(name: str):
        """The live desktop as a PNG (full 1280x800, so clicks map 1:1) for the 桌面 viewer."""
        r = await _mcp_cloud_call(name, "screenshot", {"max_edge": 0})
        if not r.get("image_b64"):
            raise HTTPException(502, (r.get("text") or "没有拿到截图")[:300])
        return {"image": r["image_b64"], "mime": r.get("image_mime") or "image/png", "ts": time.time()}

    _ACT_KEYS = {"action", "x", "y", "to_x", "to_y", "text", "key", "keys", "direction", "amount", "button", "app", "seconds"}

    @app.post("/api/cloud/mcp/{name}/act", dependencies=[Depends(auth)])
    async def mcp_cloud_act(name: str, body: dict):
        """Takeover from the viewer: one click / type / key / scroll, then the fresh screen."""
        args = {k: v for k, v in (body or {}).items() if k in _ACT_KEYS and v not in (None, "")}
        if args.get("action") not in {"click", "double_click", "right_click", "type", "key", "hotkey", "scroll", "drag", "launch_app", "wait"}:
            raise HTTPException(400, "不支持的操作")
        r = await _mcp_cloud_call(name, "computer_act", args)
        if r.get("is_error"):
            raise HTTPException(400, (r.get("text") or "操作失败")[:300])
        return {"ok": True, "image": r.get("image_b64"), "mime": r.get("image_mime"), "text": (r.get("text") or "")[:300]}

    @app.get("/api/cloud/mcp/{name}/view", dependencies=[Depends(auth)])
    async def mcp_cloud_view(name: str):
        """The provider's own live page (Simular: box_view -> view_url), when the server has such a tool."""
        r = await _mcp_cloud_call(name, "box_view", {})
        try:
            return {"view_url": json.loads(r.get("text") or "{}").get("view_url")}
        except ValueError:
            return {"view_url": None}

    @app.delete("/api/cloud/mcp/{name}", dependencies=[Depends(auth)])
    async def mcp_cloud_remove(name: str):
        servers = store.kv_get("mcp_servers", []) or []
        keep = [m for m in servers if not (m.get("cloud") and m.get("name") == name)]
        if len(keep) == len(servers):
            raise HTTPException(404)
        store.kv_set("mcp_servers", keep)
        try:
            secrets.delete(f"mcpcloud_{name}")
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True}

    @app.post("/api/cloud/{mid}/setup", dependencies=[Depends(auth)])
    async def cloud_setup(mid: str):
        if not cloud.is_cloud(mid):
            raise HTTPException(404)
        cloud.start_setup(mid)
        return {"ok": True}

    @app.delete("/api/cloud/{mid}", dependencies=[Depends(auth)])
    async def cloud_remove(mid: str):
        if not cloud.is_cloud(mid):
            raise HTTPException(404)
        if sessions.busy_session(mid):
            raise HTTPException(409, "stop the running agent session first")
        cloud.remove(mid)   # only forgets it here; the InstaBox machine itself is kept
        return {"ok": True}

    @app.get("/api/settings/notify", dependencies=[Depends(auth)])
    async def get_notify():
        cfg = dict(store.kv_get("notify", {}) or {})
        cfg.setdefault("bark_mode", "fallback")
        cfg["app_online"] = notifier.has_app_online()
        cfg["app_clients"] = len(notifier.app_subscribers)
        return cfg

    @app.put("/api/settings/notify", dependencies=[Depends(auth)])
    async def put_notify(body: dict):
        cur = store.kv_get("notify", {}) or {}
        keys = ("bark_url", "ntfy_url", "webhook_url", "public_url", "link_mode", "bark_sound",
                "bark_critical", "bark_volume", "bark_mode")
        cfg = {}
        for k in keys:
            if k in body:
                cfg[k] = str(body.get(k) or "").strip() or None
            else:
                cfg[k] = cur.get(k)
        if cfg["link_mode"] not in (None, "app", "web"):
            raise HTTPException(400, "link_mode is app or web")
        if cfg["bark_mode"] not in (None, "fallback", "always", "off"):
            raise HTTPException(400, "bark_mode is fallback, always, or off")
        if cfg["public_url"] and not cfg["public_url"].startswith(("http://", "https://")):
            raise HTTPException(400, "public_url must start with http:// or https://")
        store.kv_set("notify", cfg)
        return {**cfg, "bark_mode": cfg.get("bark_mode") or "fallback",
                "app_online": notifier.has_app_online(), "app_clients": len(notifier.app_subscribers)}

    @app.get("/open/{path:path}")
    async def open_link(path: str, request: Request):
        """Web fallback of a push deep link (<public url>/open/task/<id> …): the web app routes ?open=<path>."""
        from urllib.parse import quote as _q
        from fastapi.responses import RedirectResponse
        q = str(request.url.query)
        target = path.strip("/") + (("?" + q) if q else "")
        return RedirectResponse("/?open=" + _q(target, safe=""), status_code=302)

    @app.post("/api/settings/notify/test", dependencies=[Depends(auth)])
    async def test_notify():
        return await notifier.notify("test", "Aiw", "通知测试成功：点这条会打开 Aiw 的聊天")

    @app.get("/api/settings/notify/log", dependencies=[Depends(auth)])
    async def notify_log():
        """3.9.17: the last 50 Bark attempts (ok, via post/get, sound, level, or the error)."""
        return {"log": list(reversed(store.kv_get("push_log", []) or []))}

    @app.post("/api/settings/notify/test_sounds", dependencies=[Depends(auth)])
    async def test_sounds():
        """Send one push per distinct voice category, 3 s apart (works for both Aiw direct push and Bark)."""
        from . import notify as _n
        samples = [
            ("done", "任务完成", ""),
            ("done", "自动化完成：每日定时任务", ""),
            ("failed", "任务失败了", ""),
            ("confirm", "需要你确认", ""),
            ("input", "需要你填写资料", ""),
            ("input", "需要你接管桌面", "takeover/x"),
            ("input", "任务卡住了，等你处理", ""),
            ("input", "Agent 在问你", ""),
            ("callrec_todo", "通话提醒：黄艳 交代了 1 件事", "callrec/test"),
            ("reply", "Cue 回复了", "bots"),
            ("reply", "引擎群聊「开发群」", "bots"),
            ("reply", "小秘回复了", "chat"),
            ("checkin", "自动签到 3/3 成功", ""),
            ("watch", "京东降价提醒", ""),
            ("watch", "订单已提交：耳机", ""),
            ("watch_error", "监控出错了", ""),
            ("event", "15 分钟后：产品评审会", ""),
            ("review", "每日回顾", ""),
            ("health", "今日健康小结", ""),
            ("xhs_warning", "小红书需要处理", ""),
            ("muse_auth_expired", "Meta Muse 登录已过期", "bots"),
            ("test", "Aiw 小秘提醒", ""),
        ]

        async def run():
            for kind, title, path in samples:
                snd = _n.sound_for(kind, title, path)
                await notifier.notify(kind, f"语音测试：{title}", f"对应语音：{snd}", deep=path or "chat")
                await asyncio.sleep(3)
        asyncio.create_task(run())
        return {"sent": len(samples), "sounds": [_n.sound_for(k, t, p) for k, t, p in samples]}

    # ------------------------------------------------------------- secrets (encrypted, masked)
    @app.get("/api/secrets", dependencies=[Depends(auth)])
    async def list_secrets():
        return secrets.list()

    @app.put("/api/secrets/{name}", dependencies=[Depends(auth)])
    async def put_secret(name: str, body: SecretIn):
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", name):
            raise HTTPException(400, "bad secret name")
        secrets.put(name, body.value)
        return {"name": name, "saved": True}

    @app.delete("/api/secrets/{name}", dependencies=[Depends(auth)])
    async def del_secret(name: str):
        secrets.delete(name)
        return {"ok": True}

    # ------------------------------------------------------------- notifications
    @app.get("/api/notifications", dependencies=[Depends(auth)])
    async def notifications(unread: bool = False, since: float = 0.0):
        if since > 0:
            return notifier.missed_since(since, limit=50)
        rows = store.all("notifications", "read=0" if unread else "1=1", limit=100)
        return [notifier.enrich(r) for r in rows]

    @app.post("/api/notifications/read", dependencies=[Depends(auth)])
    async def read_notifications(body: dict):
        ids = body.get("ids")
        if ids:
            for i in ids:
                store.update("notifications", i, read=1)
        else:
            store._x("UPDATE notifications SET read=1")
        return {"ok": True}

    # ------------------------------------------------------------- online update (SSH to the Docker host)
    @app.get("/api/update", dependencies=[Depends(auth)])
    async def update_info():
        from . import updater
        c = updater.cfg(store)
        return {"config": c, "has_password": bool(secrets.get(updater.SECRET)), "current": os.environ.get("AIW_VERSION", "dev"),
                "github": await updater.github_latest(), "job": store.kv_get("update_job", None)}

    @app.get("/api/deploy/config", dependencies=[Depends(auth)])
    async def deploy_config():
        from . import deployer
        return {"config": deployer.cfg(store), "has_password": bool(secrets.get(deployer.SECRET))}

    @app.put("/api/deploy/config", dependencies=[Depends(auth)])
    async def deploy_save(body: dict):
        from . import deployer
        return deployer.save(store, secrets, body)

    @app.post("/api/deploy/test", dependencies=[Depends(auth)])
    async def deploy_test():
        from . import deployer
        try:
            return await deployer.test(deployer.cfg(store), secrets.get(deployer.SECRET))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"连接失败：{type(e).__name__}: {str(e)[:200]}")

    @app.get("/api/remote-hosts", dependencies=[Depends(auth)])
    async def remote_hosts_list():
        from . import remote_hosts
        return remote_hosts.public(store, secrets)

    @app.post("/api/remote-hosts", dependencies=[Depends(auth)])
    async def remote_hosts_add(body: dict):
        from . import remote_hosts
        try:
            return remote_hosts.save(store, secrets, body)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.put("/api/remote-hosts/{hid}", dependencies=[Depends(auth)])
    async def remote_hosts_edit(hid: str, body: dict):
        from . import remote_hosts
        try:
            return remote_hosts.save(store, secrets, body, hid)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.delete("/api/remote-hosts/{hid}", dependencies=[Depends(auth)])
    async def remote_hosts_del(hid: str):
        from . import remote_hosts
        remote_hosts.remove(store, secrets, hid)
        return {"ok": True}

    @app.post("/api/remote-hosts/{hid}/test", dependencies=[Depends(auth)])
    async def remote_hosts_test(hid: str):
        from . import remote_hosts
        h = remote_hosts.find(store, hid)
        if not h:
            raise HTTPException(404)
        try:
            return await remote_hosts.test(h, secrets.get(f"remote_host_{h['id']}"))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"连接失败：{type(e).__name__}: {str(e)[:200]}")

    @app.put("/api/update/config", dependencies=[Depends(auth)])
    async def update_config(body: dict):
        from . import updater
        c = updater.cfg(store)
        for k in updater.DEFAULT:
            if k in body:
                c[k] = int(body[k] or 22) if k == "port" else bool(body[k]) if k == "sudo" else str(body[k]).strip()
        store.kv_set("update_cfg", c)
        if body.get("password"):
            secrets.put(updater.SECRET, str(body["password"]))
        return {"config": c, "has_password": bool(secrets.get(updater.SECRET))}

    @app.post("/api/update/test", dependencies=[Depends(auth)])
    async def update_test():
        from . import updater
        try:
            return await updater.test(updater.cfg(store), secrets.get(updater.SECRET))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"连接失败：{type(e).__name__}: {str(e)[:200]}")

    @app.post("/api/update/start", dependencies=[Depends(auth)])
    async def update_start():
        from . import updater
        gh = await updater.github_latest()
        try:
            r = await updater.start(updater.cfg(store), secrets.get(updater.SECRET))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"启动更新失败：{type(e).__name__}: {str(e)[:200]}")
        job = {"started_at": r["started_at"], "from": os.environ.get("AIW_VERSION", "dev"),
               "target": (gh.get("image") or {}).get("sha", "")}
        store.kv_set("update_job", job)
        return job

    @app.get("/api/update/status", dependencies=[Depends(auth)])
    async def update_status():
        from . import updater
        try:
            st = await updater.status(updater.cfg(store), secrets.get(updater.SECRET))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"读取进度失败：{type(e).__name__}: {str(e)[:200]}")
        st["job"] = store.kv_get("update_job", None)
        st["current"] = os.environ.get("AIW_VERSION", "dev")
        return st

    # ------------------------------------------------------------- skills (composer "+" menu)
    @app.get("/api/machine_roles", dependencies=[Depends(auth)])   # aiw-roles-1
    async def machine_roles_get():
        from . import roles as _roles
        return _roles.show(sessions)

    @app.put("/api/machine_roles", dependencies=[Depends(auth)])
    async def machine_roles_put(body: dict = Body(...)):
        from . import roles as _roles
        c = _roles.cfg(store)
        for k in ("enabled", "exclude_local", "lan_to_local", "strict", "code_to_local"):
            if k in body:
                c[k] = bool(body[k])
        if "code_machine" in body:   # v3.9.55
            cmid = str(body.get("code_machine") or "")
            if cmid and not store.machine(cmid):
                raise HTTPException(404, "machine not found")
            c["code_machine"] = cmid
        for mid, r in (body.get("machines") or {}).items():
            if r in _roles.ROLES and store.machine(mid):
                c["machines"][mid] = r
        store.kv_set(_roles.KEY, c)
        return _roles.show(sessions)

    @app.get("/api/skills", dependencies=[Depends(auth)])
    async def get_skills():
        from agent_runtime import skills as _skills
        cur = store.kv_get("skills_updates", None) or {}
        if "packs" not in cur and not skillupd.lock.locked():   # v3.9.56: the first check marks the pack members
            asyncio.create_task(skillupd.check(github=False))
        return _skills.listing(store.kv_get("skills_custom", []) or [])

    @app.put("/api/skills/custom", dependencies=[Depends(auth)])
    async def put_custom_skills(body: list[dict]):
        prev = {c.get("id"): c for c in store.kv_get("skills_custom", []) or []}
        out = []
        for s_ in body:
            sid = re.sub(r"[^A-Za-z0-9_.-]", "-", str(s_.get("id") or "").strip())[:60]
            if not sid:
                raise HTTPException(400, "each skill needs an id")
            out.append({"id": sid, "title": str(s_.get("title") or sid)[:60], "desc": str(s_.get("desc") or "")[:200],
                        "path": str(s_.get("path") or f"~/.claude/skills/{sid}")[:300], "setup": str(s_.get("setup") or "")[:300],
                        "source": str(s_.get("source") or "")[:200], "machines": list(s_.get("machines") or [])[:20]})
            for k in ("rev", "rev_date", "self", "pack"):   # v3.9.51: kept by 检查更新, not sent back by the page
                if k in (prev.get(sid) or {}):
                    out[-1][k] = prev[sid][k]
        store.kv_set("skills_custom", out)
        return await get_skills()

    async def _skill_shell(mid: str, cmd: str, timeout: float) -> dict:
        import shlex
        r = await sessions.computer(mid).shell("bash -c " + shlex.quote(cmd), timeout=timeout)
        if not r.success and not r.result:
            raise RuntimeError(r.error or "shell failed")
        return r.result or {}

    async def _skill_wake(mid: str):
        if cloud.is_cloud(mid):
            await cloud.wake(mid)

    @app.post("/api/skills/install", dependencies=[Depends(auth)])
    async def install_skill(body: dict):
        """Install a skill package on every computer (npx skills add … into ~/.claude/skills)."""
        from . import skillsync
        try:
            pkg = skillsync.parse_source(body.get("source", ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        job = store.kv_get("skills_install_job", None) or {}
        if job and not job.get("done") and time.time() - job.get("started", 0) < 900:
            raise HTTPException(409, "上一个技能还在安装")
        ms = [m for m in store.machines() if not body.get("machines") or m["id"] in body["machines"]]
        if not ms:
            raise HTTPException(400, "还没有电脑")
        asyncio.create_task(_install_and_record(pkg, ms))
        await asyncio.sleep(0.05)
        return store.kv_get("skills_install_job", None)

    async def _install_and_record(pkg: str, ms: list[dict]) -> dict:
        """v3.9.51: install, then remember which GitHub commit was installed so 检查更新 can tell a newer one."""
        from . import skillsync, skillupdate as _su
        repo = _su.gh_repo(pkg)
        head = None
        if repo:
            try:
                head = await _su.gh_head(repo)
            except Exception:  # noqa: BLE001
                head = None
        job = await skillsync.install_all(pkg, ms, _skill_shell, _skill_wake, store.kv_get, store.kv_set)
        if head and any(m.get("state") == "ok" for m in (job.get("machines") or {}).values()):
            custom = store.kv_get("skills_custom", []) or []
            for c in custom:
                if c.get("source") == pkg:
                    c["rev"], c["rev_date"] = head["sha"][:12], head["date"]
            store.kv_set("skills_custom", custom)
        return job

    @app.get("/api/skills/install", dependencies=[Depends(auth)])
    async def install_skill_status():
        return store.kv_get("skills_install_job", None)

    @app.get("/api/skills/check", dependencies=[Depends(auth)])
    async def check_skills():
        """Which custom skills each running computer has (paused cloud computers are not woken)."""
        from . import skillsync
        ids = [s["id"] for s in store.kv_get("skills_custom", []) or []]
        out = {}

        async def one(m):
            mid = m["id"]
            if cloud.is_cloud(mid):
                try:
                    if (await cloud.state(mid)).get("state") != "running":
                        out[mid] = {"name": m.get("name") or mid, "offline": True}; return
                except Exception:  # noqa: BLE001
                    out[mid] = {"name": m.get("name") or mid, "offline": True}; return
            try:
                r = await asyncio.wait_for(_skill_shell(mid, skillsync.check_script(ids), 20), 25)
                has = [l[8:].strip() for l in (r.get("stdout") or "").splitlines() if l.startswith("AIW_HAS ")]
                out[mid] = {"name": m.get("name") or mid, "has": has}
            except Exception as e:  # noqa: BLE001
                out[mid] = {"name": m.get("name") or mid, "offline": True, "error": str(e)[:120]}
        await asyncio.gather(*(one(m) for m in store.machines()))
        return out

    # ------------------------------------------------------------- v3.9.51 技能检查更新 / 一键更新 / 自建同步
    async def _skill_online(mid: str) -> bool:
        if cloud.is_cloud(mid):
            try:
                return (await cloud.state(mid)).get("state") == "running"
            except Exception:  # noqa: BLE001
                return False
        return True

    async def _skill_read(mid: str, rel: str) -> bytes:
        r = await sessions.computer(mid).execute("files.read", {"path": rel, "binary": True}, observe=False, timeout=300)
        if not r.success:
            raise RuntimeError(r.error or "读取失败")
        res = r.result or {}
        data = base64.b64decode(res.get("content_b64") or "")
        if res.get("size") is not None and int(res["size"]) != len(data):
            raise RuntimeError("文件超过 40 MB，读不全")
        return data

    async def _skill_write(mid: str, rel: str, data: bytes) -> None:
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=".tgz") as f:
            f.write(data)
            tmp = f.name
        try:
            await _uploads.push_to_vm(sessions.computer(mid), tmp, rel, timeout=300)
        finally:
            os.unlink(tmp)

    async def _skill_install(pkg: str, ms: list[dict]) -> dict:
        return await _install_and_record(pkg, ms)

    from . import skillupdate as _skillupdate
    skillupd = _skillupdate.SkillUpdater(
        machines=store.machines, shell=_skill_shell, read_file=_skill_read, write_file=_skill_write,
        is_online=_skill_online, kv_get=store.kv_get, kv_set=store.kv_set,
        store_dir=os.path.join(os.path.dirname(os.path.realpath(settings.artifacts_dir)), "skills_store"),
        install=_skill_install)
    app.state.skillupd = skillupd

    @app.get("/api/skills/updates", dependencies=[Depends(auth)])
    async def skill_updates(refresh: int = 0):
        """检查更新: cached result, or a fresh check of every running computer (paused cloud ones are not woken)."""
        cur = store.kv_get("skills_updates", None)
        if cur and "packs" not in cur:   # v3.9.56: a check from before skill packs groups nothing
            cur = None
        if refresh or not cur:
            if skillupd.lock.locked():
                raise HTTPException(409, "正在更新技能，稍后再查")
            cur = await skillupd.check()
        return {**cur, "auto": _skillupdate.auto_cfg(store.kv_get), "job": store.kv_get("skills_update_job", None)}

    @app.post("/api/skills/update", dependencies=[Depends(auth)])
    async def skill_update(body: dict = Body(default={})):
        """一键更新 (ids omitted = everything that has an update / needs syncing)."""
        if skillupd.lock.locked():
            raise HTTPException(409, "上一次更新还没结束")
        ids = [str(i) for i in (body.get("ids") or [])] or None
        asyncio.create_task(skillupd.update(ids))
        await asyncio.sleep(0.05)
        return store.kv_get("skills_update_job", None)

    @app.delete("/api/skills/pack", dependencies=[Depends(auth)])
    async def skill_pack_delete(owner: str):
        """v3.9.56 删除整包: the pack's skills move to ~/.claude/.aiw-skill-backup/pack-<time>/ on each running computer."""
        if skillupd.lock.locked():
            raise HTTPException(409, "正在更新技能，稍后再删")
        try:
            r = await skillupd.remove_pack(owner)
        except ValueError as e:
            raise HTTPException(400, str(e))
        store.kv_set("skills_updates", None)
        return r

    @app.get("/api/skills/update", dependencies=[Depends(auth)])
    async def skill_update_status():
        return store.kv_get("skills_update_job", None)

    @app.put("/api/settings/skills_auto", dependencies=[Depends(auth)])
    async def skill_auto_put(body: dict = Body(...)):
        c = _skillupdate.auto_cfg(store.kv_get)
        for k in ("sync_self", "update_all"):
            if k in body:
                c[k] = bool(body[k])
        if "hours" in body:
            c["hours"] = min(48.0, max(0.5, float(body["hours"])))
        store.kv_set("skills_auto", c)
        return c

    # ------------------------------------------------------------- integrations (HTTP / OpenAPI / MCP)
    @app.get("/api/integrations", dependencies=[Depends(auth)])
    async def get_integrations():
        return {"http_tools": store.kv_get("http_tools", []) or [], "mcp_servers": store.kv_get("mcp_servers", []) or []}

    @app.put("/api/integrations", dependencies=[Depends(auth)])
    async def put_integrations(body: dict):
        if "http_tools" in body:
            for t in body["http_tools"]:
                if not t.get("name") or not t.get("url"):
                    raise HTTPException(400, "each http tool needs name and url")
            store.kv_set("http_tools", body["http_tools"])
        if "mcp_servers" in body:
            for m_ in body["mcp_servers"]:
                if not m_.get("name") or not m_.get("url"):
                    raise HTTPException(400, "each MCP server needs name and url")
            store.kv_set("mcp_servers", body["mcp_servers"])
        return await get_integrations()

    @app.post("/api/integrations/mcp/test", dependencies=[Depends(auth)])
    async def test_mcp(body: dict):
        """Connect to an MCP server (saved or not) and list its tools, so a preset or a typo shows up at once."""
        from .integrations import MCPClient
        url = str(body.get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "url must be http(s)")
        hdr = {str(k): secrets.expand(str(v)) for k, v in (body.get("headers") or {}).items()}
        try:
            tools = await asyncio.wait_for(MCPClient(secrets.expand(url), hdr).list_tools(), 25)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"MCP server did not answer: {type(e).__name__}: {str(e)[:200]}")
        return {"tools": [t.get("name") for t in tools]}

    @app.post("/api/integrations/openapi", dependencies=[Depends(auth)])
    async def import_openapi(body: OpenAPIIn):
        from .integrations import openapi_security, parse_spec
        spec = body.spec
        if isinstance(spec, str):   # v3.9.27: pasted JSON or YAML text
            try:
                spec = parse_spec(spec)
            except ValueError as e:
                raise HTTPException(400, str(e))
        if not spec and body.url:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
                r = await c.get(body.url)
                r.raise_for_status()
            try:
                spec = parse_spec(r.text)
            except ValueError:
                raise HTTPException(400, "OpenAPI 文档必须是 JSON 或 YAML")
        if not spec:
            raise HTTPException(400, "give url or spec")
        secret = ""
        if body.api_key:   # v3.9.27: the key goes to the vault, tools reference it as {{secret:openapi_<prefix>}}
            secret = "openapi_" + re.sub(r"[^A-Za-z0-9_\-]+", "_", body.prefix or "api")[:40]
            secrets.put(secret, body.api_key)
        new = openapi_to_tools(spec, body.base_url, body.headers, body.prefix, limit=max(1, min(body.limit or 40, 200)),
                               secret=secret)
        cur = [t for t in (store.kv_get("http_tools", []) or []) if t["name"] not in {n["name"] for n in new}]
        store.kv_set("http_tools", cur + new)
        return {"imported": len(new), "tools": [t["name"] for t in new], "security": openapi_security(spec)}

    @app.get("/api/integrations/tools", dependencies=[Depends(auth)])
    async def integration_tools():
        tools = await load_tools(store, secrets)
        return [{"name": k, "description": v[0]["description"][:200]} for k, v in tools.items()]

    # ------------------------------------------------------------- uploads (document workflow)
    @app.post("/api/uploads", dependencies=[Depends(auth)])
    async def upload(body: UploadIn):
        name = _uploads.clean_name(body.name)
        try:
            raw = base64.b64decode(body.content_b64)
        except ValueError:
            raise HTTPException(400, "bad base64")
        if len(raw) > _uploads.JSON_MAX_MB * _uploads.MB:
            raise HTTPException(413, f"max {_uploads.JSON_MAX_MB} MB here; send big files (videos) to /api/uploads/raw")
        local = _uploads.local_path(settings.artifacts_dir, name)
        with open(local, "wb") as f:
            f.write(raw)
        return await _upload_done(name, local, len(raw), body.machine_id, body.local_only, body.thread_id, body.task_id)

    # the + sheet's photos / videos / files: the body IS the file (no base64), streamed to disk
    @app.post("/api/uploads/raw", dependencies=[Depends(auth)])
    async def upload_raw(request: Request, name: str, machine_id: str = "ai-linux-001", local_only: bool = False,
                         thread_id: Optional[str] = None, task_id: Optional[str] = None):
        name = _uploads.clean_name(name)
        cap = _uploads.RAW_MAX_MB * _uploads.MB
        local = _uploads.local_path(settings.artifacts_dir, name)
        size = 0
        try:
            with open(local, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > cap:
                        raise HTTPException(413, f"max {_uploads.RAW_MAX_MB} MB")
                    f.write(chunk)
        except BaseException:
            try:
                os.remove(local)
            except OSError:
                pass
            raise
        if not size:
            os.remove(local)
            raise HTTPException(400, "empty file")
        return await _upload_done(name, local, size, machine_id, local_only, thread_id, task_id)

    async def _upload_done(name: str, local: str, size: int, machine_id: str, local_only: bool,
                           thread_id: Optional[str] = None, task_id: Optional[str] = None) -> dict:
        name, local = _uploads.fix_kind(name, local)   # v3.9.52: a .mov sent as photo-<ts>.jpg is stored as .mov
        kind = "video" if name.lower().endswith(_uploads.VIDEO_EXT) else ""
        # 3.8.5: every upload stays on the API host and is recorded, so any later run on any computer gets it
        rec = _uploads.record(store, name, local, size, kind, thread_id or None, task_id or None,
                              machine_id=None if local_only else machine_id)
        if local_only:
            return {"name": name, "size": size, "vm_path": None, "artifact": local, "kind": kind, "upload_id": rec["id"]}
        if cloud.is_cloud(machine_id):
            try:
                await cloud.wake(machine_id)
            except CloudError as e:
                raise HTTPException(503, str(e))
        try:
            await _uploads.push_to_vm(sessions.computer(machine_id), local, f"uploads/{name}")
        except _uploads.PushError as e:
            raise HTTPException(502, f"VM upload failed: {e}")
        return {"name": name, "size": size, "vm_path": f"~/workspace/uploads/{name}", "artifact": local, "kind": kind,
                "upload_id": rec["id"]}

    # ------------------------------------------------------------- machines
    @app.get("/api/machines", dependencies=[Depends(auth)])
    async def machines():
        from . import machine_fallback as _mf
        d = _mf.configured_default(store, settings)
        return [{**m, "is_default": m["id"] == d} for m in store.machines()]

    @app.get("/api/default_machine", dependencies=[Depends(auth)])
    async def default_machine_get():
        """v4.0.21: the computer a request without one (or with a gone / offline one) goes to."""
        from . import machine_fallback as _mf
        d = _mf.configured_default(store, settings)
        return {"machine_id": d, "name": _mf.name_of(store, d) if d else None, "set": bool(store.kv_get(_mf.KEY, None))}

    @app.put("/api/default_machine", dependencies=[Depends(auth)])
    async def default_machine_put(body: dict = Body(...)):
        from . import machine_fallback as _mf
        mid = str((body or {}).get("machine_id") or "").strip() or None
        try:
            _mf.set_default(store, mid)
        except KeyError:
            raise HTTPException(404, "no such computer")
        return await default_machine_get()

    @app.post("/api/machines/{mid}/handover", dependencies=[Depends(auth)])
    async def machine_handover(mid: str, body: dict = Body(...)):
        """v4.0.21 「把任务交给…」: rebind everything bound to computer `mid` (queued tasks, routines, automations,
        price watches, check-ins, webhooks, engine chats / defaults, 小红书, roles, the default computer) to body.to.
        body.restart_interrupted=true also restarts its interrupted runs on the target (as continuations)."""
        from . import machine_fallback as _mf
        to = str((body or {}).get("to") or "").strip()
        if not to:
            raise HTTPException(400, "to is required")
        if not store.machine(to):
            raise HTTPException(404, "target computer not found")
        if to == mid:
            raise HTTPException(400, "不能交给同一台电脑")
        try:
            return await _mf.handover(sessions, mid, to, settings, restart_interrupted=bool((body or {}).get("restart_interrupted")))
        except KeyError:
            raise HTTPException(404, "target computer not found")
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.put("/api/machines/{mid}/name", dependencies=[Depends(auth)])
    async def rename_machine(mid: str, body: dict):
        """Rename a computer for web and iOS alike. An empty name goes back to the default (云电脑 N / configured name)."""
        raw = (body or {}).get("name")
        if raw is not None and not isinstance(raw, str):
            raise HTTPException(400, "name must be a string")
        name = " ".join((raw or "").split())
        if len(name) > 32:
            raise HTTPException(400, "名称最多 32 个字")
        if any(ord(ch) < 32 for ch in (raw or "") if ch not in " \t\n"):
            raise HTTPException(400, "名称里有不能用的字符")
        m = store.rename_machine(mid, name)
        if not m:
            raise HTTPException(404, "no such computer")
        return m

    @app.get("/api/machines/{mid}", dependencies=[Depends(auth)])
    async def machine(mid: str):
        m = store.machine(mid)
        if not m:
            raise HTTPException(404)
        out = {**m}
        if cloud.is_cloud(mid):
            try:
                st = await cloud.state(mid)
            except Exception as e:  # noqa: BLE001
                st = {"state": "unknown", "error": str(e)[:200]}
            e = cloud.entry(mid) or {}
            out["vm"], out["cloud"] = st, {k: e.get(k) for k in ("provider", "status", "error", "remote_id")}
            if e.get("status") != "ready":
                out["agent"] = {"ok": False, "error": f"云电脑{ {'adding': '添加中', 'creating': '创建中', 'installing': '安装中', 'error': '安装失败'}.get(e.get('status'), e.get('status')) }"}
                return out
            if st.get("state") != "running":
                # paused: don't poke it (a probe would only fail); the next task or 开机 wakes it
                out["agent"] = {"ok": False, "paused": True, "error": "已自动暂停，任务开始时自动唤醒"}
                return out
        if vm_runtime and not cloud.is_cloud(mid):
            try:
                st = await vm_runtime.status(mid)
                store.set_machine_status(mid, st.state.value, st.ip)
                await _follow_pve_ip(mid, st.ip)
                out["vm"] = st.model_dump()
            except Exception as e:  # noqa: BLE001
                out["vm_error"] = str(e)
        out["agent"] = {"ok": False, "error": "no response"}
        for attempt in range(2):  # one retry: a single slow/reconnecting probe is not "offline"
            try:
                h = await asyncio.wait_for(sessions.computer(mid).health(), 8)
                out["agent"] = h.result if h.success else {"ok": False, "error": h.error}
                if h.success and isinstance(h.result, dict):
                    browseros.note_health(store, mid, h.result)
            except Exception as e:  # noqa: BLE001
                out["agent"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if out["agent"].get("ok"):
                break
        return out

    def _need_vm():
        if not vm_runtime:
            raise HTTPException(503, "VM runtime not configured (set PVE_HOST/PVE_TOKEN_ID/PVE_TOKEN_SECRET)")

    for op in ("start", "stop", "restart"):
        async def _vm(mid: str, _op=op):
            if cloud.is_cloud(mid):
                if sessions.busy_session(mid) and _op != "start":
                    raise HTTPException(409, "stop the running agent session first")
                try:
                    await cloud.power(mid, _op)
                except (CloudError, httpx.HTTPError) as e:
                    raise HTTPException(502, str(e))
                return {"ok": True, "cloud": True, "op": _op}
            _need_vm()
            if sessions.busy_session(mid) and _op != "start":
                raise HTTPException(409, "stop the running agent session first")
            return await getattr(vm_runtime, _op)(mid)
        app.post(f"/api/machines/{{mid}}/{op}", dependencies=[Depends(auth)])(_vm)


    @app.post("/api/machines/{mid}/snapshot", dependencies=[Depends(auth)])
    async def snapshot(mid: str, body: Snap):
        if cloud.is_cloud(mid):
            try:
                return await cloud.client(mid).snapshot(cloud.entry(mid)["remote_id"], body.name)
            except CloudError as e:
                raise HTTPException(502, str(e))
        _need_vm()
        return await vm_runtime.snapshot(mid, body.name)

    @app.post("/api/machines/{mid}/restore", dependencies=[Depends(auth)])
    async def restore(mid: str, body: Snap):
        _need_vm()
        if sessions.busy_session(mid):
            raise HTTPException(409, "stop the running agent session first")
        return await vm_runtime.restore(mid, body.name)

    @app.get("/api/machines/{mid}/screenshot", dependencies=[Depends(auth)])
    async def screenshot(mid: str):
        r = await sessions.computer(mid).screenshot()
        if not r.success:
            raise HTTPException(502, r.error)
        return Response(base64.b64decode(r.screenshot), media_type="image/png")

    @app.post("/api/machines/{mid}/terminal", dependencies=[Depends(auth)])
    async def machine_terminal(mid: str, body: dict):
        """Interactive remote terminal command execution (InstaBox control-plane /exec for cloud VMs,
        vm-agent shell.exec for local VMs), preserving working directory across commands."""
        if not store.machine(mid):
            raise HTTPException(404, "no such computer")
        cmd = str((body or {}).get("command") or "")
        if not cmd.strip():
            raise HTTPException(400, "请输入命令")
        cwd = str((body or {}).get("cwd") or "").strip()
        try:
            timeout = max(5, min(180, int((body or {}).get("timeout") or 60)))
        except (TypeError, ValueError):
            timeout = 60
        if cloud.is_cloud(mid):
            try:
                return await cloud.exec_cmd(mid, cmd, cwd=cwd, timeout=timeout)
            except (CloudError, httpx.HTTPError) as e:
                raise HTTPException(502, str(e))
        import secrets as _sec, shlex
        tok = _sec.token_hex(6)
        marker = f"__AIW_CWD_{tok}__:"
        prefix = f"if [ -d {shlex.quote(cwd)} ]; then cd {shlex.quote(cwd)}; fi\n" if cwd else ""
        wrapped = (f"{prefix}{cmd}\n"
                   f"__aiw_ec=$?\n"
                   f"printf '\\n{marker}%s\\n' \"$PWD\"\n"
                   f"exit $__aiw_ec\n")
        r = await sessions.computer(mid).execute("shell.exec", {"command": wrapped, "timeout": timeout}, timeout=timeout + 8)
        if not r.success and not isinstance(r.result, dict):
            raise HTTPException(502, (r.error or "命令执行失败")[:300])
        res = r.result if isinstance(r.result, dict) else {}
        stdout = str(res.get("stdout") or "")
        stderr = str(res.get("stderr") or "")
        if not stderr and not r.success and r.error:
            stderr = str(r.error)
        new_cwd = cwd
        if marker in stdout:
            head, tail = stdout.rsplit(marker, 1)
            new_cwd = tail.splitlines()[0].strip() if tail else cwd
            stdout = head[:-1] if head.endswith("\n") else head
        code = res.get("returncode")
        if code is None:
            code = res.get("exit_code", 0 if r.success else 1)
        return {"ok": True, "stdout": stdout, "stderr": stderr, "exit_code": int(code),
                "cwd": new_cwd, "via": "agent"}

    @app.get("/api/machines/{mid}/desktop", dependencies=[Depends(auth)])
    async def desktop(mid: str, view_only: bool = True, wake: bool = False):
        if not store.machine(mid):
            raise HTTPException(404)
        if cloud.is_cloud(mid):
            # InstaBox's own viewer: a short-lived link, view-only enforced by its server
            try:
                st = await cloud.state(mid)
                if st.get("state") != "running" and wake:   # 3.8.6: iOS 电脑 › 查看 opens a sleeping one too
                    await cloud.wake(mid)
                    st = await cloud.state(mid)
                if st.get("state") != "running":
                    return {"novnc_url": None, "paused": True, "external": True}
                return {"novnc_url": await cloud.desktop_url(mid, view_only), "external": True}
            except CloudError as e:
                raise HTTPException(502, str(e))
        # 3.8.7: our own viewer on noVNC's RFB API (desktop_view.py): it puts the token on the websocket, answers
        # credentialsrequired with the password, and shows styled notes instead of vnc.html's bare form
        return {"novnc_url": desktop_view.view_url(mid, view_only, os.environ.get("AIW_VNC_PASSWORD", "")),
                "ws_path": f"/ws/desktop/{mid}"}

    # noVNC static files are served by the VM's websockify (--web); proxy them so the browser only ever talks to
    # this API. 3.8.7: noVNC's own css/js/images need no token (iOS loads them from an iframe that has no cookie,
    # every one was a 401 and vnc.html showed its bare credentials form); pages do, and set the aiw_token cookie.
    @app.get("/desktop/{mid}/{path:path}")
    async def desktop_static(mid: str, path: str, request: Request):
        m = store.machine(mid)
        if not m:
            raise HTTPException(404)
        h = request.headers.get("Authorization", "")
        qtok = request.query_params.get("token")
        tok = h[7:] if h.startswith("Bearer ") else request.cookies.get("aiw_token") or qtok
        authed = _ok(tok)
        if not authed and not desktop_view.public_asset(path):
            raise HTTPException(401, "unauthorized")

        def _cookie(resp):
            if qtok and _ok(qtok) and request.cookies.get("aiw_token") != qtok:
                resp.set_cookie("aiw_token", qtok, path="/", samesite="lax", secure=request.url.scheme == "https")
            return resp
        if path == desktop_view.VIEW_PAGE:
            return _cookie(Response(desktop_view.VIEW_HTML, media_type="text/html; charset=utf-8",
                                    headers={"Cache-Control": "no-store"}))
        if not m.get("desktop_endpoint"):
            raise HTTPException(404, "this computer has no desktop")
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.get(f"{m['desktop_endpoint']}/{path}")
        except httpx.HTTPError as e:
            raise HTTPException(502, f"desktop not reachable: {type(e).__name__}")
        hdr = {"Cache-Control": "public, max-age=3600"} if r.status_code == 200 and desktop_view.public_asset(path) else {}
        return _cookie(Response(r.content, status_code=r.status_code, headers=hdr,
                                media_type=r.headers.get("content-type", "application/octet-stream")))

    @app.websocket("/ws/desktop/{mid}")
    async def ws_desktop(ws: WebSocket, mid: str):
        m = store.machine(mid)
        if not _ok(ws_token(ws)) or not m:
            await ws.close(code=4401); return
        await ws.accept(subprotocol="binary" if "binary" in ws.scope.get("subprotocols", []) else None)
        upstream_url = m["desktop_endpoint"].replace("http", "ws", 1) + "/websockify"
        try:
            async with ws_connect(upstream_url, subprotocols=["binary"], max_size=None) as up:
                async def c2u():
                    while True:
                        msg = await ws.receive()
                        if msg["type"] == "websocket.disconnect":
                            break
                        await up.send(msg.get("bytes") or msg.get("text"))

                async def u2c():
                    async for data in up:
                        if isinstance(data, bytes):
                            await ws.send_bytes(data)
                        else:
                            await ws.send_text(data)
                done, pending = await asyncio.wait([asyncio.create_task(c2u()), asyncio.create_task(u2c())],
                                                   return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
        except Exception as e:  # noqa: BLE001
            log.warning("desktop proxy %s: %s", mid, e)
        finally:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------- session stream
    @app.websocket("/ws/session/{sid}")
    async def ws_session(ws: WebSocket, sid: str):
        if not _ok(ws_token(ws)):
            await ws.close(code=4401); return
        await ws.accept()
        srow = store.session(sid) or {}
        for ev in store.events(sid, limit=5000):  # replay history first
            await ws.send_json({"kind": "event", "task_id": srow.get("task_id"), **ev})
        live = sessions.live.get(sid)
        if not live:
            await ws.close(); return
        live.subscribers.add(ws)
        try:
            while True:
                msg = await ws.receive_json()  # accepts control ops from the console too
                op = msg.get("op")
                if op in ("pause", "resume", "stop", "takeover"):
                    await sessions.control(sid, op)
                elif op == "confirm":
                    sessions.answer_confirm(sid, bool(msg.get("approve")), *((msg["scope"],) if msg.get("scope") else ()))
                elif op == "answer":
                    sessions.answer_question(sid, str(msg.get("text") or ""))
        except WebSocketDisconnect:
            pass
        finally:
            live.subscribers.discard(ws)

    # ------------------------------------------------------------- artifacts + web console
    def _artifact_path(path: str) -> str:
        real = os.path.realpath(path)
        if not real.startswith(os.path.realpath(settings.artifacts_dir) + os.sep) or not os.path.isfile(real):
            raise HTTPException(404)
        return real

    from . import office_preview as _office
    office = _office.OfficePreview(settings.artifacts_dir, sessions, store)
    app.state.office_preview = office

    @app.get("/api/artifacts/preview", dependencies=[Depends(auth)])
    async def artifact_preview(path: str):
        """v3.9.2: an Office document as PDF (LibreOffice on this host or on a computer), cached by md5 + mtime."""
        real = _artifact_path(path)
        try:
            pdf = await office.pdf(real)
        except _office.PreviewError as e:
            return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
        name = os.path.splitext(os.path.basename(real))[0] + ".pdf"
        return FileResponse(pdf, media_type="application/pdf", headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}", "Cache-Control": "private, max-age=3600"})

    @app.get("/api/artifacts", dependencies=[Depends(auth)])
    async def artifact(path: str, download: bool = False, member: str = "", images: bool = False):
        real = os.path.realpath(path)
        if not real.startswith(os.path.realpath(settings.artifacts_dir) + os.sep) or not os.path.exists(real):
            raise HTTPException(404)
        if (images or member) and real.lower().endswith(".zip"):
            # a zip of screenshots is unreadable on a phone: list its pictures, and serve one so the chat can show it
            import mimetypes
            import zipfile
            from fastapi.responses import Response
            try:
                with zipfile.ZipFile(real) as z:
                    pics = [i for i in z.infolist() if not i.is_dir() and "__MACOSX" not in i.filename
                            and re.search(r"\.(png|jpe?g|webp|gif)$", i.filename, re.I) and i.file_size <= 20 * 1024 * 1024][:24]
                    if images:
                        return [{"name": i.filename, "size": i.file_size} for i in pics]
                    hit = next((i for i in pics if i.filename == member), None)
                    if not hit:
                        raise HTTPException(404)
                    disp = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(os.path.basename(member))}"} if download else {}
                    return Response(z.read(hit), media_type=mimetypes.guess_type(member)[0] or "image/png",
                                    headers={"Cache-Control": "private, max-age=86400", **disp})
            except zipfile.BadZipFile:
                return [] if images else Response(status_code=404)
        # v3.9.53: an uploaded iPhone .mov plays in the chat: Chrome plays H.264 QuickTime only when it is labelled mp4
        mt = "video/mp4" if not download and real.lower().endswith((".mov", ".m4v")) else None
        return FileResponse(real, filename=os.path.basename(real) if download else None, media_type=mt)

    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket):
        """Console-wide stream: notifications, task status, plans (drives lists, badges, and iOS direct push)."""
        if not _ok(ws_token(ws)):
            await ws.close(code=4401); return
        await ws.accept()
        client_kind = str(ws.query_params.get("client") or "").strip().lower()
        notifier.register(ws, client_kind)
        try:
            # Offline catch-up for iOS app on reconnect: stream missed unread notifications created after `after`
            raw_after = str(ws.query_params.get("after") or "").strip()
            if raw_after:
                try:
                    after_ts = float(raw_after)
                except ValueError:
                    after_ts = 0.0
                if after_ts > 0:
                    for n in notifier.missed_since(after_ts, limit=20):
                        await ws.send_json({"kind": "notification", "notification": n, "catchup": True})
            while True:
                txt = await ws.receive_text()
                if txt and "ping" in txt:
                    try:
                        await ws.send_json({"kind": "pong"})
                    except Exception:  # noqa: BLE001
                        break
        except WebSocketDisconnect:
            pass
        finally:
            notifier.unregister(ws)

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    if os.path.isdir(settings.web_dir):
        @app.middleware("http")
        async def no_stale_web(request: Request, call_next):
            resp = await call_next(request)
            p = request.url.path
            if not p.startswith("/api") and (p == "/" or p.endswith((".js", ".css", ".html"))):
                resp.headers["Cache-Control"] = "no-cache"  # always revalidate so updates show up at once
            return resp

        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app


app = build_app() if os.environ.get("AIW_NO_AUTOAPP") != "1" else None
