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
