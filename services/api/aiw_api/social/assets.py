"""Content-addressed, immutable local media for review and delivery."""
import array
import asyncio
import hashlib
import io
import math
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .content import extract_spoken_line, split_video_segments, video_plan

MAX_BYTES = 120 * 1024 * 1024
FRAME_W, FRAME_H = 720, 1280

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
)


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont:
    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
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
        # Adaptive threshold between ambient floor and active speech
        thr = max(240.0, p15 + (p95 - p15) * 0.22)
        active = [idx for idx, val in enumerate(rms) if val >= thr]
        if not active:
            return 0.0, total_dur
        # Require >= 2 nearby active windows to ignore a single click/pop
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
    # Prefer splitting near punctuation near the middle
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
            # Split long clauses evenly
            n = math.ceil(len(part) / max_chars)
            step = math.ceil(len(part) / n)
            for i in range(0, len(part), step):
                piece = part[i : i + step].strip()
                if piece:
                    chunks.append(piece)
    return chunks


def _render_title_png(title: str, out_path: Path) -> bool:
    """Render a crisp Douyin-style top title banner (transparent 720x1280 RGBA PNG)."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        return False
    lines = _wrap_cjk(clean, 12 if len(clean) <= 22 else 14)[:2]
    font_size = 44 if max(len(x) for x in lines) <= 12 else 38
    font = _load_cjk_font(font_size)
    im = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)

    line_boxes = [draw.textbbox((0, 0), ln, font=font, stroke_width=3) for ln in lines]
    line_ws = [b[2] - b[0] for b in line_boxes]
    line_hs = [b[3] - b[1] for b in line_boxes]
    gap = 12
    pad_x, pad_y = 28, 20
    box_w = min(FRAME_W - 64, max(line_ws) + pad_x * 2)
    box_h = sum(line_hs) + gap * (len(lines) - 1) + pad_y * 2 + 6
    x0 = (FRAME_W - box_w) // 2
    y0 = 148  # Safe top zone below status bar & Douyin top tabs

    draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=18,
                           fill=(14, 18, 26, 192), outline=(245, 186, 72, 230), width=3)
    # Warm gold top accent bar
    draw.rounded_rectangle([x0 + 24, y0 - 4, x0 + box_w - 24, y0 + 5], radius=4, fill=(245, 186, 72, 245))

    cy = y0 + pad_y + 4
    for idx, (ln, lw, lh, bb) in enumerate(zip(lines, line_ws, line_hs, line_boxes)):
        tx = (FRAME_W - lw) // 2 - bb[0]
        ty = cy - bb[1]
        color = (255, 224, 130, 255) if idx == 0 else (255, 255, 255, 255)
        draw.text((tx, ty), ln, font=font, fill=color, stroke_width=3, stroke_fill=(10, 12, 16, 250))
        cy += lh + gap

    im.save(out_path, "PNG")
    return True


def _render_subtitle_png(text: str, out_path: Path) -> bool:
    """Render a crisp Douyin-style bottom-safe subtitle card (transparent 720x1280 RGBA PNG)."""
    clean = (text or "").strip()
    if not clean:
        return False
    lines = _wrap_cjk(clean, 13)[:2]
    font_size = 38 if max(len(x) for x in lines) <= 12 else 34
    font = _load_cjk_font(font_size)
    im = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)

    line_boxes = [draw.textbbox((0, 0), ln, font=font, stroke_width=4) for ln in lines]
    line_ws = [b[2] - b[0] for b in line_boxes]
    line_hs = [b[3] - b[1] for b in line_boxes]
    gap = 10
    pad_x, pad_y = 22, 12
    box_w = min(FRAME_W - 110, max(line_ws) + pad_x * 2)  # Stay clear of Douyin right-side icons
    box_h = sum(line_hs) + gap * (len(lines) - 1) + pad_y * 2
    x0 = (FRAME_W - box_w) // 2 - 14  # Slight left shift keeps right-edge action icons clear
    y0 = 965 - box_h // 2             # Safely above Douyin bottom caption/author zone

    draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=14, fill=(10, 12, 18, 150))
    cy = y0 + pad_y
    for ln, lw, lh, bb in zip(lines, line_ws, line_hs, line_boxes):
        tx = x0 + (box_w - lw) // 2 - bb[0]
        ty = cy - bb[1]
        draw.text((tx, ty), ln, font=font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(8, 10, 14, 255))
        cy += lh + gap

    im.save(out_path, "PNG")
    return True


def _insert_breathing_commas(spoken: str) -> str:
    """Break overly long unpunctuated Chinese spans (> 9 chars) so video-model Mandarin stays crisp."""
    def _split_long(m):
        span = m.group(0)
        if len(span) <= 9:
            return span
        mid = len(span) // 2
        return span[:mid] + "，" + span[mid:]
    return re.sub(r"[\u4e00-\u9fff]{10,}", _split_long, spoken or "")


def _visual_only(segment: str) -> str:
    """Keep visual scene/wardrobe/action lines from a segment while removing the spoken line (passed separately)."""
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


def concat_mp4s(clips: list[bytes], *, title: str = "", spoken_lines: list[str] | None = None) -> bytes:
    """Trim dead inter-clip silences, stitch portrait MP4 clips to 720x1280@30fps + 48kHz stereo,
    and burn in Douyin-safe top title card + timed bottom subtitles in one clean ffmpeg pass."""
    if not clips:
        raise ValueError("缺少视频片段")
    spoken_lines = list(spoken_lines or [])
    with tempfile.TemporaryDirectory(prefix="social_concat_") as td:
        tmp = Path(td)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        filters = []
        concat_inputs = []
        subtitle_events: list[tuple[float, float, Path]] = []
        timeline_offset = 0.0
        n = len(clips)

        for idx, raw in enumerate(clips):
            p = tmp / f"clip_{idx}.mp4"
            p.write_bytes(raw)
            dur = _clip_duration(p, 10.0)
            has_aud = _has_audio(p)
            sp_start, sp_end = detect_speech_bounds(p, dur)

            # Trim excessive leading/trailing pauses so segment transitions stay crisp
            is_first = idx == 0
            is_last = idx == n - 1
            trim_start = max(0.0, sp_start - (0.20 if is_first else 0.12)) if sp_start > 0.28 else 0.0
            tail_keep = 0.55 if is_last else 0.16
            trim_end = min(dur, sp_end + tail_keep) if (dur - sp_end) > (tail_keep + 0.12) else dur
            if trim_end - trim_start < 2.0:
                trim_start, trim_end = 0.0, dur
            trimmed_dur = trim_end - trim_start

            cmd += ["-i", str(p)]
            filters.append(
                f"[{idx}:v]trim=start={trim_start:.3f}:end={trim_end:.3f},setpts=PTS-STARTPTS,"
                f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=decrease,"
                f"pad={FRAME_W}:{FRAME_H}:(ow-iw)/2:(oh-ih)/2:black,fps=30,format=yuv420p,setsar=1[v{idx}]"
            )
            if has_aud:
                filters.append(
                    f"[{idx}:a]atrim=start={trim_start:.3f}:end={trim_end:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]"
                )
            else:
                filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={trimmed_dur:.3f}[a{idx}]"
                )
            concat_inputs.append(f"[v{idx}][a{idx}]")

            # Compute synchronized subtitle timestamps inside this clip's actual spoken window
            seg_spoken = spoken_lines[idx] if idx < len(spoken_lines) else ""
            chunks = split_caption_chunks(seg_spoken, 12)
            if chunks:
                rel_s = max(0.0, sp_start - trim_start)
                rel_e = min(trimmed_dur, max(rel_s + 0.8, sp_end - trim_start + 0.12))
                span = max(0.6, rel_e - rel_s)
                total_w = sum(max(1, len(c)) for c in chunks)
                cursor = timeline_offset + rel_s
                for ci, ch in enumerate(chunks):
                    piece_dur = span * (max(1, len(ch)) / total_w)
                    end_t = min(timeline_offset + trimmed_dur, cursor + piece_dur)
                    sub_png = tmp / f"sub_{idx}_{ci}.png"
                    if _render_subtitle_png(ch, sub_png):
                        subtitle_events.append((cursor, max(cursor + 0.25, end_t), sub_png))
                    cursor = end_t

            timeline_offset += trimmed_dur

        if n > 1:
            filters.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[basev][outa]")
            cur_v = "basev"
        else:
            cur_v = "v0"
            filters.append("[a0]anull[outa]")

        next_in = n
        # Overlay top title banner across the full video
        title_png = tmp / "title.png"
        if title and _render_title_png(title, title_png):
            cmd += ["-i", str(title_png)]
            filters.append(f"[{cur_v}][{next_in}:v]overlay=0:0:shortest=0[vt]")
            cur_v = "vt"
            next_in += 1

        # Overlay synchronized bottom subtitles
        for si, (t0, t1, sub_png) in enumerate(subtitle_events):
            cmd += ["-i", str(sub_png)]
            nxt_v = f"vs{si}"
            filters.append(
                f"[{cur_v}][{next_in}:v]overlay=0:0:enable='between(t,{t0:.3f},{t1:.3f})'[{nxt_v}]"
            )
            cur_v = nxt_v
            next_in += 1

        out_path = tmp / "merged.mp4"
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", f"[{cur_v}]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not out_path.is_file():
            raise RuntimeError("视频后期处理/拼接失败：" + (res.stderr or "ffmpeg error")[-240:])
        return out_path.read_bytes()


class Library:
    def __init__(self, root, studio):
        self.root = Path(root) / "social"
        self.studio = studio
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

    async def render(self, platform, title, script, *, video_seconds=30, persona_photos=None):
        from agent_runtime import image_edit, video_gen
        async with self.sem:
            if platform == "douyin":
                cfg = self.studio.cfg().get("video")
                if not cfg:
                    raise ValueError("请配置视频工作台的生视频接口，或上传现成视频")
                refs = []
                for key in (persona_photos or [])[:video_gen.MAX_REFS]:
                    p = self.path(key)
                    if p.is_file():
                        refs.append(p.read_bytes())
                clips, clip_sec, _ = video_plan(int(video_seconds or 30))
                segments = split_video_segments(script, clips)
                model = video_gen.model_for(cfg["model"], clip_sec, "portrait", len(refs))
                if refs:
                    ref_span = "参考图1" if len(refs) == 1 else f"参考图1至参考图{len(refs)}"
                    face_rule = (
                        f"【出镜真人锁定】{ref_span}为同一位真人出镜主角。全片所有镜头必须严格保持该真人的五官、脸型、发型和整体神态完全一致不变，"
                        "绝不换脸，不得生成第二张相似人脸；服装与配饰按本段分镜场景自然切换。"
                    )
                else:
                    face_rule = "9:16 竖屏高清实拍质感短视频，单主角自然面对镜头。"

                common_rule = (
                    f"{face_rule}\n"
                    f"【语音与画面规范】9:16 竖屏实拍质感，时长 {clip_sec} 秒。"
                    "必须使用标准普通话，吐字清晰饱满、字正腔圆、按逗号自然换气，严禁吞字、连读变音或抢拍；"
                    "下列唯一台词只允许完整逐字念一遍，严禁重复念同一句话，严禁自行添词或即兴发挥；"
                    "画面内严禁生成任何文字、花字或字幕（所有标题和字幕由后期统一压制）。"
                )
                rendered = []
                spoken_list = []
                seen_spoken: set[str] = set()
                for i, seg in enumerate(segments):
                    spoken = extract_spoken_line(seg)
                    norm_sp = re.sub(r"[\W_]+", "", spoken)
                    # Guard against duplicate narration across segments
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
                        f"本段唯一口播台词（仅说一遍，严禁重复）：「{clear_spoken}」"
                    )
                    raw, _ = await video_gen.generate(
                        cfg["base_url"], cfg["key"], model, prompt, refs, 900, cfg.get("proxy") or None
                    )
                    rendered.append(raw)
                merged = await asyncio.to_thread(concat_mp4s, rendered, title=title, spoken_lines=spoken_list)
                return await asyncio.to_thread(self.save, merged, True)
            out, _ = await image_edit.generate_chain(self.studio.image_cfg({}),
                f"创作一张无水印的原创文章封面，主题《{title}》。{script[:700]}",
                "3:4" if platform == "xhs" else "16:9", 1, 300, [])
            raw = await asyncio.to_thread(image_edit.to_png, out[0])
            return await asyncio.to_thread(self.save, raw)
