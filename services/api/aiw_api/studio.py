"""v3.9.50 视频工作台 (/api/studio/*): turn a 复刻视频 deliverable into real pictures and clips.

A project holds
  slots     @图片N · ID · role (lead 主角 / supporting 配角 / group 群像 / scene 场景 / prop 道具) · prompt ·
            reference pictures the user adds (a face, an outfit) · generated / uploaded pictures (the current one is
            what the clips use)
  segments  one clip each (3-15 s, one shot of a short drama): prompt with @图片N, seconds, orientation, which slots
            get the 3 picture places (auto: leads, supporting roles, scenes, groups), generated clips
  log       every image / video call: model, endpoint, seconds, ok, error (for counting Flow credits)

Pictures go through the image endpoints (generate_chain; with reference pictures on the chat route) and clips through
the 生视频接口 (video_gen). Clips run one at a time (a lock), so a whole drama is never fired at Google at once.
Everything lives under <artifacts>/studio/<id>/ and is served by /api/artifacts.

A project is made from a task's 复刻_<名>.json (or .md, parsed with the skill's remake.py), or empty for standalone
clips (片段任务).
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional

log = logging.getLogger("aiw.studio")

ROLES = {"lead": "主角", "supporting": "配角", "character": "人物", "group": "群像", "scene": "场景", "prop": "道具"}
MAX_REF_UPLOAD = 15 * 1024 * 1024
MAX_SOURCE_VIDEO = int(os.environ.get("AIW_STUDIO_MAX_SOURCE_MB", "60")) * 1024 * 1024


def ref_prompt(role: str, prompt: str, n: int) -> str:
    """v4.0.38: the words that go with a slot's uploaded reference pictures. People: an identity lock before and after
    the slot's own words (the photo wins over any looks the words describe; the words only set outfit, pose, setting),
    and the lead/supporting sheet is a front half-body on a clean background. Scenes and props keep the space."""
    many = f"这 {n} 张参考照片是同一个人" if n > 1 else "这张参考照片里的人"
    if role in ("scene", "prop"):
        return ("【参考图锁定】以上传的参考图为准：空间结构、陈设、材质与色调保持一致，不要换成别的地方。按下面的要求生成。\n"
                + prompt + "\n【再次强调】空间和陈设必须与参考图一致。")
    sheet = ("构图：单人，正面或微侧，胸部以上到半身，表情自然，柔和均匀的光，干净的浅色纯背景，清晰对焦脸部。"
             if role in ("lead", "supporting", "character") else "")
    head = (f"【身份锁定】{many}，生成的必须是同一个人，像证件照一样一眼认得出。"
            "严格保持参考照片的：脸型轮廓、五官（眼型、双眼皮、眉形、鼻型、嘴型、耳朵）、发际线与发型、肤色与肤质、"
            "痣或斑等特征、年龄感、体型。"
            "不要美化、不要磨皮、不要瘦脸、不要换脸、不要改年龄或性别、不要网红脸。"
            "下面文字里如果有长相、年龄、发型、肤色的描写与照片冲突，一律以照片为准；"
            "文字只决定服装、姿态、道具、场景和画风。" + sheet
            + "除非文字明确要求动漫/插画/3D 风格，否则用写实照片风格。\n")
    tail = "\n【再次强调】人物必须与参考照片是同一个人，五官和脸型不变。"
    return head + "要求：" + prompt + tail
_VIDEO_LOCK: Optional[asyncio.Lock] = None
_IMG_SEM: Optional[asyncio.Semaphore] = None
_JOBS: dict = {}


def _lock() -> asyncio.Lock:
    global _VIDEO_LOCK
    if _VIDEO_LOCK is None:
        _VIDEO_LOCK = asyncio.Lock()
    return _VIDEO_LOCK


def _sem() -> asyncio.Semaphore:
    global _IMG_SEM
    if _IMG_SEM is None:
        _IMG_SEM = asyncio.Semaphore(2)
    return _IMG_SEM


# ------------------------------------------------------------------------------------------------ parsing

def role_of(ident: str, kind: str = "", typ: str = "") -> str:
    s = f"{ident} {kind}"
    if re.search(r"主角|女主|男主|主演", s):
        return "lead"
    if re.search(r"配角", s):
        return "supporting"
    t = typ or ""
    if t in ("scene", "group", "prop"):
        return t
    if re.search(r"场景|空景|地点", s):
        return "scene"
    if re.search(r"群像|群演|路人", s):
        return "group"
    return "character"


def split_segments(final: str) -> list[tuple[str, str]]:
    """[(title, prompt)]: one per full prompt (each with its own 参考图绑定); a single prompt is one segment."""
    lines = (final or "").splitlines()
    starts = [i for i, ln in enumerate(lines) if re.fullmatch(r"[\s#*>]*(参考图绑定|图片绑定|参考图槽位)[\s*:：]*", ln)]
    if len(starts) < 2:
        return [("片段 1", (final or "").strip())] if (final or "").strip() else []
    cut = []
    for s in starts:   # a 片段 heading just above (blank lines allowed) belongs to the segment
        j = s - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        cut.append(j if j >= 0 and re.match(r"[\s#*]*片段\s*\d+", lines[j]) else s)
    out = []
    for k, a in enumerate(cut):
        b = cut[k + 1] if k + 1 < len(cut) else len(lines)
        chunk = lines[a:b]
        title = chunk[0].strip("#* \t") if re.match(r"[\s#*]*片段\s*\d+", chunk[0]) else f"片段 {k + 1}"
        out.append((title[:40], "\n".join(chunk[1:] if chunk[0].strip("#* \t") == title else chunk).strip()))
    return out


def _remake_module():
    root = Path(__file__).resolve().parents[3]
    p = root / "skills" / "video-remake" / "remake.py"
    if not p.is_file():
        return None
    spec = importlib.util.spec_from_file_location("aiw_remake", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def project_from_deliverable(d: dict, source: str = "") -> dict:
    from agent_runtime import video_gen as vg
    video = d.get("video") or {}
    glob = "\n".join(d.get("global") or [])
    aspect = video.get("aspect") or (re.search(r"(\d+(?:\.\d+)?\s*[:：]\s*\d+)", glob) or [None, ""])[1] or "9:16"
    aspect = aspect.replace("：", ":").replace(" ", "")
    slots = []
    for s in d.get("slots") or []:
        row = s.get("table_row") or []
        kind = row[2] if len(row) > 2 else ""
        slots.append({"slot": s.get("slot"), "id": s.get("id") or s.get("slot"), "desc": s.get("desc") or "",
                      "role": role_of(s.get("id") or "", kind, s.get("type") or ""),
                      "prompt": s.get("prompt") or "", "refs": [], "images": [], "current": -1,
                      "aspect": aspect if role_of(s.get("id") or "", kind, s.get("type") or "") == "scene" else "16:9"})
    total = float(d.get("duration") or 0) or 8
    segs = []
    for i, (title, text) in enumerate(split_segments(d.get("final_prompt") or "")):
        segs.append(_segment(title, text, vg.seconds_of(text, min(15, total)), vg.orientation_of(
            (re.search(r"画幅[^\n]*", text) or [aspect])[0]) if re.search(r"画幅", text) else vg.orientation_of(aspect)))
    return {"title": (d.get("title") or "复刻视频").replace("复刻视频：", "").strip()[:60] or "复刻视频",
            "source": source, "aspect": aspect, "slots": slots, "segments": segs}


def _segment(title: str, prompt: str, seconds, orientation: str) -> dict:
    return {"id": uuid.uuid4().hex[:8], "title": title or "片段", "prompt": prompt, "seconds": max(3, min(15, int(seconds or 8))),
            "orientation": "portrait" if orientation == "portrait" else "landscape", "refs": None,
            "status": "idle", "error": "", "videos": [], "current": -1, **_board_fields()}


def _board_fields() -> dict:
    """v4.0.34 故事看板 of a clip + the user's pick of its lead / scene picture (None = automatic)."""
    return {"boards": [], "board": -1, "board_busy": False, "board_error": "", "lead": None, "scene": None,
            "source": None}   # v4.0.38 参考视频 {path, name, bytes, at}: the clip is an Omni video edit of it


# ------------------------------------------------------------------------------------------------ storage

class Studio:
    def __init__(self, root: str, sessions):
        self.root = os.path.join(root, "studio")
        self.sessions = sessions
        os.makedirs(self.root, exist_ok=True)

    def _dir(self, pid: str) -> str:
        if not re.fullmatch(r"[a-f0-9]{10}", pid or ""):
            raise KeyError(pid)
        return os.path.join(self.root, pid)

    def load(self, pid: str) -> dict:
        p = os.path.join(self._dir(pid), "state.json")
        if not os.path.isfile(p):
            raise KeyError(pid)
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
        for s in st["segments"]:   # a job the server lost (restart) is not running any more
            for k, v in _board_fields().items():
                s.setdefault(k, v)
            if s["status"] in ("running", "queued") and f"{pid}:{s['id']}" not in _JOBS:
                s["status"], s["error"] = "failed", "服务器重启，生成被中断，请重新生成"
            if s.get("board_busy") and f"{pid}:{s['id']}:board" not in _JOBS:
                s["board_busy"], s["board_error"] = False, "服务器重启，看板生成被中断"
        for s in st["slots"]:
            if s.get("busy") and f"{pid}:{s['slot']}" not in _JOBS:
                s["busy"], s["error"] = False, "服务器重启，生成被中断"
        return st

    def save(self, st: dict) -> dict:
        st["updated_at"] = time.time()
        d = self._dir(st["id"])
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "state.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(d, "state.json"))
        return st

    def create(self, base: dict) -> dict:
        pid = uuid.uuid4().hex[:10]
        st = {"id": pid, "title": base.get("title") or "视频片段", "source": base.get("source") or "",
              "aspect": base.get("aspect") or "9:16", "slots": base.get("slots") or [],
              "segments": base.get("segments") or [], "log": [], "created_at": time.time()}
        for sub in ("refs", "images", "videos", "boards"):
            os.makedirs(os.path.join(self._dir(pid), sub), exist_ok=True)
        return self.save(st)

    def list(self) -> list:
        out = []
        for pid in sorted(os.listdir(self.root)):
            try:
                st = self.load(pid)
            except (KeyError, OSError, ValueError):
                continue
            out.append({"id": pid, "title": st["title"], "source": st.get("source"), "updated_at": st.get("updated_at"),
                        "slots": len(st["slots"]), "segments": len(st["segments"]),
                        "videos": sum(len(s["videos"]) for s in st["segments"])})
        return sorted(out, key=lambda x: -(x["updated_at"] or 0))

    def write(self, pid: str, sub: str, name: str, data: bytes) -> str:
        p = os.path.join(self._dir(pid), sub, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    # -------------------------------------------------------------------------------------------- jobs

    def cfg(self) -> dict:
        fn = getattr(self.sessions, "_image_cfg", None)
        return (fn() if fn else None) or {}

    def image_cfg(self, st: dict, pick: Optional[dict] = None) -> dict:
        """v4.0.35 the image endpoints with this project's 生图模型 pick first (st.image_pick {ep, model});
        v4.0.36 pick = a slot's or a storyboard's own pick, which wins when it names an endpoint or a model."""
        from agent_runtime import image_edit as ie
        pk = pick if pick and (pick.get("ep") or pick.get("model")) else (st.get("image_pick") or {})
        return ie.pick_chain(self.cfg(), pk.get("ep") or "", (pk.get("model") or "").strip())

    def _log(self, st: dict, **kw) -> None:
        st.setdefault("log", []).append({"at": time.time(), **kw})
        st["log"] = st["log"][-300:]

    async def gen_slot(self, pid: str, slot: str) -> None:
        from agent_runtime import image_edit as ie
        key = f"{pid}:{slot}"
        try:
            async with _sem():
                st = self.load(pid)
                s = _slot(st, slot)
                cfg = self.cfg()
                refs = [open(p, "rb").read() for p in s.get("refs") or [] if os.path.isfile(p)][:3]
                prompt = s["prompt"].strip() or f"{ROLES.get(s['role'], '')}{s['id']}设定参考图"
                if refs:
                    prompt = ref_prompt(s["role"], prompt, len(refs))
                t0 = time.time()
                try:
                    outs, used = await ie.generate_chain(self.image_cfg(st, s.get("image_pick")), prompt, s.get("aspect") or "16:9", 1,
                                                         float(os.environ.get("AIW_IMAGE_EDIT_TIMEOUT", "300")), refs)
                    png = await asyncio.to_thread(ie.to_png, outs[0])
                    path = self.write(pid, "images", f"{_safe(s['slot'])}-{int(time.time())}-{uuid.uuid4().hex[:4]}.png", png)
                    st = self.load(pid)
                    s = _slot(st, slot)
                    s["images"].append({"path": path, "at": time.time(), "model": used.get("model"), "from": "gen"})
                    s["current"], s["error"] = len(s["images"]) - 1, ""
                    self._log(st, kind="image", target=s["slot"], model=used.get("model"), endpoint=used.get("name"),
                              ok=True, ms=int((time.time() - t0) * 1000))
                except Exception as e:  # noqa: BLE001
                    st = self.load(pid)
                    s = _slot(st, slot)
                    s["error"] = str(e)[:400] or type(e).__name__
                    self._log(st, kind="image", target=s["slot"], ok=False, error=s["error"][:200],
                              ms=int((time.time() - t0) * 1000))
                s["busy"] = False
                self.save(st)
        finally:
            _JOBS.pop(key, None)

    async def gen_segment(self, pid: str, sid: str) -> None:
        from agent_runtime import video_gen as vg
        key = f"{pid}:{sid}"
        try:
            async with _lock():
                st = self.load(pid)
                g = _seg(st, sid)
                g["status"], g["started_at"] = "running", time.time()
                self.save(st)
                vcfg = (self.cfg() or {}).get("video")
                t0 = time.time()
                model = ""
                try:
                    if not vcfg:
                        raise vg.VideoGenError("没有配置生视频接口（设置 → 模型 → 生视频接口）")
                    chosen = refs_for(st, g)
                    srcv = _source(g)
                    extra = {}
                    if srcv:   # v4.0.38 参考视频: Omni video edit, the board is not sent
                        chosen = [k for k in chosen if k != vg.BOARD]
                        model = vg.edit_model_for(vcfg["model"], g["orientation"]) or ""
                        if not model:
                            raise vg.VideoGenError(f"参考视频只支持 Omni 模型，当前生视频接口是 {vcfg['model']}")
                        extra["video"] = open(srcv, "rb").read()
                    pics = [open(_pic(st, g, s), "rb").read() for s in chosen]
                    prompt = vg.bind_prompt(g["prompt"], st["slots"], chosen)
                    if srcv:
                        prompt = edit_prompt(prompt, len(pics))
                    else:
                        model = vg.model_for(vcfg["model"], g["seconds"], g["orientation"], len(pics))
                    raw, src = await vg.generate(vcfg["base_url"], vcfg["key"], model, prompt, pics,
                                                 float(os.environ.get("AIW_VIDEOGEN_TIMEOUT", "900")), vcfg.get("proxy") or None,
                                                 **extra)
                    path = self.write(pid, "videos", f"{_safe(g['title'])}-{int(time.time())}.mp4", raw)
                    st = self.load(pid)
                    g = _seg(st, sid)
                    secs = _clip_seconds(g)
                    g["videos"].append({"path": path, "at": time.time(), "model": model, "seconds": secs,
                                        "refs": chosen, "bytes": len(raw), "edit": bool(srcv)})
                    g["current"], g["status"], g["error"] = len(g["videos"]) - 1, "done", ""
                    self._log(st, kind="video", target=g["title"], model=model, endpoint=vcfg.get("name"),
                              seconds=secs, credits=vg.flow_credits(model, secs), ok=True,
                              ms=int((time.time() - t0) * 1000))
                except Exception as e:  # noqa: BLE001
                    st = self.load(pid)
                    g = _seg(st, sid)
                    g["status"], g["error"] = "failed", str(e)[:500] or type(e).__name__
                    self._log(st, kind="video", target=g["title"], model=model, seconds=g["seconds"], ok=False,
                              error=g["error"][:200], ms=int((time.time() - t0) * 1000))
                self.save(st)
                await asyncio.sleep(float(os.environ.get("AIW_VIDEOGEN_GAP", "20")))   # space clips out (Google 风控)
        finally:
            _JOBS.pop(key, None)


    async def gen_board(self, pid: str, sid: str) -> None:
        """v4.0.34: the clip's 故事看板 from every slot picture it uses (lead first), by the image model."""
        from agent_runtime import image_edit as ie, video_gen as vg
        key = f"{pid}:{sid}:board"
        try:
            async with _sem():
                st = self.load(pid)
                g = _seg(st, sid)
                have = {s["slot"] for s in st["slots"] if _cur(s)}
                sent = vg.board_inputs(g["prompt"], st["slots"], have, g.get("lead"), g.get("scene"),
                                       int(os.environ.get("AIW_BOARD_MAX_REFS", "6")))
                refs = [open(_cur(_slot(st, k)), "rb").read() for k in sent]
                prompt = vg.board_prompt(g["prompt"], st["slots"], sent, g["seconds"], g["orientation"], g.get("board_title") or "")
                t0 = time.time()
                try:
                    outs, used = await ie.generate_chain(self.image_cfg(st, g.get("board_pick")), prompt, "16:9", 1,
                                                         float(os.environ.get("AIW_IMAGE_EDIT_TIMEOUT", "300")), refs)
                    png = await asyncio.to_thread(ie.to_png, outs[0])
                    path = self.write(pid, "boards", f"{_safe(g['title'])}-{int(time.time())}-{uuid.uuid4().hex[:4]}.png", png)
                    st = self.load(pid)
                    g = _seg(st, sid)
                    g["boards"].append({"path": path, "at": time.time(), "model": used.get("model"), "from": "gen",
                                        "refs": sent, "pics": [_cur(_slot(st, k)) for k in sent]})
                    g["board"], g["board_error"] = len(g["boards"]) - 1, ""
                    self._log(st, kind="image", target=g["title"] + " 看板", model=used.get("model"),
                              endpoint=used.get("name"), ok=True, ms=int((time.time() - t0) * 1000))
                except Exception as e:  # noqa: BLE001
                    st = self.load(pid)
                    g = _seg(st, sid)
                    g["board_error"] = str(e)[:400] or type(e).__name__
                    self._log(st, kind="image", target=g["title"] + " 看板", ok=False, error=g["board_error"][:200],
                              ms=int((time.time() - t0) * 1000))
                g["board_busy"] = False
                self.save(st)
        finally:
            _JOBS.pop(key, None)


def _safe(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff-]+", "_", s or "x")[:40]


def _slot(st: dict, slot: str) -> dict:
    s = next((x for x in st["slots"] if x["slot"] == slot), None)
    if not s:
        raise KeyError(slot)
    return s


def _seg(st: dict, sid: str) -> dict:
    g = next((x for x in st["segments"] if x["id"] == sid), None)
    if not g:
        raise KeyError(sid)
    return g


def _cur(s: dict) -> Optional[str]:
    i = s.get("current", -1)
    if 0 <= i < len(s.get("images") or []) and os.path.isfile(s["images"][i]["path"]):
        return s["images"][i]["path"]
    return None


def _board_cur(g: dict) -> Optional[str]:
    i = g.get("board", -1)
    b = g.get("boards") or []
    if 0 <= i < len(b) and os.path.isfile(b[i]["path"]):
        return b[i]["path"]
    return None


def _source(g: dict) -> Optional[str]:
    src = g.get("source") or {}
    p = src.get("path") if isinstance(src, dict) else None
    return p if p and os.path.isfile(p) else None


def _clip_seconds(g: dict) -> int:
    """A clip's length: a 参考视频 edit gives at most 10 s."""
    from agent_runtime import video_gen as vg
    s = int(g.get("seconds") or 8)
    return min(s, vg.EDIT_MAX_SECONDS) if _source(g) else s


def edit_prompt(prompt: str, n: int) -> str:
    """v4.0.38 the words for an Omni video edit: keep the uploaded clip's motion, camera and timing, swap who is in it."""
    who = (f"把视频里的人物按上面的对应关系换成参考图里的人物（共 {n} 张参考图），脸、发型、服装以参考图为准；"
           if n else "按下面的要求修改视频；")
    return ("【视频编辑】以上传的视频为底：" + who + "人物的动作、走位、表情节奏，镜头的景别、运镜和剪辑节奏都保持和原视频一致，"
            "不要新增或删掉人物。\n" + prompt)


def _pic(st: dict, g: dict, key: str) -> Optional[str]:
    from agent_runtime import video_gen as vg
    return _board_cur(g) if key == vg.BOARD else _cur(_slot(st, key))


def refs_for(st: dict, g: dict) -> list[str]:
    """What goes with this clip, in order: the user's pick (g.refs, may hold 看板), else with a 故事看板 the lead + the
    scene + the board (v4.0.34), else the slots pick_refs() chooses."""
    from agent_runtime import video_gen as vg
    have = {s["slot"] for s in st["slots"] if _cur(s)}
    board = bool(_board_cur(g))
    if g.get("refs") is not None:
        return [s for s in g["refs"] if s in have or (s == vg.BOARD and board)][:vg.MAX_REFS]
    if board:
        return vg.board_refs(g["prompt"], st["slots"], have, g.get("lead"), g.get("scene"))
    return vg.pick_refs(g["prompt"], st["slots"], have)


def view(st: dict) -> dict:
    """The state plus what the page needs: which slots each clip uses / will send, and what is missing."""
    from agent_runtime import video_gen as vg
    out = json.loads(json.dumps(st))
    for s in out["slots"]:
        s["role_name"] = ROLES.get(s["role"], s["role"])
        s["image"] = _cur(s)
        s["busy"] = bool(s.get("busy"))
    for g in out["segments"]:
        used = vg.slots_in(g["prompt"])
        send = refs_for(st, g)
        g["uses"], g["send"] = used, send
        g["missing"] = [u for u in used if u not in send]
        g["model"] = ""
        g["board_image"] = _board_cur(g)
        g["board_busy"] = bool(g.get("board_busy"))
        g["source_video"] = _source(g)
        g["edit"] = bool(g["source_video"])
        if g["edit"]:   # the board is not sent with a 参考视频
            g["send"] = [k for k in send if k != vg.BOARD]
        g["with_pic"] = [u for u in used if u in {s["slot"] for s in st["slots"] if _cur(s)}]
        # v4.0.36 the three fixed places: 1 lead, 2 scene, 3 storyboard (drawn from 1 + 2)
        ld, sc = vg.plan_slots(g["prompt"], st["slots"], g.get("lead"), g.get("scene"))
        g["plan_lead"], g["plan_scene"] = ld, sc
        need = [(k, n) for k, n in ((ld, "主角图（第 1 张）"), (sc, "场景图（第 2 张）")) if k]
        g["board_needs"] = [n for k, n in need if not _cur(_slot(st, k))] if ld else ["主角（提示词里没有用到主角）"]
        b = (g.get("boards") or [])[g["board"]] if 0 <= g.get("board", -1) < len(g.get("boards") or []) else None
        now = {k: _cur(_slot(st, k)) for k in (ld, sc) if k}
        g["board_stale"] = bool(b and b.get("from") == "gen" and any(
            k in (b.get("refs") or []) and (b.get("pics") or [None] * 9)[(b.get("refs") or []).index(k)] != p
            for k, p in now.items()))
    vcfg = None
    return {**out, "video_ready": vcfg, "max_refs": vg.MAX_REFS}


def _data(b64: str) -> bytes:
    raw = base64.b64decode(re.sub(r"^data:[^,]*,", "", b64 or ""))
    if not raw or len(raw) > MAX_REF_UPLOAD:
        raise ValueError("图片为空或超过 15MB")
    from PIL import Image
    import io
    Image.open(io.BytesIO(raw)).verify()
    return raw


# ------------------------------------------------------------------------------------------------ routes

def mount(app, settings, sessions, auth) -> Studio:
    from fastapi import Depends, HTTPException
    studio = Studio(settings.artifacts_dir, sessions)
    dep = [Depends(auth)]
    art = os.path.realpath(settings.artifacts_dir)

    def get(pid: str) -> dict:
        try:
            return studio.load(pid)
        except KeyError:
            raise HTTPException(404, "没有这个工作台")

    def full(st: dict) -> dict:
        v = view(st)
        c = studio.cfg() or {}
        vc = c.get("video")
        v["video_ready"] = {"model": vc["model"], "endpoint": vc.get("name")} if vc else None
        v["image_ready"] = [p.get("model") for p in (studio.image_cfg(st).get("chain") or [])]
        v["image_eps"] = [{"id": p.get("id") or p.get("name"), "name": p.get("name"), "model": p.get("model")}
                          for p in (c.get("chain") or [])]
        v["image_pick"] = st.get("image_pick") or {}
        for g in v["segments"]:
            if vc:
                from agent_runtime import video_gen as vg
                if g.get("edit"):
                    g["model"] = vg.edit_model_for(vc["model"], g["orientation"]) or ""
                    secs = min(int(g["seconds"]), vg.EDIT_MAX_SECONDS)
                    g["credits"] = vg.flow_credits(g["model"], secs) if g["model"] else None
                else:
                    g["model"] = vg.model_for(vc["model"], g["seconds"], g["orientation"], len(g["send"]))
                    g["credits"] = vg.flow_credits(g["model"], g["seconds"])
        lg = [x for x in v.get("log") or [] if x.get("kind") == "video" and x.get("ok")]
        v["credits_used"] = sum(x.get("credits") or 0 for x in lg)
        v["credits_unknown"] = sum(1 for x in lg if x.get("credits") is None)
        return v

    @app.get("/api/studio", dependencies=dep)
    async def studio_list():
        return {"projects": studio.list()}

    @app.post("/api/studio", dependencies=dep)
    async def studio_new(body: dict):
        """{source: an artifact path of 复刻_<名>.json / .md} or {title, aspect} for an empty project."""
        src = str((body or {}).get("source") or "").strip()
        if src:
            real = os.path.realpath(src)
            if not real.startswith(art + os.sep) or not os.path.isfile(real):
                raise HTTPException(404, "找不到这个文件")
            for p in studio.list():   # the same deliverable opens the same project
                if p.get("source") == real:
                    return full(studio.load(p["id"]))
            text = open(real, encoding="utf-8", errors="ignore").read()
            if real.lower().endswith(".json"):
                try:
                    d = json.loads(text)
                except ValueError:
                    raise HTTPException(400, "JSON 读不了")
            else:
                sib = os.path.splitext(real)[0] + ".json"
                if os.path.isfile(sib):
                    d = json.loads(open(sib, encoding="utf-8").read())
                else:
                    mod = _remake_module()
                    if not mod:
                        raise HTTPException(400, "缺少 remake.py，请打开复刻的 .json 文件")
                    d = mod.to_json(text)
            base = project_from_deliverable(d, real)
            if not base["slots"] and not base["segments"]:
                raise HTTPException(400, "这个文件里没有槽位和视频提示词")
            return full(studio.create(base))
        title = str((body or {}).get("title") or "视频片段").strip()[:60]
        aspect = str((body or {}).get("aspect") or "9:16").strip()
        return full(studio.create({"title": title, "aspect": aspect}))

    @app.get("/api/studio/{pid}", dependencies=dep)
    async def studio_get(pid: str):
        return full(get(pid))

    @app.patch("/api/studio/{pid}", dependencies=dep)
    async def studio_patch(pid: str, body: dict):
        st = get(pid)
        if body.get("title"):
            st["title"] = str(body["title"]).strip()[:60]
        if "image_pick" in body:   # v4.0.35 {ep, model}: which image endpoint / model this project draws with
            pk = body["image_pick"] or {}
            st["image_pick"] = {"ep": str(pk.get("ep") or "")[:40], "model": str(pk.get("model") or "").strip()[:80]}
        return full(studio.save(st))

    @app.delete("/api/studio/{pid}", dependencies=dep)
    async def studio_del(pid: str):
        import shutil
        get(pid)
        shutil.rmtree(studio._dir(pid), ignore_errors=True)
        return {"ok": True}

    # ---- slots
    @app.post("/api/studio/{pid}/slots", dependencies=dep)
    async def slot_add(pid: str, body: dict):
        st = get(pid)
        n = max([int(re.sub(r"\D", "", s["slot"]) or 0) for s in st["slots"]] + [0]) + 1
        role = body.get("role") if body.get("role") in ROLES else "lead"
        st["slots"].append({"slot": f"@图片{n}", "id": str(body.get("id") or f"{ROLES[role]}{n}").strip()[:30],
                            "desc": str(body.get("desc") or "")[:200], "role": role,
                            "prompt": str(body.get("prompt") or ""), "refs": [], "images": [], "current": -1,
                            "aspect": body.get("aspect") or (st["aspect"] if role == "scene" else "16:9")})
        return full(studio.save(st))

    @app.patch("/api/studio/{pid}/slots/{slot}", dependencies=dep)
    async def slot_patch(pid: str, slot: str, body: dict):
        st = get(pid)
        s = _slot_or_404(st, slot)
        for k in ("prompt", "id", "desc", "aspect"):
            if k in body:
                s[k] = str(body[k] or "")
        if body.get("role") in ROLES:
            s["role"] = body["role"]
        if "current" in body:
            i = int(body["current"])
            if not -1 <= i < len(s["images"]):
                raise HTTPException(400, "没有这张图")
            s["current"] = i
        if "image_pick" in body:   # v4.0.36 this slot's own 生图模型
            pk = body["image_pick"] or {}
            s["image_pick"] = {"ep": str(pk.get("ep") or "")[:40], "model": str(pk.get("model") or "").strip()[:80]}
        if "drop_ref" in body:
            i = int(body["drop_ref"])
            if 0 <= i < len(s["refs"]):
                s["refs"].pop(i)
        return full(studio.save(st))

    @app.delete("/api/studio/{pid}/slots/{slot}", dependencies=dep)
    async def slot_del(pid: str, slot: str):
        st = get(pid)
        _slot_or_404(st, slot)
        st["slots"] = [s for s in st["slots"] if s["slot"] != slot]
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/slots/{slot}/refs", dependencies=dep)
    async def slot_ref(pid: str, slot: str, body: dict):
        """{data: a data URL}: a reference picture for generating this slot (max 3)."""
        st = get(pid)
        s = _slot_or_404(st, slot)
        if len(s["refs"]) >= 3:
            raise HTTPException(400, "每个槽位最多 3 张参考图")
        try:
            raw = _data(body.get("data"))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"不是图片：{e}")
        s["refs"].append(studio.write(pid, "refs", f"{_safe(slot)}-{uuid.uuid4().hex[:6]}.png", raw))
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/slots/{slot}/image", dependencies=dep)
    async def slot_image(pid: str, slot: str, body: dict):
        """{data}: use the user's own picture for this slot (no generation)."""
        st = get(pid)
        s = _slot_or_404(st, slot)
        try:
            raw = _data(body.get("data"))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"不是图片：{e}")
        s["images"].append({"path": studio.write(pid, "images", f"{_safe(slot)}-up-{int(time.time())}.png", raw),
                            "at": time.time(), "model": "", "from": "upload"})
        s["current"] = len(s["images"]) - 1
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/slots/{slot}/generate", dependencies=dep)
    async def slot_gen(pid: str, slot: str, body: dict | None = None):
        st = get(pid)
        s = _slot_or_404(st, slot)
        if not (studio.cfg() or {}).get("chain"):
            raise HTTPException(400, "没有配置生图接口（设置 → 模型 → 生图接口）")
        if (body or {}).get("prompt") is not None:
            s["prompt"] = str(body["prompt"])
        key = f"{pid}:{slot}"
        if key in _JOBS:
            return full(st)
        s["busy"], s["error"] = True, ""
        studio.save(st)
        _JOBS[key] = asyncio.create_task(studio.gen_slot(pid, slot))
        return full(st)

    # ---- segments
    @app.post("/api/studio/{pid}/segments", dependencies=dep)
    async def seg_add(pid: str, body: dict):
        from agent_runtime import video_gen as vg
        st = get(pid)
        text = str(body.get("prompt") or "")
        st["segments"].append(_segment(str(body.get("title") or f"片段 {len(st['segments']) + 1}")[:40], text,
                                       body.get("seconds") or vg.seconds_of(text, 10),
                                       body.get("orientation") or vg.orientation_of(st["aspect"])))
        return full(studio.save(st))

    @app.patch("/api/studio/{pid}/segments/{sid}", dependencies=dep)
    async def seg_patch(pid: str, sid: str, body: dict):
        from agent_runtime import video_gen as vg
        st = get(pid)
        g = _seg_or_404(st, sid)
        if "prompt" in body:
            g["prompt"] = str(body["prompt"] or "")
        if "title" in body:
            g["title"] = str(body["title"] or "片段")[:40]
        if "seconds" in body:
            g["seconds"] = max(3, min(15, int(body["seconds"] or 8)))
        if body.get("orientation") in ("landscape", "portrait"):
            g["orientation"] = body["orientation"]
        if "refs" in body:
            r = body["refs"]
            g["refs"] = None if r is None else [str(x) for x in r][:vg.MAX_REFS]
        if "current" in body:
            i = int(body["current"])
            if 0 <= i < len(g["videos"]):
                g["current"] = i
        if "board" in body:
            i = int(body["board"])
            if -1 <= i < len(g["boards"]):
                g["board"] = i
        for k in ("lead", "scene"):
            if k in body:
                g[k] = str(body[k]) if body[k] else None
        if "board_pick" in body:   # v4.0.36 the storyboard's own 生图模型
            pk = body["board_pick"] or {}
            g["board_pick"] = {"ep": str(pk.get("ep") or "")[:40], "model": str(pk.get("model") or "").strip()[:80]}
        if "board_title" in body:
            g["board_title"] = str(body["board_title"] or "")[:30]
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/segments/{sid}/board/generate", dependencies=dep)
    async def board_gen(pid: str, sid: str, body: dict | None = None):
        """v4.0.34: make this clip's 故事看板 with the image model."""
        st = get(pid)
        g = _seg_or_404(st, sid)
        if not (studio.cfg() or {}).get("chain"):
            raise HTTPException(400, "没有配置生图接口（设置 → 模型 → 生图接口）")
        if (body or {}).get("prompt") is not None:
            g["prompt"] = str(body["prompt"])
        if not g["prompt"].strip():
            raise HTTPException(400, "这一段还没有提示词")
        need = view(st)["segments"][st["segments"].index(g)]["board_needs"]
        if need:
            raise HTTPException(400, "先生成" + "和".join(need) + "，故事看板要用它们画")
        key = f"{pid}:{sid}:board"
        if key not in _JOBS:
            g["board_busy"], g["board_error"] = True, ""
            studio.save(st)
            _JOBS[key] = asyncio.create_task(studio.gen_board(pid, sid))
        return full(st)

    @app.post("/api/studio/{pid}/segments/{sid}/board", dependencies=dep)
    async def board_upload(pid: str, sid: str, body: dict):
        """{data}: the user's own storyboard picture for this clip."""
        st = get(pid)
        g = _seg_or_404(st, sid)
        try:
            raw = _data(body.get("data"))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"不是图片：{e}")
        g["boards"].append({"path": studio.write(pid, "boards", f"{_safe(g['title'])}-up-{int(time.time())}.png", raw),
                            "at": time.time(), "model": "", "from": "upload"})
        g["board"], g["board_error"] = len(g["boards"]) - 1, ""
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/segments/{sid}/source", dependencies=dep)
    async def source_upload(pid: str, sid: str, body: dict):
        """v4.0.38 {data, name}: the 参考视频 for this clip (mp4 / mov / webm). The clip then goes to Omni video edit."""
        st = get(pid)
        g = _seg_or_404(st, sid)
        try:
            raw = base64.b64decode(re.sub(r"^data:[^,]*,", "", str(body.get("data") or "")))
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "不是视频")
        if not raw:
            raise HTTPException(400, "视频是空的")
        if len(raw) > MAX_SOURCE_VIDEO:
            raise HTTPException(400, f"视频超过 {MAX_SOURCE_VIDEO // 1024 // 1024}MB")
        if raw[4:8] != b"ftyp" and raw[:4] != b"\x1a\x45\xdf\xa3":
            raise HTTPException(400, "只支持 mp4 / mov / webm 视频")
        ext = ".webm" if raw[:4] == b"\x1a\x45\xdf\xa3" else ".mov" if raw[4:12] == b"ftypqt  " else ".mp4"
        old = _source(g)
        name = str(body.get("name") or "参考视频")[:80]
        g["source"] = {"path": studio.write(pid, "sources", f"{_safe(g['title'])}-{int(time.time())}{ext}", raw),
                       "name": name, "bytes": len(raw), "at": time.time()}
        if old and old != g["source"]["path"]:
            try:
                os.remove(old)
            except OSError:
                pass
        return full(studio.save(st))

    @app.delete("/api/studio/{pid}/segments/{sid}/source", dependencies=dep)
    async def source_del(pid: str, sid: str):
        st = get(pid)
        g = _seg_or_404(st, sid)
        old = _source(g)
        g["source"] = None
        if old:
            try:
                os.remove(old)
            except OSError:
                pass
        return full(studio.save(st))

    @app.delete("/api/studio/{pid}/segments/{sid}", dependencies=dep)
    async def seg_del(pid: str, sid: str):
        st = get(pid)
        _seg_or_404(st, sid)
        st["segments"] = [g for g in st["segments"] if g["id"] != sid]
        return full(studio.save(st))

    @app.post("/api/studio/{pid}/segments/{sid}/generate", dependencies=dep)
    async def seg_gen(pid: str, sid: str):
        st = get(pid)
        g = _seg_or_404(st, sid)
        if not (studio.cfg() or {}).get("video"):
            raise HTTPException(400, "没有配置生视频接口（设置 → 模型 → 生视频接口）")
        if not g["prompt"].strip():
            raise HTTPException(400, "这一段还没有提示词")
        key = f"{pid}:{sid}"
        if key not in _JOBS:
            g["status"], g["error"] = ("queued" if _lock().locked() else "running"), ""
            studio.save(st)
            _JOBS[key] = asyncio.create_task(studio.gen_segment(pid, sid))
        return full(st)

    def _slot_or_404(st, slot):
        try:
            return _slot(st, slot)
        except KeyError:
            raise HTTPException(404, "没有这个槽位")

    def _seg_or_404(st, sid):
        try:
            return _seg(st, sid)
        except KeyError:
            raise HTTPException(404, "没有这个片段")

    app.state.studio = studio
    return studio
