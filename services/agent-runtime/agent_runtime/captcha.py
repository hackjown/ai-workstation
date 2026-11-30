"""Precise captcha / slider / human-verification detection (v4.0.02, AIW_CAPTCHA_STRICT, default on).

Why: a 中国电信金豆签到 script ran in a terminal; the screen showed only a BrowserOS new tab and the terminal, yet
the user got a Bark push 「页面/接口返回了「滑块」：在电脑桌面的浏览器里拖动滑块…」. The old rule matched the bare
keyword 「滑块」 (escalate.BLOCKED) against every step's result text plus the vision model's description of the
screen, which quotes the terminal's visible text (script log lines such as "获取滑块参数" / "slider ok"). Two look
steps (screenshot / bos_tabs) later the runtime asked the user to take over the desktop.

The rules now (pure functions, tested in tests/test_v4002_captcha_detect.py):
* Never from the agent's own command, a script's source, file contents being read (cat/grep/sed/head/tail …),
  code lines, JSON / query keys ("slider": …, "captcha": false, need_captcha=0, ?captcha_id=), URLs, negations
  ("无需滑块", "no captcha"), success lines ("滑块验证通过", "captcha solved") or log-style lines.
* Shell / API output: only an explicit blocking signal ("需要滑块验证", "请完成安全验证", "captcha required",
  RGV587 / FAIL_SYS_USER_VALIDATE / x5sec / punish …) in a command that did not succeed, and then the AGENT is told
  (it can retry, use the script's own retry or another API); the user is asked only after it keeps coming back.
* Page (BrowserOS / browser tools): a captcha widget in the DOM (geetest, tcaptcha, aliyun nc_, hcaptcha,
  recaptcha, turnstile, yidun …), the widget's own instruction label ("请按住滑块，拖动到最右边"), or a short page
  dominated by a verification prompt. A long page that mentions 验证码 in passing is not a wall.
* The vision model's screen description is only a candidate (it describes a visible widget, not a word).
* Before any takeover the current screen is checked again (loop._wall_visible); nothing visible -> no takeover.
"""
from __future__ import annotations

import os
import re
from typing import Optional


def strict() -> bool:
    """AIW_CAPTCHA_STRICT=0 brings back the pre-4.0.02 keyword rule."""
    return str(os.environ.get("AIW_CAPTCHA_STRICT", "1")).strip().lower() not in ("0", "false", "off", "no")


def shell_repeats() -> int:
    """How many times the same API/shell wall may come back (the agent told each time) before the user is asked."""
    try:
        return max(1, int(os.environ.get("AIW_CAPTCHA_SHELL_REPEATS", "3") or 3))
    except ValueError:
        return 3


# ---------------------------------------------------------------- what a match must not be
_NEG_BEFORE = re.compile(r"(无|没有|没|未|不|免|非|跳过|无需|不需|不用|绕过|关闭|禁用|\bno\b|\bnot\b|\bnon\b|without|"
                         r"\bskip(ped|ping)?\b|bypass(ed)?|disabled?|\bw/o\b)[\s\w\-:：（(]{0,6}$", re.I)
_OK_AFTER = re.compile(r"^[\s\w\u4e00-\u9fff]{0,4}?\s*(验证)?\s*(已?通过|成功|已完成|完成了|ok\b|passed|success|solved|"
                       r"bypassed|not (required|needed|present|found|shown)|[:：=]\s*[\"']?(false|0|null|none|no|off|ok|"
                       r"pass|success))", re.I)
_CODE_LINE = re.compile(r"^\s*(const|let|var|import|from|def|class|function|export|return|async|await|if|elif|else|for|"
                        r"while|try|except|catch|print|console\.|logger\.|log\.|self\.|this\.|#|//|\*|/\*|<!--|@)\b|"
                        r"^\s*(#|//|/\*|\*)|^[\w./-]+:\d+[:-]|\bre\.compile\(|new RegExp|=>|\bif\s*\(")
_KEY_USE = re.compile(r"[\"'`]?[\w.-]*(captcha|slider|slide|verify|geetest|滑块|验证码|人机)[\w.-]*[\"'`]?\s*[:=]|"
                      r"[?&][\w.-]*(captcha|slider|slide|verify)[\w.-]*=", re.I)
_URL = re.compile(r"\b(https?|wss?|file)://\S+|\bwww\.\S+|(?<![\w/])[\w.-]+\.(com|cn|net|org|io)(/\S*)?", re.I)
_LOG_LINE = re.compile(r"^\s*[\[【(]?\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}:\d{2}:\d{2}|"
                       r"(INFO|DEBUG|TRACE|WARN(ING)?|ERROR|FATAL|CRITICAL|NOTICE)\b)|^\s*[\[【][^\]】\n]{1,16}[\]】]", re.I)
_PROMPT_LINE = re.compile(r"^\s*(\$|#|>>>|\.\.\.|%|❯|➜|PS [A-Z]:\\|[\w.-]+@[\w.-]+[:\s~])")


def _noise(line: str, start: int, end: int, allow_log: bool = False) -> bool:
    """True when the match at line[start:end] is not a wall: code, a key, a URL, a negation, a success or a log line."""
    if _CODE_LINE.search(line) or _PROMPT_LINE.search(line):
        return True
    if not allow_log and _LOG_LINE.search(line):
        return True
    for m in _URL.finditer(line):
        if m.start() <= start < m.end():
            return True
    for m in _KEY_USE.finditer(line):
        if m.start() <= start < m.end() + 1 or m.start() <= end <= m.end():
            return True
    pre = re.split(r"[。；;!！?？,，\n|]", line[max(0, start - 16):start])[-1]
    if _NEG_BEFORE.search(pre):
        return True
    if _OK_AFTER.search(line[end:end + 24]):
        return True
    return False


def first_hit(rx: "re.Pattern", text: str, allow_log: bool = False, max_lines: int = 4000) -> str:
    for line in str(text or "").splitlines()[:max_lines]:
        for m in rx.finditer(line):
            if not _noise(line, m.start(), m.end(), allow_log):
                return m.group(0)
    return ""


# ---------------------------------------------------------------- shell / API output
# an explicit "you must verify" answer (a response message, an error line), not a mention of the word
REQUIRE = re.compile(
    r"(需要|需|请|必须|要求)(先)?(进行|完成|通过)?\s*(滑块|安全|人机|图形|行为|身份|拼图)?\s*(验证码?|校验)|"
    r"请(先)?(按住|拖动|拖拽|滑动)(下方|左侧|右侧)?滑块|拖动滑块(完成|以|进行)|完成(滑块|拼图|安全|人机)验证|"
    r"触发(了)?(风控|安全验证|滑块验证|人机验证|验证码)|(滑块|安全|人机)验证(失败|未通过|不通过)|验证码(错误|失效|已过期)|"
    r"操作(过于)?频繁|访问(过于)?频繁|请求(过于)?频繁|"
    r"captcha[\s_-]*(is\s+)?(required|needed)|requires?\s+(a\s+)?captcha|(verification|challenge)\s+required|"
    r"please\s+(complete|solve|pass)\s+(the\s+)?(security\s+check|captcha|verification|challenge|puzzle)|"
    r"verify\s+(that\s+)?you\s+are\s+(a\s+)?human|are\s+you\s+a\s+robot|too\s+many\s+requests", re.I)
RISK = re.compile(r"RGV587(_ERROR)?|FAIL_SYS_USER_VALIDATE|FAIL_SYS_SESSION_EXPIRED|FAIL_SYS_TOKEN_EX\w*|_____tmd_____|"
                  r"x5secdata|x5sec=|/punish\?|punish\.(htm|html)|baxia-?punish|\bbx-?(punish|captcha)\b|"
                  r"登录已过期|登录失效|请重新登录|请先登录|session expired|please log ?in again", re.I)
_FAILED = re.compile(r"[\"']?(success|ok|succeed|result|flag)[\"']?\s*[:=]\s*[\"']?(false|0|no)\b|"
                     r"[\"']?(code|errcode|err_code|errno|resultCode|result_code|ret|retcode|status|statusCode)[\"']?\s*[:=]\s*"
                     r"[\"']?(-?[1-9]\d*|[A-Z_]{4,}[\w:]*)|HTTP/[\d.]+\s+[45]\d\d|\bstatus[:= ]+[45]\d\d\b|"
                     r"失败|错误|异常|拦截|拒绝|\berror\b|\bfail(ed|ure)?\b|denied|forbidden|blocked|\b40[13]\b|\b429\b", re.I)
# the command only shows files / source: whatever it prints is code or a log, never a live answer
_READER = re.compile(r"^\s*(sudo\s+)?(cat|tac|less|more|head|tail|grep|egrep|fgrep|rg|ag|ack|sed|awk|nl|bat|batcat|strings|"
                     r"diff|wc|vi|vim|nano|view|find|ls|tree|jq|yq|file|stat|od|xxd|hexdump|"
                     r"git\s+(diff|show|log|grep|blame|cat-file)|python3?\s+-m\s+json\.tool)\b", re.I)


def _programs(command: str) -> list[str]:
    segs = re.split(r"&&|\|\||;|\n", str(command or ""))
    out = []
    for s in segs:
        s = s.strip()
        if not s or re.match(r"^(cd|export|source|\.|set|unset|echo|printf|true|sleep)\b", s):
            continue
        out.append(s)
    return out


def reads_files(command: str) -> bool:
    """The command's first real program only shows a file / source (cat x.js, grep -rn 滑块 ., sed -n 1,80p a.py)."""
    progs = _programs(command)
    return bool(progs) and bool(_READER.match(progs[0].split("|")[0]))


def kind_of(word: str) -> str:
    w = word or ""
    if re.search(r"登录|log ?in|SESSION_EXPIRED|TOKEN_EX", w, re.I):
        return "login"
    if re.search(r"滑块|拖动|拖拽|滑动|slide|slider|nocaptcha|拼图|puzzle", w, re.I):
        return "slider"
    if RISK.search(w) or re.search(r"punish|baxia|风控|频繁|too many", w, re.I):
        return "risk"
    return "captcha"


def shell_wall(output: str, ok: bool = True, command: str = "") -> tuple[str, str]:
    """('', '') or (words, kind) when a shell / API / connector output is an explicit verification wall.
    Needs a blocking phrase outside code/keys/negations AND a failed command (exit != 0 or an error in the answer).
    The caller tells the agent first; it is never an immediate takeover."""
    if not output or reads_files(command):
        return "", ""
    cmd = str(command or "").strip()
    lines = []
    for line in str(output).splitlines()[:4000]:
        if cmd and len(line.strip()) >= 4 and (line.strip().lstrip("+ ").strip() in cmd or cmd[:60] in line):
            continue   # the command echoed back (set -x, a tee of the script line)
        lines.append(line)
    text = "\n".join(lines)
    risk = first_hit(RISK, text, allow_log=True)
    if risk:
        return risk, kind_of(risk)          # a risk-control token is an error answer by itself
    word = first_hit(REQUIRE, text, allow_log=True)
    if not word:
        return "", ""
    if ok and not _FAILED.search(text):
        return "", ""                       # the command succeeded and nothing in it failed: a passing log line
    return word, kind_of(word)


# ---------------------------------------------------------------- page (DOM / accessibility text)
WIDGET = re.compile(
    r"geetest[_-]|gt[_-]?(slider|panel|holder|captcha)|static\.geetest\.com|gcaptcha4|"
    r"tcaptcha|TCaptcha|captcha\.qq\.com|turing\.captcha\.qcloud|t\.captcha\.qq|"
    r"\bnc[_-](wrapper|scale|container|iconfont|lang|1_wrapper|bg)|nc_\d+_wrapper|aliyuncaptcha|aliyun[_-]captcha|"
    r"baxia-dialog|J_MIDDLEWARE_FRAME|\bnocaptcha\b|"
    r"h-captcha|hcaptcha\.com/|\bhcaptcha\b|g-recaptcha|recaptcha/api|grecaptcha|recaptcha-anchor|rc-anchor|"
    r"challenges\.cloudflare\.com|cf-turnstile|cf-chl-|turnstile/v0|"
    r"yidun[_-]|dun\.163\.com|necaptcha|"
    r"captcha[_-](slider|puzzle|widget|iframe|container|modal|dialog|box)|slide[_-]?verify|verify[_-]?slider|"
    r"\bsliderCaptcha\b|\bslide[_-]?captcha\b", re.I)
# the widget's own label: only a live captcha puts these words on a page
LABEL = re.compile(
    r"刷新验证码|请?按住滑块|拖动到最右|向右(拖动|滑动)(滑块)?(完成|以)|拖动(下方|左侧)?滑块(完成|以)?(拼图|验证)?|"
    r"请完成(下方|以下)?(拼图|安全)验证|请依次点击|拖动拼图|滑动完成拼图|"
    r"verify you are human|i'?m not a robot|slide to (verify|complete)|drag the slider|complete the puzzle", re.I)
# weak words: a wall only on a short page that is about little else
WEAK = re.compile(
    r"验证码|人机|滑块|安全验证|身份验证|行为验证|风控|风险提示|操作频繁|访问频繁|请求频繁|账号异常|"
    r"captcha|recaptcha|hcaptcha|turnstile|human check|are you a robot|security check|checking your browser|"
    r"just a moment|attention required|too many requests|access denied", re.I)
_SMS = re.compile(r"(获取|发送|输入|短信|手机)验证码|验证码已发送|\d+\s*秒后重新获取|(get|send)\s+(verification\s+)?code", re.I)
SHORT_PAGE = 420   # visible chars


def _visible(text: str) -> str:
    t = re.sub(r"\b(ref|e)\d+\b|\[\w+=[^\]]*\]|[\"'`]", " ", str(text or ""))
    return re.sub(r"\s+", "", t)


def page_wall(text: str) -> tuple[str, str, str]:
    """('', '', '') or (word, kind, evidence) for a page's DOM / accessibility text.
    evidence: 'widget' (captcha DOM marker) | 'label' (the widget's own instruction) | 'risk' (a punish/x5sec page)
    | 'text' (a short page dominated by a verification prompt)."""
    t = str(text or "")
    if not t.strip():
        return "", "", ""
    m = WIDGET.search(t)
    if m:
        slider = re.search(r"slid|nc[_-]|nc_\d|nocaptcha|geetest|gt[_-]|gcaptcha|tcaptcha|captcha\.q|yidun|dun\.163|necaptcha|"
                           r"aliyun|baxia|J_MIDDLEWARE", m.group(0), re.I)
        return m.group(0), "slider" if slider else "captcha", "widget"
    w = first_hit(LABEL, t)
    if w:
        return w, kind_of(w) if kind_of(w) != "risk" else "captcha", "label"
    w = first_hit(RISK, t)
    if w:
        return w, kind_of(w), "risk"
    if len(_visible(t)) <= SHORT_PAGE:
        for line in t.splitlines()[:200]:
            for mm in WEAK.finditer(line):
                if _SMS.search(line) or _noise(line, mm.start(), mm.end()):
                    continue
                return mm.group(0), kind_of(mm.group(0)), "text"
    return "", "", ""


# ---------------------------------------------------------------- the vision description (a candidate only)
VISION = re.compile(
    r"(滑块|拼图|图形|人机|安全|行为)验证(码)?(弹窗|窗口|对话框|组件|框|界面|页面)|滑块(验证码)?(弹窗|组件|拼图)|验证码(弹窗|对话框|图片)|"
    r"captcha\s+(widget|dialog|popup|pop-up|challenge|box|iframe|modal|puzzle|image)|slider\s+(captcha|puzzle|verification)|"
    r"puzzle\s+(captcha|piece|slider)|recaptcha\s+checkbox|i'?m not a robot|cloudflare\s+(challenge|turnstile)|"
    r"verify you are human|security verification (dialog|popup|page)", re.I)
_TERMINAL = re.compile(r"terminal|终端|konsole|xterm|gnome-terminal|shell|command line|命令行|bash|zsh|vs ?code|editor|编辑器", re.I)


def vision_candidate(desc: str) -> str:
    """The vision text describes a visible captcha widget (not a word in a terminal / editor): its words, else ''."""
    for line in str(desc or "").splitlines()[:200]:
        if _TERMINAL.search(line) and not re.search(r"browser|浏览器|chrome|chromium|firefox|edge|网页|page", line, re.I):
            continue
        for m in VISION.finditer(line):
            if not _noise(line, m.start(), m.end(), allow_log=True):
                return m.group(0)
    return ""


VERIFY_PROMPT = (
    "Look ONLY at what is visible on this screenshot of a desktop. Is a captcha / slider puzzle / image puzzle / "
    "'I am not a robot' checkbox / Cloudflare or similar human-verification WIDGET visibly shown inside a browser "
    "window right now? Text in a terminal, an editor, logs, code or a chat does NOT count; a normal page or a new "
    "tab page does NOT count; an SMS-code input field does NOT count. Answer with one line of JSON only: "
    "{\"visible\": true|false, \"kind\": \"slider|captcha|login|none\", \"where\": \"short description\"}")


def parse_verify(answer: str) -> Optional[bool]:
    """True / False from the vision model's answer to VERIFY_PROMPT, None when it cannot be read."""
    a = str(answer or "")
    m = re.search(r"[\"']?visible[\"']?\s*[:=]\s*[\"']?(true|false|yes|no)", a, re.I)
    if m:
        return m.group(1).lower() in ("true", "yes")
    if re.search(r"^\s*(no|false|否|没有|不是)\b", a, re.I):
        return False
    if re.search(r"^\s*(yes|true|是|有)\b", a, re.I):
        return True
    return None


# the user's answer after a takeover that says there was nothing to do
NOTHING_THERE = re.compile(r"没有(验证|滑块|验证码|弹窗)|没看到|看不到|不存在|误报|误判|根本没有|nothing (there|to do)|"
                           r"no (captcha|slider)|false alarm|there is no", re.I)
