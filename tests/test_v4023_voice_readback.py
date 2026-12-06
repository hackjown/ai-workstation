"""v4.0.23 语音转文字回读: whichever way a WeChat voice is converted in a call (微信陪聊 voice_to_text, or a plain
iPhone task from create_aiw_task), the transcript reaches the voice model as words to read out verbatim
(「黄艳说：……」 then 「怎么回？」) and a response is triggered; a failure is said out loud with its reason;
a transcript over 300 characters is read in part with how much is left."""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "services" / "api"))

from aiw_api import device_bridge as db, omni_call as oc, phone_target as pt, wechat_chat as wc  # noqa: E402
from agent_runtime import phone_voice as pv  # noqa: E402
from test_v4019_wechat_chat import FakeHub, Store, _session, chat_tree, run  # noqa: E402

LONG = "这是一段很长的语音内容" * 40   # 440 characters


# ------------------------------------------------------------------------------------------ the shared rules
def test_voice_goal_detection():
    for g in ("在微信里把黄艳的语音转成文字", "看看黄艳语音说了什么", "把黄燕发的语音转文字", "念一下张三的语音",
              "帮我听下老王发的语音内容"):
        assert pv.is_voice_goal(g), g
    for g in ("微信给黄艳发消息说明天见", "打开微信", "在微信里给张三发一条语音", "打开设置看看语言"):
        assert not pv.is_voice_goal(g), g


def test_summary_parse_and_failure():
    assert pv.parse_summary("黄艳说：你好在吗") == [("黄艳", "你好在吗")]
    assert pv.parse_summary("已完成。黄艳说：明天见，记得带伞") == [("黄艳", "明天见，记得带伞")]
    assert pv.parse_summary("黄艳说「明天几点到？」") == [("黄艳", "明天几点到？")]
    assert pv.parse_summary("1. 黄艳说：你好\n2. 黄艳说：在吗") == [("黄艳", "你好"), ("黄艳", "在吗")]
    assert pv.parse_summary("已将语音转为文字") == [] and not pv.done_ok("已将语音转为文字")
    assert pv.parse_summary("黄艳说：") == []   # an empty transcript is not a transcript
    assert pv.failed_summary("转文字失败：微信提示无法识别") and pv.done_ok("转文字失败：微信提示无法识别")


def test_readback_text_long_failed_and_notice():
    assert wc.readback_text("黄艳", "你好在吗") == "黄艳说：你好在吗"
    t = wc.readback_text("黄艳", LONG)
    assert t.startswith("黄艳说：" + LONG[:300]) and f"后面还有 {len(LONG) - 300} 字" in t and LONG not in t
    assert "没能识别" in wc.readback_text("黄艳", "无法识别")
    n = wc.readback_notice([("黄艳", "你好在吗")])
    assert "原样念给用户：「黄艳说：你好在吗」，再问一句「怎么回？」" in n
    f = wc.failure_notice("长按语音后没找到「转文字」菜单")
    assert "语音没转成文字" in f and "原样念给用户" in f
    # what a client that reads notices itself hears: only the words, never the instructions
    assert oc.spoken_of(n) == "黄艳说：你好在吗。怎么回？"
    assert oc.spoken_of(n + " " + wc.readback_notice([("张三", "好的")])) == "黄艳说：你好在吗。怎么回？ 张三说：好的。怎么回？"
    assert oc.spoken_of("任务已开始") == "任务已开始"
    # a verbatim notice is not "summarised briefly" by the model
    assert "一字不改" in oc.notice_prefix(n) and "简短" not in oc.notice_prefix(n)
    assert "简短" in oc.notice_prefix("任务已开始")


# ------------------------------------------------------------------------------------------ 陪聊 voice_to_text
MENU = {"text": '[0] button "复制" (60,150,60,40) tap\n[1] button "转文字" (130,150,60,40) tap',
        "bundle_id": wc.WECHAT, "screen": [390, 844]}


async def _started(hub, said, bubbles):
    w = _session(hub, said)
    await w.start("黄艳")
    hub.tree = chat_tree("黄艳", bubbles)
    await w.poll_once()
    return w


def _convert_to(hub, after_bubbles):
    def tap(a):
        if a.get("long_ms"):
            hub.tree = MENU
        elif a["index"] == 1 and hub.tree is MENU:
            hub.tree = chat_tree("黄艳", after_bubbles)
        return None
    hub.on_tool = {"ui_tap": tap}


def test_v2t_long_transcript_read_in_part(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = await _started(hub, said, ["黄艳,早", "黄艳,语音 59秒"])
        _convert_to(hub, ["黄艳,早", f"黄艳,语音 59秒,{LONG}"])
        out = await w.voice_to_text()
        assert "原样念给用户：「黄艳说：" + LONG[:300] in out and f"后面还有 {len(LONG) - 300} 字" in out
        assert "怎么回" in out
        await w.stop("user", quiet=True)
    run(go())


def test_v2t_wechat_could_not_recognise(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        w = await _started(hub, [], ["黄艳,早", "黄艳,语音 2秒"])
        _convert_to(hub, ["黄艳,早", "黄艳,语音 2秒,无法识别"])
        out = await w.voice_to_text()
        assert "语音没转成文字" in out and "没能识别" in out and "原样念给用户" in out and "黄艳说：无法识别" not in out
        await w.stop("user", quiet=True)
    run(go())


def test_v2t_no_menu_and_no_voice_are_spoken_failures(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        w = await _started(hub, [], ["黄艳,早"])
        out = await w.voice_to_text()
        assert "语音没转成文字" in out and "没有黄艳发来的语音" in out and "原样念给用户" in out
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 3秒"])
        hub.on_tool = {"ui_tap": lambda a: None}   # long-press shows no menu
        out = await w.voice_to_text()
        assert "没找到「转文字」菜单" in out and "原样念给用户" in out
        await w.stop("user", quiet=True)
    run(go())


def test_v2t_without_heard_voice_takes_newest_on_screen(monkeypatch):
    """A voice already on screen when 陪聊 started (history) and then scrolled - last_voice gone: still converted."""
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        w.last_voice = None
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 4秒"])
        _convert_to(hub, ["黄艳,早", "黄艳,语音 4秒,今晚吃什么"])
        out = await w.voice_to_text()
        assert "「黄艳说：今晚吃什么」" in out
        await w.stop("user", quiet=True)
    run(go())


def test_v2t_slow_transcript_told_later_by_poller(monkeypatch):
    monkeypatch.setenv("AIW_WECHAT_V2T_WAIT_S", "1")

    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = await _started(hub, said, ["黄艳,早", "黄艳,语音 9秒"])
        _convert_to(hub, ["黄艳,早", "黄艳,语音 9秒,转换中…"])
        out = await w.voice_to_text()
        assert "等了 1 秒还没出文字" in out and "原样念给用户" in out and "转好后我会自动念给你" in out
        hub.on_tool = {}
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 9秒,我晚点到"])
        n = len(said)
        await w.poll_once()
        assert len(said) == n + 1 and "原样念给用户：「黄艳说：我晚点到」" in said[-1]
        await w.stop("user", quiet=True)
    run(go())


# ------------------------------------------------------------------------------------------ the call side
class FakeSessions:
    def __init__(self):
        self.listeners = []


class FakeChat:
    def __init__(self, models=None):
        self.store = Store(models)
        self.secrets = None
        self.sessions = FakeSessions()
        self.started = []

    async def start_task(self, goal, machine_id=None, origin="", source=""):
        self.started.append((goal, machine_id))
        return {"data": {"task_id": f"t{len(self.started)}", "title": goal[:20], "machine_id": machine_id}}

    def agent_name(self):
        return "小秘"


class FakeBackend:
    """Records notices the way RealtimeBackend / GeminiBackend.send_notice would send them (each triggers a reply)."""
    mode = "gemini"
    responding = False

    def __init__(self):
        self.sent = []

    async def send_notice(self, text):
        self.sent.append(oc.notice_prefix(text, gemini=True) + text)
        return True


def _call(monkeypatch, hub, backend=True):
    monkeypatch.setattr(pt, "pick_phone", lambda store, hub=None: "iphone:dev-1")
    monkeypatch.setattr(db, "existing_hub", lambda store: hub)
    chat = FakeChat()
    events = []

    async def send(ev):
        events.append(ev)
    call = oc.OmniCall({}, send, chat=chat, video=False)
    if backend:
        call.backend = FakeBackend()
    call._attach_task_listener()
    return call, chat, events


async def _end(call, chat, tid, status, result, machine_id="iphone:dev-1"):
    task = SimpleNamespace(id=tid, machine_id=machine_id, prompt="在微信里把黄艳的语音转成文字", result=result)
    for fn in list(chat.sessions.listeners):
        await fn(task, "s1", {"type": "task.end", "status": status, "result": result})
    for j in list(call._bg):
        await j


def test_create_voice_task_marks_it_and_tells_model(monkeypatch):
    async def go():
        call, chat, _ = _call(monkeypatch, FakeHub())
        await call.bridge.prepare()
        out = await call.bridge.run("create_aiw_task", {"goal": "在微信里把黄艳的语音转成文字", "target": "iphone"})
        assert "转好了念给你" in out and call.bridge.is_voice_task("t1")
        out = await call.bridge.run("create_aiw_task", {"goal": "微信给黄艳发消息说明天见", "target": "iphone"})
        assert not call.bridge.is_voice_task("t2") and "转好了" not in out
        # 不在陪聊 voice_to_text is not a dead end
        out = await call.bridge.run("wechat_chat", {"action": "voice_to_text"})
        assert "create_aiw_task" in out and "转好了念给你" in out
    run(go())


def test_task_result_transcript_read_out_and_once(monkeypatch):
    async def go():
        hub = FakeHub()
        call, chat, _ = _call(monkeypatch, hub)
        call.bridge.voice_tasks["t1"] = "在微信里把黄艳的语音转成文字"
        call.bridge.tasks.append("t1")
        await _end(call, chat, "t1", "succeeded", "黄艳说：你好在吗，明天一起吃饭")
        sent = call.backend.sent
        assert len(sent) == 1
        assert "原样念给用户：「黄艳说：你好在吗，明天一起吃饭」，再问一句「怎么回？」" in sent[0]
        assert sent[0].startswith("［系统播报：把下面引号里的话一字不改地原样念给用户")
        assert "任务「" not in sent[0]
        assert not any(t == "ui_tree" for t, _ in hub.calls)   # the result carried it: no screen read
        await _end(call, chat, "t1", "succeeded", "黄艳说：你好在吗，明天一起吃饭")   # a repeated end: not again
        assert len(sent) == 1
    run(go())


def test_task_without_transcript_reads_phone_screen(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早", "我,在", "黄艳,语音 6秒,下午三点开会别忘了"]))
        call, chat, _ = _call(monkeypatch, hub)
        call.bridge.voice_tasks["t1"] = "把黄艳的语音转文字"
        call.bridge.tasks.append("t1")
        await _end(call, chat, "t1", "succeeded", "已将黄艳的语音转为文字")
        assert any(t == "ui_tree" for t, _ in hub.calls)
        assert "原样念给用户：「黄艳说：下午三点开会别忘了」" in call.backend.sent[-1]
    run(go())


def test_task_without_transcript_anywhere_says_so(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早", "黄艳,语音 6秒"]))   # not converted on screen either
        call, chat, _ = _call(monkeypatch, hub)
        call.bridge.voice_tasks["t1"] = "把黄艳的语音转文字"
        call.bridge.tasks.append("t1")
        await _end(call, chat, "t1", "succeeded", "已将黄艳的语音转为文字")
        s = call.backend.sent[-1]
        assert "语音没转成文字" in s and "没带回转出来的文字" in s and "原样念给用户" in s
    run(go())


def test_task_failed_reason_spoken(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        call, chat, _ = _call(monkeypatch, hub)
        call.bridge.voice_tasks["t1"] = "把黄艳的语音转文字"
        call.bridge.tasks.append("t1")
        await _end(call, chat, "t1", "succeeded", "转文字失败：微信提示无法识别这条语音")
        s = call.backend.sent[-1]
        assert "原样念给用户：「语音没转成文字，微信提示无法识别这条语音。」" in s
        call.bridge.voice_tasks["t2"] = "把黄艳的语音转文字"
        call.bridge.tasks.append("t2")
        await _end(call, chat, "t2", "failed", "iPhone 任务达到 30 步上限")
        assert "语音没转成文字，iPhone 任务达到 30 步上限" in call.backend.sent[-1]
    run(go())


def test_long_task_transcript_and_client_spoken_fallback(monkeypatch):
    """No send_notice (the turn backend / no backend): the client reads it out - only the words and 「怎么回？」."""
    async def go():
        call, chat, events = _call(monkeypatch, FakeHub(), backend=False)
        call.bridge.voice_tasks["t1"] = "把黄艳的语音转文字"
        call.bridge.tasks.append("t1")
        await _end(call, chat, "t1", "succeeded", "黄艳说：" + LONG)
        tr = [e for e in events if e.get("type") == "transcript" and e.get("speak")]
        assert tr, events
        text = tr[-1]["text"]
        assert text.startswith("黄艳说：" + LONG[:300]) and f"后面还有 {len(LONG) - 300} 字" in text
        assert text.endswith("怎么回？") and "原样念" not in text and "系统播报" not in text
    run(go())


def test_ordinary_task_end_unchanged(monkeypatch):
    async def go():
        call, chat, _ = _call(monkeypatch, FakeHub())
        call.bridge.tasks.append("t9")
        await _end(call, chat, "t9", "succeeded", "机票最低 680 元")
        assert call.backend.sent and "任务「" in call.backend.sent[-1] and "680" in call.backend.sent[-1]
    run(go())


# ------------------------------------------------------------------------------------------ the iPhone task itself
def test_phone_prompt_has_readback_rule():
    from agent_runtime import phone as ph
    assert "微信语音转文字" in ph.PROMPT and "黄艳说：" in ph.PROMPT and "转文字失败" in ph.PROMPT


async def test_loop_rejects_done_without_transcript_once():
    from agent_runtime import AgentLoop
    from agent_runtime.loop import LoopConfig
    from aiw_protocols import Task, TaskStatus
    from llm_router import LLMRouter, ScriptedProvider
    from tool_router import ToolExecutor
    comp = pt.computer("iphone:ts")

    async def tap(a):
        return {"ok": True, "changed": True, "foreground": wc.WECHAT}
    extra = {"device_ui_tap": ({"name": "device_ui_tap", "parameters": {}}, tap)}
    llm = ScriptedProvider([("device_ui_tap", {"index": 3}), ("done", {"summary": "已将黄艳的语音转为文字"}),
                            ("done", {"summary": "黄艳说：你好在吗"})])
    task = Task(prompt="在微信里把黄艳的语音转成文字", machine_id="iphone:ts")
    lp = AgentLoop(task, "s1", comp, LLMRouter([llm]), ToolExecutor(comp), extra_tools=extra,
                   config=LoopConfig(max_steps=8, timeout_s=30, make_plan=False))
    t = await lp.run()
    assert t.status == TaskStatus.SUCCEEDED and t.result == "黄艳说：你好在吗"
    assert any("REJECTED" in str(r.note or "") and "黄艳说" in str(r.note or "") for r in llm.requests)
    # a non-voice phone task's done is not touched
    llm2 = ScriptedProvider([("device_ui_tap", {"index": 3}), ("done", {"summary": "已发送"})])
    lp2 = AgentLoop(Task(prompt="微信给黄艳发消息说明天见", machine_id="iphone:ts"), "s2", comp, LLMRouter([llm2]),
                    ToolExecutor(comp), extra_tools=extra, config=LoopConfig(max_steps=8, timeout_s=30, make_plan=False))
    t2 = await lp2.run()
    assert t2.status == TaskStatus.SUCCEEDED and t2.result == "已发送"
