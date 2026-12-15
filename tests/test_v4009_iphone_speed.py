"""v4.0.9 iPhone 界面控制提速与准确：open_app result parsing (the real foreground decides), the phone's verification
read (changed / foreground / tree) passed through with an explicit warning on changed=false, consecutive no-change
actions ending an iPhone task (note at 2, end at 3), the iPhone step cap, phone screenshots routed without a vision call
when the main model sees images (and with screen-point coordinates when it does not), the iPhone prompt, the
界面控制自检 API (remote run + the phone's own run over the socket), and the iOS wiring."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _hub(tmp_path):
    from aiw_api.device_bridge import DeviceHub
    from aiw_api.store import Store
    return DeviceHub(Store(str(tmp_path / "d.db")), ttl=5)


def _jpeg_b64():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (59, 128), (200, 200, 200)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


async def _answering(hub, did, answer, caps=("ui.control",)):
    """Register a phone that answers every call with answer(msg) at once."""
    calls = []

    async def send(m):
        calls.append(m)
        res = answer(m)
        ok = not (isinstance(res, dict) and res.get("__error"))
        payload = {"id": m["id"], "ok": ok}
        payload.update({"result": res} if ok else {"error": res["__error"]})
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(hub.on_result(did, payload)))
    await hub.register(did, "ios", list(caps), send, "巨魔 iPhone")
    return calls


# ------------------------------------------------------------------ open_app result parsing
def test_open_app_result_parsing():
    from aiw_api.device_bridge import ui_action_result
    ok = ui_action_result("ui_open_app", {"opened": True, "bundle_id": "com.apple.Preferences",
                                          "foreground": "com.apple.Preferences", "method": "LSApplicationWorkspace",
                                          "changed": True, "tree": "[0] header \"设置\""})
    assert ok["opened"] is True and ok["foreground"] == "com.apple.Preferences" and "warning" not in ok
    bad = ui_action_result("ui_open_app", {"opened": True, "bundle_id": "com.tencent.xin",
                                           "foreground": "com.apple.springboard", "tried": ["LS: 返回 NO"]})
    assert bad["ok"] is False and "com.apple.springboard" in bad["error"] and "LS: 返回 NO" in bad["error"]
    bad2 = ui_action_result("ui_open_app", {"opened": False, "bundle_id": "x.y", "foreground": ""})
    assert bad2["ok"] is False and "x.y" in bad2["error"]
    # an older phone (4.0.8 shape) still passes
    assert ui_action_result("ui_open_app", {"opened": True, "bundle_id": "a.b"})["opened"] is True


def test_no_installed_check_left_in_swift():
    src = (ROOT / "apps/ios/Sources/UIControl.swift").read_text()
    assert "applicationIsInstalled" not in src and "手机上没有安装" not in src
    for s in ("openApplicationWithBundleID:", "SBSLaunchApplicationWithIdentifier", "FBSSystemService",
              "openSensitiveURL:withOptions:", "App-prefs:", "func waitFront", "\"foreground\": bid"):
        assert s in src, s


# ------------------------------------------------------------------ changed passthrough
async def test_changed_field_passthrough_and_warning(tmp_path):
    hub = _hub(tmp_path)
    state = {"changed": False}
    await _answering(hub, "iph", lambda m: {"tapped": True, "method": "ax_press+touch", "changed": state["changed"],
                                             "foreground": "com.apple.springboard", "tree": "[0] element \"设置\" (1,2,3,4) tap",
                                             "tree_count": 1})
    tools = hub.tools()
    fn = tools["device_ui_tap"][1]
    r = await fn({"index": 0})
    assert r["changed"] is False and r["foreground"] == "com.apple.springboard" and "设置" in r["tree"]
    assert "界面没有变化" in r["warning"] and "不要重复" in r["warning"]
    state["changed"] = True
    r = await fn({"index": 0})
    assert r["changed"] is True and "warning" not in r
    assert fn.max_result >= 5000


def test_validate_new_args():
    from aiw_api.device_bridge import validate_ui
    assert validate_ui("ui_type", {"text": "hi", "index": 3}) == (None, {"text": "hi", "enter": False, "index": 3})
    assert validate_ui("ui_type", {"text": "hi", "index": -1})[0]
    assert validate_ui("ui_tap", {"index": 2, "mode": "ax"}) == (None, {"index": 2, "mode": "ax"})
    assert validate_ui("ui_tap", {"index": 2, "mode": "weird"}) == (None, {"index": 2})


# ------------------------------------------------------------------ the guard
def test_guard_counts_no_change():
    from agent_runtime import phone as ph
    g = ph.Guard(stop_after=3)
    assert g.feed("device_ui_tree", True, {"changed": False}) == (None, None)   # reads do not count
    n, s = g.feed("device_ui_tap", True, {"changed": False})
    assert n and "changed=false" in n and s is None
    n, s = g.feed("device_ui_swipe", True, {"changed": False})
    assert n and "fail" in n and "触摸注入未生效" in n and s is None
    n, s = g.feed("device_ui_tap", True, {"changed": False, "foreground": "com.apple.springboard"})
    assert s and "触摸注入未生效" in s and "com.apple.springboard" in s and "界面控制自检" in s
    g2 = ph.Guard(stop_after=3)
    g2.feed("device_ui_tap", True, {"changed": False})
    g2.feed("device_ui_tap", True, {"changed": True})   # a change resets
    assert g2.nochange == 0
    assert g2.feed("device_ui_tap", True, {"tapped": True}) == (None, None)   # an old phone: no verification
    assert g2.feed("device_ui_tap", True, {"ok": False, "error": "设备不在线，超过等待时间没有执行", "expired": True}) == (None, None)
    g2.feed("device_ui_open_app", True, {"ok": False, "error": "没有打开 x"})   # a failed action counts
    assert g2.nochange == 1


def _loop(extra, script, **kw):
    from agent_runtime import AgentLoop, LoopConfig
    from aiw_protocols import Task
    from llm_router import LLMRouter, ScriptedProvider
    from tool_router import ToolExecutor
    from aiw_api import phone_target as pt
    comp = pt.computer("iphone:ts")
    task = Task(prompt=kw.get("prompt", "打开设置 App，截个图告诉我屏幕上有什么"), machine_id="iphone:ts")
    prov = ScriptedProvider(script)
    lp = AgentLoop(task, "s1", comp, LLMRouter([prov]), ToolExecutor(comp), extra_tools=extra,
                   config=LoopConfig(make_plan=False))
    return lp, prov


async def test_three_no_change_actions_end_the_task():
    calls = []

    async def tap(a):
        calls.append(a)
        return {"tapped": True, "changed": False, "foreground": "com.apple.springboard", "warning": "界面没有变化"}
    extra = {"device_ui_tap": ({"name": "device_ui_tap", "parameters": {}}, tap)}
    lp, prov = _loop(extra, [("device_ui_tap", {"index": 1}), ("device_ui_tap", {"index": 2}),
                             ("device_ui_tap", {"index": 3}), ("device_ui_tap", {"index": 4}), ("done", {"summary": "x"})])
    t = await asyncio.wait_for(lp.run(), 30)
    assert len(calls) == 3
    assert t.status.value == "failed" and "触摸注入未生效" in t.result and "界面控制自检" in t.result
    notes = [r.note or "" for r in prov.requests]
    assert any("changed=false" in n for n in notes) and any("STOP" in n for n in notes)


async def test_iphone_step_cap(monkeypatch):
    monkeypatch.setenv("AIW_PHONE_MAX_STEPS", "5")

    async def tree(a):
        return {"count": 1, "text": f"[0] element \"x{a.get('max_nodes')}\" (1,2,3,4)"}
    extra = {"device_ui_tree": ({"name": "device_ui_tree", "parameters": {}}, tree)}
    lp, prov = _loop(extra, [("device_ui_tree", {"max_nodes": 10 + i}) for i in range(10)])
    t = await asyncio.wait_for(lp.run(), 30)
    assert t.status.value == "failed" and "上限 5 步" in t.result and len(prov.requests) == 5


# ------------------------------------------------------------------ screenshot routing
async def _shot_run(main_sees, with_eyes):
    shot = _jpeg_b64()

    async def screenshot(a):
        from aiw_api.device_bridge import ui_screenshot_result
        return ui_screenshot_result({"jpeg_b64": shot, "width": 59, "height": 128, "scale": 0.151, "screen": [390, 844]})
    extra = {"device_ui_screenshot": ({"name": "device_ui_screenshot", "parameters": {}}, screenshot)}
    lp, prov = _loop(extra, [("device_ui_screenshot", {}), ("done", {"summary": "设置首页"})])
    lp.main_sees = main_sees
    seen = {"phone": 0, "desktop": 0}

    async def look_phone(s):
        seen["phone"] += 1
        return "设置 -> (195, 211 pt)"

    async def look(s, shown):
        seen["desktop"] += 1
        return "x"
    lp._look_phone, lp._look = look_phone, look
    if with_eyes:
        lp.vision_llm = object()
    await asyncio.wait_for(lp.run(), 30)
    return seen, prov, shot


async def test_screenshot_attached_without_vision_call_when_main_model_sees():
    seen, prov, shot = await _shot_run(True, True)
    assert seen == {"phone": 0, "desktop": 0}
    after = [r for r in prov.requests if r.screenshot_b64]
    assert after and after[0].screenshot_b64 == shot and not after[0].screen_desc


async def test_screenshot_described_in_points_when_main_model_is_text_only():
    seen, prov, _ = await _shot_run(False, True)
    assert seen == {"phone": 1, "desktop": 0}
    assert any("pt)" in (r.screen_desc or "") for r in prov.requests)
    seen, _, _ = await _shot_run(False, False)   # no eyes at all: the image goes to the main model
    assert seen == {"phone": 0, "desktop": 0}


def test_vision_prompt_and_point_conversion():
    from agent_runtime import phone as ph
    assert ph.screenshot_route(True, True) == "attach" and ph.screenshot_route(False, True) == "describe"
    assert ph.screenshot_route(False, False) == "attach"
    p = ph.vision_prompt("打开设置", "1. tap", "norm1000", (591, 1280), (390, 844))
    assert "iPhone" in p and "0-1000" in p and "(0, 0)" in p
    assert "591x1280" in ph.vision_prompt("x", "y", "pixel", (591, 1280), (390, 844))
    assert ph.to_points("设置 -> (500, 250)", "norm1000", (591, 1280), (390, 844)) == "设置 -> (195, 211 pt)"
    assert ph.to_points("微信 (507, 1178)", "pixel", (591, 1280), (390, 844)) == "微信 (335, 777 pt)"


def test_ui_screenshot_description_discourages_routine_use():
    from aiw_api.device_bridge import TOOLS
    d = TOOLS["ui_screenshot"][2]
    assert "慢" in d and "ui_tree" in d
    assert "index" in TOOLS["ui_type"][3] and "无障碍" in TOOLS["ui_tap"][2]


# ------------------------------------------------------------------ prompt
def test_iphone_prompt_rules():
    from agent_runtime import phone as ph
    p = ph.PROMPT
    for s in ("第一步就用 device_ui_open_app", "Spotlight", "index", "changed", "连续 2 次", "fail", "触摸注入未生效",
              "立刻用 done", "截图很慢", "不用再单独调用 ui_tree"):
        assert s in p, s
    assert ph.max_steps() == 60 and ph.no_change_stop() == 3
    # v4.0.46: a deep link first, then the bundle id, then the screen, Spotlight last; no paging the home screen
    assert "链接优先" in p and "url=链接" in p and "com.taobao.travel" in p and "不要在主屏左右滑动" in p
    assert p.index("链接优先") < p.index("第一步就用 device_ui_open_app") < p.index("Spotlight")


# ------------------------------------------------------------------ 界面控制自检 API
async def test_selftest_remote_and_phone_report(tmp_path):
    import httpx
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="api-secret", agent_token="agent-secret", db_path=str(tmp_path / "db.sqlite"),
                 artifacts_dir=str(tmp_path / "artifacts"))
    app = build_app(s)
    hub = app.state.devices
    result = {"ok": False, "summary": "6/8 通过", "text": "✗ 注入点击（触摸）：…",
              "items": [{"name": "注入点击（触摸）", "ok": False, "detail": "按钮都没收到点击"},
                        {"name": "无障碍点击（AX press）", "ok": True, "detail": "ax_press 生效"}]}
    calls = await _answering(hub, "ts", lambda m: result if m["tool"] == "ui_selftest" else {"x": 1})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers={"Authorization": "Bearer api-secret"}) as c:
        r = (await c.post("/api/ui_control/selftest", json={"device_id": "ts"})).json()
        assert r["ok"] and r["result"]["summary"] == "6/8 通过" and calls[-1]["tool"] == "ui_selftest"
        last = (await c.get("/api/ui_control/selftest")).json()["last"]
        assert last["device"] == "ts" and last["source"] == "remote" and last["result"]["items"][1]["ok"]
        assert (await c.get("/api/ui_control")).json()["selftest"]["result"]["summary"] == "6/8 通过"
        # the phone ran it itself and reported over the socket
        hub.save_selftest("ts", {"ok": True, "summary": "8/8 通过"}, "phone")
        assert (await c.get("/api/ui_control/selftest")).json()["last"]["source"] == "phone"
        # not an agent tool
        assert "device_ui_selftest" not in hub.tools()
        hub.store.kv_set("models", {"ui_control": "off"})
        r = (await c.post("/api/ui_control/selftest", json={})).json()
        assert not r["ok"] and "关闭" in r["error"]


def test_selftest_ws_message_wired():
    src = (ROOT / "services/api/aiw_api/device_bridge.py").read_text()
    assert 't == "selftest"' in src and "save_selftest(did" in src


# ------------------------------------------------------------------ iOS wiring
def test_ios_touch_injection_and_selftest_wiring():
    src = (ROOT / "apps/ios/Sources/UIControl.swift").read_text()
    assert "0xB0019, 1)" in src and "0xB0018, 1)" not in src                    # IsDisplayIntegrated, not ChildEventMask
    assert "0x8000000817319372" in src and "IOHIDServiceClientGetRegistryID" in src
    assert "IOHIDEventSystemClientRegisterEventCallback" in src and "uictl_sender" in src
    assert "0x1 | 0x2 | 0x20" in src                                      # Range | Touch | Identity
    for s in ("func axPress", "insertText:", "func verifyAfter", "\"changed\"", "界面没有变化，注入可能未生效，不要重复同样操作",
              "func selfTestSync", "SelfTestOverlay", "aiw 自检按钮", "case \"ui_selftest\""):
        assert s in src, s
    br = (ROOT / "apps/ios/Sources/DeviceBridge.swift").read_text()
    assert "UIControlSelfTestSection()" in br and "运行界面控制自检" in br and "复制诊断结果" in br
    assert '"ui_selftest"' in br and "sendSelfTest" in br and "\"type\": \"selftest\"" in br
    ent = (ROOT / "apps/ios/entitlements.plist").read_text()
    assert "com.apple.private.hid.client.event-monitor" in ent and "com.apple.springboard.opensensitiveurl" in ent
    doc = (ROOT / "docs/ios-ui-control-research.md").read_text()
    assert "v4.0.9" in doc and "0xB0019" in doc


def test_ios_ax_main_thread_objc_try_and_tap_fixes():
    src = (ROOT / "apps/ios/Sources/UIControl.swift").read_text()
    assert "AIWObjCTry" in src and "safeObjC(onMainThread: true)" in src
    assert "SBSCopyFrontmostApplicationDisplayIdentifier" in src
    assert "uiElementWithAXElement:" in src and "AXUIElementPerformAction" in src and "performAXAction:" in src
    assert "case .up:   mask = 0x1 | 0x2" in src
    assert "w.makeKeyAndVisible()" in src
    assert (ROOT / "apps/ios/Sources/ObjCTry.h").exists()
    assert "@catch (NSException" in (ROOT / "apps/ios/Sources/ObjCTry.m").read_text()
    sh = (ROOT / "apps/ios/build-ipa.sh").read_text()
    assert "ObjCTry.m" in sh and "-import-objc-header Sources/ObjCTry.h" in sh
    assert "Helper/aiwhelper.m" in sh and "aiwhelper embedded" in sh
    assert "touchScreenAwake" in src and "PreventUserIdleDisplaySleep" in src and "isIdleTimerDisabled" in src
    assert "ui_cache_scan" in src and "ui_cache_clean" in src and "appContainerMap" in src
    assert "UIControlCacheSection()" in (ROOT / "apps/ios/Sources/DeviceBridge.swift").read_text()
    assert "com.apple.private.persona-mgmt" in (ROOT / "apps/ios/entitlements.plist").read_text()

    from aiw_api.device_bridge import validate_ui
    from aiw_api import phone_target as pt
    assert validate_ui("ui_cache_scan", {}) == (None, {})
    assert validate_ui("ui_cache_clean", {"ids": ["app:com.tencent.xin", "sys:crash_logs"]}) == (
        None, {"all": False, "ids": ["app:com.tencent.xin", "sys:crash_logs"]}
    )
    assert validate_ui("ui_cache_clean", {"all": True}) == (None, {"all": True})
    assert validate_ui("ui_cache_clean", {"ids": ["../../etc/passwd"]})[0] is not None
    assert validate_ui("ui_cache_clean", {})[0] is not None
    assert pt.wants_phone("扫描并清理系统缓存") is True


def test_open_app_url_v4046():
    from aiw_api.device_bridge import validate_ui, TOOLS
    assert validate_ui("ui_open_app", {"bundle_id": "com.taobao.travel", "url": "fliggy://"}) == \
        (None, {"bundle_id": "com.taobao.travel", "url": "fliggy://"})
    assert validate_ui("ui_open_app", {"bundle_id": "com.taobao.travel", "url": "javascript:alert(1)"})[0]
    assert validate_ui("ui_open_app", {"bundle_id": "com.tencent.xin", "url": ""}) == (None, {"bundle_id": "com.tencent.xin"})
    assert "url" in TOOLS["ui_open_app"][3]
