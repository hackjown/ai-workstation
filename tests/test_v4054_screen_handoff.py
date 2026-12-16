"""v4.0.54: while the call is operating the user's screen, the model must not hand the request to a background task
(create_aiw_task) unless the user asked for that; a query typed into a search / address bar needs no ask-first."""
from aiw_api import screen_control as SC


def _sc():
    async def nop(*_a, **_k):
        return True
    return SC.ScreenControl(None, None, nop, nop, cfg={"fps": 1.0, "mac_fps": 1.0, "minutes": 10.0})


def test_handoff_refused_while_controlling_mac():
    s = _sc()
    assert s.handoff_refusal() == ""
    s.active, s.device = True, "mac"
    s.note_user("帮我搜索今天的 AI 新闻")
    r = s.handoff_refusal()
    assert "Mac" in r and "screen_open" in r
    s.note_user("这个交给后台做吧")
    assert s.handoff_refusal() == ""


def test_search_box_enter_needs_no_confirm():
    tree = '[3] textField "地址和搜索栏" (100,50,600,30) tap\n[4] button "新标签页" (10,10,30,30) tap'
    assert SC.needs_confirm(None, "mac", "mac_type", {"text": "今天的 AI 新闻", "enter": True, "index": 3}, tree) == ""
    chat = '[5] textArea "输入消息" (100,500,600,60) tap'
    assert SC.needs_confirm(None, "mac", "mac_type", {"text": "你好", "enter": True, "index": 5}, chat) != ""


def test_note_mentions_own_mac_and_google_url():
    assert "不是 aiw 的云电脑" in SC.NOTE and "google.com/search" in SC.NOTE


# ---- 通话诊断: every tool call / device action is logged and finished calls survive a restart
import asyncio  # noqa: E402

from aiw_api import omni_call as OC  # noqa: E402


def test_bridge_logs_tool_calls_and_blocked_handoff():
    d = OC.CallDiag("t", keep=False)
    b = OC.ToolBridge(None)
    b.diag = d
    s = _sc()
    s.active, s.device = True, "mac"
    s.note_user("在浏览器里搜索今天的 AI 新闻")
    b.screen = s
    out = asyncio.run(b.run("create_aiw_task", {"goal": "搜集今天的 AI 新闻"}))
    assert out.startswith("没有交给后台")
    ev = [e for e in d.events if e[1].startswith("tool create_aiw_task")]
    assert ev and ev[-1][2] == "warn" and "已拦截" in ev[-1][1] and "AI 新闻" in ev[-1][1]


def test_tool_args_mask_pin():
    assert "***" in OC.tool_args_text("screen_type", {"text": "123456"})
    assert "你好" in OC.tool_args_text("screen_type", '{"text": "你好"}')


def test_calls_saved_and_loaded(tmp_path):
    p = str(tmp_path / "logs" / "omni-calls.jsonl")
    OC.load_calls(p)
    d = OC.CallDiag("x", keep=False)
    d.ev("screen: act mac mac_open {} → ok (5ms)")
    d.ended_at = d.t0 + 3
    OC.save_call(d)
    OC.load_calls(p)
    assert OC.SAVED_CALLS and OC.SAVED_CALLS[-1]["events"][-1][1].startswith("screen: act")
    for _ in range(OC.CALLS_KEEP + 5):
        OC.save_call(d)
    assert len(open(p, encoding="utf-8").readlines()) == OC.CALLS_KEEP
    OC.load_calls("")


def test_v4055_google_combobox_search_needs_no_confirm():
    tree = '[16] comboBox "搜索" (400,300,600,40) tap'
    assert SC.needs_confirm(None, "mac", "mac_type", {"text": "今天关于AI的新闻", "enter": True, "index": 16}, tree) == ""


def test_v4055_frame_follows_screen_points():
    calls = []
    sent = []

    class Hub:
        async def capture(self, tool, args, dev, ttl=6.0):
            calls.append(args["max_side"])
            side = args["max_side"]
            w = 1449 if side >= 1449 else side
            return {"ok": True, "result": {"jpeg_b64": "QUJD", "width": w, "height": int(w * 875 / 1449),
                                           "screen": [1449, 875]}}

    async def frame(b):
        sent.append(b)
        return True

    ctx = []

    async def context(t):
        ctx.append(t)
        return True
    s = SC.ScreenControl(None, Hub(), frame, context, cfg={"fps": 1.0, "mac_fps": 1.0, "max_video_s": 600})
    s.device, s.device_id, s.active = "mac", "m", True
    assert asyncio.run(s._frame()) is True
    assert not ctx                                # the first frame (1440 wide) is not at the point size yet
    assert asyncio.run(s._frame()) is True
    assert calls == [1440, 1449] and ctx and "1449×875" in ctx[0]
    assert SC.MAC_TREE_MAX_CHARS == 6000
