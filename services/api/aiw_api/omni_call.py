"""v3.9.31: omni realtime voice / video call (视频通话, like 豆包): the phone or browser streams microphone audio and a
camera frame a second, the full-modality model (Qwen-Omni) answers with speech, and the call can hand work to aiw.

  WS /ws/omni-call?token=<API token>   (same token as /ws/events, /ws/device and every API call)
    app -> {"type":"start","video":true,"voice":"Tina"?}
    app -> {"type":"audio","data":"<base64 pcm16 16 kHz mono>"}   20-100 ms a chunk
    app -> {"type":"frame","data":"<base64 jpeg>"}                ≤1 fps, ≤720p (the server drops faster frames)
    app -> {"type":"interrupt"} | {"type":"hangup"} | {"type":"ping"}
    srv -> {"type":"ready","mode":"realtime"|"turn"|"gemini","model","voice","audio_out":bool,"max_seconds","note"?}
    srv -> {"type":"audio","data":"<base64 pcm16 24 kHz mono>"}
    srv -> {"type":"transcript","role":"user"|"assistant","text","final":bool,"speak"?:true}
           text is the whole utterance so far; speak=true: no audio came for it, the client reads it out itself
    srv -> {"type":"speech_started"}   the user started talking: stop playback now (barge-in)
    srv -> {"type":"tool","name","status":"running"|"done"|"error","text"?}
    srv -> {"type":"error","message","code"?} | {"type":"ended","reason"?}

Two backends behind that one protocol:
  realtime  a server-side WebSocket client to an OpenAI-Realtime-style endpoint (DashScope Qwen-Omni-Realtime:
            wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=… or the workspace host
            wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime, which qwen3.8-omni-flash-realtime
            requires). session.update (voice, pcm16 16k in / pcm 24k out, server_vad, input transcription, tools),
            input_audio_buffer.append, input_image_buffer.append (jpeg, only after some audio), response.audio.delta,
            response.audio_transcript.delta/done, input_audio_buffer.speech_started, response.function_call_arguments.done
            -> conversation.item.create(function_call_output) + response.create.
  turn      works on any OpenAI-compatible gateway: an energy VAD with hangover cuts the user's speech; each utterance
            goes to chat/completions (stream=true, modalities ["text","audio"], audio {voice, format}) as input_audio
            (wav) + the latest camera frame + the recent call; audio deltas (delta.audio.data, pcm16 24 kHz) stream back.
            New speech cancels the answer in flight. A model that only outputs text (qwen3.8-omni-flash) is detected
            and its sentences are read by models.omni_tts_model (an audio-output omni model) or by the client itself.
  gemini    v3.9.32: Gemini Live API (BidiGenerateContent) as a server-side WebSocket client: setup (models/<name>,
            responseModalities AUDIO, prebuilt voice, systemInstruction, functionDeclarations, input/output audio
            transcription, automatic activity detection, contextWindowCompression slidingWindow so audio+video sessions
            are not cut at 2 minutes, sessionResumption) -> setupComplete; realtimeInput audio (audio/pcm;rate=16000) and
            video (image/jpeg); serverContent modelTurn inlineData (pcm16 24 kHz), input/outputTranscription,
            interrupted (-> speech_started), turnComplete; toolCall -> toolResponse; goAway / a dropped connection ->
            a new connection resumed with the last sessionResumptionUpdate handle, invisible to the client.
            Barge-in is the server's VAD. From China it needs models.omni_proxy (http/https/socks) or a relay URL.
"auto" (models.omni_mode, default) tries Gemini first when omni_gemini_key is set, then realtime (when omni_model is
set) with a short timeout, then turn, telling the client. "gemini" uses only Gemini. A backend that failed is skipped
for AIW_OMNI_RT_SKIP seconds in auto mode.

Settings (kv "models"): omni_model (empty = no realtime/turn), omni_voice (default Tina), omni_realtime_url,
omni_realtime_model, omni_tts_model, omni_mode (auto | realtime | turn | gemini), omni_max_minutes (30),
omni_gemini_model (gemini-4-live since v4.0.4; was gemini-3.8-live), omni_gemini_voice (Puck), omni_gemini_url (relay / reverse proxy base, optional),
omni_proxy (http://, https://, socks5:// for the Gemini connection; else HTTPS_PROXY / ALL_PROXY from the environment).
v4.0.4 Gemini 4 Live: default model gemini-4-live (fast mode: no thinkingLevel in setup); omni_gemini_proactive_video
("" / auto = on for gemini-4* video calls, on, off) -> setup.proactivity {proactiveAudio, proactiveVideo}; the extended
voice library (GET /v1beta/voices?type=prebuilt, cached 24 h, curated GEMINI_VOICES as fallback) at /api/omni/gemini/voices.
Secrets omni_realtime_key (else the gateway key), omni_gemini_key (else env GEMINI_API_KEY / GOOGLE_API_KEY).
Calls are on when omni_model is set, or when a Gemini key is set and the mode is auto or gemini.
v3.9.34 routing of the call slot (omni_model + omni_model_provider):
  * Gemini Live route: the slot's provider is a Gemini provider (base_url host generativelanguage.googleapis.com, id or
    name "gemini", or the same host as omni_gemini_url) or omni_model looks like a Live model (gemini-…live…, …native-
    audio…). Then gemini_model = omni_model, the Gemini key = omni_gemini_key, else the slot provider's key (Gemini
    provider only), else the omni_gemini provider's, else env; the proxy = omni_proxy, else the slot provider's. auto
    mode = Gemini only (no realtime, no turn: Live models are not chat-completion models; a dropped Live call ends
    instead of falling back). Explicit turn mode still uses turn on the slot provider.
  * realtime (DashScope protocol) is only tried when omni_realtime_url is set, or the slot provider is DashScope /
    Bailian (dashscope*.aliyuncs.com, *.maas.aliyuncs.com), or the slot is the default gateway (as before). Otherwise
    auto = [Gemini if its key is set] + turn, and a third-party provider's key never goes to dashscope.aliyuncs.com.
v3.9.37 echo / self-interruption: omni_gemini_barge_in ("" / auto / on = the API default START_OF_ACTIVITY_INTERRUPTS,
off = realtimeInputConfig.activityHandling NO_INTERRUPTION: the user's speech never cuts the model's answer);
omni_echo_gate ("" / on, off) is told to the clients in ready.echo_gate (they mute the mic while the answer plays unless
the user is clearly louder than the echo). Every serverContent.interrupted is counted (interrupts=N in the stats line
and the counters) and logged ("model interrupted by user speech"); the clients' {"type":"client_audio"} reports (iOS:
voice processing on/off and why; both: echo level / gate threshold / gated time / barge-ins) go into the timeline.
v3.9.38 token usage: calls bypass llm_router, so their tokens are counted here and written to token_usage (role "call",
model = the model actually used, task_id empty) - Gemini Live usageMetadata (see LiveUsageMeter: cumulative or per-turn
counts both handled, never counted twice across reconnects), DashScope realtime response.done usage, and the turn
backend's stream usage (include_usage). Rows are batched (one per model at most every AIW_OMNI_USAGE_FLUSH_S = 30 s,
plus the rest at hang-up); the per-modality split (audio / video / image / text, in and out) is in 通话诊断.
Tools from a call are deliberately few: create_aiw_task (a normal aiw task via Chat.start_task, whose own confirm cards
still apply) and task_status. The call's transcript lands in the 小秘 chat as one message at hang-up.
"""
from __future__ import annotations

import asyncio
import contextlib
import base64
import binascii
import io
import itertools
import json
import logging
import os
import re
import secrets as secrets_mod
import time
import wave
from array import array
from collections import deque
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, WebSocket, WebSocketDisconnect   # module level: annotations are resolved here

log = logging.getLogger("aiw.omni")

DEFAULT_VOICE = "Tina"          # default of Qwen3.8-Omni / Qwen3.5-Omni (Cherry is Qwen3-Omni only)
DASHSCOPE_RT = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
VOICES = ["Tina", "Cindy", "Liora Mira", "Raymond", "Zane", "Katerina", "Ryan", "Mia", "Cici", "Theo Calm", "Serena",
          "Maia", "Evan", "Qiao", "Momo", "Wil", "Angel", "Jennifer", "Aiden", "Sunny", "Dylan", "Eric", "Peter", "Rocky",
          "Kiki", "Ethan", "Cherry"]
IN_RATE, OUT_RATE = 16000, 24000
# v3.9.32 Gemini Live (ai.google.dev/api/live, aistudio.google.com/docs/live-api)
GEMINI_HOST = "wss://generativelanguage.googleapis.com"
GEMINI_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
# v4.0.4: Gemini 4 Live (aistudio.google.com/docs/models/gemini-4-live) replaces gemini-3.8-live and
# gemini-3.8-live-extended-thinking. thinkingLevel is left out of setup = the fast default mode (same turnComplete
# lifecycle, NON_BLOCKING tools + function response scheduling as 3.8). A saved explicit omni_gemini_model is kept.
DEFAULT_GEMINI_MODEL = "gemini-4-live"
DEFAULT_GEMINI_VOICE = "Puck"
# the curated 30 preset voices (every Live model); gemini-4* also has the extended library (2000+ presets), listed by
# GET /v1beta/voices?type=prebuilt (gemini_voice_list below, cached; this list is its fallback)
GEMINI_VOICES = ["Puck", "Kore", "Zephyr", "Charon", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus",
                 "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
                 "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia",
                 "Sadaltager", "Sulafat"]
MAX_FRAME_B64 = 256 * 1024      # DashScope: one image ≤256 KB after base64
MAX_MSG = 512 * 1024
TRANSPORT: Optional[httpx.AsyncBaseTransport] = None   # tests: httpx.MockTransport
_RT_FAIL: dict = {}             # (url, model) -> time realtime last failed (auto mode skips it for RT_SKIP_S)
_TURN_VARIANT: dict = {}        # model -> index into TURN_VARIANTS that worked
_ACTIVE: set = set()
TURN_VARIANTS = ({"audio": True, "tools": True, "extras": True}, {"audio": True, "tools": False, "extras": False},
                 {"audio": False, "tools": False, "extras": False})


# ---------------------------------------------------------------------------------------------------------- diagnostics
def setup_logging() -> None:
    """v3.9.35: aiw.omni lines reach `docker logs` (there is no logging config, so before this only WARNING and up came
    out through logging.lastResort and none of the call's lifecycle). Only this logger gets a handler (INFO, stderr,
    no propagation), so nothing else gets louder. AIW_OMNI_LOG=WARNING / DEBUG / off changes it."""
    lg = logging.getLogger("aiw.omni")
    if getattr(lg, "_aiw_handler", False):
        return
    lvl = os.environ.get("AIW_OMNI_LOG", "INFO").strip().upper()
    if lvl in ("0", "OFF", "NONE", "FALSE"):
        return
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s aiw.omni %(message)s"))
    lg.addHandler(h)
    lg.setLevel(getattr(logging, lvl, logging.INFO))
    lg.propagate = False
    lg._aiw_handler = True   # type: ignore[attr-defined]


CALLS: deque = deque(maxlen=20)   # the last 20 calls' timelines (GET /api/omni/calls)
SAVED_CALLS: deque = deque(maxlen=50)   # v4.0.54: finished calls read back from omni-calls.jsonl (older runs of the server)
CALLS_FILE = ""                          # set by mount(): <data dir>/logs/omni-calls.jsonl
CALLS_KEEP = 50


def load_calls(path: str) -> None:
    """v4.0.54: read the last CALLS_KEEP finished calls (from before a restart) into SAVED_CALLS."""
    global CALLS_FILE
    CALLS_FILE = path
    SAVED_CALLS.clear()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-CALLS_KEEP:]
    except OSError:
        return
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("id"):
            d["active"] = False
            d["saved"] = True
            SAVED_CALLS.append(d)


def save_call(diag) -> None:
    """Append a finished call to omni-calls.jsonl and keep the file to the last CALLS_KEEP calls (never raises)."""
    if not CALLS_FILE or diag is None:
        return
    try:
        os.makedirs(os.path.dirname(CALLS_FILE) or ".", exist_ok=True)
        row = json.dumps(diag.public(), ensure_ascii=False)
        try:
            with open(CALLS_FILE, encoding="utf-8") as f:
                old = f.readlines()[-(CALLS_KEEP - 1):]
        except OSError:
            old = []
        tmp = CALLS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(old)
            f.write(row + "\n")
        os.replace(tmp, CALLS_FILE)
    except Exception as e:  # noqa: BLE001
        log.warning("omni: saving the call log failed: %s", e)
_CALL_SEQ = itertools.count(1)


# ------------------------------------------------------------------------------------------------- token usage (v3.9.38)
USAGE_MODALITIES = ("audio", "video", "image", "text")


def _mod(m: Any) -> str:
    m = str(m or "").lower().replace("modality_", "").replace("_tokens", "")
    return m if m in USAGE_MODALITIES else ("text" if m in ("document", "") else "other")


def _int(v: Any) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def usage_zero() -> dict:
    return {"in": 0, "out": 0, "in_by": {}, "out_by": {}}


def _by_list(items: Any, into: dict) -> None:
    for d in items or []:
        if isinstance(d, dict):
            k = _mod(d.get("modality"))
            into[k] = into.get(k, 0) + _int(d.get("tokenCount", d.get("token_count")))


def gemini_usage(um: Any) -> Optional[dict]:
    """Gemini Live usageMetadata (ai.google.dev/api/live UsageMetadata: promptTokenCount, responseTokenCount,
    toolUsePromptTokenCount, thoughtsTokenCount, totalTokenCount, promptTokensDetails[] / responseTokensDetails[] /
    toolUsePromptTokensDetails[] of {modality, tokenCount}; candidatesTokenCount / candidatesTokensDetails accepted as
    the generateContent spelling) -> {"in", "out", "in_by", "out_by"}; None when it holds no counts."""
    if not isinstance(um, dict):
        return None
    pin = _int(um.get("promptTokenCount")) + _int(um.get("toolUsePromptTokenCount"))
    resp = um.get("responseTokenCount", um.get("candidatesTokenCount"))
    out = _int(resp) + _int(um.get("thoughtsTokenCount"))
    if resp is None and um.get("totalTokenCount") is not None:
        out = max(0, _int(um.get("totalTokenCount")) - pin)
    u = {"in": pin, "out": out, "in_by": {}, "out_by": {}}
    _by_list(um.get("promptTokensDetails"), u["in_by"])
    _by_list(um.get("toolUsePromptTokensDetails"), u["in_by"])
    _by_list(um.get("responseTokensDetails", um.get("candidatesTokensDetails")), u["out_by"])
    if _int(um.get("thoughtsTokenCount")):
        u["out_by"]["text"] = u["out_by"].get("text", 0) + _int(um.get("thoughtsTokenCount"))
    if not (pin or out or um.get("totalTokenCount")):
        return None
    return u


def openai_usage(us: Any) -> Optional[dict]:
    """An OpenAI-style usage block - DashScope realtime response.done usage (input_tokens / output_tokens /
    input_token_details / output_token_details) or chat/completions stream usage (prompt_tokens / completion_tokens /
    prompt_tokens_details / completion_tokens_details) - with *_tokens per modality in the details."""
    if not isinstance(us, dict):
        return None
    pin = _int(us.get("input_tokens", us.get("prompt_tokens")))
    out = _int(us.get("output_tokens", us.get("completion_tokens")))
    if not pin and not out and us.get("total_tokens"):
        pin = _int(us.get("total_tokens"))
    if not pin and not out:
        return None
    u = {"in": pin, "out": out, "in_by": {}, "out_by": {}}
    for key, side in (("input_token_details", "in_by"), ("prompt_tokens_details", "in_by"),
                      ("output_token_details", "out_by"), ("completion_tokens_details", "out_by")):
        det = us.get(key)
        if isinstance(det, dict):
            for k, v in det.items():
                if k.endswith("_tokens") and k not in ("cached_tokens", "reasoning_tokens") and _int(v):
                    m = _mod(k)
                    u[side][m] = u[side].get(m, 0) + _int(v)
    return u


def usage_add(a: dict, b: dict, sign: int = 1) -> dict:
    out = {"in": max(0, a["in"] + sign * b["in"]), "out": max(0, a["out"] + sign * b["out"]), "in_by": {}, "out_by": {}}
    for side in ("in_by", "out_by"):
        for k in set(a[side]) | set(b[side]):
            v = max(0, a[side].get(k, 0) + sign * b[side].get(k, 0))
            if v:
                out[side][k] = v
    return out


def _ge(a: dict, b: dict) -> bool:
    return a["in"] >= b["in"] and a["out"] >= b["out"]


class LiveUsageMeter:
    """v3.9.38: Gemini Live usageMetadata -> token deltas that are safe to add up, whichever way the server counts.

    Within a turn the latest report wins while it keeps growing (a report that shrinks starts a new response). At
    turnComplete (or when the connection ends) the turn's value is committed:
      * mode "turn" (per-turn counts): recorded as it is.
      * mode "unknown" (the start of every call): treated as possibly CUMULATIVE - only the growth over the last
        committed value of this connection is recorded. As soon as a committed value is SMALLER than the previous one
        on the same connection the counts cannot be cumulative: mode becomes "turn" and one correction is recorded so
        the connection's total equals the sum of its per-turn values. (A call that ends before any value shrinks keeps
        the cumulative reading: it may undercount, never double count.)
    Connections: a fresh session starts from zero. A resumed session (resumption handle) may continue the counters:
    its first value is measured from the previous connection's last value when it is not smaller, otherwise from zero.
    A connection's value is never recorded twice (each connection keeps its own baseline)."""

    def __init__(self):
        self.mode = "unknown"
        self.conns: dict = {}
        self.tail: Optional[dict] = None   # the last committed value (the chain a resumed session may continue)

    def open(self, key: Any, resumed: bool) -> None:
        self.conns[key] = {"prev": None, "carry": self.tail if resumed else None, "hist": usage_zero(),
                           "emitted": usage_zero(), "pending": None}

    def _conn(self, key: Any) -> dict:
        if key not in self.conns:
            self.open(key, False)
        return self.conns[key]

    def observe(self, key: Any, u: dict) -> list:
        c = self._conn(key)
        out = []
        if c["pending"] is not None and not _ge(u, c["pending"]):
            d = self.commit(key)
            if d:
                out.append(d)
        c["pending"] = u
        return out

    def commit(self, key: Any) -> Optional[dict]:
        c = self.conns.get(key)
        if c is None or c["pending"] is None:
            return None
        v, c["pending"] = c["pending"], None
        if self.mode == "turn":
            d = v
        else:
            base = c["prev"] if c["prev"] is not None else c["carry"]
            if base is None:
                d = v
            elif _ge(v, base):
                d = usage_add(v, base, -1)
            elif c["prev"] is None:   # a resumed session whose counters restarted
                d = v
            else:                     # shrank on one connection: per-turn counts - correct this connection's total
                self.mode = "turn"
                d = usage_add(usage_add(c["hist"], v), c["emitted"], -1)
        c["hist"] = usage_add(c["hist"], v)
        c["emitted"] = usage_add(c["emitted"], d)
        c["prev"] = v
        self.tail = v
        return d if (d["in"] or d["out"]) else None

    def close(self, key: Any) -> Optional[dict]:
        d = self.commit(key)
        self.conns.pop(key, None)
        return d
COUNTERS = ("audio_in", "frames_in", "frames_dropped", "audio_up", "frames_up", "audio_pending", "pending_dropped",
            "up_msgs", "audio_out", "send_errors", "reconnects", "upstream_closes", "resumption_updates", "tool_calls",
            "watchdog", "interrupts", "client_reports")


class CallDiag:
    """One call's timeline and counters: every event is also a log line `omni[<id>] …` (WARNING for trouble)."""
    MAX_EVENTS = 400

    def __init__(self, peer: str = "", keep: bool = True):
        self.id = f"c{next(_CALL_SEQ)}"
        self.t0 = time.time()
        self.peer = peer
        self.backend = self.model = ""
        self.client = self.ua = ""   # v3.9.36: "ios" | "web" from the start message, and the User-Agent
        self.video: Optional[bool] = None
        self.ended_at: Optional[float] = None
        self.reason = ""
        self.last_error = ""
        self.events: list = []
        self.n: dict = {k: 0 for k in COUNTERS}
        self.last_user_tr = self.last_bot_tr = self.last_audio_out = 0.0
        self.client_audio: dict = {}   # v3.9.37: the client's last client_audio report (vp, gate, echo, …)
        self.tokens: dict = usage_zero()   # v3.9.38: the call's tokens, in / out and per modality
        self.usage_mode = ""               # v3.9.38: Gemini usageMetadata reading: unknown | turn
        if keep:
            CALLS.append(self)

    def bump(self, k: str, by: int = 1):
        self.n[k] = self.n.get(k, 0) + by

    def ev(self, text: str, warn: bool = False):
        if len(self.events) >= self.MAX_EVENTS:
            del self.events[40]   # keep how it started and the most recent
        self.events.append([round(time.time() - self.t0, 1), text, "warn" if warn else "info"])
        (log.warning if warn else log.info)("omni[%s] %s", self.id, text)

    def _ago(self, t: float) -> str:
        return f"{time.time() - t:.0f}s ago" if t else "never"

    def stats_line(self, ws_state: str = "") -> str:
        n = self.n
        return (f"stats t={time.time() - self.t0:.0f}s in={n['audio_in']} frames={n['frames_in']}"
                f"(-{n['frames_dropped']}) up={n['audio_up']} pending={n['audio_pending']}(-{n['pending_dropped']})"
                f" upstream_msgs={n['up_msgs']} out={n['audio_out']} reconnects={n['reconnects']}"
                f" send_err={n['send_errors']} interrupts={n.get('interrupts', 0)} user_tr={self._ago(self.last_user_tr)}"
                f" bot_tr={self._ago(self.last_bot_tr)} tokens_in={self.tokens['in']} tokens_out={self.tokens['out']}"
                + (f" ws={ws_state}" if ws_state else ""))

    def public(self) -> dict:
        end = self.ended_at or time.time()
        return {"id": self.id, "started": self.t0, "peer": self.peer, "client": self.client, "ua": self.ua,
                "backend": self.backend, "model": self.model,
                "video": self.video, "seconds": round(end - self.t0, 1), "active": self.ended_at is None,
                "reason": self.reason, "last_error": self.last_error, "counters": dict(self.n),
                "client_audio": dict(self.client_audio),
                "tokens": {"in": self.tokens["in"], "out": self.tokens["out"], "in_by": dict(self.tokens["in_by"]),
                           "out_by": dict(self.tokens["out_by"]), "mode": self.usage_mode},
                "last_user_transcript_s": round(self.last_user_tr - self.t0, 1) if self.last_user_tr else None,
                "last_bot_transcript_s": round(self.last_bot_tr - self.t0, 1) if self.last_bot_tr else None,
                "events": [list(e) for e in self.events]}


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# ---------------------------------------------------------------------------------------------------------- config
def realtime_url_for(base: str) -> str:
    """Default realtime endpoint from the gateway address: a DashScope host (dashscope*.aliyuncs.com or a workspace
    *.maas.aliyuncs.com host) keeps its host; anything else (a LAN gateway) gets the DashScope Beijing default."""
    host = (urlsplit(base or "").hostname or "").lower()
    if host.endswith(".maas.aliyuncs.com") or host in ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"):
        return f"wss://{host}/api-ws/v1/realtime"
    return DASHSCOPE_RT


def realtime_model_for(model: str) -> str:
    m = (model or "").strip()
    return m if "realtime" in m else (m + "-realtime" if m else "")


def with_model(url: str, model: str) -> str:
    if not model or re.search(r"[?&]model=", url):
        return url
    return url + ("&" if "?" in url else "?") + "model=" + model


MODES = ("auto", "realtime", "turn", "gemini")
NO_MIC_MSG = "服务器没有收到麦克风声音（摄像头画面正常），请检查麦克风权限、静音键，网页需 HTTPS 并点一下屏幕"   # v3.9.36
RT_OFF_NOTE = ("实时接口只用于百炼 / DashScope：通话模型的供应商不是百炼，也没有填「实时接口地址」，"
               "不会把这个供应商的 Key 发给 DashScope")


def gemini_url_for(base: str) -> str:
    """The BidiGenerateContent endpoint. omni_gemini_url may be a bare host (a relay / reverse proxy in front of
    generativelanguage.googleapis.com), which gets the standard path, or a full URL, which is used as given."""
    b = (base or "").strip() or GEMINI_HOST
    if b.startswith("http"):
        b = "ws" + b[4:]
    if "BidiGenerateContent" in b:
        return b
    return b.rstrip("/") + GEMINI_PATH


# ---------------------------------------------------------------------------------------------------------- voices
# v4.0.4: the extended voice library of Gemini 4 Live, GET /v1beta/voices?type=prebuilt (api-reference/voices/list-voices)
# on the same host as the Live endpoint (or the relay), through the same proxy. Cached VOICES_TTL (24 h) per host + key;
# a failure falls back to the curated GEMINI_VOICES without a word and is retried after VOICES_FAIL_TTL.
VOICES_TTL = 24 * 3600.0
VOICES_FAIL_TTL = 600.0
VOICES_MAX_PAGES = 5            # page_size 1000: up to 5000 voices
_VOICES: dict = {}              # (rest base, key hash) -> {"t": time, "ok": bool, "voices": [names], "labels": {...}}
_KNOWN_VOICES: set = set()      # every name any fetch returned (a per-call voice choice is accepted from here too)


def voices_base(gemini_url: str) -> str:
    """The REST base (https://host[/prefix]) for the voices list, from the Live endpoint / relay URL."""
    u = gemini_url_for(gemini_url)
    if u.startswith("ws"):
        u = "http" + u[2:]
    p = urlsplit(u)
    path = p.path
    i = path.find("/ws/google.ai.generativelanguage")
    prefix = path[:i] if i >= 0 else ""
    return f"{p.scheme}://{p.netloc}{prefix}".rstrip("/")


def _voice_label(v: dict) -> str:
    bits = []
    for k in ("language_code", "languageCode", "gender", "accent"):
        x = v.get(k)
        if isinstance(x, list):
            x = ",".join(str(y) for y in x[:2])
        if x and str(x) not in bits:
            bits.append(str(x))
    d = str(v.get("description") or "").strip()
    if d:
        bits.append(d[:60])
    return " · ".join(bits)


def _voice_key(cfg: dict) -> tuple:
    import hashlib
    k = str(cfg.get("gemini_key") or "")
    return (voices_base(str(cfg.get("gemini_url") or "")), hashlib.sha256(k.encode()).hexdigest()[:12])


async def fetch_gemini_voices(cfg: dict, timeout: float = 8.0) -> tuple:
    """(names, labels) of the prebuilt voices, every page. Raises on any failure (the caller falls back)."""
    base = voices_base(str(cfg.get("gemini_url") or ""))
    hdr = {"x-goog-api-key": cfg["gemini_key"]} if cfg.get("gemini_key") else {}
    kw: dict = {"timeout": httpx.Timeout(timeout, connect=min(timeout, 6.0))}
    if TRANSPORT is not None:
        kw["transport"] = TRANSPORT
    elif cfg.get("proxy"):
        kw["proxy"] = cfg["proxy"]
    names: list = []
    labels: dict = {}
    token = ""
    async with httpx.AsyncClient(**kw) as cl:
        for _ in range(VOICES_MAX_PAGES):
            params = {"type": "prebuilt", "page_size": "1000"}
            if token:
                params["page_token"] = token
            r = await cl.get(base + "/v1beta/voices", params=params, headers=hdr)
            r.raise_for_status()
            j = r.json()
            for v in (j.get("voices") or []) if isinstance(j, dict) else []:
                if not isinstance(v, dict):
                    continue
                if str(v.get("type") or "prebuilt").lower() not in ("prebuilt", "voice_type_prebuilt"):
                    continue
                n = str(v.get("id") or v.get("display_name") or v.get("displayName") or v.get("name") or "").strip()
                if n.startswith("voices/"):
                    n = n[7:]
                if not n or len(n) > 80 or n in labels:
                    continue
                names.append(n)
                labels[n] = _voice_label(v)
            token = str(j.get("next_page_token") or j.get("nextPageToken") or "") if isinstance(j, dict) else ""
            if not token:
                break
    if not names:
        raise RuntimeError("empty voice list")
    return names, labels


async def gemini_voice_list(cfg: dict, refresh: bool = False) -> dict:
    """The voices the settings page offers: the curated list for a model before gemini-4 or without a key; for gemini-4*
    the extended library (cached 24 h) merged after the curated ones; on any failure the curated list, silently."""
    cfg = with_defaults(cfg)
    out = {"voices": list(GEMINI_VOICES), "labels": {}, "source": "builtin", "default": DEFAULT_GEMINI_VOICE}
    if not gemini4_name(cfg["gemini_model"]) or not cfg.get("gemini_key"):
        return out
    k = _voice_key(cfg)
    c = _VOICES.get(k)
    now = time.time()
    if refresh or c is None or now - c["t"] > (VOICES_TTL if c["ok"] else VOICES_FAIL_TTL):
        try:
            names, labels = await fetch_gemini_voices(cfg)
            c = {"t": now, "ok": True, "voices": names, "labels": labels}
            _KNOWN_VOICES.update(names)
        except Exception as e:  # noqa: BLE001  no network / old relay / no such endpoint: the curated list
            log.info("omni gemini voices list failed (curated list used): %s", f"{type(e).__name__}: {str(e)[:120]}")
            c = {"t": now, "ok": False, "voices": [], "labels": {}}
        _VOICES[k] = c
    if c["ok"]:
        seen = set(GEMINI_VOICES)
        out["voices"] = list(GEMINI_VOICES) + [n for n in c["voices"] if n not in seen]
        out["labels"] = c["labels"]
        out["source"] = "api"
    return out


def is_gemini_voice(v: str) -> bool:
    """A Gemini preset voice name: one of the curated 30 or any the extended library listed."""
    return bool(v) and (v in GEMINI_VOICES or v in _KNOWN_VOICES)


def with_key(url: str, key: str) -> str:
    if not key or re.search(r"[?&]key=", url):
        return url
    return url + ("&" if "?" in url else "?") + "key=" + key


def gemini_on(cfg: dict) -> bool:
    return bool(cfg.get("gemini_key")) and cfg.get("mode") in ("auto", "gemini")


def enabled(cfg: dict) -> bool:
    """Calls are possible: an omni model (realtime / turn), or a Gemini key in auto / gemini mode."""
    if cfg.get("mode") == "gemini" or (cfg.get("gemini_route") and cfg.get("mode") == "auto"):
        return bool(cfg.get("gemini_key"))
    return bool(cfg.get("model")) or gemini_on(cfg)


def disabled_message(cfg: dict) -> str:
    if cfg.get("mode") == "gemini":
        return "选了 Gemini Live 模式但还没有 Gemini API Key：设置 › 模型 › 视频通话 › Gemini Key"
    if cfg.get("gemini_route") and cfg.get("mode") == "auto":
        return ("通话模型是 Gemini Live 模型，但没有 Gemini API Key：给它的供应商填 Key，"
                "或填 设置 › 模型 › 视频通话 › Gemini Key")
    return "还没有设置通话模型：设置 › 模型 › 通话模型（全模态），如 qwen3.8-omni-flash；或填 Gemini Live 的 Key"


GEMINI_DEFAULTS = {"gemini_model": DEFAULT_GEMINI_MODEL, "gemini_voice": DEFAULT_GEMINI_VOICE, "gemini_url": "",
                   "gemini_key": "", "proxy": "", "gemini_timeout": 8.0,
                   "gemini_vad_start": "", "gemini_vad_end": "", "gemini_silence_ms": "",
                   "gemini_barge_in": "", "echo_gate": "", "gemini_proactive_video": ""}


def with_defaults(cfg: dict) -> dict:
    """A config dict built before v3.9.32 (or by hand) gets the Gemini keys with their defaults."""
    c = dict(cfg)
    for k, v in GEMINI_DEFAULTS.items():
        c.setdefault(k, v)
    if not c["gemini_url"]:
        c["gemini_url"] = gemini_url_for("")
    return c


def gemini_live_name(model: str) -> bool:
    """v3.9.34: a model name that is a Gemini Live (BidiGenerateContent) model: gemini-…live… or …native-audio…."""
    n = (model or "").strip().lower()
    if n.startswith("models/"):
        n = n[7:]
    return (n.startswith("gemini-") and "live" in n) or "native-audio" in n


def gemini4_name(model: str) -> bool:
    """v4.0.4: a Gemini 4 Live model (gemini-4-live, gemini-4-…): Proactive Video and the extended voice library."""
    n = (model or "").strip().lower()
    if n.startswith("models/"):
        n = n[7:]
    return n.startswith("gemini-4")


def proactive_video_on(cfg: dict, video: bool) -> bool:
    """v4.0.4 omni_gemini_proactive_video ("" / auto / on, off): setup.proactivity.proactiveVideo, so the model speaks
    unprompted when the camera / screen changes. Only gemini-4* supports it (older Live models reject or ignore it,
    so it is never sent to them) and only a call that sends video frames gets it."""
    if not video or not gemini4_name(str(cfg.get("gemini_model") or "")):
        return False
    return str(cfg.get("gemini_proactive_video") or "auto").strip().lower() not in ("off", "no", "false", "0")


def qwen_omni_name(model: str) -> bool:
    n = (model or "").strip().lower()
    return n.startswith("qwen") and "omni" in n


HINT_GEMINI = "Gemini Live：国内需代理（填「出站代理」或在供应商里填代理）；免费层数据会用于改进产品"
HINT_QWEN = ("Qwen-Omni：qwen3.8-omni-flash 只输出文字（轮流模式配「朗读模型」）；"
             "qwen3.8-omni-flash-realtime 要填业务空间实时接口地址")


def family(cfg: dict) -> str:
    """"gemini" when the call slot is routed to Gemini Live, "qwen" for a qwen*-omni model, else ""."""
    if cfg.get("gemini_route"):
        return "gemini"
    return "qwen" if qwen_omni_name(cfg.get("model") or "") else ""


def hint_for(cfg: dict) -> str:
    return {"gemini": HINT_GEMINI, "qwen": HINT_QWEN}.get(family(cfg), "")


def config(store, secrets) -> dict:
    m = store.kv_get("models", {}) or {}
    base = (m.get("base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    key = (secrets.get("openai_api_key") if secrets else None) or os.environ.get("OPENAI_API_KEY") or ""
    tts_base, tts_key, gem_pkey, gem_pproxy = base, key, "", ""
    from . import providers as _pv
    # the call slot's provider (the implicit default when omni_model_provider is empty / unknown / disabled)
    slot = _pv.slot_conn(store, secrets, "omni_model", m) if m.get("omni_model_provider") else \
        {"id": _pv.DEFAULT_ID, "name": _pv.DEFAULT_NAME, "base_url": base, "key": key, "proxy": "", "default": True}
    if any(m.get(f) for f in ("omni_model_provider", "omni_tts_model_provider", "omni_gemini_provider")):
        # v3.9.33: providers for the omni model (turn mode, and the realtime key / URL when they are empty), the TTS
        # model, and Gemini Live (its key when omni_gemini_key is empty, its proxy when omni_proxy is empty)
        if m.get("omni_model_provider"):
            base, key = slot["base_url"], slot["key"]
        tts_base, tts_key = base, key
        if m.get("omni_tts_model_provider"):
            c = _pv.slot_conn(store, secrets, "omni_tts_model", m)
            tts_base, tts_key = c["base_url"], c["key"]
        if m.get("omni_gemini_provider"):
            c = _pv.slot_conn(store, secrets, "omni_gemini", m)
            if not c["default"]:
                gem_pkey, gem_pproxy = c["key"], c.get("proxy") or ""
    model = str(m.get("omni_model") or "").strip()
    rt_url_set = str(m.get("omni_realtime_url") or "").strip()
    # v3.9.34: a Gemini provider or a Gemini Live model name in the call slot = Gemini Live with that model, the
    # provider's key and proxy (omni_gemini_key / omni_proxy still win); the DashScope realtime endpoint never sees it
    slot_gem_provider = _pv.is_gemini(slot, str(m.get("omni_gemini_url") or ""))
    gemini_route = bool(model) and (slot_gem_provider or gemini_live_name(model))
    if gemini_route and slot_gem_provider and slot.get("key"):
        gem_pkey = slot["key"]
    if gemini_route and slot_gem_provider and slot.get("proxy"):
        gem_pproxy = slot["proxy"]
    # realtime (DashScope protocol) only with an explicit omni_realtime_url, a DashScope / Bailian provider, or the
    # default gateway (as before v3.9.34) - never a third-party provider's key to dashscope.aliyuncs.com
    rt_on = not gemini_route and (bool(rt_url_set) or slot.get("default", False) or _pv.is_dashscope(slot))
    rt_url = rt_url_set or realtime_url_for(base)
    if rt_url.startswith("http"):
        rt_url = "ws" + rt_url[4:]
    mode = str(m.get("omni_mode") or "auto").strip().lower()
    gkey = ((secrets.get("omni_gemini_key") if secrets else None) or gem_pkey or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY") or "")
    try:
        minutes = float(m.get("omni_max_minutes") or 30)
    except (TypeError, ValueError):
        minutes = 30.0
    gset = str(m.get("omni_gemini_model") or "").strip()
    gmodel = (model[7:] if model.startswith("models/") else model) if gemini_route else (gset or DEFAULT_GEMINI_MODEL)
    # v4.0.5: the call slot (通话模型) still saying gemini-3.8-live (the old default) kept every call on it
    # after the 4.0.4 default change (iOS showed "Gemini · gemini-3.8-live", no proactive video). Google lists
    # gemini-4-live as its replacement (same price, same tool lifecycle), so that name in the slot follows the Gemini model
    # setting (or the new default); only an explicit omni_gemini_model naming an older model keeps it.
    if gemini_route and gmodel.lower().startswith("gemini-3.8-live"):
        if not gset or gemini4_name(gset):
            gmodel = gset or DEFAULT_GEMINI_MODEL
        elif gemini_live_name(gset):
            gmodel = gset[7:] if gset.startswith("models/") else gset
    # a Gemini Live name typed into 实时模型 / 朗读模型 (DashScope realtime / TTS fields) is never sent there
    rt_set = str(m.get("omni_realtime_model") or "").strip()
    if gemini_live_name(rt_set):
        rt_set = ""
    tts_set = str(m.get("omni_tts_model") or "").strip()
    if gemini_live_name(tts_set):
        tts_set = ""
    return {"model": model, "voice": str(m.get("omni_voice") or "").strip() or DEFAULT_VOICE,
            "base_url": base, "key": key, "tts_base_url": tts_base, "tts_key": tts_key,
            "rt_url": rt_url, "rt_model": rt_set or realtime_model_for(model),
            "rt_key": (secrets.get("omni_realtime_key") if secrets else None) or key,
            "rt_on": rt_on, "gemini_route": gemini_route,
            "tts_model": tts_set,
            "mode": mode if mode in MODES else "auto",
            "gemini_model": gmodel,
            "gemini_voice": str(m.get("omni_gemini_voice") or "").strip() or DEFAULT_GEMINI_VOICE,
            "gemini_url": gemini_url_for(str(m.get("omni_gemini_url") or "")), "gemini_key": gkey,
            "proxy": str(m.get("omni_proxy") or "").strip() or gem_pproxy,
            "gemini_timeout": _env_f("AIW_OMNI_GEMINI_TIMEOUT", 8.0),
            # v3.9.35 Gemini automatic activity detection: start low|high|api ("" = low), end low|high ("" = API
            # default), silence ms ("" = API default)
            "gemini_vad_start": str(m.get("omni_gemini_vad_start") or "").strip().lower(),
            "gemini_vad_end": str(m.get("omni_gemini_vad_end") or "").strip().lower(),
            "gemini_silence_ms": str(m.get("omni_gemini_silence_ms") or "").strip(),
            # v3.9.37: barge-in ("" = auto = on | on | off -> activityHandling NO_INTERRUPTION) and the clients' echo
            # gate ("" = on | off)
            "gemini_barge_in": str(m.get("omni_gemini_barge_in") or "").strip().lower(),
            "echo_gate": str(m.get("omni_echo_gate") or "").strip().lower(),
            # v4.0.4 Gemini 4 Live Proactive Video ("" = auto = on for gemini-4* video calls | on | off)
            "gemini_proactive_video": str(m.get("omni_gemini_proactive_video") or "").strip().lower(),
            "max_seconds": max(60.0, min(minutes, 240.0) * 60),
            "rt_timeout": _env_f("AIW_OMNI_RT_TIMEOUT", 5.0), "max_fps": _env_f("AIW_OMNI_MAX_FPS", 1.0),
            "idle_s": _env_f("AIW_OMNI_IDLE", 30.0), "audio_format": os.environ.get("AIW_OMNI_AUDIO_FORMAT", "wav")}


def public(cfg: dict, store=None) -> dict:
    """What GET /api/omni/status shows (no keys)."""
    out = {"enabled": enabled(cfg), "model": cfg["model"], "voice": cfg["voice"], "voices": VOICES,
           "realtime_url": cfg["rt_url"], "realtime_model": cfg["rt_model"], "tts_model": cfg["tts_model"],
           "mode": cfg["mode"], "max_minutes": int(cfg["max_seconds"] // 60), "has_realtime_key": bool(cfg["rt_key"]),
           "gemini": {"on": gemini_on(cfg), "model": cfg["gemini_model"], "voice": cfg["gemini_voice"],
                      "voices": GEMINI_VOICES, "url": cfg["gemini_url"], "has_key": bool(cfg["gemini_key"]),
                      "proxy": bool(cfg["proxy"]), "route": bool(cfg.get("gemini_route")),
                      "vad": vad_config(with_defaults(cfg)),
                      "barge_in": barge_in_on(with_defaults(cfg)),
                      "gemini4": gemini4_name(cfg["gemini_model"]),
                      "proactive_video": proactive_video_on(with_defaults(cfg), True)},
           "echo_gate": echo_gate_on(with_defaults(cfg)),
           "realtime_on": bool(cfg.get("rt_on", True)), "family": family(cfg), "hint": hint_for(cfg)}
    if not out["enabled"]:
        out["message"] = disabled_message(cfg)
    if store is not None:
        out["probe"] = (store.kv_get("omni_probe", {}) or {}).get(cfg["model"])
    return out


# ---------------------------------------------------------------------------------------------------------- audio
def b64d(s: Any) -> Optional[bytes]:
    if not isinstance(s, str) or not s:
        return None
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return None


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def to_wav(pcm: bytes, rate: int = IN_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def strip_wav(b: bytes) -> bytes:
    """A first audio chunk that is a whole WAV file: keep only the samples after its "data" header."""
    if b[:4] == b"RIFF":
        i = b.find(b"data", 12)
        if i >= 0:
            return b[i + 8:]
    return b


def rms(pcm: bytes) -> float:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return 0.0
    return (sum(x * x for x in a) / len(a)) ** 0.5


class EnergyVAD:
    """Energy VAD with an adaptive noise floor, a short pre-roll and a hangover: feed pcm16 16 kHz, get events
    ("start", None) when speech begins and ("end", pcm of the utterance incl. pre-roll) when it stops.
    boost > 1 raises the bar while the assistant's own voice may still be coming out of the speaker."""
    FRAME = 320 * 2   # 20 ms

    def __init__(self, start_ms: int = 80, hang_ms: int = 700, pre_ms: int = 300, min_ms: int = 250,
                 max_ms: int = 30000, floor: float = 350.0, ratio: float = 3.0):
        self.start_n, self.hang_n = start_ms // 20, hang_ms // 20
        self.pre_n, self.min_n, self.max_n = pre_ms // 20, min_ms // 20, max_ms // 20
        self.floor, self.ratio = floor, ratio
        self.noise = floor / 2
        self.boost = 1.0
        self.buf = b""
        self.pre: list[bytes] = []
        self.speech = False
        self.run = 0          # consecutive loud frames before start / quiet frames after
        self.voiced = 0
        self.seg: list[bytes] = []

    def threshold(self) -> float:
        return max(self.floor, self.noise * self.ratio) * self.boost

    def feed(self, pcm: bytes) -> list[tuple]:
        out = []
        self.buf += pcm
        while len(self.buf) >= self.FRAME:
            fr, self.buf = self.buf[:self.FRAME], self.buf[self.FRAME:]
            e = rms(fr)
            loud = e > self.threshold()
            if not self.speech:
                if not loud:   # learn the room only from quiet frames
                    self.noise = 0.95 * self.noise + 0.05 * e
                self.pre = (self.pre + [fr])[-(self.pre_n + self.start_n):]
                self.run = self.run + 1 if loud else 0
                if self.run >= self.start_n:
                    self.speech, self.seg, self.voiced, self.run = True, list(self.pre), self.run, 0
                    self.pre = []
                    out.append(("start", None))
                continue
            self.seg.append(fr)
            if loud:
                self.voiced += 1
                self.run = 0
            else:
                self.run += 1
            if self.run >= self.hang_n or len(self.seg) >= self.max_n:
                seg, voiced = b"".join(self.seg), self.voiced
                self.speech, self.seg, self.run, self.voiced = False, [], 0, 0
                out.append(("end", seg if voiced >= self.min_n else b""))
        return out


# ---------------------------------------------------------------------------------------------------------- tools
TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "create_aiw_task",
        "description": "把需要在电脑或 iPhone 上完成的事交给 aiw 作为新任务执行（例如：在 iPhone 上操作微信/飞猪/淘宝/设置、清理手机系统缓存；"
                       "或在电脑上查资料写文档、操作软件、画图、写代码、查机票比价、订餐厅），完成后会自动语音播报并推送。"
                       "只在用户在这通电话里亲口明确要你去做某件事时调用；聊天记录里以前的请求不算，不要替用户重复执行。",
        "parameters": {"type": "object", "properties": {
            "goal": {"type": "string", "description": "任务目标，用一两句完整中文写清楚要做什么、交付什么"},
            "target": {"type": "string", "enum": ["auto", "iphone", "computer"],
                       "description": "执行设备：auto（默认，按关键词自动判断 iPhone 或电脑）、iphone（强制操作用户的 iPhone）、computer（强制用电脑/VM）"}},
            "required": ["goal"]}}},
    {"type": "function", "function": {
        "name": "task_status",
        "description": "查询 aiw 任务的最新进度（不传 task_id 时返回最近的几个任务）",
        "parameters": {"type": "object", "properties": {
            "task_id": {"type": "string", "description": "任务 id，可选"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "confirm_aiw_task",
        "description": "当 aiw 任务（特别是操作 iPhone 界面或清理缓存）等待用户确认时，在用户口头明确说“同意/确认/好”或“取消/拒绝”后调用，"
                       "免去用户切回 App 点按钮。",
        "parameters": {"type": "object", "properties": {
            "approve": {"type": "boolean", "description": "true 同意继续执行（iPhone 任务自动本任务内免重复询问），false 拒绝"},
            "task_id": {"type": "string", "description": "要确认的任务 id，不填默认最近一条等待确认的任务"}},
            "required": ["approve"]}}},
    {"type": "function", "function": {
        "name": "update_aiw_task",
        "description": "实时修改、纠偏或停止正在执行的 aiw 任务，无需等任务跑完！当用户发现识别错字（如把“黄艳”听成“黄燕”、把“湘菜”听成“香菜”）、"
                       "中途补充要求、回答任务提问、或要求立刻停止/改词重做时，立刻调用此工具。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["instruct", "edit", "stop"],
                       "description": "instruct=向运行中任务实时注入纠偏/补充或回答它的提问（下一步立刻生效）；edit=停止当前跑偏任务并用修正后的新目标立刻重做；stop=立刻停止任务"},
            "text": {"type": "string", "description": "action=instruct 或 edit 时的纠偏内容、新目标或回答文字"},
            "task_id": {"type": "string", "description": "任务 id，不填默认当前正在执行或最近一条任务"}},
            "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "end_call",
        "description": "当用户明确要求结束本次通话（如“挂断/退出通话/退出吧/再见/拜拜/先这样/不用了挂吧”）时调用，先简短道别一句，然后自动挂断退出通话界面。",
        "parameters": {"type": "object", "properties": {
            "farewell": {"type": "string", "description": "挂断前的简短道别语，如“好的，再见！”"}},
            "required": []}}},
]

PHONE_TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "iphone_quick_action",
        "description": "即时语音遥控用户的 iPhone（半秒响应，适合单步操作）：打开 App（open_app）、按系统键（home 回桌面/back 返回/app_switcher 多任务/volume_up/volume_down）、"
                       "上下左右滑动屏幕（swipe）、或扫描手机系统与应用缓存（cache_scan）。多步复杂操作（如查机票、发消息、清理缓存）请用 create_aiw_task(target=\"iphone\")。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["open_app", "key", "swipe", "cache_scan"],
                       "description": "要执行的即时动作"},
            "app": {"type": "string", "description": "action=open_app 时 App 的名字（如「飞猪旅行」「微信」）。不确定 bundle id 时只给名字，手机会按名字找已安装的 App，不要编 bundle id"},
            "bundle_id": {"type": "string", "description": "action=open_app 时的 App bundle_id（确定才给），如微信 com.tencent.xin、飞猪 com.taobao.travel、设置 com.apple.Preferences、淘宝 com.taobao.taobao4iphone、小红书 com.xingin.discover、美团 com.meituan.imeituan、京东 com.360buy.jdmobile、携程 ctrip.wireless"},
            "key": {"type": "string", "enum": ["home", "back", "app_switcher", "volume_up", "volume_down", "enter", "delete"],
                    "description": "action=key 时的按键"},
            "direction": {"type": "string", "enum": ["up", "down", "left", "right"],
                          "description": "action=swipe 时的滑动方向（up 向上滑看下面内容，down 向下滑）"}},
            "required": ["action"]}}},
]

# v4.0.19 微信陪聊模式: keep talking with one WeChat contact by voice (wechat_chat.py)
WECHAT_CHAT_SPEC = {"type": "function", "function": {
    "name": "wechat_chat",
    "description": "微信陪聊模式：用户用「陪聊模式」指令时才用，例如「陪聊模式」「进入陪聊模式，跟黄艳聊」「陪聊模式跟置顶的聊」。"
                   "action=start 进入（contact 填用户说的名字，同音错字没关系，会按拼音在微信里匹配；用户说「置顶的」「置顶消息」「第一条」"
                   "时 contact 填「置顶」；说「就聊当前这个」时填「当前」）。用户只说「陪聊模式」没说跟谁时，先问「跟谁聊？」，不要调用。"
                   "陪聊中对方的新消息会自动播报给你；用户口述回复时 action=send（先复述「回复黄艳：……，发吗？」，用户确认后带 confirmed=true）；"
                   "用户说「播放」「放一下」「听一下」时 action=play_voice 直接点击微信语音条播放原声；"
                   "用户说「转文字」时 action=voice_to_text；用户说「结束陪聊」「退出陪聊」时 action=stop。",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["start", "send", "stop", "voice_to_text", "play_voice"],
                   "description": "start 进入陪聊；send 发送回复；stop 结束陪聊；play_voice 直接点击对方最近一条语音播放原声；voice_to_text 把对方最近一条语音转成文字"},
        "contact": {"type": "string", "description": "action=start 时：用户说的联系人名字（备注名/昵称），或「置顶」「当前」"},
        "text": {"type": "string", "description": "action=send 时要发出的回复原文"},
        "confirmed": {"type": "boolean", "description": "action=send 时，用户已口头确认发送这句为 true"}},
        "required": ["action"]}}}

WECHAT_CHAT_NOTE = (
    "\n微信陪聊模式（wechat_chat 工具）：只有用户说「陪聊模式」这类指令（如「进入陪聊模式，跟黄艳聊」「陪聊模式，跟置顶的聊」）才进入，"
    "普通的「帮我回个微信」仍用 create_aiw_task。用户只说「陪聊模式」没说跟谁，先问「跟谁聊？」；"
    "说「置顶的」「置顶消息」「第一条」就 contact 填「置顶」。名字有同音错字也直接传，工具会在微信聊天列表里按拼音匹配；"
    "工具返回有几个候选或「是不是某某」时，口头问用户，再用用户确认的名字重新 start。进入后告诉用户实际进入的是谁（「已进入和黄艳的聊天」）。"
    "陪聊中会收到【微信陪聊】系统播报，按「黄艳说：……」一字不改地原样念出来（不要概括），再问一句「怎么回？」；"
    "用户说出回复后，先简短复述「回复黄艳：……，发吗？」，用户说发/好/对后调用 wechat_chat(action=\"send\", text=原话, confirmed=true)，"
    "成功后只说「已发送」；用户说「不回」「先不回」就安静等下一条；"
    "用户说「播放」「放一下」「听一下」「听原声」「直接放」调用 action=\"play_voice\" 直接点击对方语音条播放（播完前保持安静，不要多说打断播放）；"
    "用户说「转文字」调用 action=\"voice_to_text\"，"
    "它返回的「黄艳说：……」要原样念给用户，转不成也要把原因说出来，不要沉默；"
    "用户说「结束陪聊」「退出陪聊」调用 action=\"stop\"。陪聊期间不要用 create_aiw_task 去发这些微信消息。")


# v4.0.23 voice readback: a notice that carries words to say verbatim (a WeChat transcript) must not be "summarised
# briefly" by the model, and a client that reads a notice out itself (no send_notice) reads only those words.
_VERBATIM_RE = re.compile(r"原样念给用户[:：]「(?P<say>.+?)」，再问一句「(?P<ask>[^」]{0,40})」", re.S)


def notice_prefix(text: str, gemini: bool = False) -> str:
    if "原样念给用户" in str(text or ""):
        return "［系统播报：把下面引号里的话一字不改地原样念给用户，不要概括，念完按要求问一句］"
    return "［系统播报，请直接用简短口语转告用户，不要重复创建已完成任务］" if gemini else "［系统播报，请直接用简短口语转告用户］"


def spoken_of(text: str) -> str:
    """What the user should hear of a notice when the client reads it out itself: the quoted words (+ the question)."""
    parts = []
    for m in _VERBATIM_RE.finditer(str(text or "")):
        say, ask = m.group("say").strip(), m.group("ask").strip()
        parts.append(say + ("" if say.endswith(("。", "！", "？", "!", "?")) else "。") + ask)
    return " ".join(parts) if parts else str(text or "")


def _one_line(v: Any, n: int) -> str:
    t = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
    return t if len(t) <= n else t[:n] + "…"


_SECRETISH = re.compile(r"^\s*\d{4,8}\s*$")


def tool_args_text(name: str, args: Any) -> str:
    """A tool call's arguments for the log: compact JSON, a PIN-like text masked."""
    a = args
    if isinstance(a, str):
        try:
            a = json.loads(a or "{}")
        except ValueError:
            return _one_line(a, 160)
    if isinstance(a, dict):
        a = {k: ("***" if k == "text" and _SECRETISH.match(str(v or "")) else v) for k, v in a.items()}
    try:
        return _one_line(json.dumps(a, ensure_ascii=False), 160)
    except (TypeError, ValueError):
        return _one_line(a, 160)


def _screen_tool_detail(name: str, args: Any, out: Any) -> str:
    """v4.0.78: safe diagnostic summary for screen_* tools on the call timeline (no user text / tree dumps)."""
    a = args if isinstance(args, dict) else {}
    safe: dict = {}
    for k in ("device", "action", "index", "nx", "ny", "x", "y", "direction", "key", "app", "seq", "confirmed", "max_steps"):
        if k in a and a[k] is not None and a[k] != "":
            safe[k] = a[k]
    for k in ("text", "goal", "hint"):
        if isinstance(a.get(k), str) and a[k]:
            safe[k] = f"<{len(a[k])}字>"
    head = str(out or "").split("\n【屏幕控件】", 1)[0].split("\n（控件列表未变", 1)[0]
    head = re.sub(r"\d{4,8}", "***", head)
    arg_s = (" " + json.dumps(safe, ensure_ascii=False)) if safe else ""
    out_s = _one_line(head, 90)
    return f"{arg_s} → {out_s}" if out_s else arg_s


class ToolBridge:
    """Functions a call may use: tasks (auto/iPhone/VM), verbal confirmation, optional Home Assistant and iPhone quick actions."""
    MAX_TASKS = 5

    def __init__(self, chat):
        self.chat = chat
        self.tasks: list[str] = []
        self.pending_confirms: list[dict] = []   # [{"task_id", "session_id", "reason", "is_phone"}]
        self.ha = None            # v3.9.94: Home Assistant, when 设置 › 智能家居 is connected
        self.home = ""            # device names by room, for the instructions
        self.phone_id: Optional[str] = None      # v4.0.11: available ui.control iPhone target
        self.on_hangup: Optional[Callable[[str], None]] = None   # v4.0.16: end_call triggers delayed auto-hangup
        self.wechat = None        # v4.0.19 微信陪聊: wechat_chat.WeChatChat while one runs
        self.announce: Optional[Callable[[str], Awaitable[None]]] = None   # set by OmniCall (held while parked)
        self.on_status: Optional[Callable[[dict], Awaitable[None]]] = None  # 「陪聊中：张三」 to the app
        self.voice_tasks: dict = {}   # v4.0.23: task id -> goal of a 语音转文字 task (its end reads the transcript out)
        self.voice_told: set = set()  # v4.0.23: those whose end was already read out (once per task)
        self.screen = None            # v4.0.48 通话中控制屏幕: screen_control.ScreenControl when the setting is on
        self.diag = None              # v4.0.54: the call's CallDiag (tool calls are logged there)

    async def run(self, name: str, args: Any) -> str:
        """v4.0.54: every tool call the model makes lands on the 通话诊断 timeline: name, arguments, result, time."""
        t0 = time.time()
        out = ""
        try:
            out = await self._run(name, args)
            return out
        finally:
            d = self.diag
            if d is not None:
                with contextlib.suppress(Exception):
                    blocked = name == "create_aiw_task" and str(out).startswith("没有交给后台")
                    detail = (_screen_tool_detail(name, args, out) if name.startswith("screen_")
                              else f" {tool_args_text(name, args)} → {_one_line(out, 160)}")
                    d.ev(f"tool {name}{detail} ({(time.time() - t0) * 1000:.0f}ms)"
                         + (" [控屏中，已拦截交给后台]" if blocked else ""), warn=blocked)

    async def prepare(self) -> str:
        """Prepare Home Assistant and iPhone UI control capabilities for this call (never fatal)."""
        notes: list[str] = []
        st = getattr(self.chat, "store", None)
        sec = getattr(self.chat, "secrets", None)
        try:
            from . import phone_target as _pt
            if st is not None:
                self.phone_id = _pt.pick_phone(st)
                if self.phone_id:
                    notes.append(
                        "\n用户的 iPhone 界面控制已就绪：用户语音让你操作手机时——\n"
                        "- 单步即时遥控（回桌面、返回、上下滑、打开某个 App、扫描手机缓存）直接用 iphone_quick_action；\n"
                        "- 多步操作（打开飞猪查机票、在微信查消息、在淘宝/京东搜商品、清理手机缓存等）调用 create_aiw_task 且 target 设 \"iphone\"，"
                        "做完或需要确认时系统会自动播报给你；\n"
                        "- 收到系统播报「任务需要确认」时，立刻用一句话口头问用户是否同意，用户口头同意后调用 confirm_aiw_task(approve=true) 放行，不要让用户切回 App 点按钮。\n"
                        "- 用户让把微信里某人的语音转成文字/听听某人语音说了什么（不在陪聊中）：调用 create_aiw_task(target=\"iphone\")，"
                        "goal 写「在微信里打开某某的聊天，把他最近的语音转成文字，结果里一字不改地写出原文」；转好后系统会播报"
                        "【语音转文字】某某说：……，你要一字不改地原样念给用户，再问一句「怎么回？」；转不成也会播报原因，要说给用户听。"
                    )
                    if self.wechat_on():
                        notes.append(WECHAT_CHAT_NOTE)
        except Exception as e:  # noqa: BLE001
            log.warning("omni phone prepare: %s", e)
            self.phone_id = None
        try:
            from . import home_assistant as _ha
            if _ha.enabled(st, sec):
                self.ha = _ha.HomeAssistant(st, sec)
                try:
                    self.home = await asyncio.wait_for(self.ha.summary(), 4)
                except Exception as e:  # noqa: BLE001  the tools still work; the model just looks devices up
                    log.info("omni ha summary: %s", e)
                s = ("\n家里的 Home Assistant 已接入：用户让开关或调节家里的设备（灯、空调、窗帘、风扇、电视、扫地机、场景）时，"
                     "直接调用 ha_control，做完用一句话告诉用户结果；问家里状态（温度、湿度、哪些灯开着、门窗）用 ha_devices。"
                     "名字对应多个设备时问用户要哪个。开锁、撤防、开车库门必须先口头问用户，用户明确同意后才加 confirm=true。"
                     "这些不要交给 aiw 任务。")
                if self.home:
                    s += "\n家里的设备（房间：设备名）：" + self.home[:1500]
                notes.append(s)
        except Exception as e:  # noqa: BLE001
            log.warning("omni ha prepare: %s", e)
            self.ha = None
        return "".join(notes)

    def specs(self) -> list:
        out = list(TOOL_SPECS)
        if self.ha is not None:
            from . import home_assistant as _ha
            out.extend(_ha.SPECS)
        if self.phone_id:
            if self.screen is None:   # v4.0.69: when screen_control is active, unify all phone actions under screen_* / screen_do
                out.extend(PHONE_TOOL_SPECS)
            if self.wechat_on():
                out.append(WECHAT_CHAT_SPEC)
        if self.screen is not None:   # v4.0.48 通话中控制屏幕
            from . import screen_control as _sc
            out.extend(_sc.SCREEN_TOOL_SPECS)
        return out

    def wechat_on(self) -> bool:
        from . import wechat_chat as _wc
        return _wc.enabled(getattr(self.chat, "store", None))

    async def close(self):
        """v4.0.19: the call ended - no 陪聊 poller may outlive it."""
        w, self.wechat = self.wechat, None
        if w is not None:
            try:
                await w.stop("call_end", quiet=True)
            except Exception as e:  # noqa: BLE001
                log.warning("omni wechat stop: %s", e)

    async def _wechat(self, args: dict) -> str:
        from . import device_bridge as _db, phone_target as _pt, wechat_chat as _wc
        act = str(args.get("action") or "").strip().lower()
        w = self.wechat
        if act == "stop":
            if w is None:
                return "现在没有在陪聊"
            return await w.stop("user")
        if act == "send":
            if w is None or w.state not in ("active", "paused"):
                return "现在没在陪聊，先说「跟某某聊微信」开始"
            text = str(args.get("text") or "").strip()
            if not text:
                return "没听清要回什么，请用户再说一遍"
            store = getattr(self.chat, "store", None)
            if _db.iphone_auto_mode(store) != "all" and not bool(args.get("confirmed")):
                return (f"还没发。请先向用户复述「回复{w.contact}：{text[:80]}，发吗？」，"
                        "用户说发/好/对后再调用 wechat_chat(action=\"send\", text=原话, confirmed=true)")
            return await w.send(text)
        if act == "play_voice":
            if w is None or w.state not in ("active", "paused"):
                return ("现在没在陪聊，这个动作用不了。请改为调用 create_aiw_task(target=\"iphone\", goal=\"在微信里打开<联系人>的聊天，"
                        "点击他最新一条语音消息直接播放\")，并告诉用户「我让手机点开播放」；不知道是谁的语音就先问用户。")
            return await w.play_voice()
        if act == "voice_to_text":
            if w is None or w.state not in ("active", "paused"):   # v4.0.23: not a dead end - say what happens instead
                return ("现在没在陪聊，这个动作用不了。请改为调用 create_aiw_task(target=\"iphone\", goal=\"在微信里打开<联系人>的聊天，"
                        "把他最近的语音转成文字，结果里一字不改地写出原文\")，并告诉用户「我让手机去转，转好了念给你」；"
                        "不知道是谁的语音就先问用户。")
            return await w.voice_to_text()
        if act != "start":
            return f"不支持的动作：{act}"
        if not self.wechat_on():
            return "微信陪聊模式在设置里关掉了"
        store = getattr(self.chat, "store", None)
        pid = self.phone_id or (_pt.pick_phone(store) if store is not None else None)
        if not pid:
            return "当前没有可用的 iPhone 界面控制设备，请确认巨魔版 AIW 已打开设备能力"
        hub = _db.existing_hub(store)
        if hub is None:
            return "设备桥未启动"

        async def _say(text: str):
            if self.announce is not None:
                await self.announce(text)

        async def _status(ev: dict):
            if self.on_status is not None:
                await self.on_status(ev)
        if w is None:
            w = self.wechat = _wc.WeChatChat(hub, _pt.device_of(pid) or "", _say, _status, store)
        return await w.start(str(args.get("contact") or ""))

    async def _run(self, name: str, args: Any) -> str:
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                args = {}
        args = args if isinstance(args, dict) else {}
        try:
            if getattr(self.screen, "teaching", False) and not name.startswith("screen_") and name not in ("end_call", "task_status"):
                return "只读教学中，请使用 screen_guide"
            if name == "create_aiw_task":
                ref = self.screen.handoff_refusal() if self.screen is not None else ""   # v4.0.54
                if ref:
                    return ref
                return await self._create(str(args.get("goal") or "").strip(), str(args.get("target") or "auto").strip().lower())
            if name == "task_status":
                return await self._status(str(args.get("task_id") or "").strip())
            if name == "confirm_aiw_task":
                return await self._confirm(bool(args.get("approve")), str(args.get("task_id") or "").strip())
            if name == "update_aiw_task":
                return await self._update(
                    str(args.get("action") or "instruct").strip().lower(),
                    str(args.get("text") or "").strip(),
                    str(args.get("task_id") or "").strip(),
                )
            if name == "end_call":
                farewell = str(args.get("farewell") or "好的，再见！").strip()
                if self.on_hangup is not None:
                    self.on_hangup(farewell)
                return f"已安排自动挂断通话，请用一句话简短道别（例如“{farewell[:24]}”），马上会自动退出"
            if name == "iphone_quick_action":
                return await self._iphone_quick(args)
            if name == "wechat_chat":
                return await self._wechat(args)
            if name.startswith("screen_") and self.screen is not None:   # v4.0.48 通话中控制屏幕
                return await self.screen.run_tool(name, args)
            if name.startswith("ha_") and self.ha is not None:
                from . import home_assistant as _ha
                return await _ha.run_tool(self.ha, name, args)
        except Exception as e:  # noqa: BLE001  a tool failure is spoken, never kills the call
            log.warning("omni tool %s: %s", name, e)
            return f"没办成：{type(e).__name__}"
        return f"没有这个工具：{name}"

    async def _create(self, goal: str, target: str = "auto") -> str:
        if not goal:
            return "没听清要做什么，请用户再说一遍任务目标"
        if self.chat is None:
            return "现在交不了任务（聊天未就绪）"
        if len(self.tasks) >= self.MAX_TASKS:
            return f"这次通话已经交了 {self.MAX_TASKS} 个任务，先等它们做完"
        from . import phone_target as _pt
        mid: Optional[str] = "auto"
        if target == "iphone":
            mid = self.phone_id or _pt.pick_phone(self.chat.store)
            if not mid:
                return "当前没有可用的 iPhone 界面控制设备，请确认巨魔版 AIW 已打开设备能力"
        elif target == "computer":
            mid = None
        card = await self.chat.start_task(goal[:2000], machine_id=mid, origin="call", source="chat")
        d = (card or {}).get("data") or {}
        if not d.get("task_id"):
            return "没能交给 aiw：" + str((card or {}).get("text") or "")[:120]
        self.tasks.append(d["task_id"])
        voice = False
        try:   # v4.0.23: a 语音转文字 task's end reads the transcript out (voice_readback)
            from agent_runtime import phone_voice as _pv
            voice = _pv.is_voice_goal(goal)
        except Exception:  # noqa: BLE001
            voice = False
        if voice:
            self.voice_tasks[d["task_id"]] = goal[:200]
        try:   # v4.0.17: its iPhone steps may run without a card (设置「iPhone 操作直接放行」)
            from . import device_bridge as _db
            _db.mark_call_task(d["task_id"])
        except Exception:  # noqa: BLE001
            pass
        on_phone = _pt.is_phone(d.get("machine_id"))
        where = "你的 iPhone" if on_phone else "电脑"
        if voice:
            return (f"已交给 aiw（在{where}执行，任务「{d.get('title') or goal[:20]}」，id {d['task_id']}）。请简短告诉用户"
                    "「我让手机去转文字，转好了念给你」。转好后系统会播报【语音转文字】某某说：……，到时一字不改地念给用户")
        return f"已交给 aiw，完成后推送（在{where}执行，任务「{d.get('title') or goal[:20]}」，id {d['task_id']}，有进展或需要确认时会自动播报）"

    async def _confirm(self, approve: bool, task_id: str = "") -> str:
        if self.chat is None or not getattr(self.chat, "sessions", None):
            return "当前没有可确认的任务"
        sessions = self.chat.sessions
        target = None
        if task_id:
            target = next((x for x in reversed(self.pending_confirms) if x.get("task_id") == task_id), None)
        elif self.pending_confirms:
            target = self.pending_confirms[-1]
        sid = target.get("session_id") if target else None
        is_phone = bool(target.get("is_phone")) if target else False
        if not sid:
            # Fallback: scan live sessions for any waiting confirm
            live_map = getattr(sessions, "live", {}) or {}
            for s_id, live in reversed(list(live_map.items())):
                if getattr(live, "confirm_info", None):
                    if not task_id or getattr(getattr(live, "task", None), "id", None) == task_id:
                        sid = s_id
                        from . import phone_target as _pt
                        is_phone = _pt.is_phone(getattr(getattr(live, "task", None), "machine_id", None))
                        break
        if not sid:
            return "当前没有正在等待确认的步骤"
        try:
            scope = "task" if (approve and is_phone) else None
            answered = sessions.answer_confirm(sid, approve, *( (scope,) if scope else () ))
            self.pending_confirms = [x for x in self.pending_confirms if x.get("session_id") != sid]
            if not answered:
                return "这条确认已经过期或已处理"
            return "已口头同意，任务继续执行" if approve else "已取消该操作"
        except KeyError:
            return "该任务会话已结束"

    async def _update(self, action: str, text: str = "", task_id: str = "") -> str:
        """v4.0.15: live mid-flight correction / edit / stop of a running or recent task from voice call."""
        if self.chat is None or not getattr(self.chat, "sessions", None):
            return "当前没有可操作的任务会话"
        sessions = self.chat.sessions
        tid = task_id
        if not tid:
            # Prefer a currently live task from this call, then any live task, then most recent task from this call
            for t in reversed(self.tasks):
                lv = sessions.live_for_task(t) if hasattr(sessions, "live_for_task") else None
                if lv is not None and (not getattr(lv, "runner", None) or not lv.runner.done()):
                    tid = t
                    break
        if not tid:
            live_map = getattr(sessions, "live", {}) or {}
            for lv in reversed(list(live_map.values())):
                lt = getattr(lv, "task", None)
                if lt is not None and getattr(lt, "id", None):
                    tid = lt.id
                    break
        if not tid and self.tasks:
            tid = self.tasks[-1]
        if not tid:
            return "没有找到正在执行的任务"

        if action == "stop":
            cancelled = sessions.cancel_queued(tid) if hasattr(sessions, "cancel_queued") else False
            lv = sessions.live_for_task(tid) if hasattr(sessions, "live_for_task") else None
            if lv is not None and hasattr(sessions, "control"):
                await sessions.control(lv.id, "stop", source="call", reason="用户语音停止")
                return "已立刻停止当前任务"
            if cancelled:
                return "已取消排队中的任务"
            return "该任务已经结束了"

        if not text:
            return "请告诉我要修改或补充什么内容"

        if action == "edit":
            lv = sessions.live_for_task(tid) if hasattr(sessions, "live_for_task") else None
            if lv is not None and hasattr(sessions, "control"):
                await sessions.control(lv.id, "stop", source="call", reason="用户语音修改重做")
            try:
                res = await sessions.edit_task(tid, text[:2000])
                nt = ((res or {}).get("task") or {}).get("id")
                if nt and nt not in self.tasks:
                    self.tasks.append(nt)
                return f"已停止原任务，立刻按新要求重做：{text[:80]}"
            except Exception as e:  # noqa: BLE001
                return f"修改重做失败：{str(e)[:120]}"

        # Default: instruct (live mid-flight injection into next step OR answering ask_user question)
        try:
            res = await sessions.instruct(tid, text[:2000])
            if isinstance(res, dict) and res.get("answered"):
                return f"已把你的回答发给任务，继续执行：{text[:80]}"
            nt = ((res or {}).get("task") or {}).get("id") if isinstance(res, dict) else None
            if nt and nt not in self.tasks:
                self.tasks.append(nt)
            return f"已把你的纠偏实时注入当前任务，下一步立刻按新指示执行：{text[:80]}"
        except Exception as e:  # noqa: BLE001
            return f"实时补充失败：{str(e)[:120]}"

    async def _iphone_quick(self, args: dict) -> str:
        if self.chat is None or not getattr(self.chat, "store", None):
            return "现在连不上 iPhone"
        from . import device_bridge as _db, phone_target as _pt
        pid = self.phone_id or _pt.pick_phone(self.chat.store)
        if not pid:
            return "iPhone 界面控制未开启或未连接"
        hub = _db.existing_hub(self.chat.store)
        if hub is None:
            return "设备桥未启动"
        act = str(args.get("action") or "").strip().lower()
        tool_map = {"open_app": "ui_open_app", "key": "ui_key", "swipe": "ui_swipe", "cache_scan": "ui_cache_scan"}
        tool = tool_map.get(act)
        if not tool:
            return f"不支持的动作：{act}"
        raw_args: dict = {}
        if act == "open_app":
            raw_b = str(args.get("bundle_id") or "").strip()
            aliases = {
                "微信": "com.tencent.xin", "wechat": "com.tencent.xin",
                "支付宝": "com.alipay.iphoneclient", "alipay": "com.alipay.iphoneclient",
                "飞猪": "com.taobao.travel", "飞猪旅行": "com.taobao.travel", "fliggy": "com.taobao.travel",
                "淘宝": "com.taobao.taobao4iphone", "taobao": "com.taobao.taobao4iphone",
                "京东": "com.360buy.jdmobile", "jd": "com.360buy.jdmobile",
                "美团": "com.meituan.imeituan", "meituan": "com.meituan.imeituan",
                "抖音": "com.ss.iphone.ugc.Aweme", "douyin": "com.ss.iphone.ugc.Aweme",
                "小红书": "com.xingin.discover", "xhs": "com.xingin.discover",
                "哔哩哔哩": "tv.danmaku.bilianime", "b站": "tv.danmaku.bilianime", "bilibili": "tv.danmaku.bilianime",
                "高德": "com.autonavi.amap", "高德地图": "com.autonavi.amap",
                "百度地图": "com.baidu.map",
                "携程": "ctrip.wireless", "携程旅行": "ctrip.wireless",
                "大众点评": "com.dianping.dpscope", "点评": "com.dianping.dpscope",
                "饿了么": "me.ele.ios.eleme",
                "拼多多": "com.xunmeng.pinduoduo",
                "滴滴": "com.xiaojukeji.didi", "滴滴出行": "com.xiaojukeji.didi",
                "网易云音乐": "com.netease.cloudmusic", "网易云": "com.netease.cloudmusic",
                "qq": "com.tencent.mqq", "钉钉": "com.laiwang.DingTalk",
                "飞书": "com.bytedance.ee.lark", "企业微信": "com.tencent.ww",
                "设置": "com.apple.Preferences", "settings": "com.apple.Preferences",
                "safari": "com.apple.mobilesafari", "浏览器": "com.apple.mobilesafari",
                "相册": "com.apple.mobileslideshow", "照片": "com.apple.mobileslideshow",
                "备忘录": "com.apple.mobilenotes", "信息": "com.apple.MobileSMS", "短信": "com.apple.MobileSMS",
                "无边记": "com.apple.freeform", "freeform": "com.apple.freeform", "提醒事项": "com.apple.reminders",
                "文件": "com.apple.DocumentsApp", "时钟": "com.apple.mobiletimer", "计算器": "com.apple.calculator",
                "天气": "com.apple.weather", "相机": "com.apple.camera", "地图": "com.apple.Maps", "日历": "com.apple.mobilecal",
                "快捷指令": "com.apple.shortcuts", "app store": "com.apple.AppStore",
            }
            app = str(args.get("app") or "").strip()
            # v4.0.62: the app's name, or a guessed id like com.fliggy whose word is a known app (飞猪 = com.taobao.travel)
            hit = aliases.get(raw_b.lower()) or aliases.get(raw_b) or aliases.get(app.lower()) or aliases.get(app)
            guessed = False
            if not hit and raw_b:
                hit = next((aliases[w] for w in raw_b.lower().split(".")[1:] if w in aliases), None)
                guessed = bool(hit)
            raw_args["bundle_id"] = hit or raw_b or app
            if app or guessed:
                raw_args["app"] = app or raw_b.split(".")[-1]
            import re as _re
            if not _re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$", raw_args["bundle_id"] or ""):
                raw_args["app"] = raw_args.get("app") or raw_args["bundle_id"]   # a name only: the phone looks it up
                raw_args["bundle_id"] = "app.byname"
        elif act == "key":
            raw_args["key"] = str(args.get("key") or "").strip().lower()
        elif act == "swipe":
            raw_args["direction"] = str(args.get("direction") or "up").strip().lower()
        err, clean = _db.validate_ui(tool, raw_args)
        if err:
            return f"参数不对：{err}"
        try:
            res = await asyncio.wait_for(hub.call(tool, clean, device_id=_pt.device_of(pid), ttl=25), 30)
        except Exception as e:  # noqa: BLE001
            return f"执行失败：{str(e)[:120]}"
        if isinstance(res, dict) and res.get("ok") is False:
            return f"没能完成：{res.get('error') or '未知错误'}"
        if act == "cache_scan":
            return str((res or {}).get("text") or f"扫描完成，总计 {(res or {}).get('total_text') or '0 B'}")[:900]
        if act == "open_app":
            return f"已打开 {(res or {}).get('foreground') or clean.get('bundle_id')}"
        return "已执行"

    async def _status(self, task_id: str) -> str:
        if self.chat is None:
            return "查不到任务"
        raw = await self.chat._task_status({"task_id": task_id} if task_id else {})
        try:
            tasks = (json.loads(raw) or {}).get("tasks") or []
        except ValueError:
            return str(raw)[:400]
        if not tasks:
            return "没有找到任务"
        from . import phone_target as _pt
        sessions = getattr(self.chat, "sessions", None)
        live_map = (getattr(sessions, "live", {}) or {}) if sessions is not None else {}
        live_by_tid = {}
        for sid, lv in live_map.items():
            lt = getattr(lv, "task", None)
            if lt is not None and getattr(lt, "id", None):
                live_by_tid[lt.id] = (sid, lv)
        parts = []
        for t in tasks[:3]:
            tid = t.get("id") or ""
            st = t.get("status") or ""
            where = "iPhone" if _pt.is_phone(t.get("machine_id")) else "电脑"
            extra = ""
            if tid in live_by_tid:
                sid, lv = live_by_tid[tid]
                ci = getattr(lv, "confirm_info", None)
                qi = getattr(lv, "question_info", None)
                if ci:
                    st = "waiting_confirm"
                    reason = str((ci.get("summary") or {}).get("title") or ci.get("reason") or ci.get("tool") or "操作").strip()
                    if not any(x.get("session_id") == sid for x in self.pending_confirms):
                        self.pending_confirms.append({"task_id": tid, "session_id": sid, "reason": reason,
                                                      "is_phone": _pt.is_phone(t.get("machine_id"))})
                    extra = f"（正在等你确认：{reason[:80]}，请立刻口头问用户是否同意，同意后调用 confirm_aiw_task(approve=true)）"
                elif qi:
                    st = "waiting_input"
                    qtxt = str(qi.get("question") or "").strip()
                    extra = f"（正在等你回答：{qtxt[:80]}）"
            if not extra and t.get("result"):
                extra = f"：{str(t.get('result') or '')[:400 if tid in self.voice_tasks else 100]}"
            parts.append(f"「{t.get('title')}」[{where}] {st}{extra}")
        return "；".join(parts)

    # ---------------------------------------------------------------- v4.0.23 语音转文字 readback
    def is_voice_task(self, task_id: str) -> bool:
        return bool(task_id) and (task_id in self.voice_tasks or task_id in self.voice_told)

    async def _screen_transcripts(self, machine_id: Optional[str]) -> list:
        """The newest converted voice of the other side on the phone's WeChat chat page, read straight from the
        screen ([(sender, transcript)] or []): the task may have converted it without writing the words down."""
        try:
            from . import device_bridge as _db, phone_target as _pt, wechat_chat as _wc
            store = getattr(self.chat, "store", None)
            if store is None or not _pt.is_phone(machine_id):
                return []
            hub = _db.existing_hub(store)
            if hub is None:
                return []

            async def _quiet(_t: str):
                return None
            w = _wc.WeChatChat(hub, _pt.device_of(machine_id) or "", _quiet, None, store)
            r = await asyncio.wait_for(w._tree(), 12)
            if r is None:
                return []
            p = _wc.read_page(r, "")
            if p.foreground and p.foreground != _wc.WECHAT:
                return []
            got = [m for m in p.msgs if not m.mine and m.kind == "voice_text"]
            return [(got[-1].sender, got[-1].transcript)] if got else []
        except Exception as e:  # noqa: BLE001  best effort: the notice still says what happened
            log.info("omni voice readback screen read: %s", e)
            return []

    async def voice_readback(self, task: Any, status: str, result: str) -> str:
        """The call notice for a finished 语音转文字 task: the transcript word for word (「黄艳说：……」 + 「怎么回？」),
        else why it failed - never just 「任务已完成」."""
        from . import wechat_chat as _wc
        from agent_runtime import phone_voice as _pv
        tid = getattr(task, "id", "") or ""
        self.voice_tasks.pop(tid, None)
        res = str(result or "").strip()
        pairs = _pv.parse_summary(res)
        if not pairs:
            pairs = await self._screen_transcripts(getattr(task, "machine_id", None))
        if pairs:
            return _wc.readback_notice(pairs)
        if status == "succeeded" and not _pv.failed_summary(res):
            why = "手机上的任务结束了，但没带回转出来的文字" + (f"（它说：{res[:80]}）" if res else "")
            return _wc.failure_notice(why, ask="要我再试一次吗？也可以在手机上直接看")
        why = re.sub(r"^\s*(?:转文字失败|失败)\s*[:：]\s*", "", res)[:160].strip()
        return _wc.failure_notice(why or f"手机上的任务没完成（{status or '失败'}）")


DEFAULT_CALL_TZ = "Asia/Shanghai"
_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def resolve_call_tz(tz_name: Any = "", chat=None) -> tuple[str, Any]:
    """v4.0.79: Resolve user's IANA timezone (explicit models.omni_timezone/profile.timezone override -> client start.tz -> AIW_TZ/non-UTC TZ -> Asia/Shanghai)."""
    from datetime import timedelta, timezone
    from zoneinfo import ZoneInfo

    cands: list[str] = []
    if chat is not None and getattr(chat, "store", None) is not None:
        with contextlib.suppress(Exception):
            models = chat.store.kv_get("models", {}) or {}
            mtz = str(models.get("omni_timezone") or "").strip()
            if mtz and mtz.lower() != "auto":
                cands.append(mtz[:64])
            prof = chat.store.kv_get("profile", {}) or {}
            ptz = str(prof.get("timezone") or "").strip()
            if ptz and ptz.lower() != "auto":
                cands.append(ptz[:64])
    if isinstance(tz_name, str) and tz_name.strip():
        cands.append(tz_name.strip()[:64])
    aiw_tz = os.environ.get("AIW_TZ", "").strip()
    if aiw_tz:
        cands.append(aiw_tz)
    sys_tz = os.environ.get("TZ", "").strip()
    if sys_tz and sys_tz.upper() not in ("UTC", "ETC/UTC", "GMT"):
        cands.append(sys_tz)
    cands.append(DEFAULT_CALL_TZ)
    for name in cands:
        try:
            return name, ZoneInfo(name)
        except Exception:  # noqa: BLE001
            continue
    return DEFAULT_CALL_TZ, timezone(timedelta(hours=8))


def local_time_info(tz_name: Any = "", chat=None, now_ts: Optional[float] = None) -> dict:
    """v4.0.79: Exact local datetime & Chinese time-of-day greeting guidance for voice/video calls."""
    from datetime import datetime

    name, z = resolve_call_tz(tz_name, chat)
    dt = datetime.fromtimestamp(time.time() if now_ts is None else float(now_ts), tz=z)
    h, m = dt.hour, dt.minute
    hm = (h, m)
    if hm < (5, 0):
        period, greet = "凌晨", "晚上好（或夜深了注意休息，严禁说早上好或下午好）"
    elif hm < (9, 0):
        period, greet = "早上", "早上好"
    elif hm < (11, 30):
        period, greet = "上午", "上午好"
    elif hm < (13, 30):
        period, greet = "中午", "中午好"
    elif hm < (18, 0):
        period, greet = "下午", "下午好"
    else:
        period, greet = "晚上", "晚上好（严禁说早上好或下午好）"
    return {
        "tz": name,
        "text": dt.strftime("%Y-%m-%d %H:%M"),
        "weekday": _WEEKDAYS_ZH[dt.weekday()],
        "period": period,
        "hour": h,
        "greet": greet,
    }


def instructions_for(chat, video: bool, tz: str = "") -> str:
    name = "小秘"
    who, recent, hotwords = "", "", ""
    if chat is not None:
        try:
            name = chat.agent_name()
            prof = chat.store.kv_get("profile", {}) or {}
            if prof.get("name"):
                who = f"用户叫{prof['name']}。"
            recent = chat.recent_text(6)[-1500:]
            m_items = []
            if getattr(chat, "memory", None) is not None and hasattr(chat.memory, "items"):
                m_items = chat.memory.items()[:30]
            elif getattr(chat, "store", None) is not None:
                m_items = [r for r in (chat.store.all("memories", limit=30) or []) if not r.get("superseded")]
            if m_items:
                hotwords = "\n".join(f"- {str(r.get('text') or '')[:120]}" for r in m_items if r.get("text"))[:1200]
        except Exception:  # noqa: BLE001
            pass
    ti = local_time_info(tz, chat)
    s = (f"你是{name}，正在和用户{'视频' if video else '语音'}通话。{who}"
         f"当前用户本地时间：{ti['text']}（{ti['weekday']}{ti['period']}，时区 {ti['tz']}）；"
         f"打招呼或涉及时间时必须严格以此本地时段为准（当前应问候“{ti['greet']}”）。"
         "用自然口语回答，简短（通常一到三句），不要用 Markdown、列表、表情符号或网址。")
    if video:
        s += "你能看到用户摄像头的画面，问到眼前的东西时结合画面回答，看不清就直说。"
    s += ("需要在电脑上做的较长工作（查资料写文档、操作软件、画图、写代码）调用 create_aiw_task 交给 aiw，然后告诉用户已交给 aiw、"
          "完成后会推送；问任务进度时调用 task_status。不要假装已经做完了没做的事。"
          "用户在通话里要查机票最低价或订餐厅时，也用 create_aiw_task，goal 写清出发地、目的地、日期（订餐厅写城市、位置、"
          "口味、日期时间、人数）；aiw 会比价或生成预订卡片，用户在手机 App 里自己确认，不要说已经订好了。\n"
          "语音同音词纠错与实时改任务规则：\n"
          "1) 语音识别容易出现中文同音错字，你必须结合语义和下方用户记忆优先选用正确写法：例如餐厅/美食语境里的“香菜主题餐厅/香菜馆”几乎一定是“湘菜（湖南菜）”（除非用户明确强调香菜料理）；"
          "涉及微信发消息的人名或生僻字，若记忆里有对应人名优先用记忆写法，拿不准时在 goal 里同时注明可能同音或先用半句话跟用户确认。\n"
          "2) 任务执行过程中，如果用户纠正了错字、改了主意、回答了任务提问，或让你立刻停掉重来，**马上调用 update_aiw_task**"
          "（action=\"instruct\" 实时把纠偏注入下一步、action=\"edit\" 立刻停止并改词重做、action=\"stop\" 立即停止），**绝对不要说“只能等这次任务做完再改”**。\n"
          "3) 任务在后台执行期间，你会不时收到系统发来的实时进展播报，请立刻用简短自然的一句话随口告诉用户当前做到哪了，不要冷场。\n"
          "4) 当用户明确说“挂断、退出通话、退出吧、再见、拜拜、先这样”要结束通话时，立刻调用 end_call 工具并简短道别一句，通话会自动挂断退出。\n"
          "5) 严禁编造或提前宣称已完成：所有操作必须以工具返回并核实的事实为准；实时控屏执行多步操作时保持安静，不要重复汇报中间进度。")
    if hotwords:
        s += "\n\n<用户记忆与常用词（人名/地名/偏好优先按这里的正确汉字拼写）>\n" + hotwords + "\n</用户记忆与常用词>"
    if recent:   # v3.9.39: background only. Unframed, the model took an old chat request as a new one and made a task
        s += ("\n\n以下是通话前文字聊天的最近几条，仅作背景，帮助你理解用户在说什么。"
              "里面的请求都已处理过或与本次通话无关：不要主动提起，不要据此调用任何工具；"
              "只有用户在这通电话里亲口提出的事才去做。\n<聊天背景>\n" + recent + "\n</聊天背景>")
    return s


# ---------------------------------------------------------------------------------------------------------- realtime
Emit = Callable[[dict], Awaitable[None]]


async def ws_connect(url: str, key: str, timeout: float):
    """websockets >= 13: the asyncio client (additional_headers); older: the legacy one (extra_headers)."""
    hdr = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        from websockets.asyncio.client import connect
        return await asyncio.wait_for(connect(url, additional_headers=hdr, open_timeout=timeout, max_size=8 * 1024 * 1024,
                                              ping_interval=20), timeout + 1)
    except ImportError:   # pragma: no cover
        import websockets
        return await asyncio.wait_for(websockets.connect(url, extra_headers=hdr, open_timeout=timeout,
                                                         max_size=8 * 1024 * 1024), timeout + 1)


class RealtimeBackend:
    mode = "realtime"

    def __init__(self, cfg: dict, emit: Emit, bridge: Optional[ToolBridge], instructions: str, video: bool):
        self.cfg, self.emit, self.bridge = cfg, emit, bridge
        self.instructions, self.video = instructions, video
        self.ws = None
        self.reader: Optional[asyncio.Task] = None
        self.responding = False
        self.audio_sent = False
        self.pending_frame: Optional[str] = None
        self.said = ""            # assistant transcript of the response being spoken
        self.heard = ""
        self.closed = False
        self.audio_out = True
        self.jobs: set = set()
        self.images_sent = 0
        self.video_rejected = False   # v4.0.48: the endpoint refused input_image_buffer.append (screen control: tree only)

    def session(self, tools: bool, asr: bool = True) -> dict:
        v = self.cfg["voice"]
        s = {"modalities": ["text", "audio"], "instructions": self.instructions, "voice": v,
             "input_audio_format": "pcm16", "output_audio_format": "pcm16",
             "audio": {"input": {"format": {"type": "pcm", "sample_rate": IN_RATE}},
                       "output": {"voice": v, "format": {"type": "pcm", "sample_rate": OUT_RATE}}},
             "turn_detection": {"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 300, "silence_duration_ms": 800}}
        if asr:   # the user's words for captions / the transcript (DashScope's realtime ASR model)
            s["input_audio_transcription"] = {"model": os.environ.get("AIW_OMNI_ASR_MODEL", "qwen3-asr-flash-realtime")}
        if tools and self.bridge is not None:
            s["tools"] = self.bridge.specs()
        return s

    async def _send(self, ev: dict):
        if self.ws is not None and not self.closed:
            await self.ws.send(json.dumps(ev, ensure_ascii=False))

    async def send_notice(self, text: str) -> bool:
        if self.ws is None or self.closed or not text:
            return False
        await self._send({"type": "conversation.item.create",
                          "item": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": notice_prefix(text) + text}]}})
        await self._send({"type": "response.create"})
        return True

    async def send_context(self, text: str) -> bool:
        """v4.0.48: background context (the screen's element tree) without asking for an answer."""
        if self.ws is None or self.closed or not text:
            return False
        await self._send({"type": "conversation.item.create",
                          "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})
        return True

    async def _recv(self, timeout: float) -> dict:
        raw = await asyncio.wait_for(self.ws.recv(), timeout)
        return json.loads(raw)

    async def _wait(self, want: str, timeout: float) -> dict:
        end = time.time() + timeout
        while True:
            ev = await self._recv(max(0.1, end - time.time()))
            if ev.get("type") == "error":
                raise RuntimeError(str((ev.get("error") or {}).get("message") or ev.get("error") or "error")[:200])
            if ev.get("type") == want:
                return ev

    async def start(self):
        url = with_model(self.cfg["rt_url"], self.cfg["rt_model"])
        t = self.cfg["rt_timeout"]
        self.ws = await ws_connect(url, self.cfg["rt_key"], t)
        try:
            await self._wait("session.created", t)
            # a model without function calling, then an endpoint without that ASR model: retry with less
            for i, (tools, asr) in enumerate(((True, True), (False, True), (False, False))):
                await self._send({"type": "session.update", "session": self.session(tools=tools, asr=asr)})
                try:
                    await self._wait("session.updated", t)
                    break
                except RuntimeError:
                    if i == 2:
                        raise
        except BaseException:
            await self.close()
            raise
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for raw in self.ws:
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                await self._on(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("omni realtime read: %s", e)
        if not self.closed:
            self.closed = True
            await self.emit({"type": "_closed"})

    async def _on(self, ev: dict):
        t = ev.get("type") or ""
        if t == "response.created":
            self.responding, self.said = True, ""
        elif t == "response.audio.delta" and ev.get("delta"):
            await self.emit({"type": "audio", "data": ev["delta"]})
        elif t in ("response.audio_transcript.delta", "response.text.delta"):
            self.said += str(ev.get("delta") or "")
            await self.emit({"type": "transcript", "role": "assistant", "text": self.said, "final": False})
        elif t in ("response.audio_transcript.done", "response.text.done"):
            txt = str(ev.get("transcript") or ev.get("text") or self.said)
            if txt.strip():
                await self.emit({"type": "transcript", "role": "assistant", "text": txt, "final": True})
            self.said = ""
        elif t == "response.done":
            self.responding = False
            u = openai_usage((ev.get("response") or {}).get("usage") if isinstance(ev.get("response"), dict) else None)
            if u:   # v3.9.38: per response
                await self.emit({"type": "_usage", "model": self.cfg["rt_model"], **u})
            if self.said.strip():   # cancelled before its transcript was done
                await self.emit({"type": "transcript", "role": "assistant", "text": self.said + "…", "final": True})
                self.said = ""
        elif t == "input_audio_buffer.speech_started":
            await self.emit({"type": "speech_started"})
            if self.responding:
                await self.interrupt()
        elif t == "conversation.item.input_audio_transcription.delta":
            self.heard = str(ev.get("text") or "") + str(ev.get("stash") or "") or (self.heard + str(ev.get("delta") or ""))
            await self.emit({"type": "transcript", "role": "user", "text": self.heard, "final": False})
        elif t == "conversation.item.input_audio_transcription.completed":
            txt = str(ev.get("transcript") or self.heard)
            self.heard = ""
            if txt.strip():
                await self.emit({"type": "transcript", "role": "user", "text": txt, "final": True})
        elif t == "response.function_call_arguments.done":
            j = asyncio.create_task(self._tool(str(ev.get("name") or ""), ev.get("arguments") or "{}", str(ev.get("call_id") or "")))
            self.jobs.add(j)
            j.add_done_callback(self.jobs.discard)
        elif t == "error":
            err = ev.get("error") or {}
            msg = str(err.get("message") if isinstance(err, dict) else err)[:200]
            if self.images_sent and re.search(r"image|video|vision|modalit", msg, re.I):   # v4.0.48
                self.video_rejected = True
            if "no active response" not in msg.lower() and "cancel" not in msg.lower():
                await self.emit({"type": "error", "message": "模型报错：" + msg})

    async def _tool(self, name: str, args: Any, call_id: str):
        await self.emit({"type": "tool", "name": name, "status": "running"})
        out = await self.bridge.run(name, args) if self.bridge else "工具不可用"
        await self.emit({"type": "tool", "name": name, "status": "done", "text": out[:200]})
        await self._send({"type": "conversation.item.create",
                          "item": {"type": "function_call_output", "call_id": call_id, "output": out}})
        await self._send({"type": "response.create"})

    async def audio(self, pcm_b64: str, pcm: bytes):
        await self._send({"type": "input_audio_buffer.append", "audio": pcm_b64})
        if not self.audio_sent:
            self.audio_sent = True
            if self.pending_frame:   # DashScope wants some audio before the first image
                f, self.pending_frame = self.pending_frame, None
                await self.frame(f)

    async def frame(self, jpeg_b64: str):
        if not self.audio_sent:
            self.pending_frame = jpeg_b64
            return
        if self.video_rejected:
            return
        self.images_sent += 1
        await self._send({"type": "input_image_buffer.append", "image": jpeg_b64})

    async def interrupt(self):
        if self.responding:
            self.responding = False
            await self._send({"type": "response.cancel"})

    async def close(self):
        self.closed = True
        for j in list(self.jobs):
            j.cancel()
        if self.reader and self.reader is not asyncio.current_task():
            self.reader.cancel()
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.close(), 2)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------------------------------------- gemini
def _connect_params() -> set:
    try:
        import inspect
        from websockets.asyncio.client import connect
        return set(inspect.signature(connect.__init__).parameters)
    except Exception:  # noqa: BLE001  pragma: no cover
        return set()


WS_PROXY_ARG = "proxy" in _connect_params()   # websockets >= 15: proxy= (http, https, socks via python-socks)


def env_proxy(url: str) -> str:
    """HTTPS_PROXY / ALL_PROXY (or their lowercase forms) for a wss:// URL, honouring NO_PROXY; '' when none."""
    import urllib.request
    p = urlsplit(url)
    host = p.hostname or ""
    if urllib.request.proxy_bypass(f"{host}:{p.port or (443 if p.scheme == 'wss' else 80)}"):
        return ""
    px = urllib.request.getproxies()
    for k in (("wss", "https", "socks", "all") if p.scheme == "wss" else ("ws", "http", "https", "socks", "all")):
        if px.get(k):
            return px[k]
    return ""


async def _http_tunnel(proxy: str, host: str, port: int, timeout: float):
    """websockets < 15 has no proxy support: open a CONNECT tunnel through an http:// proxy ourselves and hand the
    socket to connect(sock=...). https:// and socks proxies need websockets >= 15."""
    import socket
    p = urlsplit(proxy)
    if p.scheme != "http":
        raise RuntimeError(f"{p.scheme}:// 代理需要 websockets>=15（pip install -U 'websockets>=15'），或改用 http:// 代理")
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        await asyncio.wait_for(loop.sock_connect(sock, (p.hostname, p.port or 80)), timeout)
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        if p.username:
            from urllib.parse import unquote
            cred = b64e(f"{unquote(p.username)}:{unquote(p.password or '')}".encode())
            req += f"Proxy-Authorization: Basic {cred}\r\n"
        await loop.sock_sendall(sock, (req + "\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout)
            if not chunk:
                raise RuntimeError("代理断开了连接")
            buf += chunk
            if len(buf) > 16384:
                raise RuntimeError("代理响应过长")
        status = buf.split(b"\r\n", 1)[0].decode("latin-1", "ignore")
        if " 200" not in status:
            raise RuntimeError(f"代理拒绝 CONNECT：{status[:80]}")
        return sock
    except BaseException:
        sock.close()
        raise


async def ws_open(url: str, headers: dict, timeout: float, proxy: str = ""):
    """A WebSocket for the Gemini connection, through omni_proxy (or the environment's proxy) when there is one."""
    from websockets.asyncio.client import connect
    kw: dict = {"additional_headers": headers, "open_timeout": timeout, "max_size": 16 * 1024 * 1024, "ping_interval": 20}
    if WS_PROXY_ARG:
        kw["proxy"] = proxy or True   # True: websockets reads HTTPS_PROXY / ALL_PROXY / NO_PROXY itself
        try:
            return await asyncio.wait_for(connect(url, **kw), timeout + 2)
        except ImportError as e:   # socks:// without python-socks
            raise RuntimeError("SOCKS 代理需要安装 python-socks：pip install 'python-socks[asyncio]'；或改用 http:// 代理") from e
    px = proxy or env_proxy(url)
    if px:
        u = urlsplit(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        sock = await _http_tunnel(px, u.hostname or "", port, timeout)
        kw["sock"] = sock
        if u.scheme == "wss":
            kw["server_hostname"] = u.hostname
    return await asyncio.wait_for(connect(url, **kw), timeout + 2)


def gemini_tools(specs: Optional[list] = None) -> list:
    """TOOL_SPECS (or the call's own list) as Gemini functionDeclarations (OpenAPI schema with upper-case types)."""
    def conv(sch):
        if not isinstance(sch, dict):
            return sch
        out = {}
        for k, v in sch.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.upper()
            elif k == "properties" and isinstance(v, dict):
                out[k] = {n: conv(x) for n, x in v.items()}
            elif k == "required" and not v:
                continue
            else:
                out[k] = conv(v) if isinstance(v, dict) else v
        return out
    return [{"functionDeclarations": [{"name": t["function"]["name"], "description": t["function"]["description"],
                                       "parameters": conv(t["function"]["parameters"])} for t in (specs or TOOL_SPECS)]}]


def _close_reason(e: BaseException) -> str:
    """The reason Gemini gives in its close frame (a bad model, key or setup field), else the exception text."""
    for attr in ("rcvd", "sent"):
        fr = getattr(e, attr, None)
        if fr is not None and getattr(fr, "reason", ""):
            return f"{getattr(fr, 'code', '')} {fr.reason}".strip()
    return f"{type(e).__name__}: {str(e)[:160]}"


# v3.9.35: a close whose code or reason says retrying cannot help (bad argument, policy / quota / key / model) ends the
# call with that reason instead of resuming in a loop; anything else (1000 after goAway, 1001, 1006, a bare 1011) resumes
FATAL_CODES = (1002, 1003, 1007, 1008, 1009, 1010)
FATAL_RE = re.compile(r"quota|exceed|resource[_ ]?exhausted|billing|api[ _]?key|permission|denied|unauthori[sz]|"
                      r"not found|not_found|not supported|not implemented|unsupported|invalid|limit", re.I)


def _close_info(ws=None, e: Optional[BaseException] = None) -> tuple:
    """(code, reason) of a closed upstream connection: the close frame Gemini sent, else the one we sent, else the
    connection's own close_code (1006 = dropped without a close frame)."""
    for attr in ("rcvd", "sent"):
        fr = getattr(e, attr, None) if e is not None else None
        if fr is not None:
            return getattr(fr, "code", None), str(getattr(fr, "reason", "") or "")
    code = getattr(ws, "close_code", None) if ws is not None else None
    reason = getattr(ws, "close_reason", "") if ws is not None else ""
    if code is None and e is not None:
        return None, f"{type(e).__name__}: {str(e)[:160]}"
    return code, str(reason or "")


def fatal_close(code, reason: str) -> bool:
    return code in FATAL_CODES or bool(reason and FATAL_RE.search(reason))


def vad_config(cfg: dict) -> dict:
    """v3.9.35 realtimeInputConfig.automaticActivityDetection from omni_gemini_vad_start / _end / _silence_ms.
    start: "" = low (aiw default: a phone on speaker hears its own echo and room noise, and START_SENSITIVITY_HIGH, the
    API default, takes that for speech), "api" = leave it to the API; end: "" = API default (END_SENSITIVITY_HIGH);
    silence: "" = API default (~800 ms) unless AIW_OMNI_GEMINI_SILENCE_MS is set."""
    aad: dict = {"disabled": False}
    st = str(cfg.get("gemini_vad_start") or "low").strip().lower()
    if st in ("low", "high"):
        aad["startOfSpeechSensitivity"] = f"START_SENSITIVITY_{st.upper()}"
    en = str(cfg.get("gemini_vad_end") or "").strip().lower()
    if en in ("low", "high"):
        aad["endOfSpeechSensitivity"] = f"END_SENSITIVITY_{en.upper()}"
    ms = str(cfg.get("gemini_silence_ms") or "").strip() or os.environ.get("AIW_OMNI_GEMINI_SILENCE_MS", "")
    try:
        if ms and 0 < int(float(ms)) <= 10000:
            aad["silenceDurationMs"] = int(float(ms))
    except ValueError:
        pass
    return aad


def barge_in_on(cfg: dict) -> bool:
    """v3.9.37 omni_gemini_barge_in: "" / auto / on = the user's speech interrupts the answer (API default), off = not."""
    return str(cfg.get("gemini_barge_in") or "auto").strip().lower() not in ("off", "no", "false", "0")


def echo_gate_on(cfg: dict) -> bool:
    """v3.9.37 omni_echo_gate: "" / on = the clients mute their mic while the answer plays (unless clearly louder)."""
    return str(cfg.get("echo_gate") or "on").strip().lower() not in ("off", "no", "false", "0")


def realtime_input_config(cfg: dict) -> dict:
    """BidiGenerateContentSetup.realtimeInputConfig: automaticActivityDetection (v3.9.35) + activityHandling (v3.9.37:
    NO_INTERRUPTION when barge-in is off; otherwise left out = START_OF_ACTIVITY_INTERRUPTS, the API default)."""
    out: dict = {"automaticActivityDetection": vad_config(cfg)}
    if not barge_in_on(cfg):
        out["activityHandling"] = "NO_INTERRUPTION"
    return out


class _NoDiag:
    """Stand-in when a backend runs outside a call (the probe, unit tests)."""
    def __init__(self):
        self.n: dict = {}
        self.events: list = []

    def ev(self, text: str, warn: bool = False):
        self.events.append(text)
        (log.warning if warn else log.debug)("omni %s", text)

    def bump(self, k: str, by: int = 1):
        self.n[k] = self.n.get(k, 0) + by


class GeminiBackend:
    """Gemini Live API (BidiGenerateContent) behind the same client protocol. One logical session may span several
    WebSocket connections: a goAway or a dropped connection reconnects with the latest resumption handle.
    v3.9.35: every close is logged with its code and reason; a fatal one (quota, bad key / model / argument) ends the
    call with that reason; at most one upstream connection is open at a time (the old one is closed before the next is
    opened); a connection that dies while the reconnect is still flushing audio is reconnected again (it used to leave
    the call 'connected' to a closed socket); connections that keep dying at once end the call instead of a resume
    storm; a send that stalls aborts the connection; a watchdog reconnects when the user talks and nothing comes back."""
    mode = "gemini"
    MAX_RECONNECTS = 30
    PENDING_MAX = 100          # audio chunks kept while reconnecting (~2-4 s), oldest dropped first
    QUICK_S = 20.0             # a connection that ends this soon without any serverContent is a "quick drop"
    MAX_QUICK_DROPS = 3        # this many in a row: the call ends with the last close reason

    def __init__(self, cfg: dict, emit: Emit, bridge: Optional[ToolBridge], instructions: str, video: bool,
                 diag=None, greet_note: str = ""):
        self.cfg, self.emit, self.bridge = with_defaults(cfg), emit, bridge
        self.instructions, self.video = instructions, video
        self.greet_note = greet_note
        self.proactive = proactive_video_on(self.cfg, video)   # v4.0.4 setup.proactivity (gemini-4* video calls)
        self.diag = diag if diag is not None else _NoDiag()
        self.ws = None
        self.reader: Optional[asyncio.Task] = None
        self.handle = ""           # latest resumable sessionResumptionUpdate.newHandle
        self.closed = False
        self.audio_out = True
        self.said = ""
        self.heard = ""
        self.responding = False
        self.jobs: dict = {}       # function call id -> task
        self._active_tools: set = set()   # tasks whose toolResponse has not yet chosen scheduling
        self.side: set = set()
        self.reconnecting: Optional[asyncio.Task] = None
        self.again = False         # the new connection died while a reconnect was still running: go round again
        self.reconnects = 0
        self.quick_drops = 0
        self.pending: list[str] = []
        self.flushing = False
        self.ctx_pending = ""      # v4.0.48: screen-control context held while the model speaks
        self.opened: set = set()   # every upstream connection not yet closed by us (closed at hang-up)
        self.log: list[str] = []   # what happened to the connection (tests / debugging)
        self.last_close = ""
        self.conn_t0 = 0.0
        self.conn_content = False  # this connection has sent serverContent / toolCall
        self.meter = LiveUsageMeter()   # v3.9.38 usageMetadata -> token deltas (one baseline per connection)
        self.open_resumed = False       # the last _open() resumed a session (its counters may continue)
        now = time.time()
        self.last_up = now         # last serverContent / toolCall from upstream (the watchdog's clock)
        self.voiced_s = 0.0        # seconds of loud client audio since then
        self.wd_fires = 0
        self.last_audio_in = 0.0
        self.stream_open = False   # audio sent since the last audioStreamEnd
        self.drop_audio_until = 0.0
        self.send_timeout = _env_f("AIW_OMNI_SEND_TIMEOUT", 5.0)
        self.wd_s = _env_f("AIW_OMNI_WATCHDOG_S", 20.0)
        self.wd_voiced = _env_f("AIW_OMNI_WATCHDOG_VOICED_S", 3.0)
        self.wd_rms = _env_f("AIW_OMNI_WATCHDOG_RMS", 800.0)
        self.wd_max = int(_env_f("AIW_OMNI_WATCHDOG_MAX", 2))
        self.tool_timeout = _env_f("AIW_OMNI_TOOL_TIMEOUT", 30.0)

    # -- connection
    def url(self) -> str:
        return with_key(gemini_url_for(self.cfg["gemini_url"]), self.cfg["gemini_key"])

    def setup(self, handle: str = "") -> dict:
        model = self.cfg["gemini_model"]
        s: dict = {
            "model": model if model.startswith("models/") else "models/" + model,
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.cfg["gemini_voice"]}}}},
            "systemInstruction": {"parts": [{"text": self.instructions}]},
            "inputAudioTranscription": {}, "outputAudioTranscription": {},
            "realtimeInputConfig": realtime_input_config(self.cfg),
            # without compression an audio+video session ends after ~2 minutes (audio only ~15)
            "contextWindowCompression": {"slidingWindow": {}},
            "sessionResumption": {"handle": handle} if handle else {},
        }
        if self.proactive:
            # v4.0.4 Gemini 4 Live Proactive Video (api-reference/live#ProactivityConfig); proactiveVideo requires
            # proactiveAudio, which is always on for gemini-4-live (sent anyway, as in the docs' example)
            s["proactivity"] = {"proactiveAudio": True, "proactiveVideo": True}
        if self.bridge is not None:
            s["tools"] = gemini_tools(self.bridge.specs())
        return {"setup": s}

    async def _open(self, handle: str = ""):
        t = self.cfg["gemini_timeout"]
        hdr = {"x-goog-api-key": self.cfg["gemini_key"]} if self.cfg["gemini_key"] else {}
        ws = await ws_open(self.url(), hdr, t, self.cfg.get("proxy") or "")
        self.opened.add(ws)
        try:
            await ws.send(json.dumps(self.setup(handle), ensure_ascii=False))
            self.diag.ev(f"setup sent (model {self.cfg['gemini_model']}, {'resume' if handle else 'new session'})")
            end = time.time() + t
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(0.1, end - time.time()))
                except asyncio.TimeoutError:
                    raise RuntimeError("等 setupComplete 超时")
                except Exception as e:  # noqa: BLE001  closed during setup: Gemini says why in the close frame
                    raise RuntimeError("Gemini 拒绝了连接：" + _close_reason(e)) from e
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                if "setupComplete" in ev:
                    self.diag.ev("setupComplete")
                    self.open_resumed = bool(handle)
                    return ws
                if "error" in ev:
                    raise RuntimeError(str(ev["error"])[:200])
                await self._on(ev)   # e.g. a sessionResumptionUpdate before setupComplete
        except BaseException:
            await self._close_ws(ws)
            raise

    def _installed(self, ws):
        self.meter.open(id(ws), self.open_resumed)
        self.ws = ws
        self.conn_t0 = time.time()
        self.conn_content = False
        self.last_up = time.time()
        self.voiced_s = 0.0
        self.reader = asyncio.create_task(self._read(ws))

    async def start(self):
        try:
            ws = await self._open()
        except RuntimeError as e:
            # v4.0.4: a relay / model that refuses the proactivity field gets one more try without it
            if not (self.proactive and re.search(r"proactiv", str(e), re.I)):
                raise
            self.proactive = False
            self.diag.ev(f"proactivity refused, retrying without it: {str(e)[:120]}", warn=True)
            ws = await self._open()
        self._installed(ws)
        self.log.append("open")
        # v4.0.5 / v4.0.16: proactive opening greeting for BOTH voice calls and video calls on gemini-4* (or when proactive video is on)
        if (self.proactive or gemini4_name(str(self.cfg.get("gemini_model") or ""))) and str(self.cfg.get("gemini_proactive_greet") or "on").lower() not in ("off", "0", "false"):
            self.greet_task = asyncio.create_task(self._greet())

    GREET_TEXT = ("（通话刚接通，摄像头已打开。先看一眼画面，用一句简短自然的话主动打招呼，可以顺带说说看到了什么；"
                  "之后画面里出现值得说的变化时也主动开口。）")
    GREET_VOICE_TEXT = ("（语音通话刚接通。请用一句简短亲切自然的话主动跟用户打招呼，比如问候并问有什么需要帮忙的。）")

    async def _greet(self):
        """v4.0.5 / v4.0.16: greet proactively right after connecting (video waits briefly for first camera frame;
        voice-only greets immediately after 0.4s)."""
        try:
            if self.video:
                end = time.time() + 3.0
                while time.time() < end and not getattr(self, "frames_sent", 0) and not self.closed:
                    await asyncio.sleep(0.1)
            await asyncio.sleep(0.4)   # let the audio/frame pipeline settle before the opening turn
            if self.closed or self.heard or self.responding:
                return
            greet = (self.GREET_TEXT if self.video else self.GREET_VOICE_TEXT) + self.greet_note
            await self._send({"clientContent": {"turns": [{"role": "user", "parts": [{"text": greet}]}],
                                                "turnComplete": True}})
            self.diag.ev("proactive greeting sent" + (" (voice)" if not self.video else " (video)"))
        except Exception as e:  # noqa: BLE001  a greeting never breaks the call
            self.diag.ev(f"greeting failed: {str(e)[:120]}", warn=True)

    async def _read(self, ws):
        err: Optional[BaseException] = None
        try:
            async for raw in ws:
                self.diag.bump("up_msgs")
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    await self._on(ev)
                    await self._usage(ws, ev)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001  one bad message never takes the connection down
                    self.diag.ev(f"handler error {type(e).__name__}: {str(e)[:160]}", warn=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            err = e
        await self._usage_emit(self.meter.close(id(ws)))   # v3.9.38: this connection's last turn
        code, reason = _close_info(ws, err)
        self.opened.discard(ws)
        if ws is not self.ws or self.closed:   # a connection we replaced or closed ourselves
            self.diag.ev(f"upstream closed {code} {reason[:120]} (replaced connection)".rstrip())
            return
        age = time.time() - self.conn_t0
        self.diag.bump("upstream_closes")
        self.last_close = f"{code} {reason}".strip()
        self.diag.ev(f"upstream closed code={code} reason={reason[:200]!r} after {age:.1f}s"
                     f"{'' if self.conn_content else ' (nothing received on it)'}", warn=True)
        if fatal_close(code, reason):
            await self._fail(f"Gemini 断开了连接：{self.last_close[:200]}")
            return
        self.quick_drops = self.quick_drops + 1 if (age < self.QUICK_S and not self.conn_content) else 0
        self._reconnect("closed")

    def _reconnect(self, why: str, fresh: bool = False):
        if self.closed:
            return
        if self.reconnecting is not None and not self.reconnecting.done():
            self.again = True   # the reconnect in flight checks this before it returns
            return
        self.again = False
        self.reconnecting = asyncio.create_task(self._do_reconnect(why, fresh))
        self.reconnecting.add_done_callback(self._reconnect_done)

    async def send_notice(self, text: str) -> bool:
        if self.ws is None or self.closed or not text:
            return False
        await self._send({"clientContent": {"turns": [{"role": "user",
                                                       "parts": [{"text": notice_prefix(text, gemini=True) + text}]}],
                                            "turnComplete": True}})
        return True

    async def send_context(self, text: str) -> bool:
        """v4.0.48: background context (the screen's element tree), never a turn of its own: clientContent with
        turnComplete false, held while the model is speaking (a clientContent then would cut its answer)."""
        if self.ws is None or self.closed or not text:
            return False
        if self.responding or self.flushing:
            self.ctx_pending = text
            return True
        self.ctx_pending = ""
        return await self._send({"clientContent": {"turns": [{"role": "user", "parts": [{"text": text}]}],
                                                   "turnComplete": False}})

    def _reconnect_done(self, t: asyncio.Task):
        if t.cancelled():
            return
        e = t.exception()
        if e is not None:   # never a call with ws None forever: _do_reconnect fails the call itself; this is the net
            self.diag.ev(f"reconnect task crashed: {type(e).__name__}: {e}", warn=True)

    async def _do_reconnect(self, why: str, fresh: bool = False):
        try:
            await self._reconnect_loop(why, fresh)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.diag.ev(f"reconnect error {type(e).__name__}: {e}", warn=True)
            await self._fail(f"Gemini 重连出错：{type(e).__name__}: {str(e)[:120]}")

    async def _reconnect_loop(self, why: str, fresh: bool):
        self.log.append("reconnect:" + why)
        while not self.closed:
            old, self.ws = self.ws, None   # audio queues in self.pending meanwhile
            if old is not None:
                await self._close_ws(old)   # one live upstream session per call, never two
            if fresh:
                self.handle = ""
            if self.quick_drops >= self.MAX_QUICK_DROPS:
                await self._fail(f"Gemini 连接一接通就断（连续 {self.quick_drops} 次，最后一次：{self.last_close[:160] or '无原因'}）")
                return
            if self.reconnects >= self.MAX_RECONNECTS:
                await self._fail(f"Gemini 重连次数过多（{self.reconnects} 次），最后一次断开：{self.last_close[:160]}")
                return
            self.reconnects += 1
            self.diag.bump("reconnects")
            self.diag.ev(f"reconnect #{self.reconnects} ({why}) {'resume with handle' if self.handle else 'fresh session'}")
            ws = None
            if self.handle:
                try:
                    ws = await self._open(self.handle)
                    self.diag.ev("resumed")
                except Exception as e:  # noqa: BLE001
                    self.diag.ev(f"resume failed: {str(e)[:200]}", warn=True)
                    self.handle = ""     # a stale handle will not work a second time; a fresh session may
            if ws is None:
                try:
                    ws = await self._open()   # a fresh session (the context restarts) beats a dead call
                    self.diag.ev("fresh session opened (context restarted)", warn=True)
                    await self.emit({"type": "error", "message": "Gemini 会话已重新开始（上下文未能接续）", "code": "resumed_fresh"})
                except Exception as e2:  # noqa: BLE001
                    self.diag.ev(f"reopen failed: {str(e2)[:200]}", warn=True)
                    await self._fail(f"Gemini 连不上了：{str(e2)[:200]}")
                    return
            if self.closed:
                await self._close_ws(ws)
                return
            self._installed(ws)
            self.log.append("resumed")
            await self._flush()
            if self.again or (self.reader is not None and self.reader.done()) or self.ws is not ws:
                # the new connection died while we were flushing; its reader's reconnect request landed here
                self.again = False
                self.diag.ev("new connection died during the switch; reconnecting again", warn=True)
                why = "closed"
                fresh = False
                continue
            return

    async def _usage(self, ws, ev: dict):
        """v3.9.38: usageMetadata (top level of any server message) into the meter; committed at turnComplete."""
        u = gemini_usage(ev.get("usageMetadata"))
        if u is not None:
            for d in self.meter.observe(id(ws), u):
                await self._usage_emit(d)
        sc = ev.get("serverContent")
        if isinstance(sc, dict) and sc.get("turnComplete"):
            await self._usage_emit(self.meter.commit(id(ws)))

    async def _usage_emit(self, d: Optional[dict]):
        if self.meter.mode != getattr(self.diag, "usage_mode", None) and hasattr(self.diag, "usage_mode"):
            if self.meter.mode == "turn":
                self.diag.ev("usageMetadata is per turn (a count went down); recorded per turn from now on")
            self.diag.usage_mode = self.meter.mode
        if d:
            await self.emit({"type": "_usage", "model": self.cfg["gemini_model"], **d})

    async def _flush(self):
        """Send the audio queued while there was no connection, in order (new chunks queue behind it meanwhile)."""
        self.flushing = True
        try:
            while self.pending and self.ws is not None and not self.closed:
                a = self.pending.pop(0)
                if await self._send({"realtimeInput": {"audio": {"data": a, "mimeType": f"audio/pcm;rate={IN_RATE}"}}}):
                    self.diag.bump("audio_up")
                    self.stream_open = True
        finally:
            self.flushing = False

    async def _fail(self, message: str, code: str = "upstream_closed"):
        """The upstream is gone for good: say why (client + log) and let the call end."""
        if self.closed:
            return
        self.closed = True
        self.diag.ev("call failed: " + message, warn=True)
        for ws in list(self.opened):
            await self._close_ws(ws)
        await self.emit({"type": "_closed", "message": message, "code": code})

    async def _close_ws(self, ws):
        self.opened.discard(ws)
        try:
            await asyncio.wait_for(ws.close(), 2)
        except asyncio.CancelledError:   # the call's task is being cancelled: still never leave the session open
            self._abort(ws)
            raise
        except Exception:  # noqa: BLE001  a slow proxy: drop the TCP connection so the session cannot linger
            self._abort(ws)

    def _abort(self, ws):
        tr = getattr(ws, "transport", None)
        try:
            if tr is not None:
                tr.abort()   # the reader sees 1006 and reconnects
        except Exception:  # noqa: BLE001
            pass

    async def _send(self, msg: dict) -> bool:
        ws = self.ws
        if ws is None or self.closed:
            return False
        try:
            await asyncio.wait_for(ws.send(json.dumps(msg, ensure_ascii=False)), self.send_timeout)
            return True
        except asyncio.TimeoutError:
            self.diag.ev(f"send stalled > {self.send_timeout:.0f}s: dropping the upstream connection", warn=True)
            self._abort(ws)
            return False
        except Exception as e:  # noqa: BLE001  the reader notices the close and reconnects
            self.diag.bump("send_errors")
            if self.diag.n.get("send_errors", 0) in (1, 10, 100, 1000):
                self.diag.ev(f"send failed ({self.diag.n.get('send_errors')}x): {type(e).__name__}: {str(e)[:120]}", warn=True)
            return False

    # -- server messages
    def _content(self):
        self.last_up = time.time()
        self.voiced_s = 0.0
        self.wd_fires = 0
        self.quick_drops = 0
        self.conn_content = True

    async def _on(self, ev: dict):
        if "sessionResumptionUpdate" in ev:
            u = ev["sessionResumptionUpdate"] or {}
            if u.get("resumable") and u.get("newHandle"):
                self.handle = str(u["newHandle"])
                self.diag.bump("resumption_updates")
        if "goAway" in ev:   # the server ends this connection soon: switch now, while the handle is fresh
            self.log.append("goAway")
            self.diag.ev(f"goAway (timeLeft {(ev.get('goAway') or {}).get('timeLeft')})")
            if self.ws is not None:
                self._reconnect("goAway")
        if "toolCall" in ev:
            self._content()
            for fc in (ev["toolCall"] or {}).get("functionCalls") or []:
                fid = str(fc.get("id") or "")
                name = str(fc.get("name") or "")
                self.diag.bump("tool_calls")
                self.diag.ev(f"tool call {name} id={fid or '-'}")
                j = asyncio.create_task(self._tool(name, fc.get("args") or {}, fid))
                self.jobs[fid or id(j)] = j
                self._active_tools.add(j)
                j.add_done_callback(self._active_tools.discard)
                j.add_done_callback(lambda _j, k=fid or id(j): self.jobs.pop(k, None))
        if "toolCallCancellation" in ev:
            self._content()
            for fid in (ev["toolCallCancellation"] or {}).get("ids") or []:
                self.diag.ev(f"tool call cancelled id={fid}")
                j = self.jobs.pop(str(fid), None)
                if j is not None and not j.done():
                    j.cancel()
        sc = ev.get("serverContent")
        if not isinstance(sc, dict):
            return
        self._content()
        it = sc.get("inputTranscription") or sc.get("interimInputTranscription")
        if isinstance(it, dict) and it.get("text"):
            self.heard += str(it["text"])
            await self.emit({"type": "transcript", "role": "user", "text": self.heard.strip(), "final": False})
        if isinstance(it, dict) and it.get("finished") is True and "inputTranscription" in sc:
            await self._end_heard()
        if sc.get("interrupted"):
            # v3.9.37: count and log every barge-in, so a call that keeps cutting itself off (the phone's own playback
            # echoed into the mic) shows it in the timeline / stats
            self.diag.bump("interrupts")
            self.diag.ev(f"model interrupted by user speech (#{self.diag.n.get('interrupts', 0)};"
                         f" said so far: {self.said.strip()[-40:] or '-'}; heard: {self.heard.strip()[-40:] or '-'})")
            self.responding = False
            self.drop_audio_until = 0.0
            await self.emit({"type": "speech_started"})   # the user talks over the answer: stop playback now
            await self._end_said(cut=True)
        mt = sc.get("modelTurn")
        if isinstance(mt, dict):
            for part in mt.get("parts") or []:
                d = part.get("inlineData") if isinstance(part, dict) else None
                if isinstance(d, dict) and d.get("data") and str(d.get("mimeType") or "audio/pcm").startswith("audio"):
                    if not self.responding:
                        self.responding = True
                        await self._end_heard()
                    if time.time() < self.drop_audio_until:
                        continue   # the user tapped 打断: the rest of this answer is not played
                    await self.emit({"type": "audio", "data": d["data"]})
        ot = sc.get("outputTranscription")
        if isinstance(ot, dict) and ot.get("text"):
            await self._end_heard()
            self.said += str(ot["text"])
            await self.emit({"type": "transcript", "role": "assistant", "text": self.said.strip(), "final": False})
        if sc.get("turnComplete"):
            self.responding = False
            self.drop_audio_until = 0.0
            await self._end_heard()
            await self._end_said()
            if getattr(self, "ctx_pending", ""):   # v4.0.48: the screen tree that waited for the answer to end
                await self.send_context(self.ctx_pending)

    async def _end_heard(self):
        txt, self.heard = self.heard.strip(), ""
        if txt:
            await self.emit({"type": "transcript", "role": "user", "text": txt, "final": True})

    async def _end_said(self, cut: bool = False):
        txt, self.said = self.said.strip(), ""
        if txt:
            await self.emit({"type": "transcript", "role": "assistant", "text": txt + ("…" if cut else ""), "final": True})

    def _tool_timeout_for(self, name: str) -> float:
        """v4.0.78 / v4.0.81: screen_do (WALL_BUDGET_MAX_S=130s with mid-flight goal extension) and screen_plan need longer than 30s."""
        if name == "screen_do":
            return max(self.tool_timeout, 138.0)
        if name == "screen_plan":
            return max(self.tool_timeout, 65.0)
        return self.tool_timeout

    async def _tool(self, name: str, args: Any, fid: str):
        cur = asyncio.current_task()
        if cur is not None:
            self._active_tools.add(cur)
        try:
            await self.emit({"type": "tool", "name": name, "status": "running"})
            limit = self._tool_timeout_for(name)
            try:
                out = await asyncio.wait_for(self.bridge.run(name, args), limit) if self.bridge else "工具不可用"
            except asyncio.TimeoutError:   # a blocking call must always get an answer, or the model waits forever
                if name in ("screen_do", "screen_plan") and self.bridge and getattr(self.bridge, "screen", None):
                    with contextlib.suppress(Exception):
                        await self.bridge.screen.cancel("timeout", quiet=True, pause=False)
                out = "超时了，没办成"
                self.diag.ev(f"tool {name} timed out after {limit:.0f}s", warn=True)
            except asyncio.CancelledError:
                await self.emit({"type": "tool", "name": name, "status": "error", "text": "已取消"})
                raise
            await self.emit({"type": "tool", "name": name, "status": "done", "text": out[:200]})
            resp: dict = {"result": out}
            if cur is not None:
                self._active_tools.discard(cur)
            other_running = any(not t.done() for t in self._active_tools)
            silent_out = str(out or "").lstrip().startswith(("［静默忽略］", "［静默合并］"))
            sc_obj = getattr(self.bridge, "screen", None) if self.bridge is not None else None
            sc_busy = bool(name != "screen_do" and sc_obj is not None and getattr(sc_obj, "_active_exec", None) is not None)
            if "3.1-flash-live" not in self.cfg["gemini_model"]:
                # v4.0.81: silenced concurrent/merged tool replies and intermediate siblings of multi-tool bursts use
                # SILENT so only the final authoritative tool completion triggers a spoken model turn (no triple repeat).
                resp["scheduling"] = "SILENT" if (silent_out or other_running or sc_busy) else "WHEN_IDLE"
            fr = {"name": name, "response": resp}
            if fid:
                fr["id"] = fid
            ok = await self._send({"toolResponse": {"functionResponses": [fr]}})
            if ok:
                self._content()   # reset watchdog clock so a 35s screen_do never fires a false no_response 0.8s after toolResponse
            sched_note = " (SILENT)" if resp.get("scheduling") == "SILENT" else ""
            self.diag.ev(f"tool {name} done, response {'sent' + sched_note if ok else 'NOT sent (no connection)'}")
        finally:
            if cur is not None:
                self._active_tools.discard(cur)

    # -- client input
    async def audio(self, pcm_b64: str, pcm: bytes):
        now = time.time()
        self.last_audio_in = now
        if self.wd_s > 0 and rms(pcm) >= self.wd_rms:
            self.voiced_s += len(pcm) / (2.0 * IN_RATE)
        if self.closed:
            return
        if self.ws is None or self.flushing:
            self.pending.append(pcm_b64)
            self.diag.bump("audio_pending")
            if len(self.pending) > self.PENDING_MAX:
                del self.pending[0]
                self.diag.bump("pending_dropped")
            return
        if await self._send({"realtimeInput": {"audio": {"data": pcm_b64, "mimeType": f"audio/pcm;rate={IN_RATE}"}}}):
            self.diag.bump("audio_up")
            self.stream_open = True

    async def frame(self, jpeg_b64: str):
        if self.ws is not None and not self.flushing:   # frames during a reconnect are skipped (the next one comes in a second)
            self.frames_sent = getattr(self, "frames_sent", 0) + 1
            if await self._send({"realtimeInput": {"video": {"data": jpeg_b64, "mimeType": "image/jpeg"}}}):
                self.diag.bump("frames_up")

    async def interrupt(self):
        """The user tapped 打断 (the client already stopped its playback): Gemini has no cancel message for realtime
        input, so the rest of the answer in flight is not sent to the client (until turnComplete / interrupted)."""
        if self.responding:
            self.drop_audio_until = time.time() + 30
            self.diag.ev("client interrupt: dropping the rest of this answer's audio")

    def reconnect_running(self) -> bool:
        return self.reconnecting is not None and not self.reconnecting.done()

    async def tick(self):
        """Once a second from the call: audioStreamEnd after a pause in the microphone (mute), and the watchdog."""
        if self.closed or self.ws is None or self.reconnect_running():
            return
        now = time.time()
        if self.stream_open and self.last_audio_in and now - self.last_audio_in > 1.5 \
                and os.environ.get("AIW_OMNI_GEMINI_STREAM_END", "1") != "0":
            self.stream_open = False   # docs: a paused stream (mic off) sends audioStreamEnd so cached audio is flushed
            await self._send({"realtimeInput": {"audioStreamEnd": True}})
        if self.wd_s <= 0:
            return
        if self.jobs:
            # While a tool (e.g. multi-step screen_do) is running locally, keep resetting the upstream silence timer so
            # ambient speech during execution does not trip the watchdog the second the tool finishes.
            self.last_up, self.voiced_s = now, 0.0
            return
        quiet = now - self.last_up
        if quiet < self.wd_s or self.voiced_s < self.wd_voiced:
            return
        self.wd_fires += 1
        self.diag.bump("watchdog")
        if self.wd_fires > self.wd_max:
            await self._fail(f"模型一直没有响应（已重连 {self.wd_max} 次仍没有回应），通话结束", "no_response")
            return
        self.diag.ev(f"watchdog: {self.voiced_s:.1f}s of speech and nothing from Gemini for {quiet:.0f}s; "
                     f"reconnect #{self.wd_fires} ({'fresh session' if self.wd_fires >= 2 else 'resume'})", warn=True)
        await self.emit({"type": "error", "message": "模型没有响应，正在重连…", "code": "no_response"})
        self.last_up, self.voiced_s = now, 0.0
        self._reconnect("watchdog", fresh=self.wd_fires >= 2)

    async def close(self):
        self.closed = True
        for key in list(self.meter.conns):   # v3.9.38: the turns not committed yet (readers are cancelled below)
            try:
                await self._usage_emit(self.meter.close(key))
            except Exception:  # noqa: BLE001
                pass
        for j in list(self.jobs.values()) + list(self.side):
            j.cancel()
        if self.reconnecting is not None and self.reconnecting is not asyncio.current_task():
            self.reconnecting.cancel()
        if self.reader and self.reader is not asyncio.current_task():
            self.reader.cancel()
        conns = set(self.opened)
        if self.ws is not None:
            conns.add(self.ws)
        if conns:
            self.diag.ev(f"upstream closed by us ({len(conns)} connection{'s' if len(conns) > 1 else ''})")
        try:
            await asyncio.gather(*(self._close_ws(ws) for ws in conns))
        except asyncio.CancelledError:
            for ws in conns:
                self._abort(ws)
            raise


# ---------------------------------------------------------------------------------------------------------- turn
class HTTPFail(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"HTTP {status}: {text[:200]}")
        self.status, self.text = status, text


SENT_END = re.compile(r"[。！？!?；;\n]")


class TurnBackend:
    mode = "turn"
    TURNS = 6

    def __init__(self, cfg: dict, emit: Emit, bridge: Optional[ToolBridge], instructions: str, video: bool):
        self.cfg, self.emit, self.bridge = cfg, emit, bridge
        self.instructions, self.video = instructions, video
        self.vad = EnergyVAD()
        self.turns: list[dict] = []
        self.jpeg: Optional[str] = None   # the latest camera frame (base64), sent with the next utterance
        self.jpeg_at = 0.0
        self.job: Optional[asyncio.Task] = None
        self.side: set = set()
        self.speaking_until = 0.0
        self.carry = b""
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), transport=TRANSPORT)
        v = _TURN_VARIANT.get(cfg["model"], 0)
        self.audio_out = TURN_VARIANTS[v]["audio"] or bool(cfg["tts_model"])

    async def start(self):
        return None

    # -- input
    async def audio(self, pcm_b64: str, pcm: bytes):
        self.vad.boost = 2.0 if time.time() < self.speaking_until else 1.0
        for ev, seg in self.vad.feed(pcm):
            if ev == "start":
                await self.interrupt()
                await self.emit({"type": "speech_started"})
            elif seg:
                self.job = asyncio.create_task(self._reply(seg))

    async def frame(self, jpeg_b64: str):
        self.jpeg, self.jpeg_at = jpeg_b64, time.time()

    async def send_context(self, text: str) -> bool:
        """v4.0.48: the screen's element tree rides along with the next utterance (system message)."""
        self.screen_text = str(text or "")[-4000:]
        return True

    async def interrupt(self):
        j, self.job = self.job, None
        if j and not j.done():
            j.cancel()
            try:
                await j
            except BaseException:  # noqa: BLE001
                pass
        self.speaking_until = 0.0

    async def close(self):
        await self.interrupt()
        for j in list(self.side):
            j.cancel()
        await self.client.aclose()

    # -- output
    async def _audio_out(self, b64: str, first: bool):
        raw = b64d(b64)
        if not raw:
            return
        if first:
            raw = strip_wav(raw)
        raw = self.carry + raw
        cut = len(raw) // 2 * 2
        self.carry = raw[cut:]
        if cut:
            now = time.time()
            self.speaking_until = max(self.speaking_until, now) + cut / (OUT_RATE * 2)
            await self.emit({"type": "audio", "data": b64e(raw[:cut])})

    # -- one utterance
    async def _reply(self, seg: bytes):
        wav_b64 = b64e(to_wav(seg))
        turn = {"user": None, "assistant": ""}
        hist = self._history()
        self.turns.append(turn)
        if os.environ.get("AIW_OMNI_TURN_ASR", "1") != "0":
            j = asyncio.create_task(self._transcribe(wav_b64, turn))
            self.side.add(j)
            j.add_done_callback(self.side.discard)
        content: list = [{"type": "input_audio", "input_audio": {"data": "data:;base64," + wav_b64, "format": "wav"}}]
        if (self.video or getattr(self, "screen_video", False)) and self.jpeg and time.time() - self.jpeg_at < 10:
            content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + self.jpeg}})
        sys_text = self.instructions + (("\n\n" + self.screen_text) if getattr(self, "screen_text", "") else "")
        msgs = [{"role": "system", "content": sys_text}] + hist + [{"role": "user", "content": content}]
        try:
            text = await self._answer(msgs, turn)
            turn["assistant"] = text
        except asyncio.CancelledError:
            if turn["assistant"]:
                turn["assistant"] += "…"
                await self.emit({"type": "transcript", "role": "assistant", "text": turn["assistant"], "final": True})
            raise
        except HTTPFail as e:
            await self.emit({"type": "error", "message": f"模型请求失败（HTTP {e.status}）：{e.text[:160]}"})
        except Exception as e:  # noqa: BLE001
            log.warning("omni turn: %s", e)
            await self.emit({"type": "error", "message": f"模型请求失败：{type(e).__name__}: {str(e)[:160]}"})

    def _history(self) -> list[dict]:
        out = []
        for t in self.turns[-self.TURNS:]:
            out.append({"role": "user", "content": t["user"] or "（一段语音）"})
            if t["assistant"]:
                out.append({"role": "assistant", "content": t["assistant"]})
        return out

    def _body(self, msgs: list, v: dict, model: Optional[str] = None, tools: bool = True) -> dict:
        b = {"model": model or self.cfg["model"], "messages": msgs, "stream": True,
             "stream_options": {"include_usage": True}}
        if v["audio"]:
            b["modalities"] = ["text", "audio"]
            b["audio"] = {"voice": self.cfg["voice"], "format": self.cfg["audio_format"]}
        else:
            b["modalities"] = ["text"]
        if v["tools"] and tools and self.bridge is not None:
            b["tools"] = self.bridge.specs()
        if v["extras"]:
            b["enable_thinking"] = False
        return b

    async def _stream(self, body: dict, on_text, on_audio, tts: bool = False) -> dict:
        """One streamed chat/completions call: {"text", "audio": bool, "tool_calls": [...]}. tts: the 朗读模型's
        own provider (v3.9.33 tts_base_url / tts_key, the omni provider when not set)."""
        base = (self.cfg.get("tts_base_url") or self.cfg["base_url"]) if tts else self.cfg["base_url"]
        key = (self.cfg.get("tts_key") or self.cfg["key"]) if tts else self.cfg["key"]
        url = base + "/chat/completions"
        res = {"text": "", "audio": False, "tool_calls": []}
        content, tscript, calls = "", "", {}
        first = True
        async with self.client.stream("POST", url, json=body, headers={"Authorization": f"Bearer {key}"}) as r:
            if r.status_code >= 400:
                raise HTTPFail(r.status_code, (await r.aread()).decode("utf-8", "ignore"))
            async for line in r.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                u = openai_usage(chunk.get("usage")) if isinstance(chunk, dict) else None
                if u:   # v3.9.38: include_usage -> the last chunk carries this request's usage
                    await self.emit({"type": "_usage", "model": str(body.get("model") or ""), **u})
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    a = d.get("audio") or {}
                    if a.get("data"):
                        res["audio"] = True
                        await on_audio(a["data"], first)
                        first = False
                    if d.get("content"):
                        content += d["content"]
                        await on_text(content)
                    elif a.get("transcript") and not content:
                        tscript += a["transcript"]
                        await on_text(tscript)
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                        c["id"] = tc.get("id") or c["id"]
                        fn = tc.get("function") or {}
                        c["name"] = fn.get("name") or c["name"]
                        c["args"] += fn.get("arguments") or ""
        res["text"] = content or tscript
        res["tool_calls"] = [calls[k] for k in sorted(calls)]
        return res

    async def _answer(self, msgs: list, turn: dict) -> str:
        model = self.cfg["model"]
        vi = _TURN_VARIANT.get(model, 0)
        tts_q: Optional[asyncio.Queue] = None
        tts_job = None
        spoken = {"n": 0}
        live = {"text": ""}

        async def on_text(t):
            live["text"] = t
            turn["assistant"] = t
            await self.emit({"type": "transcript", "role": "assistant", "text": t, "final": False})
            if tts_q is not None:   # text-only model + a TTS model: read finished sentences while the rest streams
                rest = t[spoken["n"]:]
                m = None
                for m in SENT_END.finditer(rest):
                    pass
                if m and m.end() >= 6:
                    await tts_q.put(rest[:m.end()])
                    spoken["n"] += m.end()

        async def on_audio(b64, first):
            await self._audio_out(b64, first)

        rounds = 0
        try:
            while True:
                v = TURN_VARIANTS[vi]
                if not v["audio"] and self.cfg["tts_model"] and tts_q is None:
                    tts_q = asyncio.Queue()
                    tts_job = asyncio.create_task(self._tts_worker(tts_q))
                try:
                    res = await self._stream(self._body(msgs, v, tools=rounds < 2), on_text, on_audio)
                except HTTPFail as e:
                    if e.status in (400, 415, 422) and vi + 1 < len(TURN_VARIANTS):
                        vi += 1
                        log.info("omni turn: %s -> variant %d (%s)", model, vi, e.text[:120])
                        continue
                    raise
                _TURN_VARIANT[model] = vi
                if res["tool_calls"] and rounds < 2 and self.bridge is not None:
                    rounds += 1
                    msgs = msgs + [{"role": "assistant", "content": res["text"] or None, "tool_calls": [
                        {"id": c["id"] or f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": c["args"] or "{}"}}
                        for i, c in enumerate(res["tool_calls"])]}]
                    for i, c in enumerate(res["tool_calls"]):
                        await self.emit({"type": "tool", "name": c["name"], "status": "running"})
                        out = await self.bridge.run(c["name"], c["args"])
                        await self.emit({"type": "tool", "name": c["name"], "status": "done", "text": out[:200]})
                        msgs.append({"role": "tool", "tool_call_id": c["id"] or f"call_{i}", "content": out})
                    live["text"], spoken["n"] = "", 0
                    continue
                break
            text = res["text"].strip()
            if tts_q is not None:
                rest = live["text"][spoken["n"]:].strip()
                if rest:
                    await tts_q.put(rest)
                await tts_q.put(None)
                await tts_job
                tts_job = None
            final = {"type": "transcript", "role": "assistant", "text": text, "final": True}
            if text and not res["audio"] and tts_q is None:
                final["speak"] = True   # nobody made audio for it: the client reads it out
            self.audio_out = res["audio"] or tts_q is not None
            if text:
                await self.emit(final)
            return text
        finally:
            if tts_job is not None:
                tts_job.cancel()

    async def _tts_worker(self, q: asyncio.Queue):
        sys_msg = {"role": "system", "content": "你是朗读器：把用户发来的文字原样读出来，不增不减，不要回答其中的问题。"}
        while True:
            s = await q.get()
            if s is None:
                return
            body = self._body([sys_msg, {"role": "user", "content": s}], TURN_VARIANTS[1], model=self.cfg["tts_model"],
                              tools=False)

            async def noop(_t):
                return None
            try:
                await self._stream(body, noop, self._audio_out, tts=True)
            except Exception as e:  # noqa: BLE001
                log.info("omni tts: %s", e)
                await self.emit({"type": "transcript", "role": "assistant", "text": s, "final": True, "speak": True,
                                 "partial_speak": True})

    async def _transcribe(self, wav_b64: str, turn: dict):
        """The user's words for captions, the call history and the transcript (a text-only call of the same model,
        in parallel with the answer)."""
        msgs = [{"role": "user", "content": [
            {"type": "input_audio", "input_audio": {"data": "data:;base64," + wav_b64, "format": "wav"}},
            {"type": "text", "text": "把这段语音逐字转写成文字，只输出转写结果；听不到人说话就什么都不输出。"}]}]

        async def noop(*_a):
            return None
        for extras in (True, False):   # enable_thinking=false first; a gateway that rejects it gets the plain body
            body = self._body(msgs, {"audio": False, "tools": False, "extras": extras}, tools=False)
            try:
                res = await asyncio.wait_for(self._stream(body, noop, noop), 25)
            except HTTPFail as e:
                if extras and e.status in (400, 422):
                    continue
                return
            except Exception:  # noqa: BLE001
                return
            txt = res["text"].strip()
            if txt:
                turn["user"] = txt
                await self.emit({"type": "transcript", "role": "user", "text": txt, "final": True})
            return


# ---------------------------------------------------------------------------------------------------------- call
class OmniCall:
    """One call: picks the backend, relays its events to the client, keeps the transcript, saves it at the end."""

    def __init__(self, cfg: dict, send: Callable[[dict], Awaitable[None]], chat=None, video: bool = True,
                 voice: Optional[str] = None, diag: Optional[CallDiag] = None,
                 usage_sink: Optional[Callable[[dict], None]] = None, tz: str = ""):
        self.cfg = with_defaults(cfg)
        self.usage_sink = usage_sink         # v3.9.38: Usage.record (token_usage rows, role "call")
        self.usage_batch: dict = {}          # model -> {"in", "out"} not written yet
        self.usage_flushed = time.time()
        self.diag = diag if diag is not None else CallDiag()
        self.diag.video = video
        if voice and isinstance(voice, str) and len(voice) <= 40:
            if is_gemini_voice(voice.strip()):
                self.cfg["gemini_voice"] = voice.strip()
            else:
                self.cfg["voice"] = voice.strip() or self.cfg["voice"]
        self.send, self.chat, self.video = send, chat, video
        self.bridge = ToolBridge(chat)
        self.bridge.diag = self.diag   # v4.0.54: every tool call goes on the 通话诊断 timeline
        self.bridge.on_hangup = self.schedule_hangup
        self.bridge.announce = lambda text: self.announce(text, hold=True)   # v4.0.19 微信陪聊
        self.bridge.on_status = self._emit
        self.parked = False                  # v4.0.19: the app's socket is gone, the call waits for resume
        self.held_notices: list[str] = []    # 陪聊 messages that arrived while parked: spoken on resume
        self.backend: Any = None
        self.lines: list[tuple] = []
        self.started = time.time()
        self.last_frame = 0.0
        self.frames_dropped = 0
        self.notes: list[str] = []
        self.ended = False
        self.dead = ""            # set when the upstream is gone for good: the call loop hangs up
        self.dead_evt = asyncio.Event()
        self.ticker: Optional[asyncio.Task] = None
        self._task_listener = None
        self._notice_tasks: set = set()
        self._bg: set = set()     # v4.0.23: voice readbacks running off the task listener
        self._last_progress_at: dict[str, float] = {}
        self._hangup_task: Optional[asyncio.Task] = None
        ti = local_time_info(tz, chat)
        self.tz_name = ti["tz"]
        self.greet_note = (f"（当前用户本地时间：{ti['text']} {ti['weekday']}{ti['period']}，"
                           f"请严格按当前时段问候“{ti['greet']}”，不要说错早中晚。）")
        self.instructions = instructions_for(chat, video, tz=self.tz_name)
        self.screen = None        # v4.0.48 通话中控制屏幕 (screen_control.ScreenControl)
        self.frames_shadowed = 0  # camera frames dropped while the call streams a device screen

    def schedule_hangup(self, farewell: str = ""):
        """v4.0.16: called by end_call tool; waits briefly for the goodbye speech to finish, then hangs up cleanly."""
        if self.ended or (self._hangup_task is not None and not self._hangup_task.done()):
            return
        async def _later():
            try:
                await asyncio.sleep(1.2)
                # Wait up to 3.3 s more while the model finishes speaking its goodbye
                end = time.time() + 3.3
                while time.time() < end and not self.ended and getattr(self.backend, "responding", False):
                    await asyncio.sleep(0.2)
                await asyncio.sleep(0.5)
                if not self.ended:
                    self.diag.ev("auto hangup via end_call tool")
                    self._die("hangup")
            except asyncio.CancelledError:
                pass
        try:
            self._hangup_task = asyncio.create_task(_later())
        except RuntimeError:
            self._die("hangup")

    def _die(self, reason: str):
        self.dead = reason
        self.dead_evt.set()

    # ---------------------------------------------------------------- v4.0.48 通话中控制屏幕
    def _prepare_screen(self):
        """The setting is on and an iPhone (ui.control) or a Mac (mac.control) is there: the call gets the screen_*
        tools, the note, and a ScreenControl whose frames / tree text go into the backend."""
        st = getattr(self.chat, "store", None) if self.chat is not None else None
        if st is None or self.bridge.screen is not None:
            return
        try:
            from . import device_bridge as _db, screen_control as _sc
            cfg = _sc.settings(st)
            if not cfg["enabled"]:
                return
            hub = _db.existing_hub(st)
            if hub is None:
                return
            sess = getattr(self.chat, "sessions", None)
            vfactory = (lambda s=sess: s._vision_llm()) if sess is not None and hasattr(sess, "_vision_llm") else None
            sc = _sc.ScreenControl(st, hub, self._screen_frame, self._screen_context, self._screen_video_ok,
                                   diag=self.diag, cfg=cfg, vision_factory=vfactory)
            avail = sc.available()
            if not avail:
                self.diag.ev("screen control on, but no iPhone / Mac to control")
                return
            sc.notify = self._emit
            self.screen = self.bridge.screen = sc
            self.instructions += _sc.NOTE + "（可控制：" + "、".join("iPhone" if k == "iphone" else "Mac" for k in avail) + "）"
            self.diag.ev(f"screen control ready: {', '.join(avail)} fps={cfg['fps']}/{cfg['mac_fps']} "
                         f"budget={cfg['max_video_s'] / 60:.0f}min")
        except Exception as e:  # noqa: BLE001  never blocks the call
            self.diag.ev(f"screen control prepare: {type(e).__name__}: {e}", warn=True)

    def _screen_video_ok(self) -> bool:
        b = self.backend
        return b is not None and not getattr(b, "video_rejected", False)

    async def _screen_frame(self, jpeg_b64: str) -> bool:
        b = self.backend
        if b is None or self.ended:
            return False
        if hasattr(b, "screen_video") or getattr(b, "mode", "") == "turn":
            b.screen_video = True
        await b.frame(jpeg_b64)
        self.diag.bump("screen_frames")
        return True

    async def _screen_context(self, text: str) -> bool:
        b = self.backend
        if b is None or self.ended or not hasattr(b, "send_context"):
            return False
        try:
            return bool(await b.send_context(text))
        except Exception as e:  # noqa: BLE001
            self.diag.ev(f"screen context: {type(e).__name__}: {e}", warn=True)
            return False

    def _screen_barge(self, text: str, final: bool = True):
        """The user's words say stop: cancel the running device action now (does not wait for the model)."""
        sc = self.screen
        if sc is None:
            return
        sc.note_user(text, final=final)   # v4.0.54: the create_aiw_task guard reads the user's recent words
        if not sc.active:
            return
        from . import screen_control as _sc
        if not _sc.is_stop(text):
            return
        if time.time() - getattr(self, "_barge_at", 0.0) < 1.0:
            return
        self._barge_at = time.time()
        try:
            j = asyncio.create_task(sc.cancel("用户说：" + str(text)[:20]))
            self._bg.add(j)
            j.add_done_callback(self._bg.discard)
        except RuntimeError:
            pass

    def start_ticker(self):
        """v3.9.35: once a second the backend's tick (Gemini: audioStreamEnd, watchdog); every AIW_OMNI_STATS_S (15)
        one counters line in the log / timeline."""
        if self.ticker is None:
            self.ticker = asyncio.create_task(self._tick_loop())

    async def _tick_loop(self):
        every = max(1.0, _env_f("AIW_OMNI_STATS_S", 15.0))
        step = max(0.05, _env_f("AIW_OMNI_TICK_S", 1.0))
        last = time.time()
        while not self.ended:
            await asyncio.sleep(step)
            b = self.backend
            try:
                if b is not None and hasattr(b, "tick"):
                    await b.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.diag.ev(f"tick error {type(e).__name__}: {e}", warn=True)
            if time.time() - last >= every:
                last = time.time()
                ws = getattr(b, "ws", None)
                state = "" if getattr(b, "mode", "") not in ("gemini", "realtime") else (
                    "reconnecting" if ws is None else str(getattr(getattr(ws, "state", None), "name", "open")).lower())
                self.diag.ev(self.diag.stats_line(state))

    def _usage_in(self, ev: dict):
        """v3.9.38: one backend usage delta -> the call's totals (通话诊断) and the batch for token_usage."""
        u = {"in": _int(ev.get("in")), "out": _int(ev.get("out")),
             "in_by": {k: _int(v) for k, v in (ev.get("in_by") or {}).items()},
             "out_by": {k: _int(v) for k, v in (ev.get("out_by") or {}).items()}}
        self.diag.tokens = usage_add(self.diag.tokens, u)
        m = str(ev.get("model") or self.diag.model or "")
        b = self.usage_batch.setdefault(m, {"in": 0, "out": 0})
        b["in"] += u["in"]
        b["out"] += u["out"]
        if time.time() - self.usage_flushed >= _env_f("AIW_OMNI_USAGE_FLUSH_S", 30.0):
            self.flush_usage()

    def flush_usage(self):
        batch, self.usage_batch = self.usage_batch, {}
        self.usage_flushed = time.time()
        if self.usage_sink is None or os.environ.get("AIW_USAGE", "1") == "0":
            return
        for model, b in batch.items():
            if b["in"] or b["out"]:
                try:
                    self.usage_sink({"model": model, "role": "call", "task_id": "", "input": b["in"], "output": b["out"]})
                except Exception as e:  # noqa: BLE001
                    log.warning("omni usage record: %s", e)

    async def _emit(self, ev: dict):
        t = ev.get("type")
        if t == "_usage":
            self._usage_in(ev)
            return
        if t == "_closed":   # the realtime / Gemini upstream dropped mid-call: carry on in turn mode when possible
            why = str(ev.get("message") or "")
            self.diag.ev("upstream gone: " + (why or "closed"), warn=True)
            if not self.ended and self.backend is not None and self.backend.mode in ("realtime", "gemini"):
                if self.cfg["model"] and self.cfg["mode"] == "auto" and not self.cfg.get("gemini_route"):
                    await self._fallback(("实时连接断开" if self.backend.mode == "realtime" else "Gemini 连接断开")
                                         + (f"（{why[:120]}）" if why else ""))
                else:
                    code = str(ev.get("code") or "upstream_closed")
                    msg = f"{why}，通话结束" if why else "模型连接断开了，通话结束"
                    self.diag.last_error = msg
                    self._die(code if code == "no_response" else "upstream_closed")
                    try:
                        await self.send({"type": "error", "message": msg, "code": "upstream_closed",
                                         **({"reason": code} if code != "upstream_closed" else {})})
                    except Exception:  # noqa: BLE001
                        pass
            return
        if t == "audio":
            self.diag.bump("audio_out")
        elif t == "transcript":
            if ev.get("role") == "user":
                self.diag.last_user_tr = time.time()
                if self.screen is not None:   # v4.0.48 barge-in: 「停」「不对」 stops the device action at once
                    self._screen_barge(str(ev.get("text") or ""), bool(ev.get("final")))
            else:
                self.diag.last_bot_tr = time.time()
            if ev.get("final") and str(ev.get("text") or "").strip():
                self.diag.ev(f"{'user' if ev.get('role') == 'user' else 'model'}: {str(ev['text']).strip()[:80]}")
        elif t == "error":
            self.diag.last_error = str(ev.get("message") or "")
            self.diag.ev(f"to client: error {ev.get('code') or ''} {ev.get('message') or ''}".strip(), warn=True)
        elif t == "tool":
            self.diag.ev(f"tool {ev.get('name')} {ev.get('status')}")
        if t == "transcript" and ev.get("final") and str(ev.get("text") or "").strip() and not ev.get("partial_speak"):
            self.lines.append((ev.get("role"), str(ev["text"]).strip()))
        ev.pop("partial_speak", None)
        try:
            await self.send(ev)
        except Exception:  # noqa: BLE001  client gone; the call loop notices
            pass

    async def _fallback(self, why: str):
        self.diag.ev(f"fallback to turn: {why}", warn=True)
        old = self.backend
        self.backend = TurnBackend(self.cfg, self._emit, self.bridge, self.instructions, self.video)
        if old is not None:
            try:
                await old.close()
            except Exception:  # noqa: BLE001
                pass
        await self.send({"type": "ready", "mode": "turn", "model": self.cfg["model"], "voice": self.cfg["voice"],
                         "audio_out": self.backend.audio_out, "max_seconds": int(self.cfg["max_seconds"]),
                         "echo_gate": echo_gate_on(self.cfg),
                         "note": f"{why}，已切换到轮流对话"})

    async def _try(self, kind: str) -> str:
        """Open the realtime or Gemini backend; '' on success, else a note for the client."""
        cfg = self.cfg
        key = ("gemini", cfg["gemini_url"], cfg["gemini_model"]) if kind == "gemini" else (cfg["rt_url"], cfg["rt_model"])
        label = "Gemini Live" if kind == "gemini" else "实时接口"
        if cfg["mode"] == "auto" and time.time() - _RT_FAIL.get(key, 0) < _env_f("AIW_OMNI_RT_SKIP", 300):
            return f"{label}刚才连不上"
        if kind == "gemini":
            b: Any = GeminiBackend(cfg, self._emit, self.bridge, self.instructions, self.video,
                                   diag=self.diag, greet_note=getattr(self, "greet_note", ""))
            limit = cfg["gemini_timeout"] + 4
            self.diag.ev(f"backend gemini: model {cfg['gemini_model']} url {cfg['gemini_url'].split('?')[0]}"
                         f" proxy={'yes' if cfg.get('proxy') else ('env' if env_proxy(cfg['gemini_url']) else 'no')}"
                         f" vad={json.dumps(vad_config(cfg), ensure_ascii=False)}"
                         f" barge_in={'on' if barge_in_on(cfg) else 'off'} echo_gate={'on' if echo_gate_on(cfg) else 'off'}")
        else:
            b = RealtimeBackend(cfg, self._emit, self.bridge, self.instructions, self.video)
            limit = cfg["rt_timeout"] + 2
            self.diag.ev(f"backend realtime: model {cfg['rt_model']} url {cfg['rt_url']}")
        try:
            await asyncio.wait_for(b.start(), limit)
            self.backend = b
            _RT_FAIL.pop(key, None)
            return ""
        except Exception as e:  # noqa: BLE001
            _RT_FAIL[key] = time.time()
            self.diag.ev(f"{kind} did not open: {type(e).__name__}: {str(e)[:200]}", warn=True)
            try:
                await b.close()
            except Exception:  # noqa: BLE001
                pass
            return f"{label}连不上（{type(e).__name__}: {str(e)[:120]}）"

    def plan(self) -> list:
        """Backends to try, in order. auto: Gemini first when its key is set, then realtime (only when allowed, see
        config rt_on) and turn when omni_model is set; a call slot routed to Gemini Live (v3.9.34) = Gemini only.
        gemini / realtime / turn: only that one (realtime not at all when it is not allowed)."""
        cfg = self.cfg
        rt_on = cfg.get("rt_on", True)
        if cfg["mode"] == "gemini":
            return ["gemini"]
        if cfg["mode"] == "realtime":
            return ["realtime"] if rt_on else []
        if cfg["mode"] == "turn":
            return ["turn"]
        if cfg.get("gemini_route"):
            return ["gemini"]
        out = ["gemini"] if cfg["gemini_key"] else []
        return out + ((["realtime"] if rt_on else []) + ["turn"] if cfg["model"] else [])

    async def start(self) -> dict:
        cfg = self.cfg
        notes: list[str] = []
        home = await self.bridge.prepare()   # v3.9.94: Home Assistant tools + device list, before any backend opens
        if home and home not in self.instructions:
            self.instructions += home
            self.diag.ev(f"home assistant on ({len(self.bridge.home)} chars of devices)")
        self._prepare_screen()   # v4.0.48 通话中控制屏幕 (before the backend: its tools and note go into setup)
        for kind in self.plan():
            if kind == "turn":
                self.diag.ev(f"backend turn: model {cfg['model']} base {cfg['base_url']}")
                self.backend = TurnBackend(cfg, self._emit, self.bridge, self.instructions, self.video)
                await self.backend.start()
                if notes:
                    notes[-1] += "，已用轮流对话"
                break
            n = await self._try(kind)
            if not n:
                break
            notes.append(n)
        if self.backend is None:
            if cfg["mode"] == "realtime" and not cfg.get("rt_on", True):
                notes.append(RT_OFF_NOTE)
            raise RuntimeError("；".join(notes) or disabled_message(cfg))
        b = self.backend
        model = {"realtime": cfg["rt_model"], "gemini": cfg["gemini_model"]}.get(b.mode, cfg["model"])
        self.diag.backend, self.diag.model = b.mode, model
        self.diag.ev(f"ready: {b.mode} {model}" + (f" (note: {'；'.join(notes)[:160]})" if notes else ""))
        voice = cfg["gemini_voice"] if b.mode == "gemini" else cfg["voice"]
        ready = {"type": "ready", "mode": b.mode, "voice": voice, "audio_out": b.audio_out,
                 "model": model, "max_seconds": int(cfg["max_seconds"]), "screen_control": self.screen is not None,
                 "echo_gate": echo_gate_on(cfg), "barge_in": barge_in_on(cfg) if b.mode == "gemini" else True}
        if notes:
            ready["note"] = "；".join(notes)
        self._attach_task_listener()
        return ready

    def _attach_task_listener(self):
        sessions = getattr(self.chat, "sessions", None) if self.chat is not None else None
        if sessions is None or not hasattr(sessions, "listeners") or self._task_listener is not None:
            return

        async def _on_ev(task, sid: str, ev: dict):
            if self.ended or task is None:
                return
            tid = getattr(task, "id", None)
            if not tid or tid not in self.bridge.tasks:
                return
            et = ev.get("type") or ""
            d = ev.get("data") or {}
            if et == "agent.confirm_required":
                from . import phone_target as _pt
                is_ph = _pt.is_phone(getattr(task, "machine_id", None))
                reason = str(d.get("reason") or (d.get("summary") or {}).get("title") or d.get("tool") or "操作").strip()
                self.bridge.pending_confirms = [x for x in self.bridge.pending_confirms if x.get("session_id") != sid]
                self.bridge.pending_confirms.append({"task_id": tid, "session_id": sid, "reason": reason, "is_phone": is_ph})
                self._last_progress_at[tid] = time.time()
                await self.announce(f"任务需要你确认：{reason[:120]}。请直接口头问用户是否同意，用户同意后调用 confirm_aiw_task(approve=true)。")
            elif et == "agent.input_required":
                qtxt = str(d.get("question") or "").strip()
                if qtxt:
                    self._last_progress_at[tid] = time.time()
                    await self.announce(f"任务执行中需要你补充信息：{qtxt[:160]}")
            elif et == "agent.plan":
                steps = d.get("plan") or []
                if isinstance(steps, list) and steps:
                    now = time.time()
                    if now - self._last_progress_at.get(tid, 0.0) >= 4.0:
                        self._last_progress_at[tid] = now
                        first_step = str(steps[0])[:40]
                        await self.announce(f"任务已开始执行，计划共 {len(steps)} 步，先{first_step}。请用简短自然的一句话告诉用户正在推进。")
            elif et == "agent.plan_update":
                note = str(d.get("note") or "").strip()
                now = time.time()
                if note and now - self._last_progress_at.get(tid, 0.0) >= 6.0 and not getattr(self.backend, "responding", False):
                    self._last_progress_at[tid] = now
                    await self.announce(f"任务新进展：{note[:100]}。请用简短自然的一句话向用户汇报当前进度。")
            elif et == "agent.decision":
                thought = str(d.get("thought") or "").strip()
                now = time.time()
                if thought and now - self._last_progress_at.get(tid, 0.0) >= 12.0 and not getattr(self.backend, "responding", False):
                    self._last_progress_at[tid] = now
                    await self.announce(f"任务实时进展：{thought[:100]}。请用简短自然的一句话随口告诉用户当前正在做什么，不要冷场。")
            elif et in ("task.end", "task.succeeded", "task.finished", "task.failed") and self.bridge.is_voice_task(tid):
                # v4.0.23: a 语音转文字 task: read the transcript out (or say why not), never just 「任务已完成」. Once per
                # task, and off the listener (reading the phone's screen must not hold up the other task listeners).
                st = str(ev.get("status") or d.get("status") or "").strip()
                if not st:
                    st = "failed" if et == "task.failed" else "succeeded"
                if st not in ("succeeded", "failed", "stopped", "interrupted", "cancelled") or tid in self.bridge.voice_told:
                    return
                self.bridge.voice_told.add(tid)
                res = str(ev.get("result") or d.get("result") or ev.get("error") or d.get("error")
                          or getattr(task, "result", "") or "").strip()

                async def _readback(task=task, st=st, res=res):
                    try:
                        await self.announce(await self.bridge.voice_readback(task, st, res))
                    except Exception as e:  # noqa: BLE001  never silent: at least the plain result
                        self.diag.ev(f"voice readback error: {type(e).__name__}: {e}", warn=True)
                        await self.announce(f"任务「{str(getattr(task, 'prompt', '') or '')[:30]}」结束（{st}）：{(res or '没有结果')[:300]}")
                j = asyncio.create_task(_readback())
                self._bg.add(j)
                j.add_done_callback(self._bg.discard)
            elif et == "task.end":
                st = str(ev.get("status") or d.get("status") or "").strip()
                res = str(ev.get("result") or d.get("result") or getattr(task, "result", "") or "").strip()
                title = str(getattr(task, "prompt", "") or "")[:30]
                if st == "succeeded":
                    await self.announce(f"任务「{title}」已完成，结果：{(res or '已完成')[:350]}")
                elif st in ("failed", "stopped", "interrupted", "cancelled"):
                    await self.announce(f"任务「{title}」未完成（{st}）：{(res or '执行失败')[:200]}")
            elif et in ("task.succeeded", "task.finished"):
                summary = str(ev.get("result") or d.get("result") or getattr(task, "result", "") or "已完成").strip()
                title = str(getattr(task, "prompt", "") or "")[:30]
                await self.announce(f"任务「{title}」已完成，结果：{summary[:350]}")
            elif et == "task.failed":
                err = str(ev.get("error") or d.get("error") or ev.get("result") or d.get("result") or getattr(task, "result", "") or "执行失败").strip()
                title = str(getattr(task, "prompt", "") or "")[:30]
                await self.announce(f"任务「{title}」未完成：{err[:200]}")

        self._task_listener = _on_ev
        sessions.listeners.append(_on_ev)

    async def announce(self, text: str, hold: bool = False):
        if self.ended or not text:
            return
        if hold and self.parked:   # v4.0.19: nobody hears it now; the 陪聊 message is spoken when the app comes back
            self.held_notices = (self.held_notices + [text])[-10:]
            self.diag.ev(f"notice held while parked: {text[:60]}")
            return
        b = self.backend
        try:
            if b is not None and hasattr(b, "send_notice"):
                if await b.send_notice(text):
                    self.diag.ev(f"announced to call: {text[:80]}")
                    return
            await self._emit({"type": "transcript", "role": "assistant", "text": spoken_of(text), "final": True, "speak": True})
        except Exception as e:  # noqa: BLE001
            self.diag.ev(f"announce error: {type(e).__name__}: {e}", warn=True)

    async def resumed(self):
        """v4.0.19: the app is back on the same call - say what was held meanwhile (one notice)."""
        self.parked = False
        if getattr(self, "screen", None) is not None:
            self.screen.suspended = False
            await self.screen.publish("stopped")
        held, self.held_notices = self.held_notices, []
        if held:
            await self.announce("（通话恢复）" + " ".join(held))

    async def on_audio(self, data: Any):
        pcm = b64d(data)
        self.diag.bump("audio_in")
        if pcm and self.backend is not None:
            await self.backend.audio(data, pcm)

    async def on_frame(self, data: Any) -> bool:
        """≤ max_fps frames a second and ≤256 KB each; accepts frames even if call started voice-only (mid-call video toggle)."""
        if self.backend is None or not isinstance(data, str):
            return False
        if self.screen is not None and self.screen.streaming:   # v4.0.48: the model watches the device screen now
            self.frames_shadowed += 1
            self.diag.bump("frames_shadowed")
            return False
        if not self.video:
            self.video = True
        now = time.time()
        self.diag.bump("frames_in")
        if now - self.last_frame < 1.0 / max(self.cfg["max_fps"], 0.1) or len(data) > MAX_FRAME_B64 or b64d(data) is None:
            self.frames_dropped += 1
            self.diag.bump("frames_dropped")
            if len(data) > MAX_FRAME_B64 and "big" not in self.notes:
                self.notes.append("big")
                await self._emit({"type": "error", "message": "画面太大（单张需小于 256 KB），请降低分辨率或画质", "code": "frame_too_big"})
            return False
        self.last_frame = now
        await self.backend.frame(data)
        return True

    async def interrupt(self):
        if self.backend is not None:
            await self.backend.interrupt()

    def transcript_text(self) -> str:
        secs = int(time.time() - self.started)
        name = "小秘"
        try:
            name = self.chat.agent_name() if self.chat is not None else name
        except Exception:  # noqa: BLE001
            pass
        mode = {"realtime": "实时", "turn": "轮流", "gemini": "Gemini"}.get(getattr(self.backend, "mode", ""), "")
        head = f"📞 {'视频' if self.video else '语音'}通话记录 · {secs // 60} 分 {secs % 60} 秒" + (f"（{mode}）" if mode else "")
        body, total = [], 0
        for role, text in self.lines:
            ln = f"{'我' if role == 'user' else name}：{text[:500]}"
            total += len(ln)
            if total > 6000:
                body.append("……")
                break
            body.append(ln)
        return head + "\n" + "\n".join(body)

    async def finish(self, reason: str = "") -> Optional[dict]:
        if self.ended:
            return None
        self.ended = True
        self.diag.reason = reason
        if self.ticker is not None and self.ticker is not asyncio.current_task():
            self.ticker.cancel()
        if self.screen is not None:   # v4.0.48: no frame loop / device action outlives the call
            try:
                await self.screen.close()
                self.diag.ev(f"screen control stats {self.screen.stats}")
            except Exception as e:  # noqa: BLE001
                self.diag.ev(f"screen close: {type(e).__name__}: {e}", warn=True)
        try:   # v4.0.19: no 陪聊 poller outlives the call
            await self.bridge.close()
        except Exception as e:  # noqa: BLE001
            self.diag.ev(f"wechat chat stop: {type(e).__name__}: {e}", warn=True)
        if self._task_listener is not None:
            sessions = getattr(self.chat, "sessions", None) if self.chat is not None else None
            if sessions is not None and hasattr(sessions, "listeners"):
                try:
                    sessions.listeners.remove(self._task_listener)
                except ValueError:
                    pass
            self._task_listener = None
        try:
            if self.backend is not None:
                try:
                    await self.backend.close()
                except Exception as e:  # noqa: BLE001
                    self.diag.ev(f"backend close: {type(e).__name__}: {e}", warn=True)
        finally:
            self.flush_usage()   # v3.9.38: the rest of the call's tokens
            tk = self.diag.tokens
            if tk["in"] or tk["out"]:
                fmt = lambda d: ",".join(f"{k}={v}" for k, v in sorted(d.items())) or "-"  # noqa: E731
                self.diag.ev(f"tokens in={tk['in']} ({fmt(tk['in_by'])}) out={tk['out']} ({fmt(tk['out_by'])})")
            self.diag.ended_at = time.time()
            self.diag.ev(f"ended ({reason or '-'}) after {self.diag.ended_at - self.started:.0f}s; " + self.diag.stats_line())
            save_call(self.diag)   # v4.0.54: 通话诊断 survives a restart
        if not self.lines or self.chat is None:
            return None
        try:
            return self.chat.add("assistant", "text", self.transcript_text(), {
                "call": {"mode": getattr(self.backend, "mode", ""), "video": self.video,
                         "model": self.cfg["gemini_model"] if getattr(self.backend, "mode", "") == "gemini" else self.cfg["model"],
                         "seconds": int(time.time() - self.started), "turns": len(self.lines), "reason": reason,
                         "tasks": list(self.bridge.tasks)}})
        except Exception as e:  # noqa: BLE001
            log.warning("omni transcript save: %s", e)
            return None


# ---------------------------------------------------------------------------------------------------------- probe
async def probe_gemini(cfg: dict) -> dict:
    """Open a Gemini Live connection, send setup, wait for setupComplete (short timeout), close."""
    t0 = time.time()
    cfg = with_defaults(cfg)
    out: dict = {"model": cfg["gemini_model"], "url": cfg["gemini_url"], "proxy": bool(cfg.get("proxy"))}
    if not cfg["gemini_key"]:
        return {**out, "ok": False, "error": "没有 Gemini API Key", "ms": 0}
    # v4.0.4: video=True so the probe sends the same setup a video call does (gemini-4*: proactivity.proactiveVideo)
    g = GeminiBackend(cfg, _noop_emit, None, "probe", True)
    try:
        await asyncio.wait_for(g.start(), cfg["gemini_timeout"] + 4)
        out["ok"] = True
        out["proactive_video"] = g.proactive   # False when the server refused the field (the call then goes without)
        _RT_FAIL.pop(("gemini", cfg["gemini_url"], cfg["gemini_model"]), None)
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        await g.close()
    out["ms"] = int((time.time() - t0) * 1000)
    return out


async def probe(cfg: dict) -> dict:
    """设置 › 通话模型 › 探测: can Gemini Live / the realtime endpoint be opened, and does a tiny turn-mode request
    return audio? Only the backends that are configured are tried."""
    cfg = with_defaults(cfg)
    out: dict = {"model": cfg["model"], "ts": time.time(), "realtime": {}, "turn": {}, "mode": None, "notes": [],
                 "family": family(cfg), "hint": hint_for(cfg), "route": "gemini" if cfg.get("gemini_route") else ""}
    if cfg.get("gemini_route") and cfg["mode"] in ("auto", "gemini"):
        # v3.9.34: the call slot holds a Gemini Live model / Gemini provider: only Gemini Live is probed (no realtime,
        # no turn); a Live session always answers with audio (responseModalities AUDIO), so it "speaks" when it opens
        out["gemini"] = await probe_gemini(cfg)
        g = out["gemini"]
        g["audio"] = bool(g.get("ok"))
        out["realtime"] = {"skipped": True}
        out["turn"] = {"skipped": True}
        out["mode"] = "gemini" if g.get("ok") else None
        if not g.get("ok"):
            err = g.get("error") or ""
            if not cfg.get("proxy") and not env_proxy(cfg["gemini_url"]) and "googleapis.com" in cfg["gemini_url"]:
                out["notes"].append("国内直连 Google 通常不通：在供应商或「出站代理」填 http://… 或 socks5://… 代理，或填中转地址")
            if "API key" in err or "PERMISSION" in err.upper() or "1008" in err:
                out["notes"].append(f"Gemini 拒绝了 Key 或模型名：检查供应商的 Key 和模型名（{cfg['gemini_model']}）")
        return out
    if cfg.get("gemini_key"):
        out["gemini"] = await probe_gemini(cfg)
        if not out["gemini"].get("ok"):
            err = out["gemini"].get("error") or ""
            if not cfg.get("proxy") and not env_proxy(cfg["gemini_url"]) and "googleapis.com" in cfg["gemini_url"]:
                out["notes"].append("国内直连 Google 通常不通：在「出站代理」填 http://… 或 socks5://… 代理，或填中转地址")
            if "API key" in err or "PERMISSION" in err.upper() or "1008" in err:
                out["notes"].append(f"Gemini 拒绝了 Key 或模型名：检查 Gemini Key 和模型（{cfg['gemini_model']}，默认 {DEFAULT_GEMINI_MODEL}）")
    if not cfg["model"]:
        if "gemini" not in out:
            return {**out, "error": "没有设置通话模型，也没有 Gemini Key"}
        out["mode"] = "gemini" if out["gemini"].get("ok") else None
        return out
    t0 = time.time()
    if not cfg.get("rt_on", True):   # v3.9.34: never a non-DashScope provider's key to the DashScope endpoint
        out["realtime"] = {"skipped": True, "reason": RT_OFF_NOTE}
    else:
        rt = RealtimeBackend(cfg, _noop_emit, None, "probe", False)
        try:
            await asyncio.wait_for(rt.start(), cfg["rt_timeout"] + 3)
            out["realtime"] = {"ok": True, "url": cfg["rt_url"], "model": cfg["rt_model"]}
            _RT_FAIL.pop((cfg["rt_url"], cfg["rt_model"]), None)
        except Exception as e:  # noqa: BLE001
            out["realtime"] = {"ok": False, "url": cfg["rt_url"], "model": cfg["rt_model"],
                               "error": f"{type(e).__name__}: {str(e)[:160]}"}
        finally:
            await rt.close()
        out["realtime"]["ms"] = int((time.time() - t0) * 1000)
    t0 = time.time()
    tb = TurnBackend({**cfg, "tts_model": ""}, _noop_emit, None, "你在做连通测试。", False)
    try:
        got = {"audio": 0}

        async def on_audio(b64, _first):
            got["audio"] += len(b64d(b64) or b"")

        async def noop(_t):
            return None
        msgs = [{"role": "user", "content": "请只说「你好」两个字。"}]
        res, vi, err = None, 0, ""
        while vi < len(TURN_VARIANTS):
            try:
                res = await tb._stream(tb._body(msgs, TURN_VARIANTS[vi], tools=False), noop, on_audio)
                break
            except HTTPFail as e:
                err = str(e)
                if e.status in (400, 415, 422):
                    vi += 1
                    continue
                break
        if res is None:
            out["turn"] = {"ok": False, "error": err[:200] or "无响应"}
        else:
            _TURN_VARIANT[cfg["model"]] = vi
            out["turn"] = {"ok": True, "audio": got["audio"] > 0, "audio_bytes": got["audio"], "text": res["text"][:60],
                           "text_only": not TURN_VARIANTS[vi]["audio"]}
            if not got["audio"]:
                out["notes"].append("这个模型只输出文字：轮流模式下由「通话朗读模型」或手机/浏览器朗读"
                                    + ("" if cfg["tts_model"] else "（未设置朗读模型）"))
    except Exception as e:  # noqa: BLE001
        out["turn"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    finally:
        await tb.close()
    out["turn"]["ms"] = int((time.time() - t0) * 1000)
    out["mode"] = "realtime" if out["realtime"].get("ok") else ("turn" if out["turn"].get("ok") else None)
    if (out.get("gemini") or {}).get("ok") and cfg["mode"] in ("auto", "gemini"):
        out["mode"] = "gemini"
    elif cfg["mode"] == "gemini":
        out["mode"] = None
    if out["realtime"].get("ok") is False and "qwen3.8" in cfg["rt_model"] and ".maas." not in cfg["rt_url"]:
        out["notes"].append("qwen3.8-omni-flash-realtime 必须用业务空间专属地址："
                            "wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime（填到「实时接口地址」）")
    return out


CLIENT_AUDIO_KEYS = {"vp": bool, "gate": bool, "echo": float, "thr": float, "gated_s": float, "barges": int,
                     "rate": float, "chans": int, "why": str, "err": str, "event": str, "route": str,
                     "vp_off_reason": str, "taps": int, "mic_stage": int, "running": bool}   # v3.9.38: last four
CLIENT_AUDIO_PER_REPORT = ("why", "err", "vp_off_reason")   # v3.9.38: never carried over from an earlier report


def client_audio_report(diag, msg: dict) -> None:
    """v3.9.37 {"type":"client_audio", event: start|restart|turn|gate, vp: bool (iOS voice processing = AEC), gate,
    echo / thr (mic RMS 0..1 heard during playback / the barge-in threshold), gated_s, barges, why, err, route}:
    kept on the call (GET /api/omni/calls client_audio) and one timeline line - WARNING when voice processing is off,
    since then the phone hears its own answer. At most 60 lines a call (a turn report comes after every answer).
    v3.9.38: why / err / vp_off_reason belong to the report that carries them (a turn report says why=turn, and a
    stale restart reason is not kept); vp_off_reason (iOS: why voice processing is off), taps (tap callbacks of the
    current engine start), mic_stage (0 normal, 1 restarted with voice processing, 2 voice processing dropped) and
    running (engine running) are logged too; events: start, restart, turn, engine, restart_failed, mic."""
    rep: dict = {}
    for k, typ in CLIENT_AUDIO_KEYS.items():
        if k not in msg or msg[k] is None:
            continue
        try:
            v = msg[k]
            if typ is bool:
                rep[k] = bool(v)
            elif typ is str:
                rep[k] = re.sub(r"\s+", " ", str(v))[:120]
            else:
                rep[k] = round(typ(v), 4) if typ is float else typ(v)
        except (TypeError, ValueError):
            continue
    if not rep:
        return
    diag.bump("client_reports")
    for k in CLIENT_AUDIO_PER_REPORT:
        if k not in rep:
            diag.client_audio.pop(k, None)
    diag.client_audio.update(rep)
    if diag.n.get("client_reports", 0) > 60:
        return
    parts = []
    if "vp" in rep:
        parts.append(f"voice_processing(AEC)={'on' if rep['vp'] else 'OFF'}")
    if "gate" in rep:
        parts.append(f"echo_gate={'on' if rep['gate'] else 'off'}")
    for k in ("echo", "thr", "gated_s", "barges", "rate", "chans", "route", "why", "vp_off_reason", "taps",
              "mic_stage", "running", "err"):
        if k in rep:
            parts.append(f"{k}={rep[k]}")
    diag.ev(f"client audio {rep.get('event') or '-'}: " + " ".join(parts), warn=rep.get("vp") is False)


# ---------------------------------------------------------------------------------------------------------- resume
# v4.0.17: a call whose app socket dropped is parked (its model connection, transcript and tasks stay) for
# AIW_OMNI_RESUME_S seconds (default 60; 0 = the old behaviour, a drop ends the call). The app reconnects with
# {"type":"resume","token":<ready.resume_token>} and gets {"type":"ready",...,"resumed":true}; events the call emitted
# meanwhile (transcripts, tool notes; not audio) are delivered then. Only 挂断, a spoken goodbye (end_call), the call's
# limits or the parking timeout end it.
_PARKED: dict = {}


def resume_grace() -> float:
    return max(0.0, _env_f("AIW_OMNI_RESUME_S", 60.0))


class CallLink:
    """The call's way to its app: the current socket, or none while the call is parked (then non-audio events wait)."""
    MAX_HELD = 100

    def __init__(self, ws=None):
        self.ws = ws
        self.lock = asyncio.Lock()
        self.held: list = []

    async def send(self, obj: dict):
        ws = self.ws
        if ws is None:
            if obj.get("type") not in ("audio", "speech_started") and len(self.held) < self.MAX_HELD:
                self.held.append(obj)
            return
        async with self.lock:
            await ws.send_text(json.dumps(obj, ensure_ascii=False))

    def detach(self):
        self.ws = None

    async def attach(self, ws):
        self.ws = ws
        held, self.held = self.held, []
        for obj in held:
            try:
                await self.send(obj)
            except Exception:  # noqa: BLE001
                break


def park_call(token: str, call, link: CallLink, state: dict) -> None:
    grace = resume_grace()
    call.diag.ev(f"client socket dropped: call kept {grace:.0f}s for resume", warn=True)
    call.parked = True   # v4.0.19: 陪聊 messages wait for the resume (a running 陪聊 keeps polling meanwhile)

    async def _expire():
        try:
            dw = asyncio.ensure_future(call.dead_evt.wait())
            try:
                await asyncio.wait({dw}, timeout=grace)
            finally:
                if not dw.done():
                    dw.cancel()
            p = _PARKED.get(token)
            if p is None or p.get("call") is not call:
                return   # resumed meanwhile
            _PARKED.pop(token, None)
            _ACTIVE.discard(id(call))
            call.diag.ev("not resumed in time" if not call.dead else f"ended while parked ({call.dead})")
            await call.finish(call.dead or "disconnect")
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("omni park expire: %s", e)

    _PARKED[token] = {"call": call, "link": link, "token": token, "state": state, "ready": state.get("ready") or {},
                      "at": time.time(), "task": asyncio.ensure_future(_expire())}


def take_parked(token: str) -> Optional[dict]:
    if not token:
        return None
    p = _PARKED.pop(token, None)
    if p is None:
        return None
    t = p.get("task")
    if t is not None and not t.done():
        t.cancel()
    call = p["call"]
    if call.ended or call.dead:
        if not call.ended:
            _ACTIVE.discard(id(call))
            asyncio.ensure_future(call.finish(call.dead or "disconnect"))
        return None
    return p


async def _noop_emit(_ev: dict):
    return None


# ---------------------------------------------------------------------------------------------------------- mount
def mount(app, store, secrets, chat, auth, ws_ok) -> None:
    with contextlib.suppress(Exception):   # v4.0.54: 通话诊断 kept across restarts
        load_calls(os.path.join(os.path.dirname(os.path.abspath(getattr(store, "path", "") or "aiw.db")), "logs",
                                "omni-calls.jsonl"))
    @app.get("/api/omni/status", dependencies=[Depends(auth)])
    async def omni_status():
        return public(config(store, secrets), store)

    @app.post("/api/omni/probe", dependencies=[Depends(auth)])
    async def omni_probe():
        cfg = config(store, secrets)
        res = await probe(cfg)
        if enabled(cfg) or cfg["model"]:   # keyed by omni_model ("" for a Gemini-only setup)
            ps = store.kv_get("omni_probe", {}) or {}
            ps[cfg["model"]] = res
            store.kv_set("omni_probe", ps)
        return res

    @app.get("/api/omni/gemini/voices", dependencies=[Depends(auth)])
    async def omni_gemini_voices(refresh: bool = False):
        """v4.0.4 the Gemini voice choices for the settings page (extended library for gemini-4*, else the curated 30)."""
        return await gemini_voice_list(config(store, secrets), refresh=refresh)

    @app.get("/api/omni/calls", dependencies=[Depends(auth)])
    async def omni_calls():
        """v3.9.35 通话诊断: the last 20 calls (newest first) with their event timelines and counters."""
        live = [c.public() for c in reversed(CALLS)]
        ids = {(c["id"], round(c["started"])) for c in live}
        old = [c for c in reversed(SAVED_CALLS) if (c.get("id"), round(c.get("started") or 0)) not in ids]
        return {"calls": (live + old)[:CALLS_KEEP], "active": len(_ACTIVE), "file": CALLS_FILE,
                "log_hint": "docker logs aiw-api 2>&1 | grep 'aiw.omni'"}

    @app.websocket("/ws/omni-call")
    async def ws_omni(ws: WebSocket):
        if not ws_ok(ws):
            await ws.close(code=4401)
            return
        await ws.accept()
        link = CallLink(ws)
        call: Optional[OmniCall] = None
        token = ""

        async def bye(reason: str, message: str = "", code: str = ""):
            try:
                if message:
                    await link.send({"type": "error", "message": message, **({"code": code} if code else {})})
                await link.send({"type": "ended", "reason": reason})
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

        cfg = config(store, secrets)
        peer = f"{ws.client.host}" if getattr(ws, "client", None) else ""
        if not enabled(cfg):
            log.warning("omni call from %s refused: %s", peer, disabled_message(cfg))
            await bye("disabled", disabled_message(cfg), "disabled")
            return
        try:
            first = json.loads(await asyncio.wait_for(ws.receive_text(), 20))
        except (asyncio.TimeoutError, ValueError):
            await bye("no_start", "没有收到 start")
            return
        except Exception:  # noqa: BLE001  gone before saying anything
            return
        if not isinstance(first, dict):
            first = {}
        if first.get("type") == "resume":
            # v4.0.17: the app lost its socket (background, network change) and comes back to the SAME call
            park = take_parked(str(first.get("token") or ""))
            if park is None:
                await bye("resume_failed", "通话已经结束，无法恢复", "resume_failed")
                return
            call, link, token, st = park["call"], park["link"], park["token"], park["state"]
            call.diag.ev(f"client resumed after {time.time() - park['at']:.1f}s"
                         + (f" ({str(first.get('why'))[:60]})" if first.get("why") else ""))
            call.diag.bump("resumes")
            await link.attach(ws)
            try:
                await link.send({**park["ready"], "resumed": True})
            except Exception:  # noqa: BLE001
                pass
            try:
                await call.resumed()   # v4.0.19: held 陪聊 messages
            except Exception as e:  # noqa: BLE001
                call.diag.ev(f"resume notices: {e}", warn=True)
            st["last_msg"] = time.time()
            await _call_loop(ws, link, call, token, st, cfg)
            return
        if len(_ACTIVE) >= int(_env_f("AIW_OMNI_MAX_CALLS", 2)):
            log.warning("omni call from %s refused: busy (%d active)", peer, len(_ACTIVE))
            await bye("busy", "已经有通话在进行，先挂断那一个", "busy")
            return
        if first.get("type") != "start":
            await bye("no_start", "第一条消息必须是 start")
            return
        diag = CallDiag(peer)
        # v3.9.36: which client (ios | web, from the start message) and its User-Agent, so a silent-mic call
        # can be traced to the app or the browser
        diag.client = re.sub(r"[^a-z0-9_.-]", "", str(first.get("client") or "").lower())[:16] or "?"
        try:
            ua_h = ws.headers.get("user-agent", "") if getattr(ws, "headers", None) is not None else ""
        except Exception:  # noqa: BLE001
            ua_h = ""
        diag.ua = re.sub(r"\s+", " ", str(first.get("ua") or ua_h or ""))[:160]
        client_tz = re.sub(r"[^A-Za-z0-9_./+-]", "", str(first.get("tz") or ""))[:64]
        eff_tz = resolve_call_tz(client_tz, chat)[0]
        diag.ev(f"call from {peer or '?'}: client={diag.client} video={bool(first.get('video', True))} mode={cfg['mode']}"
                f" slot={cfg['model'] or '-'} gemini_route={bool(cfg.get('gemini_route'))} tz={eff_tz}"
                + (f" ua={diag.ua}" if diag.ua else ""))

        def _record(row: dict, _app=app):   # v3.9.38: token_usage via the app's Usage (set up by v3924)
            u = getattr(_app.state, "usage", None)
            if u is not None:
                u.record(row)
        call = OmniCall(cfg, link.send, chat, video=bool(first.get("video", True)), voice=first.get("voice"), diag=diag,
                        usage_sink=_record, tz=client_tz)
        _ACTIVE.add(id(call))
        try:
            ready = await call.start()
        except Exception as e:  # noqa: BLE001
            diag.ev(f"not connected: {str(e)[:300]}", warn=True)
            diag.last_error = f"通话没接通：{str(e)[:200]}"
            _ACTIVE.discard(id(call))
            await call.finish("failed")
            await bye("failed", diag.last_error)
            return
        token = secrets_mod.token_urlsafe(18)
        grace = resume_grace()
        if grace > 0:
            ready = {**ready, "resume_token": token, "resume_s": int(grace)}
        try:
            await link.send(ready)
        except Exception:  # noqa: BLE001
            pass
        call.start_ticker()
        st = {"ready": ready, "deadline": call.started + cfg["max_seconds"], "last_msg": time.time(),
              "no_mic_warned": _env_f("AIW_OMNI_NO_MIC_S", 5.0) <= 0, "client_muted": False, "mic_t0": time.time()}
        await _call_loop(ws, link, call, token, st, cfg)

    async def _call_loop(ws, link: "CallLink", call: "OmniCall", token: str, st: dict, cfg: dict):
        """The call's message loop on one socket. A hang-up / the end / an error finishes the call; a dropped socket
        (v4.0.17) parks it for resume_grace() seconds so the app can come back with {"type":"resume","token"}."""
        reason = "hangup"
        window, count, dropped = int(time.time()), 0, 0
        recv: Optional[asyncio.Task] = None
        dead_wait: Optional[asyncio.Task] = None
        diag = call.diag
        no_mic_s = _env_f("AIW_OMNI_NO_MIC_S", 5.0)
        lost = False
        try:
            dead_wait = asyncio.ensure_future(call.dead_evt.wait())
            # v3.9.36: a client that sends camera frames (or nothing) but no microphone audio - an iOS Safari
            # AudioContext left suspended, a dead AVAudioEngine tap - gets told once, and the timeline says so
            while True:
                if not st["no_mic_warned"] and not st["client_muted"] and time.time() - st["mic_t0"] >= no_mic_s:
                    st["no_mic_warned"] = True
                    if diag.n.get("audio_in", 0) == 0:
                        diag.ev(f"no audio from client {time.time() - st['mic_t0']:.0f}s after ready"
                                f" (frames={diag.n.get('frames_in', 0)} client={diag.client})", warn=True)
                        await link.send({"type": "error", "code": "no_mic", "message": NO_MIC_MSG})
                left = st["deadline"] - time.time()
                if left <= 0:
                    reason = "max_length"
                    await link.send({"type": "error", "message": f"通话已到 {int(cfg['max_seconds'] // 60)} 分钟上限，自动挂断",
                                     "code": "max_length"})
                    break
                if call.dead:   # v3.9.35: the upstream is gone for good - hang up now, not at the next client message
                    reason = call.dead
                    break
                if recv is None:
                    recv = asyncio.ensure_future(ws.receive_text())
                wait = min(cfg["idle_s"] - (time.time() - st["last_msg"]), left)
                if not st["no_mic_warned"] and not st["client_muted"]:   # wake up for the no-mic check
                    wait = min(wait, max(0.05, st["mic_t0"] + no_mic_s - time.time()))
                done, _ = await asyncio.wait({recv, dead_wait}, timeout=max(0.0, wait),
                                             return_when=asyncio.FIRST_COMPLETED)
                if recv not in done:
                    if call.dead:
                        reason = call.dead
                        break
                    if time.time() >= st["deadline"]:
                        continue   # the top of the loop says "上限" and hangs up
                    if time.time() - st["last_msg"] < cfg["idle_s"]:
                        continue
                    reason = "idle"
                    await link.send({"type": "error", "message": "很久没收到声音，通话已挂断", "code": "idle"})
                    break
                t_recv, recv = recv, None
                raw = t_recv.result()   # WebSocketDisconnect / a closed socket raises here
                st["last_msg"] = time.time()
                now = int(time.time())
                if now != window:
                    window, count = now, 0
                count += 1
                if count > 150 or len(raw) > MAX_MSG:   # 20 ms chunks are 50/s; anything far above is a runaway client
                    dropped += 1
                    if dropped > 600:
                        reason = "rate_limit"
                        await link.send({"type": "error", "message": "消息太多，通话已挂断", "code": "rate_limit"})
                        break
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                t = msg.get("type")
                if t == "audio":
                    await call.on_audio(msg.get("data"))
                elif t == "frame":
                    await call.on_frame(msg.get("data"))
                elif t == "video":
                    call.video = bool(msg.get("on"))
                elif t == "screen_command" and getattr(call, "screen", None) is not None:
                    if msg.get("action") == "fill":
                        # Keep the socket responsive to cancellation during device work.
                        job = asyncio.create_task(call.screen.client_event(msg))
                        call._bg.add(job)
                        job.add_done_callback(call._bg.discard)
                    else:
                        await call.screen.client_event(msg)
                elif t == "interrupt":
                    await call.interrupt()
                elif t == "mute":   # v3.9.36: a muted client sends no audio on purpose - no no_mic warning then
                    st["client_muted"] = bool(msg.get("on"))
                    if not st["client_muted"]:
                        st["mic_t0"] = time.time()   # give the unmuted mic its own few seconds
                elif t == "client_audio":   # v3.9.37: the client's audio path (vp on/off, echo gate) into the timeline
                    client_audio_report(diag, msg)
                elif t == "hangup":
                    reason = "hangup"
                    break
                if call.dead:
                    reason = call.dead
                    break
        except WebSocketDisconnect:
            reason, lost = "disconnect", True
        except RuntimeError as e:   # starlette: receive on a socket that is already closed
            reason, lost = "disconnect", True
            diag.ev(f"socket closed: {e}", warn=True)
        except Exception as e:  # noqa: BLE001
            diag.ev(f"call loop error {type(e).__name__}: {e}", warn=True)
            reason = "error"
        finally:
            for t in (recv, dead_wait):
                if t is not None and not t.done():
                    t.cancel()
        if lost and token and not call.dead and not call.ended and resume_grace() > 0:
            # v4.0.17: the app's socket dropped (it was in the background driving another app, or the network
            # changed) - keep the call and its model connection, wait for the app to resume it
            link.detach()
            if getattr(call, "screen", None) is not None:
                call.screen.suspended = True
                await call.screen.cancel("socket dropped")
                await call.screen.stop(quiet=True)
            park_call(token, call, link, st)
            return
        _ACTIVE.discard(id(call))
        await call.finish(reason)
        try:
            await link.send({"type": "ended", "reason": reason})
            await ws.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["CallLink", "park_call", "take_parked", "resume_grace", "_PARKED", "gemini4_name", "proactive_video_on", "gemini_voice_list", "fetch_gemini_voices", "is_gemini_voice",
           "voices_base", "client_audio_report", "realtime_input_config", "barge_in_on", "echo_gate_on", "CallDiag", "CALLS", "setup_logging", "vad_config", "OmniCall", "RealtimeBackend", "TurnBackend", "GeminiBackend", "probe_gemini", "gemini_url_for", "ws_open", "EnergyVAD", "ToolBridge", "config", "probe", "mount",
           "realtime_url_for", "realtime_model_for", "TOOL_SPECS", "VOICES"]
