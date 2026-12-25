"""v4.0.48 aiw 版 Skydive: voice-call realtime control of the iPhone and the Mac.

- device_bridge: the mac_* tools (validation, result shaping, routing through DeviceHub with the Mac's safety), the
  「我的 Mac」 task target (phone.py / phone_target.py), agent tools only for a task bound to that Mac;
- mac_safety: banking / payment apps, schemes and payment screens are refused / scrubbed, never reach the Mac / model;
- screen_control: frame throttling (fps, skip while a capture is running, video budget), screen_* routing to ui_* /
  mac_*, ask-first for sending, barge-in (「停」) cancels the running action;
- omni_call: the call's tools / instructions when 通话中控制屏幕 is on, frames and tree text into the backend, camera
  frames shadowed while a device screen streams, transcript barge-in;
- static: the Mac app's sources / workflow / version, the settings keys and web settings entries."""
import asyncio
import base64
import io
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiw_api import device_bridge as DB
from aiw_api import mac_safety as MS
from aiw_api import omni_call as OC
from aiw_api import phone_safety as SF
from aiw_api import phone_target as PT
from aiw_api import screen_control as SC
from aiw_api.store import Store
from agent_runtime import phone as PH

ROOT = Path(__file__).resolve().parent.parent
MAC_SRC = ROOT / "apps" / "mac" / "Sources"


def _jpeg(w=40, h=30) -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


MAC_TREE = ('[0] window "新标签页" (0,25,1440,875)\n[1]  textField "地址和搜索栏" (300,60,800,30) tap\n'
            '[2]  button "发送" (1300,800,80,30) tap\n[3]  link "新闻" (100,200,60,20) tap')
PAY_TREE = '[0] window "收银台" (0,0,800,600)\n[1]  staticText "请输入支付密码" (100,100,200,30)'


class SimMac:
    """The Mac app on the far side of the real DeviceHub: answers each call via hub.on_result (the whole server path
    _call → precheck → _send → on_result → scrub runs). Keeps what it was sent."""

    def __init__(self, hub, did="mac1", fg="com.apple.Safari", name="Safari"):
        self.hub, self.did, self.fg, self.name = hub, did, fg, name
        self.sent, self.tree, self.cancels = [], MAC_TREE, 0
        self.delay = 0.0

    async def send(self, m):
        if m.get("type") == "cancel":
            self.cancels += 1
            return
        self.sent.append((m["tool"], dict(m["args"])))
        tool, a = m["tool"], m["args"]
        if tool == "mac_open":
            if a.get("bundle_id"):
                self.fg = a["bundle_id"]
            res = {"opened": True, "foreground": self.fg, "foreground_name": self.name, "tree": self.tree, "changed": True}
        elif tool == "mac_tree":
            res = {"tree": self.tree, "foreground": self.fg, "foreground_name": self.name, "screen": [1440, 900]}
        elif tool == "mac_screenshot":
            res = {"jpeg_b64": _jpeg(), "width": 40, "height": 30, "scale": 0.03, "screen": [1440, 900],
                   "foreground": self.fg, "foreground_name": self.name}
        else:
            res = {"changed": True, "foreground": self.fg, "foreground_name": self.name, "tree": self.tree}

        async def answer():
            if self.delay:
                await asyncio.sleep(self.delay)
            await self.hub.on_result(self.did, {"id": m["id"], "ok": True, "result": res})
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(answer()))


class SimPhone:
    def __init__(self, hub, did="ph1"):
        self.hub, self.did, self.sent, self.fg = hub, did, [], "com.apple.springboard"
        self.tree = '[0] application "SpringBoard" (0,0,390,844)\n[1]   icon "飞猪" (20,100,60,60) tap'

    async def send(self, m):
        if m.get("type") == "cancel":
            return
        self.sent.append((m["tool"], dict(m["args"])))
        tool, a = m["tool"], m["args"]
        if tool == "ui_open_app":
            self.fg = a["bundle_id"]
            res = {"opened": True, "foreground": self.fg, "bundle_id": self.fg, "tree": self.tree, "changed": True}
        elif tool == "ui_tree":
            res = {"text": self.tree, "bundle_id": self.fg, "screen": [390, 844]}
        elif tool == "ui_screenshot":
            res = {"jpeg_b64": _jpeg(), "width": 40, "height": 30, "scale": 0.1, "foreground": self.fg}
        else:
            res = {"changed": True, "foreground": self.fg, "tree": self.tree}
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
            self.hub.on_result(self.did, {"id": m["id"], "ok": True, "result": res})))


def _clear_safety():
    for d in (SF._FG, SF._PAY, SF._AT, MS._FG, MS._NAME, MS._PAY, MS._AT):
        d.clear()


async def _hub(tmp_path, mac=True, phone=False, models=None):
    _clear_safety()
    store = Store(str(tmp_path / "rc.db"))
    if models:
        store.kv_set("models", models)
    hub = DB.DeviceHub(store, ttl=3)
    sims = {}
    if mac:
        sims["mac"] = SimMac(hub)
        await hub.register("mac1", "mac", ["mac.control"], sims["mac"].send, "MacBook Air", {"macos": "15.1"})
    if phone:
        sims["phone"] = SimPhone(hub)
        await hub.register("ph1", "ios", ["ui.control"], sims["phone"].send, "iPhone")
    DB._HUBS[id(store)] = hub
    return store, hub, sims


# ------------------------------------------------------------------------------------------------ tool validation
def test_mac_tools_registered_and_validated():
    assert set(DB.MAC_TOOLS) == {"mac_open", "mac_tree", "mac_press", "mac_click", "mac_type", "mac_key", "mac_scroll",
                                 "mac_screenshot", "mac_drag"}
    assert all(DB.TOOLS[t][0] == "mac.control" for t in DB.MAC_TOOLS)
    assert DB.validate_mac("mac_open", {})[0]
    assert DB.validate_mac("mac_open", {"url": "javascript:alert(1)"})[0]
    assert DB.validate_mac("mac_open", {"url": "https://www.fliggy.com", "app": "Safari"}) == \
        (None, {"url": "https://www.fliggy.com", "app": "Safari"})
    assert DB.validate_mac("mac_open", {"bundle_id": "bad id!"})[0]
    assert DB.validate_mac("mac_press", {"index": -1})[0]
    assert DB.validate_mac("mac_press", {"index": 3}) == (None, {"index": 3})
    assert DB.validate_mac("mac_click", {"x": 10})[0]
    assert DB.validate_mac("mac_click", {"x": 10, "y": 20, "count": 9})[1] == {"x": 10.0, "y": 20.0, "button": "left", "count": 3}
    assert DB.validate_mac("mac_type", {"text": ""})[0]
    assert DB.validate_mac("mac_type", {"text": "x" * 4001})[0]
    assert DB.validate_mac("mac_key", {"keys": "Cmd + T"}) == (None, {"keys": "cmd+t"})
    assert DB.validate_mac("mac_key", {"keys": "shift+cmd+4"})[1] == {"keys": "shift+cmd+4"}
    assert DB.validate_mac("mac_key", {"keys": "cmd+opt+esc"})[0]          # force quit
    assert DB.validate_mac("mac_key", {"keys": "ctrl+cmd+q"})[0]           # lock screen
    assert DB.validate_mac("mac_key", {"keys": "cmd+t+w"})[0]
    assert DB.validate_mac("mac_scroll", {"direction": "sideways"})[0]
    assert DB.validate_mac("mac_scroll", {"direction": "down"})[1] == {"direction": "down", "amount": 5}
    assert DB.validate_mac("mac_screenshot", {})[1] == {"max_side": 1440, "quality": 0.6}
    assert DB.validate_mac("mac_tree", {"max_nodes": 5000})[1]["max_nodes"] == 600


def test_mac_risk_send_is_high():
    assert DB.device_risk("mac_type", {"text": "hi", "enter": True})[0] == DB.RISK_HIGH
    assert DB.device_risk("mac_type", {"text": "hi"})[0] == DB.RISK_MEDIUM
    assert DB.device_risk("mac_press", {"index": 2}, MAC_TREE)[0] == DB.RISK_HIGH     # 「发送」
    assert DB.device_risk("mac_press", {"index": 3}, MAC_TREE)[0] == DB.RISK_MEDIUM
    assert DB.device_risk("mac_tree", {})[0] == DB.RISK_LOW


def test_mac_results_shaping():
    r = DB.mac_action_result("mac_open", {"opened": False, "foreground": "com.apple.finder", "tried": ["name", "spotlight"]})
    assert r["ok"] is False and "spotlight" in r["error"]
    assert DB.mac_action_result("mac_press", {"changed": False})["warning"] == DB.NO_CHANGE_NOTE
    shot = DB.mac_screenshot_result({"jpeg_b64": "AAAA", "width": 10, "height": 5, "scale": 0.5})
    assert shot["image_b64"] == "AAAA" and shot["image_note"].startswith("text:") and "Mac" in shot["image_note"]


# ------------------------------------------------------------------------------------------------ hub + safety
async def test_hub_routes_mac_calls_and_keeps_tree(tmp_path):
    store, hub, sims = await _hub(tmp_path)
    r = await hub.call("mac_tree", {}, device_id="mac1")
    assert r["ok"] and hub.last_tree("mac1") == MAC_TREE
    r = await hub.call("mac_key", {"keys": "Cmd+L"}, device_id="mac1")
    assert r["ok"] and sims["mac"].sent[-1] == ("mac_key", {"keys": "cmd+l"})
    bad = await hub.call("mac_key", {"keys": "cmd+opt+escape"}, device_id="mac1")
    assert bad["bad_args"] and sims["mac"].sent[-1][0] == "mac_key" and len(sims["mac"].sent) == 2


async def test_mac_safety_refuses_before_the_mac(tmp_path):
    store, hub, sims = await _hub(tmp_path)
    for args in ({"bundle_id": "com.alipay.iphoneclient"}, {"app": "支付宝"}, {"url": "alipays://platformapi/startapp"},
                 {"app": "招商银行"}):
        r = await hub.call("mac_open", args, device_id="mac1")
        assert r["ok"] is False and r["refused"] and r["error"].startswith("REFUSED"), args
    assert sims["mac"].sent == []
    ok = await hub.call("mac_open", {"app": "备忘录"}, device_id="mac1")
    assert ok["ok"]
    assert any(x.get("tool") == "mac_open" for x in store.kv_get("phone_safety_log", []))


async def test_mac_safety_scrubs_denied_front_app_and_payment_screen(tmp_path):
    store, hub, sims = await _hub(tmp_path)
    sims["mac"].fg, sims["mac"].name = "com.alipay.mac", "支付宝"
    r = await hub.call("mac_tree", {}, device_id="mac1")
    assert r["ok"] is False and r["refused"] and "tree" not in str(r.get("result") or "")
    # the next action is refused before it is sent: the last known front app is denied
    n = len(sims["mac"].sent)
    r = await hub.call("mac_press", {"index": 1}, device_id="mac1")
    assert r["refused"] and len(sims["mac"].sent) == n
    # leaving through mac_open is allowed
    sims["mac"].fg, sims["mac"].name = "com.apple.Safari", "Safari"
    assert (await hub.call("mac_open", {"bundle_id": "com.apple.Safari"}, device_id="mac1"))["ok"]
    # a payment screen inside an allowed app (a browser checkout)
    sims["mac"].tree = PAY_TREE
    r = await hub.call("mac_screenshot", {}, device_id="mac1")
    assert r["ok"] is True   # a screenshot carries no tree; the tree read below finds the payment screen
    r = await hub.call("mac_tree", {}, device_id="mac1")
    assert r["refused"] and "支付" in r["error"]
    r = await hub.call("mac_type", {"text": "123456"}, device_id="mac1")
    assert r["refused"]


async def test_mac_tools_only_for_a_task_bound_to_the_mac(tmp_path):
    store, hub, sims = await _hub(tmp_path, phone=True)
    assert not any(k.startswith("device_mac_") for k in hub.tools())
    bound = hub.tools(device_id="mac1")
    assert {"device_mac_open", "device_mac_press", "device_mac_screenshot"} <= set(bound)
    _, fn = bound["device_mac_type"]
    assert fn.needs_confirm({"text": "hi", "enter": True}) is True
    store.kv_set("models", {"ui_control_confirm": "task"})
    _, fn = hub.tools(device_id="mac1")["device_mac_type"]
    assert fn.needs_confirm({"text": "hi"}) == "once" and fn.needs_confirm({"text": "hi", "enter": True}) is True
    store.kv_set("models", {"mac_control": "off"})
    assert not any(k.startswith("device_mac_") for k in hub.tools(device_id="mac1"))
    assert (await hub.call("mac_tree", {}, device_id="mac1"))["ok"] is False


async def test_cancel_device_ends_waiting_calls(tmp_path):
    store, hub, sims = await _hub(tmp_path)
    sims["mac"].delay = 2.0
    job = asyncio.ensure_future(hub.call("mac_press", {"index": 1}, device_id="mac1"))
    await asyncio.sleep(0.05)
    n = await hub.cancel_device("mac1", "test")
    r = await asyncio.wait_for(job, 1)
    assert n == 1 and r["ok"] is False and r["cancelled"] and sims["mac"].cancels == 1


# ------------------------------------------------------------------------------------------------ 「我的 Mac」 target
def test_mac_target_ids_and_prompt():
    assert PH.is_phone_id("mac:abc") and PH.is_mac_id("mac:abc") and not PH.is_mac_id("iphone:abc")
    assert PH.device_of("mac:abc") == "abc" and PH.device_of("iphone:xyz") == "xyz"
    t = SimpleNamespace(machine_id="mac:abc")
    assert "device_mac_open" in PH.prompt_for(t) and PH.prompt_for(SimpleNamespace(machine_id="iphone:x")) == PH.PROMPT
    assert "Mac" in PH.first_note(t) and "device_mac_" in PH.refuse_text(t, "shell")
    assert PH.keep_extra("device_mac_click") and "device_mac_press" in PH.ACTION_TOOLS


async def test_mac_target_check_tools_and_routing(tmp_path):
    store, hub, sims = await _hub(tmp_path)
    ts = PT.mac_targets(store, hub)
    assert ts and ts[0]["id"] == "mac:mac1" and ts[0]["kind"] == "mac" and ts[0]["online"]
    assert PT.targets(store, hub) == [] or all(t["kind"] != "mac" for t in PT.targets(store, hub))
    assert any(t["kind"] == "mac" for t in PT.targets(store, hub, mac=True))
    assert PT.check(store, "mac:mac1", hub) is None and "没有这台 Mac" in PT.check(store, "mac:nope", hub)
    tools, err = PT.task_tools(store, "mac:mac1", {"web_search": ({}, None), "shell_x": ({}, None)}, hub)
    assert err is None and "device_mac_tree" in tools and "web_search" in tools and "shell_x" not in tools
    assert not any(k.startswith("device_ui_") for k in tools)
    assert PT.wants_mac("在我的 Mac 上打开备忘录") and PT.wants_mac("用MacBook Air新建一个标签页")
    assert not PT.wants_mac("帮我查一下机票")
    mid, is_dev = PT.resolve_target(store, "在我的 Mac 上打开备忘录", "auto", hub)
    assert mid == "mac:mac1" and is_dev
    tid = PT.ensure_phone_thread(store, "mac:mac1")
    assert store.thread(tid)["title"] == PT.MAC_THREAD_TITLE and PT.ensure_phone_thread(store, "mac:mac1") == tid
    assert PT.label(store, "mac:mac1") == PT.MAC_LABEL


# ------------------------------------------------------------------------------------------------ frame throttling
def test_frame_throttle_fps_inflight_and_budget():
    th = SC.FrameThrottle(1.0, 3.0)
    t0 = 1000.0
    assert th.ready(t0)
    th.begin(t0)
    assert not th.ready(t0 + 0.5)                 # too soon
    assert not th.ready(t0 + 1.2) and th.skipped == 1   # previous capture still running: skipped
    th.end(True)
    assert th.ready(t0 + 1.2)
    th.begin(t0 + 1.2); th.end(True)
    th.begin(t0 + 2.4); th.end(False)             # a failed capture does not count against the budget
    assert th.sent == 2 and th.failed == 1 and not th.exhausted()
    th.begin(t0 + 3.6); th.end(True)
    assert th.exhausted() and not th.ready(t0 + 100)
    th2 = SC.FrameThrottle(10, 60)
    assert th2.fps == SC.MAX_FPS                  # capped at 2 fps
    th2.begin(5.0); th2.end(True)
    assert not th2.ready(5.1)
    th2.nudge()
    assert th2.ready(5.1)                         # right after an action the next frame goes at once


def test_settings_defaults_and_bounds(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    s = SC.settings(store)
    assert s == {"enabled": False, "fps": 1.0, "mac_fps": 1.5, "max_video_s": 600.0}
    store.kv_set("models", {"omni_screen_control": "on", "omni_screen_fps": "9", "omni_screen_minutes": "0.1"})
    s = SC.settings(store)
    assert s["enabled"] and s["fps"] == 2.0 and s["max_video_s"] == 60.0


def test_shrink_and_compact_tree():
    from PIL import Image
    import random
    random.seed(1)
    img = Image.new("RGB", (1600, 1200))
    img.putdata([(random.randrange(256), random.randrange(256), random.randrange(256)) for _ in range(1600 * 1200)])
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    big = base64.b64encode(buf.getvalue()).decode()
    assert len(big) > SC.MAX_FRAME_B64
    small = SC.shrink_jpeg(big)
    assert small is None or len(small) <= SC.MAX_FRAME_B64
    assert SC.shrink_jpeg("abc") == "abc"
    t = "\n".join(f"[{i}]      button \"b{i}\" (0,0,10,10) tap" for i in range(400))
    c = SC.compact_tree(t, 500)
    assert len(c) < 600 and c.startswith("[0] button") and "screen_look" in c


# ------------------------------------------------------------------------------------------------ routing
def test_route_screen_tools_to_each_device():
    assert SC.route("mac", "screen_tap", {"index": 4}) == (None, "mac_press", {"index": 4})
    assert SC.route("mac", "screen_tap", {"x": 1, "y": 2}) == (None, "mac_click", {"x": 1, "y": 2})
    assert SC.route("mac", "screen_open", {"url": "https://a.com", "app": ""}) == (None, "mac_open", {"url": "https://a.com"})
    assert SC.route("mac", "screen_key", {"key": "cmd+t"}) == (None, "mac_key", {"keys": "cmd+t"})
    assert SC.route("mac", "screen_scroll", {"direction": "down"})[1:] == ("mac_scroll", {"direction": "down"})
    assert SC.route("mac", "screen_look", {})[1] == "mac_tree"
    assert SC.route("iphone", "screen_open", {"app": "飞猪"}) == (None, "ui_open_app", {"bundle_id": "com.taobao.travel", "app": "飞猪"})
    e, t, a = SC.route("iphone", "screen_open", {"url": "fliggy://"})
    assert e is None and a == {"bundle_id": "com.taobao.travel", "url": "fliggy://"}
    # v4.0.62: an unknown name goes to the phone, which looks it up among the installed apps
    assert SC.route("iphone", "screen_open", {"app": "某个不存在的App"}) == (None, "ui_open_app", {"bundle_id": "app.byname", "app": "某个不存在的App"})
    assert SC.route("iphone", "screen_scroll", {"direction": "down"}) == (None, "ui_swipe", {"direction": "up"})
    assert SC.route("iphone", "screen_key", {"key": "返回"}) == (None, "ui_key", {"key": "back"})
    assert SC.route("iphone", "screen_key", {"key": "cmd+t"})[0]
    assert SC.route("iphone", "screen_tap", {})[0]


def test_stop_words():
    for t in ("停", "停！", "停一下", "不对", "不对不对，是机票", "等等", "别点", "stop", "Wait"):
        assert SC.is_stop(t), t
    for t in ("停车场在哪", "帮我打开飞猪查一下下周五去成都的机票", "继续", ""):
        assert not SC.is_stop(t), t


# ------------------------------------------------------------------------------------------------ ScreenControl
async def _screen(tmp_path, **kw):
    store, hub, sims = await _hub(tmp_path, models={"omni_screen_control": "on", "omni_screen_fps": "2",
                                                    "omni_screen_mac_fps": "2"}, **kw)
    frames, ctx = [], []

    async def send_frame(b64):
        frames.append(b64)
        return True

    async def send_ctx(text):
        ctx.append(text)
        return True
    sc = SC.ScreenControl(store, hub, send_frame, send_ctx)
    return store, hub, sims, sc, frames, ctx


async def test_screen_control_streams_frames_and_tree(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path)
    out = await sc.start("mac")
    assert "Mac" in out and sc.active and sc.device_id == "mac1"
    assert ctx and "屏幕控件" in ctx[0] and "[2] button \"发送\"" in ctx[0]
    await asyncio.sleep(1.3)
    assert 1 <= len(frames) <= 4
    # v4.0.55: point size; v4.0.56: an unchanged screen is captured but not sent
    assert sims["mac"].sent.count(("mac_screenshot", {"max_side": 1440, "quality": 0.5})) >= len(frames)
    assert store.kv_get("ui_control_last", None) is None     # frames never write kv ui_control_last
    await sc.stop()
    n = len(frames)
    await asyncio.sleep(0.6)
    assert len(frames) == n and not sc.active


async def test_screen_control_tree_only_when_video_rejected(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path)
    sc.video_ok = lambda: False
    await sc.start("mac")
    await asyncio.sleep(0.8)
    assert frames == [] and ctx
    await sc.stop()


async def test_screen_tools_route_to_the_right_device(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path, phone=True)
    out = await sc.run_tool("screen_open", {"app": "飞猪", "device": "iphone"})
    assert sc.device == "iphone" and "已完成" in out and "屏幕控件" in out
    assert sims["phone"].sent[-1][0] == "ui_open_app" and sims["phone"].sent[-1][1]["bundle_id"] == "com.taobao.travel"
    await sc.run_tool("screen_scroll", {"direction": "down"})
    assert sims["phone"].sent[-1] == ("ui_swipe", {"direction": "up", "duration_ms": 300})
    out = await sc.run_tool("screen_key", {"key": "cmd+t", "device": "mac"})
    assert sc.device == "mac" and sims["mac"].sent[-1] == ("mac_key", {"keys": "cmd+t"})
    await sc.run_tool("screen_tap", {"index": 3})
    assert sims["mac"].sent[-1] == ("mac_press", {"index": 3})
    await sc.close()


async def test_screen_send_asks_first_then_runs_when_confirmed(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path)
    await sc.start("mac")
    n = len([s for s in sims["mac"].sent if s[0] == "mac_type"])
    out = await sc.run_tool("screen_type", {"text": "晚上见", "enter": True})
    assert out.startswith("还没做") and "confirmed=true" in out
    assert len([s for s in sims["mac"].sent if s[0] == "mac_type"]) == n
    out = await sc.run_tool("screen_tap", {"index": 2})          # 「发送」 button
    assert out.startswith("还没做")
    # A different action invalidates the earlier pending confirmation.
    out = await sc.run_tool("screen_type", {"text": "晚上见", "enter": True, "confirmed": True})
    assert out.startswith("还没做")
    sc.note_user("确认")
    out = await sc.run_tool("screen_type", {"text": "晚上见", "enter": True, "confirmed": True})
    assert "已完成" in out and sims["mac"].sent[-1][0] in ("mac_type", "mac_tree", "mac_screenshot")
    assert ("mac_type", {"text": "晚上见", "enter": True}) in sims["mac"].sent
    await sc.close()


async def test_screen_safety_refusal_reaches_the_model(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path, phone=True)
    out = await sc.run_tool("screen_open", {"app": "支付宝", "device": "iphone"})
    assert out.startswith("REFUSED") and "安全限制" in out
    assert not any(s[0] == "ui_open_app" for s in sims["phone"].sent)
    out = await sc.run_tool("screen_open", {"url": "alipays://x", "device": "mac"})
    assert out.startswith("REFUSED")
    assert sc.stats["refused"] >= 1
    await sc.close()


async def test_barge_in_cancels_running_action_and_halts(tmp_path):
    store, hub, sims, sc, frames, ctx = await _screen(tmp_path)
    await sc.start("mac")
    sims["mac"].delay = 2.0
    job = asyncio.ensure_future(sc.run_tool("screen_tap", {"index": 3}))
    await asyncio.sleep(0.1)
    assert await sc.cancel("用户说：停") >= 1
    out = await asyncio.wait_for(job, 1.5)
    assert "停" in out and sims["mac"].cancels >= 1
    out = await sc.run_tool("screen_tap", {"index": 3})
    assert "停" in out          # refused for a moment after 「停」
    await sc.close()


# ------------------------------------------------------------------------------------------------ omni_call wiring
class _Chat:
    def __init__(self, store):
        self.store, self.secrets, self.sessions = store, None, None

    def agent_name(self):
        return "小秘"

    def recent_text(self, n):
        return ""


class _Backend:
    mode = "gemini"

    def __init__(self):
        self.frames, self.ctx, self.video_rejected, self.responding = [], [], False, False

    async def frame(self, b64):
        self.frames.append(b64)

    async def send_context(self, text):
        self.ctx.append(text)
        return True

    async def interrupt(self):
        pass

    async def close(self):
        pass


async def _call(tmp_path, on=True):
    store, hub, sims = await _hub(tmp_path, phone=True, models={"omni_screen_control": "on" if on else ""})
    sent = []

    async def send(ev):
        sent.append(ev)
    call = OC.OmniCall({"model": "m", "mode": "turn", "voice": "Tina", "max_seconds": 600, "max_fps": 1.0, "idle_s": 30,
                        "base_url": "http://x", "key": "", "tts_model": "", "audio_format": "wav"},
                       send, chat=_Chat(store), video=False)
    return store, hub, sims, call, sent


async def test_omni_call_gets_screen_tools_only_when_enabled(tmp_path):
    store, hub, sims, call, sent = await _call(tmp_path, on=False)
    call._prepare_screen()
    assert call.screen is None and not any(t["function"]["name"].startswith("screen_") for t in call.bridge.specs())
    store.kv_set("models", {"omni_screen_control": "on"})
    call._prepare_screen()
    names = [t["function"]["name"] for t in call.bridge.specs()]
    assert set(SC.SCREEN_TOOLS) <= set(names) and "screen_control" in names
    assert "通话中控制屏幕" in call.instructions and "iPhone" in call.instructions and "Mac" in call.instructions
    gem = OC.gemini_tools(call.bridge.specs())[0]["functionDeclarations"]
    assert any(f["name"] == "screen_tap" for f in gem)


async def test_omni_call_routes_tools_frames_and_barge_in(tmp_path):
    store, hub, sims, call, sent = await _call(tmp_path)
    call._prepare_screen()
    b = call.backend = _Backend()
    out = await call.bridge.run("screen_control", {"action": "start", "device": "mac"})
    assert "Mac" in out and b.ctx
    await asyncio.sleep(0.8)
    assert b.frames                                     # Mac frames go in as video input
    assert call.screen.streaming
    assert await call.on_frame(_jpeg()) is False and call.frames_shadowed == 1   # camera frames are not mixed in
    out = await call.bridge.run("screen_tap", {"index": 3})
    assert "已完成" in out and sims["mac"].sent[-1][0] in ("mac_press", "mac_screenshot", "mac_tree")
    sims["mac"].delay = 2.0
    job = asyncio.ensure_future(call.bridge.run("screen_tap", {"index": 3}))
    await asyncio.sleep(0.1)
    await call._emit({"type": "transcript", "role": "user", "text": "停", "final": False})
    await asyncio.sleep(0.05)
    out = await asyncio.wait_for(job, 1.5)
    assert "停" in out and call.screen.stats["cancels"] >= 1
    await call.finish("hangup")
    assert not call.screen.active


async def test_omni_call_tree_only_when_backend_refuses_images(tmp_path):
    store, hub, sims, call, sent = await _call(tmp_path)
    call._prepare_screen()
    b = call.backend = _Backend()
    b.video_rejected = True
    await call.bridge.run("screen_control", {"action": "start", "device": "iphone"})
    await asyncio.sleep(0.6)
    assert b.frames == [] and b.ctx and "iPhone" in b.ctx[0]
    await call.finish("hangup")


def test_realtime_backend_marks_video_rejected():
    rb = OC.RealtimeBackend({"voice": "Tina", "rt_model": "m"}, None, None, "", True)
    sent = []

    async def emit(ev):
        sent.append(ev)
    rb.emit = emit
    rb.images_sent = 1
    asyncio.run(rb._on({"type": "error", "error": {"message": "image input is not supported by this model"}}))
    assert rb.video_rejected


# ------------------------------------------------------------------------------------------------ static wiring
def test_mac_app_sources_and_workflow():
    srcs = {p.name: p.read_text(encoding="utf-8") for p in MAC_SRC.glob("*.swift")}
    assert {"App.swift", "Bridge.swift", "MacControl.swift", "Safety.swift", "Config.swift"} <= set(srcs)
    br = srcs["Bridge.swift"]
    assert '"platform": "mac"' in br and '"mac.control"' in br and "/ws/device" in br and '"cancel"' in br
    assert "Safety.shared.precheck" in br and "Safety.shared.refusal" in br
    mc = srcs["MacControl.swift"]
    for t in DB.MAC_TOOLS:
        assert f'"{t}"' in mc, t
    assert "SCScreenshotManager" in mc and "AXUIElementPerformAction" in mc and "keyboardSetUnicodeString" in mc
    assert "MenuBarExtra" in srcs["App.swift"] and "停止 aiw 操作" in srcs["App.swift"]
    assert "/api/phone/safety" in srcs["Safety.swift"]
    plist = (ROOT / "apps" / "mac" / "Info.plist").read_text()
    ios = (ROOT / "apps" / "ios" / "Info.plist").read_text()
    ver = re.search(r"CFBundleShortVersionString</key>\s*<string>([^<]+)", ios).group(1)
    assert f"<string>{ver}</string>" in plist and "LSUIElement" in plist and "13.0" in plist
    wf = (ROOT / ".github" / "workflows" / "mac.yml").read_text()
    assert "apps/mac/build-app.sh" in wf and "upload-artifact" in wf and "AIW-mac" in wf
    assert "apps/mac/Info.plist" in (ROOT / "scripts" / "bump-version.sh").read_text()


def test_settings_keys_and_web_entries():
    main = (ROOT / "services" / "api" / "aiw_api" / "main.py").read_text(encoding="utf-8")
    for k in ("omni_screen_control", "omni_screen_fps", "omni_screen_mac_fps", "omni_screen_minutes", "mac_control"):
        assert f'"{k}"' in main, k
    ui = (ROOT / "apps" / "web" / "ui.js").read_text(encoding="utf-8")
    assert "通话中控制屏幕" in ui and 'name="omni_screen_control"' in ui and "/api/mac_control" in ui
    app = (ROOT / "apps" / "web" / "app.js").read_text(encoding="utf-8")
    assert "body.omni_screen_control" in app and "task_targets?mac=1" in app
