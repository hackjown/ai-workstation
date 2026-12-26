"""v4.0.81: server-side fixes from 4.0.79 Mac Word exam session:
1) Concurrent single-step screen_tap / screen_type during active screen_do return immediately (0ms ［静默忽略］)
   instead of queueing behind _intent_lock and typing wrong hallucinated math ('3+5=8') after screen_do finishes.
2) Mid-flight user follow-up instructions (via note_user OR duplicate screen_do) merge dynamically into the
   running ScreenExecutor goal so both the answer and side annotation finish in one verified run.
3) GeminiBackend._tool sets scheduling='SILENT' on ［静默忽略］/［静默合并］ and intermediate sibling tool completions,
   so only the final authoritative tool response uses 'WHEN_IDLE' (eliminating triple repeated completion speech).
4) Word side-annotation & neighbor-question non-pollution rules + live non-final step caption progress.
"""
import asyncio
import json

import test_v4048_realtime_control as rc
from aiw_api import omni_call as oc
from aiw_api import screen_control as sc
from aiw_api import screen_exec as se


class StepEyes:
    model = "fake-vl"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self.step1_entered = asyncio.Event()
        self.step1_release = asyncio.Event()
        self.calls = 0

    async def describe(self, system, prompt, b64=None, max_tokens=700, timeout=28.0):
        self.calls += 1
        self.prompts.append((system, prompt))
        if self.calls == 1:
            self.step1_entered.set()
            await self.step1_release.wait()
        reply = self.replies.pop(0)
        return json.dumps(reply, ensure_ascii=False)


async def test_concurrent_tap_and_type_blocked_and_midflight_goal_merged(tmp_path):
    """Reproduces the exact 4.0.79 Mac Word timeline:
    - screen_do starts solving Question 8 ('5')
    - concurrent screen_tap(nx=204, ny=604) and two screen_type(text='3+5=8') arrive while screen_do runs
    - user speaks mid-flight '然后把计算的那个过程标注在旁边。' (+ optional tool screen_do merge)
    - verify: '3+5=8' NEVER reaches Mac; '5' and '☆=5×△，☆÷△=5' from ScreenExecutor DO execute; live captions fire.
    """
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    captions = []

    async def notify(ev):
        if ev.get("type") == "transcript":
            captions.append(ev)

    c.notify = notify
    eyes = StepEyes([
        # Step 1: type '5' inside Question 8 parentheses
        {"thought": "在第8题括号内填入5", "action": "type", "args": {"text": "5"}},
        # Step 2: sees dynamically appended side-annotation goal, types process on Question 8's end
        {"thought": "在第8题本行句号后标注计算过程", "action": "type", "args": {"text": " （☆=5×△，☆÷△=5）"}},
        # Step 3: done
        {"thought": "第8题答案和旁注均已完成", "action": "done", "args": {"summary": "第8题括号已填5并在本行旁标注计算过程"}},
        # Independent verifier verdict
        {"verified": True, "evidence": "第8题括号内为5，本行末尾有（☆=5×△，☆÷△=5），第7题未被修改",
         "summary": "第8题括号内已填入5，并在第8题旁边标注了计算过程"},
    ])
    c.vision_factory = lambda: eyes
    try:
        await c.start("mac")
        do_task = asyncio.create_task(c.run_tool("screen_do", {"goal": "做第一题填一填的第8题"}))
        await asyncio.wait_for(eyes.step1_entered.wait(), 2.0)

        # Simulate 3s elapsed so note_user treats utterances as mid-flight rather than the initial trigger
        c._active_exec.started_wall -= 5.0

        # 1) User urges '你来做。' -> filler ignored; audio model emits concurrent screen_tap -> rejected in 0ms
        c.note_user("你来做。", final=True)
        assert c._active_exec.extra_goals == []
        tap_res = await asyncio.wait_for(c.run_tool("screen_tap", {"device": "mac", "nx": 204, "ny": 604}), 0.5)
        assert tap_res.startswith("［静默忽略］") and "停" in tap_res

        # 2) User adds '然后把计算的那个过程标注在旁边。' -> merged into running ScreenExecutor!
        c.note_user("然后把计算的那个过程标注在旁边。", final=True)
        assert len(c._active_exec.extra_goals) == 1

        # Audio model also tries two hallucinated screen_type('3+5=8') + a duplicate screen_do -> all blocked/merged in 0ms!
        t1 = await asyncio.wait_for(
            c.run_tool("screen_type", {"device": "mac", "nx": 501, "ny": 580, "text": "3+5=8"}), 0.5)
        t2 = await asyncio.wait_for(
            c.run_tool("screen_type", {"device": "mac", "nx": 645, "ny": 580, "text": "3+5=8"}), 0.5)
        merged_do = await asyncio.wait_for(
            c.run_tool("screen_do", {"device": "mac", "goal": "把计算过程标注在旁边"}), 0.5)
        assert t1.startswith("［静默忽略］") and t2.startswith("［静默忽略］")
        assert merged_do.startswith(("［静默合并］", "［静默忽略］"))
        # Deduplicated: still exactly 1 extra goal
        assert len(c._active_exec.extra_goals) == 1

        # Let ScreenExecutor finish steps 1..3 + verification
        eyes.step1_release.set()
        final_out = await asyncio.wait_for(do_task, 3.0)
        assert "【已完成（已看画面核实）】" in final_out
        assert "5" in final_out and "计算过程" in final_out

        # Step 2 prompt & verifier prompt both carried the merged supplementary goal
        assert any("补充要求" in p and "计算过程" in p for _, p in eyes.prompts[1:])

        # CRITICAL: '3+5=8' and concurrent mac_click NEVER executed on Mac!
        typed_texts = [a.get("text") for t, a in sims["mac"].sent if t == "mac_type"]
        assert "3+5=8" not in typed_texts
        assert typed_texts == ["5", "（☆=5×△，☆÷△=5）"]
        assert not any(t in ("mac_click", "mac_press") for t, _ in sims["mac"].sent)

        # Non-final silent progress captions were emitted for call UI visibility
        assert any("视觉引擎" in m.get("text", "") and m.get("final") is False and m.get("speak") is False
                   for m in captions)
    finally:
        await c.close()


async def test_app_switch_screen_open_cancels_active_screen_do(tmp_path):
    """If the user explicitly switches to a different app ('打开微信') while screen_do is working in Douyin,
    screen_open cancels the superseded screen_do immediately instead of stalling 15s or being ignored."""
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    eyes = StepEyes([{"thought": "点评论", "action": "tap", "args": {"nx": 920, "ny": 630}}])
    c.vision_factory = lambda: eyes
    try:
        await c.start("iphone")
        c.bundle, c.fg = "com.ss.iphone.ugc.Aweme", "抖音"
        do_task = asyncio.create_task(c.run_tool("screen_do", {"goal": "打开抖音评论区"}))
        await asyncio.wait_for(eyes.step1_entered.wait(), 2.0)

        # Duplicate open of the SAME app is silently ignored
        dup = await c.run_tool("screen_open", {"app": "抖音"})
        assert dup.startswith("［静默忽略］")
        assert not do_task.done()

        # Switching to a DIFFERENT app ('微信') cancels Douyin screen_do and opens WeChat immediately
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


async def test_gemini_backend_silent_scheduling_prevents_triple_speech():
    """Concurrent ignored/merged tools and intermediate parallel sibling tools use scheduling='SILENT';
    only the final authoritative tool completion uses scheduling='WHEN_IDLE'."""
    sent_msgs = []
    emitted = []

    class FakeBridge:
        screen = None

        def __init__(self):
            self.gate = asyncio.Event()

        async def run(self, name, args):
            if name == "screen_do":
                await self.gate.wait()
                return "【已完成（已看画面核实）】括号内已填入5并在第8题旁标注计算过程"
            if name == "screen_type":
                return "［静默忽略］视觉执行引擎 screen_do 正在执行当前任务（第 2 步），已停下并发单步 screen_type"
            return "已完成"

    async def emit(ev):
        emitted.append(ev)

    bridge = FakeBridge()
    b = oc.GeminiBackend({"gemini_model": "gemini-4-live", "gemini_key": "k"}, emit, bridge, "inst", False)

    async def fake_send(msg):
        sent_msgs.append(msg)
        return True

    b._send = fake_send

    # Launch screen_do + two concurrent screen_type calls (exact 3-response pattern from 4.0.79 log)
    await b._on({"toolCall": {"functionCalls": [
        {"id": "c_do", "name": "screen_do", "args": {"goal": "做第8题"}},
        {"id": "c_t1", "name": "screen_type", "args": {"text": "3+5=8"}},
        {"id": "c_t2", "name": "screen_type", "args": {"text": "3+5=8"}},
    ]}})
    # Wait for the two fast rejected screen_type calls to send their toolResponses
    await asyncio.sleep(0.05)
    assert len(sent_msgs) == 2
    for m in sent_msgs:
        fr = m["toolResponse"]["functionResponses"][0]
        assert fr["name"] == "screen_type"
        assert fr["response"]["scheduling"] == "SILENT"

    # Now screen_do finishes -> being the final authoritative completion, it MUST get WHEN_IDLE!
    bridge.gate.set()
    await asyncio.gather(*list(b.jobs.values()), return_exceptions=True)
    assert len(sent_msgs) == 3
    last_fr = sent_msgs[2]["toolResponse"]["functionResponses"][0]
    assert last_fr["id"] == "c_do"
    assert last_fr["response"]["scheduling"] == "WHEN_IDLE"

    # Also test two normal parallel tools (e.g. ctrl+c + cmd+q) finishing together: exactly ONE WHEN_IDLE!
    sent_msgs.clear()
    await b._on({"toolCall": {"functionCalls": [
        {"id": "k1", "name": "screen_key", "args": {"key": "ctrl+c"}},
        {"id": "k2", "name": "screen_key", "args": {"key": "cmd+q"}},
    ]}})
    await asyncio.gather(*list(b.jobs.values()), return_exceptions=True)
    scheds = [m["toolResponse"]["functionResponses"][0]["response"]["scheduling"] for m in sent_msgs]
    assert sorted(scheds) == ["SILENT", "WHEN_IDLE"]


def test_word_side_annotation_and_non_pollution_rules_present():
    assert "严禁点击或把算式输进上一题" in se.SYSTEM
    assert "新建批注" in se.SYSTEM
    assert "相邻上下题目未被误改或污染" in se.SYSTEM
    assert "严禁语音模型自己猜算式并用 `screen_type(nx, ny)` 往文档里盲输" in sc.NOTE
    assert "screen_do 执行期间严禁穿插单步工具" in sc.NOTE
