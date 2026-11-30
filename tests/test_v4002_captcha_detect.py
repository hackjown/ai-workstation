"""v4.0.02: precise captcha / slider detection (AIW_CAPTCHA_STRICT, default on).

The false alarm: a 中国电信金豆签到 script ran in a terminal; the desktop showed a BrowserOS new tab and the terminal,
and the user got 「页面/接口返回了「滑块」：在电脑桌面的浏览器里拖动滑…」. The bare word 「滑块」 in the vision
model's description of the screen (it quotes the terminal) matched escalate.BLOCKED on two look steps."""
from types import SimpleNamespace

import pytest

from agent_runtime import captcha as C
from agent_runtime import escalate as E
from agent_runtime import loop as L

SCRIPT_LOG = """[2026-11-30 08:21:04] INFO 开始签到 手机号 189****1234
[2026-11-30 08:21:05] INFO 获取滑块参数成功，slider ok
[2026-11-30 08:21:05] INFO 无需滑块验证，直接签到
{"code":0,"msg":"签到成功","data":{"slider":false,"captcha":false,"need_captcha":false,"jindou":10}}
签到成功：获得金豆 10 个"""

SOURCE = """def sign(session):
    # 电信接口偶尔要求滑块验证，这里先判断
    r = session.post(URL, json={"captcha": None})
    if r.json().get("need_slider"):
        print("需要滑块验证，稍后重试")
    return r"""

NEW_TAB = ('BrowserOS  Good morning, tuo  Ask anything or search the web  Couldn\'t load your recent tasks  Retry\n'
           'button "要恢复页面吗？" button "恢复" button "关闭"')

DESC_TERMINAL = ("1. In front: a terminal window (gnome-terminal) running python3 sign.py; behind it a BrowserOS new tab "
                 "page 'Good morning' and a Chromium bubble '要恢复页面吗？'.\n"
                 "2. Visible text: \"获取滑块参数成功\", \"无需滑块\", \"签到成功：获得金豆 10 个\".\n"
                 "3. Buttons: 恢复 -> (900, 120)")


@pytest.fixture(autouse=True)
def _strict(monkeypatch):
    monkeypatch.delenv("AIW_CAPTCHA_STRICT", raising=False)


# ---------------------------------------------------------------- negatives
def test_script_log_with_slider_words_is_not_a_wall():
    assert C.shell_wall(SCRIPT_LOG, ok=True, command="cd ~/workspace/ct-jindou-sign && python3 sign.py") == ("", "")
    assert C.page_wall(SCRIPT_LOG) == ("", "", "")
    s = E.Stall()
    assert s.feed("shell", {"command": "python3 sign.py"}, SCRIPT_LOG, ok=True) is None and not s.blocked


def test_json_keys_and_negations_are_not_walls():
    for t in ['{"slider": true, "x": 1}', '"captcha": false', '"captcha":null', 'need_captcha=0', "无需滑块",
              "不需要滑块验证", "no captcha", "captcha not required", "滑块验证通过", "captcha solved",
              "GET https://api.example.com/login?captcha_id=abc&slider=1", "检测到 captcha:false，继续"]:
        assert C.shell_wall(t, ok=False) == ("", ""), t
        assert C.page_wall("x " * 400 + t)[0] == "", t


def test_agent_command_text_and_reading_source_are_not_walls():
    # the agent's own command echoed in the output, and cat/grep/sed of the script's source
    assert C.shell_wall("+ echo 需要滑块验证\n需要滑块验证", ok=False, command="echo 需要滑块验证") == ("", "")
    assert C.shell_wall(SOURCE, ok=True, command="cat ~/workspace/ct-jindou-sign/sign.py") == ("", "")
    assert C.shell_wall("sign.py:5:        print(\"需要滑块验证，稍后重试\")", ok=True,
                        command="grep -rn 滑块 ~/workspace/ct-jindou-sign") == ("", "")
    assert C.shell_wall(SOURCE, ok=False, command="sed -n 1,40p sign.py") == ("", "")
    s = E.Stall()
    assert s.feed("files_read", {"path": "sign.py"}, SOURCE) is None
    assert s.feed("shell", {"command": "cat sign.py"}, SOURCE, ok=True) is None and not s.blocked


def test_browseros_new_tab_and_terminal_vision_text_are_not_walls():
    assert C.page_wall(NEW_TAB) == ("", "", "")
    assert C.vision_candidate(DESC_TERMINAL) == ""
    s = E.Stall()
    # the screenshot's sequence: screenshot / bos_tabs looks with the terminal's text in the vision description
    out = [s.feed("screenshot", {}, "", screen=DESC_TERMINAL), s.feed("bos_tabs", {"action": "list"}, NEW_TAB, screen=DESC_TERMINAL),
           s.feed("bos_snapshot", {}, NEW_TAB, screen=DESC_TERMINAL)]
    assert "blocked" not in out and not s.blocked


def test_legacy_rule_reproduces_the_false_alarm(monkeypatch):
    """The old path (now AIW_CAPTCHA_STRICT=0): bare 「滑块」 from the vision text on two page looks -> takeover."""
    monkeypatch.setenv("AIW_CAPTCHA_STRICT", "0")
    desc = "terminal shows: 获取滑块参数成功"
    s = E.Stall()
    out = [s.feed("screenshot", {}, "", screen=desc), s.feed("screenshot", {}, "", screen=desc)]
    assert out[-1] == "blocked" and s.blocked == "滑块"


def test_long_page_mentioning_captcha_in_passing_is_not_a_wall():
    page = ("登录 手机号 获取验证码 密码登录 " + "商品介绍 规格参数 售后保障 " * 40 + "\n常见问题：收不到验证码怎么办？")
    assert C.page_wall(page)[0] == ""
    assert C.page_wall("手机号\n输入验证码\n获取验证码\n登录")[0] == ""   # an SMS code field is not a captcha


# ---------------------------------------------------------------- positives
def test_real_verification_pages():
    assert C.page_wall("安全验证\n请拖动下方滑块完成拼图")[2] in ("label", "text")
    w, k, ev = C.page_wall("访问验证\n请按住滑块，拖动到最右边\n" + "页脚 " * 300)
    assert w and k == "slider" and ev == "label"
    assert C.page_wall("Just a moment...\nVerify you are human by completing the action below.")[0]
    assert C.page_wall('button "刷新验证码" image')[0] == "刷新验证码"


def test_widget_dom_markers():
    for dom, kind in [('<div class="geetest_slider geetest_ready">', "slider"),
                      ('iframe "TCaptcha" src=https://t.captcha.qq.com/cap_union_new_show', "slider"),
                      ('<div id="nc_1_wrapper" class="nc-container">', "slider"),
                      ('<iframe src="https://www.google.com/recaptcha/api2/anchor">', "captcha"),
                      ('<div class="cf-turnstile" data-sitekey="x">', "captcha"),
                      ('<div class="h-captcha">', "captcha"), ('<div class="yidun_slider">', "slider")]:
        w, k, ev = C.page_wall("商品详情 " * 200 + dom)
        assert w and ev == "widget" and k == kind, dom


def test_page_widget_needs_two_looks_then_blocks():
    s = E.Stall()
    dom = '<div class="geetest_panel"> 请完成下方拼图验证'
    assert s.feed("bos_snapshot", {}, dom) is None
    assert s.feed("bos_snapshot", {}, dom) == "blocked" and s.evidence == "widget"


def test_failing_command_requiring_slider_tells_the_agent_not_the_user():
    out = '{"code": 1003, "msg": "需要滑块验证"}'
    assert C.shell_wall(out, ok=True)[0] == "需要滑块验证"           # the API answered an error code
    assert C.shell_wall("签到失败：请完成安全验证", ok=False)[0]
    assert C.shell_wall("HTTP/1.1 403 Forbidden\ncaptcha required", ok=False)[0]
    assert C.shell_wall("提示：需要滑块验证时脚本会自动重试", ok=True) == ("", "")   # a passing info line
    s = E.Stall()
    assert s.feed("shell", {"command": "python3 sign.py"}, out, ok=False) == "gate_note"
    assert not s.blocked and "需要滑块验证" in s.api_note and "request_takeover" in s.api_note
    assert s.feed("shell", {"command": "python3 sign.py"}, out, ok=False) == "gate_note"
    assert s.feed("shell", {"command": "python3 sign.py"}, out, ok=False) == "gate_ask"   # keeps coming back


def test_vision_candidate_needs_a_widget_description():
    assert C.vision_candidate("Chrome shows a slider captcha popup over the login page: drag the piece") != ""
    assert C.vision_candidate("浏览器里弹出了滑块验证弹窗，提示拖动滑块完成拼图") != ""
    assert C.vision_candidate("A terminal prints 滑块验证弹窗 in a log line") == ""
    assert C.parse_verify('{"visible": false, "kind": "none", "where": "new tab"}') is False
    assert C.parse_verify('{"visible": true, "kind": "slider"}') is True
    assert C.parse_verify("hmm") is None


# ---------------------------------------------------------------- re-verify before takeover, debounce
class FakeLoop:
    def __init__(self, visible, replies):
        self.visible, self.replies = visible, list(replies)
        self.step, self.history, self.events, self.pushes, self.asked = 5, [], [], [], []
        self.cfg = SimpleNamespace(max_steps=0, timeout_s=0)
        self.finished = None

    async def emit(self, type_, **kw):
        self.events.append((type_, kw))

    async def _wall_visible(self, word, evidence=""):
        return self.visible, "vision: test"

    async def _request_takeover(self, a, intent):
        self.pushes.append(a)
        return self.replies.pop(0)

    async def _ask(self, q, opts, extra=None):
        self.asked.append(q)
        return E.OPT_STOP

    def _finish(self, status, result):
        self.finished = status

    def _mark_progress(self):
        pass

    def add_wait(self, s):
        pass


async def _ask_once(fake, stall, word="滑块", url="https://x.cn/login"):
    stall.blocked, stall.evidence = word, "text"
    return await L.AgentLoop._escalate_ask(fake, "blocked", "", {"url": url}, stall, word)


async def test_not_visible_on_screen_means_no_takeover_and_the_agent_is_told():
    fake, s = FakeLoop(False, []), E.Stall()
    note = await _ask_once(fake, s)
    assert fake.pushes == [] and fake.asked == [] and "NOT visible" in note
    assert s.suppress and not s.blocked
    # keyword-only page text no longer triggers for this task
    assert s.feed("bos_snapshot", {}, "安全验证 滑块") is None and s.feed("bos_snapshot", {}, "安全验证 滑块") is None


async def test_visible_wall_takes_over_once_then_debounces():
    fake, s = FakeLoop(True, ["the user did not take over in time; try once more yourself"]), E.Stall()
    await _ask_once(fake, s)
    assert len(fake.pushes) == 1 and fake.pushes[0]["action"] == "slider"
    note = await _ask_once(fake, s)               # same wall, same page: no second Bark / takeover
    assert len(fake.pushes) == 1 and "already" in note


async def test_user_returns_control_saying_nothing_was_there_suppresses_keyword_triggers():
    fake, s = FakeLoop(True, ["the user handled it on the desktop (said: '没有滑块啊，误报')."]), E.Stall()
    note = await _ask_once(fake, s)
    assert "false alarm" in note and s.suppress
    s2 = E.Stall()
    fake2 = FakeLoop(True, ["the user handled it on the desktop (said: '好了')."])
    note2 = await _ask_once(fake2, s2)
    assert "completed the verification" in note2 and not s2.suppress and not s2.pushed


async def test_wall_visible_without_vision_needs_dom_evidence():
    fake = SimpleNamespace(vision_llm=None, cfg=SimpleNamespace(vision_timeout_s=5))
    assert (await L.AgentLoop._wall_visible(fake, "滑块", "text"))[0] is False
    assert (await L.AgentLoop._wall_visible(fake, "geetest_", "widget"))[0] is True


async def test_wall_visible_asks_vision_on_a_fresh_screenshot(monkeypatch):
    shots = []

    async def execute(action, *a, **k):
        shots.append(action)
        return SimpleNamespace(success=True, screenshot="QUJD")

    async def read(loop, eyes, system, user, image_b64, *a, **k):
        assert "WIDGET" in user and image_b64 == "QUJD"
        return '{"visible": false, "kind": "none", "where": "BrowserOS new tab and a terminal"}'
    monkeypatch.setattr(L._vg, "read", read)
    monkeypatch.setattr(L._vg, "is_open", lambda loop: False)
    fake = SimpleNamespace(vision_llm=object(), computer=SimpleNamespace(execute=execute),
                           cfg=SimpleNamespace(vision_timeout_s=5))
    ok, why = await L.AgentLoop._wall_visible(fake, "geetest_", "widget")
    assert ok is False and shots == ["computer.screenshot"] and "new tab" in why


async def test_strict_off_keeps_old_takeover(monkeypatch):
    monkeypatch.setenv("AIW_CAPTCHA_STRICT", "0")
    fake, s = FakeLoop(False, ["the user handled it on the desktop (said: '好了')."]), E.Stall()
    await _ask_once(fake, s)
    assert len(fake.pushes) == 1
