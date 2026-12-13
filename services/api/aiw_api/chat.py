"""The persistent chat with 小秘 / 球球 (2026-10-28).

The main screen on web and iOS is ONE chat that never clears. It lives here on the server (table chat_messages), so
every device opens it where the user left off.

* Every message is routed by one cheap model call: chat (the reply comes from the chat model with light tools: web
  search when a search connector is set up, read a URL or a file, look up tasks and routines) or task (a normal agent
  task starts and the chat shows it as a compact card: title, status line, step). Unsure means chat.
* A chat reply may end with ``[[交给电脑:…]]``: the line is hidden and the message gets a 交给电脑去做 button.
* The task's milestones come from SessionManager.listeners: the card follows status / plan / step, an escalation
  (escalate.py: 继续换个方法再试 / 我来接管桌面 / 停止任务), a takeover request, a question, a form or a confirmation
  becomes a chat message with buttons, and the end posts a one-line result from 球球 with the task's files.
* Context: the model gets the last CHAT_TURNS turns verbatim plus a rolling summary of everything older, refreshed
  in the background (kv chat_summary). The screen still gets the full history.
* Long-term memory (memory.py) plugs in through ``self.memory``: "记住…" / "忘掉…" act at once, the profile and the
  top memories for the message go into the system prompt, and it learns from each exchange in the background.

No thinking and no agent steps ever go into the chat.

3.8.8 (task card v2): a task is ONE card in the chat, keyed by its task (data.root_id = the first run), created when
the task starts and updated in place (op "update" over /ws/events): title + prompt summary, status, step, the latest
one-line progress, started_at / ended_at for the elapsed time. Whatever needs the user (takeover, slider/captcha,
escalation, a question with option buttons, a form, a confirmation) is an entry of data.actions ON the card, answered
with POST /api/chat/messages/{card}/answer {action_id, choice|approve|text}; answered ones collapse to a ✓ line. The
end is data.result on the card (summary, files, thumb). A follow-up (继续 / 重试 / 补充 in the task view or the chat)
re-arms the SAME card and moves it to the bottom (its seq is bumped). Old ask / confirm / task_result messages are
never rewritten and still render and answer as before.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("aiw.chat")

CONV = "main"
CHAT_TURNS = int(os.environ.get("AIW_CHAT_TURNS", "20"))          # turns sent verbatim
COMPACT_MIN = int(os.environ.get("AIW_CHAT_COMPACT_MIN", "6"))    # messages outside the window before a summary run
TOOL_ROUNDS = 4
FINAL = ("succeeded", "failed", "stopped", "interrupted", "cancelled")
WAITING = ("waiting_confirm", "waiting_input")
STATUS_CN = {"queued": "排队中", "pending": "准备中", "running": "进行中", "paused": "已暂停", "takeover": "你在接管",
             "waiting_confirm": "等你确认", "waiting_input": "等你回答", "succeeded": "已完成", "failed": "没完成",
             "stopped": "已停止", "interrupted": "被中断", "cancelled": "已取消"}
ESC_OPTIONS = ["继续，换个方法再试", "我来接管桌面", "停止任务"]
CARD_V = 2              # task card v2: actions + result live on the card (3.8.8)
MAX_ACTIONS = 12        # answered actions kept on a card (the newest; the task view keeps them all)

SKILL_RE = re.compile(r"^\s*【技能[:：][^】]+】")
# v3.9.3: a message with attachments that asks to DO something with them goes straight to the computer
ATT_TASK_RE = re.compile(r"转换|转成|转为|导出|导入|生成|画|描|绘|出图|改成|修改|编辑|处理|剪|合并|拆分|压缩|批量|打印|上传|"
                         r"安装|运行|执行|做成|做一|帮我做|按(照)?(这|附件|文件|图)|照着|根据(这|附件|文件|图)|"
                         r"convert|export|edit|render|trace", re.I)
ATT_CHAT_RE = re.compile(r"^(这|那|它)?(是什么|写了什么|讲了什么|说了什么|什么意思)|总结|概括|翻译|解释|读一下|看看(内容|写)", re.I)


def wants_travel(text: str) -> bool:
    """v3.9.40: a 机票比价 or 订餐厅 request (travel.py) runs as a task: flight_search / restaurant_booking live there."""
    try:
        from .travel import wants_travel as _wt
        return _wt(text)
    except Exception:  # noqa: BLE001
        return False


def attachments_want_task(text: str, attachments: list) -> bool:
    """Attachments + an action on them (not only 'what does it say') = a task for the computer."""
    if not attachments:
        return False
    t = (text or "").strip()
    if ATT_CHAT_RE.search(t) and not ATT_TASK_RE.search(t):
        return False
    return bool(ATT_TASK_RE.search(t))


# v3.9.15: a plain "画一张/生成一张…图" is made right here with the image model (no computer); CAD, plans, decks,
# software and file jobs still go to the computer
IMG_GEN_RE = re.compile(r"(画|生成|做|来|出|设计|创作|绘制)(一|几|两|三|四|个|张|幅|副|组|下)*.{0,30}?"
                        r"(图|图片|照片|插画|插图|海报|头像|壁纸|logo|LOGO|图标|封面|表情包|效果图|概念图|手绘|漫画|水彩|油画)"
                        r"|text.?to.?image|generate (an? )?(image|picture)", re.I)
IMG_EDIT_RE = re.compile(r"改|换|去掉|删掉|去除|抹掉|加上|加个|添加|变成|调成|P一下|p一下|修图|修一下|美化|风格|背景|上色|"
                         r"高清|扩图|编辑|edit|remove|replace", re.I)
NOT_IMG_RE = re.compile(r"CAD|cad|dwg|dxf|平面图|户型|施工图|立面|剖面|装修设计|PPT|ppt|幻灯|表格|Excel|excel|Word|文档|PDF|pdf|"
                        r"流程图|思维导图|架构图|图表|柱状图|折线图|饼图|psd|PSD|图层|Photopea|photopea|批量|压缩|格式|转成|转为|导出|"
                        r"截图|截屏|网站|网页|下单|登录|视频|剪辑|动画|描图|描成|矢量|svg|SVG", re.I)
_IMG_EXT = re.compile(r"\.(png|jpe?g|webp|bmp|gif|heic)$", re.I)


def wants_image_gen(text: str, attachments: Optional[list] = None) -> bool:
    t = (text or "").strip()
    return bool(t) and not attachments and bool(IMG_GEN_RE.search(t)) and not NOT_IMG_RE.search(t)


def wants_image_edit(text: str, attachments: Optional[list] = None) -> bool:
    """Only pictures attached + a change to what they show (not a format/PSD/batch job)."""
    t = (text or "").strip()
    if not t or not attachments or len(attachments) > 3:
        return False
    if not all(_IMG_EXT.search(str(a.get("name") or a.get("vm_path") or a.get("path") or "")) for a in attachments):
        return False
    return bool(IMG_EDIT_RE.search(t)) and not NOT_IMG_RE.search(t)


# v4.0.38: 文生视频 / 图生视频 / 按参考视频换人, made right here with the 生视频接口 (no computer). Cutting, joining,
# subtitles, format jobs on an existing video still go to the computer.
VIDEO_GEN_RE = re.compile(r"文生视频|图生视频|视频生成|生视频|(生成|做|来|出|拍|制作|创作)(一|几|两|个|段|条|支|下)*.{0,30}?(视频|短片|短视频|动画片段)"
                          r"|(让|把).{0,20}(图|照片|画面|图片).{0,10}动起来|(参考|按|照着|用).{0,12}视频.{0,30}(换|替换|换成|重新生成|重新做)"
                          r"|(换|替换).{0,20}(视频里|视频中)|text.?to.?video|image.?to.?video|generate (an? )?video", re.I)
NOT_VIDEO_RE = re.compile(r"剪辑|剪成|剪掉|剪一下|拼接|合并|压缩|转码|转成|转为|格式|字幕|配音|下载|去水印|加水印|倒放|加速|慢放|"
                          r"gif|GIF|录屏|截取|裁剪|提取|抽帧|复刻|仿拍|拉片|提示词", re.I)
_VID_EXT = re.compile(r"\.(mp4|mov|webm|m4v)$", re.I)


def wants_video_gen(text: str, attachments: Optional[list] = None) -> bool:
    """A clip to make with the video model: text only, or 1-3 pictures, or one reference clip (+ up to 3 pictures)."""
    t = (text or "").strip()
    if not t or not VIDEO_GEN_RE.search(t) or NOT_VIDEO_RE.search(t):
        return False
    names = [str(a.get("name") or a.get("vm_path") or a.get("path") or "") for a in (attachments or [])]
    vids = [n for n in names if _VID_EXT.search(n)]
    pics = [n for n in names if _IMG_EXT.search(n)]
    return len(vids) <= 1 and len(pics) <= 3 and len(vids) + len(pics) == len(names)


OFFER_RE = re.compile(r"\[\[\s*交给电脑\s*[:：]\s*(.+?)\s*\]\]", re.S)

ROUTE_PROMPT = """你是消息分流器（ROUTE）。用户在和私人助理聊天；助理背后有一台能操作的电脑（浏览器、文件、软件、下单、注册、画图、做视频、批量处理等）。
判断用户这条最新消息要的是：
- "chat"：聊天、提问、咨询、解释、写一段文字、出主意、查一下任务进度、问知识或网上的信息（助理能联网搜索、读网页、读文件）。
- "task"：明确要电脑去动手办一件事（打开网站操作、登录、填表、下单、下载、做/改文件、画图、剪视频、在电脑上安装或运行东西、定时去做某事）。
消息带附件、并要求对附件动手（转换、修改、画图、剪辑、按附件去做、导入到软件里等）选 "task"；只问附件里写了什么选 "chat"。
拿不准就选 "chat"。
只输出一行 JSON：{"route": "chat" 或 "task", "title": "≤16 个字的任务标题（chat 时留空）"}"""

SYSTEM = """你是「{name}」，用户的私人助理，形象是一只叫球球的小球。你在一个永不清空的聊天里陪用户说话、回答问题。
现在的北京时间写在用户最新那条消息开头的［背景］里（用户看不到这段）。
说话方式：简体中文，口语、简洁、直接给答案；不要客套，不要长篇大论；需要列点时用短列表。
你在聊天里能用的工具：{tools}。不知道的事先查，查不到就直说，绝不编造。
分工原则：
- 能用聊天自带工具直接完成的（读写电脑文件、跑本机命令、查 git/docker/日志、SSH 运维、查网页、搜记录、AI 生图/改图）就直接动手做完并回报结果，这样最快，不要推给电脑任务；
- 需要图形界面或桌面软件操作的（如 Photoshop/PS 修图、专业画图/CAD、浏览器登录/填表/下单、下载大文件、剪视频、多步长时间自动化）时，
先用一两句话说明你会怎么做，然后在回复的最后单独一行写：[[交给电脑:一句话说清要电脑做什么]]。用户点按钮就会交给电脑去做。
不要输出你的思考过程。永远不要索要或复述密码、验证码。"""

SUMMARY_PROMPT = """你在给一段很长的聊天做滚动摘要，供助理以后回忆。把「已有摘要」和「新的对话」合并成一份新的摘要：
- 用简体中文，第三人称（"用户…"、"助理…"），不超过 500 字；
- 保留：用户的目标、偏好、做过的决定、提到的人和事、交给电脑的任务及结果、还没解决的问题；
- 去掉寒暄和重复；不要写密码、验证码。
只输出摘要正文。"""


# ---------------------------------------------------------------------------------------------- storage
def ensure_tables(store) -> None:
    store._x("CREATE TABLE IF NOT EXISTS chat_messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, "
             "conv TEXT DEFAULT 'main', role TEXT, kind TEXT, text TEXT, data TEXT, task_id TEXT, "
             "created_at REAL, updated_at REAL)")
    store._x("CREATE INDEX IF NOT EXISTS ix_chat_conv ON chat_messages(conv, seq)")
    store._x("CREATE INDEX IF NOT EXISTS ix_chat_task ON chat_messages(task_id)")


def _row(r: dict) -> dict:
    d = dict(r)
    try:
        d["data"] = json.loads(d.get("data") or "{}")
    except ValueError:
        d["data"] = {}
    d.pop("conv", None)
    res = d["data"].get("resolved") if isinstance(d["data"], dict) else None
    if isinstance(res, dict) and "text" not in res:   # answered before 3.7: derive what the card shows
        a = res.get("answer")
        res["text"] = ("已允许" if a else "已拒绝") if isinstance(a, bool) else answer_text(a, d["data"].get("fields"))
    return d


class OfferFilter:
    """Streams the visible reply while holding back a ``[[交给电脑:…]]`` line (and anything that may start one)."""

    def __init__(self):
        self.raw, self.sent = "", 0

    def feed(self, piece: str) -> str:
        self.raw += piece or ""
        cut = self.raw.find("[[")
        safe = self.raw if cut < 0 else self.raw[:cut]
        if cut < 0 and safe.endswith("["):
            safe = safe[:-1]
        out = safe[self.sent:] if len(safe) > self.sent else ""
        self.sent = max(self.sent, len(safe))
        return out

    def finish(self) -> tuple[str, Optional[str]]:
        m = None
        for m in OFFER_RE.finditer(self.raw):
            pass
        offer = m.group(1).strip()[:500] if m else None
        text = OFFER_RE.sub("", self.raw).strip()
        return text, offer


def answer_text(ans: Any, fields: Optional[list] = None, cancelled: bool = False) -> str:
    """What a resolved ask/form card shows after 已回答 (3.7: was the raw answer, so a form answered with nothing came
    out as "<null>" on iOS). "" = nothing to show (the card says just 已回答). A form answer is the JSON of its non-secret
    values: shown as 标签：值 with the field labels; secret fields never reach here."""
    if cancelled or (isinstance(ans, str) and ans.strip().lower() in ("__cancel__", "cancel")):
        return "已取消"
    if ans is None or isinstance(ans, bool):
        return ""
    s = str(ans).strip()
    if not s or s.lower() in ("null", "none", "{}"):
        return ""
    if s == "done":
        return "已完成，交还给电脑"
    if s.startswith("{"):
        try:
            vals = json.loads(s)
        except ValueError:
            vals = None
        if isinstance(vals, dict):
            label = {str(f.get("key")): str(f.get("label") or f.get("key")) for f in fields or [] if isinstance(f, dict)}
            parts = [f"{label.get(k, k)}：{v}" for k, v in vals.items() if str(v or "").strip()]
            return one_line("；".join(parts), 80)
    return one_line(s, 80)


def one_line(text: str, limit: int = 90) -> str:
    """The first real sentence of a task result, without markdown, for 球球's one-line result."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    body = [ln for ln in lines if not ln.lstrip().startswith("#")]
    for line in body or lines:
        line = re.sub(r"^[#>*\-\s\d.、)]+", "", line).replace("**", "").replace("`", "").strip()
        if line:
            line = re.split(r"(?<=[。！？!?])", line)[0].strip() or line
            return line if len(line) <= limit else line[:limit - 1] + "…"
    return ""


def _file_kind(path: str) -> str:
    p = (path or "").lower()
    if re.search(r"\.(png|jpe?g|gif|webp|bmp)$", p):
        return "image"
    if re.search(r"\.(mp4|mov|m4v|webm)$", p):
        return "video"
    return "file"


def _unzip_single_html(path: str) -> str:
    """A .zip holding exactly one .html (and nothing else but folders): that html, written next to the zip.
    Anything else, or any error: the path unchanged."""
    if not str(path).lower().endswith(".zip") or not os.path.isfile(path):
        return path
    try:
        import zipfile
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            if len(names) != 1 or not names[0].lower().endswith((".html", ".htm")):
                return path
            dst = os.path.join(os.path.dirname(path), os.path.basename(names[0]))
            with open(dst, "wb") as f:
                f.write(z.read(names[0]))
            return dst
    except Exception:  # noqa: BLE001
        return path


def files_of(paths: list[str]) -> list[dict]:
    seen, out = set(), []
    for p in paths or []:
        if p and p not in seen:
            seen.add(p)
            out.append({"path": p, "name": os.path.basename(p), "kind": _file_kind(p)})
    return out


ROUTE_TASKS = """
最近交给电脑的任务（编号: 状态 · 标题）：
{tasks}
如果最新消息是在接着其中某个任务说（继续、我上传了、改一下、补充要求、回答它的问题、"就用第二个"），输出 {{"route": "continue", "task": 编号}}。
拿不准是哪个任务就输出 {{"route": "continue", "task": 0}}（会问用户）。是新的事就照常输出 chat 或 task。"""


def parse_route(text: str) -> dict:
    """{"route": chat|task|continue, "title"[, "task"]} from the classifier's answer; anything unclear is chat."""
    t = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    for m in reversed(list(re.finditer(r"\{[^{}]*\}", t, re.S))):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(d, dict):
            r = str(d.get("route") or "").strip().lower()
            if r == "continue":
                try:
                    n = int(d.get("task") or 0)
                except (TypeError, ValueError):
                    n = 0
                return {"route": "continue", "title": "", "task": n}
            route = "task" if r == "task" else "chat"
            return {"route": route, "title": str(d.get("title") or "").strip()[:30]}
    return {"route": "chat", "title": ""}


class Chat:
    def __init__(self, store, sessions, notifier=None, settings=None, secrets=None):
        self.last_notice = None   # v3.9.3: the "用了备用电脑" message start_task wrote, for send() to show
        self.store, self.sessions, self.notifier = store, sessions, notifier
        self.settings, self.secrets = settings, secrets
        ensure_tables(store)
        self.llm_factory: Optional[Callable[[str], Any]] = None   # tests: role ("chat" | "small") -> router
        self.memory = None            # memory.Memory: prompt block + learning after each exchange
        self.worklog = None           # v3.9.92 worklog.Worklog: a line per exchange for the daily review
        self.review = None            # v3.9.92 review.Review: 每日回顾 buttons and 别再提 X
        self.tool_loader = None       # async () -> {name: (schema, fn)}: connectors (web search); default integrations
        self._lock = asyncio.Lock()
        self._compacting = False
        self.jobs: set = set()
        self._reply_job: Optional[asyncio.Task] = None   # the chat reply being written (POST /api/chat/cancel stops it)
        self._stop_next = False      # 停止 pressed while the message was still being routed: the reply never starts
        self._made_files: list = []   # v3.9.15: pictures made in the reply being written
        self._image_on = False
        sessions.listeners.append(self.on_task_event)
        from . import shopwatch
        shopwatch.bind(chat=self)        # price-watch questions with one-tap 立即重试 land in this chat

    # ------------------------------------------------------------------ messages
    def add(self, role: str, kind: str, text: str = "", data: Optional[dict] = None, task_id: Optional[str] = None) -> dict:
        now = time.time()
        mid = f"msg-{uuid.uuid4().hex[:12]}"
        self.store._x("INSERT INTO chat_messages (id, conv, role, kind, text, data, task_id, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", (mid, CONV, role, kind, text or "",
                                                     json.dumps(data or {}, ensure_ascii=False), task_id, now, now))
        m = self.get(mid)
        self._push("new", m)
        return m

    async def push_reply(self, m: dict) -> bool:
        """v3.9.20: a chat reply the user did not see (the app was closed / in the background) goes out as a push,
        once per message. A task card is not pushed here: its task pushes when it ends or asks. AIW_CHAT_PUSH=0 off."""
        if not (self.notifier and m) or os.environ.get("AIW_CHAT_PUSH", "1") == "0":
            return False
        if m.get("role") != "assistant" or m.get("kind") == "task":
            return False
        cfg = self.store.kv_get("notify", {}) or {}
        if cfg.get("chat_push") is False:
            return False
        done = self.store.kv_get("chat_pushed", []) or []
        if m.get("id") in done:
            return False
        self.store.kv_set("chat_pushed", (done + [m.get("id")])[-200:])
        text = re.sub(r"[*`#>|]", "", str(m.get("text") or "")).strip()
        text = re.sub(r"\s+", " ", text)
        await self.notifier.notify("reply", "小秘回复了", text[:300] or "（新回复）", deep=f"chat?m={m.get('id')}",
                                   message_id=m.get("id"))
        return True

    def get(self, mid: str) -> Optional[dict]:
        r = self.store._x("SELECT * FROM chat_messages WHERE id=?", (mid,))
        return _row(r[0]) if r else None

    def quote(self, mid: str) -> Optional[dict]:
        """v3.9.57: a quoted chat message with the two messages before it and the one after (rendered as the model
        reads them), so a quote of something said long ago brings its context back into the next turn."""
        m = self.get(mid)
        if not m:
            return None
        before = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq<? ORDER BY seq DESC LIMIT 2",
                               (CONV, m["seq"]))
        after = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq>? ORDER BY seq LIMIT 1", (CONV, m["seq"]))
        name = self.agent_name()

        def item(r: dict) -> dict:
            body = self.render({**r, "data": {k: v for k, v in (r.get("data") or {}).items() if k != "quote"}}) or ""
            return {"who": "用户" if r["role"] == "user" else name, "text": body[:400]}
        ctx = [item(_row(r)) for r in reversed(before)] + [item(_row(r)) for r in after]
        me = item(m)
        return {"id": m["id"], "src": "chat", "who": me["who"], "text": (self.render(
            {**m, "data": {k: v for k, v in (m.get("data") or {}).items() if k != "quote"}}) or "")[:1500],
            "context": ctx}

    def update(self, mid: str, text: Optional[str] = None, data: Optional[dict] = None, task_id: Optional[str] = None,
               push: bool = True) -> Optional[dict]:
        m = self.get(mid)
        if not m:
            return None
        sets, args = ["updated_at=?"], [time.time()]
        if text is not None:
            sets.append("text=?"); args.append(text)
        if data is not None:
            sets.append("data=?"); args.append(json.dumps({**m["data"], **data}, ensure_ascii=False))
        if task_id is not None:
            sets.append("task_id=?"); args.append(task_id)
        self.store._x(f"UPDATE chat_messages SET {','.join(sets)} WHERE id=?", (*args, mid))
        m = self.get(mid)
        if push:
            self._push("update", m)
        return m

    def delete_message(self, mid: str) -> dict:
        """3.8.2: delete one message of the chat. A task card of a queued task also takes the task out of the queue;
        a card whose task is still running is refused (stop the task first) so nothing keeps running unseen."""
        m = self.get(mid)
        if not m:
            raise KeyError(mid)
        cancelled = False
        if m["kind"] == "task" and m.get("task_id"):
            t = self.store.task(m["task_id"]) or {}
            st = t.get("status")
            if st == "queued":
                cancelled = bool(self.sessions and self.sessions.cancel_queued(t["id"]))
            elif st in ("pending", "running", "paused", "takeover", "waiting_confirm", "waiting_input"):
                raise ValueError("这个任务还在进行：先停止它，再删除这条")
        self.store._x("DELETE FROM chat_messages WHERE id=?", (mid,))
        self._push("delete", {"id": mid, "deleted": True, "task_id": m.get("task_id")})
        return {"deleted": True, "id": mid, "cancelled_task": cancelled}

    def _push(self, op: str, m: Optional[dict]):
        if not (self.notifier and m):
            return
        try:
            asyncio.get_running_loop().create_task(self.notifier.broadcast({"kind": "chat", "op": op, "message": m}))
        except RuntimeError:
            pass

    def history(self, limit: int = 60, before: Optional[int] = None) -> dict:
        limit = max(1, min(int(limit or 60), 300))
        if before:
            rows = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq<? ORDER BY seq DESC LIMIT ?",
                                 (CONV, int(before), limit + 1))
        else:
            rows = self.store._x("SELECT * FROM chat_messages WHERE conv=? ORDER BY seq DESC LIMIT ?", (CONV, limit + 1))
        more = len(rows) > limit
        msgs = [self.fresh(_row(r)) for r in reversed(rows[:limit])]
        msgs = self.fold_old(msgs)
        return {"messages": msgs, "has_more": more, "read": self.store.kv_get("chat_read", {}) or {},
                "agent_name": self.agent_name()}

    # ------------------------------------------------------------------ 3.8.9: old task messages, folded when shown
    OLD_TASK_KINDS = ("task", "ask", "confirm", "task_result")

    def fold_old(self, msgs: list[dict]) -> list[dict]:
        """Chat written before the 3.8.8 task card (ccd7a59) has one bubble per task event: the v1 task card, then
        需要你接管 / 任务卡住了 questions, confirmations and the 任务已停止 / result message, all with a task_id. Shown
        now, each task's old messages become ONE v2 task card built from the task record, at the place of its first
        message. Render-time only: nothing in the database is rewritten, and a group that still waits for an answer
        (a live question) is left as it is so it can be answered."""
        from . import continuation as _cont
        groups: dict[str, list[int]] = {}
        for i, m in enumerate(msgs):
            d = m.get("data") or {}
            if m.get("role") != "assistant" or m.get("kind") not in self.OLD_TASK_KINDS or d.get("card") == CARD_V \
                    or d.get("routine"):   # v3.9.50: a routine's result message (早报) is shown as it is, never folded
                continue
            tid = m.get("task_id") or d.get("task_id")
            if not tid:
                continue
            try:
                root = d.get("root_id") or _cont.root_id(self.store, tid)
            except Exception:  # noqa: BLE001
                root = tid
            groups.setdefault(root, []).append(i)
        if not groups:
            return msgs
        drop, put = set(), {}
        for root, idx in groups.items():
            ms = [msgs[i] for i in idx]
            if len(ms) < 2 and ms[0]["kind"] == "task":
                continue          # a lone old card is already one card
            if any(m["kind"] in ("ask", "confirm") and not (m.get("data") or {}).get("resolved")
                   and not (m.get("data") or {}).get("stale") for m in ms):
                continue          # still waiting for the user: keep the answerable bubbles
            put[idx[0]] = self._folded_card(root, ms)
            drop.update(idx[1:])
        return [put.get(i, m) for i, m in enumerate(msgs) if i not in drop]

    def _folded_card(self, root: str, ms: list[dict]) -> dict:
        first = ms[0]
        card = next((m for m in ms if m["kind"] == "task"), None)
        cd = (card or {}).get("data") or {}
        runs = []
        try:
            runs = self.store.continuations(root) or []
        except Exception:  # noqa: BLE001
            runs = []
        tids = [m.get("task_id") for m in ms if m.get("task_id")]
        last_tid = tids[-1] if tids else root
        t = self.store.task(last_tid) or self.store.task(root) or {}
        st = t.get("status") or cd.get("status") or "interrupted"
        if st in ("running", "paused", "takeover") + WAITING and not (self.sessions and self.sessions.live_for_task(t.get("id") or "")):
            st = "interrupted"
        title = cd.get("title") or (card or {}).get("text") or t.get("title") or one_line(t.get("prompt") or "", 30) or "任务"
        actions = []
        for m in ms:
            if m["kind"] not in ("ask", "confirm"):
                continue
            d = m.get("data") or {}
            a = {"id": "old-" + m["id"], "kind": m["kind"], "ask_kind": d.get("ask_kind") or m["kind"],
                 "question": d.get("question") or m.get("text") or "", "options": d.get("options") or [],
                 "at": m.get("created_at"), "task_id": m.get("task_id"), "folded_from": m["id"]}
            for k in ("summary", "takeover", "fields", "form_title", "stuck"):
                if d.get(k):
                    a[k] = d[k]
            if d.get("resolved"):
                a["resolved"] = d["resolved"]
            else:
                a["stale"] = True
            actions.append(a)
        res_msg = next((m for m in reversed(ms) if m["kind"] == "task_result"), None)
        result = None
        if res_msg:
            rd = res_msg.get("data") or {}
            files = rd.get("files") or []
            result = {"text": res_msg.get("text") or "", "status": rd.get("status") or st, "files": files,
                      "thumb": next((f.get("path") for f in files if isinstance(f, dict) and f.get("kind") == "image"), None),
                      "has_more": bool(rd.get("has_more")), "at": res_msg.get("created_at")}
        elif st in FINAL:
            line = one_line(t.get("result") or "")
            result = {"text": line or STATUS_CN.get(st, st), "status": st, "files": [], "thumb": None,
                      "has_more": len((t.get("result") or "").strip()) > len(line) + 2, "at": t.get("updated_at")}
        data = {"card": CARD_V, "folded": True, "folded_ids": [m["id"] for m in ms], "root_id": root,
                "task_id": t.get("id") or last_tid, "thread_id": cd.get("thread_id") or t.get("thread_id"),
                "machine_id": cd.get("machine_id") or t.get("machine_id"), "title": title,
                "prompt": cd.get("prompt") or one_line(SKILL_RE.sub("", t.get("prompt") or ""), 120),
                "status": st, "status_line": STATUS_CN.get(st, st), "step": cd.get("step") or t.get("steps") or 0,
                "max_steps": cd.get("max_steps") or t.get("max_steps"), "started_at": cd.get("started_at") or t.get("created_at")
                or first.get("created_at"), "ended_at": cd.get("ended_at") or (res_msg or {}).get("created_at")
                or (t.get("updated_at") if st in FINAL else None),
                "runs": max(1, len(runs)), "actions": actions[-MAX_ACTIONS:], "result": result}
        return {**first, "id": card["id"] if card else "fold-" + root, "kind": "task", "text": title,
                "task_id": t.get("id") or last_tid, "data": data,
                "updated_at": max((m.get("updated_at") or 0) for m in ms)}

    def fresh(self, m: dict) -> dict:
        """A card or a question re-checked against the task as it is now (an API restart ends every live task)."""
        d = m.get("data") or {}
        if m["kind"] == "task" and m.get("task_id"):
            t = self.store.task(m["task_id"]) or {}
            st = t.get("status")
            if st and st != d.get("status"):
                if st in ("running", "paused", "takeover") + WAITING and not self.sessions.live_for_task(t["id"]):
                    st = "interrupted"
                m = self.update(m["id"], data={"status": st, "status_line": STATUS_CN.get(st, st)}, push=False) or m
            acts = (m.get("data") or {}).get("actions") or []
            if any(not a.get("resolved") and not a.get("stale") and not self._action_pending(a) for a in acts):
                acts = [{**a, "stale": True} if not a.get("resolved") and not a.get("stale") and not self._action_pending(a)
                        else a for a in acts]
                m = self.update(m["id"], data={"actions": acts}, push=False) or m
        elif m["kind"] in ("ask", "confirm") and not d.get("resolved") and not d.get("stale") and not d.get("watch_id"):
            live = self.sessions.live.get(d.get("session_id") or "")
            pending = live and (live.question_info if m["kind"] == "ask" else live.confirm_info)
            if not pending:
                m = self.update(m["id"], data={"stale": True}, push=False) or m
        return m

    def _action_pending(self, a: dict) -> bool:
        live = self.sessions.live.get(a.get("session_id") or "")
        if not live:
            return False
        return bool(live.confirm_info if a.get("kind") == "confirm" else live.question_info)

    # ------------------------------------------------------------------ 3.8.8: the task card
    def bump(self, mid: str, push: bool = True) -> Optional[dict]:
        """Move a message to the bottom of the chat (a continued task's card): its seq becomes the newest."""
        top = self.store._x("SELECT MAX(seq) AS s FROM chat_messages")
        m = self.get(mid)
        if not m:
            return None
        if top and top[0]["s"] and int(top[0]["s"]) > int(m["seq"]):
            self.store._x("UPDATE chat_messages SET seq=?, updated_at=? WHERE id=?", (int(top[0]["s"]) + 1, time.time(), mid))
            m = self.get(mid)
        if push:
            self._push("update", m)
        return m

    @staticmethod
    def open_actions(card: dict) -> list[dict]:
        return [a for a in (card.get("data") or {}).get("actions") or [] if not a.get("resolved") and not a.get("stale")]

    def add_action(self, card_msg: dict, action: dict, **card_data) -> dict:
        """Put something the user must answer on the card; an older open action of the same session is stale."""
        acts = list((card_msg.get("data") or {}).get("actions") or [])
        sid = action.get("session_id")
        same = next((a for a in acts if not a.get("resolved") and not a.get("stale") and a.get("session_id") == sid
                     and a.get("kind") == action.get("kind") and a.get("question") == action.get("question")
                     and a.get("confirm_id") == action.get("confirm_id")), None)
        if same:   # the same request seen twice (the catch-up at card creation and the event itself)
            return self.update(card_msg["id"], data=card_data) if card_data else card_msg
        acts = [{**a, "stale": True} if not a.get("resolved") and not a.get("stale") and a.get("session_id") == sid
                and a.get("kind") == action.get("kind") else a for a in acts]
        action = {"id": f"act-{uuid.uuid4().hex[:10]}", "at": time.time(), **action}
        acts.append(action)
        done = [a for a in acts if a.get("resolved") or a.get("stale")]
        if len(done) > MAX_ACTIONS:
            drop = {id(a) for a in done[:len(done) - MAX_ACTIONS]}
            acts = [a for a in acts if id(a) not in drop]
        return self.update(card_msg["id"], data={"actions": acts, **card_data}) or card_msg

    def resolve_actions(self, card: dict, kind: str, ans: Any, by: Optional[str] = None, cancelled: bool = False,
                        action_id: Optional[str] = None) -> Optional[dict]:
        acts = list((card.get("data") or {}).get("actions") or [])
        hit = False
        for i, a in enumerate(acts):
            if a.get("resolved") or a.get("stale") or a.get("kind") != kind or (action_id and a.get("id") != action_id):
                continue
            txt = ("已允许" if ans else "已拒绝") if kind == "confirm" else answer_text(ans, a.get("fields"), cancelled)
            acts[i] = {**a, "resolved": {"answer": ans if not isinstance(ans, str) else ans[:200], "text": txt,
                                         "by": by, "at": time.time()}}
            hit = True
        return self.update(card["id"], data={"actions": acts}) if hit else None

    def agent_name(self) -> str:
        prof = self.store.kv_get("profile", {}) or {}
        return (prof.get("agent_name") or "小秘").strip()

    def mark_read(self, seq: int) -> dict:
        r = {"seq": int(seq), "at": time.time()}
        self.store.kv_set("chat_read", r)
        return r

    # ------------------------------------------------------------------ models
    def llm(self, role: str = "chat"):
        if self.llm_factory:
            return self.llm_factory(role)
        s = self.sessions
        if getattr(s, "_custom_llm", None):
            return s._custom_llm()
        from llm_router import LLMRouter
        m = s.model_settings()
        main = m.get("model")
        if role == "chat":
            name = m.get("chat_model") or main
        else:   # classifier, summaries, memory extraction: the small model
            name = m.get("small_model") or m.get("subagent_model") or m.get("chat_model") or main
        back = main if name != main else m.get("fallback")
        from . import providers as _pv   # v3.9.33: chat_model / small_model ... on their own providers
        slot = next((k for k in ("chat_model", "small_model", "subagent_model") if m.get(k) == name and
                     (role == "chat") == (k == "chat_model")), "model")
        return _pv.router(getattr(s, "store", None) or self.store, s.secrets, [(name, slot), (back, "model" if back == main else "fallback")], None, "off",
                          role="chat" if role == "chat" else "small", m=m)

    async def _chat_llm(self, text: str):
        """v3.9.24 (2): the chat model for this turn; with 模型路由 on for chat, the tier's model / effort."""
        try:
            from . import autoroute
            if self.llm_factory or getattr(self.sessions, "_custom_llm", None) or not autoroute.on(self.store):
                return self.llm("chat")
            route = await autoroute.decide(self.store, text, self.llm("small"), for_chat=True)
            if not route or (not route.get("model") and (route.get("effort") or "off") == "off"):
                return self.llm("chat")
            from llm_router import LLMRouter
            m = self.sessions.model_settings()
            main = m.get("chat_model") or m.get("model")
            name = route.get("model") or main
            self.last_route = route
            eff = route.get("effort") if route.get("effort") != "off" else None
            from . import providers as _pv
            back = main if name != main else m.get("fallback")
            mslot = "chat_model" if main == m.get("chat_model") else "model"
            return _pv.router(self.store, self.sessions.secrets,
                              [(name, mslot if name == main else "", route.get("provider") or ""),
                               (back, mslot if back == main else "fallback")],
                              None, "on" if eff else "off", effort=eff, role="chat", m=m)
        except Exception as e:  # noqa: BLE001
            log.warning("chat route: %s", e)
            return self.llm("chat")

    # ------------------------------------------------------------------ context
    def _recent_rows(self, n: int = 400) -> list[dict]:
        rows = self.store._x("SELECT * FROM chat_messages WHERE conv=? ORDER BY seq DESC LIMIT ?", (CONV, n))
        return [_row(r) for r in reversed(rows)]

    def window(self, turns: int = CHAT_TURNS) -> list[dict]:
        """The last `turns` turns (a turn starts at a user message), oldest first."""
        rows = self._recent_rows()
        users, start = 0, 0
        for i in range(len(rows) - 1, -1, -1):
            if rows[i]["role"] == "user":
                users += 1
                if users >= turns:
                    start = i
                    break
        return rows[start:]

    @staticmethod
    def render(m: dict) -> Optional[str]:
        d, k = m.get("data") or {}, m["kind"]
        if k == "text":
            t = m.get("text") or ""
            if d.get("quote"):   # v3.9.57
                from .bots import quote_block
                t = quote_block(d["quote"]) + "\n\n" + t
            att = d.get("attachments") or []
            if att:
                t += "\n（附件：" + "、".join(a.get("name") or os.path.basename(a.get("vm_path") or "") for a in att) + "）"
            if d.get("offer_task"):
                t += f"\n（提议交给电脑：{d['offer_task']}）"
            return t
        if k == "task":
            t = f"［已交给电脑的任务「{d.get('title') or m.get('text')}」，状态：{STATUS_CN.get(d.get('status'), d.get('status'))}］"
            res = d.get("result") or {}
            if res.get("text"):
                names = "、".join(f["name"] for f in res.get("files") or [])
                t += "\n" + res["text"] + (f"（文件：{names}）" if names else "")
            for a in Chat.open_actions(m)[-1:]:
                t += f"\n［任务在{'请用户确认' if a.get('kind') == 'confirm' else '问用户'}：{str(a.get('question') or '')[:200]}］"
            return t
        if k == "task_result":
            names = "、".join(f["name"] for f in d.get("files") or [])
            return (m.get("text") or "") + (f"（文件：{names}）" if names else "")
        if k == "ask":
            return f"［任务在问用户：{(m.get('text') or '')[:200]}］"
        if k == "confirm":
            return f"［任务请用户确认：{(m.get('text') or '')[:200]}］"
        if k == "engine_permit":   # v3.9.68
            st = (d.get("resolved") or {}).get("text") or ("已过期" if d.get("stale") else "等用户选")
            return f"［引擎对话「{d.get('title') or ''}」被权限拦下，请用户确认：{(m.get('text') or '')[:200]}（{st}）］"
        return m.get("text") or None

    def summary(self) -> dict:
        return self.store.kv_get("chat_summary", {}) or {}

    def build_messages(self, query: str = "") -> list[dict]:
        win = self.window()
        start = win[0]["seq"] if win else 0
        summ = self.summary()
        upto = int(summ.get("upto") or 0)
        gap = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq>? AND seq<? ORDER BY seq DESC LIMIT 40",
                            (CONV, upto, start))
        tools = ["读网页（read_url）", "读附件/产物文件（read_file）", "查任务和例程的状态（task_status）", "SSH 远程执行（ssh_exec）"]
        if getattr(self, "engines", None) is not None and getattr(self.engines.bots, "sh", None) is not None:
            tools.append("本机电脑命令（local_shell）、读写本机文件（read_local_file / write_local_file）")
        if getattr(self, "search", None) is not None:
            tools.append("搜以前的聊天、任务和文件（session_search，用户说「上次/之前/那个…」时先搜）")
        if getattr(self.sessions, "automation", None) is not None:   # v4.0.0
            tools.append("建自动化（make_automation）：用户说「把刚才的签到设成每天自动」时，把跑通的任务变成自动化；"
                         "用户上传了脚本并说「每天 8 点运行这个脚本，自动签到」时，填 file=附件名、schedule=用户说的时间，"
                         "AIW 会开任务把脚本放到电脑上、试运行一次，跑通后定时运行。没说时间默认每天 08:00（北京时间）")
        if getattr(self, "_search_names", None):
            tools.insert(0, "联网搜索（web_search 有的话优先用它）" if "web_search" in self._search_names else "联网搜索")
        if getattr(self, "_doc_on", False):
            tools.append("问文档（doc_ask：用户发来的 PDF/Word/PPT/Excel/文本，问内容或总结时用；照片、扫描件、压缩包、模型文件不能用）")
        if getattr(self, "_image_on", False):
            tools.append("AI 生成图片（generate_image）、AI 改用户发来的图片（edit_image）——用户只是要一张图或改图时直接用它们，"
                         "不要交给电脑；生成后用一句话说明，图片会自动显示")
        if getattr(self, "_video_on", False):   # v4.0.38
            tools.append("AI 生成视频（generate_video：文生视频；用户发来 1-3 张图就是图生视频，填 images；发来一段视频并要求按它换人"
                         "或重做就填 video，保留原视频的动作和镜头）——不要交给电脑，也不用选技能；它在后台生成，约 2-5 分钟，"
                         "调用后告诉用户正在生成、好了会自动发到聊天里，不要说已经生成好")
        if getattr(self, "_ha_on", False):   # v3.9.94
            tools.append("控制家里 Home Assistant 的设备（ha_control）、查设备和温湿度状态（ha_devices）、看摄像头画面（ha_camera）")
        from agent_runtime import prompts as _prompts   # v3.9.24: the user's edited chat prompt, if any
        system = _prompts.fmt("chat", SYSTEM, name=self.agent_name(), now=time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600)),
                               tools="、".join(tools))
        if getattr(self, "_ha_on", False):
            from . import home_assistant as _ha
            system += "\n" + _ha.PROMPT
        prof = self.store.kv_get("profile", {}) or {}
        if prof.get("tone"):
            system += f"\n回复语气：{prof['tone']}。"
        # v3.9.14 prefix cache: the system prompt holds only what stays the same from turn to turn (instructions, the
        # frozen profile, the summary). The time and the memories picked for THIS question ride on the last user turn.
        facts = ""
        if self.memory:
            try:
                prof_block = self.memory.profile_block() if hasattr(self.memory, "profile_block") else ""
                if prof_block:
                    system += "\n\n" + prof_block
                facts = self.memory.facts_block(query) if hasattr(self.memory, "facts_block") \
                    else self.memory.prompt_block(query)
            except Exception as e:  # noqa: BLE001
                log.warning("memory block: %s", e)
        if summ.get("text"):
            system += "\n\n更早的聊天摘要：\n" + summ["text"]
        if gap:
            lines = []
            for r in reversed(gap):
                r = _row(r)
                t = self.render(r)
                if t:
                    lines.append(f"{'用户' if r['role'] == 'user' else '助理'}：{t[:200]}")
            system += "\n\n再早一点的聊天（摘要还没整理进去）：\n" + "\n".join(lines)
        msgs = [{"role": "system", "content": system}]
        for i, r in enumerate(win):
            t = self.render(r)
            if not t:
                continue
            if r["role"] == "user" and i < len(win) - 1:   # v4.0.40: what an earlier picture said stays in view
                try:
                    from . import chat_vision as _cv
                    for a in ((r.get("data") or {}).get("attachments") or [])[:_cv.MAX_IMAGES]:
                        if isinstance(a, dict) and _cv.is_image(a):
                            seen = (_cv.cache_get(self.store, a.get("artifact") or "")
                                    or _cv.cache_get(self.store, a.get("name") or ""))
                            if seen:
                                t += f"\n［图片 {a.get('name') or ''} 的内容］{seen[:1500]}"
                        elif isinstance(a, dict) and _cv.is_video(a):   # v4.0.41
                            v = _cv.video_cache_get(self.store, a.get("name") or "")
                            if v:
                                t += "\n" + _cv.video_block(a.get("name") or "", v)[:2000]
                except Exception as e:  # noqa: BLE001
                    log.info("picture history: %s", e)
            role = "user" if r["role"] == "user" else "assistant"
            if msgs[-1]["role"] == role and len(msgs) > 1:   # some gateways refuse two turns of one role in a row
                msgs[-1]["content"] += "\n\n" + t
            else:
                msgs.append({"role": role, "content": t})
        if msgs[-1]["role"] != "user" and query:
            msgs.append({"role": "user", "content": query})
        if msgs[-1]["role"] == "user":
            now = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600))
            bg = f"［背景，用户看不到：现在是 {now}（北京时间）。" + (f"\n{facts}" if facts else "") + "］"
            msgs[-1] = {**msgs[-1], "content": bg + "\n\n" + msgs[-1]["content"]}
        return msgs

    def recent_text(self, turns: int = 6) -> str:
        lines = []
        for r in self.window(turns)[:-1]:
            t = self.render(r)
            if t:
                lines.append(f"- {'用户' if r['role'] == 'user' else '助理'}：{t[:300]}")
        return ("EARLIER IN THE USER'S CHAT WITH THE ASSISTANT (oldest first; the request below came from it):\n"
                + "\n".join(lines)) if lines else ""

    async def compact(self, force: bool = False) -> bool:
        """Fold messages that left the verbatim window into the rolling summary (background, one at a time)."""
        if self._compacting:
            return False
        win = self.window()
        start = win[0]["seq"] if win else 0
        summ = self.summary()
        upto = int(summ.get("upto") or 0)
        gap = [_row(r) for r in self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq>? AND seq<? "
                                              "ORDER BY seq LIMIT 200", (CONV, upto, start))]
        if not gap or (len(gap) < COMPACT_MIN and not force):
            return False
        self._compacting = True
        try:
            convo = "\n".join(f"{'用户' if r['role'] == 'user' else '助理'}：{(self.render(r) or '')[:600]}" for r in gap)
            new = await asyncio.wait_for(self.llm("small").complete(
                __import__("agent_runtime.prompts", fromlist=["get"]).get("chat_summary", SUMMARY_PROMPT), f"已有摘要：\n{summ.get('text') or '（无）'}\n\n新的对话：\n{convo}", 1200), 120)
            new = re.sub(r"<think>.*?</think>", "", new or "", flags=re.S).strip()
            if not new:
                return False
            self.store.kv_set("chat_summary", {"text": new[:3000], "upto": gap[-1]["seq"], "updated_at": time.time()})
            return True
        except Exception as e:  # noqa: BLE001  the gap stays in the prompt until a later run succeeds
            log.warning("chat compaction failed: %s", e)
            return False
        finally:
            self._compacting = False

    # ------------------------------------------------------------------ routing
    async def classify(self, text: str, cands: Optional[list] = None, attachments: Optional[list] = None) -> dict:
        recent = "\n".join(f"{'用户' if r['role'] == 'user' else '助理'}：{(self.render(r) or '')[:160]}"
                           for r in self.window(3)[:-1])
        user = (f"最近的聊天：\n{recent}\n\n" if recent else "") + f"最新消息：{text[:1500]}"
        if attachments:
            user += "\n（这条消息带附件：" + "、".join(str(a.get("name") or "") for a in attachments[:10]) + "）"
        from agent_runtime import prompts as _prompts
        system = _prompts.get("chat_route", ROUTE_PROMPT)
        if cands:   # 3.8.5: the classifier may also say "this continues task n"
            system += ROUTE_TASKS.format(tasks="\n".join(
                f"{i + 1}: {STATUS_CN.get(c['run']['status'], c['run']['status'])} · {c['title']}" for i, c in enumerate(cands[:5])))
        try:
            out = await asyncio.wait_for(self.llm("small").complete(system, user, 200), 30)
            return parse_route(out)
        except Exception as e:  # noqa: BLE001  unsure (or no model) means chat
            log.warning("route failed: %s", e)
            return {"route": "chat", "title": "", "error": str(e)[:200]}

    # ------------------------------------------------------------------ the exchange
    async def send(self, text: str, attachments: Optional[list] = None, machine_id: Optional[str] = None,
                   mode: str = "auto", on_event: Optional[Callable[[str, Any], Awaitable[None]]] = None,
                   quote: Optional[dict] = None, machine_note: Optional[dict] = None) -> dict:
        async def say(kind: str, data):
            if on_event:
                try:
                    await on_event(kind, data)
                except Exception:  # noqa: BLE001
                    pass
        text = (text or "").strip()
        attachments = [a for a in (attachments or []) if isinstance(a, dict)][:10]
        async with self._lock:
            self._stop_next = False
            ud = {"attachments": attachments} if attachments else {}
            if quote:   # v3.9.57: the quoted message (and the turns around it) rides on this one, see render()
                ud["quote"] = quote
            user = self.add("user", "text", text, ud)
            await say("user", user)
            if self.memory:   # 记住… / 忘掉… act at once, no model reply needed
                try:
                    done = await self.memory.command(text, user["id"])
                except Exception as e:  # noqa: BLE001
                    done = None
                    log.warning("memory command: %s", e)
                if done:
                    m = self.add("assistant", "text", done, {"memory": True})
                    await say("route", {"route": "memory"})
                    await say("message", m)
                    return {"route": "memory", "user": user, "messages": [m]}
            if getattr(self, "review", None) is not None:   # v3.9.92: 别再提 X / 少推 X / 别再推荐 / 关掉每日回顾
                from . import review as _rv
                try:
                    done = _rv.prefs_command(self.store, text)
                except Exception as e:  # noqa: BLE001
                    done = None
                    log.warning("review prefs command: %s", e)
                if done:
                    m = self.add("assistant", "text", done, {"review_prefs": True})
                    await say("route", {"route": "review_prefs"})
                    await say("message", m)
                    return {"route": "review_prefs", "user": user, "messages": [m]}
            disp = getattr(self, "engines", None)   # v3.9.82: only 「@codex 修一下登录」 goes straight to the engine
            p = disp.parse(text) if disp is not None and mode == "auto" and not SKILL_RE.match(text) else None
            if p:
                await say("route", {"route": "engine"})
                try:
                    r = await disp.run(p, attachments, origin=user["id"])
                except Exception as e:  # noqa: BLE001  never silent
                    log.warning("engine dispatch: %s", e)
                    r = {"text": f"没能交给引擎：{str(e)[:200]}", "data": {"error": True}}
                m = self.add("assistant", "text", r["text"], r["data"])
                await say("message", m)
                self.background(self.after_exchange(user, [m]))
                return {"route": "engine", "user": user, "messages": [m]}
            imp = None
            if disp is not None and mode == "auto" and not SKILL_RE.match(text):
                from .bot_groups import implied_engine
                imp = implied_engine(text)
            if imp:   # v3.9.84: 「让 agy 改代码」 without @ — never do it ourselves; offer a one-tap hand-off to that engine
                m = self.engine_offer(imp, text, user)
                await say("route", {"route": "engine_offer"})
                await say("message", m)
                return {"route": "engine_offer", "user": user, "messages": [m]}
            from . import phone_target as _pt, machine_fallback as _mf
            if _pt.is_auto(machine_id) or _pt.is_phone(machine_id):
                if _pt.is_auto(machine_id) and (mode == "chat" or (mode == "auto" and self.phone_fast(text, attachments)) or SKILL_RE.match(text)):
                    machine_id = _pt.auto_fallback(machine_id)
                else:
                    _fb_mid = (_mf.configured_default(self.store, self.settings)
                               or (self.settings.machines[0].id if self.settings and self.settings.machines else None))
                    machine_id, _ = _pt.resolve_target(self.store, text, machine_id,
                                                       fallback_machine=_fb_mid, attachments=attachments)
            phone = _pt.is_phone(machine_id)   # v4.0.8: explicit or auto-detected 「我的 iPhone」 target
            # v4.0.31: still allow matching recent/running VM task follow-ups unless the user explicitly named iPhone/手机
            cands = self.recent_tasks() if mode == "auto" and not SKILL_RE.match(text) and not _pt.explicit_phone(text) else []
            if cands:   # 3.8.5: a follow-up about an earlier task goes to THAT task, never to a new one
                fu = await self.followup(text, attachments, user, cands)
                if fu is not None:
                    await say("route", {"route": fu["route"]})
                    for m in fu["messages"]:
                        await say("task" if m["kind"] == "task" else "message", m)
                    self.background(self.after_exchange(user, fu["messages"]))
                    return {"user": user, **fu}
            if mode in ("chat", "task"):
                route = {"route": mode, "title": ""}
            elif phone:   # a message with the iPhone picked is a task on the iPhone (chat mode still answers in chat)
                route = {"route": "task", "title": ""}
            elif SKILL_RE.match(text):   # a skill picked with "/" (or the + menu) runs on the computer, like the old skills menu
                route = {"route": "task", "title": "", "skill": True}
            elif wants_video_gen(text, attachments) and (self._image_cfg() or {}).get("video"):
                route = {"route": "chat", "title": "", "video": True}   # v4.0.38: the video model, right in the chat
            elif (wants_image_gen(text, attachments) or wants_image_edit(text, attachments)) and (self._image_cfg() or {}).get("chain"):
                route = {"route": "chat", "title": "", "image": True}   # v3.9.15: the image model, right in the chat
            elif mode == "auto" and self._script_automation(text, attachments):   # v4.0.0: 上传脚本 + 每天 8 点运行
                route = {"route": "task", "title": "", "script_automation": True}
            elif attachments_want_task(text, attachments):   # v3.9.3: shared files + "帮我转成…" go straight to the computer
                route = {"route": "task", "title": ""}
            elif not attachments and wants_travel(text):   # v3.9.40: 机票比价 / 订餐厅 need the computer's browser
                route = {"route": "task", "title": ""}
            elif mode == "auto" and not attachments and self._home_request(text):   # v3.9.94 智能家居: right here, no computer
                route = {"route": "chat", "title": "", "home": True}
            elif mode == "auto" and self.phone_fast(text, attachments):   # v3.9.28 手机快通道: no LLM router
                route = {"route": "task", "title": "", "fast": "device"}
            else:
                route = await self.classify(text, [c for c in cands if c["run"]["status"] not in ("succeeded",)] or cands,
                                            attachments)
            if route.get("route") == "continue":
                pool = [c for c in cands if c["run"]["status"] not in ("succeeded",)] or cands
                n = int(route.get("task") or 0)
                if 1 <= n <= len(pool):
                    msgs = await self.continue_card(pool[n - 1], text, attachments, user)
                else:
                    msgs = [self.pick_task_ask(pool, text, attachments)]
                await say("route", {"route": "continue"})
                for m in msgs:
                    await say("task" if m["kind"] == "task" else "message", m)
                self.background(self.after_exchange(user, msgs))
                return {"route": "continue", "user": user, "messages": msgs}
            await say("route", route)
            if route["route"] == "task" and route.get("script_automation"):
                msgs = await self.start_script_automation(text, attachments, user)
                for m in msgs:
                    await say("task" if m["kind"] == "task" else "message", m)
                out = {"route": "task", "user": user, "messages": msgs}
            elif route["route"] == "task":
                self.last_notice = None
                card = await self.start_task(text, route.get("title") or "", machine_id, attachments, origin=user["id"],
                                             fast=route.get("fast"), machine_note=machine_note)
                note, self.last_notice = self.last_notice, None
                if note:   # v3.9.3: "用了备用电脑" shows in the chat, before the card
                    await say("message", note)
                await say("task" if card["kind"] == "task" else "message", card)
                out = {"route": "task", "user": user, "messages": ([note] if note else []) + [card]}
            else:
                await say("status", {"text": "正在想…"})
                m = await self._reply_cancellable(text, say, attachments)
                await say("message", m)
                out = {"route": "chat", "user": user, "messages": [m]}
        self.background(self.after_exchange(user, out["messages"]))
        return out

    # ------------------------------------------------------------------ v4.0.40: pictures in the chat
    def _earlier_images(self) -> list:
        """The image attachments of the user's previous message (within 30 min), for 「看看这张图」 with none attached."""
        rows = [_row(x) for x in self.store._x("SELECT * FROM chat_messages WHERE conv=? ORDER BY seq DESC LIMIT 8",
                                                (CONV,))]
        users = [r for r in rows if r["role"] == "user"]
        for r in users[1:3]:   # users[0] is the message being answered
            if time.time() - float(r.get("created_at") or 0) > 1800:
                break
            att = (r.get("data") or {}).get("attachments") or []
            if att:
                return att
        return []

    async def _with_pictures(self, messages: list, text: str, attachments: Optional[list], llm):
        """(messages, fallback): the pictures and videos of this turn put in front of the chat model. A model that
        reads images gets them (a video as one time-labelled frame grid + its transcript) as image_url parts and
        fallback() gives the text-read version if the call fails; any other model gets the vision model's reading as
        text right away (fallback None). v4.0.40 pictures, v4.0.41 videos."""
        from . import chat_vision as _cv
        try:
            items = []
            for a in _cv.pick(attachments, text, self._earlier_images):
                p = _cv.local_of(a, self._allowed)
                b = _cv.jpeg_b64(p) if p else None
                if b:
                    items.append((a.get("name") or os.path.basename(p), p, b))
            vids = []   # (name, path, rec)
            for a in _cv.pick_videos(attachments, text, self._earlier_images):
                p = _cv.local_of(a, self._allowed)
                if p:
                    vids.append((a.get("name") or os.path.basename(p), p))
            if not items and not vids:
                return messages, None
            from agent_runtime.grounding import model_name as _mn

            eyes = None
            try:
                eyes = self.sessions._vision_llm() if self.sessions and hasattr(self.sessions, "_vision_llm") else None
            except Exception as e:  # noqa: BLE001
                log.warning("chat eyes: %s", e)
            direct = eyes is None or _cv.main_sees(self.store, _mn(llm))
            secrets = getattr(self.sessions, "secrets", None)

            recs = []
            for name, p in vids:
                cached = _cv.video_cache_get(self.store, name) or _cv.video_cache_get(self.store, p) or {}
                need_frames = direct or not cached.get("visual")
                if need_frames or "transcript" not in cached:
                    rec = await _cv.digest_video(self.store, secrets, p, want_asr="transcript" not in cached)
                    if not rec.get("error"):
                        for k in ("transcript", "visual"):
                            if k in cached and not rec.get(k):
                                rec[k] = cached[k]
                else:
                    rec = dict(cached)
                recs.append((name, p, rec))

            async def video_text_blocks(read_now: bool) -> list[str]:
                out = []
                for name, p, rec in recs:
                    r = dict(rec)
                    if read_now and not r.get("visual") and r.get("sheet"):
                        r["visual"] = await _cv.read_sheet(eyes, r["sheet"], text)
                    if not r.get("error"):
                        _cv.video_cache_put(self.store, [name, p], r)
                    out.append(_cv.video_block(name, r))
                return out

            async def as_text():
                blocks = []
                if items:
                    blocks.append(await _cv.read_all(self.store, eyes, items, text))
                blocks += await video_text_blocks(True)
                return _cv.with_text(messages, "\n\n".join(b for b in blocks if b))

            if direct:
                sheets = []
                vblocks = []
                for name, p, rec in recs:
                    r = dict(rec)
                    if r.get("sheet"):
                        sheets.append(r["sheet"])
                        r["sheet_sent"] = True
                    if not r.get("error"):
                        _cv.video_cache_put(self.store, [name, p], r)
                    vblocks.append(_cv.video_block(name, r))
                msgs = _cv.with_text(messages, "\n\n".join(vblocks)) if vblocks else messages
                imgs = [b for _, _, b in items] + sheets
                return (_cv.with_images(msgs, imgs) if imgs else msgs), as_text
            return await as_text(), None
        except Exception as e:  # noqa: BLE001  never lose the reply over a picture
            log.warning("chat pictures: %s", e)
            return messages, None

    async def _reply_cancellable(self, text: str, say, attachments: Optional[list] = None) -> dict:
        """The reply runs as its own task so 停止 (POST /api/chat/cancel) can end it; what streamed so far is kept."""
        shown: list[str] = []
        if self._stop_next:
            self._stop_next = False
            return self.add("assistant", "text", "（已停止，这次没有回复）", {"stopped": True})

        async def delta(p):
            shown.append(p)
            await say("delta", {"text": p})

        async def status(t):
            await say("status", {"text": t})
        job = asyncio.get_running_loop().create_task(self.reply(text, delta, status, attachments))
        self._reply_job = job
        try:
            return await job
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if me is not None and me.cancelling():   # the request itself is going away: let it
                raise
            body = "".join(shown).strip()
            return self.add("assistant", "text", (body + "\n\n（已停止）") if body else "（已停止，这次没有回复）",
                            {"stopped": True})
        finally:
            self._reply_job = None

    def cancel(self) -> bool:
        """Stop the chat reply being written. False when nothing is being written (a task is stopped from its card)."""
        job = self._reply_job
        if job is not None and not job.done():
            job.cancel()
            return True
        if self._lock.locked():      # still routing: the reply will not start (a task that already started is stopped from its card)
            self._stop_next = True
            return True
        return False

    def background(self, coro):
        job = asyncio.get_running_loop().create_task(coro)
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return job

    async def after_exchange(self, user: dict, replies: list[dict]):
        await self.compact()
        if self.memory:
            try:
                await self.memory.learn(user, replies)
            except Exception as e:  # noqa: BLE001
                log.warning("memory learn: %s", e)
        if getattr(self, "worklog", None) is not None:   # v3.9.92 每日回顾: what was said / promised in this exchange
            try:
                await self.worklog.record_chat(user, replies)
            except Exception as e:  # noqa: BLE001
                log.warning("worklog chat: %s", e)

    def _chat_engine(self) -> str:
        """Optional engine (e.g. codebuddy / agy / claude / codex / grok / muse / cue) taking over main chat."""
        try:
            m = self.sessions.model_settings() if hasattr(self.sessions, "model_settings") else (self.store.kv_get("models", {}) or {})
        except Exception:  # noqa: BLE001
            m = self.store.kv_get("models", {}) or {}
        eng = str((m or {}).get("chat_engine") or "").strip().lower()
        disp = getattr(self, "engines", None)
        if eng and disp is not None and eng in getattr(disp.bots, "engines", {}):
            return eng
        return ""

    async def _reply_via_engine(self, bot: str, text: str, on_delta=None, on_status=None,
                                attachments: Optional[list] = None) -> Optional[dict]:
        """Run main chat reply through the selected engine's persistent session; return None to fall back to API model."""
        from . import bots as _B
        bots = self.engines.bots
        title = (_B.ENGINES.get(bot) or {}).get("title") or bot
        if on_status:
            try:
                await on_status(f"{title} 正在处理…")
            except Exception:  # noqa: BLE001
                pass
        rows = self.store._x("SELECT id FROM bot_convs WHERE bot=? AND kind='main_chat' ORDER BY created_at LIMIT 1", (bot,))
        if rows:
            cid = rows[0]["id"]
            c = bots.conv(cid)
            first_turn = not bool((c or {}).get("session"))
        else:
            cfg = bots.engine_cfg(bot)
            c = bots.create(bot, f"主聊天（{title}）", cfg["workdir"] or f"~/workspace/{bot}-chat/main", cfg["machine_id"])
            cid = c["id"]
            self.store._x("UPDATE bot_convs SET kind='main_chat' WHERE id=?", (cid,))
            first_turn = True

        parts: list[str] = []
        now = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600))
        if first_turn:
            head = (
                f"你是「{self.agent_name()}」，用户的私人助理（现在由 {title} 接管主聊天）。\n"
                "说话简洁口语，简体中文，直接给结果。能用本机读写文件和命令直接完成的就直接做完并汇报；"
                "需要图形界面操作（如 Photoshop/PS、专业画图、浏览器登录下单、剪视频）或长任务时，"
                "先简短说明做法，并在回复最后单独一行写：[[交给电脑:一句话说清要电脑做什么]]。"
            )
            if self.memory:
                try:
                    pb = self.memory.profile_block() if hasattr(self.memory, "profile_block") else ""
                    if pb:
                        head += "\n\n" + pb
                except Exception:  # noqa: BLE001
                    pass
            summ = (self.summary() or {}).get("text") or ""
            if summ:
                head += "\n\n更早的聊天摘要：\n" + summ
            parts.append(head)
        bg_lines = [f"现在是 {now}（北京时间）。"]
        if self.memory:
            try:
                fb = self.memory.facts_block(text) if hasattr(self.memory, "facts_block") else self.memory.prompt_block(text)
                if fb:
                    bg_lines.append(fb)
            except Exception:  # noqa: BLE001
                pass
        parts.append("［背景：" + "\n".join(bg_lines) + "］")
        if attachments:
            fb = _B.files_block([a for a in attachments if isinstance(a, dict)])
            if fb:
                parts.append(fb)
        try:   # v4.0.40: an engine is told what the pictures say too (it may not open image files itself)
            from . import chat_vision as _cv
            pics = []
            for a in _cv.pick(attachments, text, self._earlier_images):
                p = _cv.local_of(a, self._allowed)
                b = _cv.jpeg_b64(p) if p else None
                if b:
                    pics.append((a.get("name") or os.path.basename(p), p, b))
            eyes = self.sessions._vision_llm() if pics and hasattr(self.sessions, "_vision_llm") else None
            if pics and eyes is not None:
                parts.append(await _cv.read_all(self.store, eyes, pics, text))
        except Exception as e:  # noqa: BLE001
            log.warning("engine pictures: %s", e)
        parts.append(text)
        prompt = "\n\n".join(p for p in parts if p)
        try:
            res = await bots._turn(cid, prompt)
        except Exception as e:  # noqa: BLE001
            log.warning("chat_engine %s failed, falling back to API model: %s", bot, e)
            return None
        st = (res or {}).get("status")
        raw = str((res or {}).get("text") or "").strip()
        if st in ("error", "failed") or not raw:
            log.warning("chat_engine %s status=%s, falling back to API model", bot, st)
            return None
        flt = OfferFilter()
        flt.feed(raw)
        vis, off = flt.finish()
        body = (vis or raw).strip()
        if on_delta and body:
            try:
                await on_delta(body)
            except Exception:  # noqa: BLE001
                pass
        data: dict = {"engine": bot}
        if off:
            data["offer_task"] = off
            if attachments:
                data["offer_attachments"] = attachments[:10]
        return self.add("assistant", "text", body, data)

    async def reply(self, text: str, on_delta=None, on_status=None, attachments: Optional[list] = None) -> dict:
        self._made_files = []   # v3.9.15: pictures generate_image / edit_image made in this reply
        self._cur_att = list(attachments or [])   # v4.0.38: generate_video falls back to the pictures / clip just sent
        chat_eng = self._chat_engine()
        if chat_eng and self._home_request(text):   # v3.9.94: an engine has no Home Assistant tools
            chat_eng = None
        if chat_eng:
            eng_reply = await self._reply_via_engine(chat_eng, text, on_delta=on_delta, on_status=on_status, attachments=attachments)
            if eng_reply is not None:
                return eng_reply
        tools = await self.tools()
        if self.memory and hasattr(self.memory, "prepare"):   # embeds the question when an embedding model is set
            try:
                await self.memory.prepare(text)
            except Exception as e:  # noqa: BLE001
                log.warning("memory prepare: %s", e)
        messages = self.build_messages(text)
        schemas = [t[0] for t in tools.values()]
        parts, offer = [], None
        try:
            llm = await self._chat_llm(text)
            messages, pic_fallback = await self._with_pictures(messages, text, attachments, llm)
            for rnd in range(TOOL_ROUNDS + 1):
                flt = OfferFilter()

                async def cb(piece, _f=flt):
                    vis = _f.feed(piece)
                    if vis and on_delta:
                        await on_delta(vis)
                try:
                    r = await llm.chat(messages, schemas if (schemas and rnd < TOOL_ROUNDS) else None, 1500, cb)
                except Exception as e:  # noqa: BLE001  v4.0.40: a gateway that refuses image parts gets the text read
                    if rnd != 0 or pic_fallback is None:
                        raise
                    log.warning("chat with pictures failed, retrying with the vision model's text: %s", e)
                    messages, pic_fallback = await pic_fallback(), None
                    flt = OfferFilter()
                    r = await llm.chat(messages, schemas if (schemas and rnd < TOOL_ROUNDS) else None, 1500,
                                       lambda piece, _f=flt: cb(piece, _f))
                if not flt.raw:   # the provider gave the answer without calling back
                    flt.feed(r.get("content") or "")
                vis, off = flt.finish()
                if vis:
                    parts.append(vis)
                offer = off or offer
                calls = r.get("tool_calls") or []
                if not calls:
                    break
                messages.append({"role": "assistant", "content": r.get("content") or "", "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": json.dumps(c.get("args") or {}, ensure_ascii=False)}}
                    for c in calls]})
                for c in calls:
                    if on_status:
                        try:
                            await on_status(self.tool_status(c["name"]))
                        except Exception:  # noqa: BLE001
                            pass
                    res = await self.run_tool(tools, c["name"], c.get("args") or {})
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": res[:6000]})
            body = "\n\n".join(p for p in parts if p).strip()
            if self._made_files or getattr(self, "_video_started", False):   # made here: no 交给电脑去做 under it
                offer = None
            self._video_started = False
            if not body and offer:
                body = "这件事需要在电脑上动手，我可以交给电脑去做。"
            if not body:
                body = "嗯，我在。"
            data = {"offer_task": offer} if offer else {}
            if self._made_files:
                data["files"] = files_of(self._made_files)
                if not body or body == "嗯，我在。":
                    body = "好了。"
            if offer and attachments:   # v3.9.3: 交给电脑去做 carries the files the user sent with the request
                data["offer_attachments"] = attachments[:10]
            return self.add("assistant", "text", body, data)
        except Exception as e:  # noqa: BLE001  never silent: say what went wrong and offer the computer instead
            log.warning("chat reply failed: %s", e)
            return self.add("assistant", "text", f"抱歉，模型这次没有回应（{type(e).__name__}: {str(e)[:120]}）。"
                            "可以稍后再发一次，或者点下面的按钮交给电脑去做。", {"error": True, "offer_task": text[:500],
                                                                  **({"offer_attachments": attachments[:10]} if attachments else {})})

    # ------------------------------------------------------------------ tools for the chat
    async def tools(self) -> dict:
        out = {
            "read_url": ({"name": "read_url", "description": "读取一个网页（http/https）的正文文字",
                          "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
                         self._read_url),
            "read_file": ({"name": "read_file", "description": "读取用户上传的文件或任务产出的文件（给路径或文件名）",
                           "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
                          self._read_file),
            "task_status": ({"name": "task_status", "description": "查看用户的任务（最近、正在运行、失败的）和例程（定时任务）的状态",
                             "parameters": {"type": "object", "properties": {
                                 "query": {"type": "string", "description": "按任务内容筛选，可留空"},
                                 "task_id": {"type": "string"}}}},
                            self._task_status),
        }
        try:   # v4.0.0: 把跑通的任务变成自动化 (自动签到) right from the main chat
            au = getattr(self.sessions, "automation", None)
            if au is not None:
                out["make_automation"] = au.chat_tool()
        except Exception as e:  # noqa: BLE001
            log.debug("chat make_automation unavailable: %s", e)
        try:   # direct SSH / remote_hosts tools right in main chat (小秘)
            from . import remote_hosts as _rh, ssh_exec as _sx
            if self.secrets and _rh.hosts(self.store):
                out["remote_exec"] = _rh.tool(self.store, self.secrets)
            if not hasattr(self, "_ssh_pool") or self._ssh_pool is None:
                self._ssh_pool = _sx.SSHPool()
            hcreds = [{"key": f"remote_host_{h['id']}", "host": h["host"], "user": h.get("user") or "root"}
                      for h in _rh.hosts(self.store)]
            out["ssh_exec"] = _sx.tool(self.store, self.secrets, self._ssh_pool, hcreds)
        except Exception as e:  # noqa: BLE001
            log.debug("chat ssh_exec unavailable: %s", e)
        _icfg = self._image_cfg() or {}
        self._image_on = bool(_icfg.get("chain") or _icfg.get("model"))
        if self._image_on:   # v3.9.15: pictures made right in the chat (default endpoint, the other as fallback)
            out["generate_image"] = ({"name": "generate_image", "description": "用 AI 生图模型按文字生成新图片（插画、海报、头像、"
                                      "壁纸、产品图、概念图）。生成的图片会直接显示给用户",
                                      "parameters": {"type": "object", "properties": {
                                          "prompt": {"type": "string", "description": "画面内容、风格、构图、颜色，图里要出现的文字放引号里"},
                                          "size": {"type": "string", "description": "1024x1024（方）、1536x1024（横）、1024x1536（竖）或 auto"},
                                          "n": {"type": "integer", "description": "张数 1-4，默认 1"}},
                                          "required": ["prompt"]}}, self._gen_image)
            out["edit_image"] = ({"name": "edit_image", "description": "用 AI 改图模型修改用户发来的图片（换背景、去掉/加上东西、"
                                  "换颜色材质、换风格）。改好的图片会直接显示给用户",
                                  "parameters": {"type": "object", "properties": {
                                      "path": {"type": "string", "description": "要改的图片：附件的文件名或路径"},
                                      "prompt": {"type": "string", "description": "只写要改什么，其余保持不变"}},
                                      "required": ["path", "prompt"]}}, self._edit_image)
        self._video_on = bool((_icfg or {}).get("video"))
        if self._video_on:   # v4.0.38 文生视频 / 图生视频 / 参考视频, in the background
            out["generate_video"] = ({"name": "generate_video", "description": "用 AI 生视频模型生成一段 3-15 秒的视频（文生视频、"
                                      "图生视频；给 video 时按参考视频换人/重做，最长 10 秒）。在后台生成，好了自动发给用户",
                                      "parameters": {"type": "object", "properties": {
                                          "prompt": {"type": "string", "description": "画面、人物、动作、镜头、风格；有参考图时用 参考图1/2/3 指代"},
                                          "seconds": {"type": "integer", "description": "时长 3-15 秒，默认 8；有参考视频时最多 10"},
                                          "orientation": {"type": "string", "description": "portrait（竖屏，默认）或 landscape（横屏）"},
                                          "images": {"type": "array", "items": {"type": "string"},
                                                     "description": "参考图：附件的文件名，最多 3 张，按 参考图1/2/3 的顺序"},
                                          "video": {"type": "string", "description": "参考视频：附件的文件名（要按它换人或重做时）"}},
                                          "required": ["prompt"]}}, self._gen_video)
        disp = getattr(self, "engines", None)
        if disp is not None and getattr(disp.bots, "sh", None) is not None:
            import base64 as _b64
            import shlex as _shlex
            _DANGEROUS_SHELL_RE = re.compile(
                r"(?:\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\$HOME|\*)(?:\s|$)|\bmkfs\b|\bdd\s+if=|"
                r"\bshutdown\b|\breboot\b|\bpoweroff\b|\bgit\s+push\b[^\n]*--force|\bgit\s+reset\s+--hard\b)",
                re.I,
            )

            async def _local_shell(a, _d=disp):
                cmd = str(a.get("command") or "").strip()
                wd = str(a.get("workdir") or "").strip()
                if not cmd:
                    return "需要 command 参数"
                if _DANGEROUS_SHELL_RE.search(cmd):
                    return f"已拦截高危命令（禁止强制删除根目录、强推或关机）：{cmd}"
                mid = _d.bots.default_machine()
                if not mid:
                    return "当前没有可用的电脑"
                full = f"cd {_shlex.quote(os.path.expanduser(wd) if wd.startswith('~') else wd)} && {cmd}" if wd else cmd
                if wd.startswith("~/"):
                    full = f'cd "$HOME/"{_shlex.quote(wd[2:])} && {cmd}'
                elif wd == "~":
                    full = f'cd "$HOME" && {cmd}'
                out = await _d.bots.sh(mid, full, 45)
                return (out or "(无输出)")[:8000]

            async def _read_local_file(a, _d=disp):
                path = str(a.get("path") or "").strip()
                if not path:
                    return "需要 path 参数"
                start = max(1, int(a.get("start_line") or 1))
                max_lines = max(1, min(int(a.get("max_lines") or 200), 400))
                mid = _d.bots.default_machine()
                if not mid:
                    return "当前没有可用的电脑"
                py = (
                    "import os, sys; p = os.path.expanduser(sys.argv[1]); s = int(sys.argv[2]); n = int(sys.argv[3])\n"
                    "if not os.path.isfile(p): print('文件不存在：' + p); sys.exit(0)\n"
                    "with open(p, 'r', encoding='utf-8', errors='replace') as f:\n"
                    "    lines = f.readlines()\n"
                    "tot = len(lines); chunk = lines[s-1:s-1+n]\n"
                    "print(f'[{p} 共 {tot} 行，显示 {s}-{s+len(chunk)-1}]')\n"
                    "for i, ln in enumerate(chunk, s): print(f'{i}: {ln}', end='')\n"
                )
                cmd = f"python3 -c {_shlex.quote(py)} {_shlex.quote(path)} {start} {max_lines}"
                out = await _d.bots.sh(mid, cmd, 25)
                return (out or "(空文件)")[:12000]

            async def _write_local_file(a, _d=disp):
                path = str(a.get("path") or "").strip()
                content = a.get("content")
                append = bool(a.get("append"))
                if not path or content is None:
                    return "需要 path 和 content 参数"
                mid = _d.bots.default_machine()
                if not mid:
                    return "当前没有可用的电脑"
                b64 = _b64.b64encode(str(content).encode("utf-8")).decode("ascii")
                py = (
                    "import base64, os, sys; p = os.path.expanduser(sys.argv[1]); mode = sys.argv[2]\n"
                    "data = base64.b64decode(sys.stdin.read().strip())\n"
                    "d = os.path.dirname(os.path.abspath(p))\n"
                    "if d: os.makedirs(d, exist_ok=True)\n"
                    "with open(p, mode) as f: f.write(data)\n"
                    "print(f'已写入 {p}（{len(data)} 字节）')\n"
                )
                cmd = f"printf '%s' {_shlex.quote(b64)} | python3 -c {_shlex.quote(py)} {_shlex.quote(path)} {'ab' if append else 'wb'}"
                out = await _d.bots.sh(mid, cmd, 25)
                return (out or f"已写入 {path}")[:2000]

            out["local_shell"] = ({"name": "local_shell", "description": "在用户本机电脑上执行 shell 命令（查目录、git、docker、日志、跑脚本等，45 秒超时；禁止高危删除/强推）",
                                   "parameters": {"type": "object", "properties": {
                                       "command": {"type": "string", "description": "要执行的 shell 命令"},
                                       "workdir": {"type": "string", "description": "可选工作目录，如 ~/workspace/demo"}},
                                       "required": ["command"]}}, _local_shell)
            out["read_local_file"] = ({"name": "read_local_file", "description": "直接读取用户本机电脑上的文本文件内容（支持 ~/ 路径和行号分页）",
                                       "parameters": {"type": "object", "properties": {
                                           "path": {"type": "string", "description": "本机文件路径，如 ~/workspace/notes.md"},
                                           "start_line": {"type": "integer", "description": "起始行号，默认 1"},
                                           "max_lines": {"type": "integer", "description": "最多读取行数，默认 200"}},
                                           "required": ["path"]}}, _read_local_file)
            out["write_local_file"] = ({"name": "write_local_file", "description": "直接在本机电脑上创建、覆盖或追加写入文本文件（写笔记、改配置、写脚本等）",
                                        "parameters": {"type": "object", "properties": {
                                            "path": {"type": "string", "description": "本机文件路径，如 ~/workspace/todo.md"},
                                            "content": {"type": "string", "description": "要写入的文本内容"},
                                            "append": {"type": "boolean", "description": "true 为追加，默认 false 覆盖"}},
                                            "required": ["path", "content"]}}, _write_local_file)
        if disp is not None:   # v3.9.61: hand coding work to an engine on the computer (agy, Codex, Claude Code, …)
            async def _engine_task(a, _d=disp):
                bots = [str(x).lower() for x in (a.get("engines") or []) if str(x).lower() in
                        ("agy", "codex", "claude", "codebuddy", "grok", "muse", "cue")]
                task = str(a.get("task") or "").strip()
                conv = str(a.get("conv") or "").strip()
                mode = str(a.get("mode") or "").strip().lower()
                if a.get("dm"):
                    mode = "chat"
                if not mode:   # v3.9.81: one engine, nothing else said: its own chat; several: a group task
                    mode = "continue" if conv else ("new" if len(bots) != 1 else "chat")
                if not conv and mode == "continue":   # v3.9.81: find the task to carry on (「把 ldok 增加导出功能」)
                    q = str(a.get("find") or "").strip() or task
                    rows = [r for r in _d.bots.find_convs(q, bots[0] if len(bots) == 1 else "", 12)
                            if not r.get("group") and (_d.bots.conv(r["id"]) or {}).get("kind") != "dm"]
                    words = [w.lower() for w in re.split(r"[\s,，。、;；:：]+", q) if w]
                    named = [r for r in rows if words and all(w in (r["title"] + " " + r["workdir"]).lower() for w in words)]
                    pick = named if named else rows
                    if not pick:   # the words of a whole sentence rarely all match: the task its title or folder names
                        hit = next((t for t in (_d.named_task(b, q) for b in (bots or list(_d.bots.engines))) if t), None)
                        pick = [{"id": hit["id"]}] if hit else []
                    if not pick:
                        return (f"没找到和「{q}」相关的任务。告诉用户没找到，问要不要新建任务"
                                "（再调用 engine_task，mode=new）")
                    if len(pick) > 1 and not (named and len(named) == 1):
                        return ("找到几个可能的任务，问用户是哪一个（再调用 engine_task 带 conv）：\n"
                                + "\n".join(f"- {r['id']} {r['bot']}「{r['title']}」{r['workdir']}" for r in pick[:6]))
                    conv = pick[0]["id"]
                if conv:   # v3.9.64: carry on in a conversation engine_convs found
                    c = _d.bots.conv(conv)
                    if not c:
                        return f"没有这个引擎对话：{conv}，先用 engine_convs 找"
                    bots = [c["bot"]]
                if not bots or not task:
                    return "需要 engines（或 conv）和 task"
                if mode == "chat" and len(bots) > 1:
                    return "单聊只能对一个引擎；几个引擎一起做就用 mode=new 建群聊任务"
                wd = "" if conv else str(a.get("workdir") or "").strip()
                r = await _d.run({"bots": bots, "task": task, "workdir": wd, "manage": bool(a.get("manage")),
                                  "cont": False, "conv": conv, "mode": mode}, origin="chat")
                return r["text"]

            async def _engine_convs(a, _d=disp):
                from . import bots as _B
                cid = str(a.get("conv") or "").strip()
                if cid:   # one conversation: its latest turns
                    c = _d.bots.conv(cid)
                    if not c:
                        return f"没有这个引擎对话：{cid}"
                    n = max(2, min(int(a.get("turns") or 8), 30))
                    ms = _d.bots.messages(cid, limit=n)
                    eng = _B.ENGINES.get(c["bot"], {}).get("title", c["bot"])
                    self.note_engine_focus(c)   # v3.9.85: 「让 agy 按方案改」 then goes to THIS task
                    head = (f"{eng} 对话「{c['title']}」id={cid} 文件夹={c['workdir']}"
                            f"{' · 管家接管中' if c.get('takeover') else ''}{' · 正在回复' if _d.bots.busy(cid) else ''}")
                    body = "\n\n".join(f"[{_B.who(m['role'], eng)}] {_B.clip(m['text'], 1500)}" for m in ms)
                    return head + "\n\n" + (body or "（还没有消息）")
                eng = str(a.get("engine") or "").strip().lower()
                rows = _d.bots.find_convs(str(a.get("query") or ""), eng if eng in _B.ENGINES else "",
                                          int(a.get("limit") or 8))
                if not rows:
                    return "引擎里没有找到相关的对话"
                if len(rows) == 1 or (str(a.get("query") or "").strip() and rows):   # the best match is what we're on
                    c0 = _d.bots.conv(rows[0].get("id") or "")
                    if c0:
                        self.note_engine_focus(c0)
                return json.dumps(rows, ensure_ascii=False)
            async def _engine_config(a, _d=disp):   # v3.9.81: 「把 agy 默认模型设成 3.8 flash」
                from . import bots as _B
                b = str(a.get("engine") or "").strip().lower()
                if b not in _B.ENGINES:
                    return "engine 要是 agy / codex / claude / codebuddy / grok / muse / cue 之一"
                title = _B.ENGINES[b].get("title", b)
                want = str(a.get("model") or "").strip()
                kw = {}
                if want:
                    norm = lambda x: re.sub(r"[\s._\-·()（）]+", "", str(x).lower())
                    try:
                        mid = _d.bots.engine_cfg(b).get("machine_id") or _d.bots.default_machine()
                        groups = (await _d.bots.models(b, mid)).get("groups") or []
                    except Exception as e:  # noqa: BLE001
                        groups, err = [], str(e)
                    else:
                        err = ""
                    if want.lower() in ("默认", "default", "清空", "none"):
                        kw["model"] = ""
                    else:
                        w = norm(want)
                        exact = [g for g in groups if w in (norm(g.get("id")), norm(g.get("label")))]
                        part = exact or [g for g in groups if w and (w in norm(g.get("id")) or w in norm(g.get("label")))]
                        if len(part) == 1:
                            kw["model"] = part[0]["id"]
                            want = part[0].get("label") or part[0]["id"]
                        elif part:
                            return (f"{title} 有几个模型都像「{want}」，问用户要哪个：\n"
                                    + "\n".join(f"- {g.get('label') or g['id']}（{g['id']}）" for g in part[:8]))
                        elif groups:
                            return (f"{title} 的模型里没有「{want}」。能用的：\n"
                                    + "\n".join(f"- {g.get('label') or g['id']}（{g['id']}）" for g in groups[:15]))
                        elif re.fullmatch(r"[\w.:/@-]{1,80}", want):
                            kw["model"] = want   # the engine gave no list: take the name as said
                        else:
                            return f"读不到 {title} 的模型列表（{err or '空'}），请给出准确的模型名"
                for k in ("effort", "workdir"):
                    if a.get(k) is not None and str(a.get(k)).strip() != "":
                        v = str(a.get(k)).strip()
                        kw[k] = "" if v in ("默认", "default") else v
                if not kw:
                    cfg = _d.bots.engine_cfg(b)
                    return (f"{title} 现在的默认：模型 {cfg.get('model') or '引擎自己的默认'}，强度 {cfg.get('effort') or '默认'}，"
                            f"单聊文件夹 {cfg.get('workdir') or '~/workspace/' + b + '-chat/main'}")
                try:
                    cfg = _d.bots.set_engine_cfg(b, **kw)
                except ValueError as e:
                    return f"没改成：{e}"
                return (f"好了，{title} 的默认模型 {('「' + want + '」') if kw.get('model') else (cfg.get('model') or '引擎自己的默认')}，"
                        f"强度 {cfg.get('effort') or '默认'}。单聊和任务都用它（单独选过模型的任务除外）")
            out["engine_config"] = ({"name": "engine_config", "description": "看或改某个引擎的默认设置：默认模型、强度、单聊的工作文件夹。"
                                     "用户说“把 agy 默认模型设成 3.8 flash”“codex 强度调高”“agy 现在用什么模型”时用。"
                                     "model 照用户的说法填，会自动对上引擎的模型列表；不填任何设置就是查看",
                                     "parameters": {"type": "object", "properties": {
                                         "engine": {"type": "string", "description": "agy / codex / claude / codebuddy / grok / muse / cue"},
                                         "model": {"type": "string", "description": "模型名，照用户说的；“默认”表示清掉"},
                                         "effort": {"type": "string", "description": "minimal / low / medium / high / xhigh / max，或“默认”"},
                                         "workdir": {"type": "string", "description": "单聊的工作文件夹（~/workspace/…）"}},
                                         "required": ["engine"]}}, _engine_config)
            async def _engine_status(a, _d=disp):   # v3.9.80: what every engine and group is doing now
                from . import bots as _B
                ov = _d.bots.overview()
                lines = []
                for b, v in ov["engines"].items():
                    e = _B.ENGINES.get(b, {})
                    if not e.get("available"):
                        continue
                    lines.append(f"{e.get('title', b)}（{b}）：{'正在做 ' + str(v['busy']) + ' 件' if v['busy'] else '空闲'}，共 {v['convs']} 个对话")
                run = [f"- {_B.ENGINES.get(r['bot'], {}).get('title', r['bot'])}「{r['title']}」id={r['id']}"
                       f"{'（单聊）' if r['kind'] == 'dm' else ''}{'（群 ' + r['group'] + '）' if r['group'] else ''}：{r['last']}"
                       for r in ov["running"]]
                grp = []
                for g in _d.groups.groups()[:8]:
                    q = g.get("queue") or []
                    st = {"idle": "空闲", "working": "进行中", "fixing": "修冲突", "merging": "合并中"}.get(g["status"], g["status"])
                    who = "、".join(g.get("pending") or [])
                    grp.append(f"- 群「{g['title']}」id={g['id']}：{st}" + (f"，在等 {who}" if who else "")
                               + (f"，还有 {len(q)} 步" if q else "")
                               + (f"；最后：{(g.get('last') or {}).get('text', '')}" if g.get("last") else ""))
                return ("引擎：\n" + "\n".join(lines) + "\n\n正在跑的对话：\n" + ("\n".join(run) or "（没有）")
                        + "\n\n群聊：\n" + ("\n".join(grp) or "（没有）"))
            out["engine_status"] = ({"name": "engine_status", "description": "看所有引擎和群聊现在的状态：哪个引擎空闲、"
                                     "正在做什么、群聊进行到哪一步、在等谁。用户问“任务进度”“agy 在干嘛”“群里做到哪了”时用；"
                                     "要看某个对话的具体内容再用 engine_convs",
                                     "parameters": {"type": "object", "properties": {}}}, _engine_status)
            out["engine_convs"] = ({"name": "engine_convs", "description": "查编程引擎和云端引擎（agy、codex、claude、codebuddy、grok、muse、cue）"
                                    "的对话记录：给 query 按标题、文件夹和内容搜，返回对话列表（id、引擎、标题、匹配片段、最后一条）；"
                                    "给 conv 读这个对话最近几轮。用户提到引擎里已有的对话或任务（如「agy 的 ldok 后端对接」）时先用它找，"
                                    "只查不下指令：用户想让引擎做事，要在消息开头 @ 引擎（如「@agy 继续 ldok 任务」）",
                                    "parameters": {"type": "object", "properties": {
                                        "query": {"type": "string", "description": "关键词，空格分开，都要匹配"},
                                        "engine": {"type": "string", "description": "只看某个引擎：agy / codex / claude / codebuddy / grok / muse / cue"},
                                        "conv": {"type": "string", "description": "对话 id（bc-…），读它最近几轮"},
                                        "turns": {"type": "integer", "description": "读几条，默认 8"},
                                        "limit": {"type": "integer", "description": "最多几个对话，默认 8"}}}}, _engine_convs)
            # v3.9.82: only a message that starts with @引擎 talks to an engine (Chat.send -> Dispatch); without it
            # the main chat just answers and reads progress, so engine_task is no longer offered to the model.
            self._engine_task = _engine_task
        self._ha_on = False
        try:   # v3.9.94: Home Assistant devices right in the chat (设置 › 智能家居)
            from . import home_assistant as _ha
            if _ha.enabled(self.store, self.secrets):
                ha = _ha.HomeAssistant(self.store, self.secrets)
                for spec in _ha.SPECS:
                    n = spec["function"]["name"]

                    async def _run(a, _n=n, _h=ha):
                        return await _ha.run_tool(_h, _n, a)
                    out[n] = (_ha.flat(spec), _run)

                async def _cam(a, _h=ha):
                    try:
                        img, e = await _h.camera(str(a.get("target") or ""))
                    except _ha.HAError as x:
                        return x.message
                    root = (self.settings.artifacts_dir if self.settings else None) or "workspace/artifacts"
                    d = os.path.join(root, "chat-images")
                    os.makedirs(d, exist_ok=True)
                    path = os.path.join(d, f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}-camera.jpg")
                    with open(path, "wb") as f:
                        f.write(img)
                    self._made_files.append(path)
                    return f"已截取「{e['name']}」的画面（{len(img) // 1024} KB），会自动显示给用户"
                out["ha_camera"] = (_ha.flat(_ha.CAMERA_SPEC), _cam)
                self._ha_on = True
        except Exception as e:  # noqa: BLE001
            log.warning("chat home assistant tools: %s", e)
        srch = getattr(self, "search", None)
        if srch is not None:   # v3.9.14: earlier chats, tasks and files
            out["session_search"] = srch.tool()
        self._search_names = []
        self._doc_on = False
        try:   # v3.9.49: DeepSeek 联网工具 (web_search, doc_ask) when 设置 › 联网工具 is on and a DeepSeek key is set
            from . import dsweb as _ds
            if self.store is not None and _ds.enabled(self.store, self.secrets):
                ds = _ds.tools(self.store, self.secrets, origin="chat", resolve_path=self._allowed)
                out["web_search"] = ds["web_search"]
                self._search_names.append("web_search")
                if "doc_ask" in ds:
                    out["doc_ask"] = ds["doc_ask"]
                    self._doc_on = True
        except Exception as e:  # noqa: BLE001
            log.warning("chat web tools: %s", e)
        try:
            loader = self.tool_loader
            if loader is None and self.secrets is not None:
                from .integrations import load_tools

                async def loader():
                    return await load_tools(self.store, self.secrets)
            ext = await asyncio.wait_for(loader(), 10) if loader else {}
            for name, (schema, fn) in (ext or {}).items():
                if re.search(r"search|搜索|tavily|exa|bing|serp|google", name + " " + (schema.get("description") or "")[:80], re.I) \
                        and len(self._search_names) < 3 and name not in out:
                    out[name] = (schema, fn)
                    self._search_names.append(name)
        except Exception as e:  # noqa: BLE001
            log.warning("chat search tools: %s", e)
        return out

    def tool_status(self, name: str) -> str:
        """The short line under 球球 while it thinks (正在查…)."""
        if name in (getattr(self, "_search_names", None) or []):
            return "正在搜索…"
        return {"read_url": "正在读网页…", "read_file": "正在读文件…", "task_status": "正在查任务…", "make_automation": "正在建自动化…",
                "session_search": "正在翻以前的记录…", "generate_image": "正在画图…", "generate_video": "正在提交生视频…",
                "edit_image": "正在改图…", "doc_ask": "正在读文档…", "engine_task": "正在交给引擎…",
                "engine_convs": "正在翻引擎的对话…", "engine_status": "正在看引擎进度…", "engine_config": "正在改引擎设置…",
                "local_shell": "正在电脑上执行命令…", "read_local_file": "正在读电脑文件…", "write_local_file": "正在写电脑文件…",
                "ssh_exec": "正在 SSH 连服务器…", "remote_exec": "正在连运维主机…",
                "ha_control": "正在控制家里的设备…", "ha_devices": "正在看家里的设备…", "ha_camera": "正在看摄像头…"}.get(name, "正在查…")

    async def run_tool(self, tools: dict, name: str, args: dict) -> str:
        if name not in tools:
            return f"没有这个工具：{name}"
        try:
            res = await asyncio.wait_for(tools[name][1](args),
                                         float(os.environ.get("AIW_IMAGE_EDIT_TIMEOUT", "300")) * 2 + 30
                                         if name in ("generate_image", "edit_image") else 300 if name == "doc_ask" else 60
                                         if name in ("read_url", "web_search", "local_shell", "ssh_exec", "remote_exec") else 40)
        except Exception as e:  # noqa: BLE001
            return f"工具出错：{type(e).__name__}: {str(e)[:200]}"
        return res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, default=str)

    def _image_cfg(self) -> Optional[dict]:
        fn = getattr(self.sessions, "_image_cfg", None)
        try:
            return fn() if fn else None
        except Exception as e:  # noqa: BLE001
            log.warning("image cfg: %s", e)
            return None

    def _save_image(self, png: bytes, stem: str) -> str:
        root = (self.settings.artifacts_dir if self.settings else None) or "workspace/artifacts"
        d = os.path.join(root, "chat-images")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}-{stem}.png")
        with open(path, "wb") as f:
            f.write(png)
        self._made_files.append(path)
        return path

    async def _gen_image(self, a: dict) -> str:
        from agent_runtime import image_edit as _ie
        cfg = self._image_cfg()
        prompt = str(a.get("prompt") or "").strip()
        if not cfg or not prompt:
            return "没有配置生图模型（设置 → 模型 → 生图接口）" if not cfg else "缺少 prompt"
        try:
            outs, used = await _ie.generate_chain(cfg, prompt, _ie.gen_size(a.get("size")), int(a.get("n") or 1),
                                                  float(os.environ.get("AIW_IMAGE_EDIT_TIMEOUT", "300")))
        except Exception as e:  # noqa: BLE001
            return f"生图失败（两个接口都试过）：{str(e)[:500]}"
        names = [os.path.basename(self._save_image(await asyncio.to_thread(_ie.to_png, o), "gen")) for o in outs]
        return f"已生成 {len(names)} 张（{used.get('model')} · {used.get('name')}），会自动显示给用户：{'、'.join(names)}"

    async def _gen_video(self, a: dict) -> str:
        """v4.0.38: start one clip in the background; the finished .mp4 lands in the chat as a new message."""
        from agent_runtime import video_gen as _vg
        vcfg = (self._image_cfg() or {}).get("video")
        prompt = str(a.get("prompt") or "").strip()
        if not vcfg:
            return "没有配置生视频接口（设置 → 模型 → 生视频接口，如 Flow2API · omni-1.2-flash）"
        if not prompt:
            return "缺少 prompt"
        att = [str(x.get("name") or x.get("vm_path") or x.get("path") or "") for x in (getattr(self, "_cur_att", None) or [])]
        names = [str(x) for x in (a.get("images") or []) if x] if isinstance(a.get("images"), list) else []
        if not names:
            names = [n for n in att if _IMG_EXT.search(n)]
        vname = str(a.get("video") or "").strip() or next((n for n in att if _VID_EXT.search(n)), "")
        pics = []
        for n in names[:_vg.MAX_REFS]:
            real = self._allowed(n)
            if not real or not _IMG_EXT.search(real):
                return f"找不到参考图 {n}（给附件的文件名）"
            pics.append(open(real, "rb").read())
        orient = a.get("orientation") if a.get("orientation") in ("landscape", "portrait") else \
            ("landscape" if re.search(r"横屏|横版|16[:：]9|landscape", prompt) else "portrait")
        seconds = max(3, min(15, int(a.get("seconds") or _vg.seconds_of(prompt, 8))))
        extra, model = {}, ""
        if vname:
            real = self._allowed(vname)
            if not real or not _VID_EXT.search(real):
                return f"找不到参考视频 {vname}（给附件的文件名）"
            cap = float(os.environ.get("AIW_STUDIO_MAX_SOURCE_MB", "60")) * 1024 * 1024
            if os.path.getsize(real) > cap:
                return f"参考视频太大（上限 {int(cap / 1024 / 1024)}MB），剪短一点再发"
            model = _vg.edit_model_for(vcfg["model"], orient) or ""
            if not model:
                return f"参考视频只支持 Omni 模型，当前生视频接口是 {vcfg['model']}"
            extra["video"] = open(real, "rb").read()
            seconds = min(seconds, _vg.EDIT_MAX_SECONDS)
            from .studio import edit_prompt
            prompt = edit_prompt(prompt, len(pics))
        else:
            model = _vg.model_for(vcfg["model"], seconds, orient, len(pics))
        credits = _vg.flow_credits(model, seconds)
        self._video_started = True
        self.background(self._video_job(vcfg, model, prompt, pics, seconds, extra))
        kind = "参考视频换人" if vname else ("图生视频" if pics else "文生视频")
        return (f"已开始在后台生成（{kind} · {model} · {seconds} 秒{f' · 约 {credits} Flow 积分' if credits else ''}），"
                "通常 2-5 分钟，好了会自动发到聊天里。告诉用户在生成，不要说已经好了")

    async def _video_job(self, vcfg: dict, model: str, prompt: str, pics: list, seconds: int, extra: dict) -> None:
        from agent_runtime import video_gen as _vg
        from .studio import _lock
        t0 = time.time()
        try:
            async with _lock():   # one clip at a time, shared with the 视频工作台 (Google 风控)
                raw, _src = await _vg.generate(vcfg["base_url"], vcfg["key"], model, prompt, pics,
                                               float(os.environ.get("AIW_VIDEOGEN_TIMEOUT", "900")),
                                               vcfg.get("proxy") or None, **extra)
            root = (self.settings.artifacts_dir if self.settings else None) or "workspace/artifacts"
            d = os.path.join(root, "chat-videos")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.mp4")
            with open(path, "wb") as f:
                f.write(raw)
            mins = max(1, round((time.time() - t0) / 60))
            self.add("assistant", "text", f"视频好了（{seconds} 秒，用时约 {mins} 分钟）。", {"files": files_of([path]), "video_gen": model})
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            why = ("Google 拒绝了：参考视频里有人在说话，换一段没人说话的" if "SPEECH_EDIT" in msg else msg[:300] or type(e).__name__)
            log.warning("chat generate_video: %s", msg[:300])
            self.add("assistant", "text", f"视频没生成出来：{why}", {"error": True, "video_gen": model})

    async def _edit_image(self, a: dict) -> str:
        from agent_runtime import image_edit as _ie
        cfg = self._image_cfg()
        if not cfg:
            return "没有配置改图模型（设置 → 模型 → 生图接口）"
        real = self._allowed(a.get("path"))
        prompt = str(a.get("prompt") or "").strip()
        if not real or not _IMG_EXT.search(real):
            return "找不到这张图片（给附件的文件名）"
        if not prompt:
            return "缺少 prompt（要改什么）"
        src = open(real, "rb").read()
        try:
            out, used = await _ie.edit_chain(cfg, src, _ie.prompt_for(prompt),
                                             float(os.environ.get("AIW_IMAGE_EDIT_TIMEOUT", "300")))
            png, info = await asyncio.to_thread(_ie.postprocess, src, out, True, None)
        except Exception as e:  # noqa: BLE001
            return f"改图失败（两个接口都试过）：{str(e)[:500]}"
        name = os.path.basename(self._save_image(png, "edit"))
        warn = "；几乎没变化，可能没改成功" if (info.get("changed") is not None and info["changed"] < 0.5) else ""
        return f"已改好（{used.get('model')} · {used.get('name')}），会自动显示给用户：{name}{warn}"

    async def _read_url(self, a: dict) -> str:
        import httpx
        from .scheduler import UA, page_text
        url = str(a.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            return "只能读取 http(s) 网址"
        try:   # v3.9.49: with a DeepSeek key, read through the Fetch API (Markdown, script-built pages too)
            from . import dsweb as _ds
            if self.store is not None and _ds.enabled(self.store, self.secrets) and _ds.cfg(self.store).get("chat_fetch", True):
                try:
                    page = await _ds.fetch(self.store, self.secrets, url, origin="chat")
                except _ds.DSError as e:
                    log.info("read_url via DeepSeek failed, direct: %s", e.message)
                else:
                    if page["blocked"]:
                        return (f"读不到正文：{page['blocked']}（{url}）。这个网页要登录或过验证，"
                                "需要在电脑的浏览器里打开：可以交给电脑去做。")
                    return f"[200 DeepSeek Fetch] {url}\n# {page['title']}\n{page['content'][:8000]}"
        except Exception as e:  # noqa: BLE001
            log.warning("read_url dsweb: %s", e)
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
            r = await c.get(url)
        ctype = r.headers.get("content-type") or ""
        text = page_text(r.text) if "html" in ctype or "<html" in r.text[:500].lower() else r.text
        return f"[{r.status_code}] {url}\n{text[:8000]}"

    def _allowed(self, path: str) -> Optional[str]:
        root = os.path.realpath((self.settings.artifacts_dir if self.settings else None) or "workspace/artifacts")
        p = str(path or "").strip()
        cands = [p] if os.path.isabs(p) else [os.path.join(root, p), os.path.join(root, "uploads", p)]
        for c in cands:
            real = os.path.realpath(c)
            if real.startswith(root + os.sep) and os.path.isfile(real):
                return real
        name = os.path.basename(p)
        up = os.path.join(root, "uploads")
        if name and os.path.isdir(up):   # an upload is stored as <time>-<name>
            for f in sorted(os.listdir(up), reverse=True):
                if f == name or f.endswith("-" + name):
                    return os.path.join(up, f)
        return None

    async def _read_file(self, a: dict) -> str:
        real = self._allowed(a.get("path"))
        if not real:
            return "找不到这个文件（只能读用户上传的文件和任务产出的文件）"
        low = real.lower()
        try:
            if low.endswith(".pdf"):
                try:
                    from pypdf import PdfReader
                    return "\n".join((p.extract_text() or "") for p in PdfReader(real).pages[:30])[:8000]
                except ImportError:
                    return "这台服务器没装 PDF 读取库，交给电脑去读吧"
            if low.endswith(".docx"):
                import zipfile
                with zipfile.ZipFile(real) as z:
                    xml = z.read("word/document.xml").decode("utf-8", "ignore")
                return re.sub(r"<[^>]+>", "", xml.replace("</w:p>", "\n"))[:8000]
            if os.path.getsize(real) > 5 * 1024 * 1024:
                return "文件太大，交给电脑去处理吧"
            raw = open(real, "rb").read()
            if b"\x00" in raw[:2000]:
                return f"这是二进制文件（{os.path.basename(real)}），聊天里读不了内容"
            return raw.decode("utf-8", "ignore")[:8000]
        except Exception as e:  # noqa: BLE001
            return f"读不了这个文件：{e}"

    async def _task_status(self, a: dict) -> str:
        if a.get("task_id"):
            t = self.store.task(str(a["task_id"]))
            rows = [t] if t else []
        else:
            rows = self.store.recent_tasks(40)
            q = str(a.get("query") or "").strip()
            if q:
                rows = [r for r in rows if q in (r.get("prompt") or "")] or rows
            rows = [r for r in rows if not r.get("parent_id")][:12]
        tasks = [{"id": r["id"], "title": (r.get("prompt") or "")[:60], "status": STATUS_CN.get(r["status"], r["status"]),
                  "when": time.strftime("%m-%d %H:%M", time.gmtime((r.get("created_at") or 0) + 8 * 3600)),
                  "result": (r.get("result") or "")[:200]} for r in rows]
        routines = [{"name": r.get("name"), "schedule": r.get("schedule"), "enabled": bool(r.get("enabled")),
                     "next": time.strftime("%m-%d %H:%M", time.gmtime(r["next_run"] + 8 * 3600)) if r.get("next_run") else None}
                    for r in self.store.all("routines", order="created_at ASC", limit=30)]
        return json.dumps({"tasks": tasks, "routines": routines}, ensure_ascii=False)

    # ------------------------------------------------------------------ 3.8.5: follow-ups go to their task
    def recent_tasks(self, hours: float = 24.0, limit: int = 6) -> list[dict]:
        """Tasks the chat started recently, newest first, one per task (its latest run): {card, run, root, title}."""
        from . import continuation as _cont
        out, seen = [], set()
        now = time.time()
        for r in self.store._x("SELECT * FROM chat_messages WHERE conv=? AND kind='task' ORDER BY seq DESC LIMIT 30", (CONV,)):
            m = _row(r)
            tid = m.get("task_id") or (m["data"] or {}).get("task_id")
            if not tid or not self.store.task(tid):
                continue
            root = _cont.root_id(self.store, tid)
            if root in seen:
                continue
            seen.add(root)
            run = _cont.latest(self.store, root) or self.store.task(tid)
            if now - float(run.get("updated_at") or run.get("created_at") or 0) > hours * 3600:
                continue
            if run.get("status") == "cancelled":
                continue
            out.append({"card": m, "run": run, "root": root, "title": (m["data"] or {}).get("title") or m.get("text") or ""})
            if len(out) >= limit:
                break
        return out

    def _open_ask(self) -> Optional[dict]:
        """The newest question of a task that is still waiting for the user in this chat: an open ask action on a task
        card (3.8.8; returned as the card with data.action) or an old-style ask message."""
        for r in self.store._x("SELECT * FROM chat_messages WHERE conv=? AND kind IN ('ask','task') ORDER BY seq DESC LIMIT 20",
                               (CONV,)):
            m = _row(r)
            d = m["data"] or {}
            if m["kind"] == "task":
                for a in reversed(self.open_actions(m)):
                    if a.get("kind") == "ask" and a.get("ask_kind") != "form":
                        live = self.sessions.live.get(a.get("session_id") or "")
                        if live and live.question_info:
                            return {**m, "action": a}
                continue
            if d.get("resolved") or d.get("stale") or d.get("watch_id") or d.get("pick_task") or d.get("ask_kind") == "form":
                continue
            live = self.sessions.live.get(d.get("session_id") or "")
            if live and live.question_info:
                return m
        return None

    async def followup(self, text: str, attachments: list, user: dict, cands: list) -> Optional[dict]:
        """A message that answers a waiting task or continues an earlier one. None = route it as usual."""
        from . import continuation as _cont
        ask = self._open_ask()
        opts = [str(o) for o in ((ask or {}).get("action") or (ask or {}).get("data") or {}).get("options") or []]
        answers = bool(ask) and (bool(attachments) or _cont.is_followup(text) or any(o and (o in text or text in o) for o in opts)
                                 or (len(text) <= 40 and not re.search(r"[？?]\s*$", text)))
        if ask and answers and len(text) <= 300 and not _cont.NEW_TASK_RE.search(text) and (text or attachments):
            # the task asked the user something: a plain reply in the chat is the answer (task-7bd waited 600 s
            # on its question card while the user wrote in the chat, then went on alone)
            d = ask.get("action") or ask["data"]
            ans = text or "已上传附件"
            if attachments:
                ans += "\n附件：" + "、".join(str(a.get("name") or "") for a in attachments)
                self.sessions._link_attachments(attachments, d.get("task_id"), d.get("thread_id"))
                live = self.sessions.live.get(d.get("session_id") or "")
                if live:   # the files go to the computer the task runs on, now
                    with contextlib.suppress(Exception):
                        from .uploads import sync_files
                        await sync_files(self.sessions.computer(live.task.machine_id), [
                            {"local": a["artifact"], "rel": f"uploads/{a.get('name')}"} for a in attachments if a.get("artifact")])
            try:
                ok = self.sessions.answer_question(d.get("session_id") or "", ans)
            except KeyError:
                ok = False
            if ok:
                if ask.get("action"):
                    m = self.resolve_actions(ask, "ask", ans, "chat_text", action_id=ask["action"]["id"]) or self.get(ask["id"])
                else:
                    m = self.update(ask["id"], data={"resolved": {"answer": ans[:200], "text": answer_text(ans),
                                                                  "by": "chat_text", "at": time.time()}})
                return {"route": "answer", "messages": [m]}
        if not _cont.is_followup(text, bool(attachments)):
            return None
        # v3.9.44 (task-b09): only tasks the message is about (a 姓名牌 .docx is not a run of the 道闸图集 task)
        about = [c for c in cands if _cont.about_task(self.store, c["root"], text, attachments)]
        if len(about) < len(cands):
            log.info("followup: %d of %d recent tasks are not about %r (+%d files)", len(cands) - len(about), len(cands),
                     text[:40], len(attachments or []))
        cands = about
        if not cands:
            return None
        open_ = [c for c in cands if c["run"]["status"] not in ("succeeded",)]
        if len(open_) == 1:
            target = open_[0]
        elif not open_:
            fresh = [c for c in cands if time.time() - float(c["run"].get("updated_at") or 0) < 3 * 3600]
            if not fresh:
                return None
            target = fresh[0]
        else:
            # two or more unfinished tasks: a word from one title decides, else ask (never guess)
            hits = [c for c in open_ if any(w and w in text for w in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}", c["title"]))]
            if len(hits) == 1:
                target = hits[0]
            else:
                return {"route": "continue", "messages": [self.pick_task_ask(open_, text, attachments)]}
        return {"route": "continue", "messages": await self.continue_card(target, text, attachments, user)}

    def pick_task_ask(self, cands: list, text: str, attachments: list) -> dict:
        opts = [f"{c['title'][:24]}（{STATUS_CN.get(c['run']['status'], c['run']['status'])}）" for c in cands[:4]] + ["这是新任务"]
        return self.add("assistant", "ask", "你说的是哪个任务？", {
            "pick_task": True, "ask_kind": "question", "question": "你说的是哪个任务？", "options": opts,
            "task_ids": [c["root"] for c in cands[:4]], "pending": {"text": text[:2000], "attachments": attachments[:10]}})

    async def continue_card(self, c: dict, text: str, attachments: list, user: Optional[dict]) -> list[dict]:
        """Continue the task of card c with the user's words; its progress shows on a fresh card at the bottom."""
        run = c["run"]
        st = run.get("status")
        try:
            res = await self.sessions.continue_task(c["root"], text, attachments)
        except Exception as e:  # noqa: BLE001  never silent
            return [self.add("assistant", "text", f"没能接着做这个任务：{type(e).__name__}: {str(e)[:160]}", {"error": True})]
        title = c["title"] or _short_title(run.get("prompt") or "")
        if res.get("instructed") or res.get("answered"):
            return [self.add("assistant", "text", ("已把你的回答交给正在做的任务「" if res.get("answered") else
                                                    "已把补充要求交给正在做的任务「") + title + "」", {"task_id": run["id"]})]
        t = res["task"]
        if res.get("queued") and t["id"] == run["id"]:
            return [self.add("assistant", "text", f"「{title}」还在排队，你的补充已经加进去了", {"task_id": t["id"]})]
        st2 = t.get("status") or ("queued" if res.get("queued") else "running")
        card = c["card"]
        if card.get("kind") != "task" or not self.get(card["id"]):
            card = self.card_for(t["id"], res.get("thread_id") or t.get("thread_id")) or card
        if card.get("kind") == "task" and self.get(card["id"]):
            # 3.8.8: the follow-up attaches to the SAME card, re-armed and moved to the bottom
            cur = self.get(card["id"])
            fresh_run = (cur["data"] or {}).get("task_id") != t["id"]
            data = {"task_id": t["id"], "thread_id": res.get("thread_id") or t.get("thread_id"),
                    "session_id": t.get("session_id") or (cur["data"] or {}).get("session_id"),
                    "machine_id": t.get("machine_id"), "title": title, "status": st2,
                    "status_line": "接着做 · " + STATUS_CN.get(st2, st2), "continues": c["root"],
                    "continued_by": t["id"], "root_id": c["root"], "card": CARD_V}
            if fresh_run:
                data.update(step=0, result=None, ended_at=None, started_at=time.time(),
                            runs=int((cur["data"] or {}).get("runs") or 1) + 1, followup=one_line(text, 60) or None)
            self.update(card["id"], data=data, task_id=t["id"], push=False)
            return [self.bump(card["id"])]
        card = self.add("assistant", "task", title, {
            "task_id": t["id"], "thread_id": res.get("thread_id") or t.get("thread_id"), "session_id": t.get("session_id"),
            "machine_id": t.get("machine_id"), "machine_name": self._machine_label(t.get("machine_id")),
            "title": title, "status": st2, "status_line": "接着做 · " + STATUS_CN.get(st2, st2),
            "step": 0, "continues": c["root"], "root_id": c["root"], "card": CARD_V, "started_at": time.time(),
            "origin": (user or {}).get("id")}, task_id=t["id"])
        return [card]

    # ------------------------------------------------------------------ tasks from the chat
    def _machine_label(self, mid: Optional[str]) -> str:
        """The computer a task card runs on, with its role (aiw-roles-1), for web and iOS alike."""
        try:
            from . import roles as _roles
            return _roles.label(self.sessions, mid)
        except Exception:  # noqa: BLE001
            return mid or ""

    async def start_task(self, prompt: str, title: str = "", machine_id: Optional[str] = None,
                         attachments: Optional[list] = None, origin: Optional[str] = None, source: str = "chat",
                         fast: Optional[str] = None, machine_note: Optional[dict] = None) -> dict:
        prompt = (prompt or "").strip()
        notice = None
        from . import phone_target as _pt, machine_fallback as _mf
        if _pt.is_auto(machine_id) or _pt.is_phone(machine_id):
            _fb_mid = (_mf.configured_default(self.store, self.settings)
                       or (self.settings.machines[0].id if self.settings and self.settings.machines else None))
            machine_id, _ = _pt.resolve_target(self.store, prompt, machine_id,
                                               fallback_machine=_fb_mid, attachments=attachments)
        phone = _pt.is_phone(machine_id)   # v4.0.8 「我的 iPhone」: no fast path, no role routing, no file push
        if fast and not phone:   # v3.9.28 手机快通道: the phone does it, no computer is picked, woken or queued
            return await self._start_fast_task(prompt, title, machine_id, origin, source, fast)
        if source == "chat" and not phone:   # aiw-roles-1: a new task goes to the computer whose role fits it
            try:
                from . import roles as _roles
                names = " ".join(str(x.get("name") or "") for x in (attachments or []) if isinstance(x, dict))
                # v3.9.3: a cloud computer in its 8-hour cooldown hands the task to the local backup computer
                machine_id, notice = await _roles.pick_live(self.sessions, (prompt + " " + names).strip(), machine_id)
            except Exception as e:  # noqa: BLE001
                log.warning("roles: %s", e)
        if notice:
            try:
                from . import roles as _roles
                self.last_notice = self.add("assistant", "text", _roles.notice_text(notice), {"backup_vm": notice})
            except Exception as e:  # noqa: BLE001
                log.warning("backup notice: %s", e)
        attachments = [] if phone else await self._push_files(attachments or [], machine_id)
        vm = [a.get("vm_path") for a in attachments if a.get("vm_path")]
        if vm:
            prompt += "\n\n附件（已放到电脑上）：\n" + "\n".join("- " + p for p in vm)
            if any(a.get("vm_pending") for a in attachments):
                prompt += "\n（有附件刚才没直接传上，任务开始时已自动补传，以 ATTACHMENTS 一节列出的路径为准）"
        title = (title or "").strip() or _short_title(prompt)
        try:
            res = await self.sessions.submit(prompt, machine_id or None, None, source=source, title=title,
                                             context_extra=self.recent_text(6) or None, machine_note=machine_note)
        except Exception as e:  # noqa: BLE001  never silent
            return self.add("assistant", "text", f"没能把任务交给电脑：{type(e).__name__}: {str(e)[:160]}",
                            {"error": True, "offer_task": prompt[:500]})
        t = res["task"]
        self.sessions._link_attachments(attachments, t["id"], res.get("thread_id") or t.get("thread_id"))
        st = t.get("status") or ("queued" if res.get("queued") else "running")
        card = self.add("assistant", "task", title, {
            "task_id": t["id"], "thread_id": res.get("thread_id") or t.get("thread_id"), "session_id": t.get("session_id"),
            "machine_id": t.get("machine_id"), "machine_name": self._machine_label(t.get("machine_id")),
            "title": title, "status": st, "status_line": STATUS_CN.get(st, st),
            "step": 0, "max_steps": t.get("max_steps"), "origin": origin, "card": CARD_V, "root_id": t.get("continues") or t["id"],
            "prompt": one_line(SKILL_RE.sub("", prompt), 120), "started_at": time.time() if st != "queued" else None,
            "actions": [], **({"backup_vm": notice} if notice else {}),
            **({"machine_fallback": res["machine_fallback"]} if res.get("machine_fallback") else {})}, task_id=t["id"])
        return self._catch_up_sync(card)

    def _script_automation(self, text: str, attachments: Optional[list]) -> bool:
        """v4.0.0: a script sent in the chat with 「每天 8 点运行这个脚本，自动签到」 is set up as an automation."""
        if getattr(self.sessions, "automation", None) is None:
            return False
        try:
            from . import automation as _au
            return _au.wants_script_automation(text, attachments)
        except Exception as e:  # noqa: BLE001
            log.warning("script automation check: %s", e)
            return False

    async def start_script_automation(self, text: str, attachments: list, user: Optional[dict]) -> list[dict]:
        """The task that copies the script to the computer, trial-runs it and schedules it; then one line saying when."""
        from . import automation as _au
        au = self.sessions.automation
        att = next((a for a in attachments if _au.is_script(a)), attachments[0])
        self.last_notice = None
        try:
            out = await au.start_script_task(att, words=text, origin=(user or {}).get("id"))
        except Exception as e:  # noqa: BLE001  never silent
            log.warning("script automation: %s", e)
            return [self.add("assistant", "text", f"没能开始设置自动化：{str(e)[:200]}", {"error": True})]
        note, self.last_notice = self.last_notice, None
        card = out["card"]
        msgs = ([note] if note else []) + [card]
        if out.get("task_id"):
            msgs.append(self.add("assistant", "text", out["text"], {"script_automation": {
                "task_id": out["task_id"], "schedule": out["schedule"], "name": out["name"]}}))
        return msgs

    def _home_request(self, text: str) -> bool:
        """v3.9.94: 「关掉客厅的灯」 with Home Assistant connected stays in the chat (ha_control), never a task."""
        try:
            from . import home_assistant as _ha
            return _ha.wants_home(text) and _ha.enabled(self.store, self.secrets)
        except Exception:  # noqa: BLE001
            return False

    def phone_fast(self, text: str, attachments: Optional[list] = None) -> Optional[dict]:
        """v3.9.28: {"path": "device", "kind"} for a phone-only request with a phone online or registered."""
        try:
            from . import device_bridge as _devb, phone_fast as _pf
            return _pf.classify(text, attachments, _devb.existing_hub(self.store))
        except Exception as e:  # noqa: BLE001
            log.warning("phone fast classify: %s", e)
            return None

    async def _start_fast_task(self, prompt: str, title: str, machine_id: Optional[str], origin: Optional[str],
                               source: str, fast: str) -> dict:
        title = (title or "").strip() or _short_title(prompt)
        try:
            res = await self.sessions.submit(prompt, machine_id or None, None, source=source, title=title,
                                             context_extra=self.recent_text(6) or None, fast=fast)
        except Exception as e:  # noqa: BLE001
            return self.add("assistant", "text", f"没能交给手机：{type(e).__name__}: {str(e)[:160]}",
                            {"error": True, "offer_task": prompt[:500]})
        t = res["task"]
        st = t.get("status") or "running"
        card = self.add("assistant", "task", title, {
            "task_id": t["id"], "thread_id": res.get("thread_id") or t.get("thread_id"), "session_id": t.get("session_id"),
            "machine_id": t.get("machine_id"), "machine_name": "手机", "fast_path": "device",
            "title": title, "status": st, "status_line": STATUS_CN.get(st, st),
            "step": 0, "max_steps": t.get("max_steps"), "origin": origin, "card": CARD_V, "root_id": t.get("continues") or t["id"],
            "prompt": one_line(prompt, 120), "started_at": time.time(), "actions": []}, task_id=t["id"])
        return self._catch_up_sync(card)

    def device_result(self, body: dict) -> dict:
        """v3.9.28 POST /api/chat/device_result: something the phone app already did on its own (e.g. a Siri / App
        Intent run) goes into the chat history, so the chat and later tasks know about it."""
        tool = str(body.get("tool") or "")[:60]
        ok = bool(body.get("ok", True))
        text = str(body.get("text") or "").strip()[:2000]
        if not text:
            text = (f"［手机已执行 {tool}］" if ok else f"［手机执行 {tool} 失败：{str(body.get('error') or '')[:300]}］")
        data = {"device_result": True, "tool": tool, "ok": ok, "args": body.get("args") or {},
                "result": body.get("result"), "error": (str(body.get("error"))[:500] if body.get("error") else None),
                "device_id": str(body.get("device_id") or "")[:80], "client_id": str(body.get("client_id") or "")[:80] or None}
        if data["client_id"]:   # the app retries: one message per client_id
            for r in self._recent_rows(200):
                if (r.get("data") or {}).get("client_id") == data["client_id"] and (r.get("data") or {}).get("device_result"):
                    return {"ok": True, "message": r, "duplicate": True}
        m = self.add("assistant", "text", text, data)
        return {"ok": True, "message": m}

    def _catch_up_sync(self, card: dict) -> dict:
        """Events of a task that starts at once can fire before its card exists (submit returns after the run began):
        a question / confirmation already waiting is put on the card now, so nothing that needs the user is lost."""
        tid = card.get("task_id")
        live = self.sessions.live_for_task(tid) if tid and self.sessions else None
        if not live:
            return card
        task = live.task
        sid = live.id
        if live.confirm_info and not any(a.get("kind") == "confirm" for a in (card["data"] or {}).get("actions") or []):
            self.background(self.on_task_event(task, sid, {"type": "agent.confirm_required", "data": live.confirm_info}))
        elif live.question_info and not any(a.get("kind") == "ask" for a in (card["data"] or {}).get("actions") or []):
            qi = dict(live.question_info)
            stuck = getattr(getattr(live, "loop", None), "_stuck", None)
            if stuck and not qi.get("form"):
                qi["stuck"] = stuck
            self.background(self.on_task_event(task, sid, {"type": "agent.input_required", "data": qi}))
        return card

    async def _push_files(self, attachments: list, machine_id: Optional[str]) -> list:
        """Chat attachments live on the API host (local_only uploads); a task needs them on its computer."""
        out = []
        mid = machine_id or (self.settings.machines[0].id if self.settings and self.settings.machines else "ai-linux-001")
        for a in attachments:
            a = dict(a)
            local = a.get("artifact")
            if not a.get("vm_path") and local and self._allowed(local):
                name = a.get("name") or os.path.basename(local).split("-", 1)[-1]
                try:
                    cloud = getattr(self.sessions, "cloud", None)
                    if cloud and cloud.is_cloud(mid):
                        await cloud.wake(mid)
                    from .uploads import push_to_vm   # in 16 MB pieces: videos are bigger than one agent message
                    await push_to_vm(self.sessions.computer(mid), self._allowed(local), f"uploads/{name}")
                    a["vm_path"] = f"~/workspace/uploads/{name}"
                except Exception as e:  # noqa: BLE001  the task still starts; the run-start sync pushes it again
                    log.warning("chat attachment upload: %r", e)
                    a["vm_error"] = (str(e) or type(e).__name__)[:200]
                if not a.get("vm_path"):
                    # v3.9.9: the attachment is linked to the task right after submit and _sync_task_files pushes it when
                    # the run starts (task-3ddae3f2f2: the photo was on the computer, yet the prompt said 没能放到电脑上 and
                    # the agent doubted its own file). Name where it will be; say plainly only when no copy exists.
                    if self._allowed(local):
                        a["vm_path"] = f"~/workspace/uploads/{name}"
                        a["vm_pending"] = True
                    else:
                        a["vm_path"] = f"（没能放到电脑上：{name}" + (f"，{a['vm_error']}" if a.get("vm_error") else "") + "）"
            out.append(a)
        return out

    FOCUS_S = 3 * 3600

    def note_engine_focus(self, c: dict) -> None:
        """v3.9.85: the engine task AIW last looked into for the user (engine_convs)."""
        if c:   # a task → the work goes into that task; the engine's own chat (dm) → into its chat
            self._eng_focus = {"conv": c["id"], "bot": c.get("bot") or "", "title": c.get("title") or "",
                               "dm": c.get("kind") == "dm", "at": time.time()}

    def engine_focus(self, eng: str) -> Optional[dict]:
        f = getattr(self, "_eng_focus", None)
        if f and f["bot"] == eng and time.time() - f["at"] < self.FOCUS_S:
            return f
        return None

    def engine_offer(self, eng: str, text: str, user: dict) -> dict:
        """v3.9.84: the hand-off text carries the plan AIW just wrote, so the engine knows 「你的要求」."""
        from . import bots as B
        title = B.ENGINES.get(eng, {}).get("short") or eng
        rows = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND role='assistant' AND kind='text' AND seq<? "
                             "ORDER BY seq DESC LIMIT 1", (CONV, user.get("seq") or 1 << 62))
        plan = (_row(rows[0])["text"] or "").strip() if rows else ""
        fwd = f"@{eng} {text.strip()}" + (f"\n\n下面是 AIW 刚才给出的方案，按它来做：\n{plan[:4000]}" if plan else "")
        f = self.engine_focus(eng)
        if f:   # v3.9.85: carry on where we just looked — that task, or the engine's own chat
            where = f"的单聊" if f.get("dm") else f"的任务「{f['title']}」"
            tip = f"以后直接在开头 @{title} 就行。" if f.get("dm") else f"以后也可以直接发「@{title} 继续 {f['title']} 任务 …」。"
            return self.add("assistant", "text",
                            f"这是要 {title} 动手吧？我不自己开任务。点下面的按钮，把这句话连同上面的方案发到 {title} {where}"
                            f"里接着做。{tip}",
                            {"offer_engine": eng, "offer_engine_text": fwd, "offer_engine_conv": f["conv"],
                             "offer_engine_title": f["title"]})
        return self.add("assistant", "text",
                        f"这是要 {title} 动手吧？我不自己开任务，免得和 {title} 重复改。点下面的按钮，把这句话连同上面的方案发到 "
                        f"{title} 的单聊；要建成任务，就发「@{title} 新建任务 …」。以后直接在开头 @{title} 就行。",
                        {"offer_engine": eng, "offer_engine_text": fwd})

    async def to_engine(self, mid: str) -> dict:
        m = self.get(mid)
        d = (m or {}).get("data") or {}
        if not d.get("offer_engine_text"):
            raise KeyError(mid)
        if d.get("engine_sent"):
            return self.get(d["engine_sent"]) or m
        disp = getattr(self, "engines", None)
        full = d["offer_engine_text"]
        p = disp.parse(full.split("\n", 1)[0]) if disp is not None else None   # the mode comes from the user's own line
        if not p:
            raise ValueError("没法交给引擎")
        p["task"] = re.sub(r"^\s*[@＠]\S+\s*", "", full, count=1)
        if d.get("offer_engine_conv"):   # v3.9.85: into the task we were talking about
            p.update(conv=d["offer_engine_conv"], mode="continue")
        att = self._attachments_before(m)
        try:
            r = await disp.run(p, att, origin=mid)
        except Exception as e:  # noqa: BLE001
            r = {"text": f"没能交给引擎：{str(e)[:200]}", "data": {"error": True}}
        out = self.add("assistant", "text", r["text"], r["data"])
        self.update(mid, data={"engine_sent": out["id"]})
        return out

    async def to_task(self, mid: str, machine_id: Optional[str] = None) -> dict:
        m = self.get(mid)
        if not m or not (m["data"] or {}).get("offer_task"):
            raise KeyError(mid)
        if m["data"].get("task_started"):
            return self.get(m["data"]["task_started"]) or m
        att = list(m["data"].get("offer_attachments") or []) or self._attachments_before(m)
        async with self._lock:
            card = await self.start_task(m["data"]["offer_task"], "", machine_id, att, origin=mid)
            if card["kind"] == "task":
                self.update(mid, data={"task_started": card["id"]})
        return card

    def _attachments_before(self, m: dict, look: int = 4) -> list:
        """v3.9.3: an offer made before offer_attachments existed (or by a model that ignored them): the files of the
        user's message(s) right before it, so 交给电脑去做 never loses what the user sent."""
        rows = self.store._x("SELECT * FROM chat_messages WHERE conv=? AND seq<? ORDER BY seq DESC LIMIT ?",
                             (CONV, m.get("seq") or 0, look))
        for r in (_row(x) for x in rows):
            if r["role"] == "user":
                att = (r.get("data") or {}).get("attachments") or []
                if att:
                    return [a for a in att if isinstance(a, dict)][:10]
                break   # the nearest user message had none: do not reach further back
        return []

    def card_for(self, task_id: str, thread_id: Optional[str]) -> Optional[dict]:
        r = self.store._x("SELECT * FROM chat_messages WHERE kind='task' AND task_id=? ORDER BY seq DESC LIMIT 1", (task_id,))
        if not r:   # 3.8.8: the card is keyed by the task (its first run): a later run of it finds the same card
            from . import continuation as _cont
            root = _cont.root_id(self.store, task_id)
            if root != task_id:
                r = self.store._x("SELECT * FROM chat_messages WHERE kind='task' AND (task_id=? OR data LIKE ?) "
                                  "ORDER BY seq DESC LIMIT 1", (root, f'%"root_id": "{root}"%'))
        if not r and thread_id:   # a retry / follow-up in the task view: the same card follows the newest task
            from . import phone_target as _pt
            if not _pt.is_phone_thread(self.store, thread_id):
                r = self.store._x("SELECT * FROM chat_messages WHERE kind='task' AND data LIKE ? ORDER BY seq DESC LIMIT 1",
                                  (f'%"thread_id": "{thread_id}"%',))
        return _row(r[0]) if r else None

    async def on_task_event(self, task, sid: str, msg: dict):
        if getattr(task, "source", "") == "routine" and os.environ.get("AIW_ROUTINE_TO_CHAT", "1") != "0":
            # v3.9.50: a scheduled routine (the 7:30 新闻早报) posts its whole result into the chat, never only in 任务
            if msg.get("type") == "task.end":
                try:
                    await self.post_routine_result(task, msg)
                except Exception as e:  # noqa: BLE001  never breaks the task
                    log.warning("routine to chat: %s", e)
            return
        card = self.card_for(task.id, getattr(task, "thread_id", None))
        if not card:
            return
        typ = msg.get("type")
        d = msg.get("data") or {}
        cd = card["data"]
        base = {"task_id": task.id, "thread_id": cd.get("thread_id") or task.thread_id, "session_id": sid,
                "title": cd.get("title") or card.get("text"), "card": CARD_V,
                "root_id": cd.get("root_id") or getattr(task, "continues", None) or task.id}
        if typ == "task.cancelled":   # 3.8.2: taken out of the queue (删除): the card says so instead of 排队中 forever
            self.update(card["id"], data={**base, "status": "cancelled", "status_line": "已从排队中删除",
                                          "queue": None, "ended_at": time.time()}, task_id=task.id)
            return
        if typ == "agent.message" and d.get("fast_path") == "escalate":   # v3.9.28: the phone handed it to the computer
            self.update(card["id"], data={**base, "fast_path": "escalated",
                                          "machine_name": self._machine_label(task.machine_id)}, task_id=task.id)
        if typ == "task.started":
            new_run = bool(cd.get("task_id")) and cd.get("task_id") != task.id
            data = {**base, "status": "running", "status_line": "进行中", "step": 0, "max_steps": task.max_steps,
                    "ended_at": None}
            if new_run or not cd.get("started_at") or cd.get("result"):
                data.update(started_at=time.time(), result=None, progress=None)
            if new_run:   # a retry / continue from the task view: the same card follows it, at the bottom
                data["runs"] = int(cd.get("runs") or 1) + 1
                self.update(card["id"], data=data, task_id=task.id, push=False)
                self.bump(card["id"])
            else:
                self.update(card["id"], data=data, task_id=task.id)
        elif typ == "agent.decision":
            step = msg.get("step") or cd.get("step") or 0
            status = cd.get("status") if cd.get("status") in WAITING else "running"
            prog = one_line(str(d.get("thought") or ""), 60) or cd.get("progress")
            if step != cd.get("step") or status != cd.get("status") or prog != cd.get("progress"):
                self.update(card["id"], data={**base, "step": step, "status": status, "progress": prog,
                                              "status_line": self._line(cd, status)}, task_id=task.id)
        elif typ in ("agent.plan", "agent.plan_update"):
            steps = d.get("plan") if typ == "agent.plan" else cd.get("plan")
            steps = steps or []
            done = d.get("done") or []
            cur = next((s for i, s in enumerate(steps) if i not in set(done)), "")
            self.update(card["id"], data={**base, "plan": steps[:8], "plan_done": len(set(done)), "plan_total": len(steps),
                                          "current": str(cur)[:60], "status_line": str(cur)[:60] or self._line(cd, "running")})
        elif typ == "agent.input_required":
            await self._ask_message(task, sid, card, d)
        elif typ in ("agent.input_answered", "agent.confirm_answered"):
            kind = "confirm" if typ == "agent.confirm_answered" else "ask"
            ans = d.get("approve") if kind == "confirm" else d.get("answer")
            # old-style question messages (before 3.8.8) still get their ✓
            for r in self.store._x("SELECT * FROM chat_messages WHERE kind=? AND task_id=? ORDER BY seq DESC LIMIT 3",
                                   (kind, task.id)):
                m = _row(r)
                if not m["data"].get("resolved"):
                    txt = ("已允许" if ans else "已拒绝") if kind == "confirm" else \
                        answer_text(ans, m["data"].get("fields"), bool(d.get("cancelled")))
                    self.update(m["id"], data={"resolved": {"answer": ans if not isinstance(ans, str) else ans[:200],
                                                            "text": txt, "by": d.get("by"), "at": time.time()}})
            card = self.resolve_actions(self.get(card["id"]) or card, kind, ans, d.get("by"), bool(d.get("cancelled"))) or card
            self.update(card["id"], data={**base, "status": "running", "status_line": self._line(cd, "running"),
                                          "stuck": None})
        elif typ == "agent.confirm_required":
            s = d.get("summary") or {}
            q = s.get("title") or d.get("reason") or "需要你确认"
            self.add_action(card, {
                "kind": "confirm", "ask_kind": "confirm", "question": q, "session_id": sid, "task_id": task.id,
                "summary": {k: s.get(k) for k in ("title", "what", "risk", "risk_cn", "why", "chips", "category")},
                "confirm_id": d.get("id"), "task_allow": d.get("task_allow")},
                **base, status="waiting_confirm", status_line="等你确认")
        elif typ == "task.end":
            st = msg.get("status") or "failed"
            files = files_of(msg.get("files") or [])
            res = msg.get("result") or ""
            line = one_line(res)
            if st == "succeeded":
                text = line or "做完了。"
            elif st == "stopped":
                text = "任务已停止。" + (f"{line}" if line and "停止" not in line[:6] else "")
            else:
                text = line or "任务没有完成。"
                if not text.startswith(("任务没", "没", "抱歉")):
                    text = "任务没有完成：" + text
            thumb = next((f["path"] for f in files if f["kind"] == "image"), None)
            cards = []
            try:   # v3.9.40: restaurant / flight cards the task's tools made (travel.py), with their app buttons
                from . import travel as _travel
                cards = _travel.cards_for(self.store, task.id)
            except Exception as e:  # noqa: BLE001
                log.warning("travel cards: %s", e)
            acts = [{**a, "stale": True} if not a.get("resolved") and not a.get("stale") else a
                    for a in (self.get(card["id"]) or card)["data"].get("actions") or []]
            # 3.8.8: the result is ON the card (no separate 球球 message); the push notification is sessions' own
            self.update(card["id"], data={**base, "status": st, "status_line": STATUS_CN.get(st, st), "ended_at": time.time(),
                                          "actions": acts, "stuck": None,
                                          "result": {"text": text, "status": st, "files": files, "thumb": thumb,
                                                     "has_more": len(res.strip()) > len(line) + 2, "at": time.time(),
                                                     **({"cards": cards} if cards else {})}},
                        task_id=task.id)

    async def post_routine_result(self, task, msg: dict) -> Optional[dict]:
        """v3.9.50: one result message per routine run: ⏰ name, today's weather for a brief, the full summary, the files."""
        from . import brief_weather as _bw
        st = msg.get("status") or "failed"
        if st in ("cancelled",):
            return None
        r = _bw.routine_for(self.store, task) or {}
        name = r.get("name") or ((self.store.thread(task.thread_id) or {}).get("title") if task.thread_id else "") or "定时任务"
        name = re.sub(r"^⏰\s*", "", str(name))
        res = str(msg.get("result") or "").strip()
        parts = [f"⏰ **{name}**" + ("" if st == "succeeded" else f"（{STATUS_CN.get(st, st)}）")]
        prompt = r.get("prompt") or getattr(task, "prompt", "") or ""
        paths = [str(p) for p in (msg.get("files") or [])]
        # v3.9.52 (task-ea6): a brief that asked for its html and got a zip of it posts the html itself
        if re.search(r"html", prompt, re.I):
            paths = [_unzip_single_html(p) for p in paths]
        weather = ""
        if _bw.wants_weather(self.store, name, prompt):
            weather = await _bw.today_text(self.store)
            parts.append(weather)
            for p in paths:   # v3.9.52: the 早报 page itself opens with today's weather too
                if p.lower().endswith((".html", ".htm")) and os.path.isfile(p):
                    _bw.inject_html(p, weather)
        # v3.9.53: 全球 AI 要闻 into every brief page, GitHub 新榜 into a page that came back without one
        if st == "succeeded" and _bw.wants_weather(self.store, name, prompt):
            try:
                from . import brief_extras as _bx
                try:
                    small = self.llm("small")
                except Exception:  # noqa: BLE001
                    small = None
                ex = await asyncio.wait_for(_bx.enrich(paths, self.store, self.secrets, small), 150)
                if ex.get("md"):
                    parts.append(ex["md"])
            except Exception as e:  # noqa: BLE001
                log.warning("brief extras: %s", e)
        if res:
            parts.append(res if st == "succeeded" else ("没有生成成功：" + one_line(res, 300)))
        elif st == "succeeded":
            parts.append("（这次没有文字结果，见附件）")
        files = files_of(paths)
        m = self.add("assistant", "task_result", "\n\n".join(parts)[:12000], {
            "status": st, "task_id": task.id, "thread_id": task.thread_id, "session_id": msg.get("session_id"),
            "routine_id": r.get("id"), "routine": name, "files": files, "has_more": False}, task_id=task.id)
        return m

    def _line(self, cd: dict, status: str) -> str:
        return cd.get("current") or STATUS_CN.get(status, status)

    async def _ask_message(self, task, sid: str, card: dict, d: dict):
        form = d.get("form") or {}
        opts = [str(o) for o in d.get("options") or []]
        q = str(d.get("question") or form.get("title") or "需要你")
        if form.get("kind") == "takeover":
            kind, text = "takeover", form.get("title") or q
        elif form.get("kind") == "form":
            kind, text = "form", form.get("title") or q
        elif opts[:3] == ESC_OPTIONS:
            kind, text = "escalate", q
        else:
            kind, text = "question", q
        data = {"kind": "ask", "task_id": task.id, "session_id": sid, "ask_kind": kind, "question": text, "options": opts}
        if kind == "takeover":
            data["takeover"] = {k: form.get(k) for k in ("site", "url", "steps", "reason", "machine", "machine_id", "action_cn")}
        if kind == "form":
            data["form_title"] = form.get("title")
            # labels only (the answer line shows 标签：值); which fields are secret, never their values
            data["fields"] = [{"key": f.get("key"), "label": f.get("label"), "secret": bool(f.get("secret"))}
                              for f in form.get("fields") or [] if isinstance(f, dict)][:20]
        stuck = d.get("stuck") if isinstance(d.get("stuck"), dict) else None
        if stuck:   # 3.8.2: a stuck task is paused, not ended; the card says why and what the user can do
            data["stuck"] = stuck
        line = "需要你接管" if kind == "takeover" else (stuck or {}).get("line") or "等你回答"
        # 3.8.8: on the card itself, not a new message (the push notification comes from sessions._notify)
        self.add_action(self.get(card["id"]) or card, data, status="waiting_input", status_line=line, stuck=stuck,
                        thread_id=card["data"].get("thread_id") or task.thread_id, session_id=sid)

    async def answer(self, mid: str, choice: Optional[str] = None, approve: Optional[bool] = None,
                     text: Optional[str] = None, action_id: Optional[str] = None) -> dict:
        m = self.get(mid)
        if m and m["kind"] == "task":
            return await self.answer_action(m, action_id, choice, approve, text)
        if not m or m["kind"] not in ("ask", "confirm"):
            raise KeyError(mid)
        d = m["data"]
        if d.get("resolved"):
            raise ValueError("这个问题已经回答过了")
        if d.get("review") and getattr(self, "review", None) is not None:   # v3.9.92 每日回顾的按钮
            return await self.review.answer(self, m, (choice if choice is not None else text) or "")
        if d.get("watch_id"):           # a price watch's question (立即重试 / 暂停), not a task's
            from . import shopwatch
            return await shopwatch.answer_ask(self, m, (choice if choice is not None else text) or OPT_RETRY_WATCH)
        if d.get("pick_task"):          # 3.8.5: which task a follow-up was for
            pick = (choice if choice is not None else text) or ""
            opts = d.get("options") or []
            ids = d.get("task_ids") or []
            pend = d.get("pending") or {}
            m = self.update(mid, data={"resolved": {"answer": pick[:200], "text": pick[:200], "by": "chat", "at": time.time()}})
            if pick in opts and opts.index(pick) < len(ids):
                root = ids[opts.index(pick)]
                c = next((x for x in self.recent_tasks(hours=24 * 7, limit=20) if x["root"] == root), None)
                if c is None:
                    from . import continuation as _cont
                    run = _cont.latest(self.store, root) or self.store.task(root) or {}
                    c = {"card": m, "run": run, "root": root, "title": pick.split("（")[0]}
                msgs = await self.continue_card(c, pend.get("text") or "", pend.get("attachments") or [], None)
            else:
                msgs = [await self.start_task(pend.get("text") or pick, "", None, pend.get("attachments") or [], origin=mid)]
            return {"ok": True, "message": m, "messages": msgs}
        sid = d.get("session_id") or ""
        try:
            if m["kind"] == "confirm":
                ok = self.sessions.answer_confirm(sid, bool(approve))
                ans = bool(approve)
            else:
                ans = (choice if choice is not None else text) or ""
                if not ans.strip():
                    raise ValueError("回答是空的")
                ok = self.sessions.answer_question(sid, ans)
        except KeyError:
            ok = False
        if not ok:
            self.update(mid, data={"stale": True})
            raise ValueError("这个问题已经过期（任务已经不在等这个回答了）")
        txt = ("已允许" if ans else "已拒绝") if isinstance(ans, bool) else answer_text(ans, d.get("fields"))
        m = self.update(mid, data={"resolved": {"answer": ans, "text": txt, "by": "chat", "at": time.time()}})
        return {"ok": True, "message": m, "open_task": isinstance(ans, str) and "接管" in ans}


    async def answer_action(self, card: dict, action_id: Optional[str], choice: Optional[str] = None,
                            approve: Optional[bool] = None, text: Optional[str] = None) -> dict:
        """3.8.8: answer what a task card asks (its data.actions entry). No action_id = its newest open action."""
        acts = (card.get("data") or {}).get("actions") or []
        a = next((x for x in acts if x.get("id") == action_id), None) if action_id else \
            next(iter(reversed(self.open_actions(card))), None)
        if not a:
            raise KeyError(action_id or card["id"])
        if a.get("resolved"):
            raise ValueError("这个问题已经回答过了")
        sid = a.get("session_id") or ""
        kind = a.get("kind") or "ask"
        try:
            if kind == "confirm":
                ans: Any = bool(approve)
                ok = self.sessions.answer_confirm(sid, ans)
            else:
                ans = (choice if choice is not None else text) or ""
                if not ans.strip():
                    raise ValueError("回答是空的")
                ok = self.sessions.answer_question(sid, ans)
        except KeyError:
            ok = False
        if not ok:
            self.update(card["id"], data={"actions": [{**x, "stale": True} if x.get("id") == a["id"] else x
                                                      for x in (self.get(card["id"]) or card)["data"].get("actions") or []]})
            raise ValueError("这个问题已经过期（任务已经不在等这个回答了）")
        m = self.resolve_actions(self.get(card["id"]) or card, kind, ans, "chat", action_id=a["id"]) or self.get(card["id"])
        return {"ok": True, "message": m, "action_id": a["id"], "open_task": isinstance(ans, str) and "接管" in ans}


OPT_RETRY_WATCH = "立即重试"


def _short_title(prompt: str) -> str:
    t = re.sub(r"【技能：[^】]*】", "", prompt or "").strip().splitlines()
    t = t[0] if t else ""
    return t[:24] + ("…" if len(t) > 24 else "") or "新任务"


# ---------------------------------------------------------------------------------------------- HTTP
from pydantic import BaseModel  # noqa: E402


class ChatIn(BaseModel):
    text: str = ""
    attachments: list = []
    machine_id: Optional[str] = None
    mode: str = "auto"          # auto | chat | task (新建任务 / a forced route)
    stream: bool = True
    quote: Optional[str] = None  # v3.9.57: id of the message being quoted (main chat or an engine conversation)

class DeviceResultIn(BaseModel):   # v3.9.28
    tool: str
    ok: bool = True
    args: Optional[dict] = None
    result: Optional[Any] = None
    error: Optional[str] = None
    text: Optional[str] = None
    device_id: Optional[str] = None
    client_id: Optional[str] = None


class AnswerIn(BaseModel):
    action_id: Optional[str] = None     # 3.8.8: which action of a task card
    choice: Optional[str] = None
    approve: Optional[bool] = None
    text: Optional[str] = None

class ToTaskIn(BaseModel):
    machine_id: Optional[str] = None

class ReadIn(BaseModel):
    seq: int


def mount(app, chat: Chat, auth) -> None:
    from fastapi import Depends, HTTPException
    from fastapi.responses import StreamingResponse

    dep = [Depends(auth)]

    @app.get("/api/chat", dependencies=dep)
    async def chat_history(limit: int = 60, before: Optional[int] = None):
        return chat.history(limit, before)

    @app.get("/api/chat/summary", dependencies=dep)
    async def chat_summary():
        return chat.summary()

    @app.post("/api/chat/read", dependencies=dep)
    async def chat_read(body: ReadIn):
        return chat.mark_read(body.seq)

    @app.post("/api/chat/device_result", dependencies=dep)
    async def chat_device_result(body: DeviceResultIn):   # v3.9.28: a result the phone produced on its own
        return chat.device_result(body.model_dump())

    @app.post("/api/chat/send", dependencies=dep)
    async def chat_send(body: ChatIn):
        if not body.text.strip() and not body.attachments:
            raise HTTPException(400, "empty message")
        from . import phone_target as _pt
        from . import machine_fallback as _mf
        fb = None
        if body.machine_id and _pt.is_phone(body.machine_id):   # v4.0.8 「我的 iPhone」
            err = _pt.check(chat.store, body.machine_id)
            if err:
                raise HTTPException(400, err)
        elif body.machine_id:   # v4.0.21: an unknown / offline computer -> the default one (never 404)
            try:
                mid, fb = await _mf.resolve_request(chat.sessions, body.machine_id, chat.settings)
            except _mf.NoMachineOnline as e:
                raise HTTPException(503, str(e))
            body.machine_id = mid
        q: asyncio.Queue = asyncio.Queue()
        if fb:   # shown at once (status line) and handed to the task it starts (a line on the task)
            q.put_nowait(("status", {"text": fb["text"], "machine_fallback": fb}))
        state = {"gone": False, "replies": []}   # v3.9.20: the app left before the reply was written

        async def on_event(kind, data):
            if kind == "message" and isinstance(data, dict) and data.get("role") == "assistant":
                state["replies"].append(data)
            await q.put((kind, data))

        async def run():
            try:
                quote = None
                if body.quote:   # v3.9.57
                    bots = getattr(app.state, "bots", None)
                    quote = bots.quote(body.quote, chat) if bots else chat.quote(body.quote)
                return await chat.send(body.text, body.attachments, body.machine_id, body.mode, on_event, quote=quote,
                                       machine_note=fb)
            except Exception as e:  # noqa: BLE001  never silent
                log.exception("chat send")
                m = chat.add("assistant", "text", f"出错了：{type(e).__name__}: {str(e)[:160]}", {"error": True})
                state["replies"].append(m)
                await q.put(("message", m))
            finally:
                await q.put(None)
                if state["gone"] and body.stream:
                    for m in state["replies"][-1:]:
                        with contextlib.suppress(Exception):
                            await chat.push_reply(m)
        job = chat.background(run())   # the reply finishes and is stored even if this client goes away
        if not body.stream:
            await job
            events = []
            while not q.empty():
                it = q.get_nowait()
                if it:
                    events.append({"event": it[0], "data": it[1]})
            return {"events": events, "messages": [e["data"] for e in events if e["event"] in ("user", "message", "task")]}

        async def gen():
            finished = False
            try:
                yield ": ok\n\n"
                while True:
                    it = await q.get()
                    if it is None:
                        finished = True
                        yield "event: done\ndata: {}\n\n"
                        break
                    yield f"event: {it[0]}\ndata: {json.dumps(it[1], ensure_ascii=False)}\n\n"
            finally:
                if not finished:   # the client went away (app in the background): the reply goes out by Bark
                    state["gone"] = True
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/chat/messages/{mid}/push", dependencies=dep)
    async def chat_push(mid: str):
        """v3.9.20: the iOS app got the reply while it was already in the background: push it (Bark)."""
        m = chat.get(mid)
        if not m:
            raise HTTPException(404)
        return {"pushed": await chat.push_reply(m)}

    @app.post("/api/chat/cancel", dependencies=dep)
    async def chat_cancel():
        return {"cancelled": chat.cancel()}

    @app.post("/api/chat/messages/{mid}/answer", dependencies=dep)
    async def chat_answer(mid: str, body: AnswerIn):
        try:
            return await chat.answer(mid, body.choice, body.approve, body.text, body.action_id)
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.delete("/api/chat/messages/{mid}", dependencies=dep)
    async def chat_delete(mid: str):
        try:
            return chat.delete_message(mid)
        except KeyError:
            raise HTTPException(404)
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/chat/messages/{mid}/to_engine", dependencies=dep)
    async def chat_to_engine(mid: str):
        try:
            return await chat.to_engine(mid)
        except KeyError:
            raise HTTPException(404, "no engine offer on this message")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/chat/messages/{mid}/to_task", dependencies=dep)
    async def chat_to_task(mid: str, body: ToTaskIn):
        try:
            mach = body.machine_id
            if mach and not chat.store.machine(mach):   # v4.0.21: a stale computer id -> the default one
                from . import machine_fallback as _mf
                try:
                    mach, _n = await _mf.resolve_request(chat.sessions, mach, chat.settings)
                except _mf.NoMachineOnline as e:
                    raise HTTPException(503, str(e))
            return await chat.to_task(mid, mach)
        except KeyError:
            raise HTTPException(404, "no task offer on this message")


# v3.9.24 prompt management: the chat's originals, shown and restored in 设置 › 提示词
try:
    from agent_runtime import prompts as _prompts_reg
    _prompts_reg.register("chat", "小秘聊天", SYSTEM, "聊天回复的系统提示词；可用占位符 {name} {now} {tools}，写错占位符时自动回到原版")
    _prompts_reg.register("chat_route", "聊天分流", ROUTE_PROMPT, "判断一句话是聊天还是交给电脑做")
    _prompts_reg.register("chat_summary", "聊天滚动摘要", SUMMARY_PROMPT, "长聊天的滚动摘要")
except Exception:  # noqa: BLE001
    pass
