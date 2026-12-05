"""v4.0.22 手机定时操作 + 演示学习: a routine aimed at the iPhone fires a phone task (locked phone fails fast with a
clear notice); a recipe of phone steps replays on the phone with zero model calls (the 什么值得买 签到 example), a
missing label gets the one-step repair with the AX tree and is saved as the next version; a demonstration (AX
snapshots or a screen-recording video -> ffmpeg keyframes) becomes a draft plan through one (mocked) model call;
web / iOS / build wiring."""
import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_PHONE_WAIT_SCALE"] = "0"
os.environ["AIW_PHONE_STEP_PAUSE"] = "0"

import pytest

from aiw_api import automation as AU
from aiw_api import automation_steps as ST
from aiw_api import device_bridge as DB
from aiw_api import phone_schedule as PSCH
from aiw_api import phone_steps as PS
from aiw_api.scheduler import Scheduler
from aiw_api.store import Store

ROOT = Path(__file__).resolve().parent.parent
SMZDM = "com.smzdm.client.ios"
PHONE = "iphone:ts"


def _jpeg_b64(color=(200, 200, 200)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (59, 128), color).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


class FakePhone(DB.DeviceHub):
    """A ui.control phone: 什么值得买 with a 签到 button top right; long-pressing it shows 签到成功."""

    def __init__(self, store, locked=False, button="签到", lock_supported=True):
        super().__init__(store, ttl=5)
        self.locked, self.button, self.lock_supported = locked, button, lock_supported
        self.fg, self.signed, self.calls = "com.apple.springboard", False, []

    def tree(self):
        if self.fg != SMZDM:
            return '[0] application "SpringBoard" (0,0,390,844)\n[1]   icon "什么值得买" (20,100,60,60) tap'
        lines = ['[0] application "什么值得买" (0,0,390,844)', '[1]   staticText "推荐" (20,50,40,20)',
                 '[2]   button "搜索" (80,50,200,30) tap', f'[3]   button "{self.button}" (330,50,50,30) tap',
                 '[4]   button "我的" (300,780,60,40) tap']
        if self.signed:
            lines.append('[5]   staticText "签到成功 +10 金币" (100,400,190,30)')
        return "\n".join(lines)

    async def call(self, tool, args, ttl=None, device_id="", fast=False):
        return await self._call(tool, args or {}, ttl, device_id, fast)

    async def _call(self, tool, args, ttl, device_id, fast, cap=None):
        self.calls.append((tool, dict(args or {})))
        if tool == "ui_lock_state":
            if not self.lock_supported:
                return {"ok": False, "error": "这台手机不支持 ui_lock_state"}
            return {"ok": True, "result": {"locked": self.locked, "screen_on": True}}
        if self.locked and tool != "ui_screenshot":
            return {"ok": False, "error": "locked"}
        if tool == "ui_open_app":
            self.fg = args["bundle_id"]
            return {"ok": True, "result": {"opened": True, "bundle_id": self.fg, "foreground": self.fg,
                                           "tree": self.tree(), "changed": True}}
        if tool == "ui_tree":
            return {"ok": True, "result": {"text": self.tree(), "screen": [390, 844], "bundle_id": self.fg}}
        if tool == "ui_tap":
            hit = args.get("index") == 3 or (args.get("x", 0) > 320 and args.get("y", 999) < 90)
            if hit and self.fg == SMZDM and self.button and args.get("long_ms"):
                self.signed = True
            return {"ok": True, "result": {"changed": hit, "foreground": self.fg, "tree": self.tree()}}
        if tool == "ui_screenshot":
            return {"ok": True, "result": {"jpeg_b64": _jpeg_b64(), "width": 59, "height": 128, "scale": 1}}
        return {"ok": True, "result": {"changed": True, "tree": self.tree()}}


async def _noop(m):
    pass


async def _phone(store, **kw):
    hub = FakePhone(store, **kw)
    await hub.register("ts", "ios", ["ui.control"], _noop, "巨魔 iPhone")
    DB._HUBS[id(store)] = hub
    return hub


class _Notifier:
    def __init__(self):
        self.sent = []

    async def notify(self, kind, title, body="", **kw):
        self.sent.append((kind, title, body))


class _LLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def complete(self, system, user, max_tokens):
        self.calls.append((system, user))
        a = self.answers.pop(0) if self.answers else {"steps": [], "reason": "修不了"}
        return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)

    async def describe(self, system, user, image_b64, max_tokens=900):
        self.calls.append((system, user, len(image_b64)))
        a = self.answers.pop(0) if self.answers else {}
        return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)


def _env(tmp_path, llm=None):
    store = Store(str(tmp_path / "p.db"))
    submitted = []

    async def submit(prompt, mid=None, **k):
        submitted.append((prompt, mid, k))
        return {"task": {"id": "t-agent", "thread_id": "thr-x"}}

    async def event_all(msg):
        return None
    sessions = SimpleNamespace(store=store, secrets=None, submit=submit, _event_all=event_all, cloud=None,
                               busy_session=lambda mid: None, computer=lambda mid: None,
                               settings=SimpleNamespace(artifacts_dir=str(tmp_path / "art")), listeners=[])
    notifier = _Notifier()
    sch = Scheduler(store, sessions, notifier)
    auto = AU.Automation(store, sessions, sch, None, notifier)
    auto.llm = llm
    sch.automation = auto
    return store, sessions, notifier, sch, auto, submitted


EXAMPLE = [{"op": "open_app", "app": "什么值得买"},
           {"op": "long_press", "label": "签到", "duration": 1200},
           {"op": "expect", "text": "签到成功|已签到"}]


# ------------------------------------------------------------------ steps
def test_phone_steps_normalize_and_describe():
    p = PSCH.clean_plan(EXAMPLE)
    assert p[0] == {"kind": "phone", "op": "open_app", "app": "什么值得买", "bundle_id": SMZDM}
    assert p[1] == {"kind": "phone", "op": "long_press", "label": "签到", "duration": 1200}
    assert p[2]["op"] == "expect" and p[2]["text"] == "签到成功|已签到"
    assert ST.directly_runnable(p, set())
    assert ST.describe(p[1]) == "📱 长按「签到」" and "什么值得买" in ST.describe(p[0])
    assert ST.normalize_step({"kind": "phone", "op": "tap"}) is None              # no label, no position
    assert ST.normalize_step({"kind": "phone", "op": "tap", "x": 0.9, "y": 0.06})["x"] == 0.9
    with pytest.raises(ValueError):
        PSCH.clean_plan([{"kind": "shell", "command": "ls"}])
    nodes = PS.parse_tree(FakePhone(Store(":memory:")).tree())
    assert nodes[0]["label"] == "SpringBoard" and nodes[1]["tap"] and nodes[1]["frame"] == (20, 100, 60, 60)


# ------------------------------------------------------------------ the 什么值得买 example end to end
async def test_example_routine_replays_on_phone_without_model(tmp_path):
    llm = _LLM()
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, llm)
    hub = await _phone(store)
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "每天凌晨3点", PHONE)
    r = out["routine"]
    assert r["schedule"] == "daily 03:00" and r["machine_id"] == PHONE and r["automation_id"] == out["automation"]["id"]
    assert out["automation"]["direct"]
    # the scheduler fires it at 03:00
    store.update("routines", r["id"], next_run=time.time() - 1)
    await sch.run_due()
    tools = [c[0] for c in hub.calls]
    assert tools[0] == "ui_lock_state" and "ui_open_app" in tools and ("ui_tap", {"index": 3, "long_ms": 1200}) in hub.calls
    assert hub.signed and not submitted and llm.calls == []
    row = store.get("routines", r["id"])
    t = store.task(row["last_task_id"])
    assert t["status"] == "succeeded" and "直接重放成功" in t["result"] and "签到成功" in t["result"]
    shot = store.kv_get(f"phone_shot:{t['id']}")
    assert shot and os.path.isfile(shot[0]) and shot[0].endswith(".jpg")
    assert notifier.sent[-1][0] == "done" and "什么值得买签到" in notifier.sent[-1][1]
    assert row["next_run"] > time.time()


async def test_locked_phone_fails_fast(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, _LLM())
    hub = await _phone(store, locked=True)
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    assert res["locked"] and res["phone_error"] == "手机已锁屏，无法执行"
    assert [c[0] for c in hub.calls] == ["ui_lock_state"] and not submitted
    t = store.task(res["task"]["id"])
    assert t["status"] == "failed" and "手机已锁屏，无法执行" in t["result"] and "自动锁定" in t["result"]
    assert notifier.sent[-1][0] == "failed" and "没执行" in notifier.sent[-1][1]
    # a plain routine (agent task) on the locked phone: same fast failure, no task queued
    rid = store.insert("routines", {"name": "签到", "prompt": "打开什么值得买签到", "schedule": "daily 03:00",
                                    "machine_id": PHONE, "enabled": 1, "next_run": time.time() - 1})["id"]
    res2 = await sch.fire_routine(store.get("routines", rid))
    assert res2["locked"] and not submitted


async def test_routine_fires_phone_task(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = await _phone(store, lock_supported=False)   # an older aiw App: lock state unknown -> go ahead
    r = store.insert("routines", {"name": "每日签到", "prompt": "打开 iPhone 上的什么值得买，长按右上角签到",
                                  "schedule": "daily 03:00", "machine_id": PHONE, "enabled": 1, "next_run": time.time() - 1})
    await sch.run_due()
    assert submitted and submitted[0][1] == PHONE and submitted[0][2]["source"] == "routine"
    assert hub.calls[0][0] == "ui_lock_state"
    assert store.get("routines", r["id"])["last_task_id"] == "t-agent"


def test_scheduler_to_session_manager_keeps_phone_target(tmp_path):
    """Through the real SessionManager.submit: machine_fallback must not reroute iphone:<id> to a computer."""
    from fastapi.testclient import TestClient
    from llm_router import LLMRouter, ScriptedProvider
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="tok", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = []
    app = build_app(s, llm_factory=lambda: LLMRouter([ScriptedProvider([("done", {"summary": "ok"})])]))
    h = {"Authorization": "Bearer tok"}
    with TestClient(app) as c:
        store = app.state.store
        store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"], "name": "巨魔 iPhone"}])
        hub = app.state.devices

        async def lock(tool, args, ttl, device_id, fast, cap=None):
            return {"ok": True, "result": {"locked": False}}
        hub._call = lock
        r = c.post("/api/routines", json={"name": "签到", "prompt": "打开什么值得买签到", "schedule": "daily 03:00",
                                          "machine_id": PHONE}, headers=h).json()
        res = c.post(f"/api/routines/{r['id']}/run", headers=h).json()
        t = store.task(res["task"]["id"])
        assert t["machine_id"] == PHONE and t["source"] == "routine"
        assert c.get("/api/phone/apps", headers=h).json()["apps"][0]["bundle_id"]
        a = c.post("/api/phone/automations", json={"name": "什么值得买签到", "plan": EXAMPLE, "schedule": "daily 03:00",
                                                   "machine_id": PHONE}, headers=h).json()
        assert a["routine"]["machine_id"] == PHONE
        lst = c.get("/api/phone/automations", headers=h).json()
        assert lst[0]["steps"][1] == "📱 长按「签到」"
        bad = c.post("/api/phone/automations", json={"name": "x", "plan": [{"op": "fly"}]}, headers=h)
        assert bad.status_code == 400


# ------------------------------------------------------------------ repair on a missing label
async def test_missing_label_repaired_and_saved_as_v2(tmp_path):
    llm = _LLM({"steps": [{"kind": "phone", "op": "long_press", "label": "领金币", "duration": 1200}],
                "reason": "签到按钮改名为「领金币」"})
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, llm)
    hub = await _phone(store, button="领金币")
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    aid = out["automation"]["id"]
    res = await sch.fire_routine(out["routine"])
    assert res["repaired"] == "第 2 步失败，已自动修复并保存为 v2" and res["version"] == 2 and not submitted
    assert len(llm.calls) == 1
    system, prompt = llm.calls[0]
    assert "iPhone" in system and 'button \\"领金币' in prompt and "签到" in prompt   # the AX tree is the screen text
    a = auto.get(aid)
    assert a["version"] == 2 and a["recipe"]["plan"][1]["label"] == "领金币"
    assert hub.signed and store.task(res["task"]["id"])["status"] == "succeeded"
    vs = auto.versions(aid)
    assert vs["versions"][0]["source"] == "repair" and "领金币" in vs["versions"][0]["note"]
    # next run: v2 straight away, no model
    hub.signed = False
    await sch.fire_routine(store.get("routines", out["routine"]["id"]))
    assert len(llm.calls) == 1 and hub.signed


async def test_unrepairable_falls_back_to_phone_agent(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, _LLM())   # the model can't fix it
    await _phone(store, button="")
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    assert not res["direct"] and res["failed_step"] == 2 and submitted[0][1] == PHONE
    assert "第 2 步" in submitted[0][0] and "找不到「签到」" in submitted[0][0]


# ------------------------------------------------------------------ a successful iPhone task -> phone recipe
def test_phone_task_becomes_phone_recipe(tmp_path):
    import uuid
    store = Store(str(tmp_path / "t.db"))
    store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"]}])
    tid = "task-" + uuid.uuid4().hex[:8]
    store.create_task({"id": tid, "prompt": "打开什么值得买签到", "machine_id": PHONE, "status": "queued"})
    sid = store.create_session(PHONE, tid)
    store.set_task_session(tid, sid)
    ph = FakePhone(store)

    def ev(typ, **data):
        store.add_event({"id": uuid.uuid4().hex, "session_id": sid, "type": typ, "step": None, "data": data, "ts": time.time()})
        time.sleep(0.001)

    def call(tool, args, result):
        ev("agent.decision", tool=tool, args=args, thought="")
        ev("agent.action_result", tool=tool, success=True, error=None, result=result)
    ph.fg = SMZDM
    call("device_ui_open_app", {"bundle_id": SMZDM}, {"tree": ph.tree(), "foreground": SMZDM})
    call("device_ui_tap", {"index": 3, "long_ms": 1000}, {"tree": ph.tree(), "changed": True})
    store.update_task(tid, "succeeded", "签到成功")
    rec = AU.extract_recipe(store, tid)
    assert rec["kind"] == "phone" and rec["direct"]
    assert rec["plan"][0]["bundle_id"] == SMZDM and rec["plan"][0]["app"] == "什么值得买"
    assert rec["plan"][1]["op"] == "long_press" and rec["plan"][1]["label"] == "签到" and 0.8 < rec["plan"][1]["x"] < 0.95


# ------------------------------------------------------------------ demonstration -> draft plan
async def test_recording_snapshots_to_plan(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    recs = PSCH.Recordings(store, sessions)
    rec = recs.create("签到演示", PHONE)
    ph = FakePhone(store)
    snaps = [{"t": 0, "bundle_id": "com.apple.springboard", "tree": ph.tree(), "jpeg_b64": _jpeg_b64((10, 10, 10))}]
    ph.fg = SMZDM
    snaps.append({"t": 1.0, "bundle_id": SMZDM, "tree": ph.tree(), "jpeg_b64": _jpeg_b64((90, 90, 90))})
    ph.signed = True
    snaps.append({"t": 2.5, "bundle_id": SMZDM, "tree": ph.tree(), "jpeg_b64": _jpeg_b64((250, 250, 250))})
    assert recs.add(rec["id"], snaps) == {"id": rec["id"], "snapshots": 3, "frames": 3}
    tl = PSCH.timeline(recs.get(rec["id"]))
    assert "app=com.smzdm.client.ios" in tl and "出现：签到成功 +10 金币" in tl
    vision = _LLM({"name": "什么值得买签到", "steps": [
        {"op": "open_app", "app": "什么值得买", "bundle_id": SMZDM},
        {"op": "long_press", "label": "签到", "x": 0.91, "y": 0.077},
        {"op": "expect", "text": "签到成功|已签到"}], "notes": ""})
    d = await PSCH.draft_plan(recs, rec["id"], vision=vision)
    assert d["source"] == "model" and [s["op"] for s in d["steps"]] == ["open_app", "long_press", "expect"]
    assert len(vision.calls) == 1 and vision.calls[0][2] > 100          # one call, with the contact sheet
    assert "签到成功" in vision.calls[0][1]
    # without a model: the apps visited, for the user to complete
    d2 = await PSCH.draft_plan(recs, rec["id"])
    assert d2["source"] == "heuristic" and d2["steps"][0]["bundle_id"] == SMZDM
    await _phone(store)
    out = PSCH.create_automation(auto, d["name"], d["steps"], "daily 03:00", PHONE, source="recording")
    assert out["routine"]["schedule"] == "daily 03:00" and auto.versions(out["automation"]["id"])["versions"][0]["note"] == "演示学习生成"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
async def test_video_upload_keyframes_to_plan(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    video = tmp_path / "rec.mp4"
    # 3 s: grey, then white, then black (two scene changes)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=200x400:d=1",
                    "-f", "lavfi", "-i", "color=c=white:s=200x400:d=1", "-f", "lavfi", "-i", "color=c=black:s=200x400:d=1",
                    "-filter_complex", "[0][1][2]concat=n=3:v=1:a=0", "-pix_fmt", "yuv420p", str(video)], check=True)
    recs = PSCH.Recordings(store, sessions)
    r = await recs.from_video(str(video), "录屏", PHONE)
    assert r["frames"] >= 2
    sheet = recs.contact_sheet(r["id"])
    assert len(base64.b64decode(sheet)) > 500
    vision = _LLM({"steps": [{"op": "open_app", "app": "什么值得买"}, {"op": "tap", "label": "签到"}]})
    d = await PSCH.draft_plan(recs, r["id"], vision=vision)
    assert d["steps"][0]["bundle_id"] == SMZDM and d["steps"][1]["op"] == "tap" and len(vision.calls) == 1


def test_video_endpoint_and_recording_api(tmp_path):
    from fastapi.testclient import TestClient
    from llm_router import LLMRouter, ScriptedProvider
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="tok", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = []
    app = build_app(s, llm_factory=lambda: LLMRouter([ScriptedProvider([("done", {"summary": "ok"})])]))
    h = {"Authorization": "Bearer tok"}
    with TestClient(app) as c:
        app.state.store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"]}])
        rec = c.post("/api/phone/recordings", json={"name": "演示", "machine_id": PHONE}, headers=h).json()
        assert rec["id"].startswith("rec-")
        n = c.post(f"/api/phone/recordings/{rec['id']}/frames", headers=h, json={"snapshots": [
            {"t": 0, "bundle_id": SMZDM, "tree": '[0] application "什么值得买" (0,0,390,844)'}]}).json()
        assert n["snapshots"] == 1
        d = c.post(f"/api/phone/recordings/{rec['id']}/plan", headers=h).json()
        assert d["steps"][0]["bundle_id"] == SMZDM
        sv = c.post(f"/api/phone/recordings/{rec['id']}/save", headers=h,
                    json={"name": "签到", "plan": EXAMPLE, "schedule": "daily 03:00"}).json()
        assert sv["automation"]["recipe"]["plan"][1]["op"] == "long_press"
        assert c.get(f"/api/phone/recordings/{rec['id']}", headers=h).json()["status"] == "saved"
        assert c.post("/api/phone/recordings/video", headers=h, content=b"").status_code == 400
        p = c.post("/api/phone/parse", headers=h, json={"text": "打开 什么值得买\n长按 签到 @0.9,0.07\n确认 签到成功|已签到"}).json()
        assert p["steps"][1] == {"kind": "phone", "op": "long_press", "label": "签到", "x": 0.9, "y": 0.07, "duration": 1000}
        assert p["described"][0] == "📱 打开 什么值得买" and "长按 签到 @0.9,0.07" in p["text"]
        assert c.post("/api/phone/parse", headers=h, json={"text": "飞到 月球"}).status_code == 400
        t = c.post("/api/phone/automations", headers=h, json={"name": "文本", "text": "打开 什么值得买\n点 签到"}).json()
        assert t["routine"] is None and t["automation"]["recipe"]["plan"][1]["op"] == "tap"
        assert c.post("/api/phone/check", headers=h, json={"machine_id": "iphone:nope"}).json()["ok"] is False


# ------------------------------------------------------------------ wiring (web / iOS / build)
def test_web_ios_build_wiring():
    web = (ROOT / "apps/web/phonesched.js").read_text()
    assert "/api/phone/recordings/video" in web and "/api/phone/automations" in web and "录制操作" in web
    assert '<script src="phonesched.js"></script>' in (ROOT / "apps/web/index.html").read_text()
    ios = (ROOT / "apps/ios/Sources/PhoneSchedule.swift").read_text()
    assert "RPSystemBroadcastPickerView" in ios and "/api/phone/recordings" in ios and "ui_lock_state" in ios
    assert "com.apple.springboard.lockstate" in ios
    assert '"ui_lock_state"' in (ROOT / "apps/ios/Sources/DeviceBridge.swift").read_text()
    bc = (ROOT / "apps/ios/Broadcast/SampleHandler.swift").read_text()
    assert "RPBroadcastSampleHandler" in bc and "group.com.hackjown.aiworkstation" in bc
    info = (ROOT / "apps/ios/Broadcast/Info.plist").read_text()
    assert "com.apple.broadcast-services-upload" in info and "com.hackjown.aiworkstation.broadcast" in info
    sh = (ROOT / "apps/ios/build-ipa.sh").read_text()
    assert "AiwBroadcast.appex" in sh and "Broadcast/entitlements.plist" in sh
    assert "PhoneAutomationSection" in (ROOT / "apps/ios/Sources/HomeSheets.swift").read_text()


async def test_final_screen_after_phone_routine_task(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    await _phone(store)
    posted = []
    chat = SimpleNamespace(add=lambda role, kind, text, data=None, task_id=None: posted.append((kind, text, data)))
    store.create_task({"id": "t-ph", "prompt": "签到", "machine_id": PHONE, "status": "succeeded", "source": "routine"})
    task = SimpleNamespace(id="t-ph", machine_id=PHONE, source="routine")
    await PSCH.on_task_event({"store": store, "sessions": sessions, "chat": chat}, task, "s1",
                             {"type": "task.end", "status": "succeeded"})
    shot = store.kv_get("phone_shot:t-ph")
    assert shot and os.path.isfile(shot[0]) and posted and "手机最后的画面" in posted[0][1]
    assert posted[0][2]["files"][0]["kind"] == "image"
