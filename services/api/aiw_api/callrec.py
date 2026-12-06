"""v4.0.24 通话录音转文字 (call recordings -> transcript + summary + to-dos, audio archived to the user's Google Drive).
v4.0.25 (callrec-reuse): no own Google connection / OAuth client / redirect any more - the Drive upload uses the token of
the existing 设置 › 连接器「Google 云端硬盘」connector (the native Google connection whose services include "gdrive";
requested scopes drive.readonly + drive.file, see oauth/providers.py), refreshed by Connections.access_token like every
connector. A grant without drive or drive.file (read-only) is reported as "需要在 设置 › 连接器 重新授权", never fixed
with a second connection. The transcription model is no longer a setting of this page: it comes from 设置 › 模型
(asr_choice: the 通话模型 omni_model when it can transcribe over HTTP, else the main model's provider + qwen3.8-omni-flash,
 audio sent as an input_audio part; no fallback to another model - a failed call = transcription failed, audio kept).

The recorder is TrollRecorder (巨魔录音机, wiki.qaq.trapp) on the iPhone; aiw does not record anything itself. The iOS app
(CallRecorder.swift) watches TrollRecorder's folder, and for every finished recording (size stable, no call going on):

  1. POST /api/callrec/check {md5, size, name, ...}         -> {id?, need_audio, delete_ok, ...}
  2. POST /api/callrec/upload?md5=&size=&name=&…  (body = the audio file, only when need_audio)
       The server checks the bytes it got against md5/size, keeps them in a temp file, and in the background:
         a. transcribes them (ASR model over the OpenAI-compatible API: chat/completions input_audio, or
            /audio/transcriptions for whisper-style models; ffmpeg cuts long calls into segments)
         b. summarises the transcript + extracts to-dos (the MAIN model, models.model, JSON answer)
         c. uploads the ORIGINAL bytes to Google Drive「aiw 通话录音/YYYY-MM」(the 连接器「Google 云端硬盘」token) and
            reads back size + md5Checksum
       and ALWAYS removes the temp audio when the run ends (success or not): audio is never kept on the server.
  3. GET /api/callrec/items/{id}/status  -> delete_ok is true only when
         transcript saved  AND  summary saved  AND  Drive size == local size AND Drive md5 == local md5
     The phone checks the Drive size/md5 against ITS OWN file again, re-reads the file, and only then deletes it, and
     reports POST /api/callrec/items/{id}/deleted. Anything missing (summary failed, Drive failed, md5 mismatch) =
     the phone keeps the file and tries again later. A summary that failed is retried from the saved transcript
     (no audio needed); a missing transcript / Drive copy asks the phone for the audio again (need_audio).

Privacy: transcripts, summaries, phone numbers and audio never go to the log (only record ids, sizes, error types).
The Google token is the 连接器「Google 云端硬盘」one (oauth/connections.py, stored encrypted in the SecretBox); this module
only reads it through Connections.access_token (which refreshes it under the connection's lock).

Endpoints (all behind the API token)
  GET    /api/callrec/settings            Drive connector state, transcription / summary model in use, device reports
  PUT    /api/callrec/settings            {segment_seconds?}
  POST   /api/callrec/check
  POST   /api/callrec/upload
  GET    /api/callrec/items?q=&limit=&offset=
  GET    /api/callrec/items/{id}
  GET    /api/callrec/items/{id}/status
  POST   /api/callrec/items/{id}/deleted  {md5, size}
  POST   /api/callrec/items/{id}/retry    re-run the steps that need no audio (summary)
  DELETE /api/callrec/items/{id}          remove the record from aiw (the Drive file stays)
  POST   /api/callrec/device              the phone's self-check (directory probe, watchdog, recent runs)
  POST   /api/callrec/test_asr            v4.0.26 测试转写: 1 s of built-in silence -> upstream status + error

v4.0.26 (callrec-500): an HTTP error from the transcription API keeps the gateway's error code / message (scrubbed of
keys and Base64, <= 200 chars) in the failure reason and one log line; 400 / 422 / 500 are retried with a leaner body
(no reasoning_effort / stream_options, then stream=false) and the variant that works is remembered (kv
callrec_asr_variant). A failed transcription backs off per file (md5): 10 min, 30 min, 2 h, then every 6 h -
/api/callrec/check answers need_audio=false until then unless the phone sends force=true (「立即处理一次」).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import httpx
from fastapi import Body, Depends, HTTPException, Request

log = logging.getLogger("aiw.callrec")

LEGACY_CID = "google_callrec"   # v4.0.24's own connection: removed at start-up (record + secrets, no revoke)
DRIVE_SERVICE = "gdrive"        # the 连接器「Google 云端硬盘」service on the native Google connection
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive"
SCOPE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPE_RO = "https://www.googleapis.com/auth/drive.readonly"
ROOT_FOLDER = "aiw 通话录音"
FOLDER_MARK = "callrec_folder"  # appProperties aiw=callrec_folder: folders aiw created (drive.file can write into them)
SETTINGS_KEY = "callrec_settings"
FOLDERS_KEY = "callrec_drive_folders_v2"
DEVICE_KEY = "callrec_devices"
AUDIO_EXT = {"m4a", "caf", "wav", "aac", "mp3", "amr", "flac", "ogg", "opus", "webm"}
DEFAULT_ASR = "qwen3.8-omni-flash"   # Qwen-Omni, text output; Qwen3.8-Max takes no audio
# Bailian Qwen-Omni (help.aliyun.com/en/model-studio/qwen-omni): a Base64 input_audio string must be < 10 MB; audio
# formats AMR / WAV / 3GP / AAC / MP3 (m4a / caf are not listed -> ffmpeg converts); qwen3.8-omni-flash takes up to 3 h of
# audio; stream=True (Qwen3.5-Omni / Qwen3-Omni-Flash reject non-streaming; every 3.8 example streams); thinking is on by
# default (reasoning_effort xhigh) -> reasoning_effort "none" for a plain transcript.
MAX_B64 = 10 * 1024 * 1024
OMNI_FORMATS = {"wav": "audio/wav", "mp3": "audio/mpeg", "aac": "audio/aac", "amr": "audio/amr", "3gp": "audio/3gpp"}
WAV_SEG_MAX = 200   # 16 kHz mono s16 wav = 32 kB/s -> 200 s ≈ 6.4 MB ≈ 8.5 MB Base64 (< 10 MB)
TRANSCRIBE_PROMPT = ("请把这段通话录音逐字转写成文字：只输出原话，不要总结、不要改写、不要加任何评论或说明；"
                     "中文就输出中文原话（保留口语、语气词），其他语言照原语言写出；"
                     "如果能区分不同说话人，每句话前标注「说话人A：」「说话人B：」；没有人说话就什么都不输出。")
MAX_MB = float(os.environ.get("AIW_CALLREC_MAX_MB", "500"))
# v4.0.26 (callrec-500): when the gateway answers 400 / 422 / 500 the same audio is sent again with a leaner body
# (some OpenAI-compatible gateways reject reasoning_effort / stream_options, or non-streaming only); the variant that
# worked is remembered per (base, model) so the next call starts with it. Never another model, never deleting audio.
ASR_VARIANTS = ("full", "lean", "lean_nostream")   # full = 4.0.25 body; lean = no reasoning_effort / stream_options;
                                                   # lean_nostream = lean + stream=false
ASR_RETRY_STATUS = (400, 422, 500)
VARIANT_KEY = "callrec_asr_variant"
# a transcription that failed: the next try for that file (md5) after 10 min, 30 min, 2 h, then every 6 h; the phone's
# 「立即处理一次」sends force=true and skips the wait
BACKOFF = (600, 1800, 7200, 21600)


def backoff_seconds(fails: int) -> int:
    """fails = failed transcriptions so far (>= 1) -> seconds until the next try."""
    return BACKOFF[max(0, min(int(fails or 1), len(BACKOFF)) - 1)]


_SECRET_RES = (
    re.compile(r"data:[\w/+.\-]*;base64,[A-Za-z0-9+/=_\-]*", re.I),          # a data URI (audio)
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-~+/=]{6,}"),                         # an Authorization value
    re.compile(r"\b(?:sk|ak|key|api[_-]?key)[-_][A-Za-z0-9._\-]{8,}", re.I),       # sk-xxx style keys
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|authorization|token|secret)([\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"[A-Za-z0-9+/=_\-]{40,}"),                                      # long base64 / hex runs (audio, keys)
)


def scrub(s: str, limit: int = 200) -> str:
    """Upstream error text made safe to show and log: no keys, no Base64 / audio, one line, <= limit chars."""
    s = str(s or "")
    s = _SECRET_RES[0].sub("data:…", s)
    s = _SECRET_RES[1].sub("Bearer ***", s)
    s = _SECRET_RES[2].sub("***", s)
    s = _SECRET_RES[3].sub(lambda m: m.group(1) + m.group(2) + "***", s)
    s = _SECRET_RES[4].sub("…", s)
    s = re.sub(r"<[^>]{0,200}>", " ", s)      # an HTML error page
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


def error_detail(raw: Any) -> dict:
    """{code, message} from an upstream error body: OpenAI style {"error": {"message", "code", "type"}}, DashScope
    native {"code", "message", "request_id"}, {"error": "text"}, {"detail": ...}, or plain text / HTML. Scrubbed."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw[:20000]).decode("utf-8", "replace")
    j: Any = None
    if isinstance(raw, (dict, list)):
        j = raw
    else:
        t = str(raw or "").strip()
        if t.startswith("data:") and "{" in t:      # an SSE error event
            t = t[t.index("{"):]
        with contextlib.suppress(ValueError):
            j = json.loads(t)
        if j is None:
            return {"code": "", "message": scrub(t)}
    if isinstance(j, list):
        j = j[0] if j and isinstance(j[0], dict) else {"message": json.dumps(j, ensure_ascii=False)}
    if not isinstance(j, dict):
        return {"code": "", "message": scrub(str(j))}
    e = j.get("error")
    code, msg = "", ""
    if isinstance(e, dict):
        code = e.get("code") or e.get("type") or ""
        msg = e.get("message") or e.get("msg") or ""
        if not msg and isinstance(e.get("metadata"), dict):
            msg = str(e["metadata"].get("raw") or "")
    elif isinstance(e, str):
        msg = e
    if not msg:
        msg = j.get("message") or j.get("msg") or j.get("detail") or j.get("error_msg") or ""
        if not isinstance(msg, str):
            msg = json.dumps(msg, ensure_ascii=False)
    if not code:
        code = j.get("code") or j.get("error_code") or ""
    return {"code": scrub(str(code), 60), "message": scrub(msg)}


class AsrHTTPError(RuntimeError):
    """The transcription API answered with an HTTP error (str() is safe to show: status + scrubbed code / message)."""

    def __init__(self, status: int, code: str = "", message: str = "", variant: str = ""):
        self.status, self.code, self.message, self.variant = int(status), code or "", message or "", variant
        tail = "：" + " ".join(x for x in (self.code, self.message) if x) if (self.code or self.message) else ""
        super().__init__(f"转写接口返回 {self.status}{tail}")


def silence_wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """A short 16 kHz mono s16 silent wav (the 测试转写 sample; no recording involved)."""
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
TRANSPORT: Optional[httpx.AsyncBaseTransport] = None   # tests: httpx.MockTransport for Drive + ASR

SCHEMA = """CREATE TABLE IF NOT EXISTS call_records (id TEXT PRIMARY KEY, md5 TEXT UNIQUE, size INTEGER, file_name TEXT,
  device_id TEXT, recorded_at REAL, duration REAL, counterpart TEXT, app TEXT, direction TEXT, meta TEXT,
  transcript TEXT, summary TEXT, todos TEXT, transcript_ok INTEGER DEFAULT 0, summary_ok INTEGER DEFAULT 0,
  drive_ok INTEGER DEFAULT 0, drive_file_id TEXT, drive_size INTEGER, drive_md5 TEXT, drive_link TEXT, drive_folder TEXT,
  status TEXT, error TEXT, attempts INTEGER DEFAULT 0, local_deleted_at REAL, created_at REAL, updated_at REAL)"""

SUMMARY_SYSTEM = (
    "你是通话记录助理。下面是一通电话（或微信/FaceTime 语音）的转写文字，可能有识别错误，说话人可能没有标注。"
    "只根据转写内容，输出一个 JSON 对象，不要输出别的：\n"
    '{"summary": "3~6 句话的中文摘要：谁、谈了什么、结论", "todos": ["待办事项，动词开头，含时间/对象，没有就空数组"], '
    '"counterpart": "对方的称呼或名字（转写里能听出来才填，否则空字符串）", "topic": "一句话主题，不超过 20 字"}'
)


class StepFail(RuntimeError):
    """One pipeline step failed; the message is safe to show (no transcript, no numbers)."""


# ------------------------------------------------------------------------------------------------ helpers
def _now() -> float:
    return time.time()


def md5_file(path: str) -> str:
    h = hashlib.md5()  # noqa: S324 - Drive reports md5Checksum; this is an integrity check, not security
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_md5(s: Any) -> str:
    s = str(s or "").strip().lower()
    return s if re.fullmatch(r"[0-9a-f]{32}", s) else ""


def ext_of(name: str) -> str:
    return (os.path.splitext(name or "")[1][1:] or "").lower()


def guess_meta(name: str, meta: Optional[dict] = None) -> dict:
    """Counterpart / app / direction from what the phone sent (call history match, TrollRecorder sidecar) or else the
    file name. Never logged."""
    meta = meta if isinstance(meta, dict) else {}
    base = os.path.splitext(os.path.basename(name or ""))[0]
    out = {"counterpart": "", "app": "", "direction": ""}
    for k in ("counterpart", "name", "contact", "remark", "display_name", "number", "address", "handle"):
        v = str(meta.get(k) or "").strip()
        if v:
            out["counterpart"] = v[:80]
            break
    app = str(meta.get("app") or meta.get("bundle_id") or meta.get("provider") or "").lower()
    low = base.lower()
    if "tencent.xin" in app or "wechat" in app or "微信" in app or "wechat" in low or "微信" in base:
        out["app"] = "微信"
    elif "facetime" in app or "facetime" in low:
        out["app"] = "FaceTime"
    elif app in ("phone", "telephony", "cellular", "电话") or "mobilephone" in app:
        out["app"] = "电话"
    elif app:
        out["app"] = app[:40]
    d = str(meta.get("direction") or "").lower()
    if d in ("in", "incoming", "呼入", "来电"):
        out["direction"] = "呼入"
    elif d in ("out", "outgoing", "呼出", "去电"):
        out["direction"] = "呼出"
    if not out["counterpart"]:
        m = re.search(r"((?:\+\d{1,3} ?)?\d[\d\-]{5,}\d)", base)
        if m:
            out["counterpart"] = re.sub(r"[\s\-]", "", m.group(1))
    return out


def settings(store) -> dict:
    s = store.kv_get(SETTINGS_KEY, {}) or {}
    try:
        seg = int(s.get("segment_seconds") or os.environ.get("AIW_CALLREC_SEGMENT", "120"))
    except (TypeError, ValueError):
        seg = 120
    return {"segment_seconds": max(20, min(seg, WAV_SEG_MAX))}


def _omni_can_transcribe(name: str) -> str:
    """The HTTP (chat/completions or /audio/transcriptions) model to use when the 通话模型 is `name`, or "" when it can
    not transcribe a file that way (Gemini Live, an unknown text model). A *-realtime omni / ASR name maps to its
    non-realtime twin (qwen3-omni-flash-realtime -> qwen3-omni-flash)."""
    from .omni_call import gemini_live_name, qwen_omni_name
    n = (name or "").strip()
    low = n.lower()
    if not n or gemini_live_name(n):
        return ""
    if re.search(r"asr|whisper|transcribe", low) or qwen_omni_name(n) or "audio" in low:
        return re.sub(r"-realtime(?=$|-)", "", n, flags=re.I)
    return ""


def asr_choice(store, secrets) -> dict:
    """v4.0.25: the transcription model, from 设置 › 模型 (there is no separate 语音识别 field there):
      1. models.omni_model (通话模型) when it can transcribe a file over HTTP (qwen*-omni, *asr*, whisper*, *audio*),
         on its own provider (omni_model_provider; empty = the main provider);
      2. else the MAIN model's provider (models.model_provider, else models.base_url + openai_api_key) with
         qwen3.8-omni-flash (AIW_CALLREC_ASR_MODEL overrides the name for operators).
    No automatic fallback to another model (qwen3-asr-flash is no longer the default): a failed call is a failed
    transcription and the recording stays on the phone.
    -> {base, key, model, field, provider}"""
    from . import providers as _pv
    m = store.kv_get("models", {}) or {}
    omni = _omni_can_transcribe(str(m.get("omni_model") or ""))
    if omni:
        c = _pv.slot_conn(store, secrets, "omni_model", m)
        if not _pv.is_gemini(c):
            return {"base": c["base_url"].rstrip("/"), "key": c.get("key") or "", "model": omni,
                    "field": "models.omni_model（设置 › 模型 › 通话模型）", "provider": c.get("name") or c.get("id") or ""}
    c = _pv.slot_conn(store, secrets, "model", m)
    return {"base": c["base_url"].rstrip("/"), "key": c.get("key") or "",
            "model": os.environ.get("AIW_CALLREC_ASR_MODEL", "").strip() or DEFAULT_ASR,
            "field": "models.model_provider / base_url（设置 › 模型 › 主模型的供应商）+ " + DEFAULT_ASR,
            "provider": c.get("name") or c.get("id") or ""}


def summary_choice(store) -> str:
    """The summary / to-do model: the MAIN model (models.model, e.g. Qwen3.8-Max), not the small model."""
    m = store.kv_get("models", {}) or {}
    return str(m.get("model") or "").strip()


def main_llm(store, secrets):
    """An LLM on the main model (models.model on models.model_provider; models.fallback behind it)."""
    from . import providers as _pv
    m = store.kv_get("models", {}) or {}
    main = str(m.get("model") or "").strip()
    return _pv.router(store, secrets, [(main, "model"), (m.get("fallback"), "fallback")], None, "off", role="small", m=m)


def _client(timeout: float = 120) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, transport=TRANSPORT, follow_redirects=True)


# ------------------------------------------------------------------------------------------------ ASR
class Transcriber:
    """Speech -> text over the OpenAI-compatible API, model + provider from 设置 › 模型 (asr_choice). Whisper-style
    names (whisper*, *transcribe*) go to /audio/transcriptions; everything else is chat/completions with an input_audio
    part (qwen3-asr-flash, qwen-omni)."""

    def __init__(self, store, secrets):
        self.store, self.secrets = store, secrets

    def endpoint(self) -> dict:
        return asr_choice(self.store, self.secrets)

    async def segments(self, path: str, seconds: int, work: str) -> list[tuple[str, str]]:
        """[(file, format)]: 16 kHz mono wav segments with ffmpeg (m4a / caf / anything converted, <= WAV_SEG_MAX s each
        so the Base64 stays < 10 MB); without ffmpeg the original file as one piece, only in a format the API takes."""
        ff = shutil.which("ffmpeg")
        if not ff:
            fmt = ext_of(path) or "wav"
            if fmt not in OMNI_FORMATS:
                raise StepFail(f"服务器没有 ffmpeg，{fmt} 录音需要先转成 mp3/wav 才能转写（请更新服务器镜像）")
            if os.path.getsize(path) * 4 / 3 >= MAX_B64 - 4096:
                raise StepFail("服务器没有 ffmpeg，长录音无法切段转写（请更新服务器镜像）")
            return [(path, fmt)]
        seconds = max(20, min(int(seconds), WAV_SEG_MAX))
        pat = os.path.join(work, "seg%04d.wav")
        p = await asyncio.create_subprocess_exec(ff, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-vn", "-ac", "1",
                                                 "-ar", "16000", "-f", "segment", "-segment_time", str(seconds),
                                                 "-c:a", "pcm_s16le", pat,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(p.communicate(), float(os.environ.get("AIW_FFMPEG_TIMEOUT", "300")))
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                p.kill()
            raise StepFail("ffmpeg 超时")
        if p.returncode != 0:
            raise StepFail("音频解码失败（ffmpeg）")
        segs = sorted(f for f in os.listdir(work) if f.startswith("seg") and f.endswith(".wav"))
        return [(os.path.join(work, f), "wav") for f in segs if os.path.getsize(os.path.join(work, f)) > 1000]

    # -------------------------------------------------------------- request variants (v4.0.26)
    def _vkey(self, ep: dict) -> str:
        return f"{ep.get('base', '')}|{ep.get('model', '')}"

    def remembered_variant(self, ep: dict) -> str:
        v = (self.store.kv_get(VARIANT_KEY, {}) or {}).get(self._vkey(ep)) if self.store is not None else None
        return v if v in ASR_VARIANTS else "full"

    def remember_variant(self, ep: dict, variant: str):
        if self.store is None or variant not in ASR_VARIANTS:
            return
        allv = self.store.kv_get(VARIANT_KEY, {}) or {}
        if allv.get(self._vkey(ep)) != variant:
            allv[self._vkey(ep)] = variant
            self.store.kv_set(VARIANT_KEY, allv)
            log.info("callrec asr: model=%s now uses request variant %s", ep.get("model"), variant)

    def variant_order(self, ep: dict) -> list[str]:
        first = self.remembered_variant(ep)
        return [first] + [v for v in ASR_VARIANTS if v != first]

    @staticmethod
    def chat_body(model: str, b64_uri: str, fmt: str, variant: str = "full") -> dict:
        content: list = [{"type": "input_audio", "input_audio": {"data": b64_uri, "format": fmt}}]
        asr = "asr" in model.lower()
        if not asr:   # an omni / audio-in chat model needs to be told what to do
            content.append({"type": "text", "text": TRANSCRIBE_PROMPT})
        body: dict = {"model": model, "messages": [{"role": "user", "content": content}], "stream": True}
        if variant == "full":
            body["stream_options"] = {"include_usage": True}
        if variant == "lean_nostream":
            body["stream"] = False
        if not asr:
            body["modalities"] = ["text"]
            if variant == "full" and re.search(r"qwen3\.8-omni", model, re.I):   # thinking on by default: off for a transcript
                body["reasoning_effort"] = "none"
        return body

    async def _chat(self, ep: dict, data: bytes, fmt: str, trace: Optional[list] = None) -> str:
        """chat/completions with the remembered request variant first; on 400 / 422 / 500 the leaner variants
        (no reasoning_effort / stream_options, then stream=false). The one that answered is remembered."""
        b64 = base64.b64encode(data).decode()
        if len(b64) >= MAX_B64:
            raise StepFail("音频分段超过接口 10 MB 上限（请调小切段时长）")
        uri = f"data:{OMNI_FORMATS.get(fmt, f'audio/{fmt}')};base64,{b64}"
        last: Optional[AsrHTTPError] = None
        for variant in self.variant_order(ep):
            try:
                text = await self._chat_once(ep, self.chat_body(ep["model"], uri, fmt, variant), variant)
            except AsrHTTPError as e:
                if trace is not None:
                    trace.append({"variant": variant, "status": e.status, "code": e.code, "message": e.message})
                last = e
                if e.status in ASR_RETRY_STATUS:
                    continue
                raise
            if trace is not None:
                trace.append({"variant": variant, "status": 200, "code": "", "message": ""})
            self.remember_variant(ep, variant)
            return text
        raise last if last is not None else StepFail("转写失败")

    async def _chat_once(self, ep: dict, body: dict, variant: str) -> str:
        text = ""
        async with _client(300) as c:
            async with c.stream("POST", ep["base"] + "/chat/completions", json=body,
                                headers={"Authorization": f"Bearer {ep['key']}"}) as r:
                if r.status_code >= 400:
                    raw = b""
                    with contextlib.suppress(Exception):
                        raw = await r.aread()
                    d = error_detail(raw)
                    # one line, no audio / transcript / key: status, model, variant, the gateway's code + message
                    log.warning("callrec asr: HTTP %s model=%s variant=%s code=%s msg=%s", r.status_code, ep.get("model"),
                                variant, d["code"], d["message"])
                    raise AsrHTTPError(r.status_code, d["code"], d["message"], variant)
                ctype = r.headers.get("content-type", "")
                if "text/event-stream" not in ctype:
                    raw = await r.aread()
                    try:
                        j = json.loads(raw)
                    except ValueError:
                        raise StepFail("转写接口返回的不是 JSON")
                    if isinstance(j, dict) and j.get("error"):
                        d = error_detail(j)
                        raise AsrHTTPError(500, d["code"], d["message"], variant)
                    try:
                        return str(((j.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                    except (AttributeError, IndexError):
                        raise StepFail("转写接口返回的不是 JSON")
                async for line in r.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    d = line[5:].strip()
                    if d == "[DONE]":
                        break
                    try:
                        ch = json.loads(d)
                    except ValueError:
                        continue
                    if isinstance(ch, dict) and ch.get("error"):   # an error event inside the stream
                        det = error_detail(ch)
                        log.warning("callrec asr: stream error model=%s variant=%s code=%s msg=%s", ep.get("model"),
                                    variant, det["code"], det["message"])
                        raise AsrHTTPError(500, det["code"], det["message"], variant)
                    for c0 in ch.get("choices") or []:
                        delta = c0.get("delta") or {}
                        if isinstance(delta.get("content"), str):
                            text += delta["content"]
        return text

    async def _whisper(self, ep: dict, data: bytes, fmt: str, trace: Optional[list] = None) -> str:
        async with _client(300) as c:
            r = await c.post(ep["base"] + "/audio/transcriptions", headers={"Authorization": f"Bearer {ep['key']}"},
                             data={"model": ep["model"], "language": "zh", "response_format": "json"},
                             files={"file": (f"audio.{fmt}", data, f"audio/{fmt}")})
        if r.status_code >= 400:
            d = error_detail(r.content)
            log.warning("callrec asr: HTTP %s model=%s variant=whisper code=%s msg=%s", r.status_code, ep.get("model"),
                        d["code"], d["message"])
            if trace is not None:
                trace.append({"variant": "whisper", "status": r.status_code, "code": d["code"], "message": d["message"]})
            raise AsrHTTPError(r.status_code, d["code"], d["message"], "whisper")
        if trace is not None:
            trace.append({"variant": "whisper", "status": r.status_code, "code": "", "message": ""})
        try:
            return str(r.json().get("text") or "")
        except ValueError:
            return r.text

    def _is_whisper(self, ep: dict) -> bool:
        return bool(re.search(r"whisper|transcribe", ep["model"], re.I))

    async def probe(self, seconds: float = 1.0) -> dict:
        """设置 ›「测试转写」: ~1 s of built-in silence through the same request path; every attempt's HTTP status and
        the gateway's (scrubbed) error come back as they are. No recording involved."""
        ep = self.endpoint()
        host = re.sub(r"^https?://", "", ep.get("base") or "").split("/")[0]
        out = {"ok": False, "model": ep.get("model") or "", "provider": ep.get("provider") or "", "host": host,
               "status": 0, "code": "", "error": "", "variant": "", "attempts": [], "ms": 0, "chars": 0}
        if not ep.get("key"):
            out["error"] = "没有配置模型密钥，无法转写"
            return out
        trace: list = []
        t0 = time.monotonic()
        try:
            data = silence_wav(seconds)
            text = await (self._whisper(ep, data, "wav", trace) if self._is_whisper(ep) else self._chat(ep, data, "wav", trace))
            out.update(ok=True, status=200, chars=len(text or ""))
        except AsrHTTPError as e:
            out.update(status=e.status, code=e.code, error=str(e))
        except StepFail as e:
            out["error"] = str(e)
        except httpx.HTTPError as e:
            out["error"] = f"连不上转写接口：{type(e).__name__}"
        out["ms"] = int((time.monotonic() - t0) * 1000)
        out["attempts"] = trace
        if trace:
            out["variant"] = trace[-1]["variant"]
        return out

    async def __call__(self, path: str) -> str:
        ep = self.endpoint()
        if not ep["key"]:
            raise StepFail("没有配置模型密钥，无法转写")
        work = tempfile.mkdtemp(prefix="aiw-callrec-seg-")
        try:
            segs = await self.segments(path, settings(self.store)["segment_seconds"], work)
            if not segs:
                raise StepFail("录音里没有可转写的音频")
            whisper = self._is_whisper(ep)
            parts = []
            for f, fmt in segs:
                with open(f, "rb") as fh:
                    data = fh.read()
                last: Optional[Exception] = None
                for _ in range(2):
                    try:
                        t = await (self._whisper(ep, data, fmt) if whisper else self._chat(ep, data, fmt))
                        parts.append(t.strip())
                        last = None
                        break
                    except AsrHTTPError as e:
                        last = e
                        # 400 / 422 / 500 already went through every request variant; a 4xx will not change on a
                        # repeat - only 502 / 503 / 504 / 429 get one more go
                        if e.status in ASR_RETRY_STATUS or (400 <= e.status < 500 and e.status != 429):
                            break
                    except (StepFail, httpx.HTTPError) as e:
                        last = e
                if last is not None:
                    raise StepFail(str(last) if isinstance(last, (StepFail, AsrHTTPError))
                                   else f"转写请求失败：{type(last).__name__}")
            return "\n".join(p for p in parts if p).strip()
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ summary
async def summarize(llm, transcript: str, meta: dict) -> dict:
    if llm is None:
        raise StepFail("没有可用的摘要模型")
    m = llm() if callable(llm) and not hasattr(llm, "complete") else llm
    t = transcript if len(transcript) <= 24000 else transcript[:16000] + "\n……（中间省略）……\n" + transcript[-8000:]
    user = json.dumps({"对方（可能）": meta.get("counterpart") or "", "App": meta.get("app") or "",
                       "转写": t}, ensure_ascii=False)
    try:
        raw = await asyncio.wait_for(m.complete(SUMMARY_SYSTEM, user, 1200), 180)
    except asyncio.TimeoutError:
        raise StepFail("摘要模型超时")
    except Exception as e:  # noqa: BLE001
        raise StepFail(f"摘要模型调用失败：{type(e).__name__}")
    mm = re.search(r"\{.*\}", raw or "", re.S)
    if not mm:
        raise StepFail("摘要模型没有返回 JSON")
    try:
        j = json.loads(mm.group(0))
    except ValueError:
        raise StepFail("摘要模型返回的 JSON 无法解析")
    summary = str(j.get("summary") or "").strip()
    if not summary:
        raise StepFail("摘要为空")
    todos = [str(x).strip()[:200] for x in (j.get("todos") or []) if str(x).strip()][:20]
    return {"summary": summary[:4000], "todos": todos, "counterpart": str(j.get("counterpart") or "").strip()[:60],
            "topic": str(j.get("topic") or "").strip()[:40]}


# ------------------------------------------------------------------------------------------------ Google Drive
NOT_CONNECTED = "Google 云端硬盘：未连接（去 设置 › 连接器 连接）"
READONLY = "Google 云端硬盘：已连接但只有只读权限，不能上传（去 设置 › 连接器 重新授权 Google 云端硬盘）"
REAUTH = "Google 云端硬盘：需要重新授权（去 设置 › 连接器 重新连接）"


def drive_connection(conns) -> Optional[dict]:
    """The 连接器「Google 云端硬盘」connection: the native Google connection whose services include gdrive (Gmail /
    日历 share it). None when it was never added."""
    if conns is None:
        return None
    hits = [c for c in conns.all() if c.get("method") == "native" and c.get("provider") == "google"
            and (DRIVE_SERVICE in (c.get("services") or []) or c.get("connector") == DRIVE_SERVICE)]
    hits.sort(key=lambda c: (c.get("status") != "ok", c.get("id") != "google"))
    return hits[0] if hits else None


def scope_kind(scope: str) -> str:
    """drive | drive.file | readonly | unknown (the token set has no scope string) | none"""
    sc = set((scope or "").split())
    if not sc:
        return "unknown"
    if SCOPE_DRIVE in sc:
        return "drive"
    if SCOPE_FILE in sc:
        return "drive.file"
    if SCOPE_RO in sc or any(x.startswith(SCOPE_DRIVE + ".") for x in sc):
        return "readonly"
    return "none"


def drive_state(conns, secrets) -> dict:
    """What the page shows: {connected, can_upload, status, message, scope, scope_kind, connection, name}.
    Reads only stored state (no network)."""
    out = {"connected": False, "can_upload": False, "status": "none", "message": NOT_CONNECTED, "scope": "",
           "scope_kind": "none", "connection": "", "name": "Google 云端硬盘", "folder": ROOT_FOLDER + "/YYYY-MM"}
    rec = drive_connection(conns)
    if not rec:
        return out
    tok = (secrets.get_json(f"oauth_tok_{rec['id']}") if secrets else None) or {}
    scope = tok.get("scope") or rec.get("scope") or ""
    out.update(connection=rec["id"], status=rec.get("status") or "none", scope=scope)
    out["connected"] = rec.get("status") == "ok" and bool(tok.get("access_token"))
    kind = scope_kind(scope)
    if kind == "unknown":   # no scope string kept: what the connector asks for (drive.readonly + drive.file)
        from .oauth.providers import PROVIDERS
        req = PROVIDERS["google"]["scopes"].get(DRIVE_SERVICE, [])
        kind = "drive.file (按连接器申请的权限)" if SCOPE_FILE in req or SCOPE_DRIVE in req else "unknown"
    out["scope_kind"] = kind
    if not out["connected"]:
        out["message"] = REAUTH if rec.get("status") == "needs_reauth" else NOT_CONNECTED
    elif kind in ("readonly", "none"):
        out["message"] = READONLY
    else:
        out["can_upload"], out["message"] = True, ""
    return out


class Drive:
    """Uploads with the 连接器「Google 云端硬盘」token (drive.readonly + drive.file, or a full drive grant). With
    drive.file a file can only be put into a folder aiw created, so aiw's folders carry appProperties aiw=callrec_folder
    and only those are reused."""

    def __init__(self, store, conns, secrets=None):
        self.store, self.conns, self.secrets = store, conns, secrets

    def state(self) -> dict:
        return drive_state(self.conns, self.secrets if self.secrets is not None else getattr(self.conns, "secrets", None))

    def ready(self) -> bool:
        return self.state()["can_upload"]

    async def token(self, stale: Optional[str] = None) -> str:
        st = self.state()
        if not st["can_upload"]:
            raise StepFail(st["message"] or NOT_CONNECTED)
        from .oauth import core as ocore
        try:   # the connector's own token manager: refresh under its lock, needs_reauth status + push on failure
            return await self.conns.access_token(st["connection"], stale)
        except ocore.ReauthRequired:
            raise StepFail(REAUTH)
        except ocore.OAuthError as e:
            raise StepFail(f"Google 授权失败：{str(e)[:80]}")

    async def _req(self, method: str, url: str, **kw) -> httpx.Response:
        extra = kw.pop("headers", {}) or {}
        tok = await self.token()
        async with _client(600) as c:
            r = await c.request(method, url, headers={**extra, "Authorization": f"Bearer {tok}"}, **kw)
            if r.status_code == 401:
                tok = await self.token(stale=tok)
                r = await c.request(method, url, headers={**extra, "Authorization": f"Bearer {tok}"}, **kw)
        return r

    async def _find(self, q: str) -> Optional[dict]:
        r = await self._req("GET", DRIVE_API + "/files", params={"q": q, "fields": "files(id,name,size,md5Checksum,webViewLink)",
                                                                 "pageSize": "10", "spaces": "drive"})
        if r.status_code >= 400:
            raise StepFail(f"云盘查询失败（{r.status_code}）")
        files = r.json().get("files") or []
        return files[0] if files else None

    async def folder(self, name: str, parent: str = "") -> str:
        cache = self.store.kv_get(FOLDERS_KEY, {}) or {}
        ck = f"{self.state()['connection']}:{parent}/{name}"
        if cache.get(ck):
            return cache[ck]
        esc = name.replace("\\", "\\\\").replace("'", "\\'")
        q = (f"name = '{esc}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
             f" and appProperties has {{ key='aiw' and value='{FOLDER_MARK}' }}")
        if parent:
            q += f" and '{parent}' in parents"
        hit = await self._find(q)
        if hit:
            fid = hit["id"]
        else:
            body: dict = {"name": name, "mimeType": "application/vnd.google-apps.folder",
                          "appProperties": {"aiw": FOLDER_MARK}}
            if parent:
                body["parents"] = [parent]
            r = await self._req("POST", DRIVE_API + "/files", json=body, params={"fields": "id"})
            if r.status_code >= 400:
                raise StepFail(f"云盘建文件夹失败（{r.status_code}）")
            fid = r.json()["id"]
        cache[ck] = fid
        self.store.kv_set(FOLDERS_KEY, cache)
        return fid

    async def meta(self, fid: str) -> Optional[dict]:
        r = await self._req("GET", f"{DRIVE_API}/files/{quote(fid)}", params={"fields": "id,name,size,md5Checksum,trashed,webViewLink"})
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise StepFail(f"云盘读取文件信息失败（{r.status_code}）")
        j = r.json()
        return None if j.get("trashed") else j

    async def by_md5(self, md5: str) -> Optional[dict]:
        return await self._find(f"appProperties has {{ key='aiw_md5' and value='{md5}' }} and trashed = false")

    async def upload(self, path: str, name: str, md5: str, month: str, mime: str) -> dict:
        """-> {id, size, md5Checksum, webViewLink, folder}. Reuses a copy aiw uploaded before (same md5)."""
        hit = await self.by_md5(md5)
        if hit:
            return {**hit, "folder": f"{ROOT_FOLDER}/{month}"}
        size = os.path.getsize(path)
        r = None
        for attempt in range(2):
            root = await self.folder(ROOT_FOLDER)
            sub = await self.folder(month, root)
            meta = {"name": name, "parents": [sub], "appProperties": {"aiw_md5": md5, "aiw": "callrec"}}
            r = await self._req("POST", DRIVE_UPLOAD, params={"uploadType": "resumable",
                                                              "fields": "id,name,size,md5Checksum,webViewLink"}, json=meta,
                                headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
            if r.status_code in (403, 404) and attempt == 0:
                self.store.kv_set(FOLDERS_KEY, {})   # a cached folder that is gone / not ours any more: find or make again
                continue
            break
        if r.status_code >= 400 or not r.headers.get("location"):
            raise StepFail(f"云盘上传初始化失败（{r.status_code}）")
        loc = r.headers["location"]

        async def body():
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    yield chunk
        tok = await self.token()
        async with _client(1800) as c:
            # no params= here: httpx would replace the session URL's own query (upload_id)
            r2 = await c.put(loc, content=body(),
                             headers={"Authorization": f"Bearer {tok}", "Content-Type": mime, "Content-Length": str(size)})
        if r2.status_code >= 400:
            raise StepFail(f"云盘上传失败（{r2.status_code}）")
        j = r2.json()
        if "md5Checksum" not in j or "size" not in j:
            j = (await self.meta(j["id"])) or j
        return {**j, "folder": f"{ROOT_FOLDER}/{month}"}


GENERIC_NAME = re.compile(r"^(audio|recording|record|mixed|output)([._\-](mixed|merged|full))?\.[a-z0-9]+$", re.I)


def drive_name(rec: dict, audio: str = "") -> str:
    """The Drive file name: the phone's file name, unless it is TrollRecorder's generic audio.mixed.m4a (every recording
    has that name, in <date>/<id>/) - then 通话录音_YYYYMMDD_HHMMSS.<ext> from the recording time."""
    name = os.path.basename(rec.get("file_name") or audio or "audio.m4a")
    if GENERIC_NAME.match(name):
        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(float(rec.get("recorded_at") or _now())))
        return f"通话录音_{ts}.{ext_of(name) or 'm4a'}"
    return name


MIME = {"m4a": "audio/mp4", "caf": "audio/x-caf", "wav": "audio/wav", "aac": "audio/aac", "mp3": "audio/mpeg",
        "amr": "audio/amr", "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg", "webm": "audio/webm"}


# ------------------------------------------------------------------------------------------------ service
class CallRec:
    def __init__(self, store, secrets=None, conns=None, llm=None,
                 transcriber: Optional[Callable[[str], Awaitable[str]]] = None, drive: Optional[Drive] = None,
                 tmp_dir: Optional[str] = None):
        self.store, self.secrets, self.conns = store, secrets, conns
        self.llm = llm
        self.transcribe = transcriber or Transcriber(store, secrets)
        self.drive = drive or Drive(store, conns, secrets)
        self.tmp_dir = tmp_dir or os.environ.get("AIW_CALLREC_TMP") or os.path.join(tempfile.gettempdir(), "aiw-callrec")
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.running: dict[str, asyncio.Task] = {}
        self.sem = asyncio.Semaphore(int(os.environ.get("AIW_CALLREC_PARALLEL", "1")))
        store._x(SCHEMA)
        store._x("CREATE INDEX IF NOT EXISTS ix_callrec_time ON call_records(recorded_at)")
        for col in ("asr_fails INTEGER DEFAULT 0", "next_try_at REAL DEFAULT 0"):   # v4.0.26 per-file back-off
            with contextlib.suppress(Exception):
                store._x(f"ALTER TABLE call_records ADD COLUMN {col}")
        self.sweep_tmp()

    # -------------------------------------------------------------- records
    def get(self, rid: str) -> Optional[dict]:
        return self.store.get("call_records", rid)

    def by_md5(self, md5: str) -> Optional[dict]:
        r = self.store._x("SELECT * FROM call_records WHERE md5=?", (md5,))
        return r[0] if r else None

    def _upd(self, rid: str, **f):
        f["updated_at"] = _now()
        self.store.update("call_records", rid, **f)

    def ensure(self, md5: str, size: int, name: str, device_id: str = "", recorded_at: float = 0, duration: float = 0,
               meta: Optional[dict] = None) -> dict:
        rec = self.by_md5(md5)
        g = guess_meta(name, meta)
        if rec:
            fix = {}
            if not rec.get("counterpart") and g["counterpart"]:
                fix["counterpart"] = g["counterpart"]
            if not rec.get("duration") and duration:
                fix["duration"] = duration
            if fix:
                self._upd(rec["id"], **fix)
                rec = self.get(rec["id"])
            return rec
        return self.store.insert("call_records", {
            "id": "cr-" + uuid.uuid4().hex[:12], "md5": md5, "size": int(size), "file_name": os.path.basename(name)[:200],
            "device_id": device_id[:80], "recorded_at": float(recorded_at or _now()), "duration": float(duration or 0),
            "counterpart": g["counterpart"], "app": g["app"], "direction": g["direction"],
            "meta": json.dumps({k: v for k, v in (meta or {}).items() if isinstance(v, (str, int, float))}, ensure_ascii=False)[:2000],
            "transcript": "", "summary": "", "todos": "[]", "status": "new", "error": "", "attempts": 0,
            "updated_at": _now()})

    @staticmethod
    def delete_ok(rec: Optional[dict]) -> bool:
        """THE rule for removing the recording from the phone: transcript AND summary saved here, AND the Drive copy's
        size and md5 equal the phone file's. Anything missing -> keep it."""
        if not rec:
            return False
        return bool(rec.get("transcript_ok")) and bool(rec.get("summary_ok")) and bool((rec.get("summary") or "").strip()) \
            and bool(rec.get("drive_ok")) and bool(rec.get("drive_file_id")) \
            and int(rec.get("drive_size") or -1) == int(rec.get("size") or -2) \
            and norm_md5(rec.get("drive_md5")) != "" and norm_md5(rec.get("drive_md5")) == norm_md5(rec.get("md5"))

    def drive_ready(self) -> bool:
        try:
            return bool(self.drive.ready()) if hasattr(self.drive, "ready") else True
        except Exception:  # noqa: BLE001
            return False

    def need_audio(self, rec: Optional[dict]) -> bool:
        """The phone uploads the audio again only when it is useful: no transcript yet, or no checked Drive copy while
        the Drive connector can take one (not connected = keep it on the phone and wait; nothing to do here)."""
        if not rec or not rec.get("transcript_ok"):
            return True
        return not rec.get("drive_ok") and self.drive_ready()

    @staticmethod
    def in_backoff(rec: Optional[dict], now: Optional[float] = None) -> bool:
        """A transcription failed lately and the next try for this file (md5) is not due yet."""
        if not rec or rec.get("transcript_ok"):
            return False
        return float(rec.get("next_try_at") or 0) > (now if now is not None else _now())

    def status(self, rec: dict) -> dict:
        rid = rec["id"]
        return {"asr_fails": int(rec.get("asr_fails") or 0), "retry_at": float(rec.get("next_try_at") or 0),
                "backoff": self.in_backoff(rec), "attempts": int(rec.get("attempts") or 0),
                "id": rid, "status": rec.get("status") or "", "error": rec.get("error") or "",
                "transcript_ok": bool(rec.get("transcript_ok")), "summary_ok": bool(rec.get("summary_ok")),
                "drive_ok": bool(rec.get("drive_ok")),
                "drive": {"id": rec.get("drive_file_id") or "", "size": rec.get("drive_size"),
                          "md5": norm_md5(rec.get("drive_md5")), "folder": rec.get("drive_folder") or ""},
                "md5": rec.get("md5"), "size": rec.get("size"),
                "processing": rid in self.running and not self.running[rid].done(),
                "need_audio": self.need_audio(rec), "delete_ok": self.delete_ok(rec),
                "drive_ready": self.drive_ready(),
                "local_deleted": bool(rec.get("local_deleted_at"))}

    # -------------------------------------------------------------- temp audio
    def tmp_path(self, rid: str, ext: str) -> str:
        return os.path.join(self.tmp_dir, f"{rid}.{ext or 'bin'}")

    def sweep_tmp(self, older_than: float = 0):
        """Temp audio left by a crash / restart: removed at start-up (older_than=0) - audio is never kept."""
        with contextlib.suppress(OSError):
            for f in os.listdir(self.tmp_dir):
                p = os.path.join(self.tmp_dir, f)
                with contextlib.suppress(OSError):
                    if not older_than or _now() - os.path.getmtime(p) > older_than:
                        if os.path.isdir(p):
                            shutil.rmtree(p, ignore_errors=True)
                        else:
                            os.remove(p)

    def tmp_files(self) -> list[str]:
        with contextlib.suppress(OSError):
            return sorted(os.listdir(self.tmp_dir))
        return []

    # -------------------------------------------------------------- pipeline
    def start(self, rid: str, audio: Optional[str] = None) -> bool:
        t = self.running.get(rid)
        if t is not None and not t.done():
            if audio:   # already working on it: this copy is not needed
                with contextlib.suppress(OSError):
                    os.remove(audio)
            return False
        self.running[rid] = asyncio.get_running_loop().create_task(self.process(rid, audio))
        return True

    async def wait_idle(self, timeout: float = 30):
        ts = [t for t in self.running.values() if not t.done()]
        if ts:
            await asyncio.wait_for(asyncio.gather(*ts, return_exceptions=True), timeout)

    async def process(self, rid: str, audio: Optional[str] = None):
        try:
            async with self.sem:
                await self._process(rid, audio)
        except Exception as e:  # noqa: BLE001 - never kills the server; error type only
            log.warning("callrec %s: unexpected %s", rid, type(e).__name__)
            with contextlib.suppress(Exception):
                self._upd(rid, status="error", error=f"内部错误：{type(e).__name__}")
        finally:
            if audio:   # the temp audio goes whatever happened
                with contextlib.suppress(OSError):
                    os.remove(audio)

    async def _process(self, rid: str, audio: Optional[str]):
        rec = self.get(rid)
        if not rec:
            return
        errs: list[str] = []
        self._upd(rid, status="processing", attempts=int(rec.get("attempts") or 0) + 1)
        # a. transcript
        if not rec.get("transcript_ok"):
            if audio:
                failed = True
                try:
                    text = await self.transcribe(audio)
                    if text.strip():
                        self._upd(rid, transcript=text.strip(), transcript_ok=1, asr_fails=0, next_try_at=0)
                        failed = False
                    else:
                        errs.append("转写为空（没有识别到说话），录音保留在手机上")
                except (StepFail, AsrHTTPError) as e:
                    errs.append(f"转写失败：{e}")
                except Exception as e:  # noqa: BLE001
                    errs.append(f"转写失败：{type(e).__name__}")
                if failed:   # back off for this file: 10 min, 30 min, 2 h, then every 6 h (force skips it)
                    n = int((self.get(rid) or {}).get("asr_fails") or 0) + 1
                    self._upd(rid, asr_fails=n, next_try_at=_now() + backoff_seconds(n))
            else:
                errs.append("等待手机重新上传录音以转写")
        rec = self.get(rid)
        # b. summary (from the saved transcript; no audio needed)
        if rec.get("transcript_ok") and not rec.get("summary_ok"):
            try:
                s = await summarize(self.llm, rec.get("transcript") or "", rec)
                fix = {"summary": s["summary"], "todos": json.dumps(s["todos"], ensure_ascii=False), "summary_ok": 1}
                if s.get("counterpart") and not rec.get("counterpart"):
                    fix["counterpart"] = s["counterpart"]
                if s.get("topic"):
                    m = json.loads(rec.get("meta") or "{}") if (rec.get("meta") or "").startswith("{") else {}
                    m["topic"] = s["topic"]
                    fix["meta"] = json.dumps(m, ensure_ascii=False)[:2000]
                self._upd(rid, **fix)
            except StepFail as e:
                errs.append(f"摘要失败：{e}")
            except Exception as e:  # noqa: BLE001
                errs.append(f"摘要失败：{type(e).__name__}")
        rec = self.get(rid)
        # c. Google Drive copy (the original bytes) + read-back check
        if not rec.get("drive_ok"):
            if audio:
                try:
                    month = time.strftime("%Y-%m", time.localtime(float(rec.get("recorded_at") or _now())))
                    ext = ext_of(rec.get("file_name") or audio)
                    j = await self.drive.upload(audio, drive_name(rec, audio), rec["md5"], month,
                                                MIME.get(ext, "application/octet-stream"))
                    dsize, dmd5 = int(j.get("size") or -1), norm_md5(j.get("md5Checksum"))
                    ok = dsize == int(rec["size"]) and dmd5 == norm_md5(rec["md5"])
                    self._upd(rid, drive_file_id=j.get("id") or "", drive_size=dsize, drive_md5=dmd5,
                              drive_link=j.get("webViewLink") or "", drive_folder=j.get("folder") or "", drive_ok=1 if ok else 0)
                    if not ok:
                        errs.append("云盘核对不一致（大小或 MD5 不同），录音保留在手机上")
                except StepFail as e:
                    errs.append(f"云盘上传失败：{e}")
                except Exception as e:  # noqa: BLE001
                    errs.append(f"云盘上传失败：{type(e).__name__}")
            else:
                errs.append("等待手机重新上传录音以存入云盘")
        elif rec.get("drive_file_id"):   # already there: confirm it was not deleted / changed in the meantime
            try:
                m = await self.drive.meta(rec["drive_file_id"])
                if not m or int(m.get("size") or -1) != int(rec["size"]) or norm_md5(m.get("md5Checksum")) != norm_md5(rec["md5"]):
                    self._upd(rid, drive_ok=0, drive_file_id="" if not m else rec["drive_file_id"])
                    errs.append("云盘上的文件不见了或已改变，需要重新上传")
            except StepFail as e:
                errs.append(f"云盘核对失败：{e}")
        rec = self.get(rid)
        done = self.delete_ok(rec)
        self._upd(rid, status="done" if done else ("partial" if errs else "processing"), error="；".join(errs)[:600])
        log.info("callrec %s: transcript=%s summary=%s drive=%s", rid, bool(rec.get("transcript_ok")),
                 bool(rec.get("summary_ok")), bool(rec.get("drive_ok")))

    # -------------------------------------------------------------- list / search
    def list(self, q: str = "", limit: int = 50, offset: int = 0) -> dict:
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        where, args = "1=1", []
        q = (q or "").strip()
        if q:
            for w in q.split()[:5]:
                like = f"%{w}%"
                where += " AND (transcript LIKE ? OR summary LIKE ? OR counterpart LIKE ? OR todos LIKE ? OR file_name LIKE ? OR app LIKE ?)"
                args += [like] * 6
        total = self.store._x(f"SELECT COUNT(*) AS n FROM call_records WHERE {where}", tuple(args))[0]["n"]
        rows = self.store._x(f"SELECT * FROM call_records WHERE {where} ORDER BY recorded_at DESC LIMIT ? OFFSET ?",
                             (*args, limit, offset))
        return {"total": total, "items": [self.brief(r, q) for r in rows]}

    def brief(self, r: dict, q: str = "") -> dict:
        tr = r.get("transcript") or ""
        snip = ""
        if q:
            w = q.split()[0]
            i = tr.find(w)
            if i >= 0:
                snip = ("…" if i > 30 else "") + tr[max(0, i - 30): i + 60] + "…"
        meta = {}
        with contextlib.suppress(ValueError):
            meta = json.loads(r.get("meta") or "{}")
        return {"id": r["id"], "recorded_at": r.get("recorded_at"), "duration": r.get("duration") or 0,
                "counterpart": r.get("counterpart") or "", "app": r.get("app") or "", "direction": r.get("direction") or "",
                "topic": meta.get("topic") or "", "summary": r.get("summary") or "", "todos": self._todos(r),
                "status": r.get("status") or "", "error": r.get("error") or "", "snippet": snip,
                "drive_ok": bool(r.get("drive_ok")), "local_deleted": bool(r.get("local_deleted_at")),
                "file_name": r.get("file_name") or ""}

    @staticmethod
    def _todos(r: dict) -> list:
        with contextlib.suppress(ValueError, TypeError):
            v = json.loads(r.get("todos") or "[]")
            return v if isinstance(v, list) else []
        return []

    def full(self, rid: str) -> Optional[dict]:
        r = self.get(rid)
        if not r:
            return None
        return {**self.brief(r), "transcript": r.get("transcript") or "", "drive_link": r.get("drive_link") or "",
                "drive_folder": r.get("drive_folder") or "", "size": r.get("size"),
                "local_deleted_at": r.get("local_deleted_at"), "state": self.status(r)}

    # -------------------------------------------------------------- Google Drive (the 连接器 one)
    def google_state(self) -> dict:
        return self.drive.state() if hasattr(self.drive, "state") else drive_state(self.conns, self.secrets)

    def drop_legacy_connection(self) -> bool:
        """v4.0.24 kept its own drive.file connection (google_callrec). Remove its record and secrets WITHOUT revoking:
        a revoke of that refresh token could take down the grant the 连接器 Google connection shares (same client)."""
        if self.conns is None or not self.conns.get(LEGACY_CID):
            return False
        for n in (f"oauth_tok_{LEGACY_CID}", f"oauth_client_{LEGACY_CID}", f"oauth_dcr_{LEGACY_CID}"):
            with contextlib.suppress(Exception):
                self.secrets.delete(n)
        self.store.kv_set("connections", [c for c in self.conns.all() if c.get("id") != LEGACY_CID])
        self.store.kv_set("callrec_drive_folders", {})
        return True

    # -------------------------------------------------------------- device reports
    def device_report(self, body: dict) -> dict:
        dev = re.sub(r"[^\w.:\-]", "", str(body.get("device_id") or "iphone"))[:60] or "iphone"
        allowed = ("enabled", "dirs", "dir", "watchdog", "recent", "pending", "keepalive", "app_version", "errors")
        rep = {k: body[k] for k in allowed if k in body}
        raw = json.dumps(rep, ensure_ascii=False)
        if len(raw) > 20000:
            rep.pop("recent", None)
        rep["at"] = _now()
        allv = self.store.kv_get(DEVICE_KEY, {}) or {}
        allv[dev] = rep
        self.store.kv_set(DEVICE_KEY, allv)
        return rep


# ------------------------------------------------------------------------------------------------ routes
def mount(app, store, secrets, chat, auth, conns=None, llm=None, transcriber=None, drive=None, tmp_dir=None) -> CallRec:
    conns = conns if conns is not None else getattr(app.state, "connections", None)
    if llm is None and chat is not None:
        llm = lambda: main_llm(store, secrets)   # noqa: E731 - v4.0.25: summary + to-dos on the MAIN model
    svc = CallRec(store, secrets, conns, llm, transcriber, drive, tmp_dir)
    app.state.callrec = svc
    with contextlib.suppress(Exception):
        if svc.drop_legacy_connection():
            log.info("callrec: removed the v4.0.24 google_callrec connection (now uses the 连接器 Google 云端硬盘)")

    def _rec(rid: str) -> dict:
        r = svc.get(rid)
        if not r:
            raise HTTPException(404, "没有这条通话记录")
        return r

    @app.get("/api/callrec/settings", dependencies=[Depends(auth)])
    async def cr_settings():
        asr = asr_choice(store, secrets) if not hasattr(svc.transcribe, "endpoint") else svc.transcribe.endpoint()
        drive_st = svc.google_state()
        return {**settings(store),
                "asr": {"model": asr.get("model") or "", "field": asr.get("field") or "", "provider": asr.get("provider") or ""},
                "summary_model": summary_choice(store) or "主模型（设置 › 模型 › 主模型）",
                "drive": drive_st, "google": drive_st,   # "google": the 4.0.24 clients' key
                "ffmpeg": bool(shutil.which("ffmpeg")), "devices": store.kv_get(DEVICE_KEY, {}) or {},
                "delete_policy": "转写和摘要都已保存、云盘大小和 MD5 一致后，立即从手机删除"}

    @app.put("/api/callrec/settings", dependencies=[Depends(auth)])
    async def cr_put(body: dict = Body(...)):
        cur = store.kv_get(SETTINGS_KEY, {}) or {}
        cur.pop("asr_model", None)   # v4.0.25: the model comes from 设置 › 模型
        if "segment_seconds" in body:
            try:
                cur["segment_seconds"] = max(20, min(int(body["segment_seconds"]), WAV_SEG_MAX))
            except (TypeError, ValueError):
                raise HTTPException(400, "segment_seconds 要是数字")
        store.kv_set(SETTINGS_KEY, cur)
        return await cr_settings()

    @app.post("/api/callrec/check", dependencies=[Depends(auth)])
    async def cr_check(body: dict = Body(...)):
        md5 = norm_md5(body.get("md5"))
        if not md5:
            raise HTTPException(400, "md5 不对")
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError):
            raise HTTPException(400, "size 不对")
        rec = svc.by_md5(md5)
        if not rec:
            return {"known": False, "need_audio": True, "delete_ok": False}
        if int(rec["size"]) != size:
            raise HTTPException(409, "同一 MD5 的文件大小不同")
        if svc.in_backoff(rec) and not body.get("force"):
            # v4.0.26: transcription failed lately -> do not ask for the audio again before retry_at (the phone's
            # 「立即处理一次」sends force=true). Stops one failing file from being re-sent every round.
            return {"known": True, **svc.status(rec), "need_audio": False}
        # the steps that need no audio (summary from the saved transcript, Drive re-check) run now
        t = svc.running.get(rec["id"])
        if rec.get("transcript_ok") and not rec.get("summary_ok") and (t is None or t.done()):
            svc.start(rec["id"])
        return {"known": True, **svc.status(svc.get(rec["id"]))}

    @app.post("/api/callrec/upload", dependencies=[Depends(auth)])
    async def cr_upload(request: Request, md5: str = "", size: int = -1, name: str = "", device_id: str = "",
                        recorded_at: float = 0, duration: float = 0, meta: str = ""):
        md5 = norm_md5(md5)
        if not md5 or size < 0:
            raise HTTPException(400, "缺少 md5 / size")
        if ext_of(name) not in AUDIO_EXT:
            raise HTTPException(400, "不是录音文件")
        try:
            mobj = json.loads(meta) if meta else {}
        except ValueError:
            mobj = {}
        tmp = os.path.join(svc.tmp_dir, f"in-{uuid.uuid4().hex[:10]}.part")
        cap = int(MAX_MB * 1024 * 1024)
        n, h = 0, hashlib.md5()  # noqa: S324
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    n += len(chunk)
                    if n > cap:
                        raise HTTPException(413, "录音太大")
                    h.update(chunk)
                    f.write(chunk)
            if n != size or h.hexdigest() != md5:
                raise HTTPException(422, "上传的数据和手机上的文件不一致（大小或 MD5 不同），请重试")
            rec = svc.ensure(md5, size, name, device_id, recorded_at, duration, mobj if isinstance(mobj, dict) else {})
            dest = svc.tmp_path(rec["id"] + "-" + uuid.uuid4().hex[:6], ext_of(name))
            os.replace(tmp, dest)
            tmp = ""
            started = svc.start(rec["id"], dest)
            return {"id": rec["id"], "started": started, **svc.status(svc.get(rec["id"]))}
        finally:
            if tmp:
                with contextlib.suppress(OSError):
                    os.remove(tmp)

    @app.get("/api/callrec/items", dependencies=[Depends(auth)])
    async def cr_items(q: str = "", limit: int = 50, offset: int = 0):
        return svc.list(q, limit, offset)

    @app.get("/api/callrec/items/{rid}", dependencies=[Depends(auth)])
    async def cr_item(rid: str):
        r = svc.full(rid)
        if not r:
            raise HTTPException(404, "没有这条通话记录")
        return r

    @app.get("/api/callrec/items/{rid}/status", dependencies=[Depends(auth)])
    async def cr_status(rid: str):
        return svc.status(_rec(rid))

    @app.post("/api/callrec/items/{rid}/deleted", dependencies=[Depends(auth)])
    async def cr_deleted(rid: str, body: dict = Body(default={})):
        r = _rec(rid)
        if not svc.delete_ok(r):
            raise HTTPException(409, "还不能删除：转写/摘要/云盘核对没有全部完成")
        if body.get("md5") and norm_md5(body.get("md5")) != norm_md5(r["md5"]):
            raise HTTPException(409, "MD5 不一致")
        svc._upd(rid, local_deleted_at=_now())
        return svc.status(svc.get(rid))

    @app.post("/api/callrec/items/{rid}/retry", dependencies=[Depends(auth)])
    async def cr_retry(rid: str):
        r = _rec(rid)
        started = svc.start(rid)
        return {"started": started, **svc.status(svc.get(r["id"]))}

    @app.delete("/api/callrec/items/{rid}", dependencies=[Depends(auth)])
    async def cr_del(rid: str):
        _rec(rid)
        store.delete("call_records", rid)
        return {"ok": True}

    @app.post("/api/callrec/test_asr", dependencies=[Depends(auth)])
    async def cr_test_asr():
        """设置 ›「测试转写」: ~1 s of built-in silence to the transcription model; the upstream status + error as is."""
        tr = svc.transcribe
        if not hasattr(tr, "probe"):
            tr = Transcriber(store, secrets)
        return await tr.probe()

    @app.post("/api/callrec/device", dependencies=[Depends(auth)])
    async def cr_device(body: dict = Body(...)):
        return svc.device_report(body)

    return svc
