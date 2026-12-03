"""v4.0.11 tests: voice-controlled iPhone calls, voice/video picker, mid-call switch,
system-wide launch entries, auto routing, cache clean, screen wake & phone desktop hide."""
from __future__ import annotations

import asyncio
import pathlib
import plistlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "api"))

from aiw_api import device_bridge as db, omni_call as oc, phone_target as pt


class FakeHub:
    def __init__(self, online: bool = True):
        self.online = online
        self.calls: list[tuple[str, dict, str | None]] = []

    def list_devices(self):
        if not self.online:
            return []
        return [{
            "id": "dev-ios-1",
            "name": "我的 iPhone",
            "online": True,
            "capabilities": ["ui.control"],
        }]

    async def call(self, tool: str, args: dict, device_id: str | None = None, ttl: int = 25):
        self.calls.append((tool, dict(args), device_id))
        if tool == "ui_cache_scan":
            return {"ok": True, "text": "可清理缓存约 42.5 MB（微信 30 MB）"}
        return {"ok": True, "foreground": args.get("bundle_id", "com.apple.springboard")}


class FakeSessions:
    def __init__(self):
        self.listeners = []
        self.live = {}
        self.answered: list[tuple[str, bool, str | None]] = []

    def answer_confirm(self, sid: str, approved: bool, scope: str | None = None):
        self.answered.append((sid, approved, scope))
        return True


class FakeChat:
    def __init__(self, phone_online: bool = True):
        self.store = SimpleNamespace()
        self.secrets = None
        self.sessions = FakeSessions()
        self.started: list[tuple[str, str | None]] = []
        self._phone_online = phone_online

    async def start_task(self, prompt, title="", machine_id=None, attachments=None, origin=None, source="chat", fast=None):
        tid = f"task-{len(self.started) + 1}"
        eff_mid = machine_id
        if eff_mid == "auto":
            eff_mid = "iphone:dev-ios-1" if (self._phone_online and pt.wants_phone(prompt)) else "default"
        self.started.append((prompt, eff_mid))
        return {"data": {"task_id": tid, "title": title or prompt[:16], "machine_id": eff_mid}}


def test_tool_bridge_iphone_routing_confirm_and_quick_action(monkeypatch):
    async def run():
        fc = FakeChat(phone_online=True)
        hub = FakeHub(online=True)
        monkeypatch.setattr(pt, "pick_phone", lambda store: "iphone:dev-ios-1")
        monkeypatch.setattr(db, "existing_hub", lambda store: hub)

        b = oc.ToolBridge(fc)
        note = await b.prepare()
        assert "iPhone 界面控制已就绪" in note
        names = {s["function"]["name"] for s in b.specs()}
        assert {"create_aiw_task", "task_status", "confirm_aiw_task", "iphone_quick_action"} <= names

        # 1) Explicit target=iphone
        r1 = await b.run("create_aiw_task", {"goal": "帮我看看今天日程", "target": "iphone"})
        assert "已交给 aiw" in r1 and "iPhone" in r1
        assert fc.started[-1][1] == "iphone:dev-ios-1"
        assert "task-1" in b.tasks

        # 2) Auto routing: WeChat -> iPhone; Word report -> computer
        r2 = await b.run("create_aiw_task", {"goal": "打开微信给张三发消息", "target": "auto"})
        assert "iPhone" in r2 and fc.started[-1][1] == "iphone:dev-ios-1"

        r3 = await b.run("create_aiw_task", {"goal": "把桌面的周报整理成 Word", "target": "auto"})
        assert "电脑" in r3 and fc.started[-1][1] == "default"

        # 3) Verbal confirmation (phone task gets scope="task" on approval)
        b.pending_confirms.append({"task_id": "task-2", "session_id": "sess-2", "reason": "发送微信消息", "is_phone": True})
        rc = await b.run("confirm_aiw_task", {"approve": True})
        assert "已口头同意" in rc and fc.sessions.answered == [("sess-2", True, "task")]
        assert b.pending_confirms == []

        # 4) Quick action direct dispatch (open_app with alias, key, swipe, cache_scan)
        rq1 = await b.run("iphone_quick_action", {"action": "open_app", "bundle_id": "微信"})
        assert "com.tencent.xin" in rq1
        assert hub.calls[-1] == ("ui_open_app", {"bundle_id": "com.tencent.xin"}, "dev-ios-1")

        rq2 = await b.run("iphone_quick_action", {"action": "key", "key": "home"})
        assert "已执行" in rq2
        assert hub.calls[-1] == ("ui_key", {"key": "home"}, "dev-ios-1")

        rq3 = await b.run("iphone_quick_action", {"action": "swipe", "direction": "up"})
        assert "已执行" in rq3
        assert hub.calls[-1][0] == "ui_swipe"

        rq4 = await b.run("iphone_quick_action", {"action": "cache_scan"})
        assert "42.5 MB" in rq4
        assert hub.calls[-1] == ("ui_cache_scan", {}, "dev-ios-1")

    asyncio.run(run())


def test_tool_bridge_hides_iphone_quick_action_when_offline(monkeypatch):
    async def run():
        fc = FakeChat(phone_online=False)
        monkeypatch.setattr(pt, "pick_phone", lambda store: None)
        b = oc.ToolBridge(fc)
        await b.prepare()
        names = {s["function"]["name"] for s in b.specs()}
        assert "iphone_quick_action" not in names
        assert "confirm_aiw_task" in names

    asyncio.run(run())


def test_omni_call_voice_to_video_and_task_announcements():
    async def run():
        fc = FakeChat(phone_online=True)
        sent: list[dict] = []
        notices: list[str] = []
        frames: list[str] = []

        class FakeBackend:
            async def send_notice(self, text: str):
                notices.append(text)
                return True

            async def frame(self, b64: str):
                frames.append(b64)

            async def close(self):
                pass

        async def fake_send(obj: dict):
            sent.append(obj)

        call = oc.OmniCall(oc.with_defaults({"max_fps": 1.0}), fake_send, chat=fc, video=False)
        call.backend = FakeBackend()
        call.bridge.tasks.append("task-9")
        call._attach_task_listener()
        assert call._task_listener in fc.sessions.listeners

        # Mid-call frame arrives even though call started voice-only (video=False)
        ok = await call.on_frame("AAAA")
        assert ok is True and frames == ["AAAA"] and call.video is True

        # Live task events trigger spoken announcements
        task_obj = SimpleNamespace(id="task-9", machine_id="iphone:dev-ios-1", prompt="给张三发微信", result="")
        await call._task_listener(task_obj, "sess-9", {
            "type": "agent.confirm_required",
            "data": {"reason": "发送微信消息给张三"},
        })
        await call._task_listener(task_obj, "sess-9", {
            "type": "task.end",
            "status": "succeeded",
            "result": "已经把消息发给张三了",
        })
        assert len(notices) == 2
        assert "需要你确认" in notices[0] and "发送微信消息给张三" in notices[0]
        assert "已经把消息发给张三了" in notices[1]
        assert len(call.bridge.pending_confirms) == 1

        # task_status surfaces live waiting_confirm directly so Gemini never says vague "processing"
        fc.sessions.live["sess-9"] = SimpleNamespace(
            id="sess-9",
            task=task_obj,
            runner=None,
            confirm_info={"reason": "打开微信", "tool": "device_ui_open_app"},
            question_info=None,
        )
        import json
        async def fake_task_status(_args):
            return json.dumps({"tasks": [{"id": "task-9", "title": "给张三发微信", "status": "running", "machine_id": "iphone:dev-ios-1"}]})
        fc._task_status = fake_task_status
        st_txt = await call.bridge.run("task_status", {})
        assert "waiting_confirm" in st_txt and "confirm_aiw_task" in st_txt and "iPhone" in st_txt

        # v4.0.15: live mid-flight correction / edit / stop via update_aiw_task
        instructed, edited, stopped = [], [], []

        async def fake_instruct(tid, txt):
            instructed.append((tid, txt))
            return {"instructed": True, "task_id": tid}

        async def fake_edit(tid, txt):
            edited.append((tid, txt))
            return {"task": {"id": "task-10"}}

        async def fake_control(sid, op, **_kw):
            stopped.append((sid, op))

        fc.sessions.instruct = fake_instruct
        fc.sessions.edit_task = fake_edit
        fc.sessions.control = fake_control
        fc.sessions.live_for_task = lambda tid: fc.sessions.live.get("sess-9") if tid == "task-9" else None
        fc.sessions.cancel_queued = lambda tid: False

        r_ins = await call.bridge.run("update_aiw_task", {"action": "instruct", "text": "是湘菜不是香菜"})
        assert "实时注入" in r_ins and instructed == [("task-9", "是湘菜不是香菜")]

        r_ed = await call.bridge.run("update_aiw_task", {"action": "edit", "text": "打开美团搜索海甸岛附近人均60元湘菜餐厅"})
        assert "立刻按新要求重做" in r_ed and edited[-1][0] == "task-9" and "task-10" in call.bridge.tasks

        r_st = await call.bridge.run("update_aiw_task", {"action": "stop", "task_id": "task-9"})
        assert "已立刻停止" in r_st and stopped[-1] == (fc.sessions.live["sess-9"].id if hasattr(fc.sessions.live["sess-9"], "id") else None, "stop")

        # v4.0.16: live progress commentary (agent.plan + agent.decision) & end_call auto-hangup
        notices.clear()
        call._last_progress_at.clear()
        await call._task_listener(task_obj, "sess-9", {
            "type": "agent.plan",
            "data": {"plan": ["打开美团", "按好评排序"]},
        })
        assert len(notices) == 1 and "计划共 2 步" in notices[0]

        call._last_progress_at["task-9"] = 0.0
        await call._task_listener(task_obj, "sess-9", {
            "type": "agent.decision",
            "data": {"thought": "正在美团翻看人均60-80元的湘菜馆"},
        })
        assert len(notices) == 2 and "美团翻看" in notices[1]

        # end_call schedules automatic hangup
        hangups = []
        call.bridge.on_hangup = lambda farewell: hangups.append(farewell)
        r_bye = await call.bridge.run("end_call", {"farewell": "好的，拜拜！"})
        assert "自动挂断" in r_bye and hangups == ["好的，拜拜！"]

        # Voice-only GeminiBackend also has proactive voice greeting text
        assert "语音通话刚接通" in oc.GeminiBackend.GREET_VOICE_TEXT

        # Unrelated task is ignored
        other = SimpleNamespace(id="other-task", machine_id="default", prompt="别的", result="")
        await call._task_listener(other, "sess-x", {"type": "task.succeeded", "data": {"result": "无关"}})
        assert len(notices) == 2

    asyncio.run(run())


def test_v4011_ios_and_web_wiring():
    ios = ROOT / "apps" / "ios"
    web = ROOT / "apps" / "web"

    uictl = (ios / "Sources" / "UIControl.swift").read_text(encoding="utf-8")
    for s in ("var inCall = false", "func enterCall()", "func leaveCall()", "touchScreenAwake", "ui_cache_scan", "ui_cache_clean"):
        assert s in uictl, s

    call_sw = (ios / "Sources" / "CallView.swift").read_text(encoding="utf-8")
    for s in ("KeepAlive.shared.enterCall()", "KeepAlive.shared.leaveCall()", "authorizationStatus(for: .video)",
              '"type": "video"', "func setBackgrounded(", "@Environment(\\.scenePhase)"):
        assert s in call_sw, s

    home_sw = (ios / "Sources" / "HomeChat.swift").read_text(encoding="utf-8")
    for s in ("callVideo", "语音通话（聊天 / 操控 iPhone）", "视频通话", "CallView(video: callVideo)", ".aiwOpenCall"):
        assert s in home_sw, s

    deep_sw = (ios / "Sources" / "DeepLink.swift").read_text(encoding="utf-8")
    for s in ("case call(video: Bool)", 'case "call":', 'case "voice":', "static let aiwOpenCall"):
        assert s in deep_sw, s

    threads_sw = (ios / "Sources" / "ThreadsView.swift").read_text(encoding="utf-8")
    assert "case .call(let video):" in threads_sw and ".aiwOpenCall" in threads_sw

    desk_sw = (ios / "Sources" / "DesktopView.swift").read_text(encoding="utf-8")
    assert "QuickActionSceneDelegate" in desk_sw and "com.hackjown.aiworkstation.voice" in desk_sw

    intents_sw = (ios / "Sources" / "AppIntents.swift").read_text(encoding="utf-8")
    assert "StartVoiceCallIntent" in intents_sw and "StartVideoCallIntent" in intents_sw

    plist = plistlib.loads((ios / "Info.plist").read_bytes())
    types = {it["UIApplicationShortcutItemType"] for it in plist.get("UIApplicationShortcutItems", [])}
    assert types == {"com.hackjown.aiworkstation.voice", "com.hackjown.aiworkstation.video"}

    call_js = (web / "call.js").read_text(encoding="utf-8")
    assert "function openCallPicker()" in call_js and 'type: "video"' in call_js

    html = (web / "index.html").read_text(encoding="utf-8")
    assert 'onclick="openCallPicker()"' in html

    app_js = (web / "app.js").read_text(encoding="utf-8")
    assert "chooseTargetModal" in app_js and "isPhoneThread" in app_js
