"""v3.9.50 AI video generation (生视频接口), e.g. Google Flow through a flow2api server.

One clip = one call to an OpenAI-compatible /chat/completions with the prompt and 0-3 reference pictures as image
parts. flow2api answers (non-stream) with a fenced ``<video src='…'>``; other gateways may answer with a bare URL, a
``video_url`` part or base64. The clip is downloaded and returned as bytes.

Model names: the setting holds a family (``omni-1.2-flash``, ``veo-3.1-fast``…) or an exact name. model_for() turns a
family into the exact flow2api name for the clip's length and orientation:
  omni-1.2-flash  -> omni-1.2-flash-{3..15}s-{landscape|portrait}   (text or 1-3 reference pictures)
  veo-3.1-lite    -> veo-3.1-lite-{4,6,8}s-<o> (text), veo-3.1-lite-r2v-8s-<o> (1-3 pictures)
  veo-3.1-fast / -quality were retired in Google Flow on 2026-12-05: they map to veo-3.1-lite (v3.9.51).
Anything else (an exact name, another vendor) is used as it is.

flow_credits(): what one clip costs in Flow credits (Google Flow Help, checked 2026-12-11): Omni Flash 1.2 at 720p
3 credits a second up to 10 s, then 6 a second for seconds 11-15 (10 s = 30, 15 s = 60); Veo 3.1 Lite 10 a clip
(5 on Ultra: AIW_FLOW_ULTRA=1). None for models it does not know.

Reference pictures and @图片N: the video model only sees "the 1st/2nd/3rd picture", so bind_prompt() rewrites a
复刻视频 prompt: every @图片N that is sent becomes 参考图k (k = its position), and every @图片N that is not sent becomes
its ID with its description, so the prompt never points at a picture the model does not have.
"""
from __future__ import annotations

import base64
import re
from typing import Optional

import httpx

MAX_REFS = 3
SLOT = re.compile(r"@图片\s*(\d+)")
_VIDEO_SRC = re.compile(r"""<video[^>]*\bsrc\s*=\s*['"]([^'"]+)['"]""", re.I)
_HTTP = re.compile(r"https?://[^\s)\"'<>`]+")
_DATA_VIDEO = re.compile(r"data:video/[a-zA-Z0-9.+-]+;base64,([A-Za-z0-9+/=\s]+)")
# who gets one of the 3 picture places first when a clip names more slots than that
_ROLE_RANK = {"lead": 0, "supporting": 1, "character": 1, "scene": 2, "group": 3, "prop": 4}


class VideoGenError(RuntimeError):
    pass


def orientation_of(s: str) -> str:
    """landscape | portrait from an aspect ("9:16", "3:4", "1080x1920"), a word, or a whole prompt's 画幅 line."""
    s = str(s or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*[:：xX×]\s*(\d+(?:\.\d+)?)", s)
    if m and float(m.group(1)) and float(m.group(2)):
        return "portrait" if float(m.group(1)) < float(m.group(2)) else "landscape"
    if re.search(r"竖|portrait|vertical", s, re.I):
        return "portrait"
    return "landscape"


def seconds_of(text: str, default: float = 8) -> int:
    m = re.search(r"(?:时长|总长|片长)[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(?:秒|s\b)", text or "")
    return int(round(float(m.group(1)))) if m else int(round(default))


def model_for(base: str, seconds: float, orientation: str, n_refs: int = 0) -> str:
    b = (base or "").strip()
    o = "portrait" if orientation == "portrait" else "landscape"
    s = int(round(float(seconds or 8)))
    m = re.match(r"^(omni-\d+(?:\.\d+)?-flash)(?:-\d+s)?(?:-(?:landscape|portrait))?$", b, re.I)
    if m:
        return f"{m.group(1)}-{max(3, min(15, s))}s-{o}"
    m = re.match(r"^veo-3\.1-(lite|fast|quality)(?:-(?:r2v|i2v))?(?:-\d+s)?(?:-(?:landscape|portrait))?$", b, re.I)
    if m:   # fast / quality are gone from Flow (2026-12-05): lite is the only Veo left
        if n_refs:
            return f"veo-3.1-lite-r2v-8s-{o}"
        return f"veo-3.1-lite-{min((4, 6, 8), key=lambda x: abs(x - s))}s-{o}"
    return b


def flow_credits(model: str, seconds: float = 0) -> Optional[int]:
    """Flow credits one generation of this exact model costs (720p), None when unknown."""
    import os
    m = (model or "").lower()
    if m.startswith("omni-"):
        s = re.search(r"-(\d+)s-", m)
        n = int(s.group(1)) if s else int(round(float(seconds or 8)))
        n = max(3, min(15, n))
        return 3 * min(n, 10) + 6 * max(0, n - 10)
    if m.startswith("veo-3.1-lite"):
        return 5 if os.environ.get("AIW_FLOW_ULTRA") == "1" else 10
    return None


def slots_in(text: str) -> list[str]:
    """@图片N in the order they first appear."""
    out: list[str] = []
    for n in SLOT.findall(text or ""):
        k = f"@图片{int(n)}"
        if k not in out:
            out.append(k)
    return out


def pick_refs(text: str, slots: list[dict], have: set, limit: int = MAX_REFS) -> list[str]:
    """Which slots get the picture places: the ones the prompt uses that have a picture, leads first, then supporting
    roles, scenes, groups, props; ties by first use."""
    used = [s for s in slots_in(text) if s in have]
    role = {s.get("slot"): s.get("role") or s.get("type") or "character" for s in slots}
    first = {s: i for i, s in enumerate(used)}
    return sorted(used, key=lambda s: (_ROLE_RANK.get(role.get(s), 5), first[s]))[:limit]


def bind_prompt(text: str, slots: list[dict], chosen: list[str]) -> str:
    """@图片N -> 参考图k for the chosen slots (k = 1-based position), -> 「ID（desc）」 for the rest."""
    pos = {s: i + 1 for i, s in enumerate(chosen)}
    info = {s.get("slot"): s for s in slots}
    described: set = set()
    head = ["参考图对应关系（按上传顺序）"] + [f"参考图{pos[s]} = {info.get(s, {}).get('id') or s}" for s in chosen] if chosen else []

    def sub(m):
        k = f"@图片{int(m.group(1))}"
        if k in pos:
            return f"参考图{pos[k]}"
        s = info.get(k) or {}
        name = s.get("id") or "人物"
        if k not in described and s.get("desc"):
            described.add(k)
            return f"{name}（{s['desc']}，无参考图，按文字描述）"
        return name
    body = SLOT.sub(sub, text or "")
    return ("\n".join(head) + "\n\n" + body) if head else body


def _video_in(msg) -> Optional[str]:
    """A video URL or data URI anywhere in a chat message."""
    if isinstance(msg, dict):
        for k in ("video_url", "video", "url", "content", "parts", "data"):
            if k in msg:
                v = msg[k]
                if isinstance(v, dict):
                    r = _video_in(v)
                elif isinstance(v, list):
                    r = next((x for x in (_video_in(i) for i in v) if x), None)
                else:
                    r = _video_in(v) if isinstance(v, str) else None
                if r:
                    return r
        return None
    if isinstance(msg, str):
        m = _VIDEO_SRC.search(msg) or _DATA_VIDEO.search(msg)
        if m:
            return m.group(0) if m.re is _DATA_VIDEO else m.group(1)
        for u in _HTTP.findall(msg):
            if re.search(r"\.(mp4|mov|webm)(\?|$)|video", u, re.I):
                return u
    return None


async def generate(base_url: str, key: str, model: str, prompt: str, refs: Optional[list] = None,
                   timeout: float = 900, proxy: Optional[str] = None) -> tuple[bytes, str]:
    """One clip. Returns (video bytes, where it came from)."""
    refs = list(refs or [])[:MAX_REFS]
    if not prompt.strip():
        raise VideoGenError("empty prompt")
    content: list = [{"type": "text", "text": prompt}]
    for r in refs:
        mime = "image/png" if r[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(r).decode()}"}})
    body = {"model": model, "stream": False,
            "messages": [{"role": "user", "content": content if refs else prompt}]}
    base = (base_url or "").rstrip("/")
    kw = {"timeout": httpx.Timeout(timeout, connect=20), "follow_redirects": True}
    if proxy:
        kw["proxy"] = proxy
    async with httpx.AsyncClient(**kw) as c:
        try:
            r = await c.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
        except httpx.HTTPError as e:
            raise VideoGenError(f"{type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise VideoGenError(f"/chat/completions {r.status_code}: {r.text[:400]}")
        try:
            data = r.json()
        except ValueError as e:
            raise VideoGenError(f"not JSON: {r.text[:300]}") from e
        msg = ((data.get("choices") or [{}])[0]).get("message") or {}
        src = _video_in(msg)
        if not src:
            txt = msg.get("content") if isinstance(msg.get("content"), str) else ""
            raise VideoGenError(f"{model} answered without a video{': ' + txt[:300] if txt else ''}")
        if src.startswith("data:"):
            return base64.b64decode(re.sub(r"\s", "", _DATA_VIDEO.match(src).group(1))), "data"
        try:
            v = await c.get(src)
        except httpx.HTTPError as e:
            raise VideoGenError(f"download {src[:120]}: {e}") from e
        if v.status_code >= 400 or len(v.content) < 1000:
            raise VideoGenError(f"download {src[:120]}: HTTP {v.status_code}, {len(v.content)} bytes")
        return v.content, src
