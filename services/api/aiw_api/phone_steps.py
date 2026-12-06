"""v4.0.22 手机定时操作 (scheduled iPhone control): the `phone` step kind of an automation recipe and its replayer.

A phone recipe is an ordered list of steps that replays on the user's iPhone through the device bridge's ui.control
calls (ui_open_app / ui_tree / ui_tap / ui_type / ui_swipe / ui_key, the same ones an iPhone task's agent uses) with
ZERO model calls. A step that no longer works gets the existing single-step repair (automation_steps.Replayer.repair:
one narrow model call per attempt) with the phone's current accessibility tree as the page text; a repaired run is
saved as the next recipe version, exactly like a computer recipe.

Step format ({"kind": "phone", "op": …}; any step may add "expect": "签到成功|已签到"):
  open_app    {"app": "什么值得买", "bundle_id": "com.smzdm.client.ios"}   (bundle from APPS when only app is given;
              an unknown app is opened through Spotlight: home → swipe down → type the name → tap the result)
  tap         {"label": "签到", "x": 0.86, "y": 0.07}      label = the element's AX label (| separates alternatives);
              x / y = fallback position as a 0-1 ratio of the screen, used only when no element matches the label
  long_press  {"label": "签到", "duration": 1000, "x": …, "y": …}
  type        {"text": "{{query}}", "label": "搜索", "enter": false}   (label = the field; none = the focused field)
  swipe       {"direction": "up|down|left|right"}
  key         {"key": "home|back|…"}
  wait        {"seconds": 2}
  expect      {"text": "签到成功|已签到", "timeout": 6}        the screen (AX tree) must show it
  draw        {"strokes": [[[x,y],…],…], "canvas": "auto" | [x,y,w,h]}   (v4.0.23 画面模式) strokes are canvas-relative
              0-1; canvas "auto" = found again on the current screen (toolbars differ between phones), or a ratio rect
              of the screen. Visual check: the drawn region's pixels must change (region_change > 0) when the phone
              can measure it.
  drag        {"path": [[x,y],…], "hold_ms": 120, "duration_ms": 700, "human": false}   path = 0-1 screen ratios
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from typing import Any, Optional

log = logging.getLogger("aiw.phone_steps")

OPS = ("open_app", "tap", "long_press", "type", "swipe", "key", "wait", "expect", "draw", "drag")
KEYS = ("home", "back", "app_switcher", "lock", "volume_up", "volume_down", "enter", "delete")
LOCKED_TEXT = "手机已锁屏，无法执行"
# common apps: name -> bundle id (the agent's iPhone prompt has the same list; 什么值得买 verified on the App Store
# lookup / several bundle-id lists: com.smzdm.client.ios)
APPS = {
    "什么值得买": "com.smzdm.client.ios", "值得买": "com.smzdm.client.ios", "smzdm": "com.smzdm.client.ios",
    "微信": "com.tencent.xin", "企业微信": "com.tencent.ww", "qq": "com.tencent.mqq", "支付宝": "com.alipay.iphoneclient",
    "淘宝": "com.taobao.taobao4iphone", "京东": "com.360buy.jdmobile", "拼多多": "com.xunmeng.pinduoduo",
    "美团": "com.meituan.imeituan", "抖音": "com.ss.iphone.ugc.Aweme", "小红书": "com.xingin.discover",
    "哔哩哔哩": "tv.danmaku.bilianime", "b站": "tv.danmaku.bilianime", "微博": "com.sina.weibo",
    "网易云音乐": "com.netease.cloudmusic", "设置": "com.apple.Preferences", "safari": "com.apple.mobilesafari",
    "相机": "com.apple.camera", "照片": "com.apple.mobileslideshow", "信息": "com.apple.MobileSMS",
    "电话": "com.apple.mobilephone", "日历": "com.apple.mobilecal", "提醒事项": "com.apple.reminders",
    "备忘录": "com.apple.mobilenotes", "地图": "com.apple.Maps", "app store": "com.apple.AppStore",
}
BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z0-9.\-]+$")
TREE_LINE_RE = re.compile(r'^\[(\d+)\]\s*([A-Za-z][\w.-]*)?\s*(?:"(.*?)"(?=\s+value=|\s+\(|\s+tap|\s*$))?\s*'
                          r'(?:value="(.*?)"(?=\s+\(|\s+tap|\s*$))?\s*(?:\((-?\d+),(-?\d+),(\d+),(\d+)\))?\s*(tap)?\s*$')

PHONE_REPAIR_SYSTEM = """你在修复一个 iPhone 自动化配方里坏掉的一步。这个配方以前每一步都跑通过，现在其中一步失败了（App 改版、按钮换了名字或位置）。
只修这一步：给出 1-3 个替换步骤，替换掉失败的那一步，之后的步骤会照原样继续执行。不要重做整个任务，不要改前后的步骤。
screen_text 是 iPhone 当前前台 App 的无障碍控件树，每行：[序号] 角色 "label" value="…" (x,y,宽,高) tap(可点)。
只输出 JSON：{"steps": [...], "reason": "一句话说明哪里变了、怎么改的"}；修不了就输出 {"steps": [], "reason": "原因"}。
步骤格式（只能用这些）：
  {"kind":"phone","op":"open_app","app":"App 名","bundle_id":"com.xxx"}
  {"kind":"phone","op":"tap","label":"控件树里元素的 label（可用 | 分隔几个）"}
  {"kind":"phone","op":"long_press","label":"…","duration":1000}
  {"kind":"phone","op":"type","text":"…","label":"输入框的 label（可选）"}
  {"kind":"phone","op":"swipe","direction":"up|down|left|right"}
  {"kind":"phone","op":"key","key":"home|back"}
  {"kind":"phone","op":"wait","seconds":2}
  {"kind":"phone","op":"expect","text":"屏幕上应出现的文字（| 分隔）"}
  （draw / drag 是画画/拖动的轨迹步骤，原样保留，不要改写）
tap / long_press 找不到 label 时可加 "x"、"y"（0-1 的屏幕比例）作为后备位置。任一步可加 "expect"。
label 要用 screen_text 里真实存在的文字；不要编造。保密值只能原样写占位符，如 {{password}}。"""


def _s(v) -> str:
    return str(v or "").strip()


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def bundle_for(app: str) -> str:
    a = _s(app)
    if not a:
        return ""
    if BUNDLE_RE.match(a) and not re.search(r"[\u4e00-\u9fff]", a):
        return a
    return APPS.get(a.lower()) or APPS.get(a) or ""


def normalize(st: Any) -> Optional[dict]:
    """A phone step from a recipe / a model answer / the review screen -> canonical dict (no expect), or None."""
    if not isinstance(st, dict):
        return None
    op = _s(st.get("op")).lower().replace("-", "_")
    op = {"open": "open_app", "launch": "open_app", "click": "tap", "longpress": "long_press", "press": "long_press",
          "input": "type", "sleep": "wait", "assert": "expect", "check": "expect"}.get(op, op)
    out: dict = {"kind": "phone", "op": op}
    if op == "open_app":
        app, bid = _s(st.get("app") or st.get("name"))[:60], _s(st.get("bundle_id") or st.get("bundle"))[:155]
        if bid and not BUNDLE_RE.match(bid):
            bid = ""
        bid = bid or bundle_for(app)
        if not app and not bid:
            return None
        if app:
            out["app"] = app
        if bid:
            out["bundle_id"] = bid
    elif op in ("tap", "long_press"):
        label = _s(st.get("label") or st.get("text"))[:120]
        x, y = _num(st.get("x")), _num(st.get("y"))
        if label:
            out["label"] = label
        if x is not None and y is not None and 0 <= x <= 1 and 0 <= y <= 1:
            out["x"], out["y"] = round(x, 4), round(y, 4)
        if "label" not in out and "x" not in out:
            return None
        if op == "long_press":
            d = _num(st.get("duration") or st.get("long_ms"))
            out["duration"] = int(min(5000, max(300, d))) if d is not None else 1000
    elif op == "type":
        t = st.get("text")
        if not isinstance(t, str) or not t:
            return None
        out["text"] = t[:2000]
        if _s(st.get("label")):
            out["label"] = _s(st["label"])[:120]
        if st.get("enter"):
            out["enter"] = True
    elif op == "swipe":
        d = _s(st.get("direction")).lower()
        if d not in ("up", "down", "left", "right"):
            return None
        out["direction"] = d
    elif op == "key":
        k = _s(st.get("key")).lower()
        if k not in KEYS:
            return None
        out["key"] = k
    elif op == "wait":
        s = _num(st.get("seconds") or st.get("s"))
        out["seconds"] = round(min(60.0, max(0.0, s if s is not None else 1.0)), 2)
    elif op == "draw":
        strokes = _rel_polys(st.get("strokes"), 120, 2000)
        if not strokes:
            return None
        out["strokes"] = strokes
        cv = st.get("canvas")
        if isinstance(cv, (list, tuple)) and len(cv) == 4 and all(_num(v) is not None and 0 <= _num(v) <= 1 for v in cv):
            out["canvas"] = [round(float(v), 4) for v in cv]
        else:
            out["canvas"] = "auto"
        if st.get("speed") and _num(st.get("speed")):
            out["speed"] = round(min(2500.0, max(60.0, _num(st["speed"]))), 1)
    elif op == "drag":
        path = _rel_polys([st.get("path")], 1, 80)
        if not path or len(path[0]) < 2:
            return None
        out["path"] = path[0]
        hold, dur = _num(st.get("hold_ms")), _num(st.get("duration_ms"))
        out["hold_ms"] = int(min(3000, max(0, hold))) if hold is not None else 120
        out["duration_ms"] = int(min(8000, max(100, dur))) if dur is not None else 700
        if st.get("human"):
            out["human"] = True
    elif op == "expect":
        t = _s(st.get("text") or st.get("expect"))[:300]
        if not t:
            return None
        out["text"] = t
        tmo = _num(st.get("timeout"))
        if tmo is not None:
            out["timeout"] = round(min(30.0, max(0.0, tmo)), 1)
        return out
    else:
        return None
    return out


def _rel_polys(v: Any, max_polys: int, max_pts: int) -> list:
    """[[[x,y],…],…] with every value in 0-1 (rounded to 4 places); bad points dropped; capped."""
    out = []
    for poly in (v or [])[:max_polys] if isinstance(v, list) else []:
        pts = []
        for p in (poly or [])[:max_pts] if isinstance(poly, list) else []:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                x, y = _num(p[0]), _num(p[1])
                if x is not None and y is not None and -0.05 <= x <= 1.05 and -0.05 <= y <= 1.05:
                    pts.append([round(min(1.0, max(0.0, x)), 4), round(min(1.0, max(0.0, y)), 4)])
        if pts:
            out.append(pts)
    return out


def _decimate(pts: list, step: float) -> list:
    """Keep a point every `step` (in the points' units) plus the last one: recipes stay small."""
    import math
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    for p in pts[1:-1]:
        if math.dist(p, out[-1]) >= step:
            out.append(p)
    out.append(pts[-1])
    return out


def describe(st: dict) -> str:
    op = st.get("op")
    lbl = st.get("label") or (f"({st.get('x')},{st.get('y')})" if st.get("x") is not None else "")
    if op == "open_app":
        return f"📱 打开 {st.get('app') or st.get('bundle_id')}"
    if op == "tap":
        return f"📱 点「{lbl}」"
    if op == "long_press":
        return f"📱 长按「{lbl}」"
    if op == "type":
        return f"📱 输入 {str(st.get('text'))[:40]}" + (f"（{st['label']}）" if st.get("label") else "")
    if op == "swipe":
        return "📱 " + {"up": "上滑", "down": "下滑", "left": "左滑", "right": "右滑"}.get(st.get("direction"), "滑动")
    if op == "key":
        return f"📱 按键 {st.get('key')}"
    if op == "wait":
        return f"📱 等 {st.get('seconds')} 秒"
    if op == "expect":
        return f"📱 确认屏幕出现「{st.get('text')}」"
    if op == "draw":
        return f"📱 画 {len(st.get('strokes') or [])} 笔（画布相对坐标）"
    if op == "drag":
        return f"📱 拖动（{len(st.get('path') or [])} 个点）"
    return f"📱 {op}"


def is_phone_plan(plan: list) -> bool:
    return bool(plan) and any(isinstance(s, dict) and s.get("kind") == "phone" for s in plan)


def matches(text: str, pat: str) -> bool:
    if not pat:
        return True
    parts = [p.strip() for p in pat.split("|") if p.strip()]
    t = text or ""
    if any(p in t for p in parts):
        return True
    with contextlib.suppress(re.error):
        return bool(re.search(pat, t, re.I))
    return False


# ------------------------------------------------------------------ the AX tree text
def parse_tree(text: str) -> list[dict]:
    out = []
    for ln in str(text or "").splitlines():
        m = TREE_LINE_RE.match(ln.strip())
        if not m:
            continue
        n = {"index": int(m.group(1)), "role": m.group(2) or "", "label": m.group(3) or "", "value": m.group(4) or "",
             "tap": bool(m.group(9))}
        if m.group(5) is not None:
            n["frame"] = tuple(int(m.group(k)) for k in (5, 6, 7, 8))
        out.append(n)
    return out


def screen_size(nodes: list[dict], screen: Any = None) -> tuple[float, float]:
    if isinstance(screen, (list, tuple)) and len(screen) == 2 and all(_num(v) for v in screen):
        return float(screen[0]), float(screen[1])
    w = max([n["frame"][0] + n["frame"][2] for n in nodes if n.get("frame")] or [390])
    h = max([n["frame"][1] + n["frame"][3] for n in nodes if n.get("frame")] or [844])
    return float(max(w, 1)), float(max(h, 1))


def find_node(nodes: list[dict], label: str, near: Optional[tuple] = None, size: Optional[tuple] = None) -> Optional[dict]:
    """The element a step's label means: exact label > label contains > value contains; tappable first; nearest to
    the recorded position (ratio) when several match."""
    pats = [p.strip() for p in str(label or "").split("|") if p.strip()]
    if not pats:
        return None
    best, best_key = None, None
    for n in nodes:
        lab, val = n.get("label") or "", n.get("value") or ""
        score = 0
        for p in pats:
            if lab == p:
                score = max(score, 3)
            elif p in lab:
                score = max(score, 2)
            elif p in val:
                score = max(score, 1)
        if not score:
            continue
        dist = 0.0
        if near and size and n.get("frame"):
            fx, fy, fw, fh = n["frame"]
            cx, cy = (fx + fw / 2) / size[0], (fy + fh / 2) / size[1]
            dist = abs(cx - near[0]) + abs(cy - near[1])
        key = (score, 1 if n.get("tap") else 0, -dist)
        if best_key is None or key > best_key:
            best, best_key = n, key
    return best


def label_at(tree: str, index: Any) -> tuple[str, Optional[tuple], str]:
    """(label, center ratio, role) of tree line `index`."""
    nodes = parse_tree(tree)
    size = screen_size(nodes)
    for n in nodes:
        if index is not None and n["index"] == _num(index):
            c = None
            if n.get("frame"):
                fx, fy, fw, fh = n["frame"]
                c = (round((fx + fw / 2) / size[0], 4), round((fy + fh / 2) / size[1], 4))
            return (n.get("label") or n.get("value") or ""), c, n.get("role") or ""
    return "", None, ""


# ------------------------------------------------------------------ talking to the phone
class PhoneDriver:
    """ui.control calls to one phone through the device hub (no agent, no confirmation card: the user saved this
    recipe and scheduled it). Every call -> (ok, result dict, error)."""

    def __init__(self, hub, device_id: str, ttl: Optional[float] = None):
        self.hub, self.device_id = hub, device_id
        self.ttl = ttl if ttl is not None else float(os.environ.get("AIW_PHONE_STEP_TTL", "45") or 45)
        self.calls: list[tuple] = []

    async def call(self, tool: str, args: Optional[dict] = None, ttl: Optional[float] = None) -> tuple[bool, dict, str]:
        args = dict(args or {})
        self.calls.append((tool, args))
        try:
            if tool in ("ui_lock_state", "ui_unlock"):   # not agent tools: straight to the phone (an old app answers 不支持)
                r = await self.hub._call(tool, args, ttl or self.ttl, self.device_id, False, cap="ui.control")
            else:
                r = await self.hub.call(tool, args, ttl=ttl or self.ttl, device_id=self.device_id)
        except Exception as e:  # noqa: BLE001
            return False, {}, f"{type(e).__name__}: {e}"
        if not isinstance(r, dict):
            return False, {}, "手机没有返回结果"
        if not r.get("ok"):
            return False, r, str(r.get("error") or "手机执行失败")
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        if tool in ("ui_open_app", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_draw", "ui_drag", "ui_pinch"):
            from .device_bridge import ui_action_result
            res = ui_action_result(tool, res)
            if res.get("ok") is False:
                return False, res, str(res.get("error") or "手机执行失败")
        return True, res, ""

    async def tree(self) -> tuple[str, Any]:
        ok, res, _ = await self.call("ui_tree", {"max_nodes": 300})
        if not ok:
            return "", None
        return str(res.get("text") or res.get("tree") or ""), res.get("screen")

    async def screenshot(self) -> Optional[dict]:
        ok, res, _ = await self.call("ui_screenshot", {"max_side": 1280, "quality": 0.7}, ttl=30)
        return res if ok and res.get("jpeg_b64") else None

    async def lock_state(self, wake: bool = True) -> dict:
        """{locked: True/False/None(unknown), …}. wake: the phone turns the screen on and, with no passcode, swipes the
        lock screen away before answering."""
        ok, res, err = await self.call("ui_lock_state", {"wake": bool(wake)},
                                       ttl=float(os.environ.get("AIW_PHONE_LOCK_TTL", "30") or 30))
        if not ok:
            offline = bool(res.get("expired")) if isinstance(res, dict) else False
            return {"locked": None, "error": err, "offline": offline}
        lk = res.get("locked")
        return {**res, "locked": bool(lk) if lk is not None else None}


    async def unlock(self) -> dict:
        """v4.0.22 自动解锁: ask the phone to unlock itself, once. No argument carries a secret: the passcode lives only in
        the phone's Keychain (AutoUnlock.swift). -> {unlocked: bool, reason, error, typed}"""
        ok, res, err = await self.call("ui_unlock", {}, ttl=float(os.environ.get("AIW_PHONE_UNLOCK_TTL", "45") or 45))
        res = dict(res) if isinstance(res, dict) else {}
        # v4.0.23 unlock-fix: `diag` = the phone's keypad-search summary (model, how the keypad was brought up, which
        # process was read, node count, Control Center?, labels, digit key count) - never the passcode or a coordinate
        diag = str(res.get("diag") or "")[:1200]
        if not ok:
            return {"unlocked": False, "reason": str(res.get("reason") or ("unsupported" if "不支持" in err else "error")),
                    "error": str(res.get("error") or err or "手机没有完成解锁"), "typed": bool(res.get("typed")),
                    "offline": bool(res.get("expired")), "diag": diag}
        return {"unlocked": bool(res.get("unlocked")), "reason": str(res.get("reason") or ""),
                "error": str(res.get("error") or ""), "typed": bool(res.get("typed")), "diag": diag}


def _sleep_scale() -> float:
    with contextlib.suppress(ValueError):
        return float(os.environ.get("AIW_PHONE_WAIT_SCALE", "1") or 1)
    return 1.0


# ------------------------------------------------------------------ the replayer
def _replayer_base():
    from .automation_steps import Replayer
    return Replayer


class PhoneReplayer(_replayer_base()):
    """automation_steps.Replayer for phone steps: the same run() loop (step → repair → next), the phone underneath."""

    def __init__(self, driver: PhoneDriver, vals: dict, secret_vals: dict, llm=None, name: str = "",
                 tries: Optional[int] = None, max_repaired: Optional[int] = None):
        super().__init__(None, vals, secret_vals, llm=llm, name=name, setup=[], tries=tries, max_repaired=max_repaired)
        self.driver = driver
        self.tree_text, self.screen = "", None
        self.fresh = False   # tree_text is the screen as it is now (an action's verification read)

    async def page_text(self) -> str:
        t, sc = await self.driver.tree()
        if t:
            self.tree_text, self.screen, self.fresh = t, sc or self.screen, True
        return self.tree_text

    async def _current(self) -> list[dict]:
        if not self.fresh or not self.tree_text:
            await self.page_text()
        return parse_tree(self.tree_text)

    def _took(self, res: dict):
        t = res.get("tree") if isinstance(res.get("tree"), str) else None
        if t:
            self.tree_text, self.fresh = t, True
        else:
            self.fresh = False
        if res.get("screen"):
            self.screen = res["screen"]

    async def _expect(self, pat: str, timeout: float = 6.0) -> bool:
        from . import automation_steps as ST
        end = time.monotonic() + max(0.0, timeout) * _sleep_scale()
        while True:
            if self.fresh and ST.fill(pat, self.vals) and matches(self.tree_text, ST.fill(pat, self.vals)):
                return True
            await self.page_text()
            if matches(self.tree_text, ST.fill(pat, self.vals)):
                return True
            if time.monotonic() >= end:
                return False
            await asyncio.sleep(min(1.0, max(0.05, timeout * _sleep_scale() / 6)))

    async def _open(self, st: dict) -> tuple[bool, str]:
        from . import automation_steps as ST
        bid = st.get("bundle_id") or bundle_for(st.get("app") or "")
        if bid:
            ok, res, err = await self.driver.call("ui_open_app", {"bundle_id": bid})
            self._took(res if isinstance(res, dict) else {})
            return ok, "" if ok else err
        name = ST.fill(st.get("app") or "", self.vals)   # unknown app: Spotlight
        for tool, args in (("ui_key", {"key": "home"}), ("ui_swipe", {"direction": "down"}),
                           ("ui_type", {"text": name})):
            ok, res, err = await self.driver.call(tool, args)
            if not ok:
                return False, f"用搜索打开「{name}」失败：{err}"
            self._took(res)
        await asyncio.sleep(0.8 * _sleep_scale())
        nodes = await self._current()
        n = find_node([x for x in nodes if x.get("role") not in ("searchField", "textField")], name)
        if not n:
            return False, f"搜索里找不到 App「{name}」"
        ok, res, err = await self.driver.call("ui_tap", {"index": n["index"]})
        self._took(res if isinstance(res, dict) else {})
        return ok, "" if ok else err

    async def _tap(self, st: dict, long: bool) -> tuple[bool, str]:
        from . import automation_steps as ST
        label = ST.fill(st.get("label") or "", self.vals)
        args: dict = {}
        if label:
            nodes = await self._current()
            size = screen_size(nodes, self.screen)
            near = (st["x"], st["y"]) if st.get("x") is not None else None
            n = find_node(nodes, label, near, size)
            if n:
                args["index"] = n["index"]
        if "index" not in args:
            if st.get("x") is None:
                return False, f"屏幕上找不到「{label}」"
            nodes = parse_tree(self.tree_text) if self.tree_text else await self._current()
            w, h = screen_size(nodes, self.screen)
            args.update(x=round(st["x"] * w, 1), y=round(st["y"] * h, 1))
        if long:
            args["long_ms"] = int(st.get("duration") or 1000)
        ok, res, err = await self.driver.call("ui_tap", args)
        self._took(res if isinstance(res, dict) else {})
        if not ok:
            return False, err
        return True, "" if "index" in args else f"没找到「{label}」，按记录的位置点了 ({args['x']},{args['y']})" if label else ""

    def _size(self) -> tuple[float, float]:
        return screen_size(parse_tree(self.tree_text), self.screen)

    async def _draw(self, st: dict) -> tuple[bool, str]:
        """v4.0.23: canvas-relative strokes on this phone's canvas (found again when canvas is "auto"), then the
        visual check: the region's pixels must change (when the phone measures it)."""
        from agent_runtime import canvas as _cv
        if not self.tree_text:
            await self.page_text()
        w, h = self._size()
        cv = st.get("canvas")
        if isinstance(cv, list) and len(cv) == 4:
            rect = {"x": cv[0] * w, "y": cv[1] * h, "w": cv[2] * w, "h": cv[3] * h}
        else:
            r = _cv.canvas_rect(self.tree_text, (w, h))
            rect = {k: r[k] for k in ("x", "y", "w", "h")}
        args = {"space": "canvas", "canvas": ",".join(str(round(rect[k], 1)) for k in ("x", "y", "w", "h")),
                "strokes": st["strokes"]}
        if st.get("speed"):
            args["speed"] = st["speed"]
        ok, res, err = await self.driver.call("ui_draw", args, ttl=max(self.driver.ttl, 60))
        self._took(res if isinstance(res, dict) else {})
        if not ok:
            return False, err
        rc = _num(res.get("region_change")) if isinstance(res, dict) else None
        if rc is not None and rc <= 0:
            return False, "画完后画布区域的像素没有变化（可能没进入画布/画笔没选中）"
        return True, ""

    async def _drag(self, st: dict) -> tuple[bool, str]:
        if not self.tree_text:
            await self.page_text()
        w, h = self._size()
        path = [[round(p[0] * w, 1), round(p[1] * h, 1)] for p in st["path"]]
        args = {"space": "screen", "path": path, "hold_ms": st.get("hold_ms", 120),
                "duration_ms": st.get("duration_ms", 700), "human": bool(st.get("human"))}
        ok, res, err = await self.driver.call("ui_drag", args)
        self._took(res if isinstance(res, dict) else {})
        return (True, "") if ok else (False, err)

    async def run_step(self, st: dict) -> tuple[bool, str]:
        from . import automation_steps as ST
        if st.get("kind") != "phone":
            return False, f"{ST.describe(st)}：手机自动化里只能有手机步骤"
        op = st.get("op")
        out = ""
        try:
            if op == "open_app":
                ok, out = await self._open(st)
            elif op in ("tap", "long_press"):
                ok, out = await self._tap(st, op == "long_press")
            elif op == "type":
                args: dict = {"text": ST.fill(st["text"], self.vals), "enter": bool(st.get("enter"))}
                if st.get("label"):
                    n = find_node(await self._current(), ST.fill(st["label"], self.vals))
                    if not n:
                        return False, f"屏幕上找不到输入框「{st['label']}」"
                    args["index"] = n["index"]
                ok, res, out = await self.driver.call("ui_type", args)
                self._took(res if isinstance(res, dict) else {})
            elif op == "swipe":
                ok, res, out = await self.driver.call("ui_swipe", {"direction": st["direction"]})
                self._took(res if isinstance(res, dict) else {})
            elif op == "key":
                ok, res, out = await self.driver.call("ui_key", {"key": st["key"]})
                self._took(res if isinstance(res, dict) else {})
            elif op == "draw":
                ok, out = await self._draw(st)
            elif op == "drag":
                ok, out = await self._drag(st)
            elif op == "wait":
                await asyncio.sleep(float(st.get("seconds") or 0) * _sleep_scale())
                self.fresh, ok = False, True
            elif op == "expect":
                ok = await self._expect(st["text"], float(st.get("timeout", 6)))
                out = "" if ok else f"屏幕上没有「{st['text']}」"
            else:
                ok, out = False, f"不认识的手机步骤 {op}"
            if ok and st.get("expect"):
                ok = await self._expect(st["expect"], float(os.environ.get("AIW_PHONE_EXPECT_WAIT", "5") or 5))
                if not ok:
                    out = f"屏幕上没有「{st['expect']}」"
            if ok and op not in ("wait", "expect"):
                await asyncio.sleep(float(os.environ.get("AIW_PHONE_STEP_PAUSE", "0.6") or 0) * _sleep_scale())
                self.fresh = self.fresh and op != "open_app"
        except Exception as e:  # noqa: BLE001
            ok, out = False, f"{type(e).__name__}: {e}"
        from .automation_steps import scrub
        return ok, scrub(out, self.secrets, self.secret_vals)

    async def repair(self, plan: list[dict], i: int, error: str, earlier: list) -> tuple[Optional[list], str]:
        """The existing one-step repair with the phone's current AX tree as the screen text."""
        from . import automation_steps as ST
        if self.llm is None:
            return None, "没有可用的模型"
        screen = ST.scrub(await self.page_text() or self.tree_text, self.secrets, self.vals)
        prompt = ST.repair_prompt(self.name, plan, i, ST.scrub(error, self.secrets, self.vals), screen,
                                  sorted(self.vals), [], earlier)
        prompt = ST.scrub(prompt, self.secrets, self.vals)
        self.prompts.append(prompt)
        try:
            llm = self.llm() if callable(self.llm) and not hasattr(self.llm, "complete") else self.llm
            raw = await asyncio.wait_for(llm.complete(PHONE_REPAIR_SYSTEM, prompt, 800),
                                         float(os.environ.get("AIW_AUTOMATION_REPAIR_TIMEOUT", "60")))
        except Exception as e:  # noqa: BLE001
            return None, f"模型调用失败：{type(e).__name__}"
        steps, reason = ST.parse_repair(str(raw or ""), set(self.vals), [], plan[i])
        if steps and any(s.get("kind") != "phone" for s in steps):
            return None, "替换步骤不是手机步骤"
        return steps, reason


# ------------------------------------------------------------------ a phone task that worked -> phone steps
def _result_tree(res: Any) -> tuple[str, Any]:
    if isinstance(res, str):
        with contextlib.suppress(ValueError):
            res = json.loads(res)
    if isinstance(res, dict):
        t = res.get("tree") if isinstance(res.get("tree"), str) else res.get("text") if isinstance(res.get("text"), str) else ""
        return (t if t.lstrip().startswith("[") else ""), res.get("screen")
    return "", None


def plan_from_events(events: list[dict]) -> list[dict]:
    """The successful device_ui_* calls of an iPhone task, in order, as phone steps. A tap by index becomes a tap by
    the label that index had in the tree the agent was looking at (plus its position as the fallback)."""
    plan: list[dict] = []
    tree, screen, pending = "", None, None
    for e in events:
        d = e.get("data") or {}
        typ = e.get("type")
        if typ == "agent.decision":
            pending = {"tool": str(d.get("tool") or ""), "args": d.get("args") or {}}
            continue
        if typ != "agent.action_result" or not pending or pending["tool"] != d.get("tool"):
            continue
        tool, a, pending = pending["tool"].replace("device_", "", 1), pending["args"], None
        res = d.get("result")
        ok = bool(d.get("success")) and not (isinstance(res, dict) and res.get("ok") is False)
        st = None
        if ok:
            if tool == "ui_open_app" and a.get("bundle_id"):
                bid = str(a["bundle_id"])
                app = next((k for k, v in APPS.items() if v == bid and re.search(r"[\u4e00-\u9fff]", k)), "")
                st = normalize({"op": "open_app", "bundle_id": bid, "app": app})
            elif tool == "ui_tap":
                lbl, c, _role = label_at(tree, a.get("index")) if a.get("index") is not None else ("", None, "")
                if c is None and _num(a.get("x")) is not None and _num(a.get("y")) is not None:
                    w, h = screen_size(parse_tree(tree), screen)
                    c = (round(float(a["x"]) / w, 4), round(float(a["y"]) / h, 4))
                raw = {"op": "long_press" if a.get("long_ms") else "tap", "label": lbl,
                       "duration": a.get("long_ms")}
                if c:
                    raw.update(x=c[0], y=c[1])
                st = normalize(raw)
            elif tool == "ui_type" and a.get("text"):
                lbl = label_at(tree, a.get("index"))[0] if a.get("index") is not None else ""
                st = normalize({"op": "type", "text": a["text"], "label": lbl, "enter": a.get("enter")})
            elif tool == "ui_swipe":
                dr = a.get("direction")
                if not dr and all(_num(a.get(k)) is not None for k in ("x1", "y1", "x2", "y2")):
                    dx, dy = float(a["x2"]) - float(a["x1"]), float(a["y2"]) - float(a["y1"])
                    dr = ("right" if dx > 0 else "left") if abs(dx) > abs(dy) else ("down" if dy > 0 else "up")
                st = normalize({"op": "swipe", "direction": dr})
            elif tool == "ui_key":
                st = normalize({"op": "key", "key": a.get("key")})
            elif tool in ("ui_draw", "ui_drag"):
                st = _gesture_step(tool, a, res, tree, screen)
        t, sc = _result_tree(res)
        if t:
            tree, screen = t, sc or screen
        if st and not (plan and plan[-1] == st and st["op"] != "type"):
            plan.append(st)
    return plan[:30]


def _gesture_step(tool: str, a: dict, res: Any, tree: str, screen: Any) -> Optional[dict]:
    """v4.0.23: a device_ui_draw / drag of a finished task -> a draw / drag step in canvas-relative / screen-ratio
    coordinates, so the recipe replays on any screen size."""
    from agent_runtime import canvas as _cv
    if isinstance(res, str):
        with contextlib.suppress(ValueError):
            res = json.loads(res)
    res = res if isinstance(res, dict) else {}
    w, h = screen_size(parse_tree(tree), res.get("screen") or screen)
    cr = res.get("canvas_rect") or res.get("canvas")
    rect = _cv.rect_of(cr, (w, h)) if isinstance(cr, (list, tuple, dict)) else None
    try:
        if tool == "ui_draw":
            if rect is None and str(a.get("space") or "").lower() == "canvas":
                r = _cv.canvas_rect(tree, (w, h))
                rect = {k: r[k] for k in ("x", "y", "w", "h")}
            n = _cv.normalize_draw(a, (w, h), rect)
            box = rect or {"x": 0.0, "y": 0.0, "w": w, "h": h}
            strokes = [_cv.to_canvas(_decimate(s, 6.0), box) for s in n["strokes"]]
            auto = rect is not None and (a.get("canvas") in (None, "auto", "canvas", True))
            canvas = "auto" if auto else [round(box["x"] / w, 4), round(box["y"] / h, 4), round(box["w"] / w, 4), round(box["h"] / h, 4)]
            return normalize({"op": "draw", "strokes": strokes, "canvas": canvas, "speed": a.get("speed")})
        n = _cv.normalize_drag(a, (w, h), rect)
        path = [[p[0] / w, p[1] / h] for p in _decimate(n["path"], 8.0)]
        return normalize({"op": "drag", "path": path, "hold_ms": n["hold_ms"], "duration_ms": sum(n["dts"]),
                          "human": a.get("human")})
    except ValueError:
        return None


# ------------------------------------------------------------------ the one-step-per-line text (web / iOS editors)
LINE_OPS = {"打开": "open_app", "启动": "open_app", "点": "tap", "点击": "tap", "长按": "long_press", "输入": "type",
            "滑动": "swipe", "按键": "key", "等": "wait", "等待": "wait", "确认": "expect", "检查": "expect",
            "画": "draw", "拖动": "drag"}
LINE_NAMES = {"open_app": "打开", "tap": "点", "long_press": "长按", "type": "输入", "swipe": "滑动", "key": "按键",
              "wait": "等", "expect": "确认", "draw": "画", "drag": "拖动"}
_DIR_CN = {"上": "up", "下": "down", "左": "left", "右": "right"}


def parse_lines(text: str) -> list[dict]:
    """「打开 什么值得买 / 长按 签到 @0.9,0.07 / 确认 签到成功|已签到」 -> phone steps. ValueError names the bad line."""
    out = []
    for raw in str(text or "").splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m = re.match(r"^(\S+)\s*(.*)$", ln)
        op = LINE_OPS.get(m.group(1)) if m else None
        if not op:
            raise ValueError(f"看不懂这一行：{ln}（开头要是 打开/点/长按/输入/滑动/按键/等/确认）")
        arg = m.group(2).strip()
        st: dict = {"op": op}
        if op in ("draw", "drag"):   # v4.0.23: 「画 {"strokes": …}」 / 「拖动 {"path": …}」 (JSON, as to_lines writes it)
            try:
                st.update(json.loads(arg))
            except ValueError:
                raise ValueError(f"这一行的轨迹不是 JSON：{ln[:60]}")
            st["op"] = op
            n = normalize(st)
            if not n:
                raise ValueError(f"这一行少了内容：{ln[:60]}")
            out.append(n)
            continue
        pm = re.search(r"@\s*([\d.]+)\s*,\s*([\d.]+)\s*$", arg)
        if pm:
            st["x"], st["y"] = float(pm.group(1)), float(pm.group(2))
            arg = arg[:pm.start()].strip()
        if op == "open_app":
            st["bundle_id" if BUNDLE_RE.match(arg) and not re.search(r"[\u4e00-\u9fff]", arg) else "app"] = arg
        elif op in ("tap", "long_press"):
            st["label"] = arg
        elif op == "type":
            st["text"] = arg
        elif op == "swipe":
            st["direction"] = _DIR_CN.get(arg, arg)
        elif op == "key":
            st["key"] = arg
        elif op == "wait":
            st["seconds"] = arg or 1
        else:
            st["text"] = arg
        n = normalize(st)
        if not n:
            raise ValueError(f"这一行少了内容：{ln}")
        out.append(n)
    return out


def to_lines(plan: list[dict]) -> str:
    rev = {v: k for k, v in _DIR_CN.items()}
    lines = []
    for s in plan or []:
        op = s.get("op")
        if op in ("draw", "drag"):
            body = {k: v for k, v in s.items() if k not in ("kind", "op", "expect")}
            lines.append(f"{LINE_NAMES[op]} {json.dumps(body, ensure_ascii=False, separators=(',', ':'))}")
            continue
        a = {"open_app": s.get("app") or s.get("bundle_id"), "swipe": rev.get(s.get("direction"), s.get("direction")),
             "key": s.get("key"), "wait": s.get("seconds"), "tap": s.get("label"), "long_press": s.get("label")}.get(op, s.get("text"))
        pos = f" @{s['x']},{s['y']}" if s.get("x") is not None and s.get("y") is not None else ""
        lines.append(f"{LINE_NAMES.get(op, op)} {'' if a is None else a}{pos}".strip())
    return "\n".join(lines)


__all__ = ["parse_lines", "to_lines", "APPS", "OPS", "LOCKED_TEXT", "PHONE_REPAIR_SYSTEM", "bundle_for", "normalize", "describe", "is_phone_plan",
           "matches", "parse_tree", "find_node", "label_at", "PhoneDriver", "PhoneReplayer", "plan_from_events"]
