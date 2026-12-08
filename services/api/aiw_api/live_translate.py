"""v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate): real-time low-latency speech-to-speech translation over
the Gemini Live API (v1beta BidiGenerateContent).

Reuses omni_call.py's Gemini API key / relay URL / proxy routing, LiveUsageMeter token accounting, and WebSocket
opener so no extra API configuration is needed when Gemini 4 Live voice/video calling is already configured.

Supports both:
  1. Single-target mode (any source -> target), e.g. lang_a="auto", target="zh-Hans".
  2. Automatic bidirectional language-pair mode (auto_bidir=true, lang_a="zh-Hans", lang_b="en"):
     opens two concurrent gemini-4-live-translate streams (a->b targeting lang_b, b->a targeting lang_a, both with
     echoTargetLanguage=false) and arbitrates turns via script detection + turn-output locking so speaking Chinese
     automatically translates to English and speaking English automatically translates to Chinese, hands-free.

Client protocol:
  GET /api/translate/status   -> {enabled, model, languages, voices, echo_gate, message?}
  GET /api/translate/logs     -> {sessions, log_hint}
  WS  /ws/live-translate?token=<API token>
    client -> {"type":"start", "mode":"simultaneous"|"face_to_face", "target":"zh-Hans", "lang_a":"zh-Hans",
               "lang_b":"en", "auto_bidir":true|false, "side":"a"|"b", "voice":"original"|"Puck"|...,
               "echo_target":false, "audio_out":true, "glossary":"", "style":""}
    client -> {"type":"audio", "data":"<base64 pcm16 16kHz mono>"}
    client -> {"type":"set_target", "target":"en", "lang_a"?:..., "lang_b"?:..., "auto_bidir"?:...,
               "side":"a"|"b", "voice"?:..., "echo_target"?:..., "glossary"?:..., "style"?:..., "audio_out"?:...}
    client -> {"type":"audio_out", "enabled":bool}
    client -> {"type":"mute", "muted":bool}
    client -> {"type":"save", "items"?:[{"side","source","translation","src_lang"?:,"target"}]}
    client -> {"type":"ping"} | {"type":"stop"}

    server -> {"type":"ready", "model", "mode", "target", "lang_a", "lang_b", "auto_bidir", "side", "voice",
               "audio_out", "echo_gate", "max_seconds"}
    server -> {"type":"audio", "data":"<base64 pcm16 24kHz mono>", "side", "src_lang", "target"}
    server -> {"type":"source", "text", "final":bool, "side", "src_lang", "target"}
    server -> {"type":"translation", "text", "final":bool, "side", "src_lang", "target"}
    server -> {"type":"turn_complete", "side", "src_lang", "target"}
    server -> {"type":"speech_started"}
    server -> {"type":"switched", "target", "lang_a", "lang_b", "auto_bidir", "side", "voice", "audio_out"}
    server -> {"type":"saved", "id", "count"}
    server -> {"type":"pong"}
    server -> {"type":"error", "message", "code"?}
    server -> {"type":"ended", "reason"}
"""
from __future__ import annotations

import array
import asyncio
import base64
import itertools
import json
import logging
import math
import os
import re
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import Depends, WebSocket, WebSocketDisconnect

from . import omni_call as OM

log = logging.getLogger("aiw.translate")

DEFAULT_TRANSLATE_MODEL = "gemini-4-live-translate"
MAX_MSG = 512 * 1024
SESSIONS: deque = deque(maxlen=20)
_SEQ = itertools.count(1)


def setup_logging() -> None:
    """Ensure aiw.translate INFO logs appear in `docker logs aiw-api`."""
    lg = logging.getLogger("aiw.translate")
    if getattr(lg, "_aiw_handler", False):
        return
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s aiw.translate %(message)s"))
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    lg.propagate = False
    lg._aiw_handler = True   # type: ignore[attr-defined]


class TranslateDiag:
    """Per-session diagnostic timeline (exposed at GET /api/translate/logs and docker logs)."""

    def __init__(self, mode: str, target: str, voice: str, model: str):
        self.id = f"tr{next(_SEQ)}"
        self.started_at = time.time()
        self.ended_at = 0.0
        self.mode, self.target, self.voice, self.model = mode, target, voice, model
        self.n: dict[str, int] = {}
        self.events: deque = deque(maxlen=80)
        self.last_error = ""
        SESSIONS.append(self)

    def ev(self, text: str, warn: bool = False):
        dt = time.time() - self.started_at
        line = f"+{dt:.1f}s {text}"
        self.events.append(line)
        (log.warning if warn else log.info)("[%s] %s", self.id, text)

    def bump(self, k: str, by: int = 1) -> int:
        v = self.n.get(k, 0) + by
        self.n[k] = v
        return v

    def public(self) -> dict:
        return {
            "id": self.id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "mode": self.mode,
            "target": self.target,
            "voice": self.voice,
            "model": self.model,
            "counts": dict(self.n),
            "last_error": self.last_error,
            "events": list(self.events),
        }


LANGUAGES: list[dict[str, str]] = [
    {"code": "zh-Hans", "name": "中文（简体）", "native": "简体中文"},
    {"code": "en", "name": "英语", "native": "English"},
    {"code": "ja", "name": "日语", "native": "日本語"},
    {"code": "ko", "name": "韩语", "native": "한국어"},
    {"code": "zh-Hant", "name": "中文（繁体）", "native": "繁體中文"},
    {"code": "yue", "name": "粤语", "native": "粵語"},
    {"code": "fr", "name": "法语", "native": "Français"},
    {"code": "de", "name": "德语", "native": "Deutsch"},
    {"code": "es", "name": "西班牙语", "native": "Español"},
    {"code": "ru", "name": "俄语", "native": "Русский"},
    {"code": "th", "name": "泰语", "native": "ไทย"},
    {"code": "vi", "name": "越南语", "native": "Tiếng Việt"},
    {"code": "ar", "name": "阿拉伯语", "native": "العربية"},
    {"code": "pt", "name": "葡萄牙语", "native": "Português"},
    {"code": "it", "name": "意大利语", "native": "Italiano"},
    {"code": "id", "name": "印尼语", "native": "Bahasa Indonesia"},
    {"code": "ms", "name": "马来语", "native": "Bahasa Melayu"},
    {"code": "hi", "name": "印地语", "native": "हिन्दी"},
    {"code": "tr", "name": "土耳其语", "native": "Türkçe"},
]

LANG_NAME_MAP = {x["code"].lower(): x["name"] for x in LANGUAGES}
# Gemini 4 Live Translate uses BCP-47 script tags (zh-Hans / zh-Hant) rather than zh-CN / zh-TW
LANG_ALIASES = {
    "zh": "zh-Hans",
    "zh-cn": "zh-Hans",
    "zh-sg": "zh-Hans",
    "cmn": "zh-Hans",
    "cmn-cn": "zh-Hans",
    "zh-tw": "zh-Hant",
    "zh-hk": "zh-Hant",
    "yue-hk": "yue",
}
_BCP47_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8}){0,2}$")


def norm_lang(code: Any, default: str = "zh-Hans") -> str:
    s = str(code or "").strip().replace("_", "-")
    if s.lower() == "auto":
        return "auto"
    if not s or not _BCP47_RE.match(s):
        return default
    alias = LANG_ALIASES.get(s.lower())
    if alias:
        return alias
    for item in LANGUAGES:
        if item["code"].lower() == s.lower():
            return item["code"]
    return s


def lang_label(code: str) -> str:
    if (code or "").lower() == "auto":
        return "自动检测"
    return LANG_NAME_MAP.get((code or "").lower(), code or "")


def _lang_script(code: str) -> str:
    c = norm_lang(code, "").lower()
    if c.startswith("zh") or c == "yue":
        return "han"
    if c == "ja":
        return "ja"
    if c == "ko":
        return "ko"
    if c == "ru":
        return "cyrl"
    if c == "ar":
        return "arab"
    if c == "th":
        return "thai"
    if c == "hi":
        return "deva"
    return "latin"


def _script_counts(text: str) -> dict[str, int]:
    cnt = {"han": 0, "kana": 0, "ko": 0, "cyrl": 0, "arab": 0, "thai": 0, "deva": 0, "latin": 0}
    for ch in text:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF:
            cnt["kana"] += 1
        elif 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            cnt["han"] += 1
        elif 0xAC00 <= o <= 0xD7AF or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
            cnt["ko"] += 1
        elif 0x0400 <= o <= 0x04FF:
            cnt["cyrl"] += 1
        elif 0x0600 <= o <= 0x06FF:
            cnt["arab"] += 1
        elif 0x0E00 <= o <= 0x0E7F:
            cnt["thai"] += 1
        elif 0x0900 <= o <= 0x097F:
            cnt["deva"] += 1
        elif ("A" <= ch <= "Z") or ("a" <= ch <= "z") or (0x00C0 <= o <= 0x024F):
            cnt["latin"] += 1
    return cnt


def detect_side_for_text(text: str, lang_a: str, lang_b: str) -> Optional[str]:
    """Return 'a' if text script matches lang_a, 'b' if it matches lang_b, or None if ambiguous / same-script."""
    if not text or not lang_a or not lang_b:
        return None
    sa, sb = _lang_script(lang_a), _lang_script(lang_b)
    if sa == sb:
        return None
    pair = {sa, sb}
    c = _script_counts(text)
    dom: Optional[str] = None
    if "ja" in pair and c["kana"] >= 1:
        dom = "ja"
    elif "ko" in pair and c["ko"] >= 1:
        dom = "ko"
    elif "cyrl" in pair and c["cyrl"] >= 2:
        dom = "cyrl"
    elif "arab" in pair and c["arab"] >= 2:
        dom = "arab"
    elif "thai" in pair and c["thai"] >= 2:
        dom = "thai"
    elif "deva" in pair and c["deva"] >= 2:
        dom = "deva"
    elif "han" in pair and c["han"] >= 1:
        if "latin" in pair:
            dom = "han" if c["han"] * 3 >= c["latin"] else "latin"
        else:
            dom = "han"
    elif "ja" in pair and c["han"] >= 1 and "han" not in pair:
        if "latin" in pair:
            dom = "ja" if c["han"] * 3 >= c["latin"] else "latin"
        else:
            dom = "ja"
    elif "latin" in pair and c["latin"] >= 2:
        dom = "latin"
    if dom == sa:
        return "a"
    if dom == sb:
        return "b"
    return None


def _merge_transcript(existing: str, chunk: str) -> str:
    """Safely merge streaming transcription fragments (supports both delta and cumulative chunks)."""
    if not chunk:
        return existing
    if not existing:
        return chunk
    if chunk.startswith(existing):
        return chunk
    if existing.endswith(chunk) and len(chunk) >= 4:
        return existing
    return existing + chunk


def pcm16_rms(b64: str) -> float:
    """Fast normalized RMS [0.0, 1.0] for base64-encoded PCM16 little-endian audio."""
    try:
        raw = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return 0.0
    n = len(raw) // 2
    if n <= 0:
        return 0.0
    arr = array.array("h")
    arr.frombytes(raw[: n * 2])
    if sys.byteorder == "big":
        arr.byteswap()
    sq = sum(v * v for v in arr)
    return math.sqrt(sq / n) / 32768.0


def translate_config(store, secrets) -> dict:
    """Derive Live Translate settings from the existing Gemini Live config (no extra key needed)."""
    cfg = OM.with_defaults(OM.config(store, secrets))
    m = (store.kv_get("models", {}) or {}) if store is not None else {}
    tmodel = str(m.get("omni_gemini_translate_model") or "").strip() or DEFAULT_TRANSLATE_MODEL
    if tmodel.startswith("models/"):
        tmodel = tmodel[7:]
    return {
        **cfg,
        "translate_model": tmodel,
        "translate_enabled": bool(cfg.get("gemini_key")),
    }


def public_status(cfg: dict) -> dict:
    en = bool(cfg.get("translate_enabled"))
    out = {
        "enabled": en,
        "model": cfg.get("translate_model") or DEFAULT_TRANSLATE_MODEL,
        "languages": LANGUAGES,
        "voices": ["original"] + list(OM.GEMINI_VOICES),
        "default_voice": "original",
        "echo_gate": OM.echo_gate_on(cfg),
        "max_minutes": int(float(cfg.get("max_seconds") or 1800) // 60),
        "supports_auto_bidir": True,
    }
    if not en:
        out["message"] = "实时翻译需要 Gemini API Key：请在「设置 › 模型 › 视频通话」中配置 Gemini Key 或选择 Gemini 供应商。"
    return out


def build_system_instruction(glossary: str = "", style: str = "") -> str:
    """Optional concise instruction for domain terms or speaking register (gemini-4-live-translate supports style/glossary)."""
    parts: list[str] = []
    st = str(style or "").strip()[:300]
    gl = str(glossary or "").strip()[:1000]
    if st:
        parts.append(f"Translation style: {st}")
    if gl:
        parts.append(f"Terminology and proper nouns to preserve or translate consistently:\n{gl}")
    return "\n".join(parts).strip()


def build_setup(cfg: dict, target_lang: str, voice: str = "original", echo_target: bool = False,
                glossary: str = "", style: str = "", handle: str = "", minimal: bool = False) -> dict:
    """Build the BidiGenerateContent setup payload for gemini-4-live-translate (v1beta wire format).
    - translationConfig MUST be nested inside generationConfig alongside responseModalities / speechConfig.
    - inputAudioTranscription / outputAudioTranscription sit at the root of setup.
    - Omits speechConfig when voice is 'original' / '' to enable instant voice replication.
    - Omits tools and proactivity (unsupported on gemini-4-live-translate).
    """
    model = str(cfg.get("translate_model") or DEFAULT_TRANSLATE_MODEL).strip()
    gen_cfg: dict[str, Any] = {
        "responseModalities": ["AUDIO"],
        "translationConfig": {
            "targetLanguageCode": norm_lang(target_lang),
            "echoTargetLanguage": bool(echo_target),
        },
    }
    v = str(voice or "").strip()
    if v and v.lower() != "original":
        gen_cfg["speechConfig"] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v}}}
    s: dict[str, Any] = {
        "model": model if model.startswith("models/") else "models/" + model,
        "generationConfig": gen_cfg,
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
    }
    if not minimal:
        # Let gemini-4-live-translate use its built-in simultaneous-translation VAD so quieter/distant speech works.
        s["contextWindowCompression"] = {"slidingWindow": {}}
        s["sessionResumption"] = {"handle": handle} if handle else {}
    instr = build_system_instruction(glossary, style)
    if instr:
        s["systemInstruction"] = {"parts": [{"text": instr}]}
    return {"setup": s}


@dataclass
class _UpstreamStream:
    """State for one upstream Gemini Live Translate WebSocket stream."""
    side: str          # "a" or "b"
    src_lang: str      # expected source language code ("" / "auto" in single-target mode)
    target: str        # targetLanguageCode sent in setup
    ws: Any = None
    reader: Optional[asyncio.Task] = None
    reconnecting: Optional[asyncio.Task] = None
    handle: str = ""
    reconnects: int = 0
    stream_open: bool = False
    minimal_setup: bool = False
    heard: str = ""
    said: str = ""


class LiveTranslateSession:
    """Live translation session bridging client WebSocket <-> 1 (single-target) or 2 (auto bidirectional)
    Gemini 4 Live Translate BidiGenerateContent upstream streams."""

    MAX_RECONNECTS = 20
    PENDING_MAX = 60
    SILENCE_FLUSH_SEC = 1.0
    POST_FLUSH_HOLD_SEC = 1.4

    def __init__(self, cfg: dict, emit: Callable[[dict], Awaitable[None]],
                 mode: str = "simultaneous", target: str = "zh-Hans", side: str = "a",
                 lang_a: str = "", lang_b: str = "", auto_bidir: bool = False,
                 voice: str = "original", echo_target: bool = False, audio_out: bool = True,
                 glossary: str = "", style: str = "",
                 usage_sink: Optional[Callable[[dict], None]] = None):
        self.cfg = OM.with_defaults(cfg)
        self.emit = emit
        self.usage_sink = usage_sink
        self.mode = mode if mode in ("simultaneous", "face_to_face") else "simultaneous"
        self.side = "b" if str(side or "").lower() == "b" else "a"
        self.target = norm_lang(target, "zh-Hans")
        if self.target == "auto":
            self.target = "zh-Hans"
        self.lang_a = norm_lang(lang_a, "") if lang_a else ""
        self.lang_b = norm_lang(lang_b, "") if lang_b else ""
        self.auto_bidir = self._can_bidir(auto_bidir, self.lang_a, self.lang_b)
        self.voice = str(voice or "original").strip() or "original"
        self.echo_target = bool(echo_target)
        self.audio_out = bool(audio_out)
        self.glossary = str(glossary or "").strip()[:1000]
        self.style = str(style or "").strip()[:300]
        self.model = str(self.cfg.get("translate_model") or DEFAULT_TRANSLATE_MODEL)

        self.streams: dict[str, _UpstreamStream] = {}
        self.opened: set = set()
        self.closed = False
        self.switching = False
        self.pending: list[str] = []
        self.turns: list[dict] = []
        self.started_at = time.time()
        self.last_audio_in = 0.0
        self.meter = OM.LiveUsageMeter()
        self.usage_batch = {"in": 0, "out": 0}
        self.usage_flushed = time.time()
        self.dead = ""
        self.dead_evt = asyncio.Event()
        self._lock = asyncio.Lock()

        # Dual-stream turn arbitration state
        self._active_out_side: Optional[str] = None
        self._hinted_side: Optional[str] = None
        self._turn_source_text: str = ""
        self._turn_source_side: str = self.side

        # Silence-boundary auto-flush state (ensures Gemini flushes turns live while speaking, not only on Stop)
        self._noise_floor: float = 0.004
        self._voiced: bool = False
        self._quiet_since: float = 0.0
        self._post_flush_hold: bool = False
        self._post_flush_until: float = 0.0
        self._preroll: deque[str] = deque(maxlen=6)

        diag_target = f"{self.lang_a}<->{self.lang_b}" if self.auto_bidir else self.target
        self.diag = TranslateDiag(self.mode, diag_target, self.voice, self.model)

    @staticmethod
    def _can_bidir(want: Any, la: str, lb: str) -> bool:
        return bool(want) and bool(la) and bool(lb) and la != "auto" and lb != "auto" and la.lower() != lb.lower()

    @property
    def stream_open(self) -> bool:
        return any(st.stream_open for st in self.streams.values())

    def _build_stream_specs(self) -> dict[str, _UpstreamStream]:
        if self.auto_bidir:
            return {
                "a": _UpstreamStream(side="a", src_lang=self.lang_a, target=self.lang_b),
                "b": _UpstreamStream(side="b", src_lang=self.lang_b, target=self.lang_a),
            }
        src = ""
        if self.lang_a and self.lang_b and self.lang_a != "auto":
            src = self.lang_a if self.side == "a" else self.lang_b
        return {
            self.side: _UpstreamStream(side=self.side, src_lang=src, target=self.target),
        }

    def url(self) -> str:
        return OM.with_key(OM.gemini_url_for(self.cfg["gemini_url"]), self.cfg["gemini_key"])

    def _setup_for(self, st: _UpstreamStream, handle: str = "") -> dict:
        # In dual-stream auto-bidirectional mode, echoTargetLanguage MUST be False so each stream skips its own target
        echo = False if self.auto_bidir else self.echo_target
        return build_setup(self.cfg, st.target, self.voice, echo, self.glossary, self.style,
                           handle=handle, minimal=st.minimal_setup)

    async def _open_stream(self, st: _UpstreamStream, handle: str = ""):
        try:
            return await self._open_stream_once(st, handle)
        except RuntimeError as e:
            msg = str(e)
            self.diag.last_error = msg[:200]
            if re.search(r"language|targetLanguage|target_language|locale|code", msg, re.I):
                alt = {"zh-Hans": "zh", "zh": "zh-CN", "zh-Hant": "zh-TW", "yue": "zh-HK"}.get(st.target)
                if alt:
                    self.diag.ev(f"[{st.side}] target {st.target} rejected ({msg[:100]}), retrying with {alt}", warn=True)
                    st.target = alt
                    if not self.auto_bidir:
                        self.target = alt
                        self.diag.target = alt
                    return await self._open_stream_once(st, "")
            if st.minimal_setup or not re.search(r"Unknown name|Invalid|unsupported|realtimeInputConfig|contextWindowCompression|sessionResumption", msg, re.I):
                raise
            self.diag.ev(f"[{st.side}] setup rejected optional fields ({msg[:120]}), retrying minimal", warn=True)
            st.minimal_setup = True
            return await self._open_stream_once(st, "")

    async def _open_stream_once(self, st: _UpstreamStream, handle: str = ""):
        t = float(self.cfg.get("gemini_timeout") or 8.0)
        hdr = {"x-goog-api-key": self.cfg["gemini_key"]} if self.cfg.get("gemini_key") else {}
        self.diag.ev(f"[{st.side}] opening model={self.model} target={st.target} bidir={self.auto_bidir} voice={self.voice} minimal={st.minimal_setup}")
        ws = await OM.ws_open(self.url(), hdr, t, self.cfg.get("proxy") or "")
        self.opened.add(ws)
        try:
            await ws.send(json.dumps(self._setup_for(st, handle), ensure_ascii=False))
            self.diag.ev(f"[{st.side}] setup sent, waiting setupComplete")
            end = time.time() + t
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(0.1, end - time.time()))
                except asyncio.TimeoutError:
                    raise RuntimeError("等 Gemini 翻译连接就绪超时")
                except Exception as e:  # noqa: BLE001
                    raise RuntimeError("Gemini 拒绝了翻译连接：" + OM._close_reason(e)) from e
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                if "setupComplete" in ev:
                    self.diag.ev(f"[{st.side}] setupComplete received")
                    return ws, bool(handle)
                if "error" in ev:
                    raise RuntimeError(str(ev["error"])[:200])
                await self._on_stream(st, ev)
        except BaseException:
            await self._close_ws(ws)
            raise

    def _install_stream(self, st: _UpstreamStream, ws, resumed: bool):
        self.meter.open(id(ws), resumed)
        st.ws = ws
        st.reader = asyncio.create_task(self._read_stream(st, ws))

    async def _open_all_streams(self):
        specs = self._build_stream_specs()
        self.streams = specs
        opened_pairs = await asyncio.gather(*(self._open_stream(st) for st in specs.values()))
        for st, (ws, resumed) in zip(specs.values(), opened_pairs):
            if self.closed:
                await self._close_ws(ws)
                raise RuntimeError("会话已结束")
            self._install_stream(st, ws, resumed)

    async def _close_all_streams(self):
        old_streams = list(self.streams.values())
        self.streams = {}
        for st in old_streams:
            if st.reconnecting is not None and not st.reconnecting.done():
                st.reconnecting.cancel()
            if st.reader is not None and not st.reader.done():
                st.reader.cancel()
            if st.ws is not None:
                ws, st.ws = st.ws, None
                await self._close_ws(ws)

    async def start(self) -> dict:
        await self._open_all_streams()
        return {
            "type": "ready",
            "model": self.model,
            "mode": self.mode,
            "target": self.target,
            "lang_a": self.lang_a,
            "lang_b": self.lang_b,
            "auto_bidir": self.auto_bidir,
            "side": self.side,
            "voice": self.voice,
            "audio_out": self.audio_out,
            "echo_gate": OM.echo_gate_on(self.cfg),
            "max_seconds": int(self.cfg.get("max_seconds") or 1800),
        }

    async def switch_target(self, target: str, side: Optional[str] = None,
                            lang_a: Optional[str] = None, lang_b: Optional[str] = None,
                            auto_bidir: Optional[bool] = None,
                            voice: Optional[str] = None, echo_target: Optional[bool] = None,
                            glossary: Optional[str] = None, style: Optional[str] = None,
                            audio_out: Optional[bool] = None) -> dict:
        """Switch target language / language pair / voice / glossary live without dropping the client WebSocket."""
        async with self._lock:
            if self.closed:
                raise RuntimeError("会话已结束")
            new_target = norm_lang(target, self.target)
            if new_target == "auto":
                new_target = self.target
            new_side = ("b" if str(side).lower() == "b" else "a") if side is not None else self.side
            new_la = norm_lang(lang_a, "") if lang_a is not None else self.lang_a
            new_lb = norm_lang(lang_b, "") if lang_b is not None else self.lang_b
            want_bidir = self.auto_bidir if auto_bidir is None else bool(auto_bidir)
            new_bidir = self._can_bidir(want_bidir, new_la, new_lb)
            new_voice = (str(voice).strip() or "original") if voice is not None else self.voice
            new_echo = bool(echo_target) if echo_target is not None else self.echo_target
            new_glossary = str(glossary).strip()[:1000] if glossary is not None else self.glossary
            new_style = str(style).strip()[:300] if style is not None else self.style
            if audio_out is not None:
                self.audio_out = bool(audio_out)

            need_reopen = (
                new_bidir != self.auto_bidir
                or (new_bidir and (new_la != self.lang_a or new_lb != self.lang_b))
                or (not new_bidir and new_target != self.target)
                or new_voice != self.voice
                or (not new_bidir and new_echo != self.echo_target)
                or new_glossary != self.glossary
                or new_style != self.style
                or not self.streams
            )
            await self._finalize_turn()
            self.target = new_target
            self.side = new_side
            self.lang_a = new_la
            self.lang_b = new_lb
            self.auto_bidir = new_bidir
            self.voice = new_voice
            self.echo_target = new_echo
            self.glossary = new_glossary
            self.style = new_style
            self.diag.target = f"{self.lang_a}<->{self.lang_b}" if self.auto_bidir else self.target

            if need_reopen:
                self.switching = True
                try:
                    await self._close_all_streams()
                    await self._open_all_streams()
                    await self._flush_pending()
                finally:
                    self.switching = False
            elif not self.auto_bidir and self.streams:
                # Re-key single stream if only side changed
                only = next(iter(self.streams.values()))
                if only.side != self.side:
                    only.side = self.side
                    self.streams = {self.side: only}

            ev = {
                "type": "switched",
                "target": self.target,
                "lang_a": self.lang_a,
                "lang_b": self.lang_b,
                "auto_bidir": self.auto_bidir,
                "side": self.side,
                "voice": self.voice,
                "audio_out": self.audio_out,
            }
            await self.emit(ev)
            return ev

    async def _send_audio_chunk_raw(self, b64: str):
        payload = {"realtimeInput": {"audio": {"data": b64, "mimeType": f"audio/pcm;rate={OM.IN_RATE}"}}}
        for st in list(self.streams.values()):
            if await self._send_stream(st, payload):
                st.stream_open = True

    async def send_audio(self, b64: str):
        if self.closed or not b64:
            return
        now = time.time()
        self.last_audio_in = now
        n = self.diag.bump("audio_in")
        if n == 1:
            self.diag.ev("first audio_in chunk from client")
        elif n % 100 == 0:
            self.diag.ev(
                f"audio_in={n} up_msgs={self.diag.n.get('up_msgs', 0)} "
                f"tr_chunks={self.diag.n.get('translation_chunks', 0)} out_audio={self.diag.n.get('audio_out', 0)}"
            )
        if not self.streams or self.switching or all(st.ws is None for st in self.streams.values()):
            self.pending.append(b64)
            if len(self.pending) > self.PENDING_MAX:
                self.pending = self.pending[-self.PENDING_MAX:]
            return

        # Adaptive speech-to-silence boundary detection:
        # Continuously streaming audio from iOS keeps the socket busy, so we detect speech followed by >= 1.0s
        # of silence and emit audioStreamEnd so Gemini flushes translated text & audio live mid-session!
        rms = pcm16_rms(b64)
        if not self._voiced and rms > 0.0:
            self._noise_floor = self._noise_floor * 0.96 + min(rms, 0.045) * 0.04
        voice_thr = max(0.012, min(0.055, self._noise_floor * 2.8))
        quiet_thr = max(0.007, min(0.035, self._noise_floor * 1.9))

        if rms >= voice_thr:
            self._voiced = True
            self._quiet_since = 0.0
            if self._post_flush_hold:
                self._post_flush_hold = False
                while self._preroll:
                    await self._send_audio_chunk_raw(self._preroll.popleft())
            await self._send_audio_chunk_raw(b64)
            return

        if self._voiced:
            await self._send_audio_chunk_raw(b64)
            if rms < quiet_thr:
                if self._quiet_since == 0.0:
                    self._quiet_since = now
                elif now - self._quiet_since >= self.SILENCE_FLUSH_SEC:
                    await self.send_audio_end()
                    fc = self.diag.bump("auto_flush")
                    if fc <= 5 or fc % 10 == 0:
                        self.diag.ev(f"silence auto-flush #{fc} (rms={rms:.4f}, floor={self._noise_floor:.4f})")
                    self._voiced = False
                    self._quiet_since = 0.0
                    self._post_flush_hold = True
                    self._post_flush_until = now + self.POST_FLUSH_HOLD_SEC
                    self._preroll.clear()
            else:
                self._quiet_since = 0.0
            return

        if self._post_flush_hold:
            if now < self._post_flush_until and rms < quiet_thr:
                self._preroll.append(b64)
                return
            self._post_flush_hold = False
            while self._preroll:
                await self._send_audio_chunk_raw(self._preroll.popleft())

        await self._send_audio_chunk_raw(b64)

    async def send_audio_end(self):
        if self.closed:
            return
        for st in list(self.streams.values()):
            if st.ws is not None and st.stream_open:
                st.stream_open = False
                await self._send_stream(st, {"realtimeInput": {"audioStreamEnd": True}})

    async def _flush_pending(self):
        while self.pending and self.streams and not self.closed:
            chunk = self.pending.pop(0)
            await self._send_audio_chunk_raw(chunk)

    async def _send_stream(self, st: _UpstreamStream, msg: dict) -> bool:
        ws = st.ws
        if ws is None or self.closed:
            return False
        try:
            await asyncio.wait_for(ws.send(json.dumps(msg, ensure_ascii=False)), 5.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _read_stream(self, st: _UpstreamStream, ws):
        err: Optional[BaseException] = None
        try:
            async for raw in ws:
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    await self._on_stream(st, ev)
                    self._observe_usage(ws, ev)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.warning("translate handler error [%s]: %s", st.side, type(e).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            err = e
        self._commit_usage_delta(self.meter.close(id(ws)))
        code, reason = OM._close_info(ws, err)
        self.opened.discard(ws)
        if ws is not st.ws or self.closed or self.switching:
            return
        if OM.fatal_close(code, reason):
            await self._fail(f"Gemini 翻译连接断开：{code} {reason[:160]}".strip())
            return
        self._schedule_reconnect(st)

    def _schedule_reconnect(self, st: _UpstreamStream):
        if self.closed or self.switching:
            return
        if st.reconnecting is not None and not st.reconnecting.done():
            return
        st.reconnecting = asyncio.create_task(self._do_reconnect(st))

    async def _do_reconnect(self, st: _UpstreamStream):
        async with self._lock:
            if self.closed or self.switching or self.streams.get(st.side) is not st:
                return
            if st.reconnects >= self.MAX_RECONNECTS:
                await self._fail("翻译连接多次中断，已停止")
                return
            st.reconnects += 1
            old = st.ws
            st.ws = None
            if old is not None:
                await self._close_ws(old)
            ws = None
            resumed = False
            if st.handle:
                try:
                    ws, resumed = await self._open_stream(st, st.handle)
                except Exception:  # noqa: BLE001
                    st.handle = ""
            if ws is None:
                try:
                    ws, resumed = await self._open_stream(st)
                except Exception as e:  # noqa: BLE001
                    await self._fail(f"Gemini 翻译重连失败：{str(e)[:180]}")
                    return
            if self.closed or self.streams.get(st.side) is not st:
                await self._close_ws(ws)
                return
            self._install_stream(st, ws, resumed)
            await self._flush_pending()

    def _can_claim_output(self, st: _UpstreamStream, out_text: str = "") -> bool:
        """Decide whether stream `st` is allowed to emit translation / audio for the current turn."""
        if not self.auto_bidir:
            return True
        if self._active_out_side is not None:
            return st.side == self._active_out_side
        # If output text clearly matches the SOURCE script instead of target script (stray echo), ignore it
        if out_text and len(out_text.strip()) >= 4 and st.src_lang:
            out_side = detect_side_for_text(out_text, st.src_lang, st.target)
            if out_side == "a":
                return False
        # If inputTranscription already strongly identified the speaker's language, honor that stream
        if self._hinted_side is not None and st.side != self._hinted_side:
            return False
        self._active_out_side = st.side
        self.diag.ev(f"turn locked -> {st.side} ({st.src_lang}->{st.target})")
        return True

    def _reset_turn_state(self):
        for s in self.streams.values():
            s.heard = ""
            s.said = ""
        self._active_out_side = None
        self._hinted_side = None
        self._turn_source_text = ""
        self._turn_source_side = self.side

    async def _on_stream(self, st: _UpstreamStream, ev: dict):
        if "sessionResumptionUpdate" in ev:
            u = ev["sessionResumptionUpdate"] or {}
            if u.get("resumable") and u.get("newHandle"):
                st.handle = str(u["newHandle"])
        if "goAway" in ev and st.ws is not None and not self.switching:
            self._schedule_reconnect(st)
        sc = ev.get("serverContent")
        if not isinstance(sc, dict):
            return
        m = self.diag.bump("up_msgs")
        if m == 1:
            self.diag.ev(f"[{st.side}] first serverContent keys={sorted(sc.keys())}")

        # 1. Input transcription (speaker's live source words)
        it = sc.get("inputTranscription") or sc.get("interimInputTranscription")
        if isinstance(it, dict) and it.get("text"):
            sc_n = self.diag.bump("source_chunks")
            st.heard = _merge_transcript(st.heard, str(it["text"]))
            txt = st.heard.strip()
            if sc_n == 1:
                self.diag.ev(f"[{st.side}] first source: {txt[:60]}")
            if txt:
                if not self.auto_bidir:
                    self._turn_source_text = txt
                    self._turn_source_side = st.side
                    await self.emit({
                        "type": "source", "text": txt, "final": False,
                        "side": st.side, "src_lang": st.src_lang, "target": st.target,
                    })
                else:
                    hint = detect_side_for_text(txt, self.lang_a, self.lang_b)
                    if hint is not None and self._active_out_side is None:
                        self._hinted_side = hint
                    chosen_side = self._active_out_side or self._hinted_side or "a"
                    chosen_st = self.streams.get(chosen_side, st)
                    # Emit from whichever stream has the fresher/longer ASR for the chosen side
                    if st.side == chosen_side or len(txt) > len(self._turn_source_text):
                        self._turn_source_text = txt
                        self._turn_source_side = chosen_st.side
                        await self.emit({
                            "type": "source", "text": txt, "final": False,
                            "side": chosen_st.side, "src_lang": chosen_st.src_lang, "target": chosen_st.target,
                        })

        # 2. Interruption (new speaker barged in)
        if sc.get("interrupted"):
            if not self.auto_bidir or self._active_out_side in (None, st.side):
                self.diag.bump("interrupts")
                await self.emit({"type": "speech_started"})
                await self._finalize_turn(cut=True, only_side=st.side if not self.auto_bidir else self._active_out_side)

        # 3. Model audio & fallback text parts
        mt = sc.get("modelTurn")
        if isinstance(mt, dict):
            for part in mt.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                d = part.get("inlineData")
                if isinstance(d, dict) and d.get("data") and str(d.get("mimeType") or "audio/pcm").startswith("audio"):
                    if self._can_claim_output(st) and self.audio_out:
                        self.diag.bump("audio_out")
                        await self.emit({
                            "type": "audio", "data": d["data"],
                            "side": st.side, "src_lang": st.src_lang, "target": st.target,
                        })
                elif part.get("text") and not part.get("thought") and not sc.get("outputTranscription"):
                    cand = _merge_transcript(st.said, str(part["text"]))
                    if self._can_claim_output(st, cand):
                        st.said = cand
                        tc_n = self.diag.bump("translation_chunks")
                        if tc_n == 1:
                            self.diag.ev(f"[{st.side}] first translation: {st.said.strip()[:60]}")
                        await self.emit({
                            "type": "translation", "text": st.said.strip(), "final": False,
                            "side": st.side, "src_lang": st.src_lang, "target": st.target,
                        })

        # 4. Output transcription (live translated captions)
        ot = sc.get("outputTranscription")
        if isinstance(ot, dict) and ot.get("text"):
            cand = _merge_transcript(st.said, str(ot["text"]))
            if self._can_claim_output(st, cand):
                st.said = cand
                tc_n = self.diag.bump("translation_chunks")
                if tc_n == 1:
                    self.diag.ev(f"[{st.side}] first translation: {st.said.strip()[:60]}")
                await self.emit({
                    "type": "translation", "text": st.said.strip(), "final": False,
                    "side": st.side, "src_lang": st.src_lang, "target": st.target,
                })

        # 5. Turn complete
        if sc.get("turnComplete"):
            if not self.auto_bidir:
                self.diag.bump("turns")
                await self._finalize_turn(only_side=st.side)
                await self.emit({"type": "turn_complete", "side": st.side, "src_lang": st.src_lang, "target": st.target})
            else:
                if self._active_out_side == st.side:
                    self.diag.bump("turns")
                    await self._finalize_turn(only_side=st.side)
                    await self.emit({"type": "turn_complete", "side": st.side, "src_lang": st.src_lang, "target": st.target})
                else:
                    # Non-winning stream finished silently — clear only its own buffers without disturbing active turn
                    st.heard = ""
                    st.said = ""

    async def _finalize_turn(self, cut: bool = False, only_side: Optional[str] = None):
        if not self.streams:
            self._reset_turn_state()
            return
        if only_side and only_side in self.streams:
            st = self.streams[only_side]
        elif self._active_out_side and self._active_out_side in self.streams:
            st = self.streams[self._active_out_side]
        else:
            st = next((s for s in self.streams.values() if s.said.strip()), None) or next(iter(self.streams.values()))

        src = (st.heard.strip() or self._turn_source_text.strip())
        tr = st.said.strip()
        if src:
            await self.emit({
                "type": "source", "text": src, "final": True,
                "side": st.side, "src_lang": st.src_lang, "target": st.target,
            })
        if tr:
            out = tr + ("…" if cut else "")
            await self.emit({
                "type": "translation", "text": out, "final": True,
                "side": st.side, "src_lang": st.src_lang, "target": st.target,
            })
            tr = out
        if src or tr:
            self.turns.append({
                "side": st.side,
                "src_lang": st.src_lang,
                "target": st.target,
                "source": src,
                "translation": tr,
                "at": time.time(),
            })
        self._reset_turn_state()

    def _observe_usage(self, ws, ev: dict):
        u = OM.gemini_usage(ev.get("usageMetadata"))
        if u is not None:
            for d in self.meter.observe(id(ws), u):
                self._commit_usage_delta(d)
        sc = ev.get("serverContent")
        if isinstance(sc, dict) and sc.get("turnComplete"):
            self._commit_usage_delta(self.meter.commit(id(ws)))

    def _commit_usage_delta(self, d: Optional[dict]):
        if not d:
            return
        self.usage_batch["in"] += int(d.get("in") or 0)
        self.usage_batch["out"] += int(d.get("out") or 0)
        if time.time() - self.usage_flushed >= 30.0:
            self.flush_usage()

    def flush_usage(self):
        b, self.usage_batch = self.usage_batch, {"in": 0, "out": 0}
        self.usage_flushed = time.time()
        if self.usage_sink is None or os.environ.get("AIW_USAGE", "1") == "0":
            return
        if b["in"] or b["out"]:
            try:
                self.usage_sink({"model": self.model, "role": "translate", "task_id": "",
                                 "input": b["in"], "output": b["out"]})
            except Exception as e:  # noqa: BLE001
                log.warning("translate usage record: %s", type(e).__name__)

    async def _fail(self, message: str):
        if self.closed:
            return
        self.dead = message
        self.dead_evt.set()
        await self.emit({"type": "error", "message": message, "code": "upstream_closed"})

    async def _close_ws(self, ws):
        self.opened.discard(ws)
        try:
            await asyncio.wait_for(ws.close(), 2.0)
        except Exception:  # noqa: BLE001
            tr = getattr(ws, "transport", None)
            if tr is not None:
                try:
                    tr.abort()
                except Exception:  # noqa: BLE001
                    pass

    async def close(self):
        if self.closed:
            return
        self.closed = True
        await self._close_all_streams()
        for ws in list(self.opened):
            await self._close_ws(ws)
        self.flush_usage()
        self.diag.ended_at = time.time()
        self.diag.ev(f"closed counts={self.diag.n}")


def format_saved_transcript(items: list[dict], mode: str, target: str,
                            lang_a: str = "", lang_b: str = "", auto_bidir: bool = False) -> str:
    title = "🌐 实时同声传译记录" if mode != "face_to_face" else "🌐 面对面实时翻译记录"
    if auto_bidir and lang_a and lang_b:
        hdr_lang = f"双向互译：{lang_label(lang_a)} ⇄ {lang_label(lang_b)}"
    else:
        hdr_lang = f"目标语言：{lang_label(target)}"
    lines = [f"{title}（{hdr_lang}，共 {len(items)} 条）", ""]
    for it in items:
        src = str(it.get("source") or "").strip()
        tr = str(it.get("translation") or "").strip()
        if not src and not tr:
            continue
        who = ""
        if mode == "face_to_face":
            who = "【我】" if it.get("side") == "a" else "【对方】"
        elif it.get("src_lang") and it.get("target"):
            who = f"【{lang_label(str(it.get('src_lang')))}→{lang_label(str(it.get('target')))}】"
        if src:
            lines.append(f"{who}原文：{src}")
        if tr:
            lines.append(f"{who}译文：{tr}")
        lines.append("")
    return "\n".join(lines).strip()


def mount(app, store, secrets, chat, auth, ws_ok) -> None:
    setup_logging()

    @app.get("/api/translate/status", dependencies=[Depends(auth)])
    async def translate_status():
        return public_status(translate_config(store, secrets))

    @app.get("/api/translate/logs", dependencies=[Depends(auth)])
    async def translate_logs():
        """Recent live-translate session timelines & counters for troubleshooting."""
        return {
            "sessions": [s.public() for s in reversed(SESSIONS)],
            "log_hint": "docker logs aiw-api 2>&1 | grep 'aiw.translate'",
        }

    @app.websocket("/ws/live-translate")
    async def ws_translate(ws: WebSocket):
        if not ws_ok(ws):
            await ws.close(code=4401)
            return
        await ws.accept()
        send_lock = asyncio.Lock()

        async def send(obj: dict):
            async with send_lock:
                await ws.send_text(json.dumps(obj, ensure_ascii=False))

        async def bye(reason: str, message: str = "", code: str = ""):
            try:
                if message:
                    await send({"type": "error", "message": message, **({"code": code} if code else {})})
                await send({"type": "ended", "reason": reason})
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

        cfg = translate_config(store, secrets)
        if not cfg.get("translate_enabled"):
            await bye("disabled", public_status(cfg).get("message", "未配置 Gemini API Key"), "disabled")
            return

        try:
            first = json.loads(await asyncio.wait_for(ws.receive_text(), 20))
        except Exception:  # noqa: BLE001
            await bye("timeout", "连接超时", "timeout")
            return
        if not isinstance(first, dict) or first.get("type") != "start":
            await bye("bad_start", "缺少 start 消息", "bad_start")
            return

        def _record(row: dict, _app=app):
            u = getattr(_app.state, "usage", None)
            if u is not None:
                u.record(row)

        sess = LiveTranslateSession(
            cfg, send,
            mode=str(first.get("mode") or "simultaneous"),
            target=str(first.get("target") or "zh-Hans"),
            side=str(first.get("side") or "a"),
            lang_a=str(first.get("lang_a") or ""),
            lang_b=str(first.get("lang_b") or ""),
            auto_bidir=bool(first.get("auto_bidir", False)),
            voice=str(first.get("voice") or "original"),
            echo_target=bool(first.get("echo_target", False)),
            audio_out=bool(first.get("audio_out", True)),
            glossary=str(first.get("glossary") or ""),
            style=str(first.get("style") or ""),
            usage_sink=_record,
        )
        try:
            ready = await sess.start()
            await send(ready)
        except Exception as e:  # noqa: BLE001
            log.warning("translate connect failed: %s", str(e)[:200])
            await sess.close()
            await bye("connect_failed", f"实时翻译连接失败：{str(e)[:200]}", "connect_failed")
            return

        deadline = time.time() + float(cfg.get("max_seconds") or 1800)
        reason = "stop"
        recv: Optional[asyncio.Task] = None
        dead_wait = asyncio.ensure_future(sess.dead_evt.wait())
        ready_at = time.time()
        no_mic_warned = False
        client_muted = False
        try:
            while True:
                left = deadline - time.time()
                if left <= 0:
                    reason = "max_length"
                    await send({"type": "error", "message": "已达单次翻译时长上限", "code": "max_length"})
                    break
                if sess.dead:
                    reason = "upstream_closed"
                    break
                if not no_mic_warned and not client_muted and sess.diag.n.get("audio_in", 0) == 0 and time.time() - ready_at >= 5.0:
                    no_mic_warned = True
                    sess.diag.ev("no audio_in received 5s after ready (mic stalled?)", warn=True)
                    await send({"type": "diag_warn", "code": "no_mic", "message": "服务器 5 秒未收到麦克风音频，正在自动重启麦克风"})
                if recv is None:
                    recv = asyncio.ensure_future(ws.receive_text())
                wait_s = min(2.0 if sess.stream_open else (5.0 if not no_mic_warned else 15.0), max(0.1, left))
                done, _ = await asyncio.wait({recv, dead_wait}, timeout=wait_s,
                                             return_when=asyncio.FIRST_COMPLETED)
                if recv not in done:
                    if sess.dead:
                        reason = "upstream_closed"
                        break
                    # Flush stream end after brief pause in incoming chunks
                    if sess.stream_open and sess.last_audio_in > 0 and time.time() - sess.last_audio_in > 1.5:
                        await sess.send_audio_end()
                    continue
                t_recv, recv = recv, None
                raw = t_recv.result()
                if len(raw) > MAX_MSG:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mt = msg.get("type")
                if mt == "audio":
                    d = msg.get("data")
                    if isinstance(d, str) and d:
                        await sess.send_audio(d)
                elif mt == "audio_end":
                    await sess.send_audio_end()
                elif mt == "set_target":
                    try:
                        await sess.switch_target(
                            target=str(msg.get("target") or sess.target),
                            side=msg.get("side"),
                            lang_a=msg.get("lang_a"),
                            lang_b=msg.get("lang_b"),
                            auto_bidir=msg.get("auto_bidir"),
                            voice=msg.get("voice"),
                            echo_target=msg.get("echo_target"),
                            glossary=msg.get("glossary"),
                            style=msg.get("style"),
                            audio_out=msg.get("audio_out"),
                        )
                    except Exception as e:  # noqa: BLE001
                        sess.diag.ev(f"switch_target failed: {str(e)[:160]}", warn=True)
                        await send({"type": "error", "message": f"切换翻译语言失败：{str(e)[:160]}", "code": "switch_failed"})
                elif mt == "audio_out":
                    sess.audio_out = bool(msg.get("enabled", True))
                elif mt == "mute":
                    client_muted = bool(msg.get("muted"))
                    if client_muted:
                        await sess.send_audio_end()
                elif mt == "save":
                    items = msg.get("items") if isinstance(msg.get("items"), list) else sess.turns
                    items = [x for x in items if isinstance(x, dict) and (str(x.get("source") or "").strip() or str(x.get("translation") or "").strip())]
                    if items and chat is not None:
                        body = format_saved_transcript(items, sess.mode, sess.target,
                                                       lang_a=sess.lang_a, lang_b=sess.lang_b, auto_bidir=sess.auto_bidir)
                        saved = chat.add("assistant", "text", body, {
                            "translate": {"model": sess.model, "mode": sess.mode, "target": sess.target,
                                          "lang_a": sess.lang_a, "lang_b": sess.lang_b, "auto_bidir": sess.auto_bidir,
                                          "turns": len(items), "seconds": int(time.time() - sess.started_at)}
                        })
                        mid = saved.get("id") if isinstance(saved, dict) else ""
                        await send({"type": "saved", "id": mid or "", "count": len(items)})
                    else:
                        await send({"type": "saved", "id": "", "count": 0})
                elif mt == "ping":
                    await send({"type": "pong"})
                elif mt in ("stop", "hangup"):
                    reason = "stop"
                    break
        except WebSocketDisconnect:
            reason = "disconnect"
        except Exception as e:  # noqa: BLE001
            log.warning("translate ws error: %s", type(e).__name__)
            reason = "error"
        finally:
            if recv is not None and not recv.done():
                recv.cancel()
            if not dead_wait.done():
                dead_wait.cancel()
            await sess.close()
            if reason != "disconnect":
                await bye(reason)
