"""v4.0.0 聊天上传脚本 -> 自动化 (no earlier task): the user sends sign.py with 「每天 8 点运行这个脚本，自动签到」; AIW
starts a task that copies it to the computer, asks for credentials, trial-runs it and calls make_automation with the
schedule read from the words."""
import asyncio
import os

import pytest
from aiw_api import automation as AU
from aiw_api import cron
from test_chat import FakeChat, stack, wait_for  # noqa: F401  (the same app + fake model)


# ------------------------------------------------------------------ schedule words
@pytest.mark.parametrize("words,want", [
    ("每天 8 点运行这个脚本，自动签到", "daily 08:00"),
    ("每天早上7:30", "daily 07:30"),
    ("每天晚上9点半跑一下", "daily 21:30"),
    ("每天下午三点一刻", "daily 15:15"),
    ("每晚11点", "daily 23:00"),
    ("每天中午12点", "daily 12:00"),
    ("每 2 小时", "every 2h"),
    ("每隔30分钟跑一次", "every 30m"),
    ("每半小时", "every 30m"),
    ("每小时签一次", "every 1h"),
    ("每周一 9 点", "0 9 * * 1"),
    ("每周一和周三早上8点", "0 8 * * 1,3"),
    ("工作日 8:30", "30 8 * * 1-5"),
    ("按 0 8 * * * 跑", "0 8 * * *"),
    ("daily 09:00", "daily 09:00"),
    ("every 2h", "every 2h"),
    ("运行这个脚本", None),
    ("8点运行", None),
])
def test_schedule_from_words(words, want):
    assert cron.from_text(words) == want
    if want:
        cron.validate(want)


def test_schedule_helpers():
    assert cron.from_text("8点运行", default_daily=True) == "daily 08:00"
    assert cron.describe("daily 08:00") == "每天 08:00"
    assert cron.describe("every 2h") == "每 2 小时"
    assert cron.describe("30 8 * * 1-5") == "工作日 08:30"
    assert AU.schedule_of("每天早上7:30") == "daily 07:30"     # the model may pass the user's words
    assert AU.schedule_of("every 2h") == "every 2h"
    assert AU.schedule_of(None, "每 3 小时跑一次") == "every 3h"
    assert AU.schedule_of(None) is None and AU.schedule_of("none") == "none"
    with pytest.raises(ValueError):
        AU.schedule_of("随便什么时候")


def test_wants_script_automation():
    py = [{"name": "sign.py"}]
    assert AU.wants_script_automation("每天 8 点运行这个脚本，自动签到", py)
    assert AU.wants_script_automation("把这个脚本设成定时任务", [{"name": "backup.sh"}])
    assert AU.wants_script_automation("每 2 小时跑一次", py)
    assert not AU.wants_script_automation("运行这个脚本", py)              # a one-off run stays a normal task
    assert not AU.wants_script_automation("帮我看看这个脚本为什么报错", py)
    assert not AU.wants_script_automation("每天 8 点运行这个", [{"name": "photo.png"}])
    assert not AU.wants_script_automation("每天 8 点运行这个脚本", [])


def test_task_prompt_has_trial_run_and_schedule():
    p = AU.script_task_prompt("签到（sign.py）", "daily 08:00", "~/workspace/uploads/sign.py", "sign.py", "每天 8 点运行")
    assert AU.SCRIPT_MARK in p and "~/workspace/uploads/sign.py" in p and "~/workspace/automations/sign/" in p
    assert "试运行" in p and "ask_user" in p and "secret" in p and "{{password}}" in p
    assert "make_automation(name='签到（sign.py）', schedule='daily 08:00')" in p and "每天 08:00" in p


# ------------------------------------------------------------------ full flow
def _upload(tmp_path, name="sign.py", body=b'print("\xe7\xad\xbe\xe5\x88\xb0\xe6\x88\x90\xe5\x8a\x9f")\n'):
    up = tmp_path / "artifacts" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    f = up / f"1700000000-{name}"
    f.write_bytes(body)
    return {"name": name, "artifact": str(f)}


DIR = "~/workspace/automations/aiwtest-sign"
SETUP = (f"mkdir -p {DIR} && (cp ~/workspace/uploads/sign.py {DIR}/ 2>/dev/null || "
         f"printf 'print(\"签到成功\")' > {DIR}/sign.py) && echo ok")
RUN = f"cd {DIR} && python3 sign.py"


async def _done(client, tid, app=None):
    async def ok():
        t = (await client.get(f"/api/tasks/{tid}")).json()
        return t if t["status"] in ("succeeded", "failed", "stopped") else None
    try:
        return await wait_for(ok, 20)
    except AssertionError:
        t = (await client.get(f"/api/tasks/{tid}")).json()
        evs = [(e["type"], str(e.get("data"))[:300]) for e in app.state.store.events(t["session_id"])] if app else []
        raise AssertionError(f"task stuck: {t['status']} {evs}")


async def test_upload_script_in_chat_becomes_automation(stack, tmp_path):
    client, app, scripts, fake = stack
    fake.route = "chat"                      # the rule decides, not the classifier
    scripts.append([("shell", {"command": SETUP}), ("shell", {"command": RUN}),
                    ("make_automation", {"name": "示例签到"}),   # no schedule: the one from the user's words is used
                    ("done", {"summary": "试运行成功：签到成功；已设为每天 07:30 自动运行"})])
    seen = {}
    real = app.state.chat.start_task

    async def spy(prompt, title="", machine_id=None, attachments=None, **kw):
        seen.update(prompt=prompt, att=attachments)
        return await real(prompt, title, machine_id, attachments, **kw)
    app.state.chat.start_task = spy
    r = (await client.post("/api/chat/send", json={"text": "每天早上7:30运行这个脚本，自动签到",
                                                   "attachments": [_upload(tmp_path)], "stream": False})).json()
    route = [e["data"] for e in r["events"] if e["event"] == "route"][0]
    assert route["route"] == "task" and route.get("script_automation")
    card = next(m for m in r["messages"] if m["kind"] == "task")
    note = r["messages"][-1]
    assert "每天 07:30" in note["text"] and "试运行" in note["text"]
    assert note["data"]["script_automation"]["schedule"] == "daily 07:30"
    assert not [c for c in fake.completes if "ROUTE" in c[0]]
    p = seen["prompt"]
    assert AU.SCRIPT_MARK in p and "试运行" in p and "make_automation" in p and "schedule='daily 07:30'" in p
    assert "~/workspace/uploads/sign.py" in p and seen["att"][0]["name"] == "sign.py"
    tid = card["data"]["task_id"]
    t = await _done(client, tid, app)
    assert t["status"] == "succeeded", t
    autos = (await client.get("/api/automations")).json()
    assert len(autos) == 1, autos
    a = autos[0]
    assert a["name"] == "示例签到" and a["source_task"] == tid and a["direct"]
    assert a["routine"]["schedule"] == "daily 07:30"
    assert a["recipe"]["run"] == RUN
    assert a["recipe"]["goal"].startswith("定时运行用户上传的脚本 sign.py")   # the user's goal, not the setup steps
    assert AU.SCRIPT_MARK not in a["routine"]["prompt"] and "make_automation" not in a["routine"]["prompt"]


async def test_chat_tool_with_attachment_starts_the_setup_task(stack, tmp_path):
    client, app, scripts, fake = stack
    chat = app.state.chat
    chat.add("user", "text", "这个脚本帮我弄成自动的", {"attachments": [_upload(tmp_path, "checkin.sh", b"echo ok\n")]})
    seen = {}
    real = chat.start_task

    async def spy(prompt, title="", machine_id=None, attachments=None, **kw):
        seen.update(prompt=prompt, att=attachments, title=title)
        return await real(prompt, title, machine_id, attachments, **kw)
    chat.start_task = spy
    tools = await chat.tools()
    schema, call = tools["make_automation"]
    assert "file" in schema["parameters"]["properties"] and "schedule" in schema["parameters"]["properties"]
    out = await call({"file": "checkin.sh", "schedule": "每 2 小时", "args": "--quiet"})
    assert "已开始任务" in out and "每 2 小时" in out
    assert "schedule='every 2h'" in seen["prompt"] and "--quiet" in seen["prompt"]
    assert seen["att"][0]["name"] == "checkin.sh" and seen["att"][0]["artifact"].endswith("checkin.sh")
    assert "~/workspace/uploads/checkin.sh" in seen["prompt"]
    tid = [m for m in chat._recent_rows(20) if m["kind"] == "task"][-1]["data"]["task_id"]
    spec = app.state.store.kv_get(f"script_automation:{tid}")
    assert spec["schedule"] == "every 2h" and spec["filename"] == "checkin.sh"
    # no file named, the latest message carries the script: same flow, default 08:00
    chat.add("user", "text", "设成自动化", {"attachments": [_upload(tmp_path, "daily.py", b"print(1)\n")]})
    out = await call({})
    assert "每天 08:00" in out and "schedule='daily 08:00'" in seen["prompt"] and seen["att"][0]["name"] == "daily.py"
    tid2 = [m for m in chat._recent_rows(20) if m["kind"] == "task"][-1]["data"]["task_id"]
    assert tid2 != tid and app.state.store.kv_get(f"script_automation:{tid2}")["schedule"] == "daily 08:00"
    # a file that was never sent
    assert "没有找到附件" in await call({"file": "nope.py"})
    # a bad time is said plainly
    assert "看不懂" in await call({"file": "daily.py", "schedule": "随便"})


def test_setup_task_never_matches_a_saved_recipe(tmp_path):
    from test_v4000_task_automation import _engine, _fake_task
    store, box, tid = _fake_task(tmp_path)
    au = _engine(store, box)
    au.create_from_task(tid, name="电信金豆签到")
    assert au.match("电信金豆签到")
    assert au.match(AU.script_task_prompt("电信金豆签到", "daily 08:00", "~/workspace/uploads/a.py", "a.py")) is None


def test_os_env_switch(monkeypatch):
    monkeypatch.setenv("AIW_SCRIPT_AUTOMATION", "0")
    assert not AU.wants_script_automation("每天 8 点运行这个脚本", [{"name": "sign.py"}])
    assert os.environ["AIW_SCRIPT_AUTOMATION"] == "0"
