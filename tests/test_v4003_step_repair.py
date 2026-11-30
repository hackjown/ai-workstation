"""v4.0.3 自动化分步重放 + 单步修复: a recipe is an ordered list of steps with versions; replay runs them without the
model; a broken step gets one narrow model call per attempt, a repaired run is saved as the next version, a repair that
fails falls back to the agent task; secrets never reach the repair prompt; any version can be restored."""
import asyncio
import json
import os
import time
import uuid
from types import SimpleNamespace

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_AUTOMATION_UI_PAUSE"] = "0"

import httpx
import pytest
from fastapi import FastAPI
from aiw_api import automation as AU
from aiw_api import automation_steps as ST
from aiw_api.crypto import SecretBox
from aiw_api.store import Store

PW = "S3cret-Pw!9"
PHONE = "13800138000"
DIR = "~/workspace/ct-jindou-sign"
RUN = f"cd {DIR} && PHONE={{{{phone}}}} PASSWORD={{{{password}}}} python3 sign.py"
RUN2 = f"cd {DIR} && PHONE={{{{phone}}}} PASSWORD={{{{password}}}} python3 sign_v2.py"


def _ev(store, sid, typ, **data):
    store.add_event({"id": uuid.uuid4().hex, "session_id": sid, "type": typ, "step": None, "data": data, "ts": time.time()})
    time.sleep(0.001)


def _call(store, sid, tool, args, ok=True, result=None):
    _ev(store, sid, "agent.decision", tool=tool, args=args, thought="")
    _ev(store, sid, "agent.action_result", tool=tool, success=ok, error=None if ok else "x", result=result or {})


def _base(tmp_path, prompt):
    store = Store(str(tmp_path / "a.db"))
    box = SecretBox(store, str(tmp_path))
    store.upsert_machine({"id": "vm-1", "provider": "proxmox", "provider_vm_id": "1", "agent_endpoint": "ws://x"})
    tid = "task-" + uuid.uuid4().hex[:8]
    store.create_task({"id": tid, "prompt": prompt, "machine_id": "vm-1", "status": "queued"})
    sid = store.create_session("vm-1", tid)
    store.set_task_session(tid, sid)
    return store, box, tid, sid


def _form(store, box, tid, sid):
    form = {"kind": "form", "title": "电信账号", "fields": [
        {"key": "phone", "label": "手机号", "type": "tel", "secret": False},
        {"key": "password", "label": "服务密码", "type": "password", "secret": True}]}
    _ev(store, sid, "agent.input_required", question="电信账号", options=[], form=form)
    _ev(store, sid, "agent.input_answered", answer=json.dumps({"phone": PHONE, "password": "••••"}))
    AU.capture_form(store, box, tid, form, json.dumps({"phone": PHONE, "password": PW}))


def _shell_task(tmp_path):
    store, box, tid, sid = _base(tmp_path, "运行这个脚本，电信金豆签到")
    _call(store, sid, "shell", {"command": f"ls {DIR}"}, result={"exit_code": 0, "stdout": "sign.py"})
    _call(store, sid, "shell", {"command": f"cd {DIR} && pip install -r requirements.txt"}, result={"exit_code": 0})
    _form(store, box, tid, sid)
    _call(store, sid, "shell", {"command": RUN}, result={"exit_code": 0, "stdout": "签到成功"})
    store.update_task(tid, "succeeded", "中国电信金豆签到成功")
    return store, box, tid


def _browser_task(tmp_path, with_vision=False):
    store, box, tid, sid = _base(tmp_path, "在示例站签到")
    _form(store, box, tid, sid)
    _call(store, sid, "browser_open", {"url": "https://example.test/login"})
    _call(store, sid, "browser_fill", {"field": "手机号", "text": "{{phone}}"})
    _call(store, sid, "browser_fill", {"field": "密码", "text": "{{password}}", "submit": True})
    _call(store, sid, "browser_click", {"text": "签到"}, ok=False)             # failed attempt: not a step
    _call(store, sid, "browser_click", {"text": "签到"})
    _call(store, sid, "browser_click", {"text": "签到"})                       # same click twice in a row: one step
    if with_vision:
        _call(store, sid, "click_element", {"target": "红色的领取按钮"})
    store.update_task(tid, "succeeded", "示例站签到成功")
    return store, box, tid


class _Comp:
    """A computer: shell by a rule, browser actions by a rule, page text for the replayer's screen read."""

    def __init__(self, shell=None, ui=None, page="签到成功"):
        self.shell, self.ui, self.page, self.calls = shell, ui, page, []

    async def execute(self, action, payload, observe=False, timeout=0):
        if action == "shell.exec" and "AIWPY" in payload["command"]:
            return SimpleNamespace(success=True, result={"exit_code": 0, "stdout": self.page}, error=None)
        self.calls.append((action, dict(payload)))
        if action == "shell.exec":
            code, out = self.shell(payload["command"]) if self.shell else (0, "ok")
            return SimpleNamespace(success=code == 0, result={"exit_code": code, "stdout": out}, error=None)
        ok, err = self.ui(action, payload) if self.ui else (True, "")
        return SimpleNamespace(success=ok, result={}, error=err or None)


class _LLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def complete(self, system, user, max_tokens):
        self.calls.append((system, user))
        a = self.answers.pop(0) if self.answers else {"steps": [], "reason": "修不了"}
        return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)


class _Notifier:
    def __init__(self):
        self.sent = []

    async def notify(self, kind, title, body="", **kw):
        self.sent.append((kind, title, body))


def _engine(store, box, comp, llm=None, notifier=None, submitted=None):
    async def submit(prompt, mid=None, **k):
        submitted.append(prompt)
        return {"task": {"id": "t-agent", "thread_id": "thr-x"}}

    async def event_all(msg):
        return None
    sessions = SimpleNamespace(secrets=box, store=store, computer=lambda mid: comp, submit=submit, _event_all=event_all,
                               cloud=None, busy_session=lambda mid: None)
    eng = AU.Automation(store, sessions, None, box, notifier)
    eng.llm = llm
    return eng


def _dump(store) -> str:
    rows = []
    for t in ("automations", "automation_versions", "routines", "kv", "tasks"):
        rows.extend(store._x(f"SELECT * FROM {t}"))
    return json.dumps(rows, ensure_ascii=False)


# ------------------------------------------------------------------ step extraction
def test_steps_extracted(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    r = AU.extract_recipe(store, tid)
    assert r["plan"] == [{"kind": "shell", "command": RUN, "role": "run"}] and r["direct"]

    (tmp_path / "b").mkdir()
    store2, box2, tid2 = _browser_task(tmp_path / "b")
    r2 = AU.extract_recipe(store2, tid2)
    assert r2["plan"] == [{"kind": "browser", "op": "open", "url": "https://example.test/login"},
                          {"kind": "browser", "op": "fill", "field": "手机号", "text": "{{phone}}", "submit": False},
                          {"kind": "browser", "op": "fill", "field": "密码", "text": "{{password}}", "submit": True},
                          {"kind": "browser", "op": "click", "text": "签到"}]
    assert r2["direct"] and PW not in json.dumps(r2, ensure_ascii=False)
    (tmp_path / "c").mkdir()
    store3, box3, tid3 = _browser_task(tmp_path / "c", with_vision=True)
    r3 = AU.extract_recipe(store3, tid3)
    assert r3["plan"][-1] == {"kind": "agent", "tool": "click_element", "args": {"target": "红色的领取按钮"}}
    assert not r3["direct"]                                    # a vision click has no direct path: the agent replays it
    # an automation saved before v4.0.3 (no plan) replays its run command as a one-step plan
    assert ST.plan_of({"run": RUN}) == [{"kind": "shell", "command": RUN, "role": "run"}]


# ------------------------------------------------------------------ replay success
def test_replay_runs_every_step_without_model(tmp_path):
    (tmp_path / "b").mkdir()
    store, box, tid = _browser_task(tmp_path / "b")
    comp = _Comp()
    llm = _LLM()
    eng = _engine(store, box, comp, llm=llm, submitted=[])
    out = eng.create_from_task(tid)
    a = out["automation"]
    assert a["version"] == 1 and a["direct"]
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["direct"] and not res["repaired"] and llm.calls == []
    assert [c[0] for c in comp.calls] == ["browser.open", "browser.fill", "browser.fill", "browser.click"]
    assert comp.calls[2][1] == {"field": "密码", "text": PW, "submit": True}   # the placeholder filled at run time
    assert eng.get(a["id"])["version"] == 1
    assert "直接重放成功" in store.task(res["task"]["id"])["result"]


# ------------------------------------------------------------------ a broken step repaired, saved as a new version
def test_failing_step_repaired_and_saved_as_new_version(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    comp = _Comp(shell=lambda c: (0, f"签到成功 +10 金豆 (pw {PW})") if "sign_v2.py" in c
                 else (2, "python3: can't open file 'sign.py': [Errno 2] No such file or directory"))
    llm = _LLM({"steps": [{"kind": "shell", "command": RUN2}], "reason": "脚本改名为 sign_v2.py"})
    notifier, submitted = _Notifier(), []
    eng = _engine(store, box, comp, llm=llm, notifier=notifier, submitted=submitted)
    out = eng.create_from_task(tid)
    aid = out["automation"]["id"]
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["direct"] and not submitted and len(llm.calls) == 1
    assert res["repaired"] == "第 1 步失败，已自动修复并保存为 v2" and res["version"] == 2
    a = eng.get(aid)
    assert a["version"] == 2 and a["recipe"]["run"] == RUN2
    assert a["recipe"]["plan"] == [{"kind": "shell", "command": RUN2, "role": "run"}]
    t = store.task(res["task"]["id"])
    assert "已自动修复并保存为 v2" in t["result"] and PW not in t["result"]
    assert notifier.sent and notifier.sent[0][2] == "第 1 步失败，已自动修复并保存为 v2"
    assert RUN2 in store.get("routines", out["routine"]["id"])["prompt"]
    vs = eng.versions(aid)
    assert vs["current"] == 2 and [v["version"] for v in vs["versions"]] == [2, 1]
    assert "sign_v2.py" in vs["versions"][0]["note"] and "改名" in vs["versions"][0]["note"]
    assert vs["versions"][0]["source"] == "repair"
    # the next run uses v2 straight away: no model
    comp.calls.clear()
    res2 = asyncio.run(eng.fire(store.get("routines", out["routine"]["id"])))
    assert not res2["repaired"] and len(llm.calls) == 1 and comp.calls[0][1]["command"].endswith("sign_v2.py")
    assert PW not in _dump(store)


def test_ui_step_repaired_with_screen_text(tmp_path):
    (tmp_path / "b").mkdir()
    store, box, tid = _browser_task(tmp_path / "b")
    comp = _Comp(ui=lambda act, p: (False, "找不到「签到」") if act == "browser.click" and p["text"] == "签到" else (True, ""),
                 page="欢迎 13800138000 · 立即签到 · 我的金豆")
    llm = _LLM({"steps": [{"kind": "browser", "op": "click", "text": "立即签到"}], "reason": "按钮改名为「立即签到」"})
    eng = _engine(store, box, comp, llm=llm, notifier=_Notifier(), submitted=[])
    out = eng.create_from_task(tid)
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["repaired"] == "第 4 步失败，已自动修复并保存为 v2"
    prompt = llm.calls[0][1]
    body = json.loads(prompt)
    assert body["failed_step"] == {"kind": "browser", "op": "click", "text": "签到"}
    assert body["previous_step"]["field"] == "密码" and body["next_step"] is None
    assert "立即签到" in body["screen_text"] and "找不到" in body["error_output"]
    assert PHONE not in prompt and "{{phone}}" in prompt                # an input value shown as its placeholder
    assert eng.get(out["automation"]["id"])["recipe"]["plan"][-1]["text"] == "立即签到"


# ------------------------------------------------------------------ the repair fails -> the agent task
def test_repair_failure_falls_back_to_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_AUTOMATION_REPAIR_TRIES", "2")
    store, box, tid = _shell_task(tmp_path)
    comp = _Comp(shell=lambda c: (1, "Traceback (most recent call last): 登录失败"))
    llm = _LLM({"steps": [{"kind": "shell", "command": RUN2}], "reason": "试试 v2"}, "我不知道")
    submitted = []
    eng = _engine(store, box, comp, llm=llm, submitted=submitted)
    out = eng.create_from_task(tid)
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["direct"] is False and len(submitted) == 1 and len(llm.calls) == 2   # 2 tries, then the agent
    assert "直接重放刚刚失败了（第 1 步" in submitted[0] and "自动修复试了 2 次" in submitted[0]
    assert PW not in submitted[0]
    assert eng.get(out["automation"]["id"])["version"] == 1                  # nothing saved
    # no model at all (AIW test stacks, no small model): straight to the agent, as in v4.0.0
    eng.llm = None
    submitted.clear()
    asyncio.run(eng.fire(store.get("routines", out["routine"]["id"])))
    assert len(submitted) == 1 and "自动修复试了" not in submitted[0]


def test_unsafe_repair_rejected(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    comp = _Comp(shell=lambda c: (0, "ok") if "sudo" in c else (1, "Error: permission denied"))
    llm = _LLM({"steps": [{"kind": "shell", "command": "sudo rm -rf /var/lib/x && " + RUN}]},
               {"steps": [{"kind": "shell", "command": RUN.replace("{{password}}", "{{token}}")}]})
    submitted = []
    eng = _engine(store, box, comp, llm=llm, submitted=submitted)
    out = eng.create_from_task(tid)
    res = asyncio.run(eng.fire(out["routine"]))
    assert res["direct"] is False and submitted                               # neither repair ran
    assert not any("sudo" in c[1].get("command", "") or "{{token}}" in c[1].get("command", "") for c in comp.calls)
    # the recipe's own recorded setup command is allowed as a repair
    steps, _ = ST.parse_repair(json.dumps({"steps": [{"kind": "shell", "command": f"cd {DIR} && pip install -r requirements.txt"},
                                                     {"kind": "shell", "command": RUN}]}),
                               {"phone", "password"}, [f"cd {DIR} && pip install -r requirements.txt"],
                               {"kind": "shell", "command": RUN, "role": "run"})
    assert steps and steps[-1]["role"] == "run"


# ------------------------------------------------------------------ secrets
def test_secrets_never_in_repair_prompt(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    comp = _Comp(shell=lambda c: (1, f"Error: login {PHONE}/{PW} rejected, token={PW}"))
    llm = _LLM()
    eng = _engine(store, box, comp, llm=llm, submitted=[])
    out = eng.create_from_task(tid)
    asyncio.run(eng.fire(out["routine"]))
    assert len(llm.calls) == 2
    for system, user in llm.calls:
        assert PW not in user and PW not in system
        assert "{{password}}" in user                                          # the placeholder, never the value
    assert eng.last_replay["prompts"] and all(PW not in p for p in eng.last_replay["prompts"])


# ------------------------------------------------------------------ versions + rollback (API)
async def test_versions_and_rollback_api(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    comp = _Comp(shell=lambda c: (0, "签到成功") if "sign_v2.py" in c else (2, "No such file"))
    llm = _LLM({"steps": [{"kind": "shell", "command": RUN2}], "reason": "改名"})
    eng = _engine(store, box, comp, llm=llm, submitted=[])
    out = eng.create_from_task(tid)
    aid = out["automation"]["id"]
    await eng.fire(out["routine"])
    app = FastAPI()
    AU.mount(app, eng, lambda: True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        v = (await c.get(f"/api/automations/{aid}/versions")).json()
        assert v["current"] == 2 and [x["version"] for x in v["versions"]] == [2, 1] and v["versions"][0]["current"]
        assert (await c.get("/api/automations/nope/versions")).status_code == 404
        a = (await c.post(f"/api/automations/{aid}/rollback", json={"version": 1})).json()
        assert a["version"] == 1 and a["recipe"]["run"] == RUN and a["direct"]
        assert RUN in store.get("routines", out["routine"]["id"])["prompt"]
        v = (await c.get(f"/api/automations/{aid}/versions")).json()
        assert v["current"] == 1 and [x["version"] for x in v["versions"]] == [2, 1]   # history kept
        assert (await c.post(f"/api/automations/{aid}/rollback", json={"version": 9})).status_code == 400
        assert (await c.post(f"/api/automations/{aid}/rollback", json={"version": "x"})).status_code == 400
        lst = (await c.get("/api/automations")).json()
        assert lst[0]["version"] == 1
    # a repair after a rollback becomes v3 (the numbers only grow)
    llm.answers.append({"steps": [{"kind": "shell", "command": RUN2}], "reason": "改名"})
    res = await eng.fire(store.get("routines", out["routine"]["id"]))
    assert res["version"] == 3 and eng.get(aid)["version"] == 3
    eng.delete(aid)
    assert store._x("SELECT * FROM automation_versions") == []


def test_old_automation_backfilled_as_v1(tmp_path):
    store, box, tid = _shell_task(tmp_path)
    eng = _engine(store, box, _Comp(), submitted=[])
    aid = eng.create_from_task(tid)["automation"]["id"]
    store._x("DELETE FROM automation_versions")   # as if saved by v4.0.0
    eng2 = _engine(store, box, _Comp(), submitted=[])
    assert eng2.versions(aid)["versions"][0]["version"] == 1 and eng2.get(aid)["version"] == 1
