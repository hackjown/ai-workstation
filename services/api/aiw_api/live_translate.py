"""v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate): real-time low-latency speech-to-speech translation over
the Gemini Live API (v1beta BidiGenerateContent).

Reuses omni_call.py's Gemini API key / relay URL / proxy routing, LiveUsageMeter token accounting, and WebSocket
opener so no extra API configuration is needed when Gemini 4 Live voice/video calling is already configured.

Client protocol:
  GET /api/translate/status   -> {enabled, model, languages, voices, echo_gate, message?}
  WS  /ws/live-translate?token=<API token>
    client -> {"type":"start", "mode":"simultaneous"|"face_to_face", "target":"zh-CN", "lang_a":"zh-CN",
               "lang_b":"en", "side":"a"|"b", "voice":"original"|"Puck"|..., "echo_target":false,
               "audio_out":true, "glossary":"", "style":""}
    client -> {"type":"audio", "data":"<base64 pcm16 16kHz mono>"}
    client -> {"type":"set_target", "target":"en", "side":"a"|"b", "voice"?:..., "echo_target"?:...,
               "glossary"?:..., "style"?:..., "audio_out"?:...}
    client -> {"type":"audio_out", "enabled":bool}
    client -> {"type":"mute", "muted":bool}
    client -> {"type":"save", "items"?:[{"side","source","translation","target"}]}
    client -> {"type":"ping"} | {"type":"stop"}

    server -> {"type":"ready", "model", "mode", "target", "side", "voice", "audio_out", "echo_gate", "max_seconds"}
    server -> {"type":"audio", "data":"<base64 pcm16 24kHz mono>", "side"}
    server -> {"type":"source", "text", "final":bool, "side"}
    server -> {"type":"translation", "text", "final":bool, "side", "target"}
    server -> {"type":"turn_complete", "side"}
    server -> {"type":"speech_started"}
    server -> {"type":"switched", "target", "side", "voice", "audio_out"}
    server -> {"type":"saved", "id"}
    server -> {"type":"pong"}
    server -> {"type":"error", "message", "code"?}
    server -> {"type":"ended", "reason"}
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
import itertools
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
    if not s or not _BCP47_RE.match(s):
        return default
    alias = LANG_ALIASES.get(s.lower())
    if alias:
        return alias
    # Canonical casing for common language codes
    for item in LANGUAGES:
        if item["code"].lower() == s.lower():
            return item["code"]
    return s


def lang_label(code: str) -> str:
    return LANG_NAME_MAP.get((code or "").lower(), code or "")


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
        # Note: Do NOT override realtimeInputConfig with START_SENSITIVITY_LOW here — let gemini-4-live-translate
        # use its built-in simultaneous-translation VAD so quieter/distant speech is detected accurately.
        s["contextWindowCompression"] = {"slidingWindow": {}}
        s["sessionResumption"] = {"handle": handle} if handle else {}
    instr = build_system_instruction(glossary, style)
    if instr:
        s["systemInstruction"] = {"parts": [{"text": instr}]}
    return {"setup": s}


class LiveTranslateSession:
    """One live translation session bridging client WebSocket <-> Gemini 4 Live Translate BidiGenerateContent."""

    MAX_RECONNECTS = 20
    PENDING_MAX = 60

    def __init__(self, cfg: dict, emit: Callable[[dict], Awaitable[None]],
                 mode: str = "simultaneous", target: str = "zh-Hans", side: str = "a",
                 voice: str = "original", echo_target: bool = False, audio_out: bool = True,
                 glossary: str = "", style: str = "",
                 usage_sink: Optional[Callable[[dict], None]] = None):
        self.cfg = OM.with_defaults(cfg)
        self.emit = emit
        self.usage_sink = usage_sink
        self.mode = mode if mode in ("simultaneous", "face_to_face") else "simultaneous"
        self.target = norm_lang(target, "zh-Hans")
        self.side = "b" if str(side or "").lower() == "b" else "a"
        self.voice = str(voice or "original").strip() or "original"
        self.echo_target = bool(echo_target)
        self.audio_out = bool(audio_out)
        self.glossary = str(glossary or "").strip()[:1000]
        self.style = str(style or "").strip()[:300]
        self.model = str(self.cfg.get("translate_model") or DEFAULT_TRANSLATE_MODEL)

        self.ws = None
        self.reader: Optional[asyncio.Task] = None
        self.reconnecting: Optional[asyncio.Task] = None
        self.opened: set = set()
        self.handle = ""
        self.closed = False
        self.switching = False
        self.reconnects = 0
        self.pending: list[str] = []
        self.heard = ""
        self.said = ""
        self.turns: list[dict] = []
        self.started_at = time.time()
        self.last_audio_in = 0.0
        self.stream_open = False
        self.meter = OM.LiveUsageMeter()
        self.usage_batch = {"in": 0, "out": 0}
        self.usage_flushed = time.time()
        self.dead = ""
        self.dead_evt = asyncio.Event()
        self._lock = asyncio.Lock()
        self.minimal_setup = False
        self.diag = TranslateDiag(self.mode, self.target, self.voice, self.model)

    def url(self) -> str:
        return OM.with_key(OM.gemini_url_for(self.cfg["gemini_url"]), self.cfg["gemini_key"])

    def setup(self, handle: str = "") -> dict:
        return build_setup(self.cfg, self.target, self.voice, self.echo_target, self.glossary, self.style,
                           handle=handle, minimal=self.minimal_setup)

    async def _open(self, handle: str = ""):
        try:
            return await self._open_once(handle)
        except RuntimeError as e:
            msg = str(e)
            self.diag.last_error = msg[:200]
            # If Gemini rejects a Chinese regional/script code, try alternate BCP-47 form once (zh-Hans -> zh -> zh-CN)
            if re.search(r"language|targetLanguage|target_language|locale|code", msg, re.I):
                alt = {"zh-Hans": "zh", "zh": "zh-CN", "zh-Hant": "zh-TW", "yue": "zh-HK"}.get(self.target)
                if alt:
                    self.diag.ev(f"target {self.target} rejected ({msg[:120]}), retrying with {alt}", warn=True)
                    self.target = alt
                    self.diag.target = alt
                    return await self._open_once("")
            # If Gemini / relay refuses optional setup fields (e.g. contextWindowCompression / sessionResumption),
            # retry once with minimal setup containing only model + generationConfig(translationConfig) + transcriptions.
            if self.minimal_setup or not re.search(r"Unknown name|Invalid|unsupported|realtimeInputConfig|contextWindowCompression|sessionResumption", msg, re.I):
                raise
            self.diag.ev(f"setup rejected optional fields ({msg[:140]}), retrying minimal", warn=True)
            self.minimal_setup = True
            return await self._open_once("")

    async def _open_once(self, handle: str = ""):
        t = float(self.cfg.get("gemini_timeout") or 8.0)
        hdr = {"x-goog-api-key": self.cfg["gemini_key"]} if self.cfg.get("gemini_key") else {}
        self.diag.ev(f"opening upstream model={self.model} target={self.target} voice={self.voice} mode={self.mode} minimal={self.minimal_setup}")
        ws = await OM.ws_open(self.url(), hdr, t, self.cfg.get("proxy") or "")
        self.opened.add(ws)
        try:
            await ws.send(json.dumps(self.setup(handle), ensure_ascii=False))
            self.diag.ev("setup sent, waiting setupComplete")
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
                    self.diag.ev("setupComplete received")
                    return ws, bool(handle)
                if "error" in ev:
                    raise RuntimeError(str(ev["error"])[:200])
                await self._on(ev)
        except BaseException:
            await self._close_ws(ws)
            raise

    def _install(self, ws, resumed: bool):
        self.meter.open(id(ws), resumed)
        self.ws = ws
        self.reader = asyncio.create_task(self._read(ws))

    async def start(self) -> dict:
        ws, resumed = await self._open()
        self._install(ws, resumed)
        return {
            "type": "ready",
            "model": self.model,
            "mode": self.mode,
            "target": self.target,
            "side": self.side,
            "voice": self.voice,
            "audio_out": self.audio_out,
            "echo_gate": OM.echo_gate_on(self.cfg),
            "max_seconds": int(self.cfg.get("max_seconds") or 1800),
        }

    async def switch_target(self, target: str, side: Optional[str] = None, voice: Optional[str] = None,
                            echo_target: Optional[bool] = None, glossary: Optional[str] = None,
                            style: Optional[str] = None, audio_out: Optional[bool] = None) -> dict:
        """Switch target language / voice / glossary live without dropping the client WebSocket."""
        async with self._lock:
            if self.closed:
                raise RuntimeError("会话已结束")
            new_target = norm_lang(target, self.target)
            new_side = ("b" if str(side).lower() == "b" else "a") if side is not None else self.side
            new_voice = (str(voice).strip() or "original") if voice is not None else self.voice
            new_echo = bool(echo_target) if echo_target is not None else self.echo_target
            new_glossary = str(glossary).strip()[:1000] if glossary is not None else self.glossary
            new_style = str(style).strip()[:300] if style is not None else self.style
            if audio_out is not None:
                self.audio_out = bool(audio_out)

            need_reopen = (
                new_target != self.target
                or new_voice != self.voice
                or new_echo != self.echo_target
                or new_glossary != self.glossary
                or new_style != self.style
                or self.ws is None
            )
            await self._finalize_turn()
            self.target = new_target
            self.side = new_side
            self.voice = new_voice
            self.echo_target = new_echo
            self.glossary = new_glossary
            self.style = new_style

            if need_reopen:
                self.switching = True
                old_ws = self.ws
                self.ws = None
                self.handle = ""
                try:
                    if old_ws is not None:
                        await self._close_ws(old_ws)
                    ws, resumed = await self._open()
                    if self.closed:
                        await self._close_ws(ws)
                        raise RuntimeError("会话已结束")
                    self._install(ws, resumed)
                    await self._flush_pending()
                finally:
                    self.switching = False
            ev = {
                "type": "switched",
                "target": self.target,
                "side": self.side,
                "voice": self.voice,
                "audio_out": self.audio_out,
            }
            await self.emit(ev)
            return ev

    async def send_audio(self, b64: str):
        if self.closed or not b64:
            return
        self.last_audio_in = time.time()
        n = self.diag.bump("audio_in")
        if n == 1:
            self.diag.ev("first audio_in chunk from client")
        elif n % 100 == 0:
            self.diag.ev(f"audio_in={n} up_msgs={self.diag.n.get('up_msgs', 0)} out_audio={self.diag.n.get('audio_out', 0)}")
        if self.ws is None or self.switching:
            self.pending.append(b64)
            if len(self.pending) > self.PENDING_MAX:
                self.pending = self.pending[-self.PENDING_MAX:]
            return
        if await self._send({"realtimeInput": {"audio": {"data": b64, "mimeType": f"audio/pcm;rate={OM.IN_RATE}"}}}):
            self.stream_open = True

    async def send_audio_end(self):
        if self.ws is not None and self.stream_open and not self.closed:
            self.stream_open = False
            await self._send({"realtimeInput": {"audioStreamEnd": True}})

    async def _flush_pending(self):
        while self.pending and self.ws is not None and not self.closed:
            chunk = self.pending.pop(0)
            if await self._send({"realtimeInput": {"audio": {"data": chunk, "mimeType": f"audio/pcm;rate={OM.IN_RATE}"}}}):
                self.stream_open = True

    async def _send(self, msg: dict) -> bool:
        ws = self.ws
        if ws is None or self.closed:
            return False
        try:
            await asyncio.wait_for(ws.send(json.dumps(msg, ensure_ascii=False)), 5.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _read(self, ws):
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
                    await self._on(ev)
                    self._observe_usage(ws, ev)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.warning("translate handler error: %s", type(e).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            err = e
        self._commit_usage_delta(self.meter.close(id(ws)))
        code, reason = OM._close_info(ws, err)
        self.opened.discard(ws)
        if ws is not self.ws or self.closed or self.switching:
            return
        if OM.fatal_close(code, reason):
            await self._fail(f"Gemini 翻译连接断开：{code} {reason[:160]}".strip())
            return
        self._schedule_reconnect()

    def _schedule_reconnect(self):
        if self.closed or self.switching:
            return
        if self.reconnecting is not None and not self.reconnecting.done():
            return
        self.reconnecting = asyncio.create_task(self._do_reconnect())

    async def _do_reconnect(self):
        async with self._lock:
            if self.closed or self.switching:
                return
            if self.reconnects >= self.MAX_RECONNECTS:
                await self._fail("翻译连接多次中断，已停止")
                return
            self.reconnects += 1
            old = self.ws
            self.ws = None
            if old is not None:
                await self._close_ws(old)
            ws = None
            resumed = False
            if self.handle:
                try:
                    ws, resumed = await self._open(self.handle)
                except Exception:  # noqa: BLE001
                    self.handle = ""
            if ws is None:
                try:
                    ws, resumed = await self._open()
                except Exception as e:  # noqa: BLE001
                    await self._fail(f"Gemini 翻译重连失败：{str(e)[:180]}")
                    return
            if self.closed:
                await self._close_ws(ws)
                return
            self._install(ws, resumed)
            await self._flush_pending()

    async def _on(self, ev: dict):
        if "sessionResumptionUpdate" in ev:
            u = ev["sessionResumptionUpdate"] or {}
            if u.get("resumable") and u.get("newHandle"):
                self.handle = str(u["newHandle"])
        if "goAway" in ev and self.ws is not None and not self.switching:
            self._schedule_reconnect()
        sc = ev.get("serverContent")
        if not isinstance(sc, dict):
            return
        m = self.diag.bump("up_msgs")
        if m == 1:
            self.diag.ev(f"first serverContent keys={sorted(sc.keys())}")
        it = sc.get("inputTranscription") or sc.get("interimInputTranscription")
        if isinstance(it, dict) and it.get("text"):
            self.diag.bump("source_chunks")
            self.heard += str(it["text"])
            await self.emit({"type": "source", "text": self.heard.strip(), "final": False, "side": self.side})
        if sc.get("interrupted"):
            self.diag.bump("interrupts")
            await self.emit({"type": "speech_started"})
            await self._end_said(cut=True)
        mt = sc.get("modelTurn")
        if isinstance(mt, dict):
            for part in mt.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                d = part.get("inlineData")
                if isinstance(d, dict) and d.get("data") and str(d.get("mimeType") or "audio/pcm").startswith("audio"):
                    await self._end_heard()
                    if self.audio_out:
                        self.diag.bump("audio_out")
                        await self.emit({"type": "audio", "data": d["data"], "side": self.side})
                elif part.get("text") and not part.get("thought") and not sc.get("outputTranscription"):
                    await self._end_heard()
                    self.diag.bump("translation_chunks")
                    self.said += str(part["text"])
                    await self.emit({"type": "translation", "text": self.said.strip(), "final": False,
                                     "side": self.side, "target": self.target})
        ot = sc.get("outputTranscription")
        if isinstance(ot, dict) and ot.get("text"):
            await self._end_heard()
            self.diag.bump("translation_chunks")
            self.said += str(ot["text"])
            await self.emit({"type": "translation", "text": self.said.strip(), "final": False,
                             "side": self.side, "target": self.target})
        if sc.get("turnComplete"):
            self.diag.bump("turns")
            await self._finalize_turn()
            await self.emit({"type": "turn_complete", "side": self.side})

    async def _end_heard(self) -> str:
        txt, self.heard = self.heard.strip(), ""
        if txt:
            await self.emit({"type": "source", "text": txt, "final": True, "side": self.side})
        return txt

    async def _end_said(self, cut: bool = False) -> str:
        txt, self.said = self.said.strip(), ""
        if txt:
            out = txt + ("…" if cut else "")
            await self.emit({"type": "translation", "text": out, "final": True, "side": self.side, "target": self.target})
            return out
        return ""

    async def _finalize_turn(self):
        src = await self._end_heard()
        tr = await self._end_said()
        if src or tr:
            self.turns.append({"side": self.side, "target": self.target, "source": src, "translation": tr, "at": time.time()})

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
        if self.reconnecting is not None and not self.reconnecting.done():
            self.reconnecting.cancel()
        if self.reader is not None and not self.reader.done():
            self.reader.cancel()
        for ws in list(self.opened):
            await self._close_ws(ws)
        self.ws = None
        self.flush_usage()
        self.diag.ended_at = time.time()
        self.diag.ev(f"closed counts={self.diag.n}")


def format_saved_transcript(items: list[dict], mode: str, target: str) -> str:
    title = "🌐 实时同声传译记录" if mode != "face_to_face" else "🌐 面对面实时翻译记录"
    lines = [f"{title}（目标语言：{lang_label(target)}，共 {len(items)} 条）", ""]
    for it in items:
        src = str(it.get("source") or "").strip()
        tr = str(it.get("translation") or "").strip()
        if not src and not tr:
            continue
        who = ""
        if mode == "face_to_face":
            who = "【我】" if it.get("side") == "a" else "【对方】"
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
                wait_s = min(5.0 if not no_mic_warned else 15.0, max(0.1, left))
                done, _ = await asyncio.wait({recv, dead_wait}, timeout=wait_s,
                                             return_when=asyncio.FIRST_COMPLETED)
                if recv not in done:
                    if sess.dead:
                        reason = "upstream_closed"
                        break
                    # Flush stream end after brief pause in speech
                    if sess.stream_open and sess.last_audio_in > 0 and time.time() - sess.last_audio_in > 2.5:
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
                        body = format_saved_transcript(items, sess.mode, sess.target)
                        saved = chat.add("assistant", "text", body, {
                            "translate": {"model": sess.model, "mode": sess.mode, "target": sess.target,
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
