"""Content-addressed, immutable local media for review and delivery."""
import array
import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import re
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .content import extract_spoken_line, pick_video_style, split_video_segments, video_plan

log = logging.getLogger("aiw.social.video")
MAX_BYTES = 120 * 1024 * 1024
FRAME_W, FRAME_H = 720, 1280

_SERIF_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font8/6372627020b45393e500bb1661c460d4a93aff49.asset/AssetData/LiSongPro.ttf",
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font8/259e8f5a322e8dae602d51ac00aefb3d6b05c224.asset/AssetData/SimSong.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)

_SANS_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font8/86ba2c91f017a3749571a82f2c6d890ac7ffb2fb.asset/AssetData/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)


def _load_cjk_font(size: int, style: str = "serif") -> ImageFont.FreeTypeFont:
    """Load Simplified Chinese (SC) Noto Serif / Sans CJK font from TTC/TTF."""
    candidates = _SERIF_FONTS if style == "serif" else _SANS_FONTS
    for path in candidates:
        if not Path(path).is_file():
            continue
        if path.lower().endswith(".ttc"):
            best = None
            for idx in range(6):
                try:
                    f = ImageFont.truetype(path, size=size, index=idx)
                    name = " ".join(str(x) for x in f.getname()).upper()
                    if "SC" in name or "PINGFANG SC" in name or "SONGTI SC" in name:
                        return f
                    if best is None:
                        best = f
                except Exception:
                    break
            if best is not None:
                return best
        else:
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _has_audio(path: Path) -> bool:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        return "audio" in (r.stdout or "")
    except Exception:
        return False


def _clip_duration(path: Path, default: float = 10.0) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        v = float((r.stdout or "").strip())
        return v if v > 0 else default
    except Exception:
        return default


def detect_speech_bounds(path: Path, total_dur: float) -> tuple[float, float]:
    """Detect (speech_start_s, speech_end_s) via 50ms PCM RMS envelope. Robust to light BGM/ambient noise."""
    if total_dur <= 1.0 or not _has_audio(path):
        return 0.0, total_dur
    try:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
            capture_output=True, timeout=20,
        )
        raw = res.stdout or b""
        if len(raw) < 1600:
            return 0.0, total_dur
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
        win = 400  # 50ms @ 8kHz
        rms = []
        for i in range(0, len(samples) - win + 1, win):
            chunk = samples[i : i + win]
            acc = sum(x * x for x in chunk)
            rms.append(math.sqrt(acc / win))
        if len(rms) < 10:
            return 0.0, total_dur
        ordered = sorted(rms)
        p95 = ordered[int(len(ordered) * 0.95)]
        p15 = ordered[int(len(ordered) * 0.15)]
        if p95 < 250:
            return 0.0, total_dur
        thr = max(240.0, p15 + (p95 - p15) * 0.22)
        active = [idx for idx, val in enumerate(rms) if val >= thr]
        if not active:
            return 0.0, total_dur
        first_idx = next((idx for idx in active if any(idx < j <= idx + 3 for j in active)), active[0])
        last_idx = next((idx for idx in reversed(active) if any(idx - 3 <= j < idx for j in active)), active[-1])
        start_s = max(0.0, first_idx * 0.05)
        end_s = min(total_dur, (last_idx + 1) * 0.05)
        if end_s - start_s < 1.0:
            return 0.0, total_dur
        return start_s, end_s
    except Exception:
        return 0.0, total_dur


def _wrap_cjk(text: str, max_chars: int) -> list[str]:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return []
    if len(s) <= max_chars:
        return [s]
    mid = len(s) // 2
    best = None
    for m in re.finditer(r"[？?！!，,。：:｜|、\s]", s):
        pos = m.end()
        if 3 <= pos <= len(s) - 2 and pos <= max_chars and (len(s) - pos) <= max_chars + 2:
            if best is None or abs(pos - mid) < abs(best - mid):
                best = pos
    if best is not None:
        return [s[:best].strip(), s[best:].strip()]
    lines = []
    while s:
        lines.append(s[:max_chars].strip())
        s = s[max_chars:].strip()
        if len(lines) == 2 and s:
            lines[-1] = (lines[-1][:-1] + "…") if len(lines[-1]) >= max_chars else lines[-1]
            break
    return [ln for ln in lines if ln]


def split_caption_chunks(spoken: str, max_chars: int = 12) -> list[str]:
    """Split spoken Mandarin text into short Douyin-friendly subtitle phrases."""
    s = re.sub(r"\s+", "", (spoken or "").strip())
    if not s:
        return []
    raw_parts = [p.strip() for p in re.split(r"[，。！？；、,!?;]+", s) if p.strip()]
    chunks: list[str] = []
    for part in raw_parts:
        if len(part) <= max_chars:
            chunks.append(part)
        else:
            n = math.ceil(len(part) / max_chars)
            step = math.ceil(len(part) / n)
            for i in range(0, len(part), step):
                piece = part[i : i + step].strip()
                if piece:
                    chunks.append(piece)
    return chunks


def _draw_sparkle(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill=(255, 252, 240, 235)):
    inner = r * 0.24
    pts = [
        (cx, cy - r), (cx + inner, cy - inner),
        (cx + r, cy), (cx + inner, cy + inner),
        (cx, cy + r), (cx - inner, cy + inner),
        (cx - r, cy), (cx - inner, cy - inner),
    ]
    draw.polygon(pts, fill=fill)


def _draw_soft_shadow_text(canvas: Image.Image, pos: tuple[float, float], text: str, font, fill,
                           blur_radius: int = 8, shadow_alpha: int = 175, stroke_w: int = 0):
    sh = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.text((pos[0], pos[1] + 3), text, font=font, fill=(0, 0, 0, shadow_alpha),
            stroke_width=max(2, stroke_w + 1), stroke_fill=(0, 0, 0, shadow_alpha))
    sh = sh.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    canvas.alpha_composite(sh)
    d = ImageDraw.Draw(canvas)
    if stroke_w > 0:
        d.text(pos, text, font=font, fill=fill, stroke_width=stroke_w, stroke_fill=(15, 16, 22, 160))
    else:
        d.text(pos, text, font=font, fill=fill)


def _draw_tracked_text(canvas: Image.Image, center_x: int, top_y: int, text: str, font, fill,
                       tracking: int = 4, blur_radius: int = 8, shadow_alpha: int = 175, stroke_w: int = 0) -> int:
    """Draw horizontally centered text with custom letter-spacing (tracking) sharing one baseline."""
    tmp = ImageDraw.Draw(canvas)
    advances = [int(round(tmp.textlength(ch, font=font))) for ch in text]
    full_bb = tmp.textbbox((0, 0), text, font=font)
    total_w = sum(advances) + tracking * max(0, len(text) - 1)
    x = center_x - total_w // 2
    y = top_y - full_bb[1]
    for ch, adv in zip(text, advances):
        _draw_soft_shadow_text(canvas, (x, y), ch, font, fill,
                               blur_radius=blur_radius, shadow_alpha=shadow_alpha, stroke_w=stroke_w)
        x += adv + tracking
    return max(36, full_bb[3] - full_bb[1])


def _draw_soft_glow(canvas: Image.Image, x0: int, y0: int, x1: int, y1: int, alpha: int = 95, radius: int = 36):
    glow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([x0, y0, x1, y1], fill=(8, 10, 16, alpha))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=radius))
    canvas.alpha_composite(glow)


def _draw_swoosh_arc(canvas: Image.Image, x0: int, y0: int, x1: int, y1: int, color=(255, 250, 238, 155)):
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.arc([x0 - 22, y0 - 24, x0 + 180, y0 + 82], start=145, end=330, fill=color, width=2)
    d.arc([x1 - 180, y1 - 82, x1 + 18, y1 + 22], start=325, end=135, fill=color, width=2)
    _draw_sparkle(d, x0 + 6, y0 - 14, 11, (255, 252, 240, 235))
    _draw_sparkle(d, x1 - 4, y1 + 6, 13, (255, 246, 215, 240))
    _draw_sparkle(d, x1 + 14, y1 - 12, 6, (255, 255, 255, 200))
    canvas.alpha_composite(layer)


def _draw_speech_icon(draw: ImageDraw.ImageDraw, x: int, y: int, color=(255, 255, 255, 240)):
    draw.rounded_rectangle([x + 12, y + 6, x + 31, y + 22], radius=5, fill=(255, 255, 255, 195))
    draw.polygon([(x + 25, y + 21), (x + 30, y + 26), (x + 29, y + 20)], fill=(255, 255, 255, 195))
    draw.rounded_rectangle([x, y, x + 22, y + 17], radius=5, fill=color)
    draw.polygon([(x + 4, y + 16), (x + 2, y + 22), (x + 10, y + 16)], fill=color)
    for dx in (6, 11, 16):
        draw.ellipse([x + dx - 1, y + 7, x + dx + 1, y + 10], fill=(35, 38, 46, 220))


def _render_cover_title_png(title: str, out_path: Path, account_name: str = "", style: str = "editorial") -> bool:
    """Render one of 6 distinct designer cover-title overlays (lower-middle torso safe zone, zero face occlusion)."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        return False
    style = style if style in ("editorial", "cinema", "magazine", "highlight", "gallery", "minimal") else "editorial"
    lines = _wrap_cjk(clean, 11 if len(clean) <= 20 else 13)[:2]
    im = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    tmp = ImageDraw.Draw(im)

    if style == "cinema":
        # Film title aesthetic: delicate top/bottom letterbox accent hairlines + tracked Serif typography
        font = _load_cjk_font(48 if max(len(x) for x in lines) <= 10 else 42, style="serif")
        sub_font = _load_cjk_font(20, style="sans")
        tracking = 5 if max(len(x) for x in lines) <= 10 else 3
        block_h = len(lines) * 56 + (len(lines) - 1) * 16
        y0 = 775 - block_h // 2
        _draw_soft_glow(im, 40, y0 - 70, FRAME_W - 40, y0 + block_h + 70, alpha=110, radius=38)

        # Delicate horizontal film rules framing top & bottom of the title
        deco = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
        dd = ImageDraw.Draw(deco)
        dd.line([(160, y0 - 28), (FRAME_W - 160, y0 - 28)], fill=(255, 240, 200, 175), width=2)
        dd.line([(230, y0 + block_h + 24), (FRAME_W - 230, y0 + block_h + 24)], fill=(255, 240, 200, 155), width=2)
        dd.ellipse([FRAME_W // 2 - 3, y0 + block_h + 21, FRAME_W // 2 + 3, y0 + block_h + 27], fill=(248, 205, 115, 235))
        im.alpha_composite(deco)

        tag = (account_name or "VLOG NOTES")[:18]
        tb = tmp.textbbox((0, 0), tag, font=sub_font)
        _draw_soft_shadow_text(
            im, ((FRAME_W - (tb[2] - tb[0])) // 2 - tb[0], y0 - 58 - tb[1]),
            tag, sub_font, (255, 234, 185, 225), blur_radius=5, shadow_alpha=155,
        )
        cy = y0
        for idx, ln in enumerate(lines):
            col = (255, 254, 248, 255) if idx == 0 else (246, 236, 212, 248)
            lh = _draw_tracked_text(im, FRAME_W // 2, cy, ln, font, col, tracking=tracking, blur_radius=10, shadow_alpha=190, stroke_w=1)
            cy += lh + 18

    elif style == "magazine":
        # Asymmetric left-aligned high-contrast editorial typography + warm amber vertical accent bar
        f1 = _load_cjk_font(54 if len(lines[0]) <= 10 else 46, style="sans")
        f2 = _load_cjk_font(44 if len(lines) > 1 and len(lines[1]) <= 12 else 38, style="serif")
        tag_font = _load_cjk_font(22, style="sans")
        b1 = tmp.textbbox((0, 0), lines[0], font=f1)
        h1 = b1[3] - b1[1]
        h2 = (tmp.textbbox((0, 0), lines[1], font=f2)[3] - tmp.textbbox((0, 0), lines[1], font=f2)[1]) if len(lines) > 1 else 0
        block_h = h1 + (18 + h2 if h2 else 0)
        y0 = 780 - block_h // 2
        left_x = 84

        _draw_soft_glow(im, 20, y0 - 70, FRAME_W - 20, y0 + block_h + 70, alpha=115, radius=40)

        deco = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
        dd = ImageDraw.Draw(deco)
        # Bold warm-amber vertical designer accent bar
        dd.rounded_rectangle([left_x - 24, y0 - 4, left_x - 15, y0 + block_h + 6], radius=4, fill=(246, 174, 58, 245))
        # Subtle pill eyebrow above
        label = (account_name or "双城观察")[:14]
        lb = tmp.textbbox((0, 0), label, font=tag_font)
        lw, lh = lb[2] - lb[0], lb[3] - lb[1]
        dd.rounded_rectangle([left_x, y0 - 48, left_x + lw + 26, y0 - 16], radius=16,
                             fill=(246, 174, 58, 215))
        dd.text((left_x + 13 - lb[0], y0 - 48 + (32 - lh) // 2 - lb[1]), label, font=tag_font, fill=(20, 18, 16, 250))
        im.alpha_composite(deco)

        _draw_soft_shadow_text(im, (left_x - b1[0], y0 - b1[1]), lines[0], f1, (255, 255, 255, 255), blur_radius=9, shadow_alpha=195, stroke_w=1)
        if len(lines) > 1:
            b2 = tmp.textbbox((0, 0), lines[1], font=f2)
            _draw_soft_shadow_text(im, (left_x - b2[0], y0 + h1 + 18 - b2[1]), lines[1], f2, (255, 236, 188, 255), blur_radius=8, shadow_alpha=185, stroke_w=1)

    elif style == "highlight":
        # Viral clean bold Sans + slanted warm-gold highlighter brush stripe behind the punchline
        font = _load_cjk_font(52 if max(len(x) for x in lines) <= 10 else 45, style="sans")
        boxes = [tmp.textbbox((0, 0), ln, font=font) for ln in lines]
        ws = [b[2] - b[0] for b in boxes]
        hs = [b[3] - b[1] for b in boxes]
        gap = 18
        block_h = sum(hs) + gap * (len(lines) - 1)
        y0 = 780 - block_h // 2

        _draw_soft_glow(im, 40, y0 - 60, FRAME_W - 40, y0 + block_h + 60, alpha=105, radius=36)

        # Draw angled warm-amber brush stripe behind the emphasis line (line 2 if 2 lines, else line 1)
        emph_idx = len(lines) - 1
        emph_y = y0 + sum(hs[:emph_idx]) + gap * emph_idx
        ew, eh = ws[emph_idx], hs[emph_idx]
        ex0 = (FRAME_W - ew) // 2 - 16
        ex1 = ex0 + ew + 32
        brush = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
        bd = ImageDraw.Draw(brush)
        bd.polygon([
            (ex0 + 8, emph_y + int(eh * 0.48)),
            (ex1, emph_y + int(eh * 0.36)),
            (ex1 - 8, emph_y + eh + 8),
            (ex0, emph_y + eh + 12),
        ], fill=(242, 168, 42, 215))
        im.alpha_composite(brush)

        cy = y0
        for ln, lw, lh, bb in zip(lines, ws, hs, boxes):
            tx = (FRAME_W - lw) // 2 - bb[0]
            _draw_soft_shadow_text(im, (tx, cy - bb[1]), ln, font, (255, 255, 255, 255), blur_radius=8, shadow_alpha=200, stroke_w=2)
            cy += lh + gap

    elif style == "gallery":
        # Airy luxury gallery hairline frame (zero opaque fill!) + corner L-brackets + Serif title
        font = _load_cjk_font(48 if max(len(x) for x in lines) <= 11 else 42, style="serif")
        tag_font = _load_cjk_font(20, style="sans")
        boxes = [tmp.textbbox((0, 0), ln, font=font) for ln in lines]
        ws = [b[2] - b[0] for b in boxes]
        hs = [b[3] - b[1] for b in boxes]
        gap = 16
        inner_w = min(FRAME_W - 120, max(ws) + 64)
        inner_h = sum(hs) + gap * (len(lines) - 1) + 56
        x0 = (FRAME_W - inner_w) // 2
        y0 = 780 - inner_h // 2
        x1, y1 = x0 + inner_w, y0 + inner_h

        _draw_soft_glow(im, x0 - 45, y0 - 45, x1 + 45, y1 + 45, alpha=110, radius=34)

        frame = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
        fd = ImageDraw.Draw(frame)
        # Subtle translucent glass wash + whisper-thin gallery border
        fd.rectangle([x0, y0, x1, y1], fill=(12, 14, 20, 48), outline=(255, 250, 240, 155), width=1)
        # Four crisp gold-white L-corner ticks
        c_len = 16
        ccol = (255, 232, 178, 240)
        for (px, py, dx, dy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
            fd.line([(px, py), (px + dx * c_len, py)], fill=ccol, width=3)
            fd.line([(px, py), (px, py + dy * c_len)], fill=ccol, width=3)
        im.alpha_composite(frame)

        if account_name:
            tag = account_name[:16]
            tb = tmp.textbbox((0, 0), tag, font=tag_font)
            tw = tb[2] - tb[0]
            _draw_soft_shadow_text(
                im, ((FRAME_W - tw) // 2 - tb[0], y0 - 30 - tb[1]),
                tag, tag_font, (255, 236, 192, 235), blur_radius=5, shadow_alpha=160,
            )

        cy = y0 + 28
        for idx, (ln, lw, lh, bb) in enumerate(zip(lines, ws, hs, boxes)):
            tx = (FRAME_W - lw) // 2 - bb[0]
            col = (255, 253, 246, 255) if idx == 0 else (255, 238, 196, 255)
            _draw_soft_shadow_text(im, (tx, cy - bb[1]), ln, font, col, blur_radius=8, shadow_alpha=180, stroke_w=1)
            cy += lh + gap

    elif style == "minimal":
        # Pure minimalist film-grade Serif title — zero ornaments, maximum breathing space
        font = _load_cjk_font(48 if max(len(x) for x in lines) <= 11 else 42, style="serif")
        boxes = [tmp.textbbox((0, 0), ln, font=font) for ln in lines]
        ws = [b[2] - b[0] for b in boxes]
        hs = [b[3] - b[1] for b in boxes]
        gap = 16
        block_h = sum(hs) + gap * (len(lines) - 1)
        y0 = 785 - block_h // 2
        _draw_soft_glow(im, 50, y0 - 50, FRAME_W - 50, y0 + block_h + 50, alpha=88, radius=36)
        cy = y0
        for ln, lw, lh, bb in zip(lines, ws, hs, boxes):
            tx = (FRAME_W - lw) // 2 - bb[0]
            _draw_soft_shadow_text(im, (tx, cy - bb[1]), ln, font, (255, 255, 255, 252), blur_radius=10, shadow_alpha=185)
            cy += lh + gap

    else:
        # "editorial": airy Serif + soft glow + delicate swoosh arcs & 4-point sparkles (inspired by Image 2)
        font = _load_cjk_font(52 if max(len(x) for x in lines) <= 10 else 46, style="serif")
        eyebrow_font = _load_cjk_font(22, style="sans")
        boxes = [tmp.textbbox((0, 0), ln, font=font) for ln in lines]
        ws = [b[2] - b[0] for b in boxes]
        hs = [b[3] - b[1] for b in boxes]
        gap = 16
        block_w = min(FRAME_W - 88, max(ws))
        block_h = sum(hs) + gap * (len(lines) - 1)
        y0 = 775 - block_h // 2
        x0 = (FRAME_W - block_w) // 2
        x1, y1 = x0 + block_w, y0 + block_h

        _draw_soft_glow(im, x0 - 80, y0 - 65, x1 + 80, y1 + 65, alpha=105, radius=36)
        _draw_swoosh_arc(im, x0, y0, x1, y1)

        if account_name:
            tag = f"·  {account_name[:16]}  ·"
            tb = tmp.textbbox((0, 0), tag, font=eyebrow_font)
            tw = tb[2] - tb[0]
            _draw_soft_shadow_text(
                im, ((FRAME_W - tw) // 2 - tb[0], y0 - 44 - tb[1]),
                tag, eyebrow_font, (255, 238, 198, 235), blur_radius=5, shadow_alpha=155,
            )

        cy = y0
        for idx, (ln, lw, lh, bb) in enumerate(zip(lines, ws, hs, boxes)):
            tx = (FRAME_W - lw) // 2 - bb[0]
            col = (255, 253, 245, 255) if idx == 0 else (255, 240, 196, 255)
            _draw_soft_shadow_text(im, (tx, cy - bb[1]), ln, font, col, blur_radius=9, shadow_alpha=185, stroke_w=1)
            cy += lh + gap

    im.save(out_path, "PNG")
    return True


def _extract_cta_question(spoken_lines: list[str], title: str = "") -> str:
    last = (spoken_lines[-1] if spoken_lines else "").strip()
    if last:
        for part in reversed(re.split(r"[。！!；;]+", last)):
            p = part.strip()
            if "？" in p or "?" in p:
                q = re.sub(r"(?:欢迎|记得|点击)?(?:在)?评论区(?:聊聊|告诉我|见).*$", "", p).strip(" ，,")
                if len(q) >= 6:
                    return q[:26]
        clean = re.sub(r"(?:欢迎|记得|点个)?(?:点赞|收藏|关注|先存下来|评论区聊聊|评论区见|方便回看哦?)+[。！!，,]*$", "", last).strip(" ，,。")
        clauses = [c.strip() for c in re.split(r"[，,。！!]+", clean) if len(c.strip()) >= 5]
        if clauses and len(clauses[-1]) <= 18:
            return f"关于{clauses[-1]}，你怎么看？"
    t = re.sub(r"[？?！!。]+$", "", (title or "").strip())
    if t:
        short = re.split(r"[，,：:｜|]", t)[0][:14]
        return f"关于{short}，你怎么看？"
    return "你有什么想法？欢迎聊聊"


def _render_ending_cta_png(question: str, out_path: Path, cta_label: str = "评论区聊聊", style: str = "editorial") -> bool:
    """Render an ending interactive card matching the chosen video style."""
    clean_q = re.sub(r"\s+", " ", (question or "").strip())
    cta_label = (cta_label or "评论区聊聊").strip()[:16]
    lines = _wrap_cjk(clean_q, 12)[:2] if clean_q else []
    q_style = "sans" if style in ("magazine", "highlight") else "serif"
    q_font = _load_cjk_font(44 if (not lines or max(len(x) for x in lines) <= 11) else 38, style=q_style)
    btn_font = _load_cjk_font(28, style="sans")

    im = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    tmp_draw = ImageDraw.Draw(im)

    line_boxes = [tmp_draw.textbbox((0, 0), ln, font=q_font) for ln in lines]
    line_ws = [b[2] - b[0] for b in line_boxes]
    line_hs = [b[3] - b[1] for b in line_boxes]
    gap = 14
    q_w = min(FRAME_W - 96, max(line_ws)) if line_ws else 280
    q_h = (sum(line_hs) + gap * (len(lines) - 1)) if line_hs else 0

    bb = tmp_draw.textbbox((0, 0), cta_label, font=btn_font)
    btn_tw, btn_th = bb[2] - bb[0], bb[3] - bb[1]
    icon_w = 34
    cap_w = icon_w + 12 + btn_tw + 52
    cap_h = max(56, btn_th + 24)
    total_h = q_h + (24 if q_h else 0) + cap_h

    y0 = 875 - total_h // 2
    x0 = (FRAME_W - max(q_w, cap_w)) // 2
    x1 = x0 + max(q_w, cap_w)
    y1 = y0 + total_h

    _draw_soft_glow(im, x0 - 70, y0 - 55, x1 + 70, y1 + 55, alpha=105, radius=34)
    if style in ("editorial", "gallery"):
        _draw_swoosh_arc(im, x0, y0, x1, y1)

    cy = y0
    for ln, lw, lh, lbox in zip(lines, line_ws, line_hs, line_boxes):
        tx = (FRAME_W - lw) // 2 - lbox[0]
        ty = cy - lbox[1]
        _draw_soft_shadow_text(im, (tx, ty), ln, q_font, (255, 253, 246, 255), blur_radius=8, shadow_alpha=180, stroke_w=1)
        cy += lh + gap

    cap_x0 = (FRAME_W - cap_w) // 2
    cap_y0 = cy + (20 if q_h else 0)
    cap_layer = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    cd = ImageDraw.Draw(cap_layer)
    if style in ("magazine", "highlight"):
        fill_c, outline_c = (242, 168, 42, 200), (255, 240, 200, 235)
    elif style == "minimal":
        fill_c, outline_c = (15, 18, 24, 72), (255, 255, 255, 175)
    else:
        fill_c, outline_c = (18, 22, 30, 105), (255, 255, 255, 215)
    cd.rounded_rectangle([cap_x0, cap_y0, cap_x0 + cap_w, cap_y0 + cap_h], radius=cap_h // 2,
                         fill=fill_c, outline=outline_c, width=2)
    content_w = icon_w + 12 + btn_tw
    content_x = cap_x0 + (cap_w - content_w) // 2
    _draw_speech_icon(cd, content_x, cap_y0 + (cap_h - 24) // 2)
    cd.text(
        (content_x + icon_w + 12 - bb[0], cap_y0 + (cap_h - btn_th) // 2 - bb[1]),
        cta_label, font=btn_font, fill=(255, 255, 255, 250),
    )
    im.alpha_composite(cap_layer)

    im.save(out_path, "PNG")
    return True


def _render_subtitle_png(text: str, out_path: Path, style: str = "editorial") -> bool:
    clean = (text or "").strip()
    if not clean:
        return False
    lines = _wrap_cjk(clean, 13)[:2]
    font_size = 36 if max(len(x) for x in lines) <= 12 else 32
    f_style = "serif" if style in ("cinema", "minimal") else "sans"
    font = _load_cjk_font(font_size, style=f_style)
    im = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    tmp_draw = ImageDraw.Draw(im)

    line_boxes = [tmp_draw.textbbox((0, 0), ln, font=font) for ln in lines]
    line_ws = [b[2] - b[0] for b in line_boxes]
    line_hs = [b[3] - b[1] for b in line_boxes]
    gap = 10
    total_h = sum(line_hs) + gap * (len(lines) - 1)
    y0 = 1070 - total_h // 2
    x_shift = -14

    cy = y0
    for ln, lw, lh, bb in zip(lines, line_ws, line_hs, line_boxes):
        tx = (FRAME_W - lw) // 2 + x_shift - bb[0]
        ty = cy - bb[1]
        _draw_soft_shadow_text(im, (tx, ty), ln, font, (255, 255, 255, 255), blur_radius=6, shadow_alpha=200, stroke_w=2)
        cy += lh + gap

    im.save(out_path, "PNG")
    return True


def _insert_breathing_commas(spoken: str) -> str:
    def _split_long(m):
        span = m.group(0)
        if len(span) <= 9:
            return span
        mid = len(span) // 2
        return span[:mid] + "，" + span[mid:]
    return re.sub(r"[\u4e00-\u9fff]{10,}", _split_long, spoken or "")


def _visual_only(segment: str) -> str:
    kept = []
    for raw in (segment or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if re.match(r"^(?:【?\s*(?:第\s*\d+\s*段|片段\s*\d+)|(?:口播|台词|旁白)\s*[:：])", s):
            continue
        if re.match(r"^[（(][^（）()]{0,30}(?:气口|停顿|收尾|互动)[）)]$", s):
            continue
        kept.append(s)
    return "\n".join(kept).strip()


def _gemini_qc_conn(store, secrets) -> dict | None:
    if store is None or secrets is None:
        return None
    try:
        from .. import providers as _pv
        for pid in ("gemini", *[p["id"] for p in _pv.stored(store) if p.get("enabled") is not False and p.get("id") != "gemini"]):
            c = _pv.conn(store, secrets, pid)
            if c.get("key") and c.get("base_url") and _pv.is_gemini(c):
                return c
    except Exception:
        return None
    return None


def _extract_mp3_bytes(raw_mp4: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="social_qc_") as td:
        tmp = Path(td)
        src = tmp / "in.mp4"
        dst = tmp / "out.mp3"
        src.write_bytes(raw_mp4)
        res = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(dst)],
            capture_output=True, timeout=20,
        )
        if res.returncode == 0 and dst.is_file():
            return dst.read_bytes()
    return b""


def _rms_envelope(path: Path, step_ms: int = 20) -> list[float]:
    """Return mono 8kHz PCM RMS energy values per `step_ms` window."""
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
        capture_output=True, timeout=20,
    )
    raw = res.stdout or b""
    win = max(80, int(8 * step_ms))  # 8 samples/ms at 8kHz
    if len(raw) < win * 4:
        return []
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    rms = []
    for i in range(0, len(samples) - win + 1, win):
        chunk = samples[i : i + win]
        rms.append(math.sqrt(sum(x * x for x in chunk) / win))
    return rms


def _snap_to_valley(rms: list[float], target_s: float, step_s: float = 0.02,
                    back_s: float = 0.20, fwd_s: float = 0.35) -> float:
    """Snap a cut timestamp to the quietest pause valley within [target-back_s, target+fwd_s].
    Asymmetric window keeps start cuts from clipping the prior syllable and end cuts from clipping the next word."""
    if not rms:
        return max(0.0, target_s)
    lo = max(0, int((target_s - back_s) / step_s))
    hi = min(len(rms) - 1, int((target_s + fwd_s) / step_s))
    if hi <= lo:
        return max(0.0, target_s)
    best_i = min(range(lo, hi + 1), key=lambda i: rms[i])
    return round(best_i * step_s, 3)


def splice_remove_ranges(raw_mp4: bytes, remove_ranges: list[dict | tuple[float, float]]) -> tuple[bytes, list[tuple[float, float]]]:
    """Surgically cut out repeated-speech or rogue-voice time ranges from an MP4 clip,
    snapping cuts to 20ms audio-energy valleys with 20ms micro-fades for click-free jump cuts.
    Returns (spliced_mp4_bytes, applied_cuts)."""
    if not remove_ranges:
        return raw_mp4, []
    with tempfile.TemporaryDirectory(prefix="social_splice_") as td:
        tmp = Path(td)
        src = tmp / "in.mp4"
        src.write_bytes(raw_mp4)
        dur = _clip_duration(src, 10.0)
        has_aud = _has_audio(src)
        rms = _rms_envelope(src, step_ms=20) if has_aud else []

        norm: list[tuple[float, float]] = []
        for item in remove_ranges:
            if isinstance(item, dict):
                s0, s1 = item.get("start_s"), item.get("end_s")
            else:
                s0, s1 = item[0], item[1]
            if not isinstance(s0, (int, float)) or not isinstance(s1, (int, float)):
                continue
            a = max(0.0, min(dur, float(s0)))
            b = max(0.0, min(dur, float(s1)))
            if b - a < 0.25:
                continue
            if rms:
                a = _snap_to_valley(rms, a, 0.02, back_s=0.14, fwd_s=0.36) if a > 0.15 else 0.0
                b = _snap_to_valley(rms, b, 0.02, back_s=0.36, fwd_s=0.14) if b < dur - 0.15 else dur
            if b - a >= 0.25:
                norm.append((a, b))
        if not norm:
            return raw_mp4, []

        # Sort & merge overlapping cut ranges
        norm.sort()
        merged_cuts: list[tuple[float, float]] = [norm[0]]
        for a, b in norm[1:]:
            pa, pb = merged_cuts[-1]
            if a <= pb + 0.18:
                merged_cuts[-1] = (pa, max(pb, b))
            else:
                merged_cuts.append((a, b))

        # Compute complementary keep ranges
        keep: list[tuple[float, float]] = []
        cur = 0.0
        for a, b in merged_cuts:
            if a - cur >= 0.30:
                keep.append((cur, a))
            cur = max(cur, b)
        if dur - cur >= 0.30:
            keep.append((cur, dur))

        kept_total = sum(b - a for a, b in keep)
        if not keep or kept_total < 2.2 or kept_total >= dur - 0.20:
            return raw_mp4, []

        filters = []
        concat_in = []
        for i, (k0, k1) in enumerate(keep):
            seg_len = max(0.1, k1 - k0)
            fade_d = min(0.022, seg_len * 0.15)
            filters.append(f"[0:v]trim=start={k0:.3f}:end={k1:.3f},setpts=PTS-STARTPTS[vk{i}]")
            if has_aud:
                fade_out_st = max(0.0, seg_len - fade_d)
                filters.append(
                    f"[0:a]atrim=start={k0:.3f}:end={k1:.3f},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={fade_out_st:.3f}:d={fade_d:.3f}[ak{i}]"
                )
            else:
                filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={seg_len:.3f}[ak{i}]"
                )
            concat_in.append(f"[vk{i}][ak{i}]")

        n_k = len(keep)
        if n_k > 1:
            filters.append(f"{''.join(concat_in)}concat=n={n_k}:v=1:a=1[outv][outa]")
            vmap, amap = "[outv]", "[outa]"
        else:
            vmap, amap = "[vk0]", "[ak0]"

        out_path = tmp / "spliced.mp4"
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", str(src),
            "-filter_complex", ";".join(filters),
            "-map", vmap, "-map", amap,
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not out_path.is_file():
            log.warning("splice_remove_ranges ffmpeg failed: %s", (res.stderr or "")[-200:])
            return raw_mp4, []
        return out_path.read_bytes(), merged_cuts


async def inspect_clip_audio(raw_mp4: bytes, expected_spoken: str, voice_profile: str,
                             store=None, secrets=None) -> dict:
    """Use Gemini audio understanding (gemini-3.5-flash-lite) to catch wrong gender / second voice-over,
    repeated phrases with exact [start_s, end_s] removal ranges, or obvious Mandarin mispronunciations."""
    conn = _gemini_qc_conn(store, secrets)
    if not conn or not expected_spoken.strip():
        return {"checked": False, "ok": True, "score": 0, "remove_ranges": []}
    mp3 = await asyncio.to_thread(_extract_mp3_bytes, raw_mp4)
    if len(mp3) < 500:
        return {"checked": False, "ok": True, "score": 0, "remove_ranges": []}
    prompt = (
        "你是一位极其严格的中文短视频语音质检员。请仔细听这段 10–15 秒音频，独立判断每一句的真实说话人声线性别（男声/女声，切勿受预期影响）和精确起止时间（精确到 0.1 秒）。\n"
        f"参考台词：「{expected_spoken}」\n"
        "请只输出严格 JSON 对象，不要任何解释文字：\n"
        '{"transcript":"实际听到的完整中文原话",'
        '"segments":[{"start_s":0.0,"end_s":2.0,"text":"...","gender":"male|female"}],'
        '"speaker_gender":"male|female|mixed|unknown","multi_speaker":false,'
        '"repeated_phrase":false,"clipped_word":false,"mispronounced":[],'
        '"remove_ranges":[{"start_s":4.8,"end_s":6.0,"kind":"repeat|wrong_gender","text":"多余重复的那一遍"}],'
        '"speech_end_s":8.0,"defect_start_s":null,"reason":""}\n'
        "判定标准：\n"
        "1. 仔细听音高与声线：如果前半段是男声、后半段突然出现女声或换了一个人说话，必须将对应 segment 标为 female，且 speaker_gender 填 mixed、multi_speaker 填 true，并把该异性/第二人声段写入 remove_ranges（kind=\"wrong_gender\"）；\n"
        "2. 如果任何词句被重复念了两遍（例如「真的很方便，真的很方便」或尾词回声重复），repeated_phrase 填 true，对比两遍的清晰度，保留更清晰完整的那一遍，把**多余或结巴的那一遍**精确 [start_s, end_s] 写入 remove_ranges（kind=\"repeat\"）；\n"
        "3. 如果有字词被剪断/吞掉半截（例如「方便」只剩「方」或漏掉整句台词），clipped_word 填 true；\n"
        "4. 如果有明显读错字音（如「收藏」读成「收仓」、「预约」读成「越狱」、「视野」读成「事业」），写入 mispronounced 数组。"
    )
    base = re.sub(r"/openai/?$", "", (conn["base_url"] or "https://generativelanguage.googleapis.com/v1beta").rstrip("/"))
    body = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "audio/mp3", "data": base64.b64encode(mp3).decode()}},
            ],
        }],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    kw: dict = {"timeout": httpx.Timeout(30, connect=10)}
    if conn.get("proxy"):
        kw["proxy"] = conn["proxy"]
    obj = None
    try:
        async with httpx.AsyncClient(**kw) as c:
            for model_name in ("gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-3.1-flash-lite"):
                r = await c.post(
                    f"{base}/models/{model_name}:generateContent",
                    params={"key": conn["key"]},
                    json=body,
                )
                if not r.is_success:
                    continue
                parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
                txt = "".join(str(p.get("text") or "") for p in parts if not p.get("thought"))
                if "{" in txt and "}" in txt:
                    obj = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
                    break
    except Exception as e:
        log.warning("douyin audio QC skipped: %s", type(e).__name__)
        return {"checked": False, "ok": True, "score": 0, "remove_ranges": []}
    if not isinstance(obj, dict):
        return {"checked": False, "ok": True, "score": 0, "remove_ranges": []}

    sg = str(obj.get("speaker_gender") or "unknown").lower()
    segs = obj.get("segments") or []
    seg_genders = {str(s.get("gender") or "").lower() for s in segs if isinstance(s, dict) and s.get("gender")}
    multi = bool(obj.get("multi_speaker")) or len(seg_genders & {"male", "female"}) > 1
    rep = bool(obj.get("repeated_phrase"))
    clipped = bool(obj.get("clipped_word"))
    mis = [str(x) for x in (obj.get("mispronounced") or []) if str(x).strip()]
    want = "female" if voice_profile == "female" else "male"
    wrong_gender = multi or (want == "male" and (sg in ("female", "mixed") or "female" in seg_genders)) or (
        want == "female" and (sg in ("male", "mixed") or "male" in seg_genders)
    )
    remove_ranges = []
    for rr in (obj.get("remove_ranges") or []):
        if isinstance(rr, dict) and isinstance(rr.get("start_s"), (int, float)) and isinstance(rr.get("end_s"), (int, float)):
            if float(rr["end_s"]) - float(rr["start_s"]) >= 0.25:
                remove_ranges.append({
                    "start_s": float(rr["start_s"]),
                    "end_s": float(rr["end_s"]),
                    "kind": str(rr.get("kind") or "repeat"),
                    "text": str(rr.get("text") or ""),
                })
    score = (10 if wrong_gender else 0) + (6 if clipped else 0) + (5 if rep else 0) + (3 * len(mis))
    return {
        "checked": True,
        "ok": score == 0,
        "score": score,
        "wrong_gender": wrong_gender,
        "repeated": rep,
        "clipped_word": clipped,
        "mispronounced": mis,
        "remove_ranges": remove_ranges,
        "transcript": str(obj.get("transcript") or ""),
        "speech_end_s": obj.get("speech_end_s"),
        "defect_start_s": obj.get("defect_start_s"),
        "reason": str(obj.get("reason") or ""),
    }


def stitch_raw_mp4s(clips: list[bytes], *, cut_ends: list[float | None] | None = None) -> tuple[bytes, dict]:
    """Trim dead inter-clip silences (and optional Audio-QC trailing defect cuts), add a clean smiling outro hold
    on the final clip so subtitles finish before the CTA card appears, and stitch to 720x1280@30fps + 48kHz stereo."""
    if not clips:
        raise ValueError("缺少视频片段")
    cut_ends = list(cut_ends or [])
    with tempfile.TemporaryDirectory(prefix="social_raw_") as td:
        tmp = Path(td)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        filters = []
        concat_inputs = []
        segments_meta = []
        offset = 0.0
        n = len(clips)

        for idx, raw in enumerate(clips):
            p = tmp / f"clip_{idx}.mp4"
            p.write_bytes(raw)
            dur = _clip_duration(p, 10.0)
            has_aud = _has_audio(p)
            sp_start, sp_end = detect_speech_bounds(p, dur)

            # Honor Audio-QC defect cut if a rogue voice-over/echo appeared at the tail
            qc_cut = cut_ends[idx] if idx < len(cut_ends) else None
            if isinstance(qc_cut, (int, float)) and 3.5 <= qc_cut < dur:
                sp_end = min(sp_end, float(qc_cut))
                dur_cap = float(qc_cut)
            else:
                dur_cap = dur

            is_first = idx == 0
            is_last = idx == n - 1
            trim_start = max(0.0, sp_start - (0.20 if is_first else 0.10)) if sp_start > 0.25 else 0.0
            tail_keep = 0.65 if is_last else 0.14
            trim_end = min(dur_cap, sp_end + tail_keep) if (dur_cap - sp_end) > (tail_keep + 0.10) else dur_cap
            if trim_end - trim_start < 2.0:
                trim_start, trim_end = 0.0, dur_cap
            trimmed_dur = trim_end - trim_start
            rel_s = max(0.0, sp_start - trim_start)
            rel_e = min(trimmed_dur, max(rel_s + 0.8, sp_end - trim_start + 0.10))

            # Ensure final clip has ~2.1s of calm smiling outro after speech finishes so CTA never covers subtitles
            outro_pad = 0.0
            if is_last:
                avail_tail = trimmed_dur - rel_e
                if avail_tail < 2.1:
                    outro_pad = round(2.1 - avail_tail, 3)

            cmd += ["-i", str(p)]
            v_chain = (
                f"[{idx}:v]trim=start={trim_start:.3f}:end={trim_end:.3f},setpts=PTS-STARTPTS,"
                f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=decrease,"
                f"pad={FRAME_W}:{FRAME_H}:(ow-iw)/2:(oh-ih)/2:black,fps=30,format=yuv420p,setsar=1"
            )
            if outro_pad > 0.05:
                v_chain += f",tpad=stop_mode=clone:stop_duration={outro_pad:.3f}"
            filters.append(f"{v_chain}[v{idx}]")

            if has_aud:
                a_chain = (
                    f"[{idx}:a]atrim=start={trim_start:.3f}:end={trim_end:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
                )
                if outro_pad > 0.05:
                    a_chain += f",apad=pad_dur={outro_pad:.3f}"
                filters.append(f"{a_chain}[a{idx}]")
            else:
                filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={trimmed_dur + outro_pad:.3f}[a{idx}]"
                )
            concat_inputs.append(f"[v{idx}][a{idx}]")

            total_seg_dur = trimmed_dur + outro_pad
            segments_meta.append({
                "offset": round(offset, 3),
                "dur": round(total_seg_dur, 3),
                "sp_start": round(rel_s, 3),
                "sp_end": round(rel_e, 3),
            })
            offset += total_seg_dur

        if n > 1:
            filters.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[outv][outa]")
            vmap = "[outv]"
        else:
            filters.append("[a0]anull[outa]")
            vmap = "[v0]"

        out_path = tmp / "raw.mp4"
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", vmap, "-map", "[outa]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not out_path.is_file():
            raise RuntimeError("视频裁剪拼接失败：" + (res.stderr or "ffmpeg error")[-240:])
        return out_path.read_bytes(), {"total_dur": round(offset, 3), "segments": segments_meta}


def apply_video_overlay(raw_mp4: bytes, meta: dict | None = None, *, title: str = "",
                        spoken_lines: list[str] | None = None, style: str = "editorial",
                        account_name: str = "", cta_question: str | None = None,
                        cta_label: str = "评论区聊聊") -> bytes:
    """Apply chosen cover title style (0..2.6s fade-out), full uninterrupted subtitles, and ending CTA card
    after the speaker finishes talking."""
    spoken_lines = list(spoken_lines or [])
    with tempfile.TemporaryDirectory(prefix="social_overlay_") as td:
        tmp = Path(td)
        src = tmp / "raw.mp4"
        src.write_bytes(raw_mp4)
        total_dur = float((meta or {}).get("total_dur") or 0) or _clip_duration(src, 10.0)
        segs = (meta or {}).get("segments") or [{"offset": 0.0, "dur": total_dur, "sp_start": 0.15, "sp_end": max(1.0, total_dur - 1.5)}]

        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
        filters = []
        cur_v = "0:v"
        next_in = 1

        # 1. Opening editorial cover title: visible at t=0 for cover frame, fades out cleanly by 2.6s
        title_dur = min(2.6, max(1.8, total_dur * 0.30))
        title_fade_st = max(0.5, title_dur - 0.55)
        title_png = tmp / "title.png"
        if title and _render_cover_title_png(title, title_png, account_name=account_name, style=style):
            cmd += ["-loop", "1", "-t", f"{title_dur:.3f}", "-i", str(title_png)]
            filters.append(
                f"[{next_in}:v]format=rgba,fade=t=out:st={title_fade_st:.3f}:d=0.550:alpha=1[ovt];"
                f"[{cur_v}][ovt]overlay=0:0:eof_action=pass[vt]"
            )
            cur_v = "vt"
            next_in += 1

        # 2. Synchronized bottom subtitles across the full spoken timeline (never clipped by CTA!)
        last_seg = segs[-1]
        last_speech_end = float(last_seg["offset"]) + float(last_seg.get("sp_end", max(1.0, float(last_seg["dur"]) - 1.8)))
        cta_start = min(max(title_dur + 0.5, last_speech_end + 0.08), max(title_dur + 0.5, total_dur - 1.6))
        cta_dur = max(0.0, total_dur - cta_start) if total_dur >= 4.5 else 0.0
        subtitle_events: list[tuple[float, float, Path]] = []

        for idx, sm in enumerate(segs):
            seg_spoken = spoken_lines[idx] if idx < len(spoken_lines) else ""
            chunks = split_caption_chunks(seg_spoken, 12)
            if not chunks:
                continue
            off = float(sm["offset"])
            tdur = float(sm["dur"])
            rel_s = float(sm.get("sp_start", 0.1))
            rel_e = float(sm.get("sp_end", max(rel_s + 0.8, tdur - 0.15)))
            span = max(0.6, rel_e - rel_s)
            total_w = sum(max(1, len(c)) for c in chunks)
            cursor = off + rel_s
            for ci, ch in enumerate(chunks):
                piece_dur = span * (max(1, len(ch)) / total_w)
                end_t = min(off + tdur, cursor + piece_dur)
                if cursor < cta_start:
                    eff_t1 = min(max(cursor + 0.25, end_t), cta_start)
                    if eff_t1 - cursor >= 0.2:
                        sub_png = tmp / f"sub_{idx}_{ci}.png"
                        if _render_subtitle_png(ch, sub_png, style=style):
                            subtitle_events.append((cursor, eff_t1, sub_png))
                cursor = end_t

        for si, (t0, t1, sub_png) in enumerate(subtitle_events):
            cmd += ["-i", str(sub_png)]
            nxt_v = f"vs{si}"
            filters.append(
                f"[{cur_v}][{next_in}:v]overlay=0:0:enable='between(t,{t0:.3f},{t1:.3f})'[{nxt_v}]"
            )
            cur_v = nxt_v
            next_in += 1

        # 3. Ending interactive CTA card (fades in smoothly AFTER the speaker finishes their last word)
        final_q = cta_question if (cta_question is not None and cta_question.strip()) else _extract_cta_question(spoken_lines, title=title)
        cta_png = tmp / "cta.png"
        if cta_dur >= 0.8 and (final_q or cta_label) and _render_ending_cta_png(final_q, cta_png, cta_label=cta_label, style=style):
            cmd += ["-loop", "1", "-t", f"{cta_dur + 0.2:.3f}", "-i", str(cta_png)]
            filters.append(
                f"[{next_in}:v]format=rgba,fade=t=in:st=0:d=0.400:alpha=1,setpts=PTS+{cta_start:.3f}/TB[ovc];"
                f"[{cur_v}][ovc]overlay=0:0:enable='gte(t,{cta_start:.3f})':eof_action=pass[vcta]"
            )
            cur_v = "vcta"
            next_in += 1

        if not filters:
            return raw_mp4

        out_path = tmp / "styled.mp4"
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", f"[{cur_v}]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0 or not out_path.is_file():
            raise RuntimeError("视频字幕/标题压制失败：" + (res.stderr or "ffmpeg error")[-240:])
        return out_path.read_bytes()


def concat_mp4s(clips: list[bytes], *, title: str = "", spoken_lines: list[str] | None = None,
                account_name: str = "", style: str = "editorial", cta_question: str | None = None,
                cta_label: str = "评论区聊聊") -> bytes:
    """Backwards-compatible one-shot helper: trim+stitch raw clips then apply styled overlays."""
    raw_bytes, meta = stitch_raw_mp4s(clips)
    return apply_video_overlay(
        raw_bytes, meta, title=title, spoken_lines=spoken_lines, style=style,
        account_name=account_name, cta_question=cta_question, cta_label=cta_label,
    )


def _wrap_px(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for ch in (text or "").strip():
        if ch == "\n":
            if cur:
                lines.append(cur)
                cur = ""
            continue
        test = cur + ch
        if cur and draw.textlength(test, font=font) > max_w:
            lines.append(cur)
            cur = ch
        else:
            cur = test
    if cur:
        lines.append(cur)
    return lines or [""]


XHS_THEME_PALETTES: dict[str, dict] = {
    "apple_memo": {
        "bg": (251, 250, 246),
        "card_bg": (255, 255, 255),
        "border": (232, 228, 218),
        "rule": (238, 232, 216),
        "accent": (214, 152, 24),
        "accent_soft": (255, 242, 178),
        "pill_bg": (255, 243, 192),
        "pill_fg": (152, 102, 12),
        "head": (28, 28, 30),
        "body": (54, 54, 58),
        "muted": (142, 142, 147),
        "dark": False,
        "tag": "< 备忘录",
    },
    "magazine_ink": {
        "bg": (244, 241, 234),
        "card_bg": (250, 248, 243),
        "border": (32, 46, 40),
        "rule": (196, 190, 178),
        "accent": (184, 74, 47),
        "accent_soft": (236, 224, 216),
        "pill_bg": (26, 42, 36),
        "pill_fg": (244, 241, 234),
        "head": (22, 34, 30),
        "body": (48, 52, 50),
        "muted": (118, 122, 118),
        "dark": False,
        "tag": "DUAL-CITY JOURNAL",
    },
    "obsidian_gold": {
        "bg": (17, 19, 24),
        "card_bg": (26, 30, 38),
        "border": (196, 160, 102),
        "rule": (58, 54, 46),
        "accent": (218, 178, 112),
        "accent_soft": (52, 44, 30),
        "pill_bg": (56, 46, 28),
        "pill_fg": (234, 198, 134),
        "head": (246, 240, 228),
        "body": (212, 206, 194),
        "muted": (148, 142, 130),
        "dark": True,
        "tag": "PRIVATE NOTES",
    },
    "cobalt_bauhaus": {
        "bg": (246, 248, 252),
        "card_bg": (255, 255, 255),
        "border": (208, 220, 242),
        "rule": (214, 224, 244),
        "accent": (22, 62, 148),
        "accent_soft": (228, 237, 255),
        "pill_bg": (22, 62, 148),
        "pill_fg": (255, 255, 255),
        "head": (18, 30, 58),
        "body": (44, 54, 74),
        "muted": (110, 124, 150),
        "dark": False,
        "tag": "FIELD BRIEF",
    },
    "film_diary": {
        "bg": (246, 244, 238),
        "card_bg": (253, 252, 249),
        "border": (218, 214, 204),
        "rule": (222, 218, 208),
        "accent": (176, 104, 62),
        "accent_soft": (242, 232, 222),
        "pill_bg": (40, 38, 36),
        "pill_fg": (246, 242, 232),
        "head": (34, 32, 30),
        "body": (64, 60, 56),
        "muted": (132, 126, 118),
        "dark": False,
        "tag": "PORTRA 400 · 35MM",
    },
    "warm_editorial": {
        "bg": (247, 243, 236),
        "card_bg": (255, 253, 249),
        "border": (222, 212, 196),
        "rule": (228, 219, 205),
        "accent": (184, 107, 25),
        "accent_soft": (244, 232, 212),
        "pill_bg": (244, 232, 212),
        "pill_fg": (166, 94, 18),
        "head": (32, 30, 27),
        "body": (45, 42, 38),
        "muted": (128, 118, 104),
        "dark": False,
        "tag": "EDITORIAL NOTE",
    },
}


def _fit_photo(bg_bytes: bytes, w: int, h: int) -> Image.Image | None:
    if not bg_bytes:
        return None
    try:
        src = Image.open(io.BytesIO(bg_bytes)).convert("RGB")
        sw, sh = src.size
        scale = max(w / max(1, sw), h / max(1, sh))
        nw, nh = max(w, int(sw * scale)), max(h, int(sh * scale))
        src = src.resize((nw, nh), Image.LANCZOS)
        left, top = (nw - w) // 2, (nh - h) // 2
        return src.crop((left, top, left + w, top + h)).convert("RGBA")
    except Exception:
        return None


def render_xhs_pure_photo(bg_bytes: bytes, caption: str = "", subtitle: str = "",
                          account_name: str = "", *, style: str = "film_diary",
                          slide_no: int = 1, total_slides: int = 1) -> bytes:
    """Render an authentic pure-photography 1080x1440 (3:4) Xiaohongshu slide with ZERO template boxes.
    - `film_diary`: clean 35mm gallery matte white border with tiny whisper-quiet film caption underneath;
    - All other styles: 100% full-bleed raw candid photography (zero text, zero boxes, zero watermarks!)."""
    W, H = 1080, 1440
    st = style if style in XHS_THEME_PALETTES else "film_diary"
    th = XHS_THEME_PALETTES[st]

    if st == "film_diary":
        canvas = Image.new("RGB", (W, H), (248, 246, 241))
        draw = ImageDraw.Draw(canvas)
        pad_x, pad_top, foot_h = 52, 56, 170
        pw, ph = W - pad_x * 2, H - pad_top - foot_h
        photo = _fit_photo(bg_bytes, pw, ph)
        if photo is None:
            photo = Image.new("RGBA", (pw, ph), (46, 52, 58, 255))
        canvas.paste(photo.convert("RGB"), (pad_x, pad_top))
        f_cap = _load_cjk_font(30, style="serif")
        f_meta = _load_cjk_font(22, style="sans")
        ty = pad_top + ph + 32
        if caption.strip():
            draw.text((pad_x, ty), _wrap_px(draw, caption.strip(), f_cap, pw)[0], font=f_cap, fill=(36, 34, 32))
            ty += 44
        left_meta = (subtitle.strip() or account_name or "双城手记").strip()
        right_meta = f"{slide_no:02d} / {total_slides:02d}" if total_slides > 1 else "35MM"
        draw.text((pad_x, ty + 4), left_meta, font=f_meta, fill=(138, 132, 124))
        draw.text((W - pad_x - draw.textlength(right_meta, font=f_meta), ty + 4), right_meta, font=f_meta, fill=(176, 104, 62))
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=93, optimize=True)
        return out.getvalue()

    # Pure unobstructed full-bleed candid photography (most authentic Xiaohongshu look!)
    photo = _fit_photo(bg_bytes, W, H)
    if photo is None:
        photo = Image.new("RGBA", (W, H), th["bg"] + (255,))
    out = io.BytesIO()
    photo.convert("RGB").save(out, format="JPEG", quality=93, optimize=True)
    return out.getvalue()


def render_xhs_cover_image(bg_bytes: bytes, cover_title: str, subtitle: str = "",
                           account_name: str = "", total_slides: int = 4, *,
                           style: str = "warm_editorial", minimal: bool = False,
                           slide_no: int = 1) -> bytes:
    """Render a crisp 1080x1440 (3:4) Xiaohongshu cover with genuinely distinct layouts per style
    (no repetitive outer frame/header template). When `minimal=True`, delegates to pure photography."""
    if minimal:
        return render_xhs_pure_photo(
            bg_bytes,
            caption=cover_title if style == "film_diary" else "",
            subtitle=subtitle,
            account_name=account_name,
            style=style,
            slide_no=slide_no,
            total_slides=total_slides,
        )
    W, H = 1080, 1440
    st = style if style in XHS_THEME_PALETTES else "warm_editorial"
    th = XHS_THEME_PALETTES[st]

    # 1. Film diary: polaroid/35mm gallery frame with subtle serif title
    if st == "film_diary":
        return render_xhs_pure_photo(
            bg_bytes, caption=cover_title, subtitle=subtitle, account_name=account_name,
            style="film_diary", slide_no=slide_no, total_slides=total_slides,
        )

    # 2. Apple memo cover: unboxed iOS Notes screenshot style (even when chosen on carousel_guide!)
    if st == "apple_memo":
        return render_xhs_text_cover(cover_title, subtitle, [], account_name, total_slides, style="apple_memo")

    # 3. Cobalt Bauhaus: bold graphic viral split — top bold cobalt headline block + bottom clean full-bleed photo
    if st == "cobalt_bauhaus":
        canvas = Image.new("RGB", (W, H), (22, 62, 148))
        draw = ImageDraw.Draw(canvas)
        f_title = _load_cjk_font(78, style="sans")
        f_sub = _load_cjk_font(32, style="sans")
        tlines = _wrap_px(draw, cover_title.strip() or "实测整理", f_title, W - 128)[:2]
        y = 92
        for ln in tlines:
            draw.text((64, y), ln, font=f_title, fill=(255, 255, 255))
            y += 96
        if subtitle.strip():
            sl = _wrap_px(draw, subtitle.strip(), f_sub, W - 128)[:1]
            draw.text((64, y + 10), sl[0], font=f_sub, fill=(255, 224, 130))
            y += 62
        photo_top = max(360, y + 36)
        photo_h = H - photo_top
        photo = _fit_photo(bg_bytes, W, photo_h)
        if photo is not None:
            canvas.paste(photo.convert("RGB"), (0, photo_top))
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=92, optimize=True)
        return out.getvalue()

    # 4. Full-bleed viral photography cover (obsidian_gold, magazine_ink, warm_editorial):
    # clean breathing photograph, big punchy Xiaohongshu headline — ZERO boxed borders, ZERO `ISSUE 01/06` bars!
    base = _fit_photo(bg_bytes, W, H)
    if base is None:
        base = Image.new("RGBA", (W, H), (*th["bg"], 255))

    scrim = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    if st == "obsidian_gold":
        # Dramatic dark cinematic gradient on lower half with sculptural centered gold-accent typography
        for y in range(int(H * 0.38), H):
            t = max(0.0, (y - H * 0.38) / (H * 0.62))
            sd.line([(0, y), (W, y)], fill=(10, 12, 16, int(225 * (t ** 1.2))))
    else:
        for y in range(int(H * 0.48), H):
            t = max(0.0, (y - H * 0.48) / (H * 0.52))
            sd.line([(0, y), (W, y)], fill=(12, 14, 18, int(195 * (t ** 1.3))))
    base = Image.alpha_composite(base, scrim)
    draw = ImageDraw.Draw(base)

    f_title = _load_cjk_font(84, style="serif" if st != "magazine_ink" else "sans")
    f_sub = _load_cjk_font(34, style="sans")
    tlines = _wrap_px(draw, cover_title.strip() or "双城生活笔记", f_title, W - 140)[:3]
    slines = _wrap_px(draw, subtitle.strip(), f_sub, W - 140)[:2] if subtitle.strip() else []
    block_h = len(tlines) * 108 + (24 + len(slines) * 48 if slines else 0)
    y = H - 140 - block_h

    if st == "obsidian_gold":
        # Centered sculptural editorial title
        draw.line([(W // 2 - 48, y - 30), (W // 2 + 48, y - 30)], fill=(218, 178, 112, 240), width=4)
        for ln in tlines:
            lw = draw.textlength(ln, font=f_title)
            draw.text(((W - lw) / 2, y + 3), ln, font=f_title, fill=(0, 0, 0, 140))
            draw.text(((W - lw) / 2, y), ln, font=f_title, fill=(250, 244, 232, 255))
            y += 108
        if slines:
            y += 14
            for ln in slines:
                lw = draw.textlength(ln, font=f_sub)
                draw.text(((W - lw) / 2, y), ln, font=f_sub, fill=(224, 198, 146, 240))
                y += 48
    else:
        # Clean left-aligned viral big-word cover with subtle highlighter pill on subtitle (zero outer frame!)
        for i, ln in enumerate(tlines):
            if st == "magazine_ink" and i == 0:
                lw = draw.textlength(ln, font=f_title)
                draw.rectangle([68, y + 66, min(W - 68, 76 + lw), y + 86], fill=(184, 74, 47, 210))
            draw.text((72, y + 4), ln, font=f_title, fill=(0, 0, 0, 150))
            draw.text((70, y), ln, font=f_title, fill=(255, 253, 248, 255))
            y += 108
        if slines:
            y += 14
            for ln in slines:
                draw.text((70, y), ln, font=f_sub, fill=(242, 234, 220, 242))
                y += 48

    out = io.BytesIO()
    base.convert("RGB").save(out, format="JPEG", quality=93, optimize=True)
    return out.getvalue()


def render_xhs_text_cover(cover_title: str, subtitle: str = "", bullets: list[str] | None = None,
                          account_name: str = "", total_slides: int = 4, *,
                          style: str = "apple_memo") -> bytes:
    """Render an authentic, unboxed pure-typography 1080x1440 (3:4) Xiaohongshu cover:
    - `apple_memo`: real iPhone Notes screenshot aesthetic (unboxed white page + yellow highlighter marker);
    - `cobalt_bauhaus`: viral full-bleed Klein-blue oversized big-word poster;
    - `obsidian_gold`: ultra-clean dark luxury statement poster;
    - `magazine_ink` / `warm_editorial`: unboxed literary editorial typography."""
    W, H = 1080, 1440
    st = style if style in XHS_THEME_PALETTES else "apple_memo"
    th = XHS_THEME_PALETTES[st]

    if st == "cobalt_bauhaus":
        # Viral full-bleed Klein-blue big-word poster!
        img = Image.new("RGB", (W, H), (20, 56, 140))
        draw = ImageDraw.Draw(img)
        f_title = _load_cjk_font(104 if len(cover_title.strip()) <= 14 else 88, style="sans")
        f_sub = _load_cjk_font(40, style="sans")
        f_meta = _load_cjk_font(26, style="sans")
        tlines = _wrap_px(draw, cover_title.strip() or "说几句大实话", f_title, W - 150)[:4]
        step = 132 if len(cover_title.strip()) <= 14 else 112
        y = 260
        for i, ln in enumerate(tlines):
            if i == len(tlines) - 1:
                lw = draw.textlength(ln, font=f_title)
                draw.rectangle([72, y + step - 42, min(W - 72, 84 + lw), y + step - 14], fill=(240, 194, 58))
            draw.text((76, y), ln, font=f_title, fill=(255, 255, 255))
            y += step
        if subtitle.strip():
            y += 42
            for ln in _wrap_px(draw, subtitle.strip(), f_sub, W - 150)[:3]:
                draw.text((76, y), ln, font=f_sub, fill=(214, 228, 255))
                y += 58
        draw.text((76, H - 96), (account_name or "").strip(), font=f_meta, fill=(168, 194, 245))
        if total_slides > 1:
            hint = "往左滑 →"
            draw.text((W - 76 - draw.textlength(hint, font=f_meta), H - 96), hint, font=f_meta, fill=(255, 222, 118))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=93, optimize=True)
        return out.getvalue()

    img = Image.new("RGB", (W, H), (254, 254, 252) if st == "apple_memo" else th["bg"])
    draw = ImageDraw.Draw(img)
    f_eyebrow = _load_cjk_font(28, style="sans")
    f_title = _load_cjk_font(86 if len(cover_title.strip()) <= 16 else 74, style="sans" if st == "apple_memo" else "serif")
    f_sub = _load_cjk_font(38, style="sans")
    f_bul = _load_cjk_font(34, style="sans")
    f_foot = _load_cjk_font(26, style="sans")

    if st == "apple_memo":
        # Authentic unboxed iOS Notes screenshot chrome (no outer frames, no cards!)
        draw.text((54, 58), "< 备忘录", font=f_eyebrow, fill=(220, 162, 24))
        dots = "···"
        draw.text((W - 54 - draw.textlength(dots, font=f_eyebrow), 58), dots, font=f_eyebrow, fill=(220, 162, 24))
        stamp = time.strftime("%m月%d日  %H:%M")
        sw = draw.textlength(stamp, font=f_foot)
        draw.text(((W - sw) / 2, 128), stamp, font=f_foot, fill=(158, 158, 164))
        y = 228
    else:
        y = 260
        if st == "obsidian_gold":
            draw.line([(84, 180), (196, 180)], fill=th["accent"], width=4)
        elif st == "magazine_ink":
            draw.line([(84, 150), (W - 84, 150)], fill=th["head"], width=4)
            draw.line([(84, 160), (W - 84, 160)], fill=th["head"], width=1)
            y = 230

    tlines = _wrap_px(draw, cover_title.strip() or "说点实话", f_title, W - 168)[:4]
    line_step = 114 if len(cover_title.strip()) <= 16 else 98
    for i, ln in enumerate(tlines):
        if st == "apple_memo" and i == len(tlines) - 1:
            lw = draw.textlength(ln, font=f_title)
            draw.rounded_rectangle([78, y + 50, min(W - 78, 92 + lw), y + 92], radius=8, fill=(255, 240, 156))
        draw.text((84, y), ln, font=f_title, fill=th["head"])
        y += line_step

    y += 34
    if subtitle.strip():
        slines = _wrap_px(draw, subtitle.strip(), f_sub, W - 168)[:3]
        for ln in slines:
            draw.text((84, y), ln, font=f_sub, fill=th["muted"] if st == "apple_memo" else th["body"])
            y += 58
        y += 32

    preview = [b.strip() for b in (bullets or []) if b and b.strip()][:4]
    if preview and y < H - 240:
        draw.line([(84, y), (W - 84, y)], fill=th["rule"], width=2)
        y += 40
        for b in preview:
            if y + 54 > H - 140:
                break
            bln = _wrap_px(draw, b, f_bul, W - 210)[0]
            draw.ellipse([88, y + 14, 100, y + 26], fill=th["accent"])
            draw.text((120, y), bln, font=f_bul, fill=th["body"])
            y += 68

    if total_slides > 1:
        hint = "左滑看完整记录 →" if st == "apple_memo" else "继续阅读 →"
        draw.text((W - 84 - draw.textlength(hint, font=f_foot), H - 88), hint, font=f_foot, fill=th["accent"])

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=93, optimize=True)
    return out.getvalue()


def render_xhs_info_card(slide_no: int, total_slides: int, heading: str, bullets: list[str],
                         account_name: str = "", *, style: str = "warm_editorial") -> bytes:
    """Render an authentic, UNBOXED 1080x1440 (3:4) Xiaohongshu text slide with zero clunky `rounded_rectangle` boxes.
    Every style uses clean airy editorial typography, highlighter strokes, or minimalist hairline dividers."""
    W, H = 1080, 1440
    st = style if style in XHS_THEME_PALETTES else "warm_editorial"
    th = XHS_THEME_PALETTES[st]
    bg_col = (254, 254, 252) if st == "apple_memo" else th["bg"]
    img = Image.new("RGB", (W, H), bg_col)
    draw = ImageDraw.Draw(img)

    f_eyebrow = _load_cjk_font(26, style="sans")
    f_head = _load_cjk_font(58, style="sans" if st in ("apple_memo", "cobalt_bauhaus") else "serif")
    f_foot = _load_cjk_font(24, style="sans")

    # Minimal clean top chrome — NO outer borders, NO `PART 02` template box!
    if st == "apple_memo":
        draw.text((64, 60), "< 备忘录", font=f_eyebrow, fill=(220, 162, 24))
        pg = f"{slide_no}/{total_slides}"
        draw.text((W - 64 - draw.textlength(pg, font=f_eyebrow), 60), pg, font=f_eyebrow, fill=(168, 168, 174))
        y = 148
    elif st == "cobalt_bauhaus":
        draw.rectangle([0, 0, W, 16], fill=th["accent"])
        pg = f"{slide_no:02d} / {total_slides:02d}"
        draw.text((W - 84 - draw.textlength(pg, font=f_eyebrow), 68), pg, font=f_eyebrow, fill=th["accent"])
        y = 136
    elif st == "magazine_ink":
        draw.line([(84, 96), (W - 84, 96)], fill=th["head"], width=3)
        pg = f"{slide_no:02d} / {total_slides:02d}"
        draw.text((W - 84 - draw.textlength(pg, font=f_eyebrow), 56), pg, font=f_eyebrow, fill=th["muted"])
        y = 138
    else:
        pg = f"{slide_no:02d} / {total_slides:02d}"
        draw.text((W - 84 - draw.textlength(pg, font=f_eyebrow), 68), pg, font=f_eyebrow, fill=th["muted"])
        y = 136

    # Clean bold heading
    hlines = _wrap_px(draw, heading.strip() or f"要点整理", f_head, W - 168)[:2]
    for ln in hlines:
        draw.text((84, y), ln, font=f_head, fill=th["head"])
        y += 76
    if st == "cobalt_bauhaus":
        draw.rectangle([84, y + 10, 196, y + 18], fill=(224, 90, 71))
    else:
        draw.line([(84, y + 14), (W - 84, y + 14)], fill=th["rule"], width=2)
    y += 54

    # Flowing UNBOXED typographic sections (zero rounded rectangles!)
    items = [b.strip() for b in (bullets or []) if b and b.strip()][:4]
    if not items:
        items = ["把复杂的事拆解成清晰的长期节奏，一步一步走稳。"]
    avail_h = H - 132 - y
    avg_len = sum(len(it) for it in items) / max(1, len(items))
    body_sz = 31 if (len(items) >= 4 and avg_len > 52) else (33 if avg_len > 45 else 35)
    label_sz = body_sz + 3
    line_h = int(body_sz * 1.56)
    f_label = _load_cjk_font(label_sz, style="sans" if st in ("apple_memo", "cobalt_bauhaus") else "serif")
    f_body = _load_cjk_font(body_sz, style="sans")

    left_pad = 114 if st in ("cobalt_bauhaus", "magazine_ink") else 84
    text_w = W - left_pad - 84
    parsed: list[tuple[str, list[str]]] = []
    for text in items:
        m = re.match(r"^([^：:\n]{2,18})[：:]\s*(.+)$", text)
        if m and len(m.group(2).strip()) >= 8:
            lead, detail = m.group(1).strip(), m.group(2).strip()
            parsed.append((lead, _wrap_px(draw, detail, f_body, text_w)[:5]))
        else:
            parsed.append(("", _wrap_px(draw, text, f_body, text_w)[:5]))

    gap = 42
    def _blk_h(lead: str, dlines: list[str]) -> int:
        return (int(label_sz * 1.5) + 8 if lead else 0) + len(dlines) * line_h

    heights = [_blk_h(ld, dl) for ld, dl in parsed]
    total_need = sum(heights) + gap * max(0, len(items) - 1)
    while total_need > avail_h and avail_h > 0:
        longest = max(range(len(parsed)), key=lambda i: len(parsed[i][1]))
        if len(parsed[longest][1]) <= 2:
            gap = max(24, gap - 6)
            total_need = sum(heights) + gap * max(0, len(items) - 1)
            if gap <= 24:
                break
            continue
        ld, dl = parsed[longest]
        dl = dl[:-1]
        dl[-1] = dl[-1].rstrip("，,、；; ") + "…"
        parsed[longest] = (ld, dl)
        heights = [_blk_h(a, b) for a, b in parsed]
        total_need = sum(heights) + gap * max(0, len(items) - 1)

    for idx, ((lead, dlines), bh) in enumerate(zip(parsed, heights), start=1):
        if y + 60 > H - 120:
            break
        if st == "cobalt_bauhaus":
            draw.rectangle([84, y + 6, 92, y + bh - 6], fill=th["accent"])
        elif st == "magazine_ink":
            draw.rectangle([84, y + 6, 90, y + bh - 6], fill=th["accent"])
        ty = y
        if lead:
            if st == "apple_memo":
                lw = draw.textlength(lead, font=f_label)
                draw.rounded_rectangle([left_pad - 4, ty + int(label_sz * 0.56), min(W - 84, left_pad + lw + 8), ty + label_sz + 8], radius=6, fill=(255, 240, 156))
                draw.text((left_pad, ty), lead, font=f_label, fill=th["head"])
            elif st == "obsidian_gold":
                draw.text((left_pad, ty), f"0{idx}  {lead}", font=f_label, fill=th["accent"])
            else:
                draw.text((left_pad, ty), lead, font=f_label, fill=th["accent"] if st != "warm_editorial" else th["head"])
            ty += int(label_sz * 1.5) + 6
        for ln in dlines:
            if ty + body_sz > H - 110:
                break
            draw.text((left_pad, ty), ln, font=f_body, fill=th["body"])
            ty += line_h
        y = ty + gap
        if idx < len(parsed) and st in ("apple_memo", "obsidian_gold", "warm_editorial") and y - gap // 2 < H - 120:
            draw.line([(84, y - gap // 2), (W - 84, y - gap // 2)], fill=th["rule"], width=1)

    # Whisper-quiet footer
    right_foot = "" if slide_no >= total_slides else "→"
    if right_foot:
        draw.text((W - 84 - draw.textlength(right_foot, font=f_foot), H - 78), right_foot, font=f_foot, fill=th["muted"])

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=93, optimize=True)
    return out.getvalue()


class Library:
    def __init__(self, root, studio, store=None, secrets=None):
        self.root = Path(root) / "social"
        self.studio = studio
        self.store = store
        self.secrets = secrets
        self.sem = asyncio.Semaphore(2)

    def path(self, asset):
        if not re.fullmatch(r"[0-9a-f]{64}\.(jpg|mp4)", asset):
            raise ValueError("素材标识无效")
        return self.root / asset

    def check(self, assets, verify=False):
        for key in assets:
            path = self.path(key)
            if path.is_symlink() or not path.is_file():
                raise ValueError("找不到已选素材")
            if verify:
                with path.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != path.stem:
                        raise ValueError("素材已变化，请重新审核")

    def save(self, data, video=False):
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("请选择 120 MB 以内的素材")
        if video:
            if data[4:8] != b"ftyp" or not all(x in data for x in (b"moov", b"mdat", b"vide")):
                raise ValueError("需要有效的 MP4 文件")
        else:
            try:
                with Image.open(io.BytesIO(data)) as im:
                    if im.width * im.height > 40_000_000:
                        raise ValueError()
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.thumbnail((2400, 2400))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=90, optimize=True)
                    data = buf.getvalue()
            except Exception:
                raise ValueError("图片无法读取或超过 4000 万像素")
        key = hashlib.sha256(data).hexdigest() + (".mp4" if video else ".jpg")
        self.root.mkdir(parents=True, exist_ok=True)
        dest = self.path(key)
        if not dest.exists():
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as f:
                f.write(data)
            Path(f.name).replace(dest)
        return key

    async def _gen_xhs_photo(self, visual_desc: str, title: str, style: str, *, visual_blueprint: str = "") -> bytes:
        from agent_runtime import image_edit
        aesthetic_hint = {
            "film_diary": "真实iPhone/35mm胶片随手拍纪实感、柔和自然光、有生活气息、不摆拍",
            "obsidian_gold": "深沉克制的高级城市/建筑/室内光影、暗调电影感氛围",
            "magazine_ink": "纪实生活摄影构图、自然日光通透、真实生活场景细节",
            "cobalt_bauhaus": "现代城市建筑与明快光影、干净利落的色彩对比",
            "apple_memo": "自然清爽的现代日常随手拍摄影",
            "warm_editorial": "温暖自然光生活实景摄影、松弛有呼吸感",
        }.get(style, "真实自然光日常随手拍摄影")
        extra_art = f"参考爆款画面气质：{visual_blueprint}。" if visual_blueprint else ""
        bg_prompt = (
            f"创作一张 3:4 竖版无文字、无水印的真实实景摄影照片：{visual_desc or f'契合主题《{title}》的真实生活场景'}。"
            f"{extra_art}视觉气质：{aesthetic_hint}。画面真实自然像真人手机/相机现场实拍，严禁在画面中生成任何文字、字母、水印、Logo 或拼贴。"
        )
        try:
            out, _ = await image_edit.generate_chain(self.studio.image_cfg({}), bg_prompt, "3:4", 1, 180, [])
            return await asyncio.to_thread(image_edit.to_png, out[0])
        except Exception as e:
            log.warning("xhs photo gen failed, falling back to themed canvas: %s", e)
            return b""

    def rerender_xhs_slides(self, slides: list[dict], *, fmt: str, style: str, cover_title: str,
                            account_name: str, raw_photos: list[str] | None = None) -> list[str]:
        """Synchronously re-render XHS slides in any of the 6 visual themes using cached raw photos (0 image credits)."""
        raw_list = list(raw_photos or [])
        def _load_raw(idx: int) -> bytes:
            if idx < len(raw_list) and raw_list[idx]:
                try:
                    p = self.path(raw_list[idx])
                    if p.is_file():
                        return p.read_bytes()
                except Exception:
                    pass
            return b""

        total = len(slides)
        eff_cover = (cover_title or (slides[0].get("title") if slides else "") or "双城生活笔记").strip()
        slide_keys: list[str] = []
        if fmt == "text_card":
            cov_bytes = render_xhs_text_cover(
                eff_cover, slides[0].get("subtitle") or "", slides[0].get("bullets") or [],
                account_name, total, style=style,
            )
            slide_keys.append(self.save(cov_bytes))
            for idx, sl in enumerate(slides[1:], start=2):
                card = render_xhs_info_card(
                    idx, total, sl.get("title") or f"重点 {idx - 1}",
                    sl.get("bullets") or [], account_name, style=style,
                )
                slide_keys.append(self.save(card))
        elif fmt == "diary_note":
            s0 = slides[0] if slides else {"title": eff_cover, "subtitle": ""}
            pic = render_xhs_cover_image(
                _load_raw(0), eff_cover, s0.get("subtitle") or "",
                account_name, 1, style=style, minimal=True, slide_no=1,
            )
            slide_keys.append(self.save(pic))
        elif fmt == "photo_story":
            # Full-photo story: ALL slides are pure real-life photography (zero boxed covers or text walls!)
            for idx, sl in enumerate(slides[:4], start=1):
                bg = _load_raw(idx - 1) or _load_raw(0)
                t_txt = eff_cover if idx == 1 else (sl.get("title") or "")
                pic = render_xhs_pure_photo(
                    bg,
                    caption=t_txt if style == "film_diary" else "",
                    subtitle=sl.get("subtitle") or "",
                    account_name=account_name,
                    style=style,
                    slide_no=idx,
                    total_slides=min(len(slides), 4),
                )
                slide_keys.append(self.save(pic))
        else:
            # carousel_guide
            s0 = slides[0] if slides else {"title": eff_cover, "subtitle": ""}
            cov = render_xhs_cover_image(
                _load_raw(0), eff_cover, s0.get("subtitle") or "",
                account_name, total, style=style, minimal=False, slide_no=1,
            )
            slide_keys.append(self.save(cov))
            for idx, sl in enumerate(slides[1:], start=2):
                card = render_xhs_info_card(
                    idx, total, sl.get("title") or f"重点 {idx - 1}",
                    sl.get("bullets") or [], account_name, style=style,
                )
                slide_keys.append(self.save(card))
        return slide_keys

    async def _gen_viral_clone_slide(
        self,
        ref_cover_bytes: bytes,
        *,
        page_no: int,
        total_pages: int,
        title: str,
        subtitle: str,
        bullets: list[str],
        visual_desc: str,
        visual_blueprint: str,
        pure_photo: bool = False,
    ) -> bytes:
        """True AI-native viral style replication: pass the real viral post's cover image as `refs` to Nano Banana /
        Gemini Image so it replicates the viral post's REAL layout, palette, typography feel & atmosphere while
        100% replacing all content, Chinese text & scenes with our own original topic."""
        from agent_runtime import image_edit
        is_cover = page_no == 1
        bp_line = f"- 原爆款视觉基因：{visual_blueprint}\n" if visual_blueprint else ""
        sub_line = f"- 副标题/补充角标：「{subtitle}」\n" if subtitle else ""
        vis_line = f"- 本页视觉/场景元素：{visual_desc}\n" if visual_desc else ""
        if pure_photo:
            bp_hint = f"视觉特征：{visual_blueprint}。" if visual_blueprint else ""
            prompt = (
                "参考图是一篇高赞小红书实拍帖的真实视觉参考。请严格学习参考图的自然光影、色调氛围、真实手机/相机随手拍构图感，"
                f"创作一张 3:4 竖版 100% 全新原创实景照片：{visual_desc or title}。{bp_hint}"
                "画面必须完全原创，绝不照抄参考图里的原人物或原场景，画面中不加任何文字或水印。"
            )
        elif is_cover:
            prompt = (
                "参考图是一篇小红书真实高赞爆款的封面图。请你**高度复刻参考图的整体视觉设计风格、构图比例、配色方案、质感与排版布局气质**，"
                "但将全部画面主体与中文文案 **100% 替换为我方全新原创内容**（严禁保留参考图中的任何原文字、原作者水印、Logo 或原人物）：\n"
                f"- 全新封面主标题（请清晰、美观、准确地排入画面，不写错别字）：「{title}」\n"
                f"{sub_line}"
                f"- 全新原创背景/主体画面：{visual_desc or title}\n"
                f"{bp_line}"
                "输出一张 3:4 竖版、高级真实、一眼抓人的小红书原创爆款封面图。"
            )
        else:
            b_txt = "\n".join(f"• {b}" for b in (bullets or [])[:4])
            bul_line = f"- 本页需清晰排版的重点干货（中文准确无错字，层次清晰呼吸感强）：\n{b_txt}\n" if b_txt else ""
            cont_line = f"- 视觉延续指引：{visual_blueprint}" if visual_blueprint else ""
            prompt = (
                f"参考图是一篇小红书高赞爆款的视觉风格参考。请保持与第 1 页封面高度一致的视觉基因、配色、字体气质与清爽留白，"
                f"创作这套爆款笔记的第 {page_no}/{total_pages} 页原创内页图（3:4 竖版，绝不套死生硬的圆角方框模板，也不保留参考图的原文字或水印）：\n"
                f"- 本页核心标题：「{title}」\n"
                f"{vis_line}{bul_line}{cont_line}"
            )
        try:
            out, _ = await image_edit.generate_chain(
                self.studio.image_cfg({}), prompt, "3:4", 1, 180, [ref_cover_bytes] if ref_cover_bytes else [],
            )
            return await asyncio.to_thread(image_edit.to_png, out[0])
        except Exception as e:
            log.warning("viral clone slide %d gen failed: %s", page_no, e)
            return b""

    async def render_with_meta(self, platform, title, script, *, video_seconds=30, persona_photos=None,
                               account_name="", style="auto", voice_profile="male", topic="", recent_styles=None,
                               cover_title="", cta_question=None, cta_label="评论区聊聊",
                               xhs_format="carousel_guide", xhs_style="warm_editorial",
                               visual_blueprint="", ref_cover_key="", viral_render_mode="") -> tuple[str, dict]:
        from agent_runtime import image_edit, video_gen
        async with self.sem:
            if platform == "douyin" or (platform == "xhs" and xhs_format == "short_video"):
                cfg = self.studio.cfg().get("video")
                if not cfg:
                    raise ValueError("请配置视频工作台的生视频接口，或上传现成视频")
                refs = []
                for key in (persona_photos or [])[:video_gen.MAX_REFS]:
                    p = self.path(key)
                    if p.is_file():
                        refs.append(p.read_bytes())
                clips, clip_sec, _ = (2, 10, 34) if platform == "xhs" else video_plan(int(video_seconds or 30))
                segments = split_video_segments(script, clips)
                model = video_gen.model_for(cfg["model"], clip_sec, "portrait", len(refs))
                chosen_style = pick_video_style(style, topic=topic, title=cover_title or title, recent_styles=recent_styles)

                if voice_profile == "female":
                    voice_lock = (
                        "【唯一人声锁定】全片只有画面中这位成年女性主角本人面对镜头直接开口说话，"
                        "使用温柔清晰的成熟女声原声，全片保持完全相同的女声音色；"
                        "无任何男声、旁白、画外音或第二个人声，口型全程与语音严格同步。"
                    )
                else:
                    voice_lock = (
                        "【唯一人声锁定】全片只有画面中这位35岁左右的成年男性主角本人面对镜头直接开口说话，"
                        "使用自然沉稳、温和略带磁性的成熟男声原声，全片保持完全相同的男声音色；"
                        "无任何女声、童声、旁白、画外音或第二个人声，口型全程与语音严格同步。"
                    )

                if refs:
                    ref_span = "参考图1" if len(refs) == 1 else f"参考图1至参考图{len(refs)}"
                    face_rule = (
                        f"【出镜真人锁定】{ref_span}为同一位真人出镜主角。全片所有镜头必须严格保持该真人的五官、脸型、发型和整体神态完全一致不变，"
                        "服装与配饰按本段分镜场景自然切换。"
                    )
                else:
                    face_rule = "9:16 竖屏高清实拍质感短视频，单主角自然面对镜头。"

                common_rule = (
                    f"{face_rule}\n"
                    f"{voice_lock}\n"
                    f"【语音与画面规范】9:16 竖屏实拍质感，时长 {clip_sec} 秒。"
                    "主角以从容自然的聊天语速，用字正腔圆的标准普通话流畅地一次性说完下列完整台词，说完最后一个字后自然微笑闭口结束；"
                    "画面内不生成任何文字、花字或字幕（标题与字幕由后期统一压制）。"
                )
                rendered = []
                cut_ends: list[float | None] = []
                spoken_list = []
                qc_notes = []
                seen_spoken: set[str] = set()
                for idx, seg in enumerate(segments):
                    spoken = extract_spoken_line(seg)
                    norm_sp = re.sub(r"[\W_]+", "", spoken)
                    if norm_sp and norm_sp in seen_spoken:
                        spoken = ""
                    elif norm_sp:
                        seen_spoken.add(norm_sp)
                    spoken_list.append(spoken)
                    visual = _visual_only(seg)
                    clear_spoken = _insert_breathing_commas(spoken)
                    prompt = (
                        f"{common_rule}\n"
                        f"本段画面与服装：\n{visual or '主角自然面对镜头口播'}\n"
                        f"本段完整口播台词（由主角本人单次清晰说完）：「{clear_spoken}」"
                    )

                    best_raw = None
                    best_qc: dict = {"score": 999}
                    applied_note = ""
                    for attempt in range(2):
                        raw, _ = await video_gen.generate(
                            cfg["base_url"], cfg["key"], model, prompt, refs, 900, cfg.get("proxy") or None
                        )
                        qc = await inspect_clip_audio(raw, spoken, voice_profile, self.store, self.secrets)
                        if qc.get("checked"):
                            log.info("clip %d attempt %d QC: ok=%s score=%s wrong_gender=%s rep=%s mis=%s cuts=%s",
                                     idx + 1, attempt + 1, qc["ok"], qc["score"], qc.get("wrong_gender"),
                                     qc.get("repeated"), qc.get("mispronounced"), qc.get("remove_ranges"))

                        rep_ranges = [r for r in (qc.get("remove_ranges") or []) if r.get("kind") == "repeat"]
                        if (qc.get("checked") and qc.get("repeated") and rep_ranges
                                and not qc.get("wrong_gender") and not qc.get("mispronounced")):
                            spliced, cuts = await asyncio.to_thread(splice_remove_ranges, raw, rep_ranges)
                            if cuts:
                                qc2 = await inspect_clip_audio(spliced, spoken, voice_profile, self.store, self.secrets)
                                if qc2.get("score", 999) < qc.get("score", 999):
                                    raw, qc = spliced, qc2
                                    cut_desc = ",".join(f"{a:.1f}-{b:.1f}s" for a, b in cuts)
                                    applied_note = f"第{idx + 1}段:已自动剪除重复口播({cut_desc})"

                        if best_raw is None or qc.get("score", 0) < best_qc.get("score", 999):
                            best_raw, best_qc = raw, qc
                        if qc.get("ok", True):
                            break

                    rem_ranges = best_qc.get("remove_ranges") or []
                    if best_qc.get("checked") and not best_qc.get("ok", True) and rem_ranges:
                        spliced, cuts = await asyncio.to_thread(splice_remove_ranges, best_raw, rem_ranges)
                        if cuts:
                            best_raw = spliced
                            cut_desc = ",".join(f"{a:.1f}-{b:.1f}s" for a, b in cuts)
                            applied_note = f"第{idx + 1}段:已剪除缺陷片段({cut_desc})"

                    rendered.append(best_raw)
                    ds = best_qc.get("defect_start_s")
                    cut_ends.append(
                        float(ds) - 0.08
                        if (not rem_ranges and isinstance(ds, (int, float)) and ds >= 4.0 and not best_qc.get("ok", True))
                        else None
                    )
                    if applied_note:
                        qc_notes.append(applied_note)
                    elif best_qc.get("checked") and not best_qc.get("ok", True):
                        qc_notes.append(f"第{idx + 1}段:{best_qc.get('reason') or '已重试取优'}")

                raw_mp4, meta = await asyncio.to_thread(stitch_raw_mp4s, rendered, cut_ends=cut_ends)
                raw_key = await asyncio.to_thread(self.save, raw_mp4, True)
                eff_title = (cover_title or title or "").strip()
                eff_q = cta_question if (cta_question is not None and cta_question.strip()) else _extract_cta_question(spoken_list, title=eff_title)
                styled_mp4 = await asyncio.to_thread(
                    apply_video_overlay, raw_mp4, meta, title=eff_title, spoken_lines=spoken_list,
                    style=chosen_style, account_name=account_name, cta_question=eff_q, cta_label=cta_label,
                )
                final_key = await asyncio.to_thread(self.save, styled_mp4, True)
                out_meta = {
                    "raw_asset": raw_key,
                    "video_meta": meta,
                    "video_style": chosen_style,
                    "cover_title": eff_title,
                    "cta_question": eff_q,
                    "cta_label": cta_label,
                    "spoken_lines": spoken_list,
                    "qc_notes": qc_notes,
                }
                if platform == "xhs":
                    out_meta["xhs_format"] = "short_video"
                    out_meta["xhs_visual_style"] = chosen_style
                return final_key, out_meta
            if platform == "xhs":
                from .content import parse_xhs_slides
                fmt = xhs_format or "carousel_guide"
                slides = parse_xhs_slides(script, title, script)
                if fmt == "diary_note":
                    slides = slides[:1]
                elif fmt == "photo_story":
                    slides = slides[:4]

                # Load original viral post's cover image if doing TRUE AI-native viral_clone!
                ref_cover_bytes = b""
                if ref_cover_key:
                    try:
                        rp = self.path(ref_cover_key)
                        if rp.is_file():
                            ref_cover_bytes = rp.read_bytes()
                    except Exception:
                        ref_cover_bytes = b""

                eff_cover = (cover_title or (slides[0].get("title") if slides else "") or title).strip()
                if xhs_style == "viral_clone" and ref_cover_bytes and viral_render_mode != "pure_memo_clone":
                    # TRUE AI-native viral replication (NOT our 6 fixed Pillow templates!)
                    pure_p = (viral_render_mode == "pure_photo_clone") or (fmt in ("photo_story", "diary_note"))
                    target_slides = slides[:4]
                    total_p = len(target_slides)
                    tasks = []
                    for i, sl in enumerate(target_slides, start=1):
                        t_i = eff_cover if i == 1 else (sl.get("title") or f"要点 {i - 1}")
                        tasks.append(self._gen_viral_clone_slide(
                            ref_cover_bytes,
                            page_no=i,
                            total_pages=total_p,
                            title=t_i,
                            subtitle=sl.get("subtitle") or "",
                            bullets=sl.get("bullets") or [],
                            visual_desc=sl.get("visual") or "",
                            visual_blueprint=visual_blueprint,
                            pure_photo=pure_p,
                        ))
                    gen_imgs = await asyncio.gather(*tasks)
                    cloned_keys: list[str] = []
                    fallback_style = "film_diary" if pure_p else "magazine_ink"
                    for i, (sl, rb) in enumerate(zip(target_slides, gen_imgs), start=1):
                        if rb:
                            cloned_keys.append(await asyncio.to_thread(self.save, rb))
                        elif i == 1:
                            fb = await asyncio.to_thread(
                                render_xhs_cover_image, b"", eff_cover, sl.get("subtitle") or "",
                                account_name, total_p, style=fallback_style, minimal=pure_p, slide_no=1,
                            )
                            cloned_keys.append(await asyncio.to_thread(self.save, fb))
                        else:
                            fb = await asyncio.to_thread(
                                render_xhs_info_card, i, total_p, sl.get("title") or f"要点 {i - 1}",
                                sl.get("bullets") or [], account_name, style=fallback_style,
                            )
                            cloned_keys.append(await asyncio.to_thread(self.save, fb))
                    if cloned_keys:
                        return cloned_keys[0], {
                            "carousel_assets": cloned_keys,
                            "slide_count": len(cloned_keys),
                            "xhs_format": fmt,
                            "xhs_visual_style": "viral_clone",
                            "render_engine": "ai_native_viral_clone",
                            "xhs_cover_title": eff_cover,
                            "xhs_raw_photos": cloned_keys,
                        }

                vst = xhs_style if xhs_style in XHS_THEME_PALETTES else "warm_editorial"
                raw_photo_keys: list[str] = []
                if fmt == "text_card":
                    raw_photo_keys = []
                elif fmt == "photo_story":
                    vis_list = [
                        (sl.get("visual") or sl.get("title") or f"真实生活摄影场景，契合《{title}》第{i}页")
                        for i, sl in enumerate(slides, 1)
                    ]
                    raw_bytes_list = await asyncio.gather(*(self._gen_xhs_photo(v, title, vst, visual_blueprint=visual_blueprint) for v in vis_list))
                    for rb in raw_bytes_list:
                        raw_photo_keys.append(await asyncio.to_thread(self.save, rb) if rb else "")
                else:
                    s0 = slides[0]
                    rb = await self._gen_xhs_photo(s0.get("visual") or f"契合主题《{title}》的真实质感场景", title, vst, visual_blueprint=visual_blueprint)
                    raw_photo_keys = [await asyncio.to_thread(self.save, rb) if rb else ""]

                slide_keys = await asyncio.to_thread(
                    self.rerender_xhs_slides,
                    slides,
                    fmt=fmt,
                    style=vst,
                    cover_title=eff_cover,
                    account_name=account_name,
                    raw_photos=raw_photo_keys,
                )
                return slide_keys[0], {
                    "carousel_assets": slide_keys,
                    "slide_count": len(slide_keys),
                    "xhs_format": fmt,
                    "xhs_visual_style": vst,
                    "render_engine": "preset_unboxed",
                    "xhs_cover_title": eff_cover,
                    "xhs_raw_photos": raw_photo_keys,
                }
            out, _ = await image_edit.generate_chain(self.studio.image_cfg({}),
                f"创作一张无水印的原创文章封面，主题《{title}》。{script[:700]}",
                "16:9", 1, 300, [])
            raw = await asyncio.to_thread(image_edit.to_png, out[0])
            return await asyncio.to_thread(self.save, raw), {}

    async def render(self, platform, title, script, *, video_seconds=30, persona_photos=None,
                     account_name="", style="auto", voice_profile="male", topic="", recent_styles=None,
                     cover_title="", cta_question=None, cta_label="评论区聊聊",
                     xhs_format="carousel_guide", xhs_style="warm_editorial") -> str:
        key, _ = await self.render_with_meta(
            platform, title, script, video_seconds=video_seconds, persona_photos=persona_photos,
            account_name=account_name, style=style, voice_profile=voice_profile, topic=topic,
            recent_styles=recent_styles, cover_title=cover_title, cta_question=cta_question, cta_label=cta_label,
            xhs_format=xhs_format, xhs_style=xhs_style,
        )
        return key
