"""Call-only teaching, Skydive-style universal click-through screen annotations, and user-approved text handoff."""
from __future__ import annotations

import base64
import contextlib
import io
import math
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from . import device_bridge as db

_ANNOTATION_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["callout", "text", "box", "circle", "arrow", "stroke"],
            "description": (
                "callout=带指向箭头的气泡批注卡（适合标注解题过程/说明）；"
                "text=直接在屏幕原位写红字/答案（适合PDF/图片填空或打勾✓✗）；"
                "box=方框高亮；circle=画圈高亮；arrow=箭头指示；stroke=自由折线/下划线"
            ),
        },
        "nx": {"type": "number", "description": "目标锚点/中心横向比例坐标 0-1000"},
        "ny": {"type": "number", "description": "目标锚点/中心纵向比例坐标 0-1000"},
        "box_nx": {"type": "number", "description": "可选：callout 卡片中心横向位置 0-1000（省略则自动排版在目标旁不遮挡正文）"},
        "box_ny": {"type": "number", "description": "可选：callout 卡片中心纵向位置 0-1000"},
        "from_nx": {"type": "number", "description": "arrow 箭头起点横向坐标 0-1000"},
        "from_ny": {"type": "number", "description": "arrow 箭头起点纵向坐标 0-1000"},
        "w": {"type": "number", "description": "box/circle 宽度比例 0-1000"},
        "h": {"type": "number", "description": "box/circle 高度比例 0-1000"},
        "points": {
            "type": "array",
            "items": {"type": "array", "items": {"type": "number"}},
            "description": "stroke 折线坐标点 [[nx,ny], ...]（0-1000）",
        },
        "title": {"type": "string", "description": "可选短标题，如「第8题解析」"},
        "text": {"type": "string", "description": "标注文字内容（如解题步骤、答案、批改说明）"},
        "color": {"type": "string", "enum": ["orange", "red", "green", "blue", "yellow", "purple"]},
        "size": {"type": "number", "description": "text 原位文字字号（默认 20）"},
    },
}


def specs(device):
    return [
        {"type": "function", "function": {
            "name": "screen_annotate",
            "description": (
                "Skydive 式全屏透明浮层标注：可在屏幕**任何位置、任何软件之上**（Word、PDF、图片、网页、代码、图表等）"
                "直接画气泡解题批注卡(callout)、原位写答案/文字(text)、画框(box)、画圈(circle)、画箭头(arrow)或手绘线(stroke)，"
                "完全不修改底层文件，也不阻挡鼠标点击。action='clear' 清除屏幕上的全部标注。"
                "注意：需要看清题目计算或精准定位多处坐标时，优先交给 screen_do 由高清视觉引擎执行标注。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["show", "clear"], "description": "默认 show；clear 清除全部屏幕标注"},
                    "items": {"type": "array", "items": _ANNOTATION_ITEM_SCHEMA, "description": "1-16 条标注元素"},
                    "append": {"type": "boolean", "description": "true=保留已有标注并追加；false(默认)=替换为新标注"},
                    "duration_s": {"type": "integer", "description": "屏幕保留秒数（10-600，默认 180）"},
                    "device": device,
                },
            }}},
        {"type": "function", "function": {
            "name": "screen_guide",
            "description": "仅在用户明确说「教我怎么点 / 指给我看位置、我自己来点」或已开启教学模式时调用：在画面上圈出一个位置并显示提示，不替用户点击。"
                           "注意：用户让你「帮我做题 / 在屏幕或旁边标注 / 写解题过程 / 圈出重点」时请用 screen_do 或 screen_annotate，严禁调用本工具。",
            "parameters": {"type": "object", "properties": {
                "device": device, "nx": {"type": "number"}, "ny": {"type": "number"},
                "hint": {"type": "string", "description": "一句操作提示。nx、ny 为画面位置 0 到 1000。"}},
                "required": ["nx", "ny", "hint"]}}},
        {"type": "function", "function": {
            "name": "screen_transfer",
            "description": "用户明确要求把当前设备上的文字填入另一台设备时使用。device 是目标设备，"
                           "目标需预先打开普通输入框。展示预览，只在用户点确认后填入单行文字，不回车。禁止传递密码、验证码。",
            "parameters": {"type": "object", "properties": {
                "device": device, "text": {"type": "string"}, "field": {"type": "string", "description": "目标输入框标签，可省略"}},
                "required": ["device", "text"]}}},
    ]


@dataclass(frozen=True)
class Draft:
    token: str
    expires: float
    device: str
    target: str
    connection: str
    foreground: str
    seq: str
    index: int
    text: str


_VALID_KINDS = {"callout", "note", "text", "ink", "box", "rect", "circle", "oval", "arrow", "stroke", "freehand"}
_COLOR_RGB = {
    "orange": (255, 149, 0),
    "red": (255, 59, 48),
    "green": (52, 199, 89),
    "blue": (10, 132, 255),
    "yellow": (255, 204, 0),
    "purple": (191, 90, 242),
}
_FONT_CANDIDATES = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _clamp1000(v: Any, default: float = 500.0) -> float:
    try:
        f = float(v)
        if math.isfinite(f):
            return max(0.0, min(1000.0, round(f, 1)))
    except (TypeError, ValueError):
        pass
    return default


def normalize_annotations(a: dict) -> tuple[Optional[str], list[dict]]:
    """Validate and normalize screen_annotate items (supports shorthand single nx/ny/text as well as items=[...])."""
    raw_items = a.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        # Allow convenient single-annotation shorthand: {"nx": 520, "ny": 610, "text": "..."}
        if a.get("nx") is not None or a.get("text") or a.get("points"):
            raw_items = [a]
        else:
            return "screen_annotate 需要提供 items 列表（至少 1 条标注，含 nx/ny 和 text 等）", []
    clean: list[dict] = []
    for raw in raw_items[:16]:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "callout").strip().lower()
        if kind not in _VALID_KINDS:
            kind = "callout"
        color = str(raw.get("color") or ("red" if kind in ("text", "ink") else "orange")).strip().lower()
        if color not in _COLOR_RGB:
            color = "orange"
        text = str(raw.get("text") or raw.get("hint") or "").strip()[:360]
        title = str(raw.get("title") or "").strip()[:60]
        item: dict[str, Any] = {
            "kind": kind,
            "nx": _clamp1000(raw.get("nx"), 500.0),
            "ny": _clamp1000(raw.get("ny"), 500.0),
            "color": color,
        }
        if text:
            item["text"] = text
        if title:
            item["title"] = title
        for opt_k in ("box_nx", "box_ny", "from_nx", "from_ny", "nx2", "ny2", "w", "h", "r", "size"):
            if raw.get(opt_k) is not None:
                with contextlib.suppress(TypeError, ValueError):
                    fv = float(raw[opt_k])
                    if math.isfinite(fv):
                        item[opt_k] = round(max(1.0, min(1000.0, fv)), 1)
        if kind in ("stroke", "freehand"):
            pts = []
            for p in (raw.get("points") or [])[:40]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    pts.append([_clamp1000(p[0]), _clamp1000(p[1])])
            if len(pts) < 2:
                continue
            item["points"] = pts
        elif kind in ("callout", "note", "text", "ink") and not text and not title:
            continue
        clean.append(item)
    if not clean:
        return "没有有效的标注内容（callout/text 需包含 text 文字，stroke 需包含至少 2 个坐标点）", []
    return None, clean


def _load_pil_font(size: int):
    from PIL import ImageFont
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            with contextlib.suppress(Exception):
                return ImageFont.truetype(p, size)
    with contextlib.suppress(Exception):
        return ImageFont.load_default(size=size)
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int = 22) -> str:
    out_lines = []
    for para in str(text or "").splitlines() or [""]:
        line = ""
        units = 0.0
        for ch in para:
            w = 1.8 if ord(ch) > 127 else 1.0
            if units + w > max_chars and line:
                out_lines.append(line)
                line = ch
                units = w
            else:
                line += ch
                units += w
        out_lines.append(line)
    return "\n".join(out_lines[:10])


def render_annotations_jpeg(b64: str, items: list[dict]) -> Optional[str]:
    """Composite Skydive-style annotations onto a base64 JPEG screenshot (used for both phone call preview and
    ScreenExecutor visual self-verification while the Mac NSPanel keeps sharingType=.none)."""
    if not b64 or not items:
        return b64
    try:
        from PIL import Image, ImageDraw
        base = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGBA")
    except Exception:  # noqa: BLE001
        return b64
    W, H = base.size
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    scale = max(0.75, min(1.6, max(W, H) / 1100.0))
    font_body = _load_pil_font(max(12, round(15 * scale)))
    font_title = _load_pil_font(max(12, round(14 * scale)))
    placed: list[tuple[int, int, int, int]] = []

    def px(nx: float, ny: float) -> tuple[int, int]:
        return int(round(W * nx / 1000.0)), int(round(H * ny / 1000.0))

    def draw_arrow_line(p1: tuple[int, int], p2: tuple[int, int], rgb: tuple[int, int, int], width: int = 3):
        draw.line([p1, p2], fill=(*rgb, 240), width=width)
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        dist = math.hypot(dx, dy)
        if dist < 5:
            return
        ang = math.atan2(dy, dx)
        hlen = min(14 * scale, max(8 * scale, dist * 0.28))
        sp = math.pi / 6.0
        a1 = (int(p2[0] - hlen * math.cos(ang - sp)), int(p2[1] - hlen * math.sin(ang - sp)))
        a2 = (int(p2[0] - hlen * math.cos(ang + sp)), int(p2[1] - hlen * math.sin(ang + sp)))
        draw.polygon([p2, a1, a2], fill=(*rgb, 245))

    def draw_card(anchor: tuple[int, int], pref: Optional[tuple[int, int]], title: str, text: str,
                  rgb: tuple[int, int, int], dot: bool):
        wrapped = _wrap_text(text, 24)
        full = (f"{title}\n{wrapped}" if title and wrapped else (title or wrapped or "标注"))
        bbox = draw.multiline_textbbox((0, 0), full, font=font_body, spacing=4)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        cw, ch = int(tw + 24 * scale), int(th + 18 * scale)
        if pref:
            x0, y0 = pref[0] - cw // 2, pref[1] - ch // 2
        else:
            rx = anchor[0] + int(34 * scale)
            lx = anchor[0] - cw - int(34 * scale)
            x0 = rx if (rx + cw <= W - 10) else max(10, lx)
            y0 = anchor[1] - ch // 2
        x0 = max(8, min(W - cw - 8, x0))
        y0 = max(12, min(H - ch - 12, y0))
        for _ in range(4):
            hit = next((r for r in placed if not (x0 + cw + 6 < r[0] or x0 - 6 > r[2] or y0 + ch + 6 < r[1] or y0 - 6 > r[3])), None)
            if not hit:
                break
            y0 = hit[3] + 8 if (hit[3] + 8 + ch <= H - 10) else max(12, hit[1] - ch - 8)
        x1, y1 = x0 + cw, y0 + ch
        placed.append((x0, y0, x1, y1))

        sx = x0 if anchor[0] < x0 else (x1 if anchor[0] > x1 else (x0 + x1) // 2)
        sy = max(y0 + 10, min(y1 - 10, anchor[1]))
        if math.hypot(anchor[0] - sx, anchor[1] - sy) > 10:
            draw_arrow_line((sx, sy), anchor, rgb, max(2, round(2.5 * scale)))
        if dot:
            r = max(6, round(8 * scale))
            draw.ellipse([anchor[0] - r, anchor[1] - r, anchor[0] + r, anchor[1] + r],
                         fill=(*rgb, 55), outline=(*rgb, 245), width=max(2, round(2.5 * scale)))
        draw.rounded_rectangle([x0, y0, x1, y1], radius=max(8, round(10 * scale)),
                               fill=(20, 23, 30, 232), outline=(*rgb, 240), width=max(2, round(2 * scale)))
        ty = y0 + int(9 * scale)
        if title:
            draw.text((x0 + int(12 * scale), ty), title, font=font_title, fill=(*rgb, 255))
            tb = draw.textbbox((0, 0), title, font=font_title)
            ty += (tb[3] - tb[1]) + 4
        if wrapped:
            draw.multiline_text((x0 + int(12 * scale), ty), wrapped, font=font_body, fill=(255, 255, 255, 250), spacing=4)

    for it in items:
        kind = it.get("kind", "callout")
        rgb = _COLOR_RGB.get(it.get("color", "orange"), (255, 149, 0))
        text = str(it.get("text") or "")
        title = str(it.get("title") or "")
        ax, ay = px(float(it.get("nx", 500)), float(it.get("ny", 500)))

        if kind in ("text", "ink"):
            f_ink = _load_pil_font(max(13, round(float(it.get("size") or 20) * scale)))
            s = text or title
            tb = draw.multiline_textbbox((0, 0), s, font=f_ink, spacing=2)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            ox = max(4, min(W - tw - 10, ax - 3))
            oy = max(4, min(H - th - 8, ay - th // 2))
            draw.rounded_rectangle([ox - 5, oy - 3, ox + tw + 5, oy + th + 3], radius=5,
                                   fill=(255, 255, 255, 222), outline=(*rgb, 150), width=1)
            draw.multiline_text((ox, oy), s, font=f_ink, fill=(*rgb, 255), spacing=2)
        elif kind in ("box", "rect"):
            if it.get("nx2") is not None and it.get("ny2") is not None:
                bx, by = px(float(it["nx2"]), float(it["ny2"]))
                x0, y0, x1, y1 = min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)
            else:
                bw = max(16, int(W * float(it.get("w") or 120) / 1000.0))
                bh = max(16, int(H * float(it.get("h") or 60) / 1000.0))
                x0, y0, x1, y1 = ax - bw // 2, ay - bh // 2, ax + bw // 2, ay + bh // 2
            draw.rounded_rectangle([x0, y0, x1, y1], radius=6, fill=(*rgb, 28),
                                   outline=(*rgb, 245), width=max(2, round(3 * scale)))
            if text or title:
                draw_card((x1, (y0 + y1) // 2), None, title, text, rgb, False)
        elif kind in ("circle", "oval"):
            r_spec = it.get("r")
            bw = max(18, int(W * (float(r_spec) * 2 if r_spec else float(it.get("w") or 90)) / 1000.0))
            bh = bw if r_spec else max(18, int(H * float(it.get("h") or 60) / 1000.0))
            x0, y0, x1, y1 = ax - bw // 2, ay - bh // 2, ax + bw // 2, ay + bh // 2
            draw.ellipse([x0, y0, x1, y1], fill=(*rgb, 30), outline=(*rgb, 245), width=max(2, round(3 * scale)))
            if text or title:
                draw_card((x1, ay), None, title, text, rgb, False)
        elif kind == "arrow":
            fx, fy = px(float(it.get("from_nx", max(0, float(it.get("nx", 500)) - 110))),
                        float(it.get("from_ny", max(0, float(it.get("ny", 500)) - 70))))
            draw_arrow_line((fx, fy), (ax, ay), rgb, max(2, round(3 * scale)))
            if text or title:
                draw_card((fx, fy), (fx, max(24, fy - int(32 * scale))), title, text, rgb, False)
        elif kind in ("stroke", "freehand"):
            pts = [px(float(p[0]), float(p[1])) for p in (it.get("points") or [])]
            if len(pts) >= 2:
                draw.line(pts, fill=(*rgb, 240), width=max(2, round(3.5 * scale)))
                if text or title:
                    draw_card(pts[-1], None, title, text, rgb, False)
        else:
            pref = px(float(it["box_nx"]), float(it["box_ny"])) if ("box_nx" in it and "box_ny" in it) else None
            draw_card((ax, ay), pref, title, text, rgb, True)

    out_im = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    out_im.save(buf, "JPEG", quality=78)
    return base64.b64encode(buf.getvalue()).decode()


async def clear_annotations(sc) -> str:
    sc.active_annotations = []
    d = getattr(sc.hub, "online", {}).get(sc.device_id)
    if sc.device == "mac" and d:
        with contextlib.suppress(Exception):
            await d["send"]({"type": "annotate_clear"})
            if sc.marker:
                _, mid = sc.marker
                sc.marker = None
                await d["send"]({"type": "guide_clear", "id": mid})
    await sc.publish("ready")
    return "已清除屏幕上的全部浮层标注"


async def annotate(sc, a: dict) -> str:
    """Render Skydive-style persistent click-through annotations on the Mac desktop overlay (and call preview)."""
    from .screen_control import Receipt, shrink_jpeg

    act = str(a.get("action") or "show").strip().lower()
    if act == "clear":
        sc.receipt = Receipt("verified", "已清除屏幕标注")
        return await clear_annotations(sc)

    err, items = normalize_annotations(a)
    if err:
        sc.receipt = Receipt("failed", err)
        return err

    append = bool(a.get("append"))
    try:
        dur = max(10, min(600, int(a.get("duration_s") or 180)))
    except (TypeError, ValueError):
        dur = 180

    if append and getattr(sc, "active_annotations", None):
        sc.active_annotations = (list(sc.active_annotations) + items)[-24:]
    else:
        sc.active_annotations = list(items[:24])

    d = getattr(sc.hub, "online", {}).get(sc.device_id)
    feats = (d.get("features") or {}) if isinstance(d, dict) else {}
    sent_mac_overlay = False
    legacy_fallback = False

    if sc.device == "mac" and d and not sc._stopped():
        if feats.get("screen_annotate"):
            await d["send"]({
                "type": "annotate",
                "action": "show",
                "items": items,
                "append": append,
                "duration_s": dur,
                "foreground": sc.bundle,
            })
            sent_mac_overlay = True
        elif feats.get("screen_guide"):
            # Graceful fallback when Mac menu-bar app has not been updated to v4.0.81 yet
            first = items[0]
            label = "：".join(x for x in (first.get("title"), first.get("text")) if x) or "标注位置"
            sc.marker = (sc.device_id, sc.intent or "ann")
            await d["send"]({
                "type": "guide",
                "id": sc.marker[1],
                "nx": first["nx"],
                "ny": first["ny"],
                "hint": label[:100],
                "foreground": sc.bundle,
            })
            legacy_fallback = True

    # Also render annotated preview onto the call screen card (works for both Mac and iPhone!)
    res = await sc.capture("screenshot", reuse=True)
    if isinstance(res, dict) and res.get("ok") and not sc._stopped():
        raw_b64 = (res.get("result") or {}).get("jpeg_b64") or ""
        composed = render_annotations_jpeg(raw_b64, sc.active_annotations) if raw_b64 else ""
        preview = shrink_jpeg(composed) if composed else None
        if preview and sc.notify:
            first = sc.active_annotations[-1]
            hint = "：".join(x for x in (first.get("title"), first.get("text")) if x)[:100] or f"已标注 {len(sc.active_annotations)} 处"
            await sc.publish("guide", nx=first["nx"], ny=first["ny"], hint=hint, jpeg=preview)

    sc.receipt = Receipt("verified", f"已在屏幕浮层标注 {len(items)} 处")
    summaries = []
    for it in items[:4]:
        txt = (f"{it['title']}：{it.get('text', '')}" if it.get("title") else it.get("text", "")).strip()
        summaries.append(f"{it['kind']}@({int(it['nx'])},{int(it['ny'])})" + (f"「{txt[:36]}」" if txt else ""))
    detail = "、".join(summaries)
    if sent_mac_overlay:
        return f"已在 Mac 屏幕透明浮层直接标出 {len(items)} 处（{detail}；不修改底层文件，点击屏幕右上角「清除标注」可随时关闭）"
    if legacy_fallback:
        return (f"已在手机通话界面生成完整屏幕标注预览并发送基础定位圈（{detail}）；"
                "提示：更新 Mac 端 AIW 菜单栏应用到最新版后可在 Mac 桌面持久显示多处气泡/文字/框线浮层标注")
    return f"已在通话画面生成 {len(items)} 处屏幕标注预览（{detail}）"


async def stage(sc, a):
    if not sc.active or sc.teaching or not sc.notify:
        return "请先查看来源设备并退出教学模式"
    device, text = a.get("device"), a.get("text")
    if device not in ("mac", "iphone") or device == sc.device:
        return "请指定另一台目标设备"
    target = sc.available().get(device)
    if not target:
        return "目标设备不可用"
    if (not isinstance(text, str) or not text.strip() or len(text) > 500 or not text.isprintable()
            or db._PIN_RE.match(text) or re.search("密码|验证码|口令|password|passcode", text, re.I)):
        return "只可传递不含敏感信息的单行普通文字（最多 500 字）"
    tool = "mac_tree" if device == "mac" else "ui_tree"
    connection = sc.hub.online.get(target, {}).get("connection", "")
    res = await sc.hub.capture(tool, {"max_nodes": 150}, target, ttl=6)
    if not res.get("ok") or sc._stopped():
        return "目标设备离线或无法读取，请检查目标屏幕"
    r = res["result"]
    fg = r.get("foreground") or r.get("bundle_id")
    seq = r.get("seq")
    if not fg or not seq or r.get("partial"):
        return "无法确认目标窗口，请打开有可识别输入框的页面"
    want = str(a.get("field") or "").strip().casefold()
    choices = []
    for line in (r.get("tree") or r.get("text") or "").splitlines():
        match = db._TREE_LINE_RE.match(line.strip())
        if not match:
            continue
        body = match.group(2)
        if not re.match(r"^(textField|searchField|textArea|textView)\b", body):
            continue
        if re.search("密码|验证码|口令|password|passcode|屏外", line, re.I):
            continue
        if not want or want in body.casefold():
            choices.append((int(match.group(1)), body))
    if len(choices) != 1:
        return "无法唯一确定普通输入框，请指定输入框标签"
    idx, label = choices[0]
    sc.draft = Draft(uuid.uuid4().hex, time.monotonic() + 45, device, target, connection, fg, seq, idx, text)
    await sc.publish("transfer", token=sc.draft.token, target=device, app=r.get("foreground_name") or fg,
                     field=label[:60], text=text)
    return "已展示跨端填入预览，等待用户在通话界面确认，勿自行输入或提交"


async def guide(sc, a):
    from .screen_control import shrink_jpeg
    try:
        x, y = float(a["nx"]), float(a["ny"])
    except (KeyError, TypeError, ValueError):
        return "请指定标注位置"
    hint = str(a.get("hint") or "").strip()[:100]
    if not hint or not all(math.isfinite(n) and 0 <= n <= 1000 for n in (x, y)):
        return "请提供简短提示和 0 到 1000 的坐标"
    if not sc.notify or not sc.streaming:
        return "当前无法展示画面，已保持只读教学，请口头说明"
    res = await sc.capture("screenshot")
    if not res.get("ok") or sc._stopped() or not sc.streaming:
        return "画面不可用，已暂停标注"
    r = res["result"]
    if sc.bundle and r.get("foreground") and r["foreground"] != sc.bundle:
        return "前台已经改变，请重新查看"
    image = shrink_jpeg(r.get("jpeg_b64") or "")
    if not image:
        return "未取得可标注的画面"
    await sc.publish("guide", nx=x, ny=y, hint=hint, jpeg=image)
    d = getattr(sc.hub, "online", {}).get(sc.device_id)
    if sc.device == "mac" and d and (d.get("features") or {}).get("screen_guide") and not sc._stopped():
        sc.marker = (sc.device_id, sc.intent)
        await d["send"]({"type": "guide", "id": sc.intent, "nx": x, "ny": y, "hint": hint, "foreground": r.get("foreground")})
    return "已圈出目标，等待用户自行操作"
