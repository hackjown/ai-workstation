"""v4.0.19 微信陪聊模式: bubble parsing, diff, leave / come back, send via ui_type enter=true, stop, tool specs."""
from __future__ import annotations

import asyncio
import pathlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "api"))

from aiw_api import device_bridge as db, omni_call as oc, phone_target as pt, wechat_chat as wc  # noqa: E402


def chat_tree(contact: str, bubbles: list[str], *, title: str | None = None, fg: str = wc.WECHAT, inp: bool = True) -> dict:
    """A WeChat chat page as the phone's ui_tree text renders it."""
    lines = ['[0] button "返回" (8,50,60,40) tap', f'[1] header "{title if title is not None else contact}" (150,52,90,30)',
             '[2] button "更多" (340,50,40,40) tap']
    y = 110
    for b in bubbles:
        i = len(lines)
        if wc.TIME_RE.match(b):
            lines.append(f'[{i}] button "{b}" (160,{y},70,20) tap')
        else:
            lines.append(f'[{i}] element "{b}" (60,{y},270,44) tap')
        y += 50
    if inp:
        i = len(lines)
        lines.append(f'[{i}] textField (50,780,250,36) tap')
        lines.append(f'[{i + 1}] button "表情" (305,780,36,36) tap')
    return {"text": "\n".join(lines), "bundle_id": fg, "screen": [390, 844], "count": len(lines)}


def home_tree() -> dict:
    return {"text": "\n".join(['[0] header "微信" (170,52,50,30)', '[1] button "搜索" (20,100,350,36) tap',
                               '[2] element "张三,昨天 18:00" (0,150,390,70) tap', '[3] button "微信" (20,790,60,50) tap']),
            "bundle_id": wc.WECHAT, "screen": [390, 844]}


class FakeHub:
    """Serves trees from a script; records every call."""

    def __init__(self, tree: dict | None = None):
        self.tree = tree or chat_tree("张三", [])
        self.calls: list[tuple[str, dict]] = []
        self.online = {"dev-1": {}}
        self.fail = False
        self.on_tool = {}

    async def call(self, tool, args, device_id="", ttl=None, fast=False):
        self.calls.append((tool, dict(args)))
        if tool in self.on_tool:
            r = self.on_tool[tool](args)
            if r is not None:
                return r
        if tool == "ui_tree":
            if self.fail:
                return {"ok": False, "error": "read failed"}
            return {"ok": True, "result": dict(self.tree), "device": "dev-1"}
        if tool == "ui_open_app":
            return {"ok": True, "result": {"opened": True, "foreground": args["bundle_id"]}}
        if tool == "ui_type":
            return {"ok": True, "result": {"changed": True, "sent": True, "send_method": "send_button(ax)"}}
        return {"ok": True, "result": {"changed": True}}


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------------------------------ parsing
def test_bubble_parse_mine_theirs_time_voice_image():
    t = chat_tree("张三", ["昨天 14:32", "张三,在吗", "我,你好", "14:35", "张三,语音 5秒", "张三,图片", "张三,好的，明天见"])
    p = wc.read_page(t, "张三")
    assert p.title == "张三" and p.foreground == wc.WECHAT and p.input_index is not None
    got = [(m.sender, m.text, m.kind, m.mine) for m in p.msgs]
    assert got == [("张三", "在吗", "text", False), ("我", "你好", "text", True), ("张三", "语音 5秒", "voice", False),
                   ("张三", "图片", "image", False), ("张三", "好的，明天见", "text", False)]
    assert p.msgs[2].secs == 5
    assert wc.describe(p.msgs[2]) == "张三发来一条 5 秒语音"
    assert wc.describe(p.msgs[3]) == "张三发来一张图片"
    assert wc.describe(p.msgs[0]) == "张三说：在吗"
    assert wc.on_chat(p, "张三")
    # timestamps are not messages; 「返回」-like controls never become bubbles
    assert all(not wc.TIME_RE.match(m.text) for m in p.msgs)


def test_time_regex_and_controls_not_bubbles():
    for s in ("14:32", "昨天 14:32", "星期一 9:05", "2026年12月3日 下午 3:20", "下午 3:20"):
        assert wc.TIME_RE.match(s), s
    assert not wc.TIME_RE.match("张三,14:32")
    t = {"text": '[0] header "张三" (150,52,90,30)\n[1] element "返回,微信" (10,200,60,40) tap\n[2] textField (50,780,250,36) tap',
         "bundle_id": wc.WECHAT, "screen": [390, 844]}
    assert wc.read_page(t, "张三").msgs == []


def test_group_title_and_other_senders():
    t = chat_tree("家人群", ["李四,开饭了", "我,来了"], title="家人群(5)")
    p = wc.read_page(t, "家人群")
    assert p.group and p.title == "家人群"
    assert [(m.sender, m.mine) for m in p.msgs] == [("李四", False), ("我", True)]


def test_not_on_chat_when_other_app_or_other_contact():
    assert not wc.on_chat(wc.read_page(chat_tree("张三", ["张三,hi"], fg="com.hackjown.aiw"), "张三"), "张三")
    assert not wc.on_chat(wc.read_page(chat_tree("李四", ["李四,hi"]), "张三"), "张三")
    assert not wc.on_chat(wc.read_page(home_tree(), "张三"), "张三")


# ------------------------------------------------------------------------------------------ diff
def test_diff_incremental_and_repeats():
    a, b, me = ("张三", "在吗"), ("张三", "好"), ("我", "嗯")
    assert wc.diff_new([a, me], [a, me]) == []
    assert wc.diff_new([a, me], [a, me, b]) == [b]
    assert wc.diff_new([a, b], [a, b, b]) == [b]          # the same text twice is a new message
    assert wc.diff_new([a, me, b], [me, b]) == []           # scrolled: older ones gone off screen
    assert wc.diff_new([a, b], [b, a]) == [a]               # 在吗 again after 好: a new one
    x, w = ("张三", "x"), ("张三", "更早")
    assert wc.diff_new([x, a, b], [w, x, a]) == []          # scrolled up a little: nothing new
    assert wc.diff_new([a], [w, x]) is None                 # nothing seen on screen: not guessed as new
    assert wc.diff_new([], [a]) == [a]


def test_scrolled_far_up_never_reads_history_then_rebases():
    async def go():
        hub = FakeHub(chat_tree("张三", ["张三,最新"]))
        said = []
        w = _session(hub, said)
        await w.start("张三")
        hub.tree = chat_tree("张三", ["张三,很早以前", "我,很早的回复"])
        for _ in range(wc.NO_OVERLAP_REBASE):
            assert await w.poll_once() == []
        assert said == [] and w.baseline[-1] == ("我", "很早的回复")
        hub.tree = chat_tree("张三", ["张三,很早以前", "我,很早的回复", "张三,新来的"])
        assert [m.text for m in await w.poll_once()] == ["新来的"]
        await w.stop("user", quiet=True)
    run(go())


# ------------------------------------------------------------------------------------------ session
def _session(hub, said, status=None):
    async def say(t):
        said.append(t)

    async def st(ev):
        (status if status is not None else []).append(ev)
    return wc.WeChatChat(hub, "dev-1", say, st)


def test_start_baseline_then_only_new_theirs_announced(monkeypatch):
    monkeypatch.setenv("AIW_WECHAT_CHAT_POLL_S", "0.2")

    async def go():
        hub = FakeHub(chat_tree("张三", ["张三,以前的消息", "我,以前的回复"]))
        said, status = [], []
        w = _session(hub, said, status)
        out = await w.start("张三")
        assert "陪聊开始" in out and w.state == "active" and w.running
        assert ("ui_open_app", {"bundle_id": wc.WECHAT}) in hub.calls
        assert not any(t in ("ui_tap", "ui_key") for t, _ in hub.calls)   # already on 张三's chat page
        assert status[-1] == {"type": "wechat_chat", "state": "active", "contact": "张三", "paused": ""}
        # history never read out
        assert await w.poll_once() == [] and said == []
        hub.tree = chat_tree("张三", ["张三,以前的消息", "我,以前的回复", "张三,在吗", "张三,语音 3秒"])
        new = await w.poll_once()
        assert [m.text for m in new] == ["在吗", "语音 3秒"]
        assert len(said) == 1 and "张三说：在吗" in said[0] and "张三发来一条 3 秒语音" in said[0] and "怎么回" in said[0]
        assert "voice_to_text" in said[0]
        # same screen again: no repeat
        assert await w.poll_once() == [] and len(said) == 1
        # my own message: never announced
        hub.tree = chat_tree("张三", ["张三,在吗", "张三,语音 3秒", "我,马上到"])
        assert await w.poll_once() == [] and len(said) == 1
        await w.stop("user")
        assert w.state == "stopped" and not w.running
    run(go())


def home_list(names: list[str]) -> dict:
    """WeChat's 微信 tab, first screen: title, search bar, conversation cells, tab bar."""
    lines = ['[0] header "微信" (170,52,50,30)', '[1] button "搜索" (20,100,350,36) tap']
    y = 150
    for n in names:
        lines.append(f'[{len(lines)}] element "{n},昨天 18:00,好的" (0,{y},390,70) tap')
        y += 72
    lines.append(f'[{len(lines)}] button "微信" (20,790,60,50) tap')
    return {"text": "\n".join(lines), "bundle_id": wc.WECHAT, "screen": [390, 844]}


def _tap_opens(hub, home: dict, after_search=None):
    """ui_tap on a cell opens that conversation's chat page; on 搜索 the search page."""
    def tap(a):
        node = next(n for n in wc.parse_tree(hub.tree["text"]) if n.i == a["index"])
        if node.label == "搜索":
            hub.tree = {"text": '[0] searchField "搜索" (20,50,300,36) tap\n[1] button "取消" (330,50,50,36) tap',
                        "bundle_id": wc.WECHAT, "screen": [390, 844]}
        else:
            name = wc.conv_name(node.label)
            hub.tree = chat_tree(name, [f"{name},老消息"])
        return None

    def typ(a):
        if not a.get("enter") and after_search is not None:
            hub.tree = after_search
        return None
    hub.on_tool = {"ui_tap": tap, "ui_type": typ}


def test_name_score_homophones_and_order():
    assert wc.name_score("黄艳", "黄艳") == wc.SCORE_EXACT
    assert wc.name_score("黄燕", "黄艳") == wc.SCORE_PINYIN
    assert wc.name_score("张珊", "张三") == wc.SCORE_FUZZY          # zh/z
    assert wc.name_score("刘洋", "牛洋") == wc.SCORE_FUZZY          # n/l
    assert wc.name_score("黄燕", "黄艳(3)") == wc.SCORE_PINYIN      # a group's count
    assert wc.name_score("黄燕", "王艳") < wc.MATCH_AUTO             # one syllable off: never entered without asking
    assert wc.name_score("黄燕", "李四") < wc.MATCH_MIN
    assert wc.best_names("黄燕", ["李四", "黄艳", "王艳"]) == (wc.SCORE_PINYIN, ["黄艳"])
    assert wc.best_names("黄艳", ["黄燕", "黄艳"]) == (wc.SCORE_EXACT, ["黄艳"])   # exact beats pinyin


def test_chat_list_first_screen_skips_non_conversations():
    t = home_list(["订阅号消息", "黄艳", "服务通知", "张三"])
    convs = wc.chat_list(wc.nodes_from_result(t), 844)
    assert [c.name for c in convs] == ["黄艳", "张三"]
    assert wc.conv_name("置顶,黄艳,昨天 18:00,好的") == "黄艳"


def test_start_homophone_found_on_first_screen_without_search():
    async def go():
        hub = FakeHub(home_list(["李四", "黄艳", "王五"]))
        _tap_opens(hub, hub.tree)
        w = _session(hub, [])
        out = await w.start("黄燕")
        assert "已进入和黄艳的聊天" in out and "黄燕" in out, out
        assert w.contact == "黄艳" and w.state == "active"
        taps = [a for t, a in hub.calls if t == "ui_tap"]
        assert taps == [{"index": 3}]                       # the 黄艳 cell, straight away
        assert not any(t == "ui_type" for t, _ in hub.calls)  # no search
        await w.stop("user", quiet=True)
    run(go())


def test_start_searches_only_when_not_on_first_screen():
    async def go():
        hub = FakeHub(home_list(["李四", "王五"]))
        res = {"text": '[0] searchField "搜索" value="黄燕" (20,50,300,36) tap\n[1] header "联系人" (20,100,100,20)\n'
                       '[2] element "黄艳" (20,130,350,60) tap\n[3] element "搜索网络结果" (20,200,350,60) tap',
               "bundle_id": wc.WECHAT, "screen": [390, 844]}
        _tap_opens(hub, hub.tree, after_search=res)
        w = _session(hub, [])
        out = await w.start("黄燕")
        assert "已进入和黄艳的聊天" in out, out
        taps = [a for t, a in hub.calls if t == "ui_tap"]
        assert taps == [{"index": 1}, {"index": 2}]   # 搜索, then the 黄艳 result (matched by pinyin)
        assert ("ui_type", {"text": "黄燕", "index": 0, "enter": False}) in hub.calls
        assert w.baseline == [("黄艳", "老消息")]
        await w.stop("user", quiet=True)
    run(go())


def test_pinned_is_first_conversation():
    async def go():
        hub = FakeHub(home_list(["订阅号消息", "老妈", "张三"]))
        _tap_opens(hub, hub.tree)
        w = _session(hub, [])
        out = await w.start("置顶")
        assert "已进入和老妈的聊天" in out and w.contact == "老妈", out
        assert [a for t, a in hub.calls if t == "ui_tap"] == [{"index": 3}]
        await w.stop("user", quiet=True)
    run(go())


def test_several_candidates_are_asked_not_guessed():
    async def go():
        hub = FakeHub(home_list(["黄艳", "黄岩", "张三"]))
        _tap_opens(hub, hub.tree)
        w = _session(hub, [])
        out = await w.start("黄燕")
        assert "哪一个" in out and "黄艳" in out and "黄岩" in out, out
        assert w.state == "stopped" and not w.running and not any(t == "ui_tap" for t, _ in hub.calls)
        # the user picks one: exact wins
        out = await w.start("黄岩")
        assert "已进入和黄岩的聊天" in out, out
        await w.stop("user", quiet=True)
    run(go())


def test_one_syllable_off_is_confirmed_first():
    async def go():
        hub = FakeHub(home_list(["王艳", "张三"]))
        _tap_opens(hub, hub.tree)
        w = _session(hub, [])
        out = await w.start("黄燕")
        assert "是不是王艳" in out and not any(t == "ui_tap" for t, _ in hub.calls)
    run(go())


def test_start_from_another_chat_goes_back_to_list_first():
    async def go():
        hub = FakeHub(chat_tree("李四", ["李四,hi"]))
        home = home_list(["李四", "黄艳"])

        def key(a):
            hub.tree = home
            return None
        _tap_opens(hub, home)
        hub.on_tool["ui_key"] = key
        w = _session(hub, [])
        out = await w.start("黄燕")
        assert "已进入和黄艳的聊天" in out, out
        assert ("ui_key", {"key": "back"}) in hub.calls
    run(go())


def test_no_contact_asks_who():
    async def go():
        hub = FakeHub(home_list(["黄艳"]))
        w = _session(hub, [])
        out = await w.start("")
        assert "跟谁聊" in out and hub.calls == []
    run(go())


def test_start_without_search_button_asks_user():
    async def go():
        hub = FakeHub({"text": '[0] header "朋友圈" (150,52,90,30)', "bundle_id": wc.WECHAT, "screen": [390, 844]})
        w = _session(hub, [])
        out = await w.start("张三")
        assert "手动打开" in out and w.state == "stopped" and not w.running
    run(go())


def test_leave_chat_pauses_once_and_resumes():
    async def go():
        hub = FakeHub(chat_tree("张三", ["张三,hi"]))
        said, status = [], []
        w = _session(hub, said, status)
        await w.start("张三")
        hub.tree = chat_tree("张三", ["张三,hi"], fg="com.apple.springboard")
        await w.poll_once()
        await w.poll_once()
        assert w.state == "paused" and len(said) == 1 and "离开" in said[0] and "暂停" in said[0]
        assert status[-1]["state"] == "paused"
        # messages that came while away are read when the user is back
        hub.tree = chat_tree("张三", ["张三,hi", "张三,人呢"])
        new = await w.poll_once()
        assert w.state == "active" and [m.text for m in new] == ["人呢"] and "张三说：人呢" in said[-1]
        await w.stop("user", quiet=True)
    run(go())


def test_read_failures_pause_and_tell():
    async def go():
        hub = FakeHub(chat_tree("张三", []))
        said = []
        w = _session(hub, said)
        await w.start("张三")
        hub.fail = True
        for _ in range(wc.FAIL_PAUSE + 2):
            await w.poll_once()
        assert w.state == "paused" and w.pause_why == "read_fail" and len(said) == 1 and "读不到" in said[0]
        hub.fail = False
        await w.poll_once()
        assert w.state == "active"
        await w.stop("user", quiet=True)
    run(go())


def test_send_uses_ui_type_enter_and_own_bubble_not_announced():
    async def go():
        hub = FakeHub(chat_tree("张三", ["张三,在吗"]))
        said = []
        w = _session(hub, said)
        await w.start("张三")

        def typ(a):
            hub.tree = chat_tree("张三", ["张三,在吗", "我,在的"])
            return None
        hub.on_tool = {"ui_type": typ}
        out = await w.send("在的")
        assert out.startswith("已发送")
        t = [a for n, a in hub.calls if n == "ui_type"]
        assert t[-1]["enter"] is True and t[-1]["text"] == "在的" and isinstance(t[-1]["index"], int)
        assert await w.poll_once() == [] and said == []
        await w.stop("user", quiet=True)
    run(go())


def test_send_reports_not_sent():
    async def go():
        hub = FakeHub(chat_tree("张三", []))
        w = _session(hub, [])
        await w.start("张三")
        hub.on_tool = {"ui_type": lambda a: {"ok": True, "result": {"sent": False}}}
        assert "没发出去" in await w.send("好")
        await w.stop("user", quiet=True)
    run(go())


def test_poll_skips_while_send_holds_lock(monkeypatch):
    monkeypatch.setenv("AIW_WECHAT_CHAT_POLL_S", "0.2")

    async def go():
        hub = FakeHub(chat_tree("张三", []))
        w = _session(hub, [])
        await w.start("张三")
        n0 = sum(1 for t, _ in hub.calls if t == "ui_tree")
        async with w.lock:
            await asyncio.sleep(0.7)
            assert sum(1 for t, _ in hub.calls if t == "ui_tree") == n0
        await asyncio.sleep(0.5)
        assert sum(1 for t, _ in hub.calls if t == "ui_tree") > n0
        await w.stop("user", quiet=True)
    run(go())


def test_stop_ends_loop_and_idle_timeout(monkeypatch):
    monkeypatch.setenv("AIW_WECHAT_CHAT_POLL_S", "0.2")

    async def go():
        hub = FakeHub(chat_tree("张三", []))
        said = []
        w = _session(hub, said)
        await w.start("张三")
        t = w.task
        await w.stop("user")
        assert t.done() and w.task is None
        n = len(hub.calls)
        await asyncio.sleep(0.5)
        assert len(hub.calls) == n   # nothing polls after stop
        monkeypatch.setenv("AIW_WECHAT_CHAT_IDLE_S", "5")
        await w.start("张三")
        w.last_new -= 10
        await asyncio.sleep(0.6)
        assert w.state == "stopped" and w.task.done() and "自动结束" in said[-1]
    run(go())


def test_offline_phone_is_a_failed_read_without_calling():
    async def go():
        hub = FakeHub(chat_tree("张三", []))
        w = _session(hub, [])
        await w.start("张三")
        hub.online = {}
        n = len(hub.calls)
        await w.poll_once()
        assert len(hub.calls) == n and w.fails == 1
        await w.stop("user", quiet=True)
    run(go())


# ------------------------------------------------------------------------------------------ the call
class Store:
    def __init__(self, models=None):
        self.models = models or {}

    def kv_get(self, k, d=None):
        return self.models if k == "models" else d


def _bridge(monkeypatch, hub, models=None):
    chat = SimpleNamespace(store=Store(models), secrets=None, sessions=None)
    monkeypatch.setattr(pt, "pick_phone", lambda store, hub=None: "iphone:dev-1")
    monkeypatch.setattr(db, "existing_hub", lambda store: hub)
    return oc.ToolBridge(chat)


def test_tool_spec_in_every_backend_and_instructions(monkeypatch):
    async def go():
        b = _bridge(monkeypatch, FakeHub())
        note = await b.prepare()
        assert "微信陪聊模式" in note and "怎么回" in note and "跟谁聊" in note and "置顶" in note
        spec = next(x for x in b.specs() if x["function"]["name"] == "wechat_chat")["function"]
        assert "陪聊模式" in spec["description"] and "跟谁聊" in spec["description"]
        names = [s["function"]["name"] for s in b.specs()]
        assert "wechat_chat" in names
        gem = oc.gemini_tools(b.specs())
        decl = [d["name"] for t in gem for d in t.get("functionDeclarations", t.get("function_declarations", []))]
        assert "wechat_chat" in decl
        b2 = _bridge(monkeypatch, FakeHub(), {"wechat_chat": "off"})
        await b2.prepare()
        assert "wechat_chat" not in [s["function"]["name"] for s in b2.specs()]
    run(go())


def test_tool_start_send_confirm_and_stop(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("张三", ["张三,在吗"]))
        b = _bridge(monkeypatch, hub)
        await b.prepare()
        said, evs = [], []

        async def say(t):
            said.append(t)

        async def st(ev):
            evs.append(ev)
        b.announce, b.on_status = say, st
        out = await b.run("wechat_chat", {"action": "start", "contact": "张三"})
        assert "陪聊开始" in out and b.wechat is not None and b.wechat.running
        assert evs[-1]["state"] == "active" and evs[-1]["contact"] == "张三"
        # not confirmed and auto-approve is off: restate first, nothing typed
        out = await b.run("wechat_chat", {"action": "send", "text": "在的"})
        assert "发吗" in out and not any(t == "ui_type" for t, _ in hub.calls)
        out = await b.run("wechat_chat", {"action": "send", "text": "在的", "confirmed": True})
        assert out.startswith("已发送")
        assert [a for t, a in hub.calls if t == "ui_type"][-1]["enter"] is True
        await b.close()
        assert b.wechat is None
    run(go())


def test_tool_send_direct_when_all_approved(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("张三", []))
        b = _bridge(monkeypatch, hub, {"iphone_auto_approve": "all"})
        await b.prepare()
        b.announce = None
        await b.run("wechat_chat", {"action": "start", "contact": "张三"})
        out = await b.run("wechat_chat", {"action": "send", "text": "好"})
        assert out.startswith("已发送")
        assert "已退出" in await b.run("wechat_chat", {"action": "stop"})
        assert not b.wechat.running
        await b.close()
    run(go())


def test_call_finish_stops_poller_and_parked_notices_held(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("张三", []))
        sent = []

        async def send(ev):
            sent.append(ev)
        call = oc.OmniCall({}, send, chat=None, video=False)
        b = _bridge(monkeypatch, hub)
        b.announce, b.on_status = call.bridge.announce, call.bridge.on_status
        call.bridge = b
        await b.prepare()
        await b.run("wechat_chat", {"action": "start", "contact": "张三"})
        assert any(e.get("type") == "wechat_chat" and e.get("state") == "active" for e in sent)
        task = b.wechat.task
        # parked: a new message waits for the resume
        call.parked = True
        hub.tree = chat_tree("张三", ["张三,还在吗"])
        await b.wechat.poll_once()
        assert call.held_notices and "张三说：还在吗" in call.held_notices[0]
        assert not any(e.get("type") == "transcript" for e in sent)
        await call.resumed()
        assert not call.held_notices and any(e.get("type") == "transcript" and "还在吗" in e.get("text", "") for e in sent)
        await call.finish("hangup")
        assert task.done() and b.wechat is None
    run(go())
