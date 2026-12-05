"""v4.0.21 电脑离线 / 不存在时自动改用默认电脑 + 「把任务交给…」.

- chat send / POST /api/tasks / 继续 with a computer id the server does not know (a stale id the iOS app kept), or
  one that is offline, go to the default computer (kv default_machine, else the first configured one; the first
  online one when the default is offline) instead of 404 "machine not found", with the note
  「原电脑「X」离线/不存在，已改用「Y」」 (SSE status event, task line, response field).
- 'auto:<computer>' (the iOS default target) is resolved the same way (it used to 404 on /api/chat/send).
- no computer online and an unknown id: 503 「没有在线的电脑」. Phone ids keep their own checks.
- scheduled routines swap an offline computer at submit; chat-source submit does not probe.
- POST /api/machines/{mid}/handover rebinds every place that stores a computer id.
"""
import asyncio
import json
import os
import time
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
IDS = ["vm-office", "vm-video", "vm-spare"]


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    from aiw_api import machine_fallback as mf
    from aiw_api.config import MachineConfig, Settings
    from aiw_api.main import build_app
    from llm_router import LLMRouter, ScriptedProvider
    s = Settings(api_token="api-secret", agent_token="agent-secret", db_path=str(tmp_path / "db.sqlite"),
                 artifacts_dir=str(tmp_path / "artifacts"))
    s.machines = [MachineConfig(id=i, name=i, provider="proxmox", provider_vm_id=str(100 + n),
                                agent_endpoint="ws://127.0.0.1:1", desktop_http="http://127.0.0.1:1")
                  for n, i in enumerate(IDS)]
    app = build_app(s, llm_factory=lambda: LLMRouter([ScriptedProvider([("done", {"summary": "ok"})])]))
    store, sessions = app.state.store, app.state.chat.sessions
    store.rename_machine("vm-office", "办公开发")
    store.rename_machine("vm-video", "视频处理")
    online = {"vm-office": True, "vm-video": False, "vm-spare": True}

    async def fake_online(sess, mid, timeout=4.0):
        return bool(store.machine(mid)) and online.get(mid, False)
    monkeypatch.setattr(mf, "is_online", fake_online)
    started = []

    async def no_start(row, *a, **k):   # never really run: the rows keep their computer for the assertions
        started.append(row["id"])
    monkeypatch.setattr(sessions, "_start_task_row", no_start)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                               headers={"Authorization": "Bearer api-secret"})
    yield {"app": app, "store": store, "sessions": sessions, "online": online, "client": client, "settings": s,
           "started": started}
    for j in list(app.state.chat.jobs):
        j.cancel()
    await client.aclose()


# ------------------------------------------------------------------ resolve()
async def test_resolve_rules(stack):
    from aiw_api import machine_fallback as mf
    ss, st, on = stack["sessions"], stack["settings"], stack["online"]
    assert await mf.resolve(ss, "vm-office", st) == ("vm-office", None)                       # online: unchanged
    to, n = await mf.resolve(ss, "gone-id", st)                                                 # unknown -> default
    assert to == "vm-office" and n["reason"] == "unknown" and n["text"] == "原电脑「gone-id」不存在，已改用「办公开发」"
    to, n = await mf.resolve(ss, "vm-video", st)                                                # offline -> online one
    assert to == "vm-office" and n["text"] == "原电脑「视频处理」离线，已改用「办公开发」"
    on["vm-office"] = False                                                                     # default offline too
    to, n = await mf.resolve(ss, "vm-video", st)
    assert to == "vm-spare" and "已改用「vm-spare」" in n["text"]
    stack["store"].kv_set(mf.KEY, "vm-spare")                                                   # a chosen default
    on["vm-office"] = True
    assert (await mf.resolve(ss, "gone-id", st))[0] == "vm-spare"
    for k in on:
        on[k] = False                                                                           # nothing online
    with pytest.raises(mf.NoMachineOnline):
        await mf.resolve(ss, "gone-id", st)
    assert await mf.resolve(ss, "vm-video", st) == ("vm-video", None)                          # known: kept (waits / wakes)
    assert (await mf.resolve(ss, "gone-id", st, strict=False))[0] == "vm-spare"
    for pid in ("iphone:ts", "auto", "auto:vm-video", None, ""):                                # never touched here
        assert await mf.resolve(ss, pid, st) == (pid, None)


async def test_resolve_request_auto_keeps_auto(stack):
    from aiw_api import machine_fallback as mf
    to, n = await mf.resolve_request(stack["sessions"], "auto:vm-video", stack["settings"])
    assert to == "auto:vm-office" and n["to_id"] == "auto:vm-office" and n["from_id"] == "auto:vm-video"
    assert await mf.resolve_request(stack["sessions"], "auto:vm-office", stack["settings"]) == ("auto:vm-office", None)
    assert await mf.resolve_request(stack["sessions"], "iphone:x", stack["settings"]) == ("iphone:x", None)


# ------------------------------------------------------------------ POST /api/tasks
async def test_api_tasks_unknown_and_offline_fall_back(stack):
    c = stack["client"]
    r = await c.post("/api/tasks", json={"prompt": "整理一下桌面", "machine_id": "gone-id"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["task"]["machine_id"] == "vm-office" and j["machine_fallback"]["reason"] == "unknown"
    assert j["notice"] == "原电脑「gone-id」不存在，已改用「办公开发」"
    assert stack["store"].kv_get(f"task_machine_note:{j['task']['id']}")["to"] == "vm-office"   # the task's first line
    r = await c.post("/api/tasks", json={"prompt": "剪一下视频", "machine_id": "vm-video"})
    assert r.status_code == 200 and r.json()["task"]["machine_id"] == "vm-office"
    assert r.json()["notice"].startswith("原电脑「视频处理」离线")
    r = await c.post("/api/tasks", json={"prompt": "x", "machine_id": "vm-spare"})              # online: as asked
    assert r.json()["task"]["machine_id"] == "vm-spare" and "machine_fallback" not in r.json()


async def test_api_tasks_no_machine_online_is_503(stack):
    for k in stack["online"]:
        stack["online"][k] = False
    r = await stack["client"].post("/api/tasks", json={"prompt": "x", "machine_id": "gone-id"})
    assert r.status_code == 503 and r.json()["detail"] == "没有在线的电脑"
    r = await stack["client"].post("/api/tasks", json={"prompt": "x", "machine_id": "vm-video"})
    assert r.status_code == 200 and r.json()["task"]["machine_id"] == "vm-video"                # nothing better: kept


async def test_continue_with_stale_machine(stack):
    c, store = stack["client"], stack["store"]
    r = (await c.post("/api/tasks", json={"prompt": "做点事", "machine_id": "vm-spare"})).json()
    tid = r["task"]["id"]
    store.update_task(tid, "failed", "x")
    r2 = await c.post(f"/api/tasks/{tid}/continue", json={"text": "继续", "machine_id": "gone-id"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["task"]["machine_id"] == "vm-office" and r2.json()["machine_fallback"]["to"] == "vm-office"


# ------------------------------------------------------------------ POST /api/chat/send
async def test_chat_send_unknown_machine_status_event(stack):
    r = await stack["client"].post("/api/chat/send", json={"text": "帮我剪个视频", "machine_id": "gone-id",
                                                           "mode": "task", "stream": False})
    assert r.status_code == 200, r.text
    ev = r.json()["events"]
    st = [e for e in ev if e["event"] == "status"]
    assert st and st[0]["data"]["text"] == "原电脑「gone-id」不存在，已改用「办公开发」"
    assert st[0]["data"]["machine_fallback"]["to_id"] == "vm-office"
    card = [e["data"] for e in ev if e["event"] == "task"][-1]
    assert card["data"]["machine_id"] == "vm-office" and card["data"]["machine_fallback"]["to"] == "vm-office"


async def test_chat_send_offline_and_auto_target(stack):
    r = await stack["client"].post("/api/chat/send", json={"text": "剪视频", "machine_id": "auto:vm-video",
                                                           "mode": "task", "stream": False})
    assert r.status_code == 200, r.text            # 'auto:<id>' (iOS 自动识别) used to be 404 machine not found
    st = [e for e in r.json()["events"] if e["event"] == "status"][0]["data"]
    assert st["machine_fallback"]["to_id"] == "auto:vm-office" and "视频处理" in st["text"]
    card = [e["data"] for e in r.json()["events"] if e["event"] == "task"][-1]
    assert card["data"]["machine_id"] == "vm-office"
    r = await stack["client"].post("/api/chat/send", json={"text": "x", "machine_id": "auto:vm-office", "mode": "task",
                                                           "stream": False})
    assert r.status_code == 200 and not [e for e in r.json()["events"] if e["event"] == "status"]


async def test_chat_send_stream_has_status_event(stack):
    async with stack["client"].stream("POST", "/api/chat/send", json={"text": "hi", "machine_id": "gone-id",
                                                                       "mode": "task", "stream": True}) as r:
        assert r.status_code == 200
        body = ""
        async for chunk in r.aiter_text():
            body += chunk
            if "event: done" in body:
                break
    assert "event: status" in body and "已改用「办公开发」" in body


async def test_chat_send_no_machine_online_503_and_phone_unchanged(stack):
    for k in stack["online"]:
        stack["online"][k] = False
    r = await stack["client"].post("/api/chat/send", json={"text": "x", "machine_id": "gone-id", "stream": False})
    assert r.status_code == 503 and "没有在线的电脑" in r.json()["detail"]
    r = await stack["client"].post("/api/chat/send", json={"text": "x", "machine_id": "iphone:nope", "stream": False})
    assert r.status_code == 400                                                                  # phone: its own check
    r = await stack["client"].post("/api/tasks", json={"prompt": "x", "machine_id": "iphone:nope"})
    assert r.status_code == 400


# ------------------------------------------------------------------ SessionManager.submit
async def test_submit_routine_offline_swapped_chat_not_probed(stack):
    ss = stack["sessions"]
    r = await ss.submit("定时剪视频", "vm-video", source="routine")
    assert r["task"]["machine_id"] == "vm-office" and r["machine_fallback"]["reason"] == "offline"
    r = await ss.submit("聊天任务", "vm-video", source="chat")              # endpoints resolve chat; submit keeps it
    assert r["task"]["machine_id"] == "vm-video" and "machine_fallback" not in r
    r = await ss.submit("签到", "vm-video", source="checkin")               # logged-in browser of ITS computer
    assert r["task"]["machine_id"] == "vm-video"
    r = await ss.submit("x", "gone-id", source="chat")                       # unknown: always the default (no KeyError)
    assert r["task"]["machine_id"] == "vm-office" and r["machine_fallback"]["reason"] == "unknown"
    stack["store"].kv_set("default_machine", "vm-spare")
    r = await ss.submit("x", None, source="chat")
    assert r["task"]["machine_id"] == "vm-spare"


# ------------------------------------------------------------------ handover
def _seed(store, src):
    now = time.time()
    from aiw_api import automation as au, bot_groups as bg, bots as bt
    au.ensure_tables(store); bt.ensure_tables(store); bg.ensure_tables(store)
    store.create_task({"id": "q1", "prompt": "排队的", "machine_id": src, "status": "queued"})
    store.create_task({"id": "q2", "prompt": "别人的", "machine_id": "vm-spare", "status": "queued"})
    store.create_task({"id": "r1", "prompt": "正在跑", "machine_id": src, "status": "running"})
    store.create_task({"id": "i1", "prompt": "被中断", "machine_id": src, "status": "interrupted"})
    store._x("INSERT INTO routines (id, name, prompt, schedule, machine_id, created_at) VALUES ('rt1','每天','p','0 8 * * *',?,?)", (src, now))
    store._x("INSERT INTO webhooks (id, name, prompt, machine_id) VALUES ('wh1','hook','p',?)", (src,))
    store._x("INSERT INTO checkin_sites (id, name, url, machine_id) VALUES ('ck1','站','http://x',?)", (src,))
    store._x("INSERT INTO watches (id, name, url, machine_id) VALUES ('w1','笔','http://jd',?)", (src,))
    store._x("INSERT INTO automations (id, name, recipe, machine_id) VALUES ('a1','自动', ?, ?)",
             (json.dumps({"machine_id": src, "goal": "g"}), src))
    store._x("INSERT INTO automations (id, name, recipe, machine_id) VALUES ('a2','只配方', ?, NULL)",
             (json.dumps({"machine_id": src}),))
    store._x("INSERT INTO bot_convs (id, bot, title, machine_id) VALUES ('c1','codex','对话',?)", (src,))
    store._x("INSERT INTO bot_engine_cfg (bot, data, updated_at) VALUES ('codex', ?, ?)",
             (json.dumps({"machine_id": src, "model": "m"}), now))
    store._x("INSERT INTO bot_groups (id, title, machine_id) VALUES ('g1','协作',?)", (src,))
    store.kv_set("xhs_settings", {"enabled": True, "machine_id": src})
    store.kv_set("machine_roles", {"enabled": True, "code_machine": src, "backup": src, "machines": {src: "code"}})
    store.kv_set("default_machine", src)


async def test_handover_rebinds_every_kind(stack):
    store, c = stack["store"], stack["client"]
    _seed(store, "vm-video")
    r = await c.post("/api/machines/vm-video/handover", json={"to": "vm-office"})
    assert r.status_code == 200, r.text
    j = r.json()
    cnt = j["counts"]
    assert cnt == {"queued_tasks": 1, "interrupted_restarted": 0, "routines": 1, "webhooks": 1, "checkin_sites": 1,
                   "watches": 1, "engine_convs": 1, "automations": 2, "engine_defaults": 1, "xhs": 1, "roles": 3,
                   "default_machine": 1}
    assert store.task("q1")["machine_id"] == "vm-office" and store.task("q2")["machine_id"] == "vm-spare"
    assert store.task("r1")["machine_id"] == "vm-video"                                        # running: left, listed
    assert [x["id"] for x in j["left"]["running_tasks"]] == ["r1"]
    assert [x["id"] for x in j["left"]["interrupted_tasks"]] == ["i1"]
    assert [x["id"] for x in j["left"]["engine_groups"]] == ["g1"]
    one = lambda sql: store._x(sql)[0]  # noqa: E731
    assert one("SELECT machine_id FROM routines WHERE id='rt1'")["machine_id"] == "vm-office"
    assert one("SELECT machine_id FROM webhooks WHERE id='wh1'")["machine_id"] == "vm-office"
    assert one("SELECT machine_id FROM checkin_sites WHERE id='ck1'")["machine_id"] == "vm-office"
    assert one("SELECT machine_id FROM watches WHERE id='w1'")["machine_id"] == "vm-office"
    a1 = one("SELECT * FROM automations WHERE id='a1'")
    assert a1["machine_id"] == "vm-office" and json.loads(a1["recipe"])["machine_id"] == "vm-office"
    assert json.loads(one("SELECT recipe FROM automations WHERE id='a2'")["recipe"])["machine_id"] == "vm-office"
    assert one("SELECT machine_id FROM bot_convs WHERE id='c1'")["machine_id"] == "vm-office"
    assert json.loads(one("SELECT data FROM bot_engine_cfg WHERE bot='codex'")["data"]) == {"machine_id": "vm-office", "model": "m"}
    assert one("SELECT machine_id FROM bot_groups WHERE id='g1'")["machine_id"] == "vm-video"
    assert store.kv_get("xhs_settings")["machine_id"] == "vm-office"
    assert store.kv_get("machine_roles") == {"enabled": True, "code_machine": "vm-office", "backup": "vm-office",
                                             "machines": {"vm-office": "code"}}
    assert store.kv_get("default_machine") == "vm-office"
    assert "已把「视频处理」的任务交给「办公开发」" in j["text"] and "排队任务 1" in j["text"]
    assert "q1" in stack["started"]                                                             # drained on the target
    ms = (await c.get("/api/machines")).json()
    assert [m["id"] for m in ms if m["is_default"]] == ["vm-office"]


async def test_handover_moves_implicit_default_and_restart_option(stack, monkeypatch):
    store, ss = stack["store"], stack["sessions"]
    from aiw_api import machine_fallback as mf
    assert mf.configured_default(store, stack["settings"]) == "vm-office"                      # first configured
    store.create_task({"id": "i9", "prompt": "中断了", "machine_id": "vm-office", "status": "interrupted"})
    calls = []

    async def fake_continue(tid, text="", attachments=None, machine_id=None, mode="continue"):
        calls.append((tid, machine_id, mode))
        return {"task": {"id": "new"}}
    monkeypatch.setattr(ss, "continue_task", fake_continue)
    j = await mf.handover(ss, "vm-office", "vm-spare", stack["settings"], restart_interrupted=True)
    assert j["counts"]["default_machine"] == 1 and store.kv_get("default_machine") == "vm-spare"
    assert calls == [("i9", "vm-spare", "resume")] and j["counts"]["interrupted_restarted"] == 1
    assert "interrupted_tasks" not in j["left"]


async def test_handover_endpoint_errors(stack):
    c = stack["client"]
    assert (await c.post("/api/machines/vm-video/handover", json={"to": "nope"})).status_code == 404
    assert (await c.post("/api/machines/vm-video/handover", json={"to": "vm-video"})).status_code == 400
    assert (await c.post("/api/machines/vm-video/handover", json={})).status_code == 400
    r = await c.post("/api/machines/deleted-vm/handover", json={"to": "vm-office"})           # a gone computer too
    assert r.status_code == 200 and r.json()["total"] == 0


async def test_default_machine_endpoints(stack):
    c = stack["client"]
    assert (await c.get("/api/default_machine")).json()["machine_id"] == "vm-office"
    r = await c.put("/api/default_machine", json={"machine_id": "vm-spare"})
    assert r.status_code == 200 and r.json()["machine_id"] == "vm-spare" and r.json()["set"]
    assert (await c.put("/api/default_machine", json={"machine_id": "nope"})).status_code == 404
    assert stack["app"].state.bots.default_machine() == "vm-spare"


# ------------------------------------------------------------------ clients
def test_ios_and_web_wiring():
    hc = (ROOT / "apps/ios/Sources/HomeChat.swift").read_text()
    assert "machine_fallback" in hc and "adoptFallback" in hc
    assert "machine not found" in hc                                    # old server: clear the stale pick, retry once
    api = (ROOT / "apps/ios/Sources/API.swift").read_text()
    assert "func adoptFallback" in api
    ios_all = "".join(p.read_text() for p in (ROOT / "apps/ios/Sources").glob("*.swift"))
    assert "把任务交给" in ios_all and "/handover" in ios_all
    web = "".join(p.read_text() for p in (ROOT / "apps/web").glob("*.js"))
    assert "把任务交给" in web and "/handover" in web and "machine_fallback" in web
