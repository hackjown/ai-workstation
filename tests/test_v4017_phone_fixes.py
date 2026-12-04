"""v4.0.17 phone fixes:
(2) 「iPhone 操作直接放行（不弹确认）」: kv models.iphone_auto_approve = off | safe | all - risk levels of device_*
    calls, the settings validation, the voice-call task registry and the confirm card skipped in sessions.confirm
    (still on the timeline as confirm_answered by=iphone_auto), high-risk calls still asking in safe mode.
(3) /ws/omni-call resume: a dropped app socket parks the call (AIW_OMNI_RESUME_S) and {"type":"resume","token"}
    re-attaches the SAME call; a bad token ends; a parked call that is not resumed ends after the grace time.
(1)/(3)/(4) iOS / web wiring (source checks: the Swift is only compiled by the ipa workflow)."""
import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from aiw_api import device_bridge as db
from aiw_api import omni_call as oc

ROOT = Path(__file__).resolve().parents[1]


class Store:
    def __init__(self, models=None):
        self.kv = {"models": models or {}}

    def kv_get(self, k, d=None):
        return self.kv.get(k, d)

    def kv_set(self, k, v):
        self.kv[k] = v


# ------------------------------------------------------------------------------------------------ (2) risk / modes
def test_device_risk_levels():
    assert db.device_risk("device_ui_tree", {})[0] == db.RISK_LOW
    assert db.device_risk("device_ui_open_app", {"bundle_id": "com.tencent.xin"})[0] == db.RISK_MEDIUM
    assert db.device_risk("device_ui_swipe", {"direction": "up"})[0] == db.RISK_MEDIUM
    assert db.device_risk("device_ui_type", {"text": "北京到上海机票"})[0] == db.RISK_MEDIUM
    assert db.device_risk("device_ui_type", {"text": "123456"})[0] == db.RISK_HIGH          # a payment PIN
    assert db.device_risk("device_phone_control", {"action": "dial", "number": "10086"})[0] == db.RISK_HIGH
    assert db.device_risk("device_phone_control", {"action": "hangup"})[0] == db.RISK_MEDIUM
    assert db.device_risk("device_phone_rules", {"op": "get"})[0] == db.RISK_LOW
    assert db.device_risk("device_sms_send", {"to": "1", "body": "x"})[0] == db.RISK_HIGH
    assert db.device_risk("device_ui_cache_clean", {"all": True})[0] == db.RISK_HIGH
    assert db.device_risk("device_reminders_delete", {"id": "x"})[0] == db.RISK_HIGH
    assert db.device_risk("device_reminders_create", {"title": "x"})[0] == db.RISK_MEDIUM
    tree = ('[0] Window (0,0,390,844)\n[1]  Button "返回" (0,40,60,44) tap\n'
            '[2]  Button "立即支付 ¥30" (20,700,350,50) tap\n[3]  StaticText "订单详情" (20,100,200,30)')
    assert db.device_risk("device_ui_tap", {"index": 2}, tree)[0] == db.RISK_HIGH
    assert db.device_risk("device_ui_tap", {"index": 1}, tree)[0] == db.RISK_MEDIUM
    assert db.device_risk("device_ui_tap", {"x": 100, "y": 720}, tree)[0] == db.RISK_HIGH   # by point: the pay button
    assert db.device_risk("device_ui_tap", {"x": 10, "y": 50}, tree)[0] == db.RISK_MEDIUM
    assert db.device_risk("device_ui_tap", {"index": 9}, "")[0] == db.RISK_MEDIUM   # no tree known


def test_auto_approve_modes():
    s = Store()
    assert db.iphone_auto_mode(s) == "off"
    assert db.iphone_auto_approve(s, "device_ui_open_app", {"bundle_id": "x"})[0] is False
    s.kv["models"]["iphone_auto_approve"] = "safe"
    assert db.iphone_auto_approve(s, "device_ui_open_app", {"bundle_id": "x"})[0] is True
    ok, why = db.iphone_auto_approve(s, "device_phone_control", {"action": "dial", "number": "1"})
    assert ok is False and "高风险" in why
    s.kv["models"]["iphone_auto_approve"] = "all"
    assert db.iphone_auto_approve(s, "device_phone_control", {"action": "dial", "number": "1"})[0] is True
    assert db.iphone_auto_approve(s, "shell", {})[0] is False            # never anything but device_*
    s.kv["models"]["iphone_auto_approve"] = "bogus"
    assert db.iphone_auto_mode(s) == "off"


def test_call_task_registry_and_tool_bridge_marks():
    db._CALL_TASKS.clear()
    assert not db.is_call_task("t1")
    db.mark_call_task("t1")
    assert db.is_call_task("t1") and not db.is_call_task("") and not db.is_call_task(None)
    for i in range(260):
        db.mark_call_task(f"x{i}")
    assert len(db._CALL_TASKS) <= 200

    class FakeChat:
        store = None

        async def start_task(self, prompt, title="", machine_id=None, attachments=None, origin=None, source="chat", fast=None):
            return {"data": {"task_id": "task-call-1", "title": "t", "machine_id": None}}

    asyncio.run(oc.ToolBridge(FakeChat()).run("create_aiw_task", {"goal": "查一下机票", "target": "computer"}))
    assert db.is_call_task("task-call-1")


def test_hub_keeps_last_tree():
    hub = db.DeviceHub(Store(), ttl=1)
    hub._keep_tree("dev1", {"ok": True, "result": {"tree": "[0] Button \"删除\" (0,0,10,10) tap"}})
    assert "删除" in hub.last_tree("dev1") and "删除" in hub.last_tree("")
    hub._keep_tree("dev1", {"ok": True, "result": {"text": "[0] Button \"好\" (0,0,10,10) tap"}})
    assert "好" in hub.last_tree("dev1")
    hub._keep_tree("dev1", {"ok": False, "error": "x"})
    assert "好" in hub.last_tree("dev1")


# ------------------------------------------------------------------------------------------------ (2) settings API
@pytest.fixture
def app(tmp_path):
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="tok", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = []
    s.scheduler_enabled = False
    a = build_app(s)
    a.state.secrets.put("openai_api_key", "gw-key")
    return a


H = {"Authorization": "Bearer tok"}


def test_settings_iphone_auto_approve(app):
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        assert c.get("/api/settings/models", headers=H).json().get("iphone_auto_approve") in (None, "")
        r = c.patch("/api/settings/models", headers=H, json={"iphone_auto_approve": "safe"})
        assert r.status_code == 200 and r.json()["iphone_auto_approve"] == "safe"
        assert db.iphone_auto_mode(app.state.store) == "safe"
        assert c.get("/api/ui_control", headers=H).json()["auto_approve"] == "safe"
        assert c.patch("/api/settings/models", headers=H, json={"iphone_auto_approve": "yes"}).status_code == 400
        r = c.patch("/api/settings/models", headers=H, json={"iphone_auto_approve": ""})
        assert r.status_code == 200 and db.iphone_auto_mode(app.state.store) == "off"


# ------------------------------------------------------------------------------------------------ (2) the confirm card
from test_v11_features import stack, wait_task  # noqa: E402,F401  (fixture)
from test_approval_ux import _wait  # noqa: E402


async def _events(client, sid):
    return (await client.get(f"/api/sessions/{sid}")).json()["events"]


async def test_call_task_device_step_runs_without_card(stack, monkeypatch):
    client, backend, scripts, app, providers, _ = stack
    app.state.store.kv_set("devices", [{"id": "d1", "caps": ["calendar.write", "phone.call"], "name": "iPhone"}])
    app.state.devices.ttl = 0.3   # no phone online: the call itself expires at once
    m = dict(app.state.store.kv_get("models", {}) or {})
    m["iphone_auto_approve"] = "safe"
    app.state.store.kv_set("models", m)
    monkeypatch.setattr(db, "is_call_task", lambda tid: True)   # as if a voice call created it
    scripts.append([("device_calendar_create", {"title": "开会", "start": "2026-12-05T10:00:00+08:00"}),
                    ("done", {"summary": "ok"})])
    r = (await client.post("/api/tasks", json={"prompt": "明早十点加个开会日程"})).json()
    await wait_task(client, r["task"]["id"])
    evs = await _events(client, r["session_id"])
    assert not [e for e in evs if e["type"] == "agent.confirm_required"]
    ans = [e["data"] for e in evs if e["type"] == "agent.confirm_answered"]
    assert ans and ans[0]["by"] == "iphone_auto" and ans[0]["approve"] is True and "中低风险" in ans[0]["auto_reason"]


async def test_high_risk_still_asks_in_safe_mode(stack, monkeypatch):
    client, backend, scripts, app, providers, _ = stack
    app.state.store.kv_set("devices", [{"id": "d1", "caps": ["phone.call"], "name": "iPhone"}])
    app.state.devices.ttl = 0.3
    m = dict(app.state.store.kv_get("models", {}) or {})
    m["iphone_auto_approve"] = "safe"
    app.state.store.kv_set("models", m)
    monkeypatch.setattr(db, "is_call_task", lambda tid: True)
    scripts.append([("device_phone_call", {"number": "13800138000"}), ("done", {"summary": "ok"})])
    r = (await client.post("/api/tasks", json={"prompt": "给 13800138000 打个电话"})).json()
    sid = r["session_id"]
    s = await _wait(client, sid, "pending_confirm")
    assert s["pending_confirm"]["tool"] == "device_phone_call"
    await client.post("/api/agent/confirm", json={"session_id": sid, "approve": False})
    await wait_task(client, r["task"]["id"])


async def test_off_mode_keeps_the_card(stack, monkeypatch):
    client, backend, scripts, app, providers, _ = stack
    app.state.store.kv_set("devices", [{"id": "d1", "caps": ["calendar.write"], "name": "iPhone"}])
    app.state.devices.ttl = 0.3
    monkeypatch.setattr(db, "is_call_task", lambda tid: True)
    scripts.append([("device_calendar_create", {"title": "开会", "start": "2026-12-05T10:00:00+08:00"}),
                    ("done", {"summary": "ok"})])
    r = (await client.post("/api/tasks", json={"prompt": "明早十点加个开会日程"})).json()
    sid = r["session_id"]
    await _wait(client, sid, "pending_confirm")
    await client.post("/api/agent/confirm", json={"session_id": sid, "approve": False})
    await wait_task(client, r["task"]["id"])


# ------------------------------------------------------------------------------------------------ (3) resume
from test_v3931_omni_call import Gateway, recv_until, set_models  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_omni():
    oc._ACTIVE.clear()
    oc._PARKED.clear()
    oc._RT_FAIL.clear()
    yield
    oc.TRANSPORT = None
    oc._PARKED.clear()


def _until(pred, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_dropped_socket_resumes_the_same_call(app, monkeypatch):
    monkeypatch.setenv("AIW_OMNI_RESUME_S", "20")
    oc.TRANSPORT = httpx.MockTransport(Gateway())
    set_models(app, omni_model="qwen3.5-omni-flash", omni_mode="turn")
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        with c.websocket_connect("/ws/omni-call?token=tok") as ws:
            ws.send_text(json.dumps({"type": "start", "video": False, "client": "ios"}))
            ready = json.loads(ws.receive_text())
            assert ready["type"] == "ready" and ready["resume_token"] and ready["resume_s"] == 20
            tok = ready["resume_token"]
        # the app went to the background and its socket dropped: the call is parked, not ended
        assert _until(lambda: tok in oc._PARKED)
        call = oc._PARKED[tok]["call"]
        assert not call.ended and len(oc._ACTIVE) == 1
        with c.websocket_connect("/ws/omni-call?token=tok") as ws:
            ws.send_text(json.dumps({"type": "resume", "token": tok, "client": "ios"}))
            again = json.loads(ws.receive_text())
            assert again["type"] == "ready" and again["resumed"] is True and again["mode"] == "turn"
            assert tok not in oc._PARKED and not call.ended
            assert call.diag.n.get("resumes") == 1
            ws.send_text(json.dumps({"type": "hangup"}))
            e, _ = recv_until(ws, "ended")
            assert e["reason"] == "hangup"
        assert call.ended and not oc._ACTIVE and not oc._PARKED


def test_resume_with_unknown_token_ends(app):
    set_models(app, omni_model="qwen3.5-omni-flash", omni_mode="turn")
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        with c.websocket_connect("/ws/omni-call?token=tok") as ws:
            ws.send_text(json.dumps({"type": "resume", "token": "nope"}))
            e, seen = recv_until(ws, "ended")
            assert e["reason"] == "resume_failed" and any(x.get("code") == "resume_failed" for x in seen)


def test_parked_call_ends_after_grace(app, monkeypatch):
    monkeypatch.setenv("AIW_OMNI_RESUME_S", "0.3")
    oc.TRANSPORT = httpx.MockTransport(Gateway())
    set_models(app, omni_model="qwen3.5-omni-flash", omni_mode="turn")
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        with c.websocket_connect("/ws/omni-call?token=tok") as ws:
            ws.send_text(json.dumps({"type": "start", "video": False}))
            tok = json.loads(ws.receive_text())["resume_token"]
        assert _until(lambda: tok in oc._PARKED)
        call = oc._PARKED[tok]["call"]
        assert _until(lambda: call.ended and not oc._PARKED and not oc._ACTIVE, 5)
        assert call.diag.reason == "disconnect"


def test_resume_off_ends_on_drop(app, monkeypatch):
    monkeypatch.setenv("AIW_OMNI_RESUME_S", "0")
    oc.TRANSPORT = httpx.MockTransport(Gateway())
    set_models(app, omni_model="qwen3.5-omni-flash", omni_mode="turn")
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        with c.websocket_connect("/ws/omni-call?token=tok") as ws:
            ws.send_text(json.dumps({"type": "start", "video": False}))
            ready = json.loads(ws.receive_text())
            assert "resume_token" not in ready
        assert _until(lambda: not oc._ACTIVE)
        assert not oc._PARKED


def test_call_link_holds_events_while_parked():
    sent = []

    class WS:
        async def send_text(self, t):
            sent.append(json.loads(t))

    async def run():
        link = oc.CallLink(None)
        await link.send({"type": "audio", "data": "x"})
        await link.send({"type": "transcript", "role": "assistant", "text": "好了", "final": True})
        await link.attach(WS())
        await link.send({"type": "audio", "data": "y"})
    asyncio.run(run())
    assert [e["type"] for e in sent] == ["transcript", "audio"]


# ------------------------------------------------------------------------------------------------ iOS / web wiring
def test_ios_phone_control_wiring():
    pc = (ROOT / "apps/ios/Sources/PhoneControl.swift").read_text()
    assert "private func onMain<T>" in pc and "DispatchQueue.main.sync(execute: body)" in pc and "Thread.isMainThread" in pc
    assert "func pollIncoming(cxUUID: String, attempt: Int)" in pc and "attempt >= 14" in pc and "0.2" in pc
    for k in ('"normalizedValue"', '"destinationID"', '"callerNameFromNetwork"', "responds(to: NSSelectorFromString(k))"):
        assert k in pc, k
    assert "blacklistAlways" in pc and "screeningActive" in pc and "黑名单始终拦截" in pc
    for sel in ('"disconnectCall:"', '"TUCall.disconnect"', '"disconnectAllCalls"', "disconnectCurrentCallAndActivateHeld"):
        assert sel in pc, sel
    assert "KeepAlive.shared.holdBackground" in pc
    assert "CXCallDirectory" not in pc   # no Call Directory extension (the user does not want one)
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text()
    assert "func holdBackground" in ui and "interruptionNotification" in ui and "var wanted: Bool" in ui
    br = (ROOT / "apps/ios/Sources/DeviceBridge.swift").read_text()
    assert "IPhoneAutoApproveSection()" in br and "iphone_auto_approve" in br


def test_ios_call_keeps_going_in_background():
    cv = (ROOT / "apps/ios/Sources/CallView.swift").read_text()
    assert ".mixWithOthers" in cv and "watchdog (engine stopped)" in cv
    assert '"type": "resume"' in cv and "resume_token" in cv and "func reconnect(" in cv
    assert "self.reconnect(\"socket failed\")" in cv
    assert ".onDisappear { if c.userEnded { c.finish() } }" in cv and "static var current: CallEngine?" in cv
    assert "MateView(status: \"\", threadId: nil, bus: false, animate: true, mood: mood)" in cv
    assert "waveform.circle.fill" not in cv
    hc = (ROOT / "apps/ios/Sources/HomeChat.swift").read_text()
    assert "CallEngine.current" in hc
    info = (ROOT / "apps/ios/Info.plist").read_text()
    assert "<string>audio</string>" in info


def test_web_call_mate_and_settings():
    js = (ROOT / "apps/web/call.js").read_text()
    assert "function callMood(id)" in js and 'callMood("39")' in js and 'callMood(m.final ? "30" : "31")' in js
    ui = (ROOT / "apps/web/ui.js").read_text()
    assert 'name="uicAuto"' in ui and "iphone_auto_approve" in ui
