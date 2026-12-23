"""v4.0.19 微信陪聊模式 (WeChat companion chat in a voice call).

The user, in a voice call, says 「跟张三聊微信」: the call's wechat_chat tool opens WeChat on 「我的 iPhone」 through the
device bridge (fixed steps, no AgentLoop), enters 张三's chat page, takes the bubbles on screen as the baseline (history
is never read out) and starts a background poller. Every ~2 s it reads the control tree, parses the chat bubbles and
pushes the other side's new messages into the call (「张三说：……」 then 「怎么回？」). The user's spoken answer goes
back through wechat_chat(action="send") = device ui_type(text, index=<input field>, enter=true).

Bubble labels (WeChat iOS AX, unverified on a real phone beyond task-b24): 「我,你好」 = mine, 「张三,在吗」 = theirs;
a timestamp is its own button 「14:32」 / 「昨天 14:32」; a voice bubble's text has 语音 and the seconds; an image 图片.
v4.0.20: after 「转文字」 the transcript is attached to the SAME voice bubble (its label becomes e.g.
「黄艳,语音 5秒,你好在吗」; separators , ， and the order are taken loosely). parse_voice() splits it into seconds +
transcript; a voice bubble's diff key is (sender, 语音+seconds) so a conversion (voice_to_text or the user on the
phone) never makes it a new message - only its transcript is told, once.
v4.0.23 voice readback: a transcript is always handed to the call as 「黄艳说：<原文>」 with 「请一字不改地原样念给用户：「…」，再问一句
「怎么回？」」 (readback_text / readback_notice; > READ_MAX = 300 characters: the first 300 and how many are left); a
failure (no voice, no 转文字 menu, WeChat could not recognise it, nothing after AIW_WECHAT_V2T_WAIT_S = 8 s) is a sentence
the model says out loud, never a bare 「请看手机」. voice_to_text without a voice heard in this 陪聊 takes the newest voice
of theirs on screen. The call-side readback of a plain iPhone task (not 陪聊) is in omni_call (agent_runtime.phone_voice).

All phone calls of one chat (poll reads, the start steps, send) are serialised by one lock: the poller skips a round
while start / send / voice_to_text hold it, so tree reads never overlap and the phone's tree indexes stay valid.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("aiw.wechat_chat")

WECHAT = "com.tencent.xin"
MAX_BASELINE = 200
MAX_ANNOUNCE = 5
FAIL_PAUSE = 3          # consecutive failed reads -> paused + told once
NO_OVERLAP_REBASE = 3   # reads in a row with nothing seen before on screen -> that screen becomes the baseline


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def v2t_wait() -> float:
    """How long voice_to_text waits for WeChat's transcript after tapping 转文字 (a long voice takes a few seconds)."""
    return max(1.0, _env_f("AIW_WECHAT_V2T_WAIT_S", 8.0))


def poll_interval() -> float:
    return max(0.2, _env_f("AIW_WECHAT_CHAT_POLL_S", 2.0))


def idle_timeout() -> float:
    return max(5.0, _env_f("AIW_WECHAT_CHAT_IDLE_S", 1800.0))


def enabled(store) -> bool:
    """kv models.wechat_chat: on | off (empty = on)."""
    try:
        m = (store.kv_get("models", {}) or {}) if store is not None else {}
    except Exception:  # noqa: BLE001
        m = {}
    return str(m.get("wechat_chat") or "on").strip().lower() != "off"


# ------------------------------------------------------------------------------------------------ tree parsing
_LINE_RE = re.compile(r'^\[(\d+)\]\s*(\w+)(?:\s+"(.*?)")?(?:\s+value="(.*?)")?\s*(?:\((-?\d+),(-?\d+),(-?\d+),(-?\d+)\))?(\s+tap)?\s*$')


@dataclass
class Node:
    i: int
    role: str
    label: str
    value: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    tap: bool = False

    @property
    def has_frame(self) -> bool:
        return self.w > 0 or self.h > 0


def parse_tree(text: str) -> list[Node]:
    out: list[Node] = []
    for ln in str(text or "").splitlines():
        m = _LINE_RE.match(ln.strip())
        if not m:
            continue
        g = m.groups()
        try:
            fr = [int(v) for v in g[4:8]] if g[4] is not None else [0, 0, 0, 0]
        except ValueError:
            fr = [0, 0, 0, 0]
        out.append(Node(int(g[0]), g[1], (g[2] or "").strip(), (g[3] or "").strip(), *fr, tap=bool(g[8])))
    return out


def nodes_from_result(r: Any) -> list[Node]:
    """A ui_tree result: its "nodes" json when present (exact labels), else the text lines."""
    if not isinstance(r, dict):
        return []
    js = r.get("nodes")
    if isinstance(js, list) and js:
        out = []
        for d in js:
            if not isinstance(d, dict):
                continue
            f = d.get("frame") or [0, 0, 0, 0]
            try:
                fr = [int(v) for v in f][:4] + [0] * max(0, 4 - len(f))
            except (TypeError, ValueError):
                fr = [0, 0, 0, 0]
            try:
                idx = int(d.get("i"))
            except (TypeError, ValueError):
                continue
            out.append(Node(idx, str(d.get("role") or ""), str(d.get("label") or "").strip(),
                            str(d.get("value") or "").strip(), *fr, tap=bool(d.get("tap"))))
        if out:
            return out
    return parse_tree(r.get("text") or r.get("tree") or "")


TIME_RE = re.compile(r"^(?:(?:昨天|前天|今天|星期[一二三四五六日天]|周[一二三四五六日天]|"
                     r"\d{2,4}[年/\-.]\d{1,2}[月/\-.]\d{1,2}日?|\d{1,2}月\d{1,2}日)\s*)?"
                     r"(?:上午|下午|凌晨|早上|中午|晚上|AM|PM)?\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM))?$", re.I)
_BUBBLE_RE = re.compile(r"^(?P<s>[^,，:：\n]{1,40}?)(?:[,，]|说[:：])\s*(?P<t>.+)$", re.S)
_VOICE_RE = re.compile(r"语音")
_SECS_RE = re.compile(r"(\d{1,3})\s*(?:秒|s\b|\"|″|”|'')")
_SECS_UNIT = r"(?:秒|s\b|\"|″|”|'')"
_VOICE_WORD = r"[\[【]?语音(?:消息)?[\]】]?"
_VOICE_HEAD_RE = re.compile(r"^\s*(?:" + _VOICE_WORD + r"\s*[:：]?\s*(?P<a>\d{1,3})\s*" + _SECS_UNIT +
                            r"|(?P<b>\d{1,3})\s*" + _SECS_UNIT + r"\s*" + _VOICE_WORD + r")" + r"(?P<rest>.*)$", re.S)
_VOICE_TAIL_RE = re.compile(r"^(?P<rest>.*?)(?:" + _VOICE_WORD + r"\s*[:：]?\s*(?P<a>\d{1,3})\s*" + _SECS_UNIT +
                            r"|(?P<b>\d{1,3})\s*" + _SECS_UNIT + r"\s*" + _VOICE_WORD + r")\s*$", re.S)
_SEP_STRIP = " \t\n,，、;；:：|"
_NOT_TRANSCRIPT = {"转文字", "转换为文字", "转换中", "正在转换", "正在转文字", "转文字中", "未读", "Convert to Text"}
# what WeChat leaves in the bubble when it could not recognise the voice: told as a failure, never as words said
_V2T_FAILED = {"无法识别", "未能识别", "未识别到文字", "未识别到内容", "识别失败", "转换失败", "转文字失败", "无法转换",
               "无法转换为文字", "Unable to recognize", "Conversion failed"}
_V2T_MENU = ("转文字", "转换为文字", "Convert to Text")
READ_MAX = 300   # a transcript longer than this is read in part: the first READ_MAX characters + how many are left
_RECALL_RE = re.compile(r"^(?P<s>.{1,40}?)撤回了一条消息")
_COUNT_RE = re.compile(r"\s*[（(]\d{1,4}[)）]\s*$")
NOT_TITLES = {"返回", "更多", "聊天信息", "微信", "通讯录", "发现", "我", "搜索", "取消", "关闭", "Back", "More"}


def norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).strip().lower()


def bare_title(s: str) -> str:
    return _COUNT_RE.sub("", str(s or "")).strip()


@dataclass
class Msg:
    sender: str
    text: str
    kind: str = "text"     # text | voice | voice_text (voice + transcript) | image | video | sticker | file | recall
    secs: int = 0
    index: int = -1        # the node's tree index in the read it came from
    mine: bool = False
    transcript: str = ""   # voice_text: the 转文字 result attached to the bubble (语音 prefix stripped)

    @property
    def is_voice(self) -> bool:
        return self.kind in ("voice", "voice_text")

    @property
    def key(self) -> tuple:
        """The diff key. A voice bubble is keyed by sender + seconds (its place in the sequence tells two apart), not
        its label, which changes when it is converted to text."""
        if self.is_voice:
            return (self.sender, f"[语音]{self.secs}秒")
        return (self.sender, self.text)

    @property
    def tkey(self) -> tuple:
        """A converted voice's transcript identity (told once)."""
        return (self.sender, self.secs, norm(self.transcript))


def parse_voice(text: str) -> Optional[tuple]:
    """A voice bubble's text -> (seconds, transcript or ''); None when it is not a voice bubble.
    「语音 5秒」, 「语音 5秒,你好在吗」, 「语音5"，你好」, 「你好在吗，语音 5秒」, 「5秒语音 你好」, 「[语音]」."""
    t = str(text or "").strip()
    if not _VOICE_RE.search(t):
        return None
    for rx, head in ((_VOICE_HEAD_RE, True), (_VOICE_TAIL_RE, False)):
        m = rx.match(t)
        if not m:
            continue
        rest = m.group("rest") or ""
        # head form: the token must end at a separator / space / the end ("语音 5秒钟" is not 5 s + "钟")
        if head and rest and rest[0] not in _SEP_STRIP and not re.match(r"\s", rest[0]):
            continue
        if not head and rest and rest[-1] not in _SEP_STRIP and not re.match(r"\s", rest[-1]):
            continue
        secs = int(m.group("a") or m.group("b") or 0)
        tr = rest.strip(_SEP_STRIP)
        if tr in _NOT_TRANSCRIPT or tr.rstrip(".。…") in _NOT_TRANSCRIPT:
            tr = ""
        return secs, tr
    if len(t) <= 12:   # 「语音」 / 「[语音]」 with no seconds (old rule)
        m = _SECS_RE.search(t)
        return (int(m.group(1)) if m else 0), ""
    return None


def classify(text: str) -> tuple[str, int]:
    t = text.strip()
    v = parse_voice(t)
    if v is not None:
        return ("voice_text" if v[1] else "voice"), v[0]
    bare = t.strip("[]【】 ")
    if bare in ("图片", "照片") or t.startswith("[图片]"):
        return "image", 0
    if bare.startswith("视频") and len(bare) <= 12:
        return "video", 0
    if bare in ("动画表情", "表情", "表情包") or t.startswith("[动画表情]"):
        return "sticker", 0
    if t.startswith("[文件]"):
        return "file", 0
    return "text", 0


@dataclass
class Page:
    foreground: str = ""
    title: str = ""          # the nav bar title (count stripped), "" when none
    raw_title: str = ""
    input_index: Optional[int] = None
    group: bool = False
    typing: bool = False     # 「对方正在输入…」 in the title
    msgs: list = None        # type: ignore[assignment]
    screen_h: int = 0

    def __post_init__(self):
        if self.msgs is None:
            self.msgs = []


def find_title(nodes: list[Node], screen_w: int = 0) -> tuple[str, Optional[Node]]:
    """The chat page's nav bar title: a header, or a short text/button near the top and centred."""
    sw = screen_w or max([n.x + n.w for n in nodes if n.has_frame] or [390])
    best: Optional[Node] = None
    for n in nodes:
        lab = n.label
        if not lab or lab in NOT_TITLES or n.role in ("textField", "searchField", "key"):
            continue
        if n.has_frame:
            cx = n.x + n.w / 2
            if not (15 <= n.y <= 140 and n.h <= 70 and sw * 0.2 <= cx <= sw * 0.8):
                continue
        elif n.role != "header":
            continue
        if TIME_RE.match(lab) or "," in lab or "，" in lab:
            continue
        if best is None or (n.role == "header" and best.role != "header"):
            best = n
    return (best.label if best else ""), best


def read_page(r: Any, contact: str = "") -> Page:
    """One ui_tree result -> foreground, title, the input field and the chat bubbles (top to bottom)."""
    r = r if isinstance(r, dict) else {}
    nodes = nodes_from_result(r)
    scr = r.get("screen") if isinstance(r.get("screen"), list) else []
    sw = int(scr[0]) if len(scr) >= 2 else 0
    sh = int(scr[1]) if len(scr) >= 2 else max([n.y + n.h for n in nodes if n.has_frame] or [844])
    p = Page(foreground=str(r.get("bundle_id") or r.get("foreground") or ""), screen_h=sh)
    raw, tnode = find_title(nodes, sw)
    p.raw_title = raw
    p.typing = "正在输入" in raw
    p.title = "" if p.typing else bare_title(raw)
    p.group = bool(raw and _COUNT_RE.search(raw))
    inputs = [n for n in nodes if n.role == "textField" and (not n.has_frame or n.y >= sh * 0.45)]
    if inputs:
        p.input_index = max(inputs, key=lambda n: n.y).i
    top = (tnode.y + tnode.h) if (tnode is not None and tnode.has_frame) else 0
    bottom = min([n.y for n in inputs if n.has_frame] or [sh or 10 ** 6])
    names = {norm(contact), norm(p.title)} - {""}
    for n in nodes:
        lab = n.label
        if not lab or n is tnode or n.role in ("textField", "searchField", "key", "tabBar"):
            continue
        if n.has_frame and (n.y + n.h <= top or n.y >= bottom):
            continue
        if TIME_RE.match(lab):
            continue   # a timestamp row
        rc = _RECALL_RE.match(lab)
        if rc:
            s = rc.group("s").strip().strip("「」\"")
            p.msgs.append(Msg(s if s not in ("你", "我") else "我", lab, "recall", index=n.i, mine=s in ("你", "我")))
            continue
        m = _BUBBLE_RE.match(lab)
        if not m:
            continue
        s, t = m.group("s").strip(), m.group("t").strip()
        if not t:
            continue
        mine = s == "我"
        if not mine and norm(s) not in names and not p.group:
            continue   # 「返回,微信」-like labels of ordinary controls
        kind, secs = classify(t)
        tr = (parse_voice(t) or (0, ""))[1] if kind == "voice_text" else ""
        p.msgs.append(Msg(s, t, kind, secs, n.i, mine, tr))
    return p


def on_chat(p: Page, contact: str) -> bool:
    """WeChat in front and this contact's chat page (input bar + title, or a bubble of theirs while 「正在输入」)."""
    if p.foreground and p.foreground != WECHAT:
        return False
    if p.input_index is None:
        return False
    c = norm(contact)
    if p.title and c and (norm(p.title) == c or c in norm(p.title) or norm(p.title) in c
                          or name_score(contact, p.title) >= SCORE_FUZZY):
        return True
    if p.typing or not p.title:
        return any(not m.mine and norm(m.sender) == c for m in p.msgs) or p.typing
    return False


# ------------------------------------------------------------------------------------------------ names
# The spoken name is what speech recognition heard: 「黄燕」 for 黄艳, 「张珊」 for 张三. Names are compared as written,
# then by pinyin (pypinyin, tones off), then by pinyin with the usual southern-accent / recogniser confusions folded
# (zh/z ch/c sh/s n/l, -ng/-n), then by pinyin similarity.
try:   # pypinyin is in requirements.txt; without it only the written forms and their similarity count
    from pypinyin import Style as _PyStyle, lazy_pinyin as _lazy_pinyin
except Exception:  # noqa: BLE001
    _lazy_pinyin = None
    _PyStyle = None

SCORE_EXACT, SCORE_BARE, SCORE_PINYIN, SCORE_FUZZY, SCORE_CONTAINS = 100, 95, 90, 80, 70
MATCH_MIN = 60          # below this a name is not the one the user said
MATCH_AUTO = 70         # from here one best name is entered without asking; 60-69 (one syllable off) is confirmed first
PINNED_WORDS = ("置顶", "置顶的", "置顶消息", "置顶的人", "置顶聊天", "第一条", "第一个", "第一条消息", "第一个聊天",
                "最上面", "最上面的", "最上面那个", "第一位")
CURRENT_WORDS = ("当前", "当前聊天", "这个", "这个人", "现在这个", "当前这个", "这个聊天")
NOT_CONVERSATIONS = ("订阅号消息", "服务通知", "折叠的群聊", "折叠的聊天", "微信运动", "腾讯新闻", "微信支付", "微信团队",
                     "公众号", "QQ邮箱提醒", "朋友推荐消息", "搜索", "微信", "通讯录", "发现", "我")


def pinyin(s: str) -> list:
    s = re.sub(r"\s+", "", str(s or "")).lower()
    if not s:
        return []
    if _lazy_pinyin is None:
        return list(s)
    return [x.lower() for x in _lazy_pinyin(s, style=_PyStyle.NORMAL, errors=lambda x: list(x))]


def _fold(syl: str) -> str:
    for a, b in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if syl.startswith(a):
            syl = b + syl[2:]
    if syl.startswith("n"):
        syl = "l" + syl[1:]
    if syl.endswith("ng") and len(syl) > 2:
        syl = syl[:-1]
    return syl


def name_score(heard: str, name: str) -> int:
    """How well a name on screen fits what the user said (0-100)."""
    a, b = norm(heard), norm(name)
    if not a or not b:
        return 0
    if a == b:
        return SCORE_EXACT
    if a == norm(bare_title(name)):
        return SCORE_BARE
    pa, pb = pinyin(a), pinyin(norm(bare_title(name)))
    if pa and pa == pb:
        return SCORE_PINYIN
    if pa and [_fold(x) for x in pa] == [_fold(x) for x in pb]:
        return SCORE_FUZZY
    if len(a) >= 2 and (a in b or b in a):
        return SCORE_CONTAINS
    import difflib
    r = difflib.SequenceMatcher(None, " ".join(_fold(x) for x in pa), " ".join(_fold(x) for x in pb)).ratio()
    if len(pa) == len(pb) and r >= 0.75:
        return int(40 + r * 25)   # 59-65: one syllable a little off
    return int(r * 50)


def best_names(heard: str, names: list) -> tuple:
    """(best score, the names with it) over the distinct names."""
    scored: dict = {}
    for n in names:
        if n and n not in scored:
            scored[n] = name_score(heard, n)
    if not scored:
        return 0, []
    top = max(scored.values())
    return top, [n for n, v in scored.items() if v == top]


@dataclass
class Conv:
    name: str
    index: int
    y: int = 0


def conv_name(label: str) -> str:
    """A chat list cell's label -> the conversation name (its first part; 「置顶」 / unread marks dropped)."""
    lab = str(label or "").strip()
    parts = [x.strip() for x in re.split(r"[,，]", lab) if x.strip()]
    parts = [x for x in parts if x not in ("置顶", "已置顶", "消息免打扰", "有新消息") and not re.match(r"^\d+条未读", x)]
    return bare_title(parts[0]) if parts else ""


def chat_list(nodes: list, screen_h: int = 0) -> list:
    """The conversations on WeChat's 微信 tab first screen, top to bottom. A cell is a tappable, wide row between the
    search bar and the tab bar; 订阅号消息 / 服务通知 / 折叠的群聊 and the like are not conversations."""
    if not nodes or any(n.role == "textField" for n in nodes):   # a chat page (input bar), not the list
        return []
    sh = screen_h or max([n.y + n.h for n in nodes if n.has_frame] or [844])
    sw = max([n.x + n.w for n in nodes if n.has_frame] or [390])
    search = [n for n in nodes if n.label.startswith("搜索") and n.has_frame and n.y < sh * 0.35]
    top = max([n.y + n.h for n in search] or [90])
    tabs = [n for n in nodes if n.has_frame and n.y >= sh * 0.85 and n.label.split(",")[0] in ("微信", "通讯录", "发现", "我")]
    bottom = min([n.y for n in tabs] or [sh * 0.9])
    out: list = []
    seen: set = set()
    for n in sorted(nodes, key=lambda n: (n.y, n.x)):
        if not n.label or n.role in ("textField", "searchField", "key", "tabBar", "header"):
            continue
        if n.has_frame:
            if n.y < top - 2 or n.y + n.h > bottom + 2:
                continue
            if not (n.w >= sw * 0.6 and 40 <= n.h <= 120):
                continue
        name = conv_name(n.label)
        if not name or name in NOT_CONVERSATIONS or TIME_RE.match(name) or name in seen:
            continue
        seen.add(name)
        out.append(Conv(name, n.i, n.y))
    return out


# ------------------------------------------------------------------------------------------------ diff
def diff_new(baseline: list, current: list) -> Optional[list]:
    """Items of `current` (keys in screen order) after the part already in `baseline` (seen order).
    1) the latest place where the longest tail of the baseline appears on screen is where the screen stops being old
       (the same text twice in a row is still two messages);
    2) the baseline's tail is off screen but older seen ones are visible (scrolled up a little, a recalled message):
       what follows the last seen one;
    3) nothing on screen was ever seen: None - the user scrolled far up, or more than a screen arrived at once.
       Never guessed as new, so old history is never read out (the caller re-bases after a few such reads)."""
    if not current:
        return []
    if not baseline:
        return list(current)
    best_len, best_end = 0, -1
    for end in range(len(current)):
        n = 0
        while n <= end and n < len(baseline) and current[end - n] == baseline[-1 - n]:
            n += 1
        if n > 0 and n >= best_len:
            best_len, best_end = n, end
    if best_end >= 0:
        return list(current[best_end + 1:])
    seen = set(baseline)
    last = max((i for i, k in enumerate(current) if k in seen), default=-1)
    if last < 0:
        return None
    return list(current[last + 1:])


def v2t_failed(transcript: str) -> bool:
    t = str(transcript or "").strip().strip("。.！!…")
    return t in _V2T_FAILED


def clip(text: str, limit: int = READ_MAX) -> str:
    """At most `limit` characters to read out; the rest is counted, not dropped silently."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) <= limit:
        return t
    return f"{t[:limit]}……（后面还有 {len(t) - limit} 字没念，全文在手机上）"


def readback_text(sender: str, transcript: str, limit: int = READ_MAX) -> str:
    """What the user hears for one converted voice: 「黄艳说：<原文>」."""
    who = str(sender or "").strip() or "对方"
    if v2t_failed(transcript):
        return f"{who}那条语音微信没能识别出文字"
    return f"{who}说：{clip(transcript, limit)}"


def readback_notice(items: list, tag: str = "【语音转文字】") -> str:
    """The call notice / tool result for converted voices [(sender, transcript)]: read word for word, then 「怎么回？」."""
    said = "；".join(readback_text(s, t) for s, t in items[-MAX_ANNOUNCE:])
    return (f"{tag}{said}。请一字不改地原样念给用户：「{said}」，再问一句「怎么回？」。"
            "不要概括，不要只说「已转好」或「请看手机」。")


def failure_notice(reason: str, tag: str = "【语音转文字】", ask: str = "要我再试一次吗？") -> str:
    """A failed conversion is said out loud too, with its reason."""
    r = str(reason or "没转成").strip().rstrip("。")
    return f"{tag}语音没转成文字：{r}。请原样念给用户：「语音没转成文字，{r}。」，再问一句「{ask}」。"


def describe(m: Msg) -> str:
    who = m.sender
    if m.kind == "voice":
        return f"{who}发来一条{f' {m.secs} 秒' if m.secs else ''}语音"
    if m.kind == "voice_text":
        if v2t_failed(m.transcript):
            return f"{who}发来一条{f' {m.secs} 秒' if m.secs else ''}语音（微信没能识别出文字）"
        return f"{who}发来一条{f' {m.secs} 秒' if m.secs else ''}语音：{clip(m.transcript)}"
    if m.kind == "image":
        return f"{who}发来一张图片"
    if m.kind == "video":
        return f"{who}发来一段视频"
    if m.kind == "sticker":
        return f"{who}发来一个表情"
    if m.kind == "file":
        return f"{who}发来一个文件：{m.text[4:60]}"
    if m.kind == "recall":
        return f"{who}撤回了一条消息"
    return f"{who}说：{clip(m.text)}"


# ------------------------------------------------------------------------------------------------ the session
Announce = Callable[[str], Awaitable[None]]
Status = Callable[[dict], Awaitable[None]]


class WeChatChat:
    """One 陪聊 on one phone for one call."""

    def __init__(self, hub, device_id: str, announce: Announce, status: Optional[Status] = None, store=None):
        self.hub, self.device_id, self.store = hub, device_id, store
        self._announce, self._status = announce, status
        self.contact = ""
        self.state = "idle"          # idle | active | paused | stopped
        self.pause_why = ""          # left | read_fail
        self.baseline: list = []     # (sender, text) seen, oldest first
        self.lock = asyncio.Lock()
        self.task: Optional[asyncio.Task] = None
        self.fails = 0
        self.last_new = time.time()
        self.last_voice: Optional[Msg] = None
        self.reads = 0
        self.stopped_why = ""
        self._nodes: list = []
        self.no_overlap = 0
        self.heard: set = set()      # Msg.tkey of voice transcripts already told (or on screen at start)

    def _mark_heard(self, msgs: list):
        for m in msgs:
            if m.kind == "voice_text":
                self.heard.add(m.tkey)

    # ---------------------------------------------------------------- phone
    def _online(self) -> bool:
        on = getattr(self.hub, "online", None)
        if not isinstance(on, dict):
            return True
        if self.device_id:
            return self.device_id in on
        return bool(on)

    async def _call(self, tool: str, args: dict, ttl: float = 15.0) -> dict:
        if self.hub is None:
            return {"ok": False, "error": "设备桥未启动"}
        if not self._online():
            return {"ok": False, "error": "iPhone 不在线（打开手机上的 aiw）", "offline": True}
        try:
            res = await asyncio.wait_for(self.hub.call(tool, args, device_id=self.device_id, ttl=ttl), ttl + 3)
        except asyncio.TimeoutError:
            return {"ok": False, "error": "手机没响应"}
        if not isinstance(res, dict):
            return {"ok": False, "error": "手机返回不对"}
        if res.get("ok") is False:
            return res
        r = res.get("result") if isinstance(res.get("result"), dict) else res
        return {"ok": True, **r}

    async def _tree(self, max_nodes: int = 250, ttl: float = 8.0) -> Optional[dict]:
        r = await self._call("ui_tree", {"max_nodes": max_nodes, "max_depth": 25}, ttl=ttl)
        self.reads += 1
        return r if r.get("ok") else None

    async def _page(self, max_nodes: int = 250) -> Optional[Page]:
        """A tree read as a Page; its nodes stay in self._nodes (search button / 微信 tab / result lookups)."""
        r = await self._tree(max_nodes)
        if r is None:
            return None
        self._nodes = nodes_from_result(r)
        return read_page(r, self.contact)

    async def _tap(self, index: int, long_ms: Optional[int] = None) -> dict:
        a: dict = {"index": int(index)}
        if long_ms:
            a["long_ms"] = int(long_ms)
        return await self._call("ui_tap", a)

    # ---------------------------------------------------------------- start
    async def start(self, contact: str) -> str:
        """Enter 陪聊 with `contact` as the user said it (maybe a near-homophone), 「置顶」/「第一条」 = the first
        conversation on WeChat's chat list, 「当前」 = the chat page already open. An empty name is asked for."""
        heard = str(contact or "").strip().strip("「」\"'")
        if not heard:
            return "还不知道跟谁聊：请问用户「跟谁聊？」，用户说出名字后再调用 wechat_chat(action=\"start\", contact=名字)"
        mode = "pinned" if heard in PINNED_WORDS else "current" if heard in CURRENT_WORDS else "name"
        if self.task is not None and not self.task.done():
            if mode == "name" and name_score(heard, self.contact) >= SCORE_PINYIN:
                return f"已经在和{self.contact}陪聊了"
            await self.stop("switch", quiet=True)
        self.contact = heard if mode == "name" else ""
        self.state, self.pause_why, self.stopped_why = "idle", "", ""
        async with self.lock:
            err = await self._enter(mode, heard)
            if err:
                self.state = "stopped"
                return err
            p = await self._page()
            if p is None:
                self.state = "stopped"
                return "进了聊天页，但读不到微信界面，陪聊没开始"
            if p.title and (mode != "name" or name_score(self.contact, p.title) < SCORE_EXACT):
                self.contact = p.title   # the name WeChat shows, not the one speech recognition heard
            self.baseline = [m.key for m in p.msgs][-MAX_BASELINE:]
            self.heard = set()
            self._mark_heard(p.msgs)   # transcripts already on screen are history too
            self.last_voice = next((m for m in reversed(p.msgs) if not m.mine and m.is_voice), None)
        self.state, self.fails, self.last_new, self.no_overlap = "active", 0, time.time(), 0
        self.task = asyncio.create_task(self._loop())
        await self._emit_status()
        fixed = mode == "name" and norm(self.contact) != norm(heard)
        return (f"已进入和{self.contact}的微信聊天，陪聊开始（屏幕上已有的 {len(self.baseline)} 条不念）。"
                + (f"注意：用户说的是「{heard}」，微信里实际是「{self.contact}」。" if fixed else "")
                + f"请简短告诉用户：「已进入和{self.contact}的聊天，有新消息我会念给你。」")

    def _pick(self, heard: str, names: list) -> tuple:
        """(name, '') when one name fits; (None, question) when the user must choose or confirm; (None, '') none."""
        top, hits = best_names(heard, names)
        if top < MATCH_MIN or not hits:
            return None, ""
        if len(hits) > 1:
            opts = "、".join(hits[:4])
            return None, (f"微信里有几个像「{heard}」的：{opts}。请问用户要跟哪一个聊，"
                          "用户说出后用那个名字再调用 wechat_chat(action=\"start\", contact=名字)")
        if top < MATCH_AUTO:
            return None, (f"微信里没有「{heard}」，最像的是「{hits[0]}」。请问用户是不是{hits[0]}，"
                          f"是的话调用 wechat_chat(action=\"start\", contact=\"{hits[0]}\")")
        return hits[0], ""

    async def _home(self, p: Page) -> Optional[Page]:
        """Back to the 微信 tab's chat list from wherever WeChat is (a chat page, a sub page, another tab)."""
        for attempt in range(3):
            if p.input_index is None and (self._search_button(p) is not None or chat_list(self._nodes, p.screen_h)):
                return p
            if attempt == 0 and p.input_index is not None or attempt == 1:
                await self._call("ui_key", {"key": "back"})
            else:
                tab = next((n for n in self._nodes if n.label.split(",")[0] == "微信" and n.tap
                            and (not n.has_frame or n.y > p.screen_h * 0.8)), None)
                if tab is None:
                    await self._call("ui_key", {"key": "back"})
                else:
                    await self._tap(tab.i)
            await asyncio.sleep(0.3)
            p = await self._page()
            if p is None:
                return None
        return p if p.input_index is None and (self._search_button(p) is not None or chat_list(self._nodes, p.screen_h)) else None

    async def _open_conv(self, index: int, name: str) -> str:
        await self._tap(index)
        await asyncio.sleep(0.6)
        p = await self._page()
        if p is not None and p.input_index is not None and (not p.title or name_score(name, p.title) >= SCORE_FUZZY):
            self.contact = p.title or name
            return ""
        return f"点了「{name}」，但没确认进到聊天页：请看一下手机，进到聊天页后说「陪聊模式，就聊当前这个」"

    async def _enter(self, mode: str, heard: str) -> str:
        """Open WeChat and get to the chat page. '' on success, else what to tell / ask the user.
        Order: already on it -> the chat list's first screen (no search) -> WeChat search."""
        r = await self._call("ui_open_app", {"bundle_id": WECHAT}, ttl=20)
        if not r.get("ok"):
            return f"没能打开微信：{str(r.get('error') or '')[:80]}"
        p = await self._page()
        if p is None:   # v4.0.62: WeChat can be slow to expose its tree right after opening: one more read
            await asyncio.sleep(1.2)
            p = await self._page()
        if p is None:
            # v4.0.62 (12-23: two calls gave up here, the model was blind and swiped at random): no tree means no
            # automatic search, but the screen can still be driven by sight
            return ("打开了微信，但这版微信读不到控件列表，没法自动找人。改用看画面操作：调用 screen_control(action=\"start\", "
                    "device=\"iphone\") 看微信画面，在聊天列表里找到她就 screen_tap(x, y) 点进去；没看到就点画面顶部的搜索框，"
                    "screen_type 输入名字，再点搜索结果。不要说「稍后再试」")
        if mode == "current":
            if p.input_index is not None and p.title:
                self.contact = p.title
                return ""
            return "现在不在某个人的聊天页：请问用户跟谁聊（说名字，或说「置顶的」）"
        if mode == "name" and on_chat(p, heard):
            return ""
        home = await self._home(p)
        if home is None:
            return "回不到微信的聊天列表：请手动打开要聊的人，再说「陪聊模式，就聊当前这个」"
        p = home
        convs = chat_list(self._nodes, p.screen_h)
        if mode == "pinned":
            if not convs:
                return "微信聊天列表第一屏没读到会话：请手动打开要聊的人，再说「陪聊模式，就聊当前这个」"
            first = convs[0]
            return await self._open_conv(first.index, first.name)
        name, ask = self._pick(heard, [c.name for c in convs])
        if ask:
            return ask
        if name is not None:
            conv = next(c for c in convs if c.name == name)
            return await self._open_conv(conv.index, name)
        # not on the first screen: WeChat search
        search = self._search_button(p)
        if search is None:
            return f"聊天列表第一屏没有「{heard}」，也没找到搜索按钮：请手动打开聊天页后说「陪聊模式，就聊当前这个」"
        await self._tap(search.i)
        await asyncio.sleep(0.4)
        r = await self._tree()
        nodes = nodes_from_result(r) if r else []
        field = next((n for n in nodes if n.role == "searchField"), None) or \
            next((n for n in nodes if n.role == "textField"), None)
        from .device_bridge import clean_search_query   # v4.0.22: the keyword alone (「搜索张三」 → 「张三」)
        t = await self._call("ui_type", {"text": clean_search_query(heard), **({"index": field.i} if field else {}),
                                         "enter": False})
        if not t.get("ok"):
            return f"搜索框输入失败：{str(t.get('error') or '')[:80]}，请手动打开和{heard}的聊天页"
        await asyncio.sleep(0.9)
        r = await self._tree()
        nodes = nodes_from_result(r) if r else []
        results = self._results(nodes, field)
        name, ask = self._pick(heard, [n for n, _ in results])
        if ask:
            return ask
        if name is None:
            return f"微信里没搜到「{heard}」：请问用户备注名是什么，或手动打开聊天页后说「陪聊模式，就聊当前这个」"
        idx = next(i for n, i in results if n == name)
        return await self._open_conv(idx, name)

    def _search_button(self, p: Page) -> Optional[Node]:
        return next((n for n in self._nodes if (n.label == "搜索" or n.label.startswith("搜索")) and n.role != "textField"
                     and n.role != "searchField" and (not n.has_frame or n.y < max(260, p.screen_h * 0.35))), None)

    @staticmethod
    def _results(nodes: list, field: Optional[Node]) -> list:
        """(name, index) of the search result rows under the search field (section headers and 「搜索网络结果」 out)."""
        fy = (field.y + field.h) if field is not None and field.has_frame else 0
        out, seen = [], set()
        for n in nodes:
            if n is field or n.role in ("searchField", "textField", "key", "header") or not n.label:
                continue
            if n.has_frame and n.y <= fy:
                continue
            name = conv_name(n.label)
            if not name or "搜索" in name or "网络" in name or name in ("联系人", "群聊", "聊天记录", "取消", "更多联系人"):
                continue
            if name not in seen:
                seen.add(name)
                out.append((name, n.i))
        return out

    # ---------------------------------------------------------------- poll
    async def _loop(self):
        try:
            while self.state in ("active", "paused"):
                await asyncio.sleep(poll_interval() * (3 if self.pause_why == "read_fail" else 1))
                if self.state not in ("active", "paused"):
                    break
                if time.time() - self.last_new >= idle_timeout():
                    mins = int(idle_timeout() // 60)
                    await self._say(f"【微信陪聊】和{self.contact}已经 {mins} 分钟没有新消息，陪聊自动结束。请用一句话告诉用户陪聊已结束。")
                    self.state, self.stopped_why = "stopped", "idle"
                    await self._emit_status()
                    break
                if self.lock.locked():
                    continue   # start / send / voice_to_text are using the phone
                async with self.lock:
                    await self.poll_once()
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001  never kill the call
            log.warning("wechat chat loop: %s", e)
            self.state, self.stopped_why = "stopped", "error"

    async def poll_once(self) -> list:
        """One read: pause / resume on leaving / coming back, announce the other side's new messages."""
        r = await self._tree()
        if r is None:
            self.fails += 1
            if self.fails >= FAIL_PAUSE and self.pause_why != "read_fail":
                self.state, self.pause_why = "paused", "read_fail"
                await self._emit_status()
                await self._say("【微信陪聊】连续几次读不到手机上的微信界面，陪聊暂停了（手机上的 aiw 可能掉线）。"
                                "请用一句话告诉用户，恢复后会自动继续。")
            return []
        self.fails = 0
        p = read_page(r, self.contact)
        if not on_chat(p, self.contact):
            if self.pause_why != "left":
                self.state, self.pause_why = "paused", "left"
                await self._emit_status()
                await self._say(f"【微信陪聊】用户离开了和{self.contact}的聊天页，陪聊暂停。请用一句话告诉用户："
                                f"「你离开了聊天页，陪聊暂停，回到和{self.contact}的聊天页就继续。」")
            return []
        if self.state == "paused":
            self.state, self.pause_why = "active", ""
            await self._emit_status()
        cur = [m.key for m in p.msgs]
        new_keys = diff_new(self.baseline, cur)
        if new_keys is None:   # nothing on screen was seen before: scrolled far up (or a flood); never read history
            self.no_overlap += 1
            if self.no_overlap >= NO_OVERLAP_REBASE:
                self.baseline, self.no_overlap = cur[-MAX_BASELINE:], 0
                self._mark_heard(p.msgs)
            return []
        self.no_overlap = 0
        n = len(new_keys)
        new_msgs = p.msgs[len(p.msgs) - n:] if n <= len(p.msgs) else list(p.msgs)
        if [m.key for m in new_msgs] != list(new_keys):   # no-overlap case: pick them by key
            ks = set(new_keys)
            new_msgs = [m for m in p.msgs if m.key in ks]
        # a voice bubble already seen that has gained a transcript (converted on the phone): tell only the transcript
        new_ids = {id(m) for m in new_msgs}
        converted = [m for m in p.msgs if id(m) not in new_ids and not m.mine and m.kind == "voice_text"
                     and m.tkey not in self.heard]
        self._mark_heard(converted)
        if converted:
            self.last_voice = converted[-1]
            await self._announce_transcripts(converted)
        if not new_keys:
            return converted
        self.baseline = (self.baseline + list(new_keys))[-MAX_BASELINE:]
        self.last_new = time.time()
        theirs = [m for m in new_msgs if not m.mine]
        self._mark_heard(theirs)
        if theirs:
            await self._announce_msgs(theirs)
        return converted + theirs

    async def _announce_transcripts(self, msgs: list):
        await self._say(readback_notice([(m.sender, m.transcript) for m in msgs], tag="【微信陪聊】语音转好了：")
                        + "用户说出回复后，按陪聊规则复述确认再调用 wechat_chat(action=\"send\")；用户说不回就等下一条。")

    async def _announce_msgs(self, msgs: list):
        more = len(msgs) - MAX_ANNOUNCE
        shown = msgs[-MAX_ANNOUNCE:]
        said = "；".join(describe(m) for m in shown)
        voices = [m for m in shown if m.is_voice]
        if voices:
            self.last_voice = voices[-1]
        s = "【微信陪聊】" + (f"（还有 {more} 条更早的没念）" if more > 0 else "") + f"新消息——{said}。"
        s += f"请先原样念给用户：「{said}」，再问一句「怎么回？」。"
        if any(m.kind == "voice" for m in voices):
            s += "如果用户说「播放」「放一下」「听一下」「直接放」，调用 wechat_chat(action=\"play_voice\") 直接点击语音播放；如果用户说「转文字」，调用 wechat_chat(action=\"voice_to_text\")。"
        s += "用户说出回复后，按陪聊规则复述确认再调用 wechat_chat(action=\"send\")；用户说不回或先不回就等下一条。"
        await self._say(s)

    # ---------------------------------------------------------------- send
    async def send(self, text: str) -> str:
        text = str(text or "").strip()
        if not text:
            return "没听清要回什么，请用户再说一遍"
        if self.state not in ("active", "paused"):
            return "现在没在陪聊，先说「跟某某聊微信」开始"
        async with self.lock:
            p = await self._page()
            if p is None:
                return "读不到微信界面，没发出去"
            if not on_chat(p, self.contact):
                return f"现在不在和{self.contact}的聊天页，没发出去；请用户回到聊天页再说一次"
            if p.input_index is None:
                return "没找到输入框（可能是按住说话模式），没发出去；请用户在手机上切到键盘输入"
            r = await self._call("ui_type", {"text": text[:2000], "index": p.input_index, "enter": True}, ttl=20)
            if not r.get("ok"):
                return f"发送失败：{str(r.get('error') or '')[:100]}"
            # my own bubble must never be read out: into the baseline now, and the screen's own version after a read
            self.baseline = (self.baseline + [("我", text)])[-MAX_BASELINE:]
            self.last_new = time.time()
            p2 = await self._page()
            if p2 is not None and on_chat(p2, self.contact):
                cur = [m.key for m in p2.msgs]
                extra = diff_new(self.baseline, cur) or []
                mine = [k for k in extra if k[0] == "我"]
                if mine and len(mine) == len(extra):   # the bubble as WeChat labels it (may differ in spaces)
                    self.baseline = (self.baseline + mine)[-MAX_BASELINE:]
            sent = r.get("sent")
        if sent is False:
            return "输入了但好像没发出去（输入框里还有字），请用户看一下手机"
        return "已发送。请只简短说一句「已发送」，然后等对方回复"

    # ---------------------------------------------------------------- voice to text (best effort)
    @staticmethod
    def _same_voice(msgs: list, v: Msg, near: int) -> Optional[Msg]:
        """The bubble on screen that is voice `v`: same sender + seconds, the closest tree index to `near`."""
        c = [m for m in msgs if m.is_voice and not m.mine and m.sender == v.sender and m.secs == v.secs]
        if not c:
            return None
        return min(reversed(c), key=lambda m: abs(m.index - near)) if near >= 0 else c[-1]

    def _told(self, v: Msg, m: Msg) -> str:
        self.heard.add(m.tkey)
        self.last_voice = m
        if v2t_failed(m.transcript):
            return failure_notice(f"微信没能识别出{v.sender or '对方'}这条语音的文字", tag="", ask="要不要我帮你直接点开播放，还是你自己在手机上听？")
        return "转好了。" + readback_notice([(v.sender, m.transcript)], tag="")

    def _told_text(self, v: Msg, text: str) -> str:
        """A transcript found beside the bubble (not in its label): told the same way, and never again by the poller."""
        self.heard.add((v.sender, v.secs, norm(text)))
        return "转好了。" + readback_notice([(v.sender, text)], tag="")

    async def voice_to_text(self) -> str:
        """Long-press the voice -> 「转文字」 -> wait for the transcript -> a tool result the model reads out word for word
        (「黄艳说：……」 + 「怎么回？」); every failure is a sentence to say, never silence."""
        async with self.lock:
            p = await self._page()
            if p is None:
                return failure_notice("读不到手机上的微信界面（手机上的 aiw 可能掉线了）", tag="")
            if not on_chat(p, self.contact):
                return failure_notice(f"现在手机不在和{self.contact}的聊天页", tag="", ask=f"回到和{self.contact}的聊天页后再说一次「转文字」")
            v = self.last_voice
            bubble = self._same_voice(p.msgs, v, v.index) if v is not None else None
            if bubble is None:   # v4.0.23: no voice heard in this 陪聊 (or scrolled away): the newest voice of theirs on screen
                bubble = next((m for m in reversed(p.msgs) if m.is_voice and not m.mine), None)
                if bubble is None:
                    return failure_notice(f"屏幕上没有{self.contact}发来的语音", tag="", ask="是哪一条语音？")
                v = bubble
            if bubble.kind == "voice_text":   # already converted (on the phone, or earlier)
                return self._told(v, bubble)
            await self._tap(bubble.index, long_ms=800)
            await asyncio.sleep(0.4)
            r = await self._tree()
            nodes = nodes_from_result(r) if r else []
            item = next((n for n in nodes if n.label in _V2T_MENU), None)
            if item is None:
                return failure_notice("长按语音后没找到「转文字」菜单", tag="", ask="要不要你在手机上长按语音选转文字？转好了我会念给你")
            await self._tap(item.i)
            # the transcript lands on the SAME bubble's label: poll for it (a long voice takes a few seconds)
            wait = v2t_wait()
            deadline = time.monotonic() + wait
            p2: Optional[Page] = None
            while True:
                await asyncio.sleep(0.5)
                p2 = await self._page()
                if p2 is not None:
                    b2 = self._same_voice(p2.msgs, v, bubble.index)
                    if b2 is not None and b2.kind == "voice_text":
                        return self._told(v, b2)
                if time.monotonic() >= deadline:
                    break
            if p2 is None:
                return failure_notice("点了转文字，但之后读不到手机界面", tag="", ask="转好后我会自动念给你，好吗？")
            # fallbacks: the transcript as a new text node under the voice bubble
            before = {m.key for m in p.msgs}
            got = [m for m in p2.msgs if m.key not in before and not m.mine and not m.is_voice]
            if got:
                self.baseline = (self.baseline + [m.key for m in got])[-MAX_BASELINE:]
                return self._told_text(v, got[-1].text)
            r2 = await self._tree()
            nodes2 = nodes_from_result(r2) if r2 else []
            old = {n.label for n in nodes}
            texts = []
            for n in nodes2:
                if not n.label or n.label in old or n.role not in ("text", "element") or TIME_RE.match(n.label):
                    continue
                bm = _BUBBLE_RE.match(n.label)
                body = bm.group("t").strip() if bm else n.label
                pv = parse_voice(body)
                body = pv[1] if pv is not None else body   # a 「名字,语音 N秒,…」 label: only its transcript
                if len(body) >= 2 and body not in _NOT_TRANSCRIPT and body not in _V2T_MENU:
                    texts.append(body)
            if texts:
                return self._told_text(v, texts[-1])
            return failure_notice(f"点了转文字，等了 {int(wait)} 秒还没出文字（语音长或网络慢）", tag="",
                                  ask="转好后我会自动念给你，好吗？")

    # ---------------------------------------------------------------- play voice directly (tap voice bubble)
    async def play_voice(self) -> str:
        """Short-tap the latest voice bubble from the other side so WeChat plays the audio directly on the phone."""
        async with self.lock:
            p = await self._page()
            if p is None:
                return failure_notice("读不到手机上的微信界面（手机上的 aiw 可能掉线了）", tag="")
            if not on_chat(p, self.contact):
                return failure_notice(f"现在手机不在和{self.contact}的聊天页", tag="", ask=f"回到和{self.contact}的聊天页后再说一次「播放语音」")
            v = self.last_voice
            bubble = self._same_voice(p.msgs, v, v.index) if v is not None else None
            if bubble is None:
                bubble = next((m for m in reversed(p.msgs) if m.is_voice and not m.mine), None)
                if bubble is None:
                    return failure_notice(f"屏幕上没有{self.contact}发来的语音", tag="", ask="是哪一条语音？")
                v = bubble
            r = await self._tap(bubble.index)
            if not r.get("ok"):
                return failure_notice(f"点击语音播放失败：{str(r.get('error') or '')[:80]}", tag="", ask="要不要改用转文字？")
            self.last_voice = bubble
        who = bubble.sender or self.contact or "对方"
        dur = f" {bubble.secs} 秒" if bubble.secs > 0 else ""
        return (f"已点击播放{who}的{dur}语音。请只简短说一句「正在播放」（不要多说话打断播放），"
                f"等用户听完再继续；用户说「重播」「再放一遍」可再调用 wechat_chat(action=\"play_voice\")，"
                f"说「转文字」可调用 wechat_chat(action=\"voice_to_text\")。")

    # ---------------------------------------------------------------- stop / status
    async def stop(self, why: str = "user", quiet: bool = False) -> str:
        t, self.task = self.task, None
        was = self.state
        self.state, self.stopped_why = "stopped", why
        if t is not None and not t.done() and t is not asyncio.current_task():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if not quiet:
            await self._emit_status()
        if was in ("active", "paused"):
            return f"已退出和{self.contact}的陪聊。请简短告诉用户陪聊已结束"
        return "现在没有在陪聊"

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def public(self) -> dict:
        return {"type": "wechat_chat", "state": self.state if self.state != "idle" else "stopped",
                "contact": self.contact, "paused": self.pause_why}

    async def _emit_status(self):
        if self._status is None:
            return
        try:
            await self._status(self.public())
        except Exception as e:  # noqa: BLE001
            log.info("wechat chat status: %s", e)

    async def _say(self, text: str):
        try:
            await self._announce(text)
        except Exception as e:  # noqa: BLE001
            log.warning("wechat chat announce: %s", e)


__all__ = ["WeChatChat", "readback_text", "readback_notice", "failure_notice", "clip", "v2t_failed", "READ_MAX", "parse_tree", "read_page", "on_chat", "diff_new", "describe", "classify", "parse_voice", "enabled",
           "nodes_from_result", "Msg", "Page", "Node", "TIME_RE", "WECHAT"]
