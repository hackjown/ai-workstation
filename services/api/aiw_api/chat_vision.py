"""v4.0.40: the chat sees the pictures the user sends.

Before v4.0.40 a photo in the chat reached the model only as the line 「（附件：photo-xxx.jpg）」, so the model could not
see it and guessed (a CT report answered with BI-RADS / TI-RADS talk). Now:

* the images of this turn (or, when the user writes 「看看这张图」 with none attached, those of their last message within
  the past 30 minutes) are shrunk to at most MAX_SIDE px JPEG,
* a chat model the model probe saw read the red "47" image gets them as image_url parts on the last user turn,
* any other chat model (or one whose call with pictures failed) gets what the vision model (设置 › 模型 › 看图模型)
  read from each picture, all the text written on it included, as text;
* what was read is cached by file so a follow-up question about the same picture still has it.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import time
from typing import Callable, Optional

log = logging.getLogger("aiw.chat_vision")

MAX_SIDE = int(os.environ.get("AIW_CHAT_IMAGE_MAX_SIDE", "1600"))
MAX_IMAGES = int(os.environ.get("AIW_CHAT_IMAGE_MAX", "4"))
CACHE_KEY = "chat_image_reads"
CACHE_MAX = 60
IMG_RE = re.compile(r"\.(jpe?g|png|heic|heif|webp|gif|bmp)$", re.I)
REFERS_RE = re.compile(r"(这张|这个图|图片|图里|图中|照片|截图|报告|单子|看看|看下|看一下|解读|识别|上面写|图上)", re.I)

READ_SYSTEM = ("你是看图助手。把图片里的内容完整准确地转成文字，供另一个只能读文字的助手回答用户。"
               "先逐字抄写图片上所有文字（保留原有分段、表格行和数字单位，看不清的字写［?］），"
               "再用两三句话描述画面里文字之外的要点。不要加入自己的判断或建议。")


def is_image(a: dict) -> bool:
    name = str(a.get("name") or a.get("artifact") or a.get("vm_path") or "")
    return bool(IMG_RE.search(name)) and (a.get("kind") or "") != "video"


def local_of(a: dict, resolve: Callable[[str], Optional[str]]) -> Optional[str]:
    p = a.get("artifact")
    if p and os.path.isfile(p):
        return p
    for k in ("name", "vm_path"):
        if a.get(k):
            r = resolve(os.path.basename(str(a[k])))
            if r:
                return r
    return None


def jpeg_b64(path: str, max_side: int = MAX_SIDE) -> Optional[str]:
    """The picture as base64 JPEG, longest side at most max_side; None when it cannot be opened."""
    try:
        from PIL import Image, ImageOps
        if path.lower().endswith((".heic", ".heif")):
            try:
                import pillow_heif  # type: ignore
                pillow_heif.register_heif_opener()
            except ImportError:
                pass
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception as e:  # noqa: BLE001
        log.warning("chat image %s: %s", os.path.basename(path), e)
        return None


def pick(attachments: Optional[list], text: str, earlier: Callable[[], list]) -> list[dict]:
    """The image attachments this turn is about: this turn's, else (when the words point at a picture) the last
    user message's, at most MAX_IMAGES."""
    cur = [a for a in (attachments or []) if isinstance(a, dict) and is_image(a)]
    if not cur and REFERS_RE.search(text or ""):
        try:
            cur = [a for a in (earlier() or []) if isinstance(a, dict) and is_image(a)]
        except Exception as e:  # noqa: BLE001
            log.info("earlier images: %s", e)
    return cur[:MAX_IMAGES]


def main_sees(store, model: str) -> bool:
    """The chat model itself reads pictures: the probe saw it read the red 47 (设置 › 模型 › 测试)."""
    if os.environ.get("AIW_CHAT_VISION_DIRECT", "auto") == "off":
        return False
    if os.environ.get("AIW_CHAT_VISION_DIRECT") == "on":
        return True
    pr = (store.kv_get("model_probes", {}) or {}).get(model) or {}
    return isinstance(pr, dict) and pr.get("vision") is True


def with_images(messages: list, b64s: list[str]) -> list:
    """A copy of messages whose last user turn carries the pictures as image_url parts."""
    out = list(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            c = out[i].get("content")
            parts = c if isinstance(c, list) else [{"type": "text", "text": str(c or "")}]
            parts = parts + [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b}} for b in b64s]
            out[i] = {**out[i], "content": parts}
            break
    return out


def with_text(messages: list, block: str) -> list:
    out = list(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            c = out[i].get("content")
            if isinstance(c, list):
                c = "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            out[i] = {**out[i], "content": f"{c}\n\n{block}"}
            break
    return out


def cache_get(store, path: str) -> Optional[str]:
    d = store.kv_get(CACHE_KEY, {}) or {}
    v = d.get(os.path.basename(path))
    return v.get("text") if isinstance(v, dict) else None


def cache_put(store, path: str, text: str) -> None:
    d = store.kv_get(CACHE_KEY, {}) or {}
    d[os.path.basename(path)] = {"text": text[:6000], "at": time.time()}
    if len(d) > CACHE_MAX:
        for k, _ in sorted(d.items(), key=lambda kv: kv[1].get("at", 0))[: len(d) - CACHE_MAX]:
            d.pop(k, None)
    store.kv_set(CACHE_KEY, d)


async def read_all(store, eyes, items: list[tuple[str, str, str]], question: str) -> str:
    """items: (name, local path, b64). The text block of what each picture shows; cached per file."""
    from llm_router.vision import VisionFailed, read
    blocks = []
    for name, path, b64 in items:
        txt = cache_get(store, path) or cache_get(store, name)
        if not txt and eyes is not None:
            try:
                txt = await read(eyes, READ_SYSTEM, f"用户的问题：{question[:300]}\n请把这张图转成文字。", b64,
                                 2000, float(os.environ.get("AIW_CHAT_IMAGE_READ_TIMEOUT", "90")))
                txt = (txt or "").strip()
                if txt:
                    cache_put(store, path, txt)
                    if name and os.path.basename(name) != os.path.basename(path):
                        cache_put(store, name, txt)
            except VisionFailed as e:
                log.warning("chat image read %s: %s", name, e)
                txt = ""
            except Exception as e:  # noqa: BLE001
                log.warning("chat image read %s: %s", name, e)
                txt = ""
        blocks.append(f"［图片 {name} 的内容（看图模型识别）］\n{txt}" if txt else
                      f"［图片 {name}：没能识别出内容（看图模型没配置或调用失败），不要猜图里写了什么，请用户把关键文字打出来］")
    return "\n\n".join(blocks)


# ------------------------------------------------------------------ v4.0.41: videos in the chat
VIDEO_RE = re.compile(r"\.(mp4|mov|m4v|webm|mkv|avi|3gp)$", re.I)
VIDEO_FRAMES = int(os.environ.get("AIW_CHAT_VIDEO_FRAMES", "12"))
VIDEO_ASR_MAX_S = int(os.environ.get("AIW_CHAT_VIDEO_ASR_MAX_S", "600"))
VIDEO_CACHE_KEY = "chat_video_reads"
VIDEO_REFERS_RE = re.compile(r"(视频|片子|短片|这段|录像|镜头|画面|里面|说了|讲了|看看|看下|看一下|总结|解读|讲的)", re.I)

VIDEO_READ_SYSTEM = ("你是看视频助手。给你的是一段视频按时间顺序抽出的画面拼图，每格左上角标着时间（分:秒）。"
                     "按时间顺序描述视频内容：场景、人物、动作、画面上出现的文字（逐字抄写）、镜头变化。"
                     "每段用「[分:秒] 描述」开头，最后用一两句话概括整段视频。不要加入自己的判断或建议，看不清就说看不清。")


def is_video(a: dict) -> bool:
    name = str(a.get("name") or a.get("artifact") or a.get("vm_path") or "")
    return (a.get("kind") or "") == "video" or bool(VIDEO_RE.search(name))


def pick_videos(attachments: Optional[list], text: str, earlier: Callable[[], list]) -> list[dict]:
    cur = [a for a in (attachments or []) if isinstance(a, dict) and is_video(a)]
    if not cur and VIDEO_REFERS_RE.search(text or ""):
        try:
            cur = [a for a in (earlier() or []) if isinstance(a, dict) and is_video(a)]
        except Exception as e:  # noqa: BLE001
            log.info("earlier videos: %s", e)
    return cur[:2]


async def _run(*args: str, timeout: float = 120) -> tuple[int, bytes]:
    import asyncio
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass
        return -1, b""
    return p.returncode or 0, out or b""


async def probe_video(path: str) -> dict:
    """{duration, audio, width, height} from ffprobe; {} without ffprobe."""
    import json as _json
    import shutil
    fp = shutil.which("ffprobe")
    if not fp:
        return {}
    rc, out = await _run(fp, "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
                         "-of", "json", path, timeout=30)
    if rc != 0:
        return {}
    try:
        d = _json.loads(out.decode("utf-8", "ignore"))
    except ValueError:
        return {}
    streams = d.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    try:
        dur = float((d.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return {"duration": dur, "audio": any(s.get("codec_type") == "audio" for s in streams),
            "width": v.get("width"), "height": v.get("height")}


def frame_times(duration: float, n: int = VIDEO_FRAMES) -> list[float]:
    """n moments spread over the clip, avoiding the very first/last frame; short clips get fewer (one per ~1.5 s)."""
    if duration <= 0:
        return [0.0]
    n = max(1, min(n, int(duration / 1.5) + 1))
    step = duration / n
    return [round(step * (i + 0.5), 2) for i in range(n)]


def mmss(t: float) -> str:
    t = int(t)
    return f"{t // 60:02d}:{t % 60:02d}"


async def grab_frames(path: str, times: list[float], work: str, width: int = 512) -> list[tuple[float, str]]:
    import shutil
    ff = shutil.which("ffmpeg")
    if not ff:
        return []
    out = []
    for i, t in enumerate(times):
        f = os.path.join(work, f"f{i:03d}.jpg")
        rc, _ = await _run(ff, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(t), "-i", path, "-frames:v", "1",
                           "-vf", f"scale={width}:-2", "-q:v", "4", f, timeout=60)
        if rc == 0 and os.path.isfile(f) and os.path.getsize(f) > 0:
            out.append((t, f))
    return out


def contact_sheet(frames: list[tuple[float, str]], cols: int = 4) -> Optional[str]:
    """The frames as one JPEG grid with a time label on each; base64 or None."""
    if not frames:
        return None
    try:
        from PIL import Image, ImageDraw
        ims = [(t, Image.open(f).convert("RGB")) for t, f in frames]
        w = max(im.width for _, im in ims)
        h = max(im.height for _, im in ims)
        cols = min(cols, len(ims))
        rows = (len(ims) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * w, rows * h), (0, 0, 0))
        dr = ImageDraw.Draw(sheet)
        try:
            from PIL import ImageFont
            font = ImageFont.load_default(size=30)
            box = (104, 40)
        except Exception:  # noqa: BLE001  old Pillow: the small bitmap font
            font, box = None, (58, 18)
        for i, (t, im) in enumerate(ims):
            x, y = (i % cols) * w, (i // cols) * h
            sheet.paste(im, (x, y))
            dr.rectangle([x, y, x + box[0], y + box[1]], fill=(0, 0, 0))
            dr.text((x + 6, y + 4), mmss(t), fill=(255, 255, 0), font=font)
            dr.rectangle([x, y, x + w - 1, y + h - 1], outline=(40, 40, 40))
        sheet.thumbnail((2048, 2048))
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=82)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception as e:  # noqa: BLE001
        log.warning("contact sheet: %s", e)
        return None


async def transcribe_audio(store, secrets, path: str, work: str, duration: float) -> str:
    """The speech in the clip (first VIDEO_ASR_MAX_S seconds) with the 通话录音 transcriber; "" on any failure."""
    import shutil
    ff = shutil.which("ffmpeg")
    if not ff or secrets is None:
        return ""
    wav = os.path.join(work, "audio.wav")
    rc, _ = await _run(ff, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                       "-t", str(VIDEO_ASR_MAX_S), wav, timeout=180)
    if rc != 0 or not os.path.isfile(wav) or os.path.getsize(wav) < 2000:
        return ""
    try:
        import asyncio
        from .callrec import Transcriber
        txt = await asyncio.wait_for(Transcriber(store, secrets)(wav),
                                     float(os.environ.get("AIW_CHAT_VIDEO_ASR_TIMEOUT", "240")))
        txt = (txt or "").strip()
        if txt and duration > VIDEO_ASR_MAX_S:
            txt += f"\n（只转写了前 {VIDEO_ASR_MAX_S // 60} 分钟）"
        return txt
    except Exception as e:  # noqa: BLE001
        log.warning("video asr: %s", e)
        return ""


def video_cache_get(store, name: str) -> Optional[dict]:
    v = (store.kv_get(VIDEO_CACHE_KEY, {}) or {}).get(os.path.basename(name or ""))
    return v if isinstance(v, dict) else None


def video_cache_put(store, names: list[str], rec: dict) -> None:
    d = store.kv_get(VIDEO_CACHE_KEY, {}) or {}
    rec = {**rec, "at": time.time()}
    rec.pop("sheet", None)   # the picture itself is not kept, only what was read from it
    rec.pop("sheet_sent", None)
    for n in names:
        if n:
            d[os.path.basename(n)] = rec
    if len(d) > CACHE_MAX:
        for k, _ in sorted(d.items(), key=lambda kv: kv[1].get("at", 0))[: len(d) - CACHE_MAX]:
            d.pop(k, None)
    store.kv_set(VIDEO_CACHE_KEY, d)


async def digest_video(store, secrets, path: str, want_asr: bool = True) -> dict:
    """{duration, sheet (b64 or None), frames, transcript, error?} for one clip."""
    import shutil
    import tempfile
    info = await probe_video(path)
    if not info:
        return {"error": "服务器没有 ffmpeg/ffprobe，或视频打不开"}
    work = tempfile.mkdtemp(prefix="aiw-chatvid-")
    try:
        dur = float(info.get("duration") or 0)
        frames = await grab_frames(path, frame_times(dur), work)
        sheet = contact_sheet(frames)
        transcript = await transcribe_audio(store, secrets, path, work, dur) if (info.get("audio") and want_asr) else ""
        return {"duration": dur, "sheet": sheet, "frames": len(frames), "transcript": transcript,
                "audio": bool(info.get("audio"))}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def video_block(name: str, rec: dict) -> str:
    if rec.get("error"):
        return f"［视频 {name}：{rec['error']}，看不到内容，不要猜］"
    lines = [f"［视频 {name}，时长 {mmss(rec.get('duration') or 0)}，抽了 {rec.get('frames', 0)} 帧］"]
    if rec.get("visual"):
        lines.append("画面（看图模型按时间描述）：\n" + rec["visual"])
    elif rec.get("sheet_sent"):
        lines.append("画面：见附带的拼图（按时间排列，每格左上角是时间）")
    else:
        lines.append("画面：没能识别（看图模型没配置或调用失败）")
    if rec.get("transcript"):
        lines.append("声音（语音转文字）：\n" + rec["transcript"][:6000])
    elif rec.get("audio"):
        lines.append("声音：有音轨，但没转写出文字（可能是纯音乐，或转写失败）")
    else:
        lines.append("声音：无音轨")
    return "\n".join(lines)


async def read_sheet(eyes, sheet: str, question: str) -> str:
    if eyes is None or not sheet:
        return ""
    from llm_router.vision import read
    try:
        return (await read(eyes, VIDEO_READ_SYSTEM, f"用户的问题：{question[:300]}\n请按时间描述这段视频。", sheet,
                           2000, float(os.environ.get("AIW_CHAT_IMAGE_READ_TIMEOUT", "90"))) or "").strip()
    except Exception as e:  # noqa: BLE001
        log.warning("video sheet read: %s", e)
        return ""
