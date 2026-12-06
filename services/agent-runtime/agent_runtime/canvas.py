"""v4.0.23 画面模式 (canvas mode): iPhone "visual / gesture" tasks.

Drawing, signatures, handwriting, slider captchas, drag-reorder, photo crop, map pan / zoom, sliders, games and canvas
web / mini-program UIs show their result only in pixels (not in the accessibility tree), and their actions are
continuous gestures. Regression: task-716 「在iPhone备忘录里画一只简笔画小鸡」 — 12 steps / 194 s, the model spent
12-36 s per 2-point swipe, then the 「连续 3 次界面无变化」 rule killed it although the strokes had landed (a thin stroke
moves a 32x64 luminance grid by 0), and step 9 tapped 撤销 with nothing left to undo.

Everything here is pure (no I/O) and is used by
  agent_runtime/phone.py   Guard: canvas-aware no-change rule + 撤销/清除 guard, mode transitions for the events
  aiw_api/device_bridge.py device_ui_draw / drag / pinch / slider: argument normalisation into dense screen-point
                           polylines (the phone only plays them back with IOHID down / move / up)
  aiw_api/phone_steps.py   the `draw` / `drag` recipe steps (canvas-relative, replay on any screen size)

Coordinate spaces (one rule everywhere):
  screen  iPhone screen points, origin top-left (what the AX frames and device_ui_tap use)
  canvas  0-1 relative to the canvas rect (x by its width, y by its height); lengths (r / rx / ry) are fractions of the
          canvas' SHORT side so circles stay round
  image   screenshot pixels; / scale (image px per point) -> screen points
"""
from __future__ import annotations

import math
import random
import re
from typing import Any, Iterable, Optional

# ------------------------------------------------------------------ limits
MAX_STROKES = 80          # strokes in one device_ui_draw call
MAX_POINTS = 6000         # points sent to the phone in one call (after resampling)
MAX_DRAW_S = 30.0         # one draw call plays at most this long on the phone
MAX_DRAG_POINTS = 600
MAX_DRAG_MS = 8000
STEP_PT = 4.0             # resample spacing in screen points (the phone interpolates further to ≤ 3 pt)
DEFAULT_SPEED = 500.0     # pt / s of the pen
MAX_SPEED = 2500.0
DEFAULT_SCREEN = (390.0, 844.0)

# ------------------------------------------------------------------ detection
# strong words: the task itself is a gesture / pixel task
STRONG_RE = re.compile(
    r"画(?!面|质|廊|册|像|报|展|家|风|中)|绘(?:制|画|图)|涂鸦|涂色|上色|手写|签(?:个|一下|上|好)?名|签字|写字板|拖动|拖拽|拖到|拖进|拖放|滑块|拼图|"
    r"连线|描摹|临摹|简笔|sketch|draw(?:ing)?\b|doodle|signature|handwrit|slider|captcha.*slid|drag(?:\s|-)?(?:and|&)?",
    re.I)
# weak words: a gesture is likely but the task may also be an ordinary one (needs a canvas-like screen too)
WEAK_RE = re.compile(r"缩放|放大|缩小|捏合|双指|旋转|裁剪|裁切|平移|排序|调整顺序|地图|游戏|小游戏|拖|滑动条|进度条|"
                     r"pinch|zoom|rotate|crop|reorder|map\b|game", re.I)
# a drawing tool palette in the tree (PencilKit / most paint apps)
PALETTE_RE = re.compile(r"^(?:笔|画笔|铅笔|钢笔|马克笔|单线笔|荧光笔|蜡笔|水彩笔|橡皮擦|橡皮|套索|尺子|调色板|颜色|"
                        r"Pen|Pencil|Marker|Monoline|Eraser|Lasso|Ruler|Brush|Crayon|Fountain Pen|Watercolor)$", re.I)
# bundle ids of apps whose main surface is a canvas / map / game
CANVAS_BUNDLES = {
    "com.apple.freeform", "com.savageinteractive.procreate", "com.savage.procreate", "com.autodesk.ios.SketchBookPro3",
    "jp.ne.ibis.ibisPaintX", "com.adobe.fresco", "com.adobe.ps.mobile", "com.medibangpaint.app", "com.tayasui.sketches",
    "com.apple.Maps", "com.autonavi.amap", "com.baidu.map", "com.google.Maps", "com.tencent.map", "com.tencent.sosomap",
    "com.tencent.smoba", "com.tencent.tmgp.sgame", "com.tencent.tmgp.pubgmhd", "com.miHoYo.Yuanshen",
    "com.netease.party", "com.tencent.qqgame", "com.king.candycrushsaga",
}
CANVAS_ROLES = {"element", "other", "image", "webView", "group", "canvas", "map", "unknown", "scrollView"}
UNDO_RE = re.compile(r"^(?:撤销|撤消|还原|清除|清空|全部清除|清除全部|删除|删除全部|重置|Undo|Clear|Clear All|Delete|Erase All|Reset)$", re.I)
GESTURE_TOOLS = ("device_ui_swipe", "device_ui_draw", "device_ui_drag", "device_ui_pinch", "device_ui_slider")

_TREE_RE = re.compile(r'^\[(\d+)\]\s*([A-Za-z][\w.-]*)?\s*(?:"(.*?)"(?=\s+value=|\s+\(|\s+tap|\s*$))?\s*'
                      r'(?:value="(.*?)"(?=\s+\(|\s+tap|\s*$))?\s*(?:\((-?\d+),(-?\d+),(\d+),(\d+)\))?\s*(tap)?\s*$')


def parse_tree(text: str) -> list[dict]:
    """The phone's compact tree text -> [{index, role, label, value, frame (x,y,w,h) | None, tap}]."""
    out = []
    for ln in str(text or "").splitlines():
        m = _TREE_RE.match(ln.strip())
        if not m:
            continue
        fr = tuple(int(m.group(k)) for k in (5, 6, 7, 8)) if m.group(5) is not None else None
        out.append({"index": int(m.group(1)), "role": m.group(2) or "", "label": m.group(3) or "",
                    "value": m.group(4) or "", "frame": fr, "tap": bool(m.group(9))})
    return out


def screen_of(nodes: list[dict], screen: Any = None) -> tuple[float, float]:
    if isinstance(screen, (list, tuple)) and len(screen) == 2:
        try:
            w, h = float(screen[0]), float(screen[1])
            if w > 0 and h > 0:
                return w, h
        except (TypeError, ValueError):
            pass
    fr = [n["frame"] for n in nodes if n.get("frame")]
    w = max([f[0] + f[2] for f in fr] or [DEFAULT_SCREEN[0]])
    h = max([f[1] + f[3] for f in fr] or [DEFAULT_SCREEN[1]])
    if w < 200 or h < 400:
        return DEFAULT_SCREEN
    return float(w), float(h)


def label_of(tree: str, index: Any = None, x: Any = None, y: Any = None) -> str:
    """The label an ui_tap points at (by index, else the smallest frame holding x, y)."""
    nodes = parse_tree(tree)
    if index is not None:
        try:
            i = int(index)
        except (TypeError, ValueError):
            return ""
        n = next((n for n in nodes if n["index"] == i), None)
        return (n["label"] or n["value"]) if n else ""
    try:
        px, py = float(x), float(y)
    except (TypeError, ValueError):
        return ""
    best, area = "", None
    for n in nodes:
        f = n.get("frame")
        if f and f[0] <= px <= f[0] + f[2] and f[1] <= py <= f[1] + f[3] and f[2] * f[3] > 0:
            if area is None or f[2] * f[3] < area:
                best, area = n["label"] or n["value"], f[2] * f[3]
    return best


def is_undo_label(label: str) -> bool:
    return bool(label) and bool(UNDO_RE.match(label.strip()))


def screen_signals(tree: str, foreground: str = "", screen: Any = None) -> list[str]:
    """Why the current screen looks like a canvas: palette / known bundle / large unlabeled region / sparse tree."""
    why: list[str] = []
    fg = str(foreground or "")
    if fg in CANVAS_BUNDLES:
        why.append(f"bundle:{fg}")
    nodes = parse_tree(tree)
    if not nodes:
        return why
    if any(PALETTE_RE.match((n["label"] or "").strip()) for n in nodes):
        why.append("palette")
    if any("\ufffc" in (n["value"] or "") for n in nodes):
        why.append("drawing_attachment")   # a PencilKit drawing / image object inside a text view (备忘录 手写)
    sw, sh = screen_of(nodes, screen)
    area = sw * sh
    if fg == "com.apple.springboard":
        return why
    big = [n for n in nodes if n.get("frame") and n["frame"][2] * n["frame"][3] >= 0.35 * area and n["frame"][1] + n["frame"][3] > 0.5 * sh]
    for n in big:
        inside = [m for m in nodes if m is not n and m.get("frame") and m["label"] and _inside(m["frame"], n["frame"])
                  and 0.12 * sh < m["frame"][1] < 0.85 * sh]
        if n["role"] in CANVAS_ROLES and not (n["label"] or n["value"]).strip() and len(inside) <= 2:
            why.append("unlabeled_region")
            break
    content = [n for n in nodes if n.get("frame") and (n["label"] or n["value"]) and n["frame"][1] > 0.07 * sh
               and n["frame"][2] * n["frame"][3] < 0.5 * area]
    if len(content) <= 3:
        why.append("sparse_tree")
    return why


def _inside(a: tuple, b: tuple) -> bool:
    return a[0] >= b[0] - 1 and a[1] >= b[1] - 1 and a[0] + a[2] <= b[0] + b[2] + 1 and a[1] + a[3] <= b[1] + b[3] + 1


def detect(prompt: str = "", tree: str = "", foreground: str = "", screen: Any = None) -> dict:
    """{on, reasons}: strong task word, or a canvas-like screen, or a weak word + a canvas-like screen."""
    reasons: list[str] = []
    p = str(prompt or "")
    ms = STRONG_RE.search(p)
    if ms:
        reasons.append(f"keyword:{ms.group(0)}")
    sig = screen_signals(tree, foreground, screen)
    strong_screen = [s for s in sig if s.startswith("bundle:") or s in ("palette", "unlabeled_region")]
    on = bool(ms) or bool(strong_screen)
    if not on and sig:
        mw = WEAK_RE.search(p)
        if mw:
            reasons.append(f"keyword:{mw.group(0)}")
            on = True
    if on:
        reasons += sig
    return {"on": on, "reasons": reasons}


def canvas_rect(tree: str = "", screen: Any = None) -> dict:
    """The drawing / target area in screen points {x, y, w, h, source}: the largest region, minus the toolbars at the
    top and bottom (small elements in the top 30 % / bottom 30 %), padded; else the screen between 12 % and 88 %."""
    nodes = parse_tree(tree)
    sw, sh = screen_of(nodes, screen)
    area = sw * sh
    small = [n for n in nodes if n.get("frame") and 0 < n["frame"][2] * n["frame"][3] < 0.15 * area]
    top = max([n["frame"][1] + n["frame"][3] for n in small
               if n["frame"][1] + n["frame"][3] / 2 < 0.3 * sh and n["frame"][1] + n["frame"][3] < 0.4 * sh] or [0.06 * sh])
    bottom = min([n["frame"][1] for n in small
                  if n["frame"][1] + n["frame"][3] / 2 > 0.7 * sh and n["frame"][1] > 0.6 * sh] or [0.94 * sh])
    big = sorted([n for n in nodes if n.get("frame") and n["frame"][2] * n["frame"][3] >= 0.25 * area],
                 key=lambda n: -n["frame"][2] * n["frame"][3])
    pad = 8.0
    if big:
        x, y, w, h = (float(v) for v in big[0]["frame"])
        x0, y0, x1, y1 = max(x, 0.0), max(y, top), min(x + w, sw), min(y + h, bottom)
        src = "tree"
    else:
        x0, y0, x1, y1 = 0.0, max(top, 0.12 * sh), sw, min(bottom, 0.88 * sh)
        src = "default"
    x0, y0, x1, y1 = x0 + pad, y0 + pad, x1 - pad, y1 - pad
    if x1 - x0 < 40 or y1 - y0 < 40:
        x0, y0, x1, y1 = 0.05 * sw, 0.12 * sh, 0.95 * sw, 0.88 * sh
        src = "default"
    return {"x": round(x0, 1), "y": round(y0, 1), "w": round(x1 - x0, 1), "h": round(y1 - y0, 1), "source": src}


def rect_of(v: Any, screen: tuple = DEFAULT_SCREEN) -> Optional[dict]:
    """{x,y,w,h} | [x,y,w,h] -> rect in screen points (values ≤ 1 everywhere = ratios of the screen)."""
    if isinstance(v, str) and re.fullmatch(r"\s*[-\d.]+(?:\s*[, ]\s*[-\d.]+){3}\s*", v):
        v = [float(t) for t in re.split(r"[\s,]+", v.strip()) if t]
    if isinstance(v, dict):
        vals = [v.get(k) for k in ("x", "y", "w", "h")]
        if vals[2] is None:
            vals[2] = v.get("width")
        if vals[3] is None:
            vals[3] = v.get("height")
    elif isinstance(v, (list, tuple)) and len(v) == 4:
        vals = list(v)
    else:
        return None
    try:
        x, y, w, h = (float(t) for t in vals)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    if max(x, y, w, h) <= 1.0 and x + w <= 1.0001 and y + h <= 1.0001:
        x, y, w, h = x * screen[0], y * screen[1], w * screen[0], h * screen[1]
    return {"x": x, "y": y, "w": w, "h": h}


# ------------------------------------------------------------------ coordinates
class Space:
    """One coordinate space -> screen points."""

    def __init__(self, kind: str = "screen", canvas: Optional[dict] = None, scale: float = 1.0):
        self.kind = kind if kind in ("screen", "canvas", "image") else "screen"
        self.canvas = canvas
        self.scale = float(scale or 1.0)
        if self.kind == "canvas" and not canvas:
            raise ValueError("canvas 坐标需要画布矩形 canvas={x,y,w,h}（或 canvas=\"auto\"）")

    def pt(self, x: float, y: float) -> tuple[float, float]:
        if self.kind == "canvas":
            c = self.canvas
            return c["x"] + float(x) * c["w"], c["y"] + float(y) * c["h"]
        if self.kind == "image":
            return float(x) / self.scale, float(y) / self.scale
        return float(x), float(y)

    def length(self, v: float) -> float:
        if self.kind == "canvas":
            return float(v) * min(self.canvas["w"], self.canvas["h"])
        if self.kind == "image":
            return float(v) / self.scale
        return float(v)

    def back(self, x: float, y: float) -> tuple[float, float]:
        """screen point -> this space."""
        if self.kind == "canvas":
            c = self.canvas
            return (x - c["x"]) / c["w"], (y - c["y"]) / c["h"]
        if self.kind == "image":
            return x * self.scale, y * self.scale
        return x, y


def to_canvas(points: Iterable, canvas: dict, nd: int = 4) -> list[list[float]]:
    return [[round((p[0] - canvas["x"]) / canvas["w"], nd), round((p[1] - canvas["y"]) / canvas["h"], nd)] for p in points]


# ------------------------------------------------------------------ shapes
def _n_for(length_pt: float, step: float = STEP_PT, lo: int = 8, hi: int = 720) -> int:
    return int(min(hi, max(lo, math.ceil(length_pt / max(0.5, step)))))


def ellipse_pts(cx: float, cy: float, rx: float, ry: float, start: float = 0.0, end: float = 360.0,
                rotation: float = 0.0) -> list[tuple[float, float]]:
    """Points along an ellipse (screen units), angles in degrees, 0 = right, clockwise (y points down)."""
    sweep = end - start
    circ = math.pi * (3 * (rx + ry) - math.sqrt(max(0.0, (3 * rx + ry) * (rx + 3 * ry))))
    n = _n_for(abs(sweep) / 360.0 * circ)
    rot = math.radians(rotation)
    cr, sr = math.cos(rot), math.sin(rot)
    out = []
    for i in range(n + 1):
        a = math.radians(start + sweep * i / n)
        ex, ey = rx * math.cos(a), ry * math.sin(a)
        out.append((cx + ex * cr - ey * sr, cy + ex * sr + ey * cr))
    return out


def bezier_pts(ctrl: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Quadratic (3 points) or cubic (4 points) Bézier, sampled by its control-polygon length."""
    if len(ctrl) < 2:
        return list(ctrl)
    poly = sum(math.dist(ctrl[i], ctrl[i + 1]) for i in range(len(ctrl) - 1))
    n = _n_for(poly)
    out = []
    for i in range(n + 1):
        t = i / n
        pts = list(ctrl)
        while len(pts) > 1:   # de Casteljau
            pts = [((1 - t) * a[0] + t * b[0], (1 - t) * a[1] + t * b[1]) for a, b in zip(pts, pts[1:])]
        out.append(pts[0])
    return out


_SVG_TOK = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
_SVG_ARGS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}


def svg_path(d: str) -> list[list[tuple[float, float]]]:
    """An SVG path `d` (M L H V C S Q T A Z, absolute and relative) -> one point list per subpath, in the path's own
    units. Curves are sampled densely; resample() evens the spacing later."""
    toks = _SVG_TOK.findall(str(d or ""))
    subs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    x = y = sx = sy = 0.0
    last_c: Optional[tuple[float, float]] = None   # last cubic control (S) / quadratic control (T)
    last_q: Optional[tuple[float, float]] = None
    cmd = None
    i = 0

    def nums(k: int) -> Optional[list[float]]:
        nonlocal i
        if i + k > len(toks) or any(_SVG_ARGS.get(t.upper()) is not None and t.isalpha() for t in toks[i:i + k]):
            return None
        v = [float(t) for t in toks[i:i + k]]
        i += k
        return v

    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            if cmd is None and t not in "Mm":
                raise ValueError("SVG path 要以 M 开头")
            cmd = t
            i += 1
            if cmd in "Zz":
                if cur:
                    cur.append((sx, sy))
                    subs.append(cur)
                    cur = []
                x, y = sx, sy
                last_c = last_q = None
                continue
        elif cmd is None:
            raise ValueError("SVG path 要以 M 开头")
        up, rel = cmd.upper(), cmd.islower()
        a = nums(_SVG_ARGS[up])
        if a is None:
            raise ValueError(f"SVG path 参数不完整（{cmd}）")
        ox, oy = (x, y) if rel else (0.0, 0.0)
        if up == "M":
            if cur and len(cur) > 1:
                subs.append(cur)
            x, y = ox + a[0], oy + a[1]
            sx, sy = x, y
            cur = [(x, y)]
            cmd = "l" if rel else "L"   # implicit lineto after the first pair
            last_c = last_q = None
            continue
        if not cur:
            cur = [(x, y)]
        if up == "L":
            x, y = ox + a[0], oy + a[1]
            cur.append((x, y))
            last_c = last_q = None
        elif up == "H":
            x = (x if rel else 0.0) + a[0]
            cur.append((x, y))
            last_c = last_q = None
        elif up == "V":
            y = (y if rel else 0.0) + a[0]
            cur.append((x, y))
            last_c = last_q = None
        elif up in ("C", "S"):
            if up == "C":
                c1 = (ox + a[0], oy + a[1])
                c2, e = (ox + a[2], oy + a[3]), (ox + a[4], oy + a[5])
            else:
                c1 = (2 * x - last_c[0], 2 * y - last_c[1]) if last_c else (x, y)
                c2, e = (ox + a[0], oy + a[1]), (ox + a[2], oy + a[3])
            cur += bezier_pts([(x, y), c1, c2, e])[1:]
            last_c, last_q = c2, None
            x, y = e
        elif up in ("Q", "T"):
            if up == "Q":
                c, e = (ox + a[0], oy + a[1]), (ox + a[2], oy + a[3])
            else:
                c = (2 * x - last_q[0], 2 * y - last_q[1]) if last_q else (x, y)
                e = (ox + a[0], oy + a[1])
            cur += bezier_pts([(x, y), c, e])[1:]
            last_q, last_c = c, None
            x, y = e
        elif up == "A":
            e = (ox + a[5], oy + a[6])
            cur += _arc((x, y), a[0], a[1], a[2], bool(a[3]), bool(a[4]), e)[1:]
            x, y = e
            last_c = last_q = None
    if cur and len(cur) > 1:
        subs.append(cur)
    elif cur and len(cur) == 1:
        subs.append([cur[0], (cur[0][0] + 0.001, cur[0][1])])   # a lone moveto = a dot
    return subs


def _arc(p0, rx, ry, phi_deg, large, sweep, p1) -> list[tuple[float, float]]:
    """SVG endpoint arc -> points (SVG 1.1 F.6.5 center parameterisation)."""
    if rx == 0 or ry == 0 or p0 == p1:
        return [p0, p1]
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(phi_deg % 360)
    cp, sp = math.cos(phi), math.sin(phi)
    dx, dy = (p0[0] - p1[0]) / 2, (p0[1] - p1[1]) / 2
    x1, y1 = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1 * x1) / (rx * rx) + (y1 * y1) / (ry * ry)
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx * rx * ry * ry - rx * rx * y1 * y1 - ry * ry * x1 * x1
    den = rx * rx * y1 * y1 + ry * ry * x1 * x1
    co = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        co = -co
    cx1, cy1 = co * rx * y1 / ry, -co * ry * x1 / rx
    cx = cp * cx1 - sp * cy1 + (p0[0] + p1[0]) / 2
    cy = sp * cx1 + cp * cy1 + (p0[1] + p1[1]) / 2

    def ang(ux, uy, vx, vy):
        a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        return a
    t1 = ang(1, 0, (x1 - cx1) / rx, (y1 - cy1) / ry)
    dt = ang((x1 - cx1) / rx, (y1 - cy1) / ry, (-x1 - cx1) / rx, (-y1 - cy1) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = _n_for(abs(dt) * max(rx, ry))
    out = []
    for i in range(n + 1):
        t = t1 + dt * i / n
        ex, ey = rx * math.cos(t), ry * math.sin(t)
        out.append((cx + cp * ex - sp * ey, cy + sp * ex + cp * ey))
    out[0], out[-1] = p0, p1
    return out


def fit_viewbox(subs: list[list[tuple[float, float]]], viewbox: Optional[list], canvas: dict,
                margin: float = 0.0) -> list[list[tuple[float, float]]]:
    """Map path units (viewbox [minx, miny, w, h]) into the canvas rect, aspect preserved, centered."""
    if viewbox and len(viewbox) == 4:
        mx, my, vw, vh = (float(v) for v in viewbox)
    else:
        mx, my, vw, vh = 0.0, 0.0, 1.0, 1.0
    vw, vh = max(vw, 1e-9), max(vh, 1e-9)
    cw, ch = canvas["w"] * (1 - 2 * margin), canvas["h"] * (1 - 2 * margin)
    if viewbox:
        k = min(cw / vw, ch / vh)
        ox = canvas["x"] + canvas["w"] * margin + (cw - vw * k) / 2
        oy = canvas["y"] + canvas["h"] * margin + (ch - vh * k) / 2
        return [[(ox + (p[0] - mx) * k, oy + (p[1] - my) * k) for p in s] for s in subs]
    # no viewbox: path units are canvas-relative 0-1 (x by width, y by height)
    return [[(canvas["x"] + p[0] * canvas["w"], canvas["y"] + p[1] * canvas["h"]) for p in s] for s in subs]


def svg_to_points(d: str, canvas: dict, viewbox: Optional[list] = None, step: float = STEP_PT) -> list[list[list[float]]]:
    """Server helper: SVG path `d` -> screen-point polylines inside `canvas` (rounded, evenly resampled)."""
    subs = fit_viewbox(svg_path(d), viewbox, canvas)
    return [[[round(x, 1), round(y, 1)] for x, y in resample(s, step)] for s in subs]


# ------------------------------------------------------------------ polylines
def resample(pts: list, step: float = STEP_PT) -> list[tuple[float, float]]:
    """Even spacing ≤ step along the polyline (corners kept), consecutive duplicates dropped."""
    p = [(float(a[0]), float(a[1])) for a in pts]
    if not p:
        return []
    out = [p[0]]
    for a, b in zip(p, p[1:]):
        d = math.dist(a, b)
        if d < 1e-6:
            continue
        n = max(1, math.ceil(d / step))
        for k in range(1, n + 1):
            out.append((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n))
    if len(out) == 1:   # a dot: a tiny stroke so the pen leaves a mark
        out.append((out[0][0] + 0.8, out[0][1] + 0.8))
    return out


def _clamp(pt, rect: Optional[dict], screen: tuple) -> tuple[float, float]:
    if rect:
        x0, y0, x1, y1 = rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"]
    else:
        x0, y0, x1, y1 = 1.0, 1.0, screen[0] - 1, screen[1] - 1
    return min(max(pt[0], x0), x1), min(max(pt[1], y0), y1)


def _pair(v) -> Optional[tuple[float, float]]:
    if isinstance(v, dict):
        v = (v.get("x"), v.get("y"))
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        try:
            a, b = float(v[0]), float(v[1])
        except (TypeError, ValueError):
            return None
        if math.isfinite(a) and math.isfinite(b):
            return a, b
    return None


def shape_points(sh: dict, sp: Space, screen: tuple) -> list[list[tuple[float, float]]]:
    """One shape primitive (in space sp) -> screen-point polylines."""
    t = str(sh.get("type") or sh.get("shape") or "").lower()

    def f(k, d=None):
        v = sh.get(k, d)
        try:
            return float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{t} 缺少数值参数 {k}")
    if t in ("circle", "ellipse", "arc"):
        cx, cy = sp.pt(f("cx"), f("cy"))
        if "r" in sh:
            rx = ry = sp.length(f("r"))
        else:
            rx, ry = sp.length(f("rx")), sp.length(f("ry", sh.get("rx")))
        start, end = (f("start", 0), f("end", 360)) if t == "arc" else (f("start", 0), f("start", 0) + 360)
        return [ellipse_pts(cx, cy, rx, ry, start, end, f("rotation", 0))]
    if t == "line":
        return [[sp.pt(f("x1"), f("y1")), sp.pt(f("x2"), f("y2"))]]
    if t == "dot":
        cx, cy = sp.pt(f("x"), f("y"))
        r = max(1.5, sp.length(f("r", 0)) if "r" in sh else 1.5)
        return [ellipse_pts(cx, cy, r, r)]
    if t in ("bezier", "curve"):
        ctrl = [_pair(p) for p in (sh.get("points") or [])]
        if len(ctrl) not in (3, 4) or any(c is None for c in ctrl):
            raise ValueError("bezier 需要 3 个（二次）或 4 个（三次）控制点 points")
        return [bezier_pts([sp.pt(*c) for c in ctrl])]
    if t in ("polyline", "polygon", "stroke"):
        pts = [_pair(p) for p in (sh.get("points") or [])]
        pts = [sp.pt(*p) for p in pts if p is not None]
        if t == "polygon" and pts:
            pts.append(pts[0])
        return [pts] if pts else []
    if t in ("path", "svg"):
        d = sh.get("d") or sh.get("path") or ""
        vb = sh.get("viewbox") or sh.get("viewBox")
        if isinstance(vb, str):
            vb = [float(v) for v in re.split(r"[\s,]+", vb.strip()) if v]
        subs = svg_path(d)
        if vb or sp.kind == "canvas":
            if not sp.canvas:
                raise ValueError("SVG 路径需要画布矩形 canvas")
            return fit_viewbox(subs, vb, sp.canvas)
        return [[sp.pt(*p) for p in s] for s in subs]
    raise ValueError(f"不认识的图形 {t}（circle / ellipse / arc / line / dot / bezier / polyline / polygon / path）")


def normalize_draw(a: dict, screen: tuple = DEFAULT_SCREEN, canvas: Optional[dict] = None, scale: float = 1.0) -> dict:
    """device_ui_draw arguments -> what the phone plays: {strokes: [[[x,y],…],…] (screen points, ≤ STEP_PT apart),
    speed, pen_up_ms, hold_ms, region [x,y,w,h], canvas, points, est_ms}. ValueError = a clear message for the model.
    Points are clamped into the canvas rect when there is one (a stray stroke never taps a toolbar)."""
    space = str(a.get("space") or ("canvas" if canvas else "screen")).lower()
    sp = Space(space, canvas, scale)
    polys: list[list[tuple[float, float]]] = []
    for s in (a.get("strokes") or []):
        pts = s.get("points") if isinstance(s, dict) else s
        pp = [_pair(p) for p in (pts or [])]
        pp = [sp.pt(*p) for p in pp if p is not None]
        if pp:
            polys.append(pp)
    for sh in (a.get("shapes") or []):
        if isinstance(sh, dict):
            polys += shape_points(sh, sp, screen)
    if a.get("svg") or a.get("d"):
        polys += shape_points({"type": "path", "d": a.get("svg") or a.get("d"), "viewbox": a.get("viewbox")}, sp, screen)
    polys = [p for p in polys if p]
    if not polys:
        raise ValueError("没有要画的笔画：给 strokes（折线列表）、shapes（circle/ellipse/arc/line/bezier/…）或 svg（路径 d）")
    if len(polys) > MAX_STROKES:
        raise ValueError(f"一次最多 {MAX_STROKES} 笔（现在 {len(polys)} 笔），分两次画")
    step = STEP_PT
    while True:
        out = [[_clamp(p, canvas, screen) for p in resample(poly, step)] for poly in polys]
        total = sum(len(o) for o in out)
        if total <= MAX_POINTS or step > 40:
            break
        step *= 1.6
    length = sum(math.dist(p, q) for o in out for p, q in zip(o, o[1:]))
    speed = float(a.get("speed") or DEFAULT_SPEED)
    speed = min(MAX_SPEED, max(60.0, speed))
    pen_up = int(min(800, max(20, float(a.get("pen_up_ms") or 60))))
    hold = int(min(500, max(0, float(a.get("hold_ms") if a.get("hold_ms") is not None else 30))))
    est = length / speed + len(out) * (pen_up + hold) / 1000.0
    if est > MAX_DRAW_S:   # speed up (and shorten the pauses) rather than refuse
        pen_up, hold = min(pen_up, 30), min(hold, 10)
        speed = min(MAX_SPEED, length / max(1.0, MAX_DRAW_S - len(out) * (pen_up + hold) / 1000.0))
        est = length / speed + len(out) * (pen_up + hold) / 1000.0
    xs = [p[0] for o in out for p in o]
    ys = [p[1] for o in out for p in o]
    region = [round(min(xs) - 6, 1), round(min(ys) - 6, 1), round(max(xs) - min(xs) + 12, 1), round(max(ys) - min(ys) + 12, 1)]
    res = {"strokes": [[[round(x, 1), round(y, 1)] for x, y in o] for o in out], "speed": round(speed, 1),
           "pen_up_ms": pen_up, "hold_ms": hold, "region": region, "points": sum(len(o) for o in out),
           "est_ms": int(est * 1000)}
    if canvas:
        res["canvas"] = [round(canvas["x"], 1), round(canvas["y"], 1), round(canvas["w"], 1), round(canvas["h"], 1)]
    return res


# ------------------------------------------------------------------ drag / slider / pinch
def ease_out(t: float) -> float:
    """Fast then slow (a human finishing on a target): a very short ease-in, then a cubic ease-out. Monotonic,
    ease_out(0) = 0, ease_out(1) = 1."""
    t = min(1.0, max(0.0, t))
    k = 1 - math.exp(-25.0)
    return (1 - (1 - t) ** 3) * (1 - math.exp(-25.0 * t)) / k


def human_drag(start: tuple, end: tuple, duration_ms: int = 900, jitter: float = 1.2, seed: Optional[int] = None,
               overshoot: float = 0.0) -> tuple[list[list[float]], list[int]]:
    """A human-like drag from start to end: ease-out progress, a slowly drifting perpendicular jitter (≤ jitter pt),
    ±20 % timing noise, optional small overshoot that comes back, ends exactly on `end`. -> (points, ms per move)."""
    rnd = random.Random(seed)
    duration_ms = int(min(MAX_DRAG_MS, max(150, duration_ms)))
    n = int(min(MAX_DRAG_POINTS - 2, max(12, duration_ms / 16)))
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / dist, dx / dist
    pts: list[list[float]] = [[round(sx, 1), round(sy, 1)]]
    dts: list[int] = []
    drift = 0.0
    k_over = 1.0 + max(0.0, overshoot)
    for i in range(1, n + 1):
        t = i / n
        prog = ease_out(t) * k_over
        drift = max(-jitter, min(jitter, drift + rnd.uniform(-0.35, 0.35) * jitter))
        fade = 1.0 - t ** 4
        px = sx + dx * prog + nx * drift * fade
        py = sy + dy * prog + ny * drift * fade
        pts.append([round(px, 1), round(py, 1)])
        dts.append(max(6, int(duration_ms / n * rnd.uniform(0.8, 1.2))))
    if overshoot > 0:
        for j in range(1, 7):   # come back to the target
            u = j / 6
            px = sx + dx * (k_over + (1 - k_over) * u)
            py = sy + dy * (k_over + (1 - k_over) * u)
            pts.append([round(px, 1), round(py, 1)])
            dts.append(max(8, int(rnd.uniform(14, 22))))
    pts.append([round(ex, 1), round(ey, 1)])
    dts.append(max(8, int(rnd.uniform(14, 24))))
    return pts, dts


def even_drag(path: list, duration_ms: int = 600) -> tuple[list[list[float]], list[int]]:
    pts = resample(path, STEP_PT)
    if len(pts) > MAX_DRAG_POINTS:
        pts = resample(path, STEP_PT * len(pts) / MAX_DRAG_POINTS + 0.5)
    duration_ms = int(min(MAX_DRAG_MS, max(100, duration_ms)))
    n = max(1, len(pts) - 1)
    return [[round(x, 1), round(y, 1)] for x, y in pts], [max(4, duration_ms // n)] * n


def normalize_drag(a: dict, screen: tuple = DEFAULT_SCREEN, canvas: Optional[dict] = None, scale: float = 1.0) -> dict:
    """device_ui_drag arguments -> {path, dts, hold_ms, release_ms, region}. path = list of points (or from/to);
    human=true makes the curve human-like (ease-out + jitter) between the first and last point."""
    space = str(a.get("space") or ("canvas" if canvas else "screen")).lower()
    sp = Space(space, canvas, scale)
    raw = a.get("path") or []
    pts = [_pair(p) for p in raw]
    pts = [sp.pt(*p) for p in pts if p is not None]
    if not pts:
        f, t = _pair(a.get("from")), _pair(a.get("to"))
        if f and t:
            pts = [sp.pt(*f), sp.pt(*t)]
    if len(pts) < 2:
        raise ValueError("device_ui_drag 要给 path（至少两个点）或 from/to")
    pts = [_clamp(p, None, screen) for p in pts]
    dur = int(float(a.get("duration_ms") or 700))
    if a.get("human"):
        path, dts = human_drag(pts[0], pts[-1], dur, float(a.get("jitter") or 1.2), a.get("seed"),
                               float(a.get("overshoot") or 0.0))
        if len(pts) > 2:   # a human curve along a multi-point path: even, then jittered
            path, dts = even_drag(pts, dur)
    else:
        path, dts = even_drag(pts, dur)
    hold = int(min(3000, max(0, float(a.get("hold_ms") if a.get("hold_ms") is not None else 120))))
    rel = int(min(2000, max(0, float(a.get("release_ms") if a.get("release_ms") is not None else 60))))
    xs, ys = [p[0] for p in path], [p[1] for p in path]
    return {"path": path, "dts": dts, "hold_ms": hold, "release_ms": rel,
            "region": [round(min(xs) - 30, 1), round(min(ys) - 30, 1), round(max(xs) - min(xs) + 60, 1), round(max(ys) - min(ys) + 60, 1)],
            "points": len(path), "est_ms": hold + rel + sum(dts)}


def pinch_paths(cx: float, cy: float, start_dist: float = 120.0, end_dist: float = 240.0, angle: float = 0.0,
                rotate: float = 0.0, n: int = 30) -> tuple[list[list[float]], list[list[float]]]:
    """Two finger paths of a pinch (end_dist > start_dist = zoom in) with an optional rotation (degrees)."""
    f1, f2 = [], []
    n = max(6, min(120, n))
    for i in range(n + 1):
        t = ease_out(i / n) if i not in (0, n) else i / n
        d = (start_dist + (end_dist - start_dist) * t) / 2
        a = math.radians(angle + rotate * t)
        ox, oy = math.cos(a) * d, math.sin(a) * d
        f1.append([round(cx - ox, 1), round(cy - oy, 1)])
        f2.append([round(cx + ox, 1), round(cy + oy, 1)])
    return f1, f2


def normalize_pinch(a: dict, screen: tuple = DEFAULT_SCREEN, canvas: Optional[dict] = None, scale: float = 1.0) -> dict:
    space = str(a.get("space") or ("canvas" if canvas else "screen")).lower()
    sp = Space(space, canvas, scale)
    c = _pair(a.get("center"))
    if c is None:
        c = (canvas["x"] + canvas["w"] / 2, canvas["y"] + canvas["h"] / 2) if canvas else (screen[0] / 2, screen[1] / 2)
    else:
        c = sp.pt(*c)
    start = sp.length(float(a.get("start_distance") or 0)) if a.get("start_distance") else min(screen) * 0.25
    if a.get("end_distance"):
        end = sp.length(float(a["end_distance"]))
    else:
        end = start * float(a.get("scale") or 2.0)
    lim = math.hypot(*screen) * 0.9
    start, end = min(max(start, 30.0), lim), min(max(end, 30.0), lim)
    dur = int(min(4000, max(200, float(a.get("duration_ms") or 600))))
    f1, f2 = pinch_paths(c[0], c[1], start, end, float(a.get("angle") or 0), float(a.get("rotation") or 0), max(8, dur // 16))
    f1 = [list(_clamp(p, None, screen)) for p in f1]
    f2 = [list(_clamp(p, None, screen)) for p in f2]
    xs = [p[0] for p in f1 + f2]
    ys = [p[1] for p in f1 + f2]
    return {"fingers": [f1, f2], "duration_ms": dur, "points": len(f1),
            "region": [round(min(xs) - 40, 1), round(min(ys) - 40, 1), round(max(xs) - min(xs) + 80, 1), round(max(ys) - min(ys) + 80, 1)]}


SLIDER_OK_RE = re.compile(r"验证成功|验证通过|校验成功|通过验证|success|verified|完成验证", re.I)
SLIDER_FAIL_RE = re.compile(r"验证失败|失败|再试|重试|请重新|拖动.*(?:不正确|错误)|try again|failed|retry", re.I)
SLIDER_WIDGET_RE = re.compile(r"拖动|滑块|向右滑|拼图|滑动.*验证|按住|slide|drag", re.I)


def slider_verdict(pre_tree: str, post_tree: str, region_change: Optional[float] = None) -> Optional[bool]:
    """True = passed, False = failed (try again), None = cannot tell from the tree (look at a screenshot)."""
    post = str(post_tree or "")
    if SLIDER_OK_RE.search(post):
        return True
    if SLIDER_FAIL_RE.search(post):
        return False
    if pre_tree and SLIDER_WIDGET_RE.search(pre_tree):
        return not bool(SLIDER_WIDGET_RE.search(post))
    return None


def slider_target(a: dict, sp: Space) -> tuple[tuple[float, float], tuple[float, float]]:
    """(handle center, release point) in screen points from device_ui_slider args: handle + one of distance /
    target_x / (piece_x, gap_x) / gap [x, y] (gap = where the piece's center must end)."""
    h = _pair(a.get("handle"))
    if h is None:
        raise ValueError("device_ui_slider 要给滑块按钮中心 handle=[x,y]（或 auto=true 让视觉模型找）")
    hx, hy = sp.pt(*h)
    if a.get("distance") is not None:
        dist = sp.length(float(a["distance"])) if sp.kind != "canvas" else float(a["distance"]) * sp.canvas["w"]
        return (hx, hy), (hx + dist, hy)
    if a.get("piece_x") is not None and a.get("gap_x") is not None:
        p, g = sp.pt(float(a["piece_x"]), 0)[0], sp.pt(float(a["gap_x"]), 0)[0]
        return (hx, hy), (hx + (g - p), hy)
    if a.get("target_x") is not None:
        return (hx, hy), (sp.pt(float(a["target_x"]), 0)[0], hy)
    g = _pair(a.get("gap"))
    if g is not None:
        return (hx, hy), (sp.pt(*g)[0], hy)
    raise ValueError("device_ui_slider 要给 distance、target_x、gap 或 piece_x+gap_x 之一")


async def solve_slider(locate, attempt, max_tries: int = 2) -> dict:
    """Slider captcha loop: locate() -> args (or None = cannot see it), attempt(args) -> {passed: True/False/None,…}.
    Re-detects once after a failure; at most max_tries (2) drags; an unknown verdict stops (look, don't guess)."""
    tries: list[dict] = []
    r: dict = {}
    for n in range(1, max(1, min(2, max_tries)) + 1):
        args = await locate(n)
        if not args:   # nothing to drag: unknown on the first look, a failure after a failed drag
            return {"passed": False if tries else None, "tries": tries, "error": "没找到滑块/缺口",
                    **({"result": r} if tries else {})}
        r = await attempt(args)
        tries.append({"try": n, "passed": r.get("passed"), **{k: r[k] for k in ("distance", "error") if k in r}})
        if r.get("passed") is True:
            return {"passed": True, "tries": tries, "result": r}
        if r.get("passed") is None:
            return {"passed": None, "tries": tries, "result": r}
    return {"passed": False, "tries": tries, "result": r}


SLIDER_LOCATE_PROMPT = (
    "This is an iPhone screenshot ({w}x{h} px) with a slider captcha / slide-to-verify widget. Find:\n"
    "1. handle: the center of the button the finger must press and drag;\n"
    "2. piece_x: the x of the CENTER of the movable puzzle piece now (omit if there is no piece);\n"
    "3. gap_x: the x of the CENTER of the empty gap the piece must fill (for a plain 'slide to the end' bar, the x of "
    "the bar's right end instead, and omit piece_x).\n"
    "Answer ONLY JSON in image pixels: {{\"handle\": [x, y], \"piece_x\": x, \"gap_x\": x}} or {{\"none\": true}}.")
CANVAS_LOCATE_PROMPT = (
    "This is an iPhone screenshot ({w}x{h} px). Find the drawing / handwriting / signature / game / map area the agent "
    "must gesture in (exclude toolbars, palettes and buttons). Answer ONLY JSON in image pixels: "
    "{{\"x\": left, \"y\": top, \"w\": width, \"h\": height}} or {{\"none\": true}}.")


def parse_json_obj(text: str) -> Optional[dict]:
    import json
    m = re.search(r"\{.*\}", str(text or ""), re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except ValueError:
        return None
    return v if isinstance(v, dict) and not v.get("none") else None


# ------------------------------------------------------------------ per-task state
class CanvasState:
    """画面模式 of one iPhone task: on/off with reasons (prompt words stick for the whole task, screen signals follow
    the current screen), the canvas rect, and the 撤销/清除 guard's memory."""

    def __init__(self, prompt: str = ""):
        self.prompt = str(prompt or "")
        d = detect(self.prompt)
        self.sticky = d["on"]                 # a strong task word: on for the whole task
        self.on = d["on"]
        self.reasons: list[str] = list(d["reasons"])
        self.tree, self.fg, self.screen = "", "", None
        self.rect: Optional[dict] = None
        self._announced: Optional[bool] = None
        self.changes_since_undo = 0           # gestures that (may have) changed the canvas since the last undo
        self.last_was_undo = False
        self.undos = 0

    def update(self, tree: str = "", foreground: str = "", screen: Any = None) -> None:
        if tree:
            self.tree = tree
        if foreground:
            self.fg = foreground
        if screen:
            self.screen = screen
        d = detect(self.prompt, self.tree, self.fg, self.screen)
        self.on = self.sticky or d["on"]
        self.reasons = d["reasons"] if d["on"] else ([r for r in self.reasons if r.startswith("keyword:")] if self.sticky else [])
        if self.on and self.tree:
            self.rect = canvas_rect(self.tree, self.screen)

    def transition(self) -> Optional[dict]:
        """The mode change to announce (once per change): {canvas_mode, reasons, rect}."""
        if self._announced is self.on or (self._announced is None and not self.on):
            if self._announced is None:
                self._announced = self.on
            return None
        self._announced = self.on
        return {"canvas_mode": self.on, "reasons": list(self.reasons), "rect": self.rect}

    # -- 撤销 / 清除 guard
    def check_undo(self, label: str) -> Optional[str]:
        """A refusal message when an undo / clear tap would hit nothing (on canvas mode only)."""
        if not self.on or not is_undo_label(label):
            return None
        if self.last_was_undo:
            return (f"已拦截：画面模式下不连续点「{label}」——上一步刚撤销/清除过，屏幕上未必还有可撤销的内容。"
                    "先 device_ui_screenshot(region=画布, grid=true) 看清楚画布，再决定；要重画请直接用 device_ui_draw 补画缺的部分。")
        if self.undos and self.changes_since_undo == 0:
            return (f"已拦截：上次「撤销/清除」之后画布没有新的笔画，再点「{label}」没有东西可撤销。"
                    "直接用 device_ui_draw 画（一次画完整幅），不要先清空。")
        return None

    def note_action(self, tool: str, label: str = "", changed: Optional[bool] = None, region_change: Optional[float] = None,
                    ok: bool = True) -> None:
        if not ok:
            return
        if tool == "device_ui_tap" and is_undo_label(label):
            self.last_was_undo, self.undos, self.changes_since_undo = True, self.undos + 1, 0
            return
        if tool in GESTURE_TOOLS:
            # a measured zero region change is no change; no measurement (older phone app) counts as a possible change
            if region_change is None or region_change > 0 or changed:
                self.changes_since_undo += 1
        if tool != "device_ui_screenshot":
            self.last_was_undo = False


__all__ = ["detect", "screen_signals", "canvas_rect", "rect_of", "parse_tree", "label_of", "is_undo_label", "Space",
           "to_canvas", "svg_path", "svg_to_points", "fit_viewbox", "resample", "ellipse_pts", "bezier_pts",
           "shape_points", "normalize_draw", "normalize_drag", "normalize_pinch", "human_drag", "ease_out",
           "pinch_paths", "slider_target", "slider_verdict", "solve_slider", "CanvasState", "GESTURE_TOOLS",
           "SLIDER_LOCATE_PROMPT", "CANVAS_LOCATE_PROMPT", "parse_json_obj"]
