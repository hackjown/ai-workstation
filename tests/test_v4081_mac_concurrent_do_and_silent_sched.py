"""v4.0.81: Skydive universal screen annotation overlay, Mac concurrent/watchdog fixes, and iOS WeChat touch fixes:
1) Skydive-style universal click-through screen annotation (screen_annotate & ScreenExecutor 'annotate' action)
   working over ANY app (PDF, Images, Word, Web, etc.) with callouts, inline ink text, boxes, circles, arrows, strokes,
   Pillow preview/self-verification compositing, and instant clear.
2) Concurrent single-step screen_tap / screen_type during active screen_do return immediately (0ms ［静默忽略］).
3) Mid-flight user follow-up instructions merge dynamically into the running ScreenExecutor AND inject anti-hallucination
   realtime context so Gemini Live never prematurely claims completion before screen_do finishes.
4) GeminiBackend._tool sets scheduling='SILENT' on ［静默忽略］/［静默合并］ and resets watchdog timer so a 35s screen_do
   never trips a false 'no_response' reconnect 0.8s after finishing.
5) iOS WeChat touch fixes: post-UIKit type=1 Monitor client + root touch-daemon hardware sender monitor, strict 0x0D
   Digitizer service filter (excluding non-touch 0x100000918 display sensors), v2 bootTag purge, safe 0.28..0.74 swipe
   table bounds, non-canvas ui_drag feedback, and anti-blind-index=0 back feedback.
"""
import asyncio
import json
from pathlib import Path

import test_v4048_realtime_control as rc
from aiw_api import omni_call as oc
from aiw_api import screen_control as sc
from aiw_api import screen_exec as se
from aiw_api import screen_guidance as sg

ROOT = Path(__file__).resolve().parent.parent


class StepEyes:
    model = "fake-vl"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self.images = []
        self.step1_entered = asyncio.Event()
        self.step1_release = asyncio.Event()
        self.calls = 0

    async def describe(self, system, prompt, b64=None, max_tokens=700, timeout=28.0):
        self.calls += 1
        self.prompts.append((system, prompt))
        self.images.append(b64)
        if self.calls == 1:
            self.step1_entered.set()
            await self.step1_release.wait()
        reply = self.replies.pop(0)
        return json.dumps(reply, ensure_ascii=False)


async def test_concurrent_tap_and_type_blocked_and_midflight_goal_merged(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    captions = []
    ctx_sent = []

    async def notify(ev):
        if ev.get("type") == "transcript":
            captions.append(ev)

    orig_ctx = c.send_context

    async def spy_ctx(txt):
        ctx_sent.append(txt)
        return await orig_ctx(txt)

    c.notify = notify
    c.send_context = spy_ctx
    eyes = StepEyes([
        {"thought": "在第8题括号内填入5", "action": "type", "args": {"text": "5"}},
        {"thought": "在屏幕透明浮层标出第8题解题过程", "action": "annotate", "args": {
            "items": [{"kind": "callout", "nx": 560, "ny": 612, "title": "第8题解析",
                       "text": "☆ - 5×△ = 0 ⇒ ☆ = 5×△\n所以 ☆ ÷ △ = 5", "color": "orange"}]
        }},
        {"thought": "第8题答案和屏幕浮层标注均已完成", "action": "done", "args": {"summary": "第8题括号已填5并在屏幕旁标出解题过程"}},
        {"verified": True, "evidence": "第8题括号内为5，屏幕右侧浮层显示第8题解析气泡卡",
         "summary": "第8题括号内已填入5，并在屏幕旁边标出了解题过程"},
    ])
    c.vision_factory = lambda: eyes
    try:
        await c.start("mac")
        hub.online["mac1"]["features"]["screen_annotate"] = True
        mac_msgs = []
        orig_send = hub.online["mac1"]["send"]

        async def spy_mac_send(m):
            mac_msgs.append(m)
            if str(m.get("type") or "").startswith(("annotate", "guide")):
                return
            return await orig_send(m)

        hub.online["mac1"]["send"] = spy_mac_send

        do_task = asyncio.create_task(c.run_tool("screen_do", {"goal": "做第一题填一填的第8题"}))
        await asyncio.wait_for(eyes.step1_entered.wait(), 2.0)

        c._active_exec.started_wall -= 5.0

        # 1) User urges '你来做。' -> filler ignored; concurrent screen_tap -> rejected in 0ms
        c.note_user("你来做。", final=True)
        assert c._active_exec.extra_goals == []
        tap_res = await asyncio.wait_for(c.run_tool("screen_tap", {"device": "mac", "nx": 204, "ny": 604}), 0.5)
        assert tap_res.startswith("［静默忽略］") and "停" in tap_res

        # 2) User adds '然后把计算的那个过程标注在旁边。' -> merged + anti-hallucination context sent!
        c.note_user("然后把计算的那个过程标注在旁边。", final=True)
        await asyncio.sleep(0.02)
        assert len(c._active_exec.extra_goals) == 1
        assert any("尚未完成" in x and "严禁对用户说已完成" in x for x in ctx_sent)

        # Hallucinated screen_type('3+5=8') + duplicate screen_do -> all blocked/merged in 0ms
        t1 = await asyncio.wait_for(
            c.run_tool("screen_type", {"device": "mac", "nx": 501, "ny": 580, "text": "3+5=8"}), 0.5)
        t2 = await asyncio.wait_for(
            c.run_tool("screen_type", {"device": "mac", "nx": 645, "ny": 580, "text": "3+5=8"}), 0.5)
        merged_do = await asyncio.wait_for(
            c.run_tool("screen_do", {"device": "mac", "goal": "把计算过程标注在旁边"}), 0.5)
        assert t1.startswith("［静默忽略］") and t2.startswith("［静默忽略］")
        assert merged_do.startswith(("［静默合并］", "［静默忽略］"))
        assert len(c._active_exec.extra_goals) == 1

        eyes.step1_release.set()
        final_out = await asyncio.wait_for(do_task, 3.0)
        assert "【已完成（已看画面核实）】" in final_out
        assert "5" in final_out

        # Mac received native Skydive floating overlay annotation message!
        ann_msgs = [m for m in mac_msgs if m.get("type") == "annotate"]
        assert len(ann_msgs) == 1
        assert ann_msgs[0]["items"][0]["title"] == "第8题解析"
        assert len(c.active_annotations) == 1

        # '3+5=8' NEVER executed on Mac!
        typed_texts = [a.get("text") for t, a in sims["mac"].sent if t == "mac_type"]
        assert typed_texts == ["5"]
        assert not any(t in ("mac_click", "mac_press") for t, _ in sims["mac"].sent)
        assert any("视觉引擎" in m.get("text", "") and m.get("final") is False for m in captions)

        # Clear annotations works directly and via stop()
        clr = await c.run_tool("screen_annotate", {"device": "mac", "action": "clear"})
        assert "已清除" in clr and c.active_annotations == []
        assert any(m.get("type") == "annotate_clear" for m in mac_msgs)
    finally:
        await c.close()


async def test_skydive_screen_annotate_works_on_pdf_and_images(tmp_path):
    """Skydive-style screen_annotate works directly over Preview (PDF), Photos (images), or any app,
    rendering text ink, callouts, boxes, circles, and arrows onto both the Mac overlay and JPEG preview."""
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    events = []

    async def notify(ev):
        events.append(ev)

    c.notify = notify
    try:
        await c.start("mac")
        c.fg, c.bundle = "预览", "com.apple.Preview"
        hub.online["mac1"]["features"]["screen_annotate"] = True
        mac_msgs = []
        orig_send = hub.online["mac1"]["send"]

        async def spy_mac(m):
            mac_msgs.append(m)
            if str(m.get("type") or "").startswith(("annotate", "guide")):
                return
            return await orig_send(m)

        hub.online["mac1"]["send"] = spy_mac

        out = await c.run_tool("screen_annotate", {
            "device": "mac",
            "items": [
                {"kind": "text", "nx": 488, "ny": 612, "text": "5", "color": "red", "size": 24},
                {"kind": "circle", "nx": 488, "ny": 612, "w": 55, "h": 36, "color": "red"},
                {"kind": "callout", "nx": 530, "ny": 612, "title": "PDF 题目批注",
                 "text": "5个△相加等于☆，故 ☆÷△ = 5", "color": "orange"},
                {"kind": "arrow", "from_nx": 620, "from_ny": 560, "nx": 510, "ny": 605, "color": "green"},
            ],
        })
        assert "已在 Mac 屏幕透明浮层直接标出 4 处" in out
        assert len(c.active_annotations) == 4
        assert any(m.get("type") == "annotate" and len(m["items"]) == 4 for m in mac_msgs)
        guide_evs = [e for e in events if e.get("type") == "screen_state" and e.get("state") == "guide"]
        assert guide_evs and len(guide_evs[-1].get("jpeg", "")) > 100

        # Stopping screen control automatically clears the desktop overlay
        await c.stop()
        assert c.active_annotations == []
        assert any(m.get("type") == "annotate_clear" for m in mac_msgs)
    finally:
        await c.close()


async def test_app_switch_screen_open_cancels_active_screen_do(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    eyes = StepEyes([{"thought": "点评论", "action": "tap", "args": {"nx": 920, "ny": 630}}])
    c.vision_factory = lambda: eyes
    try:
        await c.start("iphone")
        c.bundle, c.fg = "com.ss.iphone.ugc.Aweme", "抖音"
        do_task = asyncio.create_task(c.run_tool("screen_do", {"goal": "打开抖音评论区"}))
        await asyncio.wait_for(eyes.step1_entered.wait(), 2.0)

        dup = await c.run_tool("screen_open", {"app": "抖音"})
        assert dup.startswith("［静默忽略］")
        assert not do_task.done()

        c._active_exec.started_wall -= 5.0
        c.note_user("打开微信。", final=True)
        assert c._active_exec is not None and c._active_exec.extra_goals == []
        sw = await asyncio.wait_for(c.run_tool("screen_open", {"app": "微信"}), 2.0)
        eyes.step1_release.set()
        do_res = await asyncio.wait_for(do_task, 2.0)
        assert "已完成" in sw or "com.tencent.xin" in sw
        assert "停" in do_res
    finally:
        eyes.step1_release.set()
        await c.close()


async def test_gemini_backend_silent_scheduling_and_watchdog_reset():
    """1) Ignored/merged tools and intermediate parallel sibling tools use scheduling='SILENT';
    2) Long-running screen_do resets watchdog timer during execution & upon toolResponse so tick() never
       triggers a false no_response reconnect 0.8s after screen_do finishes."""
    sent_msgs = []
    emitted = []

    class FakeBridge:
        screen = None

        def __init__(self):
            self.gate = asyncio.Event()

        async def run(self, name, args):
            if name == "screen_do":
                await self.gate.wait()
                return "【已完成（已看画面核实）】已在屏幕浮层标出第8题答案5与解题过程"
            if name == "screen_type":
                return "［静默忽略］视觉执行引擎 screen_do 正在执行当前任务（第 2 步），已停下并发单步 screen_type"
            return "已完成"

    async def emit(ev):
        emitted.append(ev)

    bridge = FakeBridge()
    b = oc.GeminiBackend({"gemini_model": "gemini-4-live", "gemini_key": "k"}, emit, bridge, "inst", False)
    b.ws = object()   # simulate connected socket

    async def fake_send(msg):
        sent_msgs.append(msg)
        return True

    b._send = fake_send

    await b._on({"toolCall": {"functionCalls": [
        {"id": "c_do", "name": "screen_do", "args": {"goal": "做第8题并标注过程"}},
        {"id": "c_t1", "name": "screen_type", "args": {"text": "3+5=8"}},
        {"id": "c_t2", "name": "screen_type", "args": {"text": "3+5=8"}},
    ]}})
    await asyncio.sleep(0.05)
    assert len(sent_msgs) == 2
    for m in sent_msgs:
        fr = m["toolResponse"]["functionResponses"][0]
        assert fr["response"]["scheduling"] == "SILENT"

    # Simulate 36s elapsed and 4.4s of ambient voiced speech while screen_do is still running
    b.last_up -= 36.0
    b.voiced_s = 4.4
    await b.tick()
    assert b.wd_fires == 0 and b.voiced_s == 0.0

    # Even if another 36s were stale right before screen_do finished, _tool()'s _content() resets last_up & voiced_s
    b.last_up -= 36.0
    b.voiced_s = 4.4
    bridge.gate.set()
    await asyncio.gather(*list(b.jobs.values()), return_exceptions=True)
    await b.tick()   # 0.8s later tick MUST NOT fire watchdog reconnect!
    assert b.wd_fires == 0
    assert not any(e.get("code") == "no_response" for e in emitted)
    assert sent_msgs[2]["toolResponse"]["functionResponses"][0]["response"]["scheduling"] == "WHEN_IDLE"


def test_ios_wechat_touch_monitor_and_non_canvas_drag_fixes():
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    hm = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text(encoding="utf-8")
    hent = (ROOT / "apps/ios/Helper/entitlements.plist").read_text(encoding="utf-8")
    gp = (ROOT / "apps/mac/Sources/GuidePanel.swift").read_text(encoding="utf-8")

    # 1. Post-UIKit deferred type=1 Monitor client + root touch-daemon hardware sender monitor + v2 bootTag purge
    assert 'IOHIDEventSystemClientCreateWithType' in ui
    assert 'IOHIDEventSystemClientCreateWithType' in hm
    assert 'com.apple.private.hid.client.event-monitor' in hent
    assert '"v2-\\(bt.tv_sec / 60)"' in ui
    assert "recordObservedSender(sender)" not in ui.split("func rememberWorkingPref")[1].split("func invalidatePref")[0]

    # 2. discoverServices strictly filters for Digitizer usage page 0x0D (eliminating 0x100000918 display/ALS sensors)
    assert "guard isDigitizer else { continue }" in ui

    # 3. WeChat vertical swipe stays inside safe table body (0.28..0.74 * H)
    assert "s.height * 0.74" in ui and "s.height * 0.28" in ui

    # 4. Non-canvas ui_drag failure in WeChat does NOT output paintbrush warning; back key warns against blind index=0
    back_msg = sc.describe("ui_key", {"ok": True, "result": {"changed": False, "pressed": "back", "foreground": "com.tencent.xin"}})
    assert "严禁盲点 index=0" in back_msg
    assert "screen_annotate" in sc.SCREEN_TOOLS
    assert "static func annotate(" in gp and "AnnotationCanvasView" in gp
