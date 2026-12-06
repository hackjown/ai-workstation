"""v4.0.20 微信陪聊: a voice bubble's 转文字 transcript lands on the same bubble's label (「黄艳,语音 5秒,你好在吗」).
Parse it, strip the prefix, never re-announce the converted bubble as new, tell the transcript once, voice_to_text
reads it off the same bubble."""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "services" / "api"))

from aiw_api import wechat_chat as wc  # noqa: E402
from test_v4019_wechat_chat import FakeHub, _session, chat_tree, run  # noqa: E402


def test_parse_voice_forms_and_separators():
    assert wc.parse_voice("语音 5秒") == (5, "")
    assert wc.parse_voice("语音 5秒,你好在吗") == (5, "你好在吗")
    assert wc.parse_voice("语音 5秒，你好在吗") == (5, "你好在吗")
    assert wc.parse_voice('语音 12" 好的，明天见') == (12, "好的，明天见")
    assert wc.parse_voice("你好在吗，语音 5秒") == (5, "你好在吗")
    assert wc.parse_voice("5秒语音,你好") == (5, "你好")
    assert wc.parse_voice("语音 5秒,转换中…") == (5, "")
    assert wc.parse_voice("在吗") is None
    assert wc.classify("语音 5秒,你好在吗") == ("voice_text", 5)
    assert wc.classify("语音 5秒") == ("voice", 5)


def test_converted_label_parse_prefix_stripped():
    p = wc.read_page(chat_tree("黄艳", ["黄艳,语音 5秒,你好在吗", "黄艳,语音 3秒"]), "黄艳")
    a, b = p.msgs
    assert (a.kind, a.secs, a.transcript) == ("voice_text", 5, "你好在吗")
    assert wc.describe(a) == "黄艳发来一条 5 秒语音：你好在吗"
    assert "语音 5秒" not in wc.describe(a).split("：", 1)[1]
    assert b.kind == "voice" and b.key == ("黄艳", "[语音]3秒")
    assert a.key == wc.read_page(chat_tree("黄艳", ["黄艳,语音 5秒"]), "黄艳").msgs[0].key   # stable across conversion


def test_manual_conversion_not_reannounced_transcript_once():
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒"])
        assert [m.kind for m in await w.poll_once()] == ["voice"]
        assert len(said) == 1 and "黄艳发来一条 5 秒语音" in said[0]
        base = list(w.baseline)
        # the user taps 转文字 on the phone: same bubble, label changes
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒,你好在吗"])
        got = await w.poll_once()
        assert [m.transcript for m in got] == ["你好在吗"]
        assert len(said) == 2 and "黄艳说：你好在吗" in said[1] and "新消息" not in said[1]
        assert w.baseline == base
        # again: nothing
        assert await w.poll_once() == [] and len(said) == 2
        # a new text after it is still found by the diff
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒,你好在吗", "黄艳,人呢"])
        assert [m.text for m in await w.poll_once()] == ["人呢"] and len(said) == 3 and "转出来" not in said[2]
        await w.stop("user", quiet=True)
    run(go())


def test_converted_at_start_is_history():
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,语音 5秒,你好在吗"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        assert await w.poll_once() == [] and said == []
        await w.stop("user", quiet=True)
    run(go())


def test_voice_to_text_reads_same_bubble_and_marks_told(monkeypatch):
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒"])
        await w.poll_once()
        reads = {"n": 0}
        menu = {"text": '[0] button "复制" (60,150,60,40) tap\n[1] button "转文字" (130,150,60,40) tap',
                "bundle_id": wc.WECHAT, "screen": [390, 844]}

        def tap(a):
            if a.get("long_ms"):
                hub.tree = menu
            elif a["index"] == 1 and hub.tree is menu:
                hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒"])   # first read: still converting
                reads["n"] = 0
            return None

        def tree(a):
            reads["n"] += 1
            if hub.tree is not menu and reads["n"] >= 2 and "转文字" not in hub.tree["text"]:
                hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒，你好在吗"])
            return None
        hub.on_tool = {"ui_tap": tap, "ui_tree": tree}
        out = await w.voice_to_text()
        assert "原样念给用户：「黄艳说：你好在吗」" in out and "语音" not in out.split("「")[1]   # v4.0.23 readback format
        hub.on_tool = {}
        n = len(said)
        assert await w.poll_once() == [] and len(said) == n   # not told again by the poller
        await w.stop("user", quiet=True)
    run(go())


def test_voice_to_text_already_converted_on_phone():
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒"])
        await w.poll_once()
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 5秒,你好在吗"])   # converted before the poller saw it
        out = await w.voice_to_text()
        assert "你好在吗" in out and not any(t == "ui_tap" for t, _ in hub.calls)
        assert await w.poll_once() == [] and len(said) == 1
        await w.stop("user", quiet=True)
    run(go())


def test_play_voice_taps_bubble_directly():
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早"]))
        said = []
        w = _session(hub, said)
        await w.start("黄艳")
        hub.tree = chat_tree("黄艳", ["黄艳,早", "黄艳,语音 12秒"])
        await w.poll_once()
        assert "play_voice" in said[-1] and "voice_to_text" in said[-1]
        out = await w.play_voice()
        taps = [a for t, a in hub.calls if t == "ui_tap"]
        assert taps == [{"index": 4}], taps          # short tap on the voice bubble (no long_ms)
        assert "已点击播放黄艳的 12 秒语音" in out and "正在播放" in out
        await w.stop("user", quiet=True)
    run(go())


def test_play_voice_fallback_and_missing():
    async def go():
        hub = FakeHub(chat_tree("黄艳", ["黄艳,早", "黄艳,语音 7秒"]))
        w = _session(hub, [])
        await w.start("黄艳")
        w.last_voice = None                          # no new voice yet -> falls back to newest voice on screen
        out = await w.play_voice()
        assert "已点击播放黄艳的 7 秒语音" in out
        assert any(t == "ui_tap" and a == {"index": 4} for t, a in hub.calls)
        hub.tree = chat_tree("黄艳", ["黄艳,只有文字"])
        w.last_voice = None
        out2 = await w.play_voice()
        assert "屏幕上没有黄艳发来的语音" in out2
        await w.stop("user", quiet=True)
    run(go())


def test_omni_wechat_spec_includes_play_voice():
    from aiw_api import omni_call as OC
    enum = OC.WECHAT_CHAT_SPEC["function"]["parameters"]["properties"]["action"]["enum"]
    assert "play_voice" in enum and "voice_to_text" in enum
    assert "play_voice" in OC.WECHAT_CHAT_NOTE
