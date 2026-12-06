"""v4.0.22 手机定时操作 + 演示学习 (scheduled iPhone control, procedures taught by demonstration).

Built on the existing pieces, no new section:
  schedules   例程 routines whose machine_id is an iPhone target (iphone:<device>, phone_target.is_phone). The scheduler
              fires them like any routine; before the task starts the phone is checked here (check_phone): ui.control
              on and the phone known, and its lock state (ui_lock_state: the phone wakes the screen and, without a
              passcode, swipes the lock screen away; v4.0.22 with 自动解锁 on in the iOS app, ui_unlock asks it to type the
              passcode kept in its own Keychain). A phone still locked fails fast: 「手机已锁屏，无法执行」 as the
              routine's result, a push, nothing queued for hours. When the routine's agent task ends, the final screen
              is captured and posted with the result (on_task_event).
  procedures  自动化 recipes whose plan is phone steps (phone_steps.py): replayed by PhoneReplayer through the device
              bridge with zero model calls; a broken step gets the existing one-step repair with the current AX tree;
              a repaired run is saved as the next version. A successful iPhone task's 设为自动化 gives phone steps
              (automation.extract_recipe → phone_steps.plan_from_events). Steps can also be written by hand
              (POST /api/phone/automations) or learned from a demonstration:
  演示学习     the iOS app's 「录制操作」 (ReplayKit broadcast extension apps/ios/Broadcast: downscaled keyframes on change)
              + the app sampling the frontmost app's AX tree every ~0.5-1 s, uploaded to /api/phone/recordings/{id}/frames;
              or a screen recording video from Photos (/api/phone/recordings/video, ffmpeg keyframes). /plan asks the
              vision model once (contact sheet of the keyframes + the AX timeline) for a draft step list the user
              reviews / edits, then /save makes it a recipe + routine.

Endpoints
  GET  /api/phone/apps                         known app name -> bundle id
  POST /api/phone/check {machine_id?, wake?}   phone ready? {ok, locked, error}
  GET  /api/phone/automations                  automations whose recipe is phone steps
  POST /api/phone/automations {name, plan, schedule?, machine_id?}      (schedule '' / none = no routine)
  PUT  /api/phone/automations/{id} {plan?, name?, schedule?}           a new plan is the next version
  POST /api/phone/recordings {name?, machine_id?}                     -> {id}
  POST /api/phone/recordings/{id}/frames {snapshots: [{t, bundle_id?, tree?, jpeg_b64?}]}
  POST /api/phone/recordings/video?name=…      the video itself as the request body -> {id, frames}
  GET  /api/phone/recordings/{id}
  POST /api/phone/recordings/{id}/plan         -> {steps, name, source: model|heuristic}
  POST /api/phone/recordings/{id}/save {name, plan, schedule?, machine_id?}
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
from types import SimpleNamespace
from typing import Optional

from fastapi import Request   # module level: endpoint annotations are strings (from __future__ import annotations)

from . import automation_steps as ST
from . import phone_steps as PS
from . import phone_target as _pt

log = logging.getLogger("aiw.phone_schedule")

LOCK_HELP = ("需要手机在凌晨等无人时可用：① 设置 › 面容 ID 与密码 关闭锁屏密码（或用不需要密码的设备），"
             "或 ② 设置 › 显示与亮度 › 自动锁定 设为「永不」并插着充电，"
             "或 ③ 在 aiw App › 设置 › 📱 手机自动化 / 例程 › 自动解锁与后台保活（或对话页右上角「＋」› 例程 › 📱 手机自动化）开启自动解锁（只支持 4/6 位数字密码，密码只存在这台手机的钥匙串里；"
             "手机重启后要先手动解锁一次）；aiw App 要在后台运行（设备能力 › 控制 iPhone 界面 打开，保活开启）。")
MAX_FRAMES = 40
MAX_SNAPS = 400


def artifacts_dir(sessions) -> str:
    st = getattr(sessions, "settings", None)
    d = getattr(st, "artifacts_dir", None) or os.environ.get("AIW_ARTIFACTS") or os.path.join("workspace", "artifacts")
    return str(d)


def hub_of(store, hub=None):
    if hub is not None:
        return hub
    from . import device_bridge
    return device_bridge.existing_hub(store)


# ------------------------------------------------------------------ is the phone ready?
async def check_phone(store, machine_id: str, hub=None, wake: bool = True, unlock: bool = True) -> dict:
    """{ok, locked, error, driver}. Fails fast on: not a phone / switch off / unknown phone / offline / locked.
    Unknown lock state (an older aiw App without ui_lock_state) does not block the run.
    v4.0.22: a locked phone whose 自动解锁 is on (the user turned it on in the iOS app and saved the passcode there) is
    asked to unlock itself once (ui_unlock, no secret in the request); unlock=False only reports."""
    if not _pt.is_phone(machine_id):
        return {"ok": False, "error": "不是 iPhone 目标"}
    err = _pt.check(store, machine_id, hub_of(store, hub))
    if err:
        return {"ok": False, "error": err}
    h = hub_of(store, hub)
    if h is None:
        return {"ok": False, "error": "设备桥没有启动"}
    drv = PS.PhoneDriver(h, _pt.device_of(machine_id))
    st = await drv.lock_state(wake=wake)
    if st.get("offline"):
        return {"ok": False, "error": "手机不在线：aiw App 没有连接服务器（需要在后台保活运行）", "driver": drv, "offline": True}
    if st.get("locked") is True:
        au = auto_unlock_state(h, _pt.device_of(machine_id), st)
        if not (unlock and au.get("enabled")):
            err = PS.LOCKED_TEXT
            if au.get("status") == "needs_first_unlock":
                err += "（自动解锁已开启，但手机重启后还没有手动解锁过一次）"
            elif au.get("status") == "paused":
                err += "（自动解锁已暂停：上次输入后仍是锁屏，请在 aiw App 里重新保存密码）"
            return {"ok": False, "locked": True, "error": err, "driver": drv, "lock": st, "auto_unlock": au}
        # v4.0.22 自动解锁: one request per run; the phone decides and types, the passcode never comes here
        u = await drv.unlock()
        log.info("phone auto-unlock: unlocked=%s reason=%s typed=%s diag=%s", u.get("unlocked"), u.get("reason"), u.get("typed"),
                 u.get("diag") or "")
        if u.get("unlocked"):
            st2 = await drv.lock_state(wake=False)
            if st2.get("locked") is not True:
                return {"ok": True, "locked": False, "driver": drv, "lock": st2, "unlocked": True, "auto_unlock": au}
            u = {**u, "unlocked": False, "error": "手机报告已解锁，但复查仍是锁屏"}
        err = PS.LOCKED_TEXT + "：自动解锁没有成功（" + (u.get("error") or u.get("reason") or "原因不明") + "）"
        return {"ok": False, "locked": True, "error": err, "driver": drv, "lock": st, "auto_unlock": au,
                "unlock": {k: u.get(k) for k in ("reason", "typed", "error", "diag")}}
    return {"ok": True, "locked": st.get("locked"), "driver": drv, "lock": st}


def auto_unlock_state(hub, device_id: str, lock: Optional[dict] = None) -> dict:
    """v4.0.22: what the phone said about 自动解锁 (status only: enabled / status code / text, never a secret). From the
    lock-state answer first, else the device's hello features."""
    au = (lock or {}).get("auto_unlock")
    if not isinstance(au, dict):
        au = {}
        with contextlib.suppress(Exception):
            on = (getattr(hub, "online", {}) or {}).get(device_id) or {}
            feats = on.get("features") or next((d.get("features") or {} for d in hub.known()
                                                if d.get("id") == device_id), {})
            au = feats.get("auto_unlock") or {}
    return {"enabled": bool(au.get("enabled")), "status": str(au.get("status") or "off"), "text": str(au.get("text") or "")}


async def save_shot(drv: PS.PhoneDriver, sessions, name: str) -> Optional[str]:
    """The phone's screen now -> artifacts/phone/<name>.jpg (None when the phone does not answer)."""
    with contextlib.suppress(Exception):
        shot = await drv.screenshot()
        if shot and shot.get("jpeg_b64"):
            d = os.path.join(artifacts_dir(sessions), "phone")
            os.makedirs(d, exist_ok=True)
            p = os.path.abspath(os.path.join(d, re.sub(r"[^\w.-]", "_", name) + ".jpg"))
            with open(p, "wb") as f:
                f.write(base64.b64decode(shot["jpeg_b64"]))
            return p
    return None


# ------------------------------------------------------------------ one result for a routine run
async def record_result(store, sessions, notifier, chat, r: dict, title: str, ok: bool, text: str,
                        files: Optional[list] = None, task_id: Optional[str] = None) -> dict:
    """A run that did not go through an agent task: a finished task row in the routine's thread, the push, the chat
    result (with the final screenshot)."""
    tid = r.get("thread_id")
    if not tid or not store.thread(tid):
        mid = r.get("machine_id") or ""
        tid = _pt.ensure_phone_thread(store, mid) if _pt.is_phone(mid) else store.create_thread(f"⏰ {r.get('name')}")["id"]
    task_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
    status = "succeeded" if ok else "failed"
    store.create_task({"id": task_id, "prompt": r.get("prompt") or title, "machine_id": r.get("machine_id") or "",
                       "status": status, "thread_id": tid, "source": "routine"})
    store.update_task(task_id, status, text)
    files = [p for p in (files or []) if p]
    if files:
        store.kv_set(f"phone_shot:{task_id}", files)
    if r.get("id"):
        store.update("routines", r["id"], last_task_id=task_id, thread_id=tid)
    with contextlib.suppress(Exception):
        if notifier is not None:
            await notifier.notify("done" if ok else "failed", title, text[:300], task_id=task_id, thread_id=tid)
    with contextlib.suppress(Exception):
        if chat is not None and os.environ.get("AIW_ROUTINE_TO_CHAT", "1") != "0":
            await chat.post_routine_result(SimpleNamespace(id=task_id, thread_id=tid, prompt=r.get("prompt") or "",
                                                           source="routine"),
                                           {"status": status, "result": text, "files": files})
    with contextlib.suppress(Exception):
        await sessions._event_all({"kind": "task", "task": store.task(task_id)})
    return {"task": store.task(task_id), "thread_id": tid, "direct": True, "queued": False, "session_id": None,
            "ok": ok, "files": files}


# ------------------------------------------------------------------ scheduler hook: a routine aimed at the iPhone
async def before_phone_routine(scheduler, r: dict) -> Optional[dict]:
    """Called by Scheduler.fire_routine for a phone routine that runs as an agent task. None = go ahead; a dict = the
    run already ended here (phone locked / offline / not usable), with its result recorded and pushed."""
    store = scheduler.store
    from . import phone_safety as _psf   # v4.0.23: a routine aimed at a bank / payment app never runs (nor unlocks)
    refused = _psf.routine_refusal(store, r)
    if refused:
        chat = getattr(getattr(scheduler, "automation", None), "chat", None)
        res = await record_result(store, scheduler.sessions, scheduler.notifier, chat, r,
                                  f"手机定时操作没执行：{r.get('name')}", False, f"⛔ {refused}")
        return {**res, "phone_error": refused, "refused": True}
    chk = await check_phone(store, r.get("machine_id") or "")
    if chk.get("ok"):
        store.kv_set("phone_routine_ok:" + (r.get("id") or ""), time.time())
        return None
    chat = getattr(getattr(scheduler, "automation", None), "chat", None)
    msg = chk["error"] + ("。" + LOCK_HELP if chk.get("locked") or chk.get("offline") else "")
    res = await record_result(store, scheduler.sessions, scheduler.notifier, chat, r,
                              f"手机定时操作没执行：{r.get('name')}", False, f"❌ {msg}")
    return {**res, "phone_error": chk["error"], "locked": bool(chk.get("locked"))}


# ------------------------------------------------------------------ automation hook: a phone recipe
async def fire_recipe(auto, a: dict, r: dict) -> Optional[dict]:
    """Automation.fire for a recipe made of phone steps. Replays on the phone with no model; one-step repair; a
    repaired run is saved as the next version; the final screen goes with the result. A replay that cannot be
    repaired hands the job to an iPhone agent task with the error (AIW_PHONE_AGENT_FALLBACK=0: just report it)."""
    store, sessions = auto.store, auto.sessions
    rec = a.get("recipe") or {}
    plan = ST.plan_of(rec)
    mid = r.get("machine_id") or a.get("machine_id") or rec.get("machine_id") or ""
    if not _pt.is_phone(mid):
        pid = _pt.pick_phone(store)
        if not pid:
            return await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机定时操作没执行：{a.get('name')}",
                                       False, "❌ 没有可用的 iPhone：在 iPhone 上打开 aiw App 并在 设置 › 设备能力 打开「控制 iPhone 界面」")
        mid = pid
    name = a.get("name") or rec.get("name") or "手机自动化"
    from . import phone_safety as _psf   # v4.0.23 安全限制: checked before the phone (no 自动解锁 for a denied app)
    refused = _psf.plan_refusal(store, plan, name) or _psf.routine_refusal(store, {"prompt": r.get("prompt") or "",
                                                                                   "name": name})
    if refused:
        return {**await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机自动化没执行：{name}", False,
                                      f"⛔ {refused}"), "phone_error": refused, "refused": True}
    chk = await check_phone(store, mid)
    if not chk.get("ok"):
        msg = chk["error"] + ("。" + LOCK_HELP if chk.get("locked") or chk.get("offline") else "")
        return {**await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机定时操作没执行：{name}", False,
                                      f"❌ {msg}"), "phone_error": chk["error"], "locked": bool(chk.get("locked"))}
    drv: PS.PhoneDriver = chk["driver"]
    secret_vals = auto.vault_values(a)
    vals = {**{k: str(v) for k, v in (rec.get("inputs") or {}).items()}, **secret_vals}
    rp = PS.PhoneReplayer(drv, vals, secret_vals, llm=auto.llm, name=name)
    try:
        out = await rp.run(plan)
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "plan": plan, "changes": [], "failed_step": 1, "error": f"{type(e).__name__}: {e}",
               "attempts": 0, "outputs": []}
    auto.last_replay = {"result": out, "prompts": list(rp.prompts)}
    store.update("automations", a["id"], uses=int(a.get("uses") or 0) + 1, last_used=time.time())
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    shot = await save_shot(drv, sessions, task_id)
    if not out.get("ok") and _psf.is_refusal(out.get("error")):   # refused mid-run: no repair, no agent fallback
        return {**await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机自动化已停止：{name}", False,
                                      f"⛔ {name}：第 {out.get('failed_step') or 1} 步 {str(out.get('error'))[:300]}",
                                      [], task_id), "refused": True}
    if not out.get("ok"):
        n = int(out.get("failed_step") or 1)
        cur = ST.plan_of({"plan": out.get("plan")}) or plan
        idx = min(len(cur) - 1, max(0, n - 1 + sum(len(c["new"]) - 1 for c in out.get("changes") or []))) if cur else 0
        what = ST.describe(cur[idx]) if cur else ""
        err = str(out.get("error") or "")[-400:]
        tried = f"自动修复试了 {out['attempts']} 次没有成功。" if out.get("attempts") else ""
        if os.environ.get("AIW_PHONE_AGENT_FALLBACK", "1") != "0":
            prompt = (r.get("prompt") or ST.describe(plan[0])) + \
                f"\n\n直接重放刚刚失败了（第 {n} 步：{what}）：{err}\n{tried}在 iPhone 上看当前界面把任务做完；做完后调用 make_automation 更新配方。"
            try:
                res = await sessions.submit(prompt, mid, thread_id=r.get("thread_id"), source="routine",
                                            title=f"⏰ {r.get('name') or name}")
                if r.get("id"):
                    store.update("routines", r["id"], last_task_id=res["task"]["id"], thread_id=res["task"]["thread_id"])
                if shot:
                    store.kv_set(f"phone_replay_shot:{res['task']['id']}", shot)
                return {**res, "direct": False, "replay_error": err, "failed_step": n, "files": [shot] if shot else []}
            except Exception as e:  # noqa: BLE001
                log.warning("phone agent fallback: %s", e)
        return await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机自动化失败：{name}", False,
                                   f"❌ {name}：第 {n} 步（{what}）没成功：{err}\n{tried}".strip(), [shot], task_id)
    repaired, version = "", a.get("version") or 1
    if out.get("changes"):
        new = json.loads(json.dumps(rec))
        new["plan"] = out["plan"]
        note = "；".join(f"第 {c['step']} 步：{ST.describe(c['old'])} → {' + '.join(ST.describe(x) for x in c['new'])}"
                        + (f"（{c['reason']}）" if c.get("reason") else "") for c in out["changes"])
        version = auto._add_version(a["id"], new, note, "repair")
        auto._sync_routine(a["id"], new)
        repaired = f"第 {'、'.join(str(c['step']) for c in out['changes'])} 步失败，已自动修复并保存为 v{version}"
    head = f"✅ {name}：{repaired}" if repaired else f"✅ {name}：在 iPhone 上直接重放成功（没有用模型）"
    last = PS.parse_tree(rp.tree_text)
    seen = next((p for st in reversed(plan) for p in [st.get("text") if st.get("op") == "expect" else st.get("expect")]
                 if p), "")
    tail = ""
    if seen:
        hit = [n.get("label") for n in last if n.get("label") and PS.matches(n["label"], seen)]
        tail = f"屏幕上：{hit[0]}" if hit else ""
    res = await record_result(store, sessions, auto.notifier, auto.chat, r, f"手机自动化完成：{name}", True,
                              f"{head}\n{tail}".strip(), [shot], task_id)
    store.kv_set(f"task_automation:{task_id}", a["id"])
    if repaired:
        store.kv_set(f"automation_repair:{task_id}", {"automation_id": a["id"], "version": version,
                                                      "changes": out["changes"], "text": repaired})
    return {**res, "repaired": repaired, "version": version}


# ------------------------------------------------------------------ an agent task on the phone ended: the final screen
async def on_task_event(ctx, task, sid: str, msg: dict) -> None:
    if msg.get("type") != "task.end" or not _pt.is_phone(getattr(task, "machine_id", "")):
        return
    row = ctx["store"].task(task.id) or {}
    if (row.get("source") or getattr(task, "source", "")) != "routine" or os.environ.get("AIW_PHONE_FINAL_SHOT", "1") == "0":
        return
    h = hub_of(ctx["store"])
    if h is None:
        return
    drv = PS.PhoneDriver(h, _pt.device_of(task.machine_id), ttl=20)
    p = await save_shot(drv, ctx["sessions"], task.id)
    if not p:
        return
    ctx["store"].kv_set(f"phone_shot:{task.id}", [p])
    chat = ctx.get("chat")
    with contextlib.suppress(Exception):
        if chat is not None:
            from .chat import files_of
            st = msg.get("status") or "failed"
            chat.add("assistant", "text", f"📱 手机最后的画面（{'成功' if st == 'succeeded' else '没有成功'}）",
                     {"files": files_of([p]), "task_id": task.id}, task_id=task.id)


# ------------------------------------------------------------------ automations made of phone steps
def clean_plan(plan) -> list[dict]:
    if isinstance(plan, str):   # the one-step-per-line text of the web / iOS editors
        plan = PS.parse_lines(plan)
    if not isinstance(plan, list):
        raise ValueError("plan 要是步骤列表")
    out = []
    for i, st in enumerate(plan[:ST.MAX_STEPS]):
        if isinstance(st, dict) and not st.get("kind"):
            st = {**st, "kind": "phone"}
        n = ST.normalize_step(st)
        if not n or n.get("kind") != "phone":
            raise ValueError(f"第 {i + 1} 步不是有效的手机步骤：{json.dumps(st, ensure_ascii=False)[:120]}")
        out.append(n)
    if not out:
        raise ValueError("至少要有一步")
    return out


def create_automation(auto, name: str, plan: list, schedule: Optional[str], machine_id: Optional[str] = None,
                      goal: str = "", source: str = "manual") -> dict:
    """A phone recipe from steps (written by hand, or reviewed from a demonstration) + its routine."""
    from . import automation as AU
    store = auto.store
    plan = clean_plan(plan)
    mid = machine_id if _pt.is_phone(machine_id) else (_pt.pick_phone(store) or "")
    if not mid:
        raise ValueError("没有 iPhone：在 iPhone 上用巨魔安装的 aiw App 打开 设置 › 设备能力 › 控制 iPhone 界面")
    name = (str(name or "").strip() or "手机自动化")[:40]
    sched = AU.schedule_of(schedule) if schedule not in (None, "") else "none"
    goal = goal or "在 iPhone 上：" + " → ".join(ST.describe(s).replace("📱 ", "") for s in plan)
    recipe = {"format": 2, "kind": "phone", "goal": goal[:1500], "name": name, "machine_id": mid, "source_task": "",
              "status": "succeeded", "result": "", "run": "", "workdir": "", "script": "", "setup": [], "commands": [],
              "files": [], "steps": [], "inputs": {}, "secret_fields": [], "placeholders": sorted(ST.placeholders_of(plan)),
              "plan": plan, "direct": True, "keywords": AU.keywords_of(name)}
    aid = f"auto-{uuid.uuid4().hex[:8]}"
    store.insert("automations", {"id": aid, "enabled": 1, "uses": 0, "name": name, "goal": recipe["goal"],
                                 "keywords": json.dumps(recipe["keywords"], ensure_ascii=False),
                                 "recipe": json.dumps(recipe, ensure_ascii=False), "machine_id": mid,
                                 "source_task": f"{source}:{aid}", "direct": 1, "updated_at": time.time()})
    auto._add_version(aid, recipe, "演示学习生成" if source == "recording" else "手动建立", source)
    routine = auto._ensure_routine(aid, recipe, sched, None)
    return {"automation": auto.get(aid), "routine": routine}


def update_automation(auto, aid: str, body: dict) -> dict:
    a = auto.get(aid)
    if not a:
        raise KeyError(aid)
    rec = a.get("recipe") or {}
    if "plan" in body:
        rec = json.loads(json.dumps(rec))
        rec["plan"] = clean_plan(body["plan"])
        rec["placeholders"] = sorted(ST.placeholders_of(rec["plan"]))
        auto._add_version(aid, rec, str(body.get("note") or "手动修改步骤")[:200], "edit")
        auto.store.update("automations", aid, direct=1)
        auto._sync_routine(aid, rec)
    rest = {k: v for k, v in body.items() if k in ("name", "schedule", "enabled")}
    if rest:
        auto.edit(aid, rest)
    return auto.get(aid)


def phone_automations(auto) -> list[dict]:
    out = []
    for a in auto.list():
        plan = ST.plan_of(a.get("recipe") or {})
        if PS.is_phone_plan(plan) or _pt.is_phone(a.get("machine_id")):
            out.append({**a, "steps": [ST.describe(s) for s in plan], "plan": plan, "text": PS.to_lines(plan)})
    return out


# ------------------------------------------------------------------ 演示学习: recordings
class Recordings:
    def __init__(self, store, sessions):
        self.store, self.sessions = store, sessions

    def root(self, rid: str) -> str:
        if not re.match(r"^rec-[0-9a-f]{6,16}$", rid or ""):
            raise KeyError(rid)
        return os.path.join(artifacts_dir(self.sessions), "phone_rec", rid)

    def get(self, rid: str) -> Optional[dict]:
        return self.store.kv_get(f"phone_rec:{rid}")

    def _save(self, rec: dict):
        rec["updated_at"] = time.time()
        self.store.kv_set(f"phone_rec:{rec['id']}", rec)

    def create(self, name: str = "", machine_id: str = "", source: str = "broadcast") -> dict:
        rid = f"rec-{uuid.uuid4().hex[:10]}"
        os.makedirs(self.root(rid), exist_ok=True)
        rec = {"id": rid, "name": (name or "").strip()[:40], "machine_id": machine_id or "", "source": source,
               "created_at": time.time(), "snapshots": [], "frames": [], "status": "recording"}
        self._save(rec)
        return rec

    def add(self, rid: str, snapshots: list) -> dict:
        rec = self.get(rid)
        if not rec:
            raise KeyError(rid)
        d = self.root(rid)
        os.makedirs(d, exist_ok=True)
        for s in (snapshots or [])[:200]:
            if not isinstance(s, dict) or len(rec["snapshots"]) >= MAX_SNAPS:
                continue
            item = {"t": float(s.get("t") or 0), "bundle_id": str(s.get("bundle_id") or "")[:155],
                    "tree": str(s.get("tree") or "")[:6000]}
            from . import phone_safety as _psf   # v4.0.23: a bank / payment app or a payment screen is never kept
            if _psf.app_denied(item["bundle_id"], "", self.store) or _psf.payment_ui(item["tree"]):
                _psf.record(self.store, "recording", "录制里的银行/支付类画面已丢弃", item["bundle_id"])
                continue
            b64 = s.get("jpeg_b64")
            if isinstance(b64, str) and b64 and len(rec["frames"]) < MAX_FRAMES:
                with contextlib.suppress(Exception):
                    fn = f"f{len(rec['frames']):03d}.jpg"
                    with open(os.path.join(d, fn), "wb") as f:
                        f.write(base64.b64decode(b64))
                    rec["frames"].append({"file": fn, "t": item["t"]})
                    item["frame"] = fn
            if item["tree"] or item.get("frame") or item["bundle_id"]:
                rec["snapshots"].append(item)
        self._save(rec)
        return {"id": rid, "snapshots": len(rec["snapshots"]), "frames": len(rec["frames"])}

    async def from_video(self, path: str, name: str = "", machine_id: str = "") -> dict:
        rec = self.create(name, machine_id, source="video")
        d = self.root(rec["id"])
        frames = await extract_keyframes(path, d)
        rec = self.get(rec["id"])
        rec["frames"] = [{"file": os.path.basename(f), "t": i} for i, f in enumerate(frames)]
        rec["snapshots"] = [{"t": i, "bundle_id": "", "tree": "", "frame": os.path.basename(f)} for i, f in enumerate(frames)]
        rec["status"] = "uploaded"
        self._save(rec)
        return {"id": rec["id"], "frames": len(frames)}

    def contact_sheet(self, rid: str, limit: int = 16) -> str:
        rec = self.get(rid) or {}
        files = [os.path.join(self.root(rid), f["file"]) for f in rec.get("frames") or []]
        files = [f for f in files if os.path.isfile(f)]
        if not files:
            return ""
        if len(files) > limit:   # keep the first, the last and an even spread
            step = (len(files) - 1) / (limit - 1)
            files = [files[round(i * step)] for i in range(limit)]
        return contact_sheet(files)


async def extract_keyframes(video: str, out_dir: str, limit: int = 24) -> list[str]:
    """Scene-change keyframes (≤ limit, 480 px wide) with ffmpeg across the ENTIRE video duration.
    Samples at 1 fps before scene detection so long 60fps iPhone screen recordings (6+ min, 500MB+) finish in seconds
    and cover the whole video instead of stopping after the first 24 frames."""
    os.makedirs(out_dir, exist_ok=True)
    ff = shutil.which("ffmpeg") or "ffmpeg"
    scan_cap = max(limit * 6, 200)

    def _subsample(files: list[str]) -> list[str]:
        if len(files) <= limit:
            return files
        step = (len(files) - 1) / (limit - 1)
        keep = [files[round(i * step)] for i in range(limit)]
        keep_set = set(keep)
        for f in files:
            if f not in keep_set:
                with contextlib.suppress(OSError):
                    os.remove(f)
        return keep

    async def run(vf: str, max_frames: int) -> list[str]:
        for f in os.listdir(out_dir):
            if f.startswith("f") and f.endswith(".jpg"):
                os.remove(os.path.join(out_dir, f))
        p = await asyncio.create_subprocess_exec(ff, "-hide_banner", "-loglevel", "error", "-i", video, "-vf", vf,
                                                 "-vsync", "vfr", "-frames:v", str(max_frames), "-q:v", "4",
                                                 os.path.join(out_dir, "f%03d.jpg"),
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(p.communicate(), float(os.environ.get("AIW_FFMPEG_TIMEOUT", "300")))
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                p.kill()
            raise RuntimeError("ffmpeg 超时")
        if p.returncode != 0:
            raise RuntimeError("ffmpeg 失败：" + (err or b"").decode(errors="ignore")[-300:])
        return sorted(os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.startswith("f") and f.endswith(".jpg"))

    frames = await run("fps=1,scale=480:-2,select='eq(n\\,0)+gt(scene\\,0.05)'", scan_cap)
    if len(frames) < 3:
        frames = await run("fps=0.5,scale=480:-2", scan_cap)
    if len(frames) < 3:
        frames = await run("fps=1,scale=480:-2", scan_cap)
    return _subsample(frames)


def contact_sheet(files: list[str], cols: int = 4, width: int = 240) -> str:
    """Numbered keyframes on one JPEG (base64) for a single vision call."""
    from PIL import Image, ImageDraw
    ims = []
    for f in files:
        with contextlib.suppress(Exception):
            im = Image.open(f).convert("RGB")
            h = max(1, int(im.height * width / max(1, im.width)))
            ims.append(im.resize((width, h)))
    if not ims:
        return ""
    cell_h = max(i.height for i in ims)
    rows = (len(ims) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * width, rows * cell_h), (255, 255, 255))
    dr = ImageDraw.Draw(sheet)
    for i, im in enumerate(ims):
        x, y = (i % cols) * width, (i // cols) * cell_h
        sheet.paste(im, (x, y))
        dr.rectangle([x, y, x + 26, y + 18], fill=(255, 0, 0))
        dr.text((x + 4, y + 3), str(i + 1), fill=(255, 255, 255))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=70)
    return base64.b64encode(buf.getvalue()).decode()


PLAN_SYSTEM = """用户在 iPhone 上演示了一遍操作（录屏），你要把它整理成可以定时重放的步骤。
给你：按时间顺序编号的关键帧拼图（如有），以及每个时刻的前台 App（bundle_id）和无障碍控件树（[序号] 角色 "label" (x,y,宽,高) tap）的变化。
iOS 拿不到别的 App 的触摸，所以要从「界面怎么变化」推断用户点了什么：新页面出现前，旧页面里那个和新页面标题/内容对应、且可点(tap)的元素，就是被点的。
只输出 JSON：{"name": "短名字", "steps": [...], "notes": "拿不准的地方（可空）"}。步骤格式（只能用这些）：
  {"kind":"phone","op":"open_app","app":"App 名","bundle_id":"com.xxx"}
  {"kind":"phone","op":"tap","label":"元素的 label","x":0-1,"y":0-1}
  {"kind":"phone","op":"long_press","label":"…","duration":1000,"x":…,"y":…}
  {"kind":"phone","op":"type","text":"…","label":"输入框 label"}
  {"kind":"phone","op":"swipe","direction":"up|down|left|right"}
  {"kind":"phone","op":"wait","seconds":2}
  {"kind":"phone","op":"expect","text":"最后应出现的文字（| 分隔）"}
x、y 是元素中心占屏幕宽高的比例（后备位置）。label 用控件树里真实的文字；没有控件树时用画面上看到的按钮文字。
第一步通常是 open_app；最后一步加 expect（例如 签到成功|已签到）。不要加多余的返回主屏步骤。"""


def timeline(rec: dict, limit: int = 14000) -> str:
    """The AX snapshots as a compact timeline: a line when the app or the screen changed, with what appeared."""
    lines, prev_b, prev_labels = [], None, set()
    t0 = None
    for s in rec.get("snapshots") or []:
        t0 = s["t"] if t0 is None else t0
        nodes = PS.parse_tree(s.get("tree") or "")
        labels = {n["label"] for n in nodes if n.get("label")}
        if s.get("bundle_id") == prev_b and labels == prev_labels and not s.get("frame"):
            continue
        head = f"t={s['t'] - t0:.1f}s app={s.get('bundle_id') or '?'}" + (f" 帧#{s['frame']}" if s.get("frame") else "")
        if s.get("bundle_id") != prev_b or not prev_labels:
            body = "\n".join(ln for ln in (s.get("tree") or "").splitlines()[:40])
        else:
            gone, new = sorted(prev_labels - labels)[:15], sorted(labels - prev_labels)[:15]
            body = (f"  消失：{'、'.join(gone)}\n" if gone else "") + (f"  出现：{'、'.join(new)}" if new else "")
        lines.append(head + ("\n" + body if body else ""))
        prev_b, prev_labels = s.get("bundle_id"), labels
    return "\n".join(lines)[-limit:]


def heuristic_plan(rec: dict) -> list[dict]:
    """No model: open each app the demonstration went to (in order); the user fills in the taps on the review screen."""
    plan, last = [], None
    for s in rec.get("snapshots") or []:
        b = s.get("bundle_id") or ""
        if b and b != last and not b.startswith("com.apple.springboard") and b != "com.hackjown.aiworkstation":
            app = next((k for k, v in PS.APPS.items() if v == b and re.search(r"[\u4e00-\u9fff]", k)), "")
            plan.append(PS.normalize({"op": "open_app", "bundle_id": b, "app": app}))
            last = b
    return [p for p in plan if p]


async def draft_plan(recs: Recordings, rid: str, llm=None, vision=None) -> dict:
    rec = recs.get(rid)
    if not rec:
        raise KeyError(rid)
    tl = timeline(rec)
    sheet = recs.contact_sheet(rid)
    user = json.dumps({"recording": rec.get("name") or "", "source": rec.get("source"),
                       "keyframes": len(rec.get("frames") or []), "timeline": tl or "(没有控件树，只有画面)"},
                      ensure_ascii=False, indent=1)
    raw, err = "", ""
    try:
        if sheet and vision is not None:
            v = vision() if callable(vision) and not hasattr(vision, "describe") else vision
            raw = await asyncio.wait_for(v.describe(PLAN_SYSTEM, user, sheet, 1500), 120)
        elif llm is not None and tl:
            m = llm() if callable(llm) and not hasattr(llm, "complete") else llm
            raw = await asyncio.wait_for(m.complete(PLAN_SYSTEM, user, 1500), 120)
    except Exception as e:  # noqa: BLE001
        err = f"模型调用失败：{type(e).__name__}"
    steps, name, notes = [], rec.get("name") or "", ""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if m:
        with contextlib.suppress(ValueError):
            j = json.loads(m.group(0))
            for st in (j.get("steps") or [])[:ST.MAX_STEPS]:
                if isinstance(st, dict):
                    n = ST.normalize_step({**st, "kind": "phone"})
                    if n:
                        steps.append(n)
            name = name or str(j.get("name") or "")[:40]
            notes = str(j.get("notes") or "")[:400]
    source = "model"
    if not steps:
        steps, source = heuristic_plan(rec), "heuristic"
        notes = notes or err or "模型没有给出步骤：只识别出打开的 App，请补上要点的按钮"
    rec["draft"] = {"steps": steps, "name": name, "notes": notes, "source": source, "at": time.time()}
    rec["status"] = "drafted"
    recs._save(rec)
    return {"id": rid, "steps": steps, "described": [ST.describe(s) for s in steps], "text": PS.to_lines(steps),
            "name": name or "手机自动化",
            "notes": notes, "source": source}


# ------------------------------------------------------------------ wiring
def install(app, store, sessions, scheduler, automation, chat, auth, vision=None) -> Recordings:
    """main.build_app: the listener (final screen of a phone routine task) and the endpoints."""
    ctx = {"store": store, "sessions": sessions, "chat": chat}

    async def _listener(task, sid, msg):
        with contextlib.suppress(Exception):
            await on_task_event(ctx, task, sid, msg)
    sessions.listeners.append(_listener)
    recs = Recordings(store, sessions)
    mount(app, store, sessions, automation, recs, auth, vision=vision)
    from . import phone_safety as _psf   # v4.0.23 安全限制: GET /api/phone/safety, user additions
    _psf.mount(app, store, auth)
    return recs


def mount(app, store, sessions, auto, recs: Recordings, auth, vision=None) -> None:
    from fastapi import Body, Depends, HTTPException

    @app.get("/api/phone/apps", dependencies=[Depends(auth)])
    async def phone_apps():
        from . import phone_safety as _psf
        return {"apps": [{"name": k, "bundle_id": v} for k, v in PS.APPS.items() if re.search(r"[\u4e00-\u9fff]", k)
                         and not _psf.app_denied(v, k, store)],
                "safety": _psf.REFUSED_TEXT,
                "ops": list(PS.OPS), "help": LOCK_HELP}

    @app.post("/api/phone/parse", dependencies=[Depends(auth)])
    async def phone_parse(body: dict = Body(...)):
        """{text} -> {steps, described}; {plan} -> {text} (the editors' one-step-per-line form)."""
        b = body or {}
        try:
            if "plan" in b:
                plan = clean_plan(b["plan"])
                return {"text": PS.to_lines(plan), "steps": plan, "described": [ST.describe(s) for s in plan]}
            plan = PS.parse_lines(str(b.get("text") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"steps": plan, "described": [ST.describe(s) for s in plan], "text": PS.to_lines(plan)}

    @app.post("/api/phone/check", dependencies=[Depends(auth)])
    async def phone_check(body: dict = Body(default={})):
        mid = str((body or {}).get("machine_id") or "") or (_pt.pick_phone(store) or "")
        if not mid:
            return {"ok": False, "error": "没有 iPhone 目标", "help": LOCK_HELP}
        r = await check_phone(store, mid, wake=bool((body or {}).get("wake", True)),
                              unlock=bool((body or {}).get("unlock", False)))   # v4.0.22: a manual check only reports
        r.pop("driver", None)
        return {**r, "machine_id": mid, "help": LOCK_HELP}

    @app.get("/api/phone/automations", dependencies=[Depends(auth)])
    async def phone_autos():
        return phone_automations(auto)

    @app.post("/api/phone/automations", dependencies=[Depends(auth)])
    async def phone_auto_new(body: dict = Body(...)):
        b = body or {}
        try:
            return create_automation(auto, b.get("name") or "", b.get("plan") or b.get("text") or [], b.get("schedule"),
                                     b.get("machine_id"))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.put("/api/phone/automations/{aid}", dependencies=[Depends(auth)])
    async def phone_auto_edit(aid: str, body: dict = Body(...)):
        b = dict(body or {})
        if "text" in b and "plan" not in b:
            b["plan"] = b.pop("text")
        try:
            return update_automation(auto, aid, b)
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/phone/recordings", dependencies=[Depends(auth)])
    async def rec_new(body: dict = Body(default={})):
        b = body or {}
        return recs.create(str(b.get("name") or ""), str(b.get("machine_id") or ""))

    @app.post("/api/phone/recordings/video", dependencies=[Depends(auth)])
    async def rec_video(request: Request, name: str = "", machine_id: str = ""):
        d = os.path.join(artifacts_dir(sessions), "phone_rec", "_in")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"{uuid.uuid4().hex[:10]}.mov")
        cap_mb = float(os.environ.get("AIW_PHONE_VIDEO_MAX_MB", "2048"))
        cap = int(cap_mb * 1024 * 1024)
        n = 0
        with open(p, "wb") as f:
            async for chunk in request.stream():
                n += len(chunk)
                if n > cap:
                    f.close()
                    os.remove(p)
                    raise HTTPException(413, f"视频太大（上限 {int(cap_mb)} MB）")
                f.write(chunk)
        if n == 0:
            os.remove(p)
            raise HTTPException(400, "没有收到视频")
        try:
            return await recs.from_video(p, name, machine_id)
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        finally:
            with contextlib.suppress(OSError):
                os.remove(p)

    @app.get("/api/phone/recordings/{rid}", dependencies=[Depends(auth)])
    async def rec_get(rid: str):
        r = recs.get(rid)
        if not r:
            raise HTTPException(404)
        return {**{k: v for k, v in r.items() if k != "snapshots"}, "snapshots": len(r.get("snapshots") or [])}

    @app.post("/api/phone/recordings/{rid}/frames", dependencies=[Depends(auth)])
    async def rec_frames(rid: str, body: dict = Body(...)):
        try:
            return recs.add(rid, (body or {}).get("snapshots") or [])
        except KeyError:
            raise HTTPException(404)

    @app.post("/api/phone/recordings/{rid}/plan", dependencies=[Depends(auth)])
    async def rec_plan(rid: str):
        try:
            return await draft_plan(recs, rid, llm=auto.llm, vision=vision)
        except KeyError:
            raise HTTPException(404)

    @app.post("/api/phone/recordings/{rid}/save", dependencies=[Depends(auth)])
    async def rec_save(rid: str, body: dict = Body(...)):
        r = recs.get(rid)
        if not r:
            raise HTTPException(404)
        b = body or {}
        plan = b.get("plan") if b.get("plan") is not None else b.get("text") or (r.get("draft") or {}).get("steps") or []
        try:
            out = create_automation(auto, b.get("name") or (r.get("draft") or {}).get("name") or r.get("name") or "",
                                    plan, b.get("schedule"), b.get("machine_id") or r.get("machine_id"),
                                    source="recording")
        except ValueError as e:
            raise HTTPException(400, str(e))
        r["status"], r["automation_id"] = "saved", out["automation"]["id"]
        recs._save(r)
        return out


__all__ = ["check_phone", "before_phone_routine", "fire_recipe", "on_task_event", "create_automation",
           "update_automation", "phone_automations", "Recordings", "extract_keyframes", "contact_sheet", "draft_plan",
           "timeline", "heuristic_plan", "install", "mount", "LOCK_HELP"]
