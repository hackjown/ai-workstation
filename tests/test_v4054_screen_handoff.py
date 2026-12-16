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
