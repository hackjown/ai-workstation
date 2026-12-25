"""v4.0.69: general-purpose Skydive/Freefall upgrades across ALL iOS & Mac apps —
1) Truthful describe(): changed=False never says 「已完成」 (returns 「未生效」);
2) Generic Undo-button verification for canvas drawing/editing in any app (pan without stroke -> 未生效);
3) Immediate screen_pts from tree/frame before first normalized action;
4) Silent execution + fact-only reporting protocol, unified screen_* surface (hides competing iphone_quick_action);
5) iOS persistent Unix-socket touch-daemon + safe-area top-nav guard + top search-bar detection + hybrid AX refresh;
6) Freefall-style Dual-Brain Vision Executor (screen_do / screen_exec.py) for both iOS & Mac."""
import asyncio
import base64
import io
import json
from pathlib import Path

from aiw_api import omni_call as oc, screen_control as sc, screen_exec as se

ROOT = Path(__file__).resolve().parent.parent


def _jpeg():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (240, 240, 240)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def test_version_and_ios_daemon_and_safe_area():
    assert "<string>4.0." in (ROOT / "apps/ios/Info.plist").read_text(encoding="utf-8")
    assert "<string>4.0." in (ROOT / "apps/mac/Info.plist").read_text(encoding="utf-8")
    assert "versionName=4.0." in (ROOT / "apps/android/version.properties").read_text(encoding="utf-8")

    hm = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text(encoding="utf-8")
    assert "cmdTouchDaemon(void)" in hm and '"/tmp/aiw-touch.sock"' in hm and '"touch-daemon"' in hm

    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    assert "private func helperSocketGesture(" in ui and 'AIWSpawnHelperDetached(path, ["touch-daemon"])' in ui
    assert "private var topSafeInset: CGFloat" in ui
    assert "if midPd > 0.015" in ui and "emptyTree[curFg] = nil" in ui
    assert "$0.frame.midY < screen.height * 0.22" in ui


def test_describe_never_lies_and_silent_protocol():
    bad = sc.describe("ui_tap", {"ok": True, "result": {"changed": False, "foreground": "com.example.app"}})
    assert bad.startswith("未生效") and not bad.startswith("已完成")

    good = sc.describe("ui_tap", {"ok": True, "result": {"changed": True, "foreground": "com.example.app"}})
    assert good.startswith("已完成")

    assert "不要播报中间进度" in sc.NOTE and "严禁说假话" in sc.NOTE
    assert "screen_do" in sc.SCREEN_TOOLS


def test_generic_undo_disabled_catches_canvas_pan():
    disabled_tree = '[0] button "返回" (0,47,44,44) tap\n[1] button "撤销" (50,47,47,44)\n[2] button "工具" (200,800,44,44) tap'
    enabled_tree = '[0] button "返回" (0,47,44,44) tap\n[1] button "撤销" (50,47,47,44) tap\n[2] button "工具" (200,800,44,44) tap'
    assert sc._undo_disabled(disabled_tree) is True
    assert sc._undo_disabled(enabled_tree) is False

    class Hub:
        def __init__(self):
            self.trees = [disabled_tree, enabled_tree]
            self.last = disabled_tree

        def last_tree(self, dev):
            return self.last

        async def capture(self, tool, args, dev, ttl=6.0):
            if tool == "ui_tree":
                return {"ok": True, "result": {"tree": self.last, "screen": [390, 844]}}
            return {"ok": True, "result": {"jpeg_b64": _jpeg(), "screen": [390, 844], "width": 390, "height": 844}}

        async def call(self, tool, raw, ttl=20.0, device_id=None):
            t = self.trees.pop(0)
            self.last = t
            # Even if pixel diff says changed=True (because canvas panned), disabled Undo proves no stroke committed
            return {"ok": True, "result": {"changed": True, "foreground": "com.example.canvas", "tree": t}}

    async def noop(*_a, **_k):
        return True

    ctrl = sc.ScreenControl(None, Hub(), noop, noop)
    ctrl.device, ctrl.device_id, ctrl.active = "iphone", "d1", True
    # First draw: screen_pts is None -> auto-fetches frame -> converts 0-1000 coords, AND catches pan (Undo still disabled)
    out1 = asyncio.run(ctrl.run_tool("screen_draw", {"strokes": [[[500, 500], [600, 600]]]}))
    assert ctrl.screen_pts == (390.0, 844.0)
    assert out1.startswith("未生效") and "撤销按钮仍未激活" in out1 and ctrl.draw_fail == 1

    # Second draw: Undo becomes enabled -> real draw succeeds
    out2 = asyncio.run(ctrl.run_tool("screen_draw", {"strokes": [[[500, 500], [600, 600]]]}))
    assert out2.startswith("已完成") and ctrl.draw_ok == 1


def test_hides_competing_iphone_quick_action_when_screen_control_on():
    b = oc.ToolBridge(chat=None)
    b.phone_id = "iphone:abc"
    names_off = {s["function"]["name"] for s in b.specs()}
    assert "iphone_quick_action" in names_off

    b.screen = object()
    names_on = {s["function"]["name"] for s in b.specs()}
    assert "iphone_quick_action" not in names_on
    assert "screen_do" in names_on and "screen_open" in names_on


def test_screen_do_dual_brain_executor_end_to_end():
    assert se.extract_json('```json\n{"action":"tap","args":{"nx":500,"ny":300}}\n```')["action"] == "tap"
    assert se.extract_json('thinking... {"action":"done","args":{"summary":"ok"}} trailing')["action"] == "done"

    class FakeEyes:
        def __init__(self, replies):
            self.replies = list(replies)
            self.model = "fake-vl"

        async def describe(self, system, user, image_b64, max_tokens):
            return self.replies.pop(0)

    calls = []

    class Hub:
        def last_tree(self, dev):
            return '[0] button "搜索" (300,70,40,40) tap'

        async def capture(self, tool, args, dev, ttl=6.0):
            if tool.endswith("_tree"):
                return {"ok": True, "result": {"tree": '[0] button "搜索" (300,70,40,40) tap', "screen": [390, 844],
                                               "foreground": "com.example.app"}}
            return {"ok": True, "result": {"jpeg_b64": _jpeg(), "screen": [390, 844], "width": 390, "height": 844,
                                           "foreground": "com.example.app"}}

        async def call(self, tool, raw, ttl=20.0, device_id=None):
            calls.append((tool, raw))
            # First tap fails (changed=False); second tap succeeds
            changed = len(calls) != 1
            return {"ok": True, "result": {"changed": changed, "foreground": "com.example.app",
                                           "tree": '[0] textField (40,70,300,36) tap'}}

    async def noop(*_a, **_k):
        return True

    # Vision brain: step 1 taps -> fails -> step 2 tries to falsely say done (REJECTED by verification gate!) ->
    # step 3 taps different coords -> succeeds -> step 4 verifies & returns done
    eyes = FakeEyes([
        json.dumps({"thought": "点搜索", "action": "tap", "args": {"index": 0}}),
        json.dumps({"thought": "谎报完成", "action": "done", "args": {"summary": "假完成"}}),
        json.dumps({"thought": "换坐标点搜索", "action": "tap", "args": {"nx": 800, "ny": 90}}),
        json.dumps({"thought": "看到搜索框已打开", "action": "done", "args": {"summary": "已打开搜索页"}}),
        json.dumps({"verified": True, "evidence": "显示搜索输入框和结果页", "summary": "已打开搜索页"}),
    ])
    ctrl = sc.ScreenControl(None, Hub(), noop, noop, vision_factory=lambda: eyes)
    ctrl.device, ctrl.device_id, ctrl.active = "iphone", "d1", True
    out = asyncio.run(ctrl.run_tool("screen_do", {"goal": "打开搜索页"}))
    assert out == "【已完成（已看画面核实）】已打开搜索页"
    assert len(calls) == 2 and calls[0][0] == "ui_tap" and calls[1][0] == "ui_tap"

    # High-risk confirmation pauses cleanly and asks user
    eyes_confirm = FakeEyes([
        json.dumps({"thought": "需要发消息前确认", "action": "need_confirm", "args": {"what": "给张三发送「你好」"}}),
    ])
    ctrl2 = sc.ScreenControl(None, Hub(), noop, noop, vision_factory=lambda: eyes_confirm)
    ctrl2.device, ctrl2.device_id, ctrl2.active = "mac", "m1", True
    out_c = asyncio.run(ctrl2.run_tool("screen_do", {"goal": "给张三发你好"}))
    assert out_c.startswith("【需要用户确认】") and "张三" in out_c
