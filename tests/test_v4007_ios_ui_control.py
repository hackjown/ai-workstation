"""v4.0.7 ui.control「控制 iPhone 界面（巨魔）」: tool registration (only when a phone offers ui.control, never on the
fast path), server-side argument checks, the 设置 › 进阶 switch / confirm mode round trip (kv models) and
GET /api/ui_control, the screenshot result reaching the agent loop as an image, the web UI wiring (node --check),
and the iOS / entitlements / build script wiring."""
import asyncio
import json
import plistlib
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ["ui_open_app", "ui_tree", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_screenshot", "ui_cache_scan", "ui_cache_clean",
      "ui_draw", "ui_drag", "ui_pinch", "ui_slider"]   # v4.0.23 画面模式


def _hub(tmp_path):
    from aiw_api.device_bridge import DeviceHub
    from aiw_api.store import Store
    return DeviceHub(Store(str(tmp_path / "d.db")), ttl=5)


# ------------------------------------------------------------------ registration
async def test_tools_registered_only_for_ui_control_phones(tmp_path):
    from aiw_api.device_bridge import TOOLS, UI_TOOLS
    assert set(UI_TOOLS) == set(UI) and all(TOOLS[t][0] == "ui.control" for t in UI)
    hub = _hub(tmp_path)

    async def send(m):
        pass
    await hub.register("iph", "ios", ["calendar.read"], send)
    assert not any(n.startswith("device_ui_") for n in hub.tools())
    await hub.register("iph", "ios", ["calendar.read", "ui.control"], send, features={"ui_control": {"trollstore": True}})
    tools = hub.tools()
    assert {"device_" + t for t in UI} <= set(tools)
    # reads need no card, every action does
    for t in ("ui_tree", "ui_screenshot"):
        assert not tools["device_" + t][1].needs_confirm({})
    for t in ("ui_open_app", "ui_tap", "ui_type", "ui_swipe", "ui_key"):
        assert tools["device_" + t][1].needs_confirm({}) is True
        assert tools["device_" + t][1].confirm_scope({}) == "ui_control"
    assert tools["device_ui_tree"][1].max_result >= 12000
    # never on the 8 s phone fast path
    assert not any(n.startswith("device_ui_") for n in hub.tools(fast=True))
    assert "device_calendar_list" in hub.tools(fast=True)


async def test_confirm_mode_task_asks_once(tmp_path):
    hub = _hub(tmp_path)

    async def send(m):
        pass
    await hub.register("iph", "ios", ["ui.control"], send)
    hub.store.kv_set("models", {"ui_control_confirm": "task"})
    tools = hub.tools()
    assert tools["device_ui_tap"][1].needs_confirm({}) == "once"
    assert not tools["device_ui_tree"][1].needs_confirm({})
    hub.store.kv_set("models", {"ui_control": "off"})
    assert not any(n.startswith("device_ui_") for n in hub.tools())
    r = await hub.call("ui_tree", {})
    assert not r["ok"] and "关闭" in r["error"]


# ------------------------------------------------------------------ argument checks
@pytest.mark.parametrize("tool,args,err", [
    ("ui_open_app", {}, "bundle_id"),
    ("ui_open_app", {"bundle_id": "com.x; rm -rf /"}, "bundle_id"),
    ("ui_tap", {}, "index"),
    ("ui_tap", {"x": 10}, "index"),
    ("ui_tap", {"index": -1}, "index"),
    ("ui_tap", {"index": 1.5}, "index"),
    ("ui_tap", {"x": -5, "y": 3}, "范围"),
    ("ui_tap", {"x": "a", "y": 3}, "index"),
    ("ui_type", {}, "text"),
    ("ui_type", {"text": ""}, "text"),
    ("ui_type", {"text": "x" * 2001}, "2000"),
    ("ui_swipe", {}, "direction"),
    ("ui_swipe", {"direction": "diagonal"}, "direction"),
    ("ui_swipe", {"x1": 1, "y1": 2, "x2": 3}, "direction"),
    ("ui_key", {"key": "power_off"}, "key"),
    ("ui_key", {}, "key"),
])
def test_validate_rejects(tool, args, err):
    from aiw_api.device_bridge import validate_ui
    e, _ = validate_ui(tool, args)
    assert e and err in e


def test_validate_normalises():
    from aiw_api.device_bridge import validate_ui
    assert validate_ui("ui_open_app", {"bundle_id": " com.tencent.xin "}) == (None, {"bundle_id": "com.tencent.xin"})
    assert validate_ui("ui_tree", {}) == (None, {"max_depth": 25, "max_nodes": 300})
    assert validate_ui("ui_tree", {"max_depth": 999, "max_nodes": 1}) == (None, {"max_depth": 40, "max_nodes": 10})
    assert validate_ui("ui_tap", {"index": 3, "x": 9}) == (None, {"index": 3})
    assert validate_ui("ui_tap", {"x": "12.5", "y": 40, "long_ms": 99999}) == (None, {"x": 12.5, "y": 40.0, "long_ms": 5000})
    assert validate_ui("ui_type", {"text": "你好", "enter": 1}) == (None, {"text": "你好", "enter": True})
    assert validate_ui("ui_swipe", {"direction": "up"}) == (None, {"duration_ms": 300, "direction": "up"})
    assert validate_ui("ui_swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration_ms": 1}) == (
        None, {"duration_ms": 50, "x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0})
    assert validate_ui("ui_key", {"key": "HOME"}) == (None, {"key": "home"})
    assert validate_ui("ui_screenshot", {"quality": 2}) == (None, {"max_side": 1280, "quality": 0.95, "space": "points"})   # v4.0.61


async def test_bad_args_never_reach_the_phone(tmp_path):
    hub = _hub(tmp_path)
    sent = []

    async def send(m):
        sent.append(m)
    await hub.register("iph", "ios", ["ui.control"], send)
    r = await hub.call("ui_tap", {"x": 1})
    assert not r["ok"] and r["bad_args"] and sent == []
    assert hub.store.kv_get("ui_control_last", None) is None
    task = asyncio.create_task(hub.call("ui_key", {"key": "Home"}))
    await asyncio.sleep(0.05)
    assert sent[0]["tool"] == "ui_key" and sent[0]["args"] == {"key": "home"}
    await hub.on_result("iph", {"id": sent[0]["id"], "ok": True, "result": {"pressed": "home"}})
    assert (await task)["result"] == {"pressed": "home"}
    last = hub.store.kv_get("ui_control_last", None)
    assert last["tool"] == "ui_key" and last["ok"] and last["device"] == "iph"


async def test_screenshot_becomes_image_for_the_next_step(tmp_path):
    from aiw_api.device_bridge import ui_screenshot_result
    hub = _hub(tmp_path)
    sent = []

    async def send(m):
        sent.append(m)
    await hub.register("iph", "ios", ["ui.control"], send)
    fn = hub.tools()["device_ui_screenshot"][1]
    task = asyncio.create_task(fn({}))
    await asyncio.sleep(0.05)
    assert sent[0]["args"] == {"max_side": 1280, "quality": 0.7, "space": "points"}   # v4.0.61
    await hub.on_result("iph", {"id": sent[0]["id"], "ok": True,
                                "result": {"jpeg_b64": "/9j/AAAA", "width": 590, "height": 1280, "scale": 1.513}})
    res = await task
    assert res["image_b64"] == "/9j/AAAA" and res["image_mime"] == "image/jpeg"
    assert res["image_note"].startswith("text:") and "iPhone" in res["image_note"] and "jpeg_b64" not in res
    assert not ui_screenshot_result({"width": 1})["ok"]


def test_agent_loop_uses_text_image_note():
    import inspect
    from agent_runtime import loop
    src = inspect.getsource(loop)
    assert '_xn.startswith("text:")' in src and "phone screenshot is attached" in src


# ------------------------------------------------------------------ settings round trip + status endpoint
def test_settings_round_trip_and_status(tmp_path):
    from fastapi.testclient import TestClient
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="tok", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = []
    app = build_app(s)
    h = {"Authorization": "Bearer tok"}
    with TestClient(app) as c:
        st = c.get("/api/ui_control", headers=h).json()
        assert st["enabled"] is True and st["confirm"] == "each" and st["devices"] == [] and st["last"] is None
        assert c.patch("/api/settings/models", json={"ui_control": "off", "ui_control_confirm": "task"}, headers=h).status_code == 200
        m = c.get("/api/settings/models", headers=h).json()
        assert m["ui_control"] == "off" and m["ui_control_confirm"] == "task"
        st = c.get("/api/ui_control", headers=h).json()
        assert st["enabled"] is False and st["confirm"] == "task"
        assert c.patch("/api/settings/models", json={"ui_control": "maybe"}, headers=h).status_code == 400
        assert c.patch("/api/settings/models", json={"ui_control_confirm": "never"}, headers=h).status_code == 400
        assert c.patch("/api/settings/models", json={"ui_control": ""}, headers=h).status_code == 200
        assert c.get("/api/ui_control", headers=h).json()["enabled"] is True
        # a TrollStore phone says hello with ui.control -> listed, its features reach the page
        hello = {"type": "hello", "device_id": "iphone-ts", "platform": "ios", "name": "巨魔 iPhone",
                 "capabilities": ["ui.control"],
                 "features": {"ios": "17.0", "ui_control": {"trollstore": True, "hid": True, "ax": True, "capture": True}}}
        with c.websocket_connect("/ws/device?token=tok") as ws:
            ws.send_text(json.dumps(hello))
            assert json.loads(ws.receive_text())["type"] == "welcome"
            st = c.get("/api/ui_control", headers=h).json()
            assert st["devices"][0]["online"] and st["devices"][0]["ui"]["trollstore"] and st["devices"][0]["ios"] == "17.0"
            fut = c.portal.start_task_soon(app.state.devices.call, "ui_open_app", {"bundle_id": "com.tencent.xin"})
            call = json.loads(ws.receive_text())
            assert call["tool"] == "ui_open_app" and call["args"] == {"bundle_id": "com.tencent.xin"}
            ws.send_text(json.dumps({"type": "result", "id": call["id"], "ok": False, "error": "手机上没有安装 com.tencent.xin"}))
            assert "没有安装" in fut.result(timeout=5)["error"]
        last = c.get("/api/ui_control", headers=h).json()["last"]
        assert last["tool"] == "ui_open_app" and last["ok"] is False
    from aiw_api.integrations import load_tools
    tools = asyncio.run(load_tools(app.state.store, app.state.secrets))
    assert "device_ui_tap" in tools and tools["device_ui_tap"][1].needs_confirm({})


def test_scope_note_for_ui_control():
    src = (ROOT / "services/api/aiw_api/sessions.py").read_text()
    assert 'scope == "ui_control"' in src and "操作你的 iPhone 界面" in src


# ------------------------------------------------------------------ web UI
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("f", ["ui.js", "v3924.js", "app.js"])
def test_web_js_syntax(f):
    r = subprocess.run(["node", "--check", str(ROOT / "apps/web" / f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_web_ui_wiring():
    ui = (ROOT / "apps/web/ui.js").read_text()
    adv = (ROOT / "apps/web/v3924.js").read_text()
    for s in ("function uiCtlHTML", "function uiCtlLoad", "function uiCtlSave", "function uiCtlMount", "/api/ui_control",
              "iPhone 界面控制（巨魔）", "iOS 14–17.0", "不用电脑激活", "占用前台", "风控", "最近一次调用",
              "ui_control:", "ui_control_confirm:", "本任务内确认一次"):
        assert s in ui, s
    assert "uiCtlMount(sec)" in adv
    idx = (ROOT / "apps/web/index.html").read_text()
    assert idx.index("ui.js") < idx.index("v3924.js")


# ------------------------------------------------------------------ iOS app wiring
def test_ios_wiring():
    br = (ROOT / "apps/ios/Sources/DeviceBridge.swift").read_text()
    uc = (ROOT / "apps/ios/Sources/UIControl.swift").read_text()
    app = (ROOT / "apps/ios/Sources/AiwApp.swift").read_text()
    assert '("ui.control", "控制 iPhone 界面（巨魔）")' in br and "UIControl.shared.available" in br
    assert "ForEach(DeviceBridge.caps" in br and "Self.caps.map" in br     # hidden outside TrollStore
    for t in UI:
        if t == "ui_slider":   # v4.0.23: composed on the server, played on the phone as ui_drag
            continue
        assert f'"{t}"' in br and f'"{t}"' in uc
    for s in ("dlsym", "NSClassFromString(\"LSApplicationWorkspace\")", "openApplicationWithBundleID:",
              "IOHIDEventSystemClientDispatchEvent", "CARenderServerRenderDisplay", "_AXSSetAutomationEnabled",
              "AXUIElementCopyApplicationAtPosition", "SecTaskCopyValueForEntitlement", "_TrollStore"):
        assert s in uc, s
    assert "fatalError" not in uc and "try!" not in uc                     # never crash on a missing private API
    assert "enterBackground()" in app and "KeepAlive.shared.start()" in br
    info = plistlib.loads((ROOT / "apps/ios/Info.plist").read_bytes())
    assert "audio" in info["UIBackgroundModes"]


def test_entitlements_keep_existing_and_add_private():
    e = plistlib.loads((ROOT / "apps/ios/entitlements.plist").read_bytes())
    assert e["com.apple.developer.healthkit"] is True
    assert e["com.apple.security.application-groups"] == ["group.com.hackjown.aiworkstation"]
    assert e["application-identifier"] == "com.hackjown.aiworkstation"
    for k in ("com.apple.accessibility.api", "com.apple.private.hid.client.event-dispatch",
              "com.apple.QuartzCore.global-capture", "com.apple.springboard.launchapplications"):
        assert e.get(k) is True, k
    # TrollStore cannot grant these (iOS 15+ A12+): the app would not launch
    for k in ("com.apple.private.cs.debugger", "dynamic-codesigning", "com.apple.private.skip-library-validation"):
        assert k not in e
    assert "AGXDeviceUserClient" in e["com.apple.security.iokit-user-client-class"]
    assert "com.apple.iohideventsystem" in e["com.apple.security.exception.mach-lookup.global-name"]
    sh = (ROOT / "apps/ios/build-ipa.sh").read_text()
    assert "com.apple.accessibility.api" in sh and '-e $APP/AIW' in sh
    assert (ROOT / "docs/ios-ui-control-research.md").exists()
