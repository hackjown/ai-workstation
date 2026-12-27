"""v4.0.82: fixes from 4.0.81 live Mac Word & iPhone WeChat telemetry:
1) ScreenExecutor passes active floating annotations explicitly in user_prompt & verify (since NSPanel has
   sharingType=.none), captures high_res (2200px, q=0.85) unobstructed screenshots, and prevents 17-step annotate()
   loops and 8-step open(already_front) loops.
2) Dockerfile installs fonts-wqy-zenhei so Pillow phone previews render crisp Chinese text instead of tofu boxes.
3) Audio model goal prompt forbids stuffing low-res hallucinated math formulas ('如果△-△-△-△=□') into screen_do(goal).
4) iOS UIControl:
   - 48-bit primary multitouch senders (0x00065FAF...) sort ahead of trailing 0x100000918 callbacks (+ page-aligned base)
   - helper & app routes interleave in retryCandidates so neither route starves the other
   - ui_type re-enables AX automation (prepareNow) before axInsert so WeChat search types via AX instead of pasteboard,
     and verifies UIPasteboard write succeeded before pressing Cmd+V (never pasting old unrelated clipboard contents).
"""
from pathlib import Path

import test_v4048_realtime_control as rc
from aiw_api import screen_control as sc
from aiw_api import screen_exec as se

ROOT = Path(__file__).resolve().parent.parent


class SeqEyes:
    model = "fake-vl"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    async def describe(self, system, prompt, b64=None, max_tokens=700, timeout=28.0):
        import json
        self.prompts.append((system, prompt))
        return json.dumps(self.replies.pop(0), ensure_ascii=False)


async def test_annotate_state_shown_in_prompt_and_duplicate_annotate_loop_blocked(tmp_path):
    """After step 1 annotate(), step 2 sees 【当前屏幕透明浮层已生效显示的标注】 in user_prompt,
    blocks redundant repeat annotate() calls, and verifies cleanly with active_annotations passed to verifier."""
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    ann_action = {
        "thought": "在试卷第8题旁标出解析",
        "action": "annotate",
        "args": {"items": [{"kind": "callout", "nx": 550, "ny": 612, "title": "第8题解析",
                            "text": "☆ - 5×△ = 0 ⇒ ☆ = 5×△，故 ☆ ÷ △ = 5"}]},
    }
    eyes = SeqEyes([
        ann_action,
        # Model mistakenly tries the exact same annotate again -> intercepted immediately!
        ann_action,
        # Next turn model sees the interception + active annotation block and outputs done
        {"thought": "浮层标注已在显示，直接完成", "action": "done", "args": {"summary": "第8题已标注"}},
        # Verifier receives 【当前屏幕透明浮层已生效显示的标注】 and confirms
        {"verified": True, "evidence": "原图第8题为5个△，浮层标注☆÷△=5正确", "summary": "第8题答案5及解题过程已标在屏幕旁"},
    ])
    c.vision_factory = lambda: eyes
    try:
        await c.start("mac")
        hub.online["mac1"]["features"]["screen_annotate"] = True
        orig_send = hub.online["mac1"]["send"]

        async def safe_send(m):
            if str(m.get("type") or "").startswith(("annotate", "guide")):
                return
            return await orig_send(m)

        hub.online["mac1"]["send"] = safe_send

        out = await c.run_tool("screen_do", {"goal": "做第一大题填一填第8题并标注解题过程"})
        assert "【已完成（已看画面核实）】" in out
        # Step 2 prompt AND verifier prompt both explicitly include active floating annotation details
        assert "【当前屏幕透明浮层已生效显示的标注】" in eyes.prompts[1][1]
        assert "☆ ÷ △ = 5" in eyes.prompts[1][1]
        assert "【当前屏幕透明浮层已生效显示的标注】" in eyes.prompts[-1][1]
    finally:
        await c.close()


async def test_redundant_open_already_front_loop_blocked_in_screen_do(tmp_path):
    """Reproduces 227.2s..242.6s WeChat loop: if WeChat is already in front, ScreenExecutor blocks repeated open('微信')
    instead of letting already_front waste 8 steps."""
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    eyes = SeqEyes([
        {"thought": "打开微信", "action": "open", "args": {"app": "微信"}},
        {"thought": "已经在微信，点击联系人", "action": "done", "args": {"summary": "已在微信界面"}},
        {"verified": True, "evidence": "当前前台为微信", "summary": "已在微信界面"},
    ])
    c.vision_factory = lambda: eyes
    try:
        sims["phone"].fg = "com.tencent.xin"
        await c.start("iphone")
        sent_before = len(sims["phone"].sent)
        out = await c.run_tool("screen_do", {"goal": "在微信搜索黄燕"})
        assert "【已完成（已看画面核实）】" in out
        # ui_open_app was NEVER sent to the phone because WeChat was already in the foreground!
        assert not any(t == "ui_open_app" for t, _ in sims["phone"].sent[sent_before:])
        assert "拦截重复 open(微信)" in eyes.prompts[1][1]
    finally:
        await c.close()


def test_dockerfile_cjk_font_and_ios_pasteboard_and_interleaved_routes():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "fonts-wqy-zenhei" in dockerfile

    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    ent = (ROOT / "apps/ios/entitlements.plist").read_text(encoding="utf-8")
    hm = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text(encoding="utf-8")

    # 1. WeChat ui_type re-enables AX automation before axInsert AND guards pasteboard against pasting stale clipboard
    assert "if !automationOn { prepareNow() }" in ui.split("private func type(")[1].split("private func fieldText(")[0]
    assert "已阻止粘贴旧剪贴板内容" in ui
    assert "com.apple.Pasteboard.background-access" in ent
    assert "com.apple.UIKit.pasteboardd" in ent

    # 2. Interleaved helper/app retry routes + clean single-client root touch-daemon
    assert 'let routes: [String] = Self.helperPath != nil ? ["helper", "app"] : ["app"]' in ui
    assert "startDaemonTouchMonitor" not in hm

    # 3. Audio model forbidden from copying guessed math formulas into screen_do(goal)
    assert "严禁把你自己猜的算式" in sc.NOTE
    assert "完全忽略 `goal` 里的算式文本" in se.SYSTEM
