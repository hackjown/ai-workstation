"""v4.0.0 任务变自动化: a task that ran once (运行这个脚本 -> ~/workspace/ct-jindou-sign, 中国电信金豆签到, phone + service
password from a form) becomes a daily routine that replays it, secrets in the vault; later requests that match replay it."""
import asyncio
import json
import os
import time
import uuid
from types import SimpleNamespace

os.environ["AIW_NO_AUTOAPP"] = "1"

import httpx
import pytest
from aiw_api import automation as AU
from aiw_api.config import MachineConfig, Settings
from aiw_api.crypto import SecretBox
from aiw_api.main import build_app
from aiw_api.store import Store
from llm_router import LLMRouter, ScriptedProvider
from llm_router import usage as U
from vm_agent.computer.desktop import MockBackend
from vm_agent.server.router import Router
from vm_agent.server.websocket import serve

PW = "S3cret-Pw!9"
PHONE = "13800138000"
RUN = "cd ~/workspace/ct-jindou-sign && PHONE={{phone}} PASSWORD={{password}} python3 sign.py"
PORT = 18797


def _ev(store, sid, typ, **data):
    store.add_event({"id": uuid.uuid4().hex, "session_id": sid, "type": typ, "step": None, "data": data, "ts": time.time()})
    time.sleep(0.001)


def _shell(store, sid, cmd, code=0, out=""):
    _ev(store, sid, "agent.decision", tool="shell", args={"command": cmd}, thought="")
    _ev(store, sid, "agent.action_result", tool="shell", success=code == 0, error=None if code == 0 else "exit",
        result={"exit_code": code, "stdout": out})


def _fake_task(tmp_path, prompt="运行这个脚本", with_vault=True):
    store = Store(str(tmp_path / "a.db"))
    box = SecretBox(store, str(tmp_path))
    store.upsert_machine({"id": "vm-1", "provider": "proxmox", "provider_vm_id": "1", "agent_endpoint": "ws://x"})
    tid = "task-" + uuid.uuid4().hex[:8]
    store.create_task({"id": tid, "prompt": prompt, "machine_id": "vm-1", "status": "queued"})
    sid = store.create_session("vm-1", tid)
    store.set_task_session(tid, sid)
    _shell(store, sid, "ls ~/workspace/ct-jindou-sign", out="sign.py requirements.txt")
    _shell(store, sid, "cat ~/workspace/ct-jindou-sign/sign.py", out="import os ...")
    _shell(store, sid, "cd ~/workspace/ct-jindou-sign && pip install -r requirements.txt", out="ok")
    form = {"kind": "form", "title": "电信账号", "fields": [
        {"key": "phone", "label": "手机号", "type": "tel", "secret": False},
        {"key": "password", "label": "服务密码", "type": "password", "secret": True}]}
    _ev(store, sid, "agent.input_required", question="电信账号", options=[], form=form)
    _ev(store, sid, "agent.input_answered", answer=json.dumps({"phone": PHONE, "password": "••••"}))
    if with_vault:   # what sessions.ask does with the raw answer
        AU.capture_form(store, box, tid, form, json.dumps({"phone": PHONE, "password": PW}))
    _shell(store, sid, "cd ~/workspace/ct-jindou-sign && python3 sign.py --bad", code=1, out="Traceback")
    _shell(store, sid, RUN, out="中国电信金豆签到成功，获得 10 金豆")
    _shell(store, sid, "echo done")
    store.update_task(tid, "succeeded", "中国电信金豆签到成功，今天获得 10 金豆")
    return store, box, tid


def _engine(store, box, **kw):
    sessions = SimpleNamespace(secrets=box, store=store, **kw)
    return AU.Automation(store, sessions, None, box, None)


def _dump(store) -> str:
    rows = []
    for t in ("automations", "routines", "kv", "tasks", "agent_events"):
        rows.extend(store._x(f"SELECT * FROM {t}"))
    return json.dumps(rows, ensure_ascii=False)


# ------------------------------------------------------------------ recipe
def test_recipe_extracted_from_events(tmp_path):
    store, box, tid = _fake_task(tmp_path)
    r = AU.extract_recipe(store, tid)
    assert r["run"] == RUN                                       # the script run that exited 0, not the failed one / echo
    assert r["workdir"] == "~/workspace/ct-jindou-sign" and r["script"] == "sign.py"
    assert r["setup"] == ["cd ~/workspace/ct-jindou-sign && pip install -r requirements.txt"]
    assert not any(c.startswith(("ls ", "cat ")) for c in r["commands"])
    assert "--bad" not in json.dumps(r)
    assert r["inputs"] == {"phone": PHONE}
    assert r["secret_fields"][0]["key"] == "password" and r["secret_fields"][0]["vault"]
    assert PW not in json.dumps(r, ensure_ascii=False)
    assert r["placeholders"] == ["password", "phone"] and r["direct"]
    assert r["name"] == "中国电信金豆签到" and r["machine_id"] == "vm-1"
    assert AU.looks_repeatable(r["result"]) and not AU.looks_repeatable("把这个文档翻译成英文")


def test_recipe_without_vault_capture_marks_secret_missing(tmp_path):
    store, box, tid = _fake_task(tmp_path, with_vault=False)
    r = AU.extract_recipe(store, tid)
    assert r["secret_fields"] == [{"key": "password", "label": "服务密码", "vault": "", "missing": True}]
    assert r["inputs"] == {"phone": PHONE}                       # non-secret value read back from the event
    assert not r["direct"]                                       # {{password}} cannot be filled without the model


# ------------------------------------------------------------------ automation + routine
def test_secret_never_in_routine_prompt_and_default_schedule(tmp_path):
    store, box, tid = _fake_task(tmp_path)
    eng = _engine(store, box)
    out = eng.create_from_task(tid)
    a, r = out["automation"], out["routine"]
    assert r["schedule"] == AU.DEFAULT_SCHEDULE == "daily 08:00" and r["next_run"] > time.time()
    assert r["automation_id"] == a["id"] and r["enabled"] == 1 and r["machine_id"] == "vm-1"
    assert f"【自动化 {a['id']}】" in r["prompt"] and "{{password}}" in r["prompt"] and RUN in r["prompt"]
    assert PW not in r["prompt"] and PW not in _dump(store)      # never in plain text anywhere in the DB
    vault = a["recipe"]["secret_fields"][0]["vault"]
    assert vault == f"auto_{a['id'].replace('-', '_')}_password" and box.get(vault) == PW
    assert a["direct"] and out["warnings"] == []
    # again from the same task: updates the same automation and routine, custom schedule
    out2 = eng.create_from_task(tid, schedule="0 7 * * 1-5", name="电信金豆")
    assert out2["automation"]["id"] == a["id"] and out2["routine"]["id"] == r["id"]
    assert out2["routine"]["schedule"] == "0 7 * * 1-5" and out2["automation"]["name"] == "电信金豆"
    # recipe only: the routine goes away, the automation stays for matching
    out3 = eng.create_from_task(tid, schedule="none")
    assert out3["routine"] is None and store.get("routines", r["id"]) is None and eng.get(a["id"])
    eng.delete(a["id"])
    assert eng.list() == [] and box.get(vault) is None


def test_bad_schedule_rejected(tmp_path):
    store, box, tid = _fake_task(tmp_path)
    with pytest.raises(ValueError):
        _engine(store, box).create_from_task(tid, schedule="whenever")


# ------------------------------------------------------------------ matching a new request
def test_new_request_matches_recipe(tmp_path):
    store, box, tid = _fake_task(tmp_path)
    eng = _engine(store, box)
    a = eng.create_from_task(tid)["automation"]
    assert eng.match("电信金豆签到")["id"] == a["id"]
    assert eng.match("帮我做一下中国电信金豆签到")["id"] == a["id"]
    assert eng.match("再跑一下 ct-jindou-sign 那个脚本")["id"] == a["id"]
    assert eng.match(f"【自动化 {a['id']}】定时执行")["id"] == a["id"]
    assert eng.match("运行这个脚本") is None                     # the original words are too generic to match
    assert eng.match("京东签到") is None and eng.match("写一份周报") is None
    task = SimpleNamespace(id="task-new", prompt="电信金豆签到", machine_id="vm-1", source="chat")
    store.create_task({"id": "task-new", "prompt": "电信金豆签到", "machine_id": "vm-1", "status": "queued"})
    block, vals = eng.for_new_task(task)
    assert "REPLAY IT FIRST" in block and RUN in block and "{{password}}" in block and PW not in block
    assert vals == {"password": PW}
    assert store.kv_get("task_automation:task-new") == a["id"] and eng.get(a["id"])["uses"] == 1
    # a 继续 run of the source task itself is not told to replay
    store.create_task({"id": "task-cont", "prompt": "电信金豆签到 再看看", "machine_id": "vm-1", "status": "queued",
                       "continues": tid})
    assert eng.for_new_task(SimpleNamespace(id="task-cont", prompt="电信金豆签到 再看看", machine_id="vm-1",
                                            source="chat")) == ("", {})


# ------------------------------------------------------------------ direct replay (no model) and fallback
class _Comp:
    def __init__(self, code=0, out=""):
        self.code, self.out, self.cmds = code, out, []

    async def execute(self, action, payload, observe=False, timeout=0):
        self.cmds.append(payload["command"])
        return SimpleNamespace(success=self.code == 0, result={"exit_code": self.code, "stdout": self.out}, error=None)


def test_direct_routine_run_without_model(tmp_path):
    store, box, tid = _fake_task(tmp_path)
    comp = _Comp(0, f"login {PHONE} pw {PW}\n签到成功 +10 金豆")
    submitted = []

    async def submit(*a, **k):
        submitted.append((a, k))
        return {"task": {"id": "t-agent", "thread_id": "thr-x"}}

    async def event_all(msg):
        return None
    eng = _engine(store, box, computer=lambda mid: comp, submit=submit, _event_all=event_all, cloud=None)
    out = eng.create_from_task(tid)
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["direct"] and not submitted
    assert comp.cmds == [RUN.replace("{{phone}}", PHONE).replace("{{password}}", PW)]
    t = store.task(res["task"]["id"])
    assert t["status"] == "succeeded" and "签到成功" in t["result"] and PW not in t["result"]
    assert store.get("routines", out["routine"]["id"])["last_task_id"] == t["id"]
    # the replay fails -> the agent gets the routine prompt plus the error
    comp.code, comp.out = 1, "Traceback (most recent call last): login failed"
    res = asyncio.run(eng.fire(store.get("routines", out["routine"]["id"])))
    assert res["direct"] is False and submitted
    assert "直接重放刚刚失败" in submitted[0][0][0] and PW not in submitted[0][0][0]


def test_scheduler_uses_direct_run(tmp_path):
    from aiw_api.scheduler import Scheduler
    store, box, tid = _fake_task(tmp_path)
    comp = _Comp(0, "签到成功")

    async def submit(*a, **k):
        raise AssertionError("no agent task for a direct recipe that works")

    async def event_all(msg):
        return None
    eng = _engine(store, box, computer=lambda mid: comp, submit=submit, _event_all=event_all, cloud=None)
    out = eng.create_from_task(tid)
    sch = Scheduler(store, eng.sessions, SimpleNamespace())
    sch.automation = eng
    store.update("routines", out["routine"]["id"], next_run=time.time() - 1)
    asyncio.run(sch.run_due())
    r = store.get("routines", out["routine"]["id"])
    assert comp.cmds and r["next_run"] > time.time() and store.task(r["last_task_id"])["status"] == "succeeded"


def test_non_direct_routine_goes_to_agent(tmp_path):
    store, box, tid = _fake_task(tmp_path, with_vault=False)
    eng = _engine(store, box, computer=lambda mid: _Comp())
    out = eng.create_from_task(tid)
    assert not out["automation"]["direct"] and out["warnings"]
    assert asyncio.run(eng.fire(out["routine"])) is None        # the scheduler then submits the normal agent task


# ------------------------------------------------------------------ full stack: API, chat tool, in-task tool, offer
@pytest.fixture
async def stack(tmp_path, monkeypatch):
    monkeypatch.setenv("VM_AGENT_FILES_ROOT", str(tmp_path / "vmfiles"))
    monkeypatch.setenv("AIW_PLAN_GATE", "0")
    backend = MockBackend()
    ready, stop = asyncio.Event(), asyncio.Event()
    t = asyncio.create_task(serve("127.0.0.1", PORT, Router(backend), "agent-secret", ready, stop))
    await ready.wait()
    s = Settings(api_token="api-secret", agent_token="agent-secret", db_path=str(tmp_path / "db.sqlite"),
                 artifacts_dir=str(tmp_path / "artifacts"))
    s.machines = [MachineConfig(id="ai-linux-001", provider="proxmox", provider_vm_id="100",
                                agent_endpoint=f"ws://127.0.0.1:{PORT}", desktop_http="http://127.0.0.1:1")]
    scripts = []
    app = build_app(s, llm_factory=lambda: LLMRouter([ScriptedProvider(scripts.pop(0) if scripts else [("done", {"summary": "ok"})])]))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                               headers={"Authorization": "Bearer api-secret"})
    yield client, scripts, app
    await client.aclose()
    U.set_sink(None)
    stop.set(); await t


async def _wait(client, tid, timeout=15):
    for _ in range(int(timeout / 0.1)):
        t = (await client.get(f"/api/tasks/{tid}")).json()
        if t["status"] in ("succeeded", "failed", "stopped"):
            return t
        await asyncio.sleep(0.1)
    raise AssertionError("task did not finish")


async def test_tools_registered_and_in_task_automation(stack):
    client, scripts, app = stack
    chat_tools = await app.state.chat.tools()
    assert "make_automation" in chat_tools and chat_tools["make_automation"][0]["name"] == "make_automation"
    scripts.append([("shell", {"command": "mkdir -p ~/workspace/demo-sign && cd ~/workspace/demo-sign && "
                                          "printf 'print(\"签到成功\")' > sign.py && echo ok"}),
                    ("shell", {"command": "cd ~/workspace/demo-sign && python3 sign.py"}),
                    ("done", {"summary": "示例站签到成功"})])
    r = (await client.post("/api/tasks", json={"prompt": "运行这个签到脚本", "machine_id": "ai-linux-001"})).json()
    tid = r["task"]["id"]
    t = await _wait(client, tid)
    assert t["status"] == "succeeded", t
    await asyncio.sleep(0.3)
    pv = (await client.get(f"/api/tasks/{tid}/automation")).json()
    assert pv["recipe"]["run"] == "cd ~/workspace/demo-sign && python3 sign.py"
    assert pv["offer"] and pv["offer"]["label"] == "设为自动化"   # a 签到 task that worked: the one-tap suggestion
    evs = app.state.store.events(t["session_id"])
    assert any((e.get("data") or {}).get("automation_offer") for e in evs)
    # in the same task: 「把刚刚跑通的建成自动签到」 -> the agent calls make_automation
    scripts.append([("make_automation", {"name": "示例站签到"}), ("done", {"summary": "已建好"})])
    c = (await client.post(f"/api/tasks/{tid}/continue", json={"text": "把刚刚跑通的建成自动签到"})).json()
    cid = (c.get("task") or {}).get("id") or c.get("id")
    await _wait(client, cid)
    autos = (await client.get("/api/automations")).json()
    assert len(autos) == 1 and autos[0]["name"] == "示例站签到" and autos[0]["source_task"] == tid
    assert autos[0]["routine"]["schedule"] == "daily 08:00" and autos[0]["direct"]
    routines = (await client.get("/api/routines")).json()
    assert routines[0]["automation_id"] == autos[0]["id"]
    # API: set from the task directly (same automation, new schedule)
    out = (await client.post(f"/api/tasks/{tid}/automate", json={"schedule": "every 2h"})).json()
    assert out["automation"]["id"] == autos[0]["id"] and out["routine"]["schedule"] == "every 2h"
    assert (await client.post("/api/tasks/nope/automate", json={})).status_code == 404
    # a later request that matches gets the recipe (system prompt) and runs straight through
    scripts.append([("done", {"summary": "ok"})])
    r2 = (await client.post("/api/tasks", json={"prompt": "示例站签到", "machine_id": "ai-linux-001"})).json()
    t2 = await _wait(client, r2["task"]["id"])
    assert app.state.store.kv_get(f"task_automation:{r2['task']['id']}") == autos[0]["id"]
    assert any((e["data"] or {}).get("automation_replay") for e in app.state.store.events(t2["session_id"]))
    # the routine's 现在运行: a one-command recipe runs on the computer without the model
    rr = (await client.post(f"/api/routines/{routines[0]['id']}/run")).json()
    assert rr["direct"] is True, rr
    done = (await client.get(f"/api/tasks/{rr['task']['id']}")).json()
    assert done["status"] == "succeeded" and "签到成功" in done["result"] and done["source"] == "routine"
    # delete
    assert (await client.delete(f"/api/automations/{autos[0]['id']}")).json()["ok"]
    assert (await client.get("/api/automations")).json() == [] and (await client.get("/api/routines")).json() == []
