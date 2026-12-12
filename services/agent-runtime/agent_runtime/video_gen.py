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
v4.0.38 参考视频 (Omni 视频编辑): edit_model_for() -> omni-1.2-flash-edit-<o>; generate(video=...) adds the clip as a
video_url part (flow2api nb3 patch: upload + jIps6, model key macaron_cookie_edit). Keeps the clip's motion and camera,
swaps people / things for the reference pictures; output up to 10 s; a clip with someone talking is refused by Google.

flow_credits(): what one clip costs in Flow credits (Google Flow Help, checked 2026-12-11): Omni Flash 1.2 at 720p
3 credits a second up to 10 s, then 6 a second for seconds 11-15 (10 s = 30, 15 s = 60); Veo 3.1 Lite 10 a clip
(5 on Ultra: AIW_FLOW_ULTRA=1). None for models it does not know.

Reference pictures and @图片N: the video model only sees "the 1st/2nd/3rd picture", so bind_prompt() rewrites a
复刻视频 prompt: every @图片N that is sent becomes 参考图k (k = its position), and every @图片N that is not sent becomes
its ID with its description, so the prompt never points at a picture the model does not have.
v4.0.34 故事看板: board_refs() gives the 3 places to the lead, the scene and the clip's storyboard sheet (made by the
image model from every slot picture the clip uses, see board_prompt()), so a clip with 5 slots still keeps them all.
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
ROLE_NAMES = {"lead": "主角", "supporting": "配角", "character": "人物", "group": "群像", "scene": "场景", "prop": "道具"}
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


EDIT_MAX_SECONDS = 10


def edit_model_for(base: str, orientation: str) -> Optional[str]:
    """v4.0.38 the 参考视频 (video edit) model for a family, None when the family has no edit (only Omni)."""
    o = "portrait" if orientation == "portrait" else "landscape"
    m = re.match(r"^(omni-\d+(?:\.\d+)?-flash)", (base or "").strip(), re.I)
    return f"{m.group(1)}-edit-{o}" if m else None


def flow_credits(model: str, seconds: float = 0) -> Optional[int]:
    """Flow credits one generation of this exact model costs (720p), None when unknown."""
    import os
    m = (model or "").lower()
    if m.startswith("omni-") and "-edit-" in m:   # 10 s edit = 30 credits (captured 2026-12-12)
        return 3 * max(1, min(EDIT_MAX_SECONDS, int(round(float(seconds or EDIT_MAX_SECONDS)))))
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


BOARD = "看板"   # v4.0.34: the clip's 故事看板 (storyboard sheet) as one of the 3 pictures
_CHAR_ROLES = ("lead", "supporting", "character")


def plan_slots(text: str, slots: list[dict], lead: Optional[str] = None,
               scene: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """v4.0.36 a clip's picture 1 (lead) and picture 2 (scene) slots, whether or not they have a picture yet: the user's
    pick, else the first 主角 the prompt uses (else the first other character), and the first 场景 it uses."""
    used = slots_in(text)
    role = {s.get("slot"): s.get("role") or "character" for s in slots}
    ld = lead if lead in role else next((s for s in used if role.get(s) == "lead"), None) \
        or next((s for s in used if role.get(s) in _CHAR_ROLES), None)
    sc = scene if scene in role else next((s for s in used if role.get(s) == "scene"), None)
    return ld, sc


def board_inputs(text: str, slots: list[dict], have: set, lead: Optional[str] = None, scene: Optional[str] = None,
                 limit: int = 6) -> list[str]:
    """v4.0.36 the pictures the storyboard is drawn from, in order: 1 the lead, 2 the scene (the clip's picture 1 and 2),
    then the other slots the clip uses."""
    ld, sc = plan_slots(text, slots, lead, scene)
    out = [k for k in (ld, sc) if k and k in have]
    return out + [k for k in pick_refs(text, slots, have, 99) if k not in out][:max(0, limit - len(out))]


def board_refs(text: str, slots: list[dict], have: set, lead: Optional[str] = None,
               scene: Optional[str] = None, limit: int = MAX_REFS) -> list[str]:
    """v4.0.34 the 3 picture places with a storyboard: 1 the lead (the first 主角 the prompt uses, else the first other
    character), 2 the scene (the first 场景 it uses), 3 the storyboard (BOARD). A place with nothing for it goes to the
    next slot pick_refs() would choose. lead/scene: the user's pick for this clip."""
    used = [s for s in slots_in(text) if s in have]
    role = {s.get("slot"): s.get("role") or "character" for s in slots}
    out: list[str] = []
    ld = lead if lead in have else next((s for s in used if role.get(s) == "lead"), None) \
        or next((s for s in used if role.get(s) in _CHAR_ROLES), None)
    if ld:
        out.append(ld)
    sc = scene if scene in have else next((s for s in used if role.get(s) == "scene"), None)
    if sc and sc not in out:
        out.append(sc)
    room = limit - 1 - len(out)
    if room > 0:
        out += [s for s in pick_refs(text, slots, have, limit) if s not in out][:room]
    return out + [BOARD]


def bind_prompt(text: str, slots: list[dict], chosen: list[str]) -> str:
    """@图片N -> 参考图k for the chosen slots (k = 1-based position), -> 「ID（desc）」 for the rest.
    With BOARD among them (v4.0.34) the 参考图 list says what each picture is for, and the slots that are not sent are
    drawn as in the storyboard."""
    pos = {s: i + 1 for i, s in enumerate(chosen)}
    info = {s.get("slot"): s for s in slots}
    described: set = set()
    board = BOARD in pos
    if board:
        head = ["参考图对应关系（按上传顺序）"]
        for s in chosen:
            if s == BOARD:
                head.append(f"参考图{pos[s]} = 本段的故事看板：从左到右是按时间顺序排列的分镜，每格下方写了时间段、画面、动作、"
                            "镜头和情绪。视频按看板的顺序、节奏和运镜来拍；没有单独参考图的配角、群像，造型以看板里的人物为准。"
                            "看板只作参考，视频画面里不要出现看板的版式、边框、编号和文字。")
            else:
                x = info.get(s, {})
                what = "空间结构、陈设、光线与色调以此为准" if x.get("role") in ("scene", "prop") else "脸、发型、服装与体型以此为准"
                head.append(f"参考图{pos[s]} = {ROLE_NAMES.get(x.get('role'), '')}{x.get('id') or s}：{what}")
    else:
        head = ["参考图对应关系（按上传顺序）"] + [f"参考图{pos[s]} = {info.get(s, {}).get('id') or s}" for s in chosen] if chosen else []

    def sub(m):
        k = f"@图片{int(m.group(1))}"
        if k in pos:
            return f"参考图{pos[k]}"
        s = info.get(k) or {}
        name = s.get("id") or "人物"
        if k not in described and s.get("desc"):
            described.add(k)
            return f"{name}（{s['desc']}，{'造型见故事看板' if board else '无参考图，按文字描述'}）"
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


def video_mime(b: bytes) -> str:
    return "video/quicktime" if b[4:12] == b"ftypqt  " else "video/webm" if b[:4] == b"\x1a\x45\xdf\xa3" else "video/mp4"


async def generate(base_url: str, key: str, model: str, prompt: str, refs: Optional[list] = None,
                   timeout: float = 900, proxy: Optional[str] = None, video: Optional[bytes] = None) -> tuple[bytes, str]:
    """One clip. Returns (video bytes, where it came from). video (v4.0.38): the source clip for an edit model."""
    refs = list(refs or [])[:MAX_REFS]
    if not prompt.strip():
        raise VideoGenError("empty prompt")
    content: list = [{"type": "text", "text": prompt}]
    if video:
        content.append({"type": "video_url", "video_url": {
            "url": f"data:{video_mime(video)};base64,{base64.b64encode(video).decode()}"}})
    for r in refs:
        mime = "image/png" if r[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(r).decode()}"}})
    body = {"model": model, "stream": False,
            "messages": [{"role": "user", "content": content if (refs or video) else prompt}]}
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


def board_panels(seconds: float) -> int:
    """How many storyboard frames a clip gets: about one per 2 seconds, 3 to 6."""
    return max(3, min(6, int(round(float(seconds or 8) / 2))))


def board_prompt(text: str, slots: list[dict], sent: list[str], seconds: float, orientation: str,
                 title: str = "") -> str:
    """The image-model prompt for a clip's 故事看板 (layout after the user's sample: title row, a row of frames with
    time range + 画面/动作/镜头/情绪/细节 under each, a 视觉风格/色彩方案/氛围关键词 row). sent = the slots whose pictures
    go with it, in order."""
    n = board_panels(seconds)
    secs = int(round(float(seconds or 8)))
    info = {s.get("slot"): s for s in slots}
    step = secs / n
    times = "、".join(f"{int(round(i * step))}-{int(round((i + 1) * step))}s" for i in range(n))
    refs = [f"参考图{i + 1} = {ROLE_NAMES.get(info.get(k, {}).get('role'), '')}{info.get(k, {}).get('id') or k}"
            + ("（主角：每一格里这个人的脸、发型、服装都和这张图一致）" if info.get(k, {}).get("role") in _CHAR_ROLES and i == 0 else "")
            + ("（场景：每一格的空间、陈设、光线和色调都和这张图一致）" if info.get(k, {}).get("role") in ("scene", "prop") else "")
            for i, k in enumerate(sent)]
    pos = {k: i + 1 for i, k in enumerate(sent)}

    def sub(m):
        k = f"@图片{int(m.group(1))}"
        x = info.get(k) or {}
        name = x.get("id") or k
        return f"{name}（参考图{pos[k]}）" if k in pos else (f"{name}（{x['desc']}）" if x.get("desc") else name)

    frame = "竖版" if orientation == "portrait" else "横版"
    rows = "排成一行" if orientation == "portrait" else "排成两行"
    return "\n".join([
        "生成一张横版 16:9 的电影分镜故事看板（storyboard sheet），浅米白底，杂志感排版，干净留白。",
        f"顶部左侧：本段中文标题（大号衬线字，{title or '按内容起一个 4-8 字的标题'}），下方一行英文手写体副标题；"
        f"右侧小号大写字母「{secs}-SECOND CINEMATIC STORYBOARD」，中间一条细线。",
        f"中部：{n} 个{frame}分镜画面从左到右按时间顺序{rows}，每格是电影级真人实拍质感的一个关键瞬间，"
        "人物的脸、发型、服装和场景在每一格里保持一致。",
        f"每格下方：两位序号（01、02…）、时间段（依次为 {times}）、一个 4-6 字的小标题，以及五行小表格："
        "画面 / 动作 / 镜头（景别和运镜，如 35mm 跟拍、50mm 中近景）/ 情绪 / 细节。表格里的中文要清晰可读、不要乱码。",
        "底部一行：视觉风格、色彩方案（6-7 个色块）、氛围关键词。",
        ("参考图：" + "；".join(refs) + "。人物和场景以参考图为准。") if refs else "",
        "本段内容（按时间顺序拆成上面的分镜）：",
        SLOT.sub(sub, text or ""),
    ]).replace("\n\n", "\n")
