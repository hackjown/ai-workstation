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
  POST   /api/callrec/upload               (v4.0.27: &parts=[{name, md5, size}] of the channel files)
  POST   /api/callrec/upload_part          v4.0.27 one channel file of a recording, before its /upload
  GET    /api/callrec/items?q=&limit=&offset=
  GET    /api/callrec/items/{id}
  GET    /api/callrec/items/{id}/status
  POST   /api/callrec/items/{id}/deleted  {md5, size}
  POST   /api/callrec/items/{id}/retry    re-run the steps that need no audio (summary)
  DELETE /api/callrec/items/{id}          remove the record from aiw (the Drive file stays)
  POST   /api/callrec/device              the phone's self-check (directory probe, watchdog, recent runs)
  POST   /api/callrec/test_asr            v4.0.26 测试转写: 1 s of built-in silence -> upstream status + error
                                           (v4.0.27: through the transcription in use, or {mode: local|omni})
  GET    /api/callrec/local?machine=&refresh=&wake=   v4.0.27 本地转写安装状态 on the cloud machine
  POST   /api/callrec/local/install       {machine?, update?}  v4.0.27「安装/更新本地转写」(background, lease held)

v4.0.26 (callrec-500): an HTTP error from the transcription API keeps the gateway's error code / message (scrubbed of
keys and Base64, <= 200 chars) in the failure reason and one log line; 400 / 422 / 500 are retried with a leaner body
(no reasoning_effort / stream_options, then stream=false) and the variant that works is remembered (kv
callrec_asr_variant). A failed transcription backs off per file (md5): 10 min, 30 min, 2 h, then every 6 h -
/api/callrec/check answers need_audio=false until then unless the phone sends force=true (「立即处理一次」).

v4.0.27 (callrec-local-asr): 转写方式 (settings asr_mode) = local「云电脑本地（FunASR）」or omni (the path above).
Not set = local when an InstaBox cloud machine is set up, else omni. Local: the chosen (local_machine) or first ready
InstaBox machine is woken and held (activity lease) while FunASR paraformer-zh + fsmn-vad + ct-punc + cam++ transcribes
the file there (deploy/vm/asr-setup.sh + asr-server.py, a resident 127.0.0.1 process; installed on demand in the
background, version marker asr-ready-v<n>). The transcript comes back with 说话人A / 说话人B labels; the job's audio and
JSON are removed from the machine whatever happened. A failure backs off and keeps the phone file like any other; it
goes to the omni model only when local_fallback_omni is on.

v4.0.27 (callrec-split) 分声道转写 (callrec_split.py): a recording made with TrollRecorder's「保留通道」comes as a group -
the mixed file plus its channel files (microphone = 我, speaker = 对方), sent first with POST /api/callrec/upload_part
?group=<mixed md5>&md5=&size=&name= and named in /api/callrec/upload?parts=[{name, md5, size}] - or as one stereo file.
Both sides are transcribed apart (local: FunASR without cam++; omni: utterance by utterance) and merged by time into
「我：」/「对方：」lines (settings swap_channels「交换我/对方」flips them); a mono recording keeps cam++ 说话人A/B. Each
channel file is archived to Drive next to the recording (<name>_我 / _对方) and delete_ok needs every one verified, so
the phone deletes the whole group together.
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
from datetime import datetime, timedelta
from pathlib import Path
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
    "你是通话记录助理。下面是一通电话（或微信/FaceTime 语音）的转写文字，可能有识别错误。\n"
    "通话双方是「我」（机主）和「对方」（若输入里提供了「对方」，请直接使用该称呼/姓名，否则统一称为「对方」）。\n"
    "严格要求：\n"
    "1. summary、todos、topic 中严禁出现「A」「B」「说话人A」「说话人B」「来电者」「收件人」等字母或代号，必须直接用「我」和对方的姓名（或「对方」）。\n"
    "2. todos 只列出「对方交代给我去办的事 / 提醒我做的事」（动词开头，尽量带时间或对象；没有交代给我的事就返回空数组 []）。\n"
    "3. todo_dues：对 todos 里每一条，如果通话中明确或隐含提到了截止/办理时间（结合输入中的「通话时间」换算），填对应本地时间 \"YYYY-MM-DD HH:MM\"（如「明天上午10点」-> 具体日期 10:00，「周五前」-> 该周五 09:00，「今晚7点」-> 当天 19:00）；未提到具体时间则 due 填 \"\"。\n"
    "4. counterpart：若输入已提供「对方」，直接保持一致或留空；仅在输入未提供且转写里能明确听出唯一通话对象称呼时才填写（绝不要把对话里顺带提到的多个第三人拼成一串，也不要填「电话」「微信」等应用名）。\n"
    "5. me_speaker：如果转写里标的是「说话人A」「说话人B」且你能从语义判断哪位是「我」，填 \"A\" 或 \"B\"，否则填 \"\"。\n"
    "只输出一个 JSON 对象，不要输出别的：\n"
    '{"summary": "3~6 句话的中文摘要：谁、谈了什么、结论（用「我」和对方称呼，绝不出现 A/B）", '
    '"todos": ["对方交代给我办的事，动词开头，含时间/对象，没有就空数组"], '
    '"todo_dues": [{"text": "与todos中一致的条目", "due": "YYYY-MM-DD HH:MM 或空字符串", "label": "简短中文时间如 明天 10:00 或空字符串"}], '
    '"counterpart": "唯一对方的称呼或名字（未知则空字符串）", "topic": "一句话主题，不超过 20 字", "me_speaker": ""}'
)

_GENERIC_COUNTERPARTS = {
    "未知", "未知对方", "对方", "我", "a", "b", "说话人a", "说话人b", "来电者", "收件人",
    "电话", "手机", "通话", "语音通话", "视频通话", "网络电话", "微信", "微信语音", "微信视频",
    "facetime", "phone", "call", "mobilephone", "incallservice", "telephony", "cellular",
    "wechat", "weixin", "qq", "去电", "来电", "呼出", "呼入", "outgoing", "incoming", "unknown", "none", "null",
}


def _is_generic_counterpart(val: str) -> bool:
    v = (val or "").strip().lower()
    if not v:
        return True
    if v in _GENERIC_COUNTERPARTS:
        return True
    if v.startswith(("com.apple.", "com.tencent.", "wiki.qaq.")):
        return True
    return False


_CN_WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s: str) -> Optional[int]:
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, b = s.split("十", 1)
        tens = _CN_NUM.get(a, 1) if a else 1
        ones = _CN_NUM.get(b, 0) if b else 0
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_NUM:
        return _CN_NUM[s]
    return None


def _format_due_label(dt: datetime, ref: datetime) -> str:
    d_diff = (dt.date() - ref.date()).days
    hm = dt.strftime("%H:%M")
    if d_diff == 0:
        return f"今天 {hm}"
    if d_diff == 1:
        return f"明天 {hm}"
    if d_diff == 2:
        return f"后天 {hm}"
    if 0 < d_diff <= 6:
        return f"{_CN_WEEKDAYS[dt.weekday()]} {hm}"
    return dt.strftime("%m月%d日 %H:%M")


def parse_iso_due(raw: str) -> Optional[float]:
    """Parse 'YYYY-MM-DD HH:MM' / ISO-8601 string into local Unix timestamp."""
    s = str(raw or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").replace("/", "-")
    # Strip trailing timezone Z or +08:00 if present and parse cleanly
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=9, minute=0, second=0, microsecond=0)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def parse_chinese_due(text: str, ref_ts: float) -> Optional[dict]:
    """Deterministically extract a Chinese reminder time from a todo string relative to `ref_ts`."""
    s = (text or "").strip()
    if not s:
        return None
    ref = datetime.fromtimestamp(ref_ts if ref_ts > 0 else _now())

    # 1. Relative durations: 半小时后 / 2小时后 / 30分钟后
    if re.search(r"半(?:个)?小时(?:后|以后|之内|内)", s):
        dt = ref + timedelta(minutes=30)
        return {"due_at": dt.timestamp(), "due_label": _format_due_label(dt, ref), "due_source": "extracted"}
    m_rel_h = re.search(r"(\d+|[一二两三四五六七八九十]+)\s*(?:个)?小时(?:后|以后|之内|内)", s)
    if m_rel_h:
        n = _cn_to_int(m_rel_h.group(1))
        if n and 1 <= n <= 72:
            dt = ref + timedelta(hours=n)
            return {"due_at": dt.timestamp(), "due_label": _format_due_label(dt, ref), "due_source": "extracted"}
    m_rel_m = re.search(r"(\d+|[一二两三四五六七八九十]+)\s*分钟(?:后|以后|之内|内)", s)
    if m_rel_m:
        n = _cn_to_int(m_rel_m.group(1))
        if n and 1 <= n <= 180:
            dt = ref + timedelta(minutes=n)
            return {"due_at": dt.timestamp(), "due_label": _format_due_label(dt, ref), "due_source": "extracted"}

    # 2. Extract date anchor (day_offset or explicit month/day)
    target_date = None
    has_day = False
    period_hint = ""

    m_ymd = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", s)
    if m_ymd:
        yr = int(m_ymd.group(1)) if m_ymd.group(1) else ref.year
        mo, dy = int(m_ymd.group(2)), int(m_ymd.group(3))
        try:
            cand = datetime(yr, mo, dy).date()
            if not m_ymd.group(1) and cand < ref.date() - timedelta(days=1):
                cand = datetime(yr + 1, mo, dy).date()
            target_date = cand
            has_day = True
        except ValueError:
            pass

    if not has_day:
        if "大后天" in s:
            target_date, has_day = ref.date() + timedelta(days=3), True
        elif "后天" in s:
            target_date, has_day = ref.date() + timedelta(days=2), True
        elif any(k in s for k in ("明天", "明早", "明晚", "明日")):
            target_date, has_day = ref.date() + timedelta(days=1), True
            if "明早" in s:
                period_hint = "早上"
            elif "明晚" in s:
                period_hint = "晚上"
        elif any(k in s for k in ("今天", "今晚", "今早", "今日", "今下午")):
            target_date, has_day = ref.date(), True
            if "今早" in s:
                period_hint = "早上"
            elif "今晚" in s:
                period_hint = "晚上"
            elif "今下午" in s:
                period_hint = "下午"

    if not has_day:
        m_wk = re.search(r"(下下|下|本|这)?(?:周|星期|礼拜)([一二三四五六日天末])", s)
        if m_wk:
            prefix, wch = m_wk.group(1) or "", m_wk.group(2)
            wmap = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "末": 5}
            wd = wmap[wch]
            cur_wd = ref.weekday()
            if prefix == "下":
                days = (7 - cur_wd) + wd
            elif prefix == "下下":
                days = (14 - cur_wd) + wd
            elif prefix in ("本", "这"):
                days = wd - cur_wd
                if days < 0:
                    days += 7
            else:
                days = (wd - cur_wd) % 7
                if days == 0 and ref.hour >= 18:
                    days = 7
            target_date, has_day = ref.date() + timedelta(days=days), True

    # 3. Extract time of day
    hour: Optional[int] = None
    minute: int = 0
    has_clock = False
    m_per = re.search(r"(凌晨|早上|早晨|清晨|上午|中午|下午|傍晚|晚上|夜里|今晚|明晚|今早|明早)", s)
    if m_per:
        period_hint = m_per.group(1)

    m_hm = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", s)
    if m_hm:
        h, mn = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            hour, minute, has_clock = h, mn, True
    if not has_clock:
        m_cn_t = re.search(r"(\d{1,2}|[一二两三四五六七八九十]+)\s*[点时](?:(半)|(\d{1,2}|[一二两三四五六七八九十]+)分?)?", s)
        if m_cn_t:
            h = _cn_to_int(m_cn_t.group(1))
            if h is not None and 0 <= h <= 23:
                hour = h
                if m_cn_t.group(2) == "半":
                    minute = 30
                elif m_cn_t.group(3):
                    mn = _cn_to_int(m_cn_t.group(3))
                    if mn is not None and 0 <= mn <= 59:
                        minute = mn
                has_clock = True

    if not has_day and not has_clock and not period_hint:
        return None

    if has_clock and hour is not None:
        if period_hint in ("下午", "傍晚", "晚上", "夜里", "今晚", "明晚") and 1 <= hour <= 11:
            hour += 12
        elif period_hint == "中午" and 1 <= hour <= 3:
            hour += 12
    else:
        # Period-only or day-only default clock
        if period_hint in ("晚上", "今晚", "明晚", "夜里"):
            hour, minute = 20, 0
        elif period_hint == "傍晚":
            hour, minute = 17, 30
        elif period_hint == "下午":
            hour, minute = 14, 0
        elif period_hint == "中午":
            hour, minute = 12, 0
        else:
            hour, minute = 9, 0

    d = target_date if target_date is not None else ref.date()
    dt = datetime(d.year, d.month, d.day, hour, minute, 0)
    # If only clock/period was given (no explicit date) and it already passed today, move to tomorrow
    if not has_day and dt <= ref + timedelta(minutes=2):
        dt += timedelta(days=1)
    # If "今天" with no clock and 09:00 already passed, remind 1h after ref (capped at 21:00)
    if has_day and not has_clock and not period_hint and d == ref.date() and dt <= ref:
        cand = ref + timedelta(hours=1)
        dt = cand.replace(second=0, microsecond=0) if cand.hour < 21 else datetime(d.year, d.month, d.day, 21, 0, 0)
    # If explicit clock has "前" (e.g. "下午5点前"), remind 1 hour earlier when still in the future
    if has_clock and re.search(r"(?:\d{1,2}:\d{2}|[点时](?:半|\d{1,2}分?)?)\s*(?:前|之前|以前)", s):
        earlier = dt - timedelta(hours=1)
        if earlier > ref + timedelta(minutes=5):
            dt = earlier
    return {"due_at": dt.timestamp(), "due_label": _format_due_label(dt, ref), "due_source": "extracted"}


def fallback_due_ts(now_ts: Optional[float] = None) -> dict:
    """Smart fallback reminder time when a todo has no explicit time (or its time already passed):
    - Daytime (07:00 - 20:30): 1 hour later (rounded up to 5-min boundary)
    - Late night (20:30 - 07:00): next 09:00 (avoids waking user at night)
    """
    now = datetime.fromtimestamp(now_ts if now_ts is not None else _now())
    mins_today = now.hour * 60 + now.minute
    if 7 * 60 <= mins_today < 20 * 60 + 30:
        dt = now + timedelta(hours=1)
        rem = dt.minute % 5
        if rem:
            dt += timedelta(minutes=5 - rem)
        dt = dt.replace(second=0, microsecond=0)
        return {"due_at": dt.timestamp(), "due_label": f"1小时后 ({dt.strftime('%H:%M')})", "due_source": "fallback"}
    if mins_today < 7 * 60:
        dt = now.replace(hour=9, minute=0, second=0, microsecond=0)
        return {"due_at": dt.timestamp(), "due_label": "今早 09:00", "due_source": "fallback"}
    tom = now.date() + timedelta(days=1)
    dt = datetime(tom.year, tom.month, tom.day, 9, 0, 0)
    return {"due_at": dt.timestamp(), "due_label": "明早 09:00", "due_source": "fallback"}


def build_todo_items(todos: list[str], stored_dues: Optional[dict], recorded_at: float,
                     now_ts: Optional[float] = None) -> list[dict]:
    """Enrich string todos with smart-extracted due timestamps + automatic daytime/nighttime fallback."""
    now_v = now_ts if now_ts is not None else _now()
    ref_v = recorded_at if recorded_at and recorded_at > 0 else now_v
    ref_dt = datetime.fromtimestamp(now_v)
    dues = stored_dues if isinstance(stored_dues, dict) else {}
    out: list[dict] = []
    for raw in todos or []:
        text = str(raw or "").strip()
        if not text:
            continue
        info = dues.get(text) if isinstance(dues.get(text), dict) else None
        due_at = float(info.get("due_at") or 0) if info else 0.0
        due_label = str(info.get("due_label") or "").strip() if info else ""
        if due_at <= 0:
            parsed = parse_chinese_due(text, ref_v)
            if parsed:
                due_at = float(parsed["due_at"])
                due_label = parsed["due_label"]
        if due_at > now_v - 300:
            if not due_label:
                due_label = _format_due_label(datetime.fromtimestamp(due_at), ref_dt)
            out.append({"text": text, "due_at": due_at, "due_source": "extracted", "due_label": due_label})
        else:
            fb = fallback_due_ts(now_v)
            out.append({"text": text, **fb})
    return out


def _clean_ab_labels(s: str, other_name: str = "对方", me_speaker: str = "A") -> str:
    """Replace any leftover 说话人A / 说话人B or standalone speaker A / B in Chinese summary/todos with 我 / other_name."""
    if not s:
        return ""
    other = (other_name or "").strip() or "对方"
    me_let = "B" if str(me_speaker or "").strip().upper() == "B" else "A"
    other_let = "A" if me_let == "B" else "B"
    # 1. Explicit 说话人A / 说话人B / Speaker A / Speaker B (use ASCII boundary, since Unicode \b treats CJK as \w)
    s = re.sub(rf"(?:说话人|发言人|Speaker)\s*{me_let}(?![A-Za-z0-9_])", "我", s, flags=re.I)
    s = re.sub(rf"(?:说话人|发言人|Speaker)\s*{other_let}(?![A-Za-z0-9_])", other, s, flags=re.I)
    # 2. Standalone uppercase A / B used as speaker labels in Chinese prose (avoid A4, B超, AB型, API, AI, A级)
    # Match A or B when not part of an English word/number/medical term and adjacent to Chinese/punctuation/boundary
    s = re.sub(rf"(?<![A-Za-z0-9_]){me_let}(?![A-Za-z0-9_超型级类座栋楼区号])", "我", s)
    s = re.sub(rf"(?<![A-Za-z0-9_]){other_let}(?![A-Za-z0-9_超型级类座栋楼区号])", other, s)
    return s


def _is_good_llm_counterpart(val: str) -> bool:
    """Only accept an LLM-inferred counterpart when it looks like a single person, not a list of mentioned people."""
    v = (val or "").strip()
    if not v or len(v) > 24:
        return False
    if _is_generic_counterpart(v):
        return False
    if "、" in v or "，" in v or "," in v or "…" in v or "..." in v:
        return False
    return True


_LINE_TS_RE = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)?")


def parse_dialogue(transcript: str, counterpart: str = "", me_speaker: str = "A") -> list[dict]:
    """Parse a call transcript into chat-bubble turns: [{role: 'me'|'other'|'unknown', speaker, text}]."""
    raw = (transcript or "").strip()
    if not raw:
        return []
    other = (counterpart or "").strip() or "对方"
    me_let = "B" if str(me_speaker or "").strip().upper() == "B" else "A"
    turns: list[dict] = []
    for line in raw.splitlines():
        ln = line.strip()
        if not ln:
            continue
        ln_body = _LINE_TS_RE.sub("", ln)
        m = re.match(r"^([^：:\n]{1,28})[：:]\s*(.*)$", ln_body)
        role = ""
        body = ln_body
        if m:
            lbl = m.group(1).strip()
            rest = m.group(2).strip()
            low = lbl.lower()
            if lbl in ("我", "本机", "机主") or low in ("me", "self", "local", "mic"):
                role, body = "me", rest
            elif lbl in ("对方", "来电者", "对方（可能）") or (counterpart and lbl == counterpart) or low in ("other", "remote", "peer", "speaker"):
                role, body = "other", rest
            elif re.fullmatch(r"(?:说话人|发言人|speaker)?\s*a", low):
                role, body = ("me" if me_let == "A" else "other"), rest
            elif re.fullmatch(r"(?:说话人|发言人|speaker)?\s*b", low):
                role, body = ("me" if me_let == "B" else "other"), rest
            elif re.fullmatch(r"(?:说话人|发言人|speaker)?\s*[c-z0-9]", low):
                role, body = "other", rest
        if role:
            if not body:
                continue
            speaker = "我" if role == "me" else other
            if turns and turns[-1]["role"] == role:
                turns[-1]["text"] += "\n" + body
            else:
                turns.append({"role": role, "speaker": speaker, "text": body})
        else:
            if turns and turns[-1]["role"] == "unknown":
                turns[-1]["text"] += "\n" + ln
            else:
                turns.append({"role": "unknown", "speaker": "", "text": ln})
    return turns


def _swap_speaker_prose(s: str, other_label: str) -> str:
    """Safely swap 「我」 and counterpart/「对方」 in Chinese summary/todos without breaking 「我们」."""
    if not s:
        return ""
    other = (other_label or "").strip() or "对方"
    # Protect 我们 first
    out = s.replace("我们", "\x00WE\x00")
    out = out.replace("我", "\x00ME\x00")
    if other != "对方":
        out = out.replace(other, "我")
    out = out.replace("对方", "我")
    out = out.replace("\x00ME\x00", other)
    out = out.replace("\x00WE\x00", "我们")
    return out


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
    for k in ("name", "counterpart", "contact", "remark", "display_name", "number", "address", "handle", "wxid"):
        v = str(meta.get(k) or "").strip()
        if not v or _is_generic_counterpart(v):
            continue
        # Never pick a raw wxid_... when a human display name is available in another key
        if v.lower().startswith(("wxid_", "gh_")) or v.lower().endswith(("@chatroom", "@openim")):
            if not out["counterpart"]:
                out["counterpart"] = v[:80]
            continue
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
    hmode = str(s.get("history_mode") or "all").strip()
    hcut = float(s.get("history_cutoff_ts") or 0)
    hdays = int(s.get("history_archive_days") or 0)
    return {
        "segment_seconds": max(20, min(seg, WAV_SEG_MAX)),
        "history_mode": hmode,
        "history_cutoff_ts": hcut,
        "history_archive_days": hdays,
    }


def history_cutoff_ts(store, now: Optional[float] = None) -> float:
    """Timestamp before which recordings are archive-only (upload to Google Drive + verify + delete from phone,
    skipping ASR transcription and LLM summary). Returns 0 when disabled (all recordings transcribed)."""
    cfg = settings(store)
    m = cfg["history_mode"]
    if m == "from_now" and cfg["history_cutoff_ts"] > 0:
        return cfg["history_cutoff_ts"]
    if m == "days" and cfg["history_archive_days"] > 0:
        return (now if now is not None else _now()) - cfg["history_archive_days"] * 86400
    return 0.0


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
    def chat_body(model: str, b64_uri: str, fmt: str, variant: str = "full", prompt: str = "") -> dict:
        content: list = [{"type": "input_audio", "input_audio": {"data": b64_uri, "format": fmt}}]
        asr = "asr" in model.lower()
        if not asr:   # an omni / audio-in chat model needs to be told what to do
            content.append({"type": "text", "text": prompt or TRANSCRIBE_PROMPT})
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

    async def _chat(self, ep: dict, data: bytes, fmt: str, trace: Optional[list] = None, prompt: str = "") -> str:
        """chat/completions with the remembered request variant first; on 400 / 422 / 500 the leaner variants
        (no reasoning_effort / stream_options, then stream=false). The one that answered is remembered."""
        b64 = base64.b64encode(data).decode()
        if len(b64) >= MAX_B64:
            raise StepFail("音频分段超过接口 10 MB 上限（请调小切段时长）")
        uri = f"data:{OMNI_FORMATS.get(fmt, f'audio/{fmt}')};base64,{b64}"
        last: Optional[AsrHTTPError] = None
        for variant in self.variant_order(ep):
            try:
                text = await self._chat_once(ep, self.chat_body(ep["model"], uri, fmt, variant, prompt), variant)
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

    async def _one(self, ep: dict, data: bytes, fmt: str, prompt: str = "") -> str:
        """One piece with one more go on 502 / 503 / 504 / 429 / a dropped connection (4xx will not change)."""
        last: Optional[Exception] = None
        for _ in range(2):
            try:
                return await (self._whisper(ep, data, fmt) if self._is_whisper(ep) else self._chat(ep, data, fmt, None, prompt))
            except AsrHTTPError as e:
                last = e
                if e.status in ASR_RETRY_STATUS or (400 <= e.status < 500 and e.status != 429):
                    break
            except (StepFail, httpx.HTTPError) as e:
                last = e
        raise StepFail(str(last) if isinstance(last, (StepFail, AsrHTTPError)) else f"转写请求失败：{type(last).__name__}")

    async def channel(self, path: str, lv: Optional[dict] = None) -> list[dict]:
        """v4.0.27 分声道: ONE side of a call (one person, 16 kHz mono wav) -> [{start, end, text, unit: s}]. The side is
        cut at its pauses (ffmpeg silencedetect) into utterances, each sent with the one-speaker prompt (3 at a time);
        the utterance's start is the sentence time the two sides are merged by."""
        from . import callrec_split as SP
        ep = self.endpoint()
        if not ep["key"]:
            raise StepFail("没有配置模型密钥，无法转写")
        lv = lv or await SP.levels(path)
        utts = SP.utterances(lv.get("regions") or [], float(lv.get("duration") or 0))
        if not utts:
            return []
        work = tempfile.mkdtemp(prefix="aiw-callrec-utt-")
        sem = asyncio.Semaphore(int(os.environ.get("AIW_CALLREC_UTT_PARALLEL", "3")))

        async def one(i: int, s: float, e: float) -> dict:
            f = SP.cut_wav(path, os.path.join(work, f"u{i:04d}.wav"), s, e)
            with open(f, "rb") as fh:
                data = fh.read()
            async with sem:
                t = await self._one(ep, data, "wav", SP.ONE_SPEAKER_PROMPT)
            return {"start": s, "end": e, "text": t.strip(), "unit": "s"}
        try:
            rows = await asyncio.gather(*(one(i, s, e) for i, (s, e) in enumerate(utts)))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return [r for r in rows if r["text"]]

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


# ------------------------------------------------------------------------------------------------ v4.0.27 local ASR
# 「云电脑本地（FunASR）」: the recording is transcribed on the user's InstaBox cloud machine (4 vCPU / 8 GiB, no GPU) by
# FunASR paraformer-zh + fsmn-vad + ct-punc + cam++ (deploy/vm/asr-setup.sh + asr-server.py, one resident process on
# 127.0.0.1 there). The API wakes the machine, holds an activity lease, uploads the file into ~/workspace/.aiw-callrec/
# (vm-agent files.upload, 300 s per piece), submits it, polls, reads the JSON back (vm-agent files.read) and removes
# every file of the job on the machine whatever happened. Commands go through the InstaBox exec API. Failure = the
# usual per-md5 back-off and the phone keeps the recording; no fallback to the omni model unless 设置 says so.
LOCAL_ENGINE = "FunASR paraformer-zh + fsmn-vad + ct-punc + cam++"
LOCAL_LABEL = "云电脑本地（FunASR）"
VM_SCRIPTS = Path(__file__).resolve().parents[3] / "deploy" / "vm"
REMOTE_CFG = "$HOME/.config/aiw"
REMOTE_SETUP = f"{REMOTE_CFG}/asr-setup.sh"
JOBS_REL = ".aiw-callrec"                      # under the vm-agent files root (~/workspace)
LOCAL_STATE_KEY = "callrec_local_state"        # {machine id: {state, detail, info, at}} - the last status seen
MODES = ("local", "omni")
LOCAL_POLL = float(os.environ.get("AIW_CALLREC_LOCAL_POLL", "3"))
LOCAL_TIMEOUT = float(os.environ.get("AIW_CALLREC_LOCAL_TIMEOUT", "3600"))      # one recording, end to end
LOCAL_LOAD_MAX = float(os.environ.get("AIW_CALLREC_LOCAL_LOAD_MAX", "600"))     # models loading (first use / after idle)
INSTALL_WATCH = float(os.environ.get("AIW_CALLREC_INSTALL_WATCH", "4500"))      # how long the API keeps the lease for an install


def speaker_label(i: int) -> str:
    return "说话人" + (chr(ord("A") + i) if 0 <= i < 26 else str(i + 1))


def format_speakers(sentences: Any, text: str = "") -> str:
    """FunASR sentence_info [{spk, text, start, end}] -> 「说话人A：…」lines. Speakers are lettered in the order they
    first speak (spk 1 talking first = 说话人A); consecutive sentences of one speaker are joined into one line. No
    sentences (cam++ off / failed) -> the plain text."""
    rows = [s for s in (sentences or []) if isinstance(s, dict) and str(s.get("text") or "").strip()]
    if not rows:
        return str(text or "").strip()
    letters: dict = {}
    lines: list[list] = []
    for s in sorted(rows, key=lambda r: float(r.get("start") or 0)):
        spk = s.get("spk")
        spk = -1 if spk is None else spk
        if spk not in letters:
            letters[spk] = speaker_label(len(letters))
        t = str(s["text"]).strip()
        if lines and lines[-1][0] == letters[spk]:
            lines[-1][1] += t
        else:
            lines.append([letters[spk], t])
    return "\n".join(f"{who}：{t}" for who, t in lines)


def parse_local_result(raw: Any) -> dict:
    """The asr-server job JSON -> {text (with speaker labels), duration_s, elapsed_s, speakers}. Raises StepFail."""
    try:
        j = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        raise StepFail("云电脑返回的转写结果不是 JSON")
    if not isinstance(j, dict):
        raise StepFail("云电脑返回的转写结果格式不对")
    if j.get("ok") is False or j.get("error"):
        raise StepFail(f"云电脑本地转写失败：{scrub(str(j.get('error') or '未知错误'))}")
    sents = j.get("sentences") or []
    return {"text": format_speakers(sents, j.get("text") or ""), "duration_s": float(j.get("duration_s") or 0),
            "sentences": [x for x in sents if isinstance(x, dict)], "raw": str(j.get("text") or ""),
            "elapsed_s": float(j.get("elapsed_s") or 0),
            "speakers": len({s.get("spk") for s in sents if isinstance(s, dict)})}


def _last_json(out: str) -> dict:
    for ln in reversed((out or "").strip().splitlines()):
        ln = ln.strip()
        if ln.startswith("{"):
            with contextlib.suppress(ValueError):
                v = json.loads(ln)
                if isinstance(v, dict):
                    return v
    return {}


def status_line(line: str) -> dict:
    """asr-setup.sh status -> {state: ready|installing|failed|none, detail}."""
    line = (line or "").strip().splitlines()[0] if (line or "").strip() else "NONE"
    head, _, rest = line.partition(" ")
    state = {"READY": "ready", "INSTALLING": "installing", "FAILED": "failed", "NONE": "none",
             "NEEDS_SUDO": "failed"}.get(head.upper(), "none")
    return {"state": state, "detail": rest.strip()[:300]}


def local_settings(store) -> dict:
    s = store.kv_get(SETTINGS_KEY, {}) or {}
    mode = s.get("asr_mode") if s.get("asr_mode") in MODES else ""
    return {"asr_mode": mode, "local_machine": str(s.get("local_machine") or ""),
            "local_fallback_omni": bool(s.get("local_fallback_omni"))}


class CloudChannel:
    """The ways AIW reaches a cloud machine, behind one small surface (tests swap in a fake):
    machines / wake / hold (cloud.py CloudManager), exec (InstaBox exec API), push / read (vm-agent files.*)."""

    def __init__(self, cloud, sessions):
        self.cloud, self.sessions = cloud, sessions

    def machines(self) -> list[dict]:
        out = []
        for e in self.cloud.list():
            if (e.get("provider") or "instabox") != "instabox":
                continue
            out.append({"id": e["id"], "name": e.get("name") or e["id"], "status": e.get("status") or "",
                        "ready": e.get("status") == "ready"})
        return out

    async def running(self, mid: str) -> bool:
        with contextlib.suppress(Exception):
            return str((await self.cloud.state(mid)).get("state") or "").lower() == "running"
        return False

    async def wake(self, mid: str):
        await self.cloud.wake(mid)

    def hold(self, mid: str, why: str = "callrec"):
        return self.cloud.hold(mid, why)

    async def exec(self, mid: str, cmd: str, timeout: int = 60, stdin: Optional[str] = None) -> dict:
        e = self.cloud.entry(mid) or {}
        return await self.cloud.client(mid).exec(e.get("remote_id"), cmd, timeout, stdin=stdin)

    async def push(self, mid: str, local: str, rel: str) -> int:
        from .uploads import push_to_vm
        return await push_to_vm(self.sessions.computer(mid), local, rel, timeout=300)

    async def read(self, mid: str, rel: str) -> str:
        r = await self.sessions.computer(mid).execute("files.read", {"path": rel}, observe=False, timeout=120)
        if not r.success:
            raise StepFail(f"从云电脑取回转写结果失败：{scrub(str(r.error or ''))}")
        return str((r.result or {}).get("content") or "")


class LocalTranscriber:
    """Speech -> text on the cloud machine (see the block comment above). __call__(path) like Transcriber."""

    def __init__(self, store, chan: Optional[CloudChannel]):
        self.store, self.chan = store, chan
        self._synced: set = set()
        self._watch: dict[str, asyncio.Task] = {}

    # -------------------------------------------------------------- machines + status
    def machines(self) -> list[dict]:
        if self.chan is None:
            return []
        with contextlib.suppress(Exception):
            return self.chan.machines()
        return []

    def available(self) -> bool:
        return any(m["ready"] for m in self.machines())

    def machine(self, want: str = "") -> Optional[str]:
        """The machine to use: the one picked in 设置 when it is set up, else the first ready InstaBox machine."""
        ms = [m for m in self.machines() if m["ready"]]
        want = want or local_settings(self.store)["local_machine"]
        for m in ms:
            if m["id"] == want:
                return m["id"]
        return ms[0]["id"] if ms else None

    def machine_name(self, mid: Optional[str]) -> str:
        for m in self.machines():
            if m["id"] == mid:
                return m["name"]
        return mid or ""

    def cached(self, mid: Optional[str]) -> dict:
        allv = self.store.kv_get(LOCAL_STATE_KEY, {}) or {}
        return dict(allv.get(mid or "", {}) or {"state": "unknown", "detail": ""})

    def _cache(self, mid: str, **st) -> dict:
        allv = self.store.kv_get(LOCAL_STATE_KEY, {}) or {}
        cur = {**(allv.get(mid) or {}), **st, "at": _now()}
        allv[mid] = cur
        self.store.kv_set(LOCAL_STATE_KEY, allv)
        return cur

    async def _run(self, mid: str, args: str, timeout: int = 60) -> str:
        r = await self.chan.exec(mid, f"bash {REMOTE_SETUP} {args}", timeout)
        return str((r or {}).get("stdout") or "")

    async def sync(self, mid: str, force: bool = False):
        """Copy asr-setup.sh + asr-server.py of THIS API version to ~/.config/aiw on the machine (once per process)."""
        if mid in self._synced and not force:
            return
        for name in ("asr-setup.sh", "asr-server.py"):
            body = (VM_SCRIPTS / name).read_text()
            await self.chan.exec(mid, f"mkdir -p {REMOTE_CFG} && cat > {REMOTE_CFG}/{name}.new && "
                                      f"mv -f {REMOTE_CFG}/{name}.new {REMOTE_CFG}/{name} && chmod +x {REMOTE_CFG}/{name}",
                                 60, stdin=body)
        self._synced.add(mid)

    async def remote_status(self, mid: str) -> dict:
        out = await self._run(mid, "info", 60)
        info = _last_json(out)
        st = status_line(str(info.get("status") or "") if info else out)
        keep = {k: info.get(k) for k in ("free_gb", "mem_gb", "models_mb", "venv_mb", "selftest", "ver") if k in info}
        srv = info.get("server") if isinstance(info.get("server"), dict) else None
        if srv:
            keep["server"] = {k: srv.get(k) for k in ("state", "busy", "rss_mb", "peak_rss_mb", "load_s")}
        return self._cache(mid, **st, info=keep)

    async def status(self, mid: Optional[str] = None, refresh: bool = False, wake: bool = False) -> dict:
        mid = mid or self.machine()
        base = {"machine": mid or "", "machine_name": self.machine_name(mid), "engine": LOCAL_ENGINE}
        if not mid or self.chan is None:
            return {**base, "state": "no_machine", "detail": "没有可用的 InstaBox 云电脑（设置 › 电脑 › 添加云电脑）"}
        watching = mid in self._watch and not self._watch[mid].done()
        if refresh and not watching:
            try:
                if wake:
                    await self.chan.wake(mid)
                if wake or await self.chan.running(mid):
                    await self.sync(mid)
                    await self.remote_status(mid)
                else:
                    return {**base, **self.cached(mid), "asleep": True}
            except Exception as e:  # noqa: BLE001
                return {**base, **self.cached(mid), "error": f"读取云电脑状态失败：{scrub(str(e))}"}
        return {**base, **self.cached(mid), "watching": watching}

    # -------------------------------------------------------------- install
    def start_install(self, mid: Optional[str] = None, update: bool = False) -> dict:
        mid = mid or self.machine()
        if not mid or self.chan is None:
            return {"state": "no_machine", "detail": "没有可用的 InstaBox 云电脑"}
        t = self._watch.get(mid)
        if t is None or t.done():
            self._cache(mid, state="installing", detail="唤醒云电脑…", error="")
            self._watch[mid] = asyncio.get_running_loop().create_task(self._install(mid, update))
        return {"machine": mid, **self.cached(mid)}

    async def _install(self, mid: str, update: bool):
        """Wake, copy the scripts, start asr-setup.sh install in the background, and keep the machine awake (lease)
        while it runs, reading its status every 20 s until READY / FAILED (or INSTALL_WATCH seconds)."""
        try:
            await self.chan.wake(mid)
            async with self.chan.hold(mid, "asr-install"):
                await self.sync(mid, force=True)
                out = await self._run(mid, "install --update" if update else "install", 60)
                self._cache(mid, **status_line(out))
                end = time.monotonic() + INSTALL_WATCH
                while time.monotonic() < end:
                    st = await self.remote_status(mid)
                    if st["state"] in ("ready", "failed"):
                        log.info("callrec local asr install on %s: %s", mid, st["state"])
                        return
                    await asyncio.sleep(float(os.environ.get("AIW_CALLREC_INSTALL_POLL", "20")))
                self._cache(mid, error="安装超过 75 分钟还没完成（云电脑上仍在继续，稍后点刷新状态）")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("callrec local asr install on %s: %s", mid, type(e).__name__)
            self._cache(mid, state="failed", detail=f"安装没能开始：{scrub(str(e))}")

    # -------------------------------------------------------------- transcription
    async def run_file(self, path: str, mid: Optional[str] = None, auto_install: bool = True,
                       speakers: Optional[int] = None) -> dict:
        """speakers None = the server default (2, cam++); -1 = v4.0.27 分声道: one person, no cam++, sentence times."""
        if self.chan is None:
            raise StepFail("本地转写不可用：服务器没有配置云电脑")
        mid = mid or self.machine()
        if not mid:
            raise StepFail("本地转写不可用：没有可用的 InstaBox 云电脑（设置 › 电脑 › 添加云电脑）")
        try:
            await self.chan.wake(mid)
        except Exception as e:  # noqa: BLE001
            raise StepFail(f"唤醒云电脑失败：{scrub(str(e))}")
        t0 = time.monotonic()
        async with self.chan.hold(mid, "callrec"):
            try:
                await self.sync(mid)
                st = await self.remote_status(mid)
            except StepFail:
                raise
            except Exception as e:  # noqa: BLE001
                raise StepFail(f"连不上云电脑：{scrub(str(e))}")
            if st["state"] != "ready":
                if st["state"] == "installing":
                    raise StepFail(f"云电脑本地转写正在安装（{st.get('detail') or '进行中'}），装好后自动重试")
                if st["state"] == "failed":
                    raise StepFail(f"云电脑本地转写安装失败：{st.get('detail') or '原因未知'}"
                                   "（设置 › 通话录音转文字 ›「安装/更新本地转写」重试）")
                if auto_install:
                    self.start_install(mid)
                    raise StepFail("云电脑上还没有安装本地转写，已开始自动安装（下载约 2.3 GB，10-30 分钟），装好后自动重试")
                raise StepFail("云电脑上还没有安装本地转写（设置 › 通话录音转文字 ›「安装/更新本地转写」）")
            job = "cr" + uuid.uuid4().hex[:12]
            rel = f"{JOBS_REL}/{job}.{ext_of(path) or 'wav'}"
            try:
                try:
                    await self.chan.push(mid, path, rel)
                except StepFail:
                    raise
                except Exception as e:  # noqa: BLE001 - PushError, a dropped WebSocket
                    raise StepFail(f"把录音传到云电脑失败：{scrub(str(e))}")
                spk = f" {int(speakers)}" if speakers is not None else ""
                sub = _last_json(await self._run(mid, f"submit \"$HOME/workspace/{rel}\" {job}{spk}", 60))
                if not sub.get("ok"):
                    raise StepFail(f"云电脑本地转写服务没有接收：{scrub(str(sub.get('error') or '没有响应'))}")
                loading_since: Optional[float] = None
                while True:
                    r = _last_json(await self._run(mid, f"result {job}", 30))
                    state = r.get("state") or "unknown"
                    if state == "done":
                        break
                    if state in ("error", "unknown"):
                        raise StepFail(f"云电脑本地转写失败：{scrub(str(r.get('error') or '任务丢失（服务重启了？）'))}")
                    now = time.monotonic()
                    if state == "loading":
                        loading_since = loading_since or now
                        if now - loading_since > LOCAL_LOAD_MAX:
                            raise StepFail(f"云电脑加载转写模型超过 {int(LOCAL_LOAD_MAX // 60)} 分钟（内存不足？）")
                    if now - t0 > LOCAL_TIMEOUT:
                        raise StepFail(f"云电脑本地转写超过 {int(LOCAL_TIMEOUT // 60)} 分钟没有完成")
                    await asyncio.sleep(LOCAL_POLL)
                res = parse_local_result(await self.chan.read(mid, f"{JOBS_REL}/{job}.json"))
            finally:   # the recording and the transcript JSON leave the machine whatever happened
                try:
                    await self._run(mid, f"clean {job}", 30)
                except Exception as e:  # noqa: BLE001
                    log.warning("callrec local asr: cleanup of job %s on %s failed: %s", job, mid, type(e).__name__)
        # ids, lengths and timings only - never the transcript or the audio
        log.info("callrec local asr: machine=%s job=%s audio=%.0fs asr=%.1fs total=%.1fs speakers=%d", mid, job,
                 res["duration_s"], res["elapsed_s"], time.monotonic() - t0, res["speakers"])
        return {**res, "machine": mid, "job": job, "total_s": round(time.monotonic() - t0, 2)}

    async def __call__(self, path: str) -> str:
        return (await self.run_file(path))["text"]

    async def channel(self, path: str, lv: Optional[dict] = None) -> list[dict]:
        """v4.0.27 分声道: one side (one person) -> FunASR sentences [{start, end (ms), text}] without cam++."""
        r = await self.run_file(path, speakers=-1)
        rows = [s for s in r.get("sentences") or [] if str(s.get("text") or "").strip()]
        if not rows and r.get("raw", "").strip():
            rows = [{"start": 0, "end": int(r.get("duration_s") or 0) * 1000, "text": r["raw"]}]
        return rows

    async def probe(self, seconds: float = 1.0) -> dict:
        """测试转写 for the local mode: 1 s of built-in silence, end to end (wake, upload, models, read back)."""
        mid = self.machine()
        out = {"ok": False, "mode": "local", "model": LOCAL_ENGINE, "provider": self.machine_name(mid), "host": mid or "",
               "status": 0, "code": "", "error": "", "variant": "local", "attempts": [], "ms": 0, "chars": 0}
        t0 = time.monotonic()
        fd, p = tempfile.mkstemp(prefix="aiw-asr-probe-", suffix=".wav")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(silence_wav(seconds))
            r = await self.run_file(p, mid, auto_install=False)
            out.update(ok=True, status=200, chars=len(r["text"]), asr_s=r["elapsed_s"], machine=r["machine"])
        except StepFail as e:
            out["error"] = str(e)
        except Exception as e:  # noqa: BLE001
            out["error"] = f"本地转写测试失败：{type(e).__name__}"
        finally:
            with contextlib.suppress(OSError):
                os.remove(p)
        out["ms"] = int((time.monotonic() - t0) * 1000)
        return out


class AsrRouter:
    """Which transcription a recording gets: 设置 › 通话录音转文字 › 转写方式 (asr_mode local | omni). Not set = local when
    an InstaBox cloud machine is set up, else omni. local_fallback_omni (off by default) lets a failed local run go
    to the omni model; otherwise a failure is a failure (back-off, the phone keeps the file)."""

    def __init__(self, store, omni, local: LocalTranscriber, secrets=None):
        self.store, self.omni, self.local, self.secrets = store, omni, local, secrets

    def mode(self) -> str:
        m = local_settings(self.store)["asr_mode"]
        if m:
            return m
        return "local" if self.local.available() else "omni"

    def endpoint(self) -> dict:
        if self.mode() == "local":
            mid = self.local.machine()
            return {"model": LOCAL_ENGINE, "field": LOCAL_LABEL, "provider": self.local.machine_name(mid), "mode": "local"}
        ep = self.omni.endpoint() if hasattr(self.omni, "endpoint") else {}
        return {**ep, "mode": "omni"}

    async def __call__(self, path: str) -> str:
        if self.mode() != "local":
            return await self.omni(path)
        try:
            return await self.local(path)
        except StepFail as e:
            if not local_settings(self.store)["local_fallback_omni"]:
                raise
            log.info("callrec: local transcription failed, falling back to omni (设置 allows it)")
            try:
                return await self.omni(path)
            except (StepFail, AsrHTTPError) as e2:
                raise StepFail(f"{e}；回退到 omni 也失败：{e2}")

    async def _omni_channel(self, path: str, lv: Optional[dict]) -> list[dict]:
        if hasattr(self.omni, "channel"):
            return await self.omni.channel(path, lv)
        text = await self.omni(path)   # a transcriber without timestamps: the side as one sentence
        start = (lv or {}).get("regions", [[0.0]])[0][0] if (lv or {}).get("regions") else 0.0
        return [{"start": start, "end": (lv or {}).get("duration") or start, "text": text, "unit": "s"}]

    async def channel(self, path: str, lv: Optional[dict] = None) -> list[dict]:
        """v4.0.27 分声道: one side of the call, through the 转写方式 in use (local: FunASR without cam++)."""
        if self.mode() != "local":
            return await self._omni_channel(path, lv)
        try:
            return await self.local.channel(path, lv)
        except StepFail as e:
            if not local_settings(self.store)["local_fallback_omni"]:
                raise
            log.info("callrec: local transcription of one side failed, falling back to omni (设置 allows it)")
            try:
                return await self._omni_channel(path, lv)
            except (StepFail, AsrHTTPError) as e2:
                raise StepFail(f"{e}；回退到 omni 也失败：{e2}")

    async def probe(self, mode: str = "") -> dict:
        m = mode if mode in MODES else self.mode()
        if m == "local":
            return await self.local.probe()
        r = await (self.omni.probe() if hasattr(self.omni, "probe") else Transcriber(self.store, self.secrets).probe())
        return {**r, "mode": "omni"}


# ------------------------------------------------------------------------------------------------ summary
async def summarize(llm, transcript: str, meta: dict) -> dict:
    if llm is None:
        raise StepFail("没有可用的摘要模型")
    m = llm() if callable(llm) and not hasattr(llm, "complete") else llm
    t = transcript if len(transcript) <= 24000 else transcript[:16000] + "\n……（中间省略）……\n" + transcript[-8000:]
    known_cp = str(meta.get("counterpart") or "").strip()
    if _is_generic_counterpart(known_cp):
        known_cp = ""
    rec_ts = float(meta.get("recorded_at") or 0) or _now()
    rec_dt = datetime.fromtimestamp(rec_ts)
    rec_str = f"{rec_dt.strftime('%Y-%m-%d %H:%M')}（{_CN_WEEKDAYS[rec_dt.weekday()]}）"
    user = json.dumps({"对方": known_cp or "未知", "App": meta.get("app") or "",
                       "方向": meta.get("direction") or "", "通话时间": rec_str, "转写": t}, ensure_ascii=False)
    try:
        raw = await asyncio.wait_for(m.complete(SUMMARY_SYSTEM, user, 1400), 180)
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
    llm_cp = str(j.get("counterpart") or "").strip()[:60]
    if not _is_good_llm_counterpart(llm_cp):
        llm_cp = ""
    me_speaker = str(j.get("me_speaker") or "").strip().upper()
    if me_speaker not in ("A", "B"):
        me_speaker = ""
    other_label = known_cp or llm_cp or "对方"
    summary = _clean_ab_labels(str(j.get("summary") or "").strip(), other_label, me_speaker or "A").strip()
    if not summary:
        raise StepFail("摘要为空")

    todos: list[str] = []
    todo_dues: dict[str, dict] = {}
    for x in (j.get("todos") or []):
        if isinstance(x, dict):
            txt = _clean_ab_labels(str(x.get("text") or x.get("title") or "").strip(), other_label, me_speaker or "A").strip()[:200]
            if not txt:
                continue
            todos.append(txt)
            ts = parse_iso_due(str(x.get("due") or ""))
            if ts:
                lbl = str(x.get("due_label") or x.get("label") or "").strip() or _format_due_label(datetime.fromtimestamp(ts), rec_dt)
                todo_dues[txt] = {"due_at": ts, "due_label": lbl, "due_source": "extracted"}
        else:
            txt = _clean_ab_labels(str(x).strip(), other_label, me_speaker or "A").strip()[:200]
            if txt:
                todos.append(txt)
    todos = todos[:20]

    for d in (j.get("todo_dues") or []):
        if not isinstance(d, dict):
            continue
        txt = _clean_ab_labels(str(d.get("text") or "").strip(), other_label, me_speaker or "A").strip()[:200]
        due_raw = str(d.get("due") or "").strip()
        ts = parse_iso_due(due_raw)
        if txt and ts:
            lbl = str(d.get("label") or d.get("due_label") or "").strip() or _format_due_label(datetime.fromtimestamp(ts), rec_dt)
            todo_dues[txt] = {"due_at": ts, "due_label": lbl, "due_source": "extracted"}

    # Deterministic Chinese time parser fills any remaining explicit times missed by LLM
    for txt in todos:
        if txt not in todo_dues:
            parsed = parse_chinese_due(txt, rec_ts)
            if parsed:
                todo_dues[txt] = parsed

    topic = _clean_ab_labels(str(j.get("topic") or "").strip(), other_label, me_speaker or "A").strip()[:40]
    return {"summary": summary[:4000], "todos": todos, "todo_dues": todo_dues, "counterpart": llm_cp,
            "topic": topic, "me_speaker": me_speaker}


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

    def _proxy(self) -> str:
        try:
            from .oauth import core as ocore
            return ocore.proxy_for(self.store, drive_connection(self.conns))
        except Exception:  # noqa: BLE001
            return ""

    def _http(self, timeout: float = 600) -> httpx.AsyncClient:
        kw: dict = {}
        p = self._proxy()
        if p and TRANSPORT is None:
            kw["proxy"] = p
        return httpx.AsyncClient(timeout=timeout, transport=TRANSPORT, follow_redirects=True, **kw)

    async def _req(self, method: str, url: str, **kw) -> httpx.Response:
        extra = kw.pop("headers", {}) or {}
        tok = await self.token()
        async with self._http(600) as c:
            r = await c.request(method, url, headers={**extra, "Authorization": f"Bearer {tok}"}, **kw)
            if r.status_code == 401:
                tok = await self.token(stale=tok)
                r = await c.request(method, url, headers={**extra, "Authorization": f"Bearer {tok}"}, **kw)
        return r

    async def list_files(self, limit: int = 100, q: str = "") -> list[dict]:
        """List audio recordings uploaded by aiw in Google Drive (newest first)."""
        limit = max(1, min(int(limit or 100), 200))
        query = "appProperties has { key='aiw' and value='callrec' } and trashed = false"
        if q and q.strip():
            esc = q.strip().replace("\\", "\\\\").replace("'", "\\'")
            query += f" and name contains '{esc}'"
        params = {
            "q": query,
            "fields": "files(id,name,mimeType,size,md5Checksum,createdTime,modifiedTime,webViewLink,parents)",
            "orderBy": "createdTime desc",
            "pageSize": str(limit),
            "spaces": "drive",
        }
        r = await self._req("GET", DRIVE_API + "/files", params=params)
        if r.status_code >= 400:
            raise StepFail(f"云盘列出录音失败（{r.status_code}）")
        files = r.json().get("files") or []
        # Map cached folder IDs back to readable names (e.g. aiw 通话录音/2026-12)
        fmap: dict[str, str] = {}
        cache = self.store.kv_get(FOLDERS_KEY, {}) or {}
        for ck, fid in cache.items():
            if not isinstance(fid, str):
                continue
            part = ck.split(":", 1)[-1].lstrip("/")
            if "/" in part:
                fmap[fid] = f"{ROOT_FOLDER}/{part.split('/', 1)[1]}"
            else:
                fmap[fid] = part
        out = []
        for f in files:
            parents = f.get("parents") or []
            folder = next((fmap[p] for p in parents if p in fmap), ROOT_FOLDER)
            out.append({
                "id": f.get("id") or "",
                "name": f.get("name") or "",
                "mime": f.get("mimeType") or MIME.get(ext_of(f.get("name") or ""), "audio/mp4"),
                "size": int(f.get("size") or 0),
                "md5": norm_md5(f.get("md5Checksum") or ""),
                "created_time": f.get("createdTime") or "",
                "modified_time": f.get("modifiedTime") or "",
                "web_link": f.get("webViewLink") or "",
                "folder": folder,
            })
        return out

    async def delete_file(self, fid: str, trash: bool = False) -> dict:
        """Delete a Drive recording permanently (default) or move to Drive Trash (trash=True)."""
        if trash:
            r = await self._req("PATCH", f"{DRIVE_API}/files/{quote(fid)}", json={"trashed": True}, params={"fields": "id,trashed"})
        else:
            r = await self._req("DELETE", f"{DRIVE_API}/files/{quote(fid)}")
        if r.status_code == 404:
            return {"ok": True, "already_deleted": True}
        if r.status_code >= 400:
            raise StepFail(f"云盘删除失败（{r.status_code}）")
        return {"ok": True, "trashed": bool(trash)}

    async def open_audio_stream(self, fid: str, range_header: str = ""):
        """Open an upstream streaming GET to Google Drive media (supports HTTP Range for seeking).
        Returns (status_code, headers_dict, async_iterator_closing_client)."""
        meta = await self.meta(fid)
        if not meta:
            return 404, {}, None
        name = meta.get("name") or f"{fid}.m4a"
        mime = MIME.get(ext_of(name), "audio/mp4")
        url = f"{DRIVE_API}/files/{quote(fid)}?alt=media"
        tok = await self.token()
        req_headers = {"Authorization": f"Bearer {tok}"}
        if range_header:
            req_headers["Range"] = range_header
        client = self._http(600)
        cm = client.stream("GET", url, headers=req_headers)
        resp = await cm.__aenter__()
        if resp.status_code == 401:
            await cm.__aexit__(None, None, None)
            tok = await self.token(stale=tok)
            req_headers["Authorization"] = f"Bearer {tok}"
            cm = client.stream("GET", url, headers=req_headers)
            resp = await cm.__aenter__()
        if resp.status_code >= 400:
            code = resp.status_code
            await cm.__aexit__(None, None, None)
            await client.aclose()
            return code, {}, None
        out_headers = {
            "Content-Type": mime,
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=300",
        }
        for hk in ("content-length", "content-range"):
            if resp.headers.get(hk):
                out_headers[hk.title()] = resp.headers[hk]
        out_headers["X-Aiw-File-Name"] = quote(name)
        status_code = resp.status_code

        async def _gen():
            try:
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk
            finally:
                with contextlib.suppress(Exception):
                    await cm.__aexit__(None, None, None)
                with contextlib.suppress(Exception):
                    await client.aclose()

        return status_code, out_headers, _gen()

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


SPLIT_HINT = ("在巨魔录音机 › 设置 › 后处理与输出（旧版叫「混音器与合并器」）里打开「保留通道」（正式版功能），录音会把麦克风（我）"
              "和扬声器（对方）分开保存；aiw 会分别转写两路，逐字稿标成「我：」「对方：」。没打开时仍按「说话人A/B」区分。")


# ------------------------------------------------------------------------------------------------ service
class CallRec:
    def __init__(self, store, secrets=None, conns=None, llm=None,
                 transcriber: Optional[Callable[[str], Awaitable[str]]] = None, drive: Optional[Drive] = None,
                 tmp_dir: Optional[str] = None, notifier=None):
        self.store, self.secrets, self.conns = store, secrets, conns
        self.llm = llm
        self.notifier = notifier
        self.transcribe = transcriber or Transcriber(store, secrets)
        self.local: LocalTranscriber = getattr(self.transcribe, "local", None) or LocalTranscriber(store, None)
        self.drive = drive or Drive(store, conns, secrets)
        self.tmp_dir = tmp_dir or os.environ.get("AIW_CALLREC_TMP") or os.path.join(tempfile.gettempdir(), "aiw-callrec")
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.running: dict[str, asyncio.Task] = {}
        self.sem = asyncio.Semaphore(int(os.environ.get("AIW_CALLREC_PARALLEL", "1")))
        store._x(SCHEMA)
        store._x("CREATE INDEX IF NOT EXISTS ix_callrec_time ON call_records(recorded_at)")
        for col in ("asr_fails INTEGER DEFAULT 0", "next_try_at REAL DEFAULT 0",   # v4.0.26 per-file back-off
                    "parts TEXT DEFAULT '[]'", "channels TEXT DEFAULT ''"):        # v4.0.27 分声道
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

    # -------------------------------------------------------------- v4.0.27 分声道: the recording's other files
    @staticmethod
    def parts_of(rec: Optional[dict]) -> list[dict]:
        with contextlib.suppress(ValueError, TypeError):
            v = json.loads((rec or {}).get("parts") or "[]")
            return [p for p in v if isinstance(p, dict) and norm_md5(p.get("md5"))] if isinstance(v, list) else []
        return []

    @staticmethod
    def clean_parts(parts: Any, primary_md5: str = "") -> list[dict]:
        """[{name, md5, size}] from the phone: audio names only, valid md5 + size, not the primary, at most 6."""
        out, seen = [], set()
        for p in parts if isinstance(parts, list) else []:
            if not isinstance(p, dict):
                continue
            md5, name = norm_md5(p.get("md5")), os.path.basename(str(p.get("name") or ""))[:120]
            try:
                size = int(p.get("size"))
            except (TypeError, ValueError):
                continue
            if not md5 or md5 == primary_md5 or md5 in seen or size < 0 or ext_of(name) not in AUDIO_EXT:
                continue
            seen.add(md5)
            out.append({"name": name, "md5": md5, "size": size})
        return out[:6]

    def merge_parts(self, rec: dict, parts: list[dict]) -> dict:
        """Add parts the phone now reports (a recording first seen without its channel files keeps them too)."""
        cur = self.parts_of(rec)
        have = {p["md5"] for p in cur}
        new = [dict(p, drive_ok=False) for p in parts if p["md5"] not in have]
        if not new:
            return rec
        cur += new
        from . import callrec_scan as SC
        roles = SC.assign_roles([p["name"] for p in cur])
        for p in cur:
            p["role"] = roles.get(p["name"], "")
        self._upd(rec["id"], parts=json.dumps(cur, ensure_ascii=False))
        return self.get(rec["id"])

    def set_part(self, rid: str, md5: str, **f):
        rec = self.get(rid)
        cur = self.parts_of(rec)
        for p in cur:
            if p["md5"] == md5:
                p.update(f)
        self._upd(rid, parts=json.dumps(cur, ensure_ascii=False))

    def ensure(self, md5: str, size: int, name: str, device_id: str = "", recorded_at: float = 0, duration: float = 0,
               meta: Optional[dict] = None, parts: Optional[list] = None) -> dict:
        rec = self.by_md5(md5)
        g = guess_meta(name, meta)
        if rec:
            if parts:
                rec = self.merge_parts(rec, parts)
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
            "parts": "[]", "channels": "", "updated_at": _now()}) if not parts else \
            self.merge_parts(self.ensure(md5, size, name, device_id, recorded_at, duration, meta), parts)

    @staticmethod
    def is_archive_only(rec: Optional[dict]) -> bool:
        if not rec:
            return False
        if (rec.get("status") or "") == "archived":
            return True
        with contextlib.suppress(ValueError, TypeError):
            m = json.loads(rec.get("meta") or "{}")
            return bool(isinstance(m, dict) and m.get("archive_only"))
        return False

    def should_archive_only(self, rec: Optional[dict]) -> bool:
        """True when this recording is older than the configured history cutoff -> archive to Drive & delete only."""
        if not rec:
            return False
        if self.is_archive_only(rec):
            return True
        if rec.get("transcript_ok") or rec.get("summary_ok"):
            return False
        cut = history_cutoff_ts(self.store)
        if cut <= 0:
            return False
        ra = float(rec.get("recorded_at") or 0)
        return ra > 0 and ra < cut

    @staticmethod
    def delete_ok(rec: Optional[dict]) -> bool:
        """THE rule for removing the recording from the phone: Drive copy's size and md5 equal the phone file's (and
        every channel part matches), AND either it is an archive-only historical recording OR transcript + summary are saved."""
        if not rec:
            return False
        drive_verified = bool(rec.get("drive_ok")) and bool(rec.get("drive_file_id")) \
            and int(rec.get("drive_size") or -1) == int(rec.get("size") or -2) \
            and norm_md5(rec.get("drive_md5")) != "" and norm_md5(rec.get("drive_md5")) == norm_md5(rec.get("md5")) \
            and all(CallRec.part_ok(p) for p in CallRec.parts_of(rec))   # v4.0.27: every channel file archived too
        if not drive_verified:
            return False
        if CallRec.is_archive_only(rec):
            return True
        return bool(rec.get("transcript_ok")) and bool(rec.get("summary_ok")) and bool((rec.get("summary") or "").strip())

    @staticmethod
    def part_ok(p: dict) -> bool:
        return bool(p.get("drive_ok")) and bool(p.get("drive_id")) and int(p.get("drive_size") or -1) == int(p.get("size") or -2) \
            and norm_md5(p.get("drive_md5")) != "" and norm_md5(p.get("drive_md5")) == norm_md5(p.get("md5"))

    def drive_ready(self) -> bool:
        try:
            return bool(self.drive.ready()) if hasattr(self.drive, "ready") else True
        except Exception:  # noqa: BLE001
            return False

    def need_audio(self, rec: Optional[dict]) -> bool:
        """The phone uploads the audio again only when it is useful: no transcript yet (unless archive-only), or no
        checked Drive copy while the Drive connector can take one."""
        if not rec:
            return True
        if not self.should_archive_only(rec) and not rec.get("transcript_ok"):
            return True
        missing = not rec.get("drive_ok") or not all(self.part_ok(p) for p in self.parts_of(rec))
        return missing and self.drive_ready()

    @staticmethod
    def in_backoff(rec: Optional[dict], now: Optional[float] = None) -> bool:
        """A transcription failed lately and the next try for this file (md5) is not due yet."""
        if not rec or rec.get("transcript_ok") or CallRec.is_archive_only(rec):
            return False
        return float(rec.get("next_try_at") or 0) > (now if now is not None else _now())

    def status(self, rec: dict) -> dict:
        rid = rec["id"]
        arch = self.is_archive_only(rec)
        dok = self.delete_ok(rec)
        return {"asr_fails": int(rec.get("asr_fails") or 0), "retry_at": float(rec.get("next_try_at") or 0),
                "backoff": self.in_backoff(rec), "attempts": int(rec.get("attempts") or 0),
                "id": rid, "status": rec.get("status") or "", "error": rec.get("error") or "",
                "archive_only": arch,
                # For archive-only records that passed Drive size+MD5 check, also report transcript_ok/summary_ok=True
                # in the phone status gate so even existing iOS builds can safely delete verified historical files immediately.
                "transcript_ok": bool(rec.get("transcript_ok")) or (arch and dok),
                "summary_ok": bool(rec.get("summary_ok")) or (arch and dok),
                "drive_ok": bool(rec.get("drive_ok")),
                "drive": {"id": rec.get("drive_file_id") or "", "size": rec.get("drive_size"),
                          "md5": norm_md5(rec.get("drive_md5")), "folder": rec.get("drive_folder") or ""},
                "md5": rec.get("md5"), "size": rec.get("size"),
                "processing": rid in self.running and not self.running[rid].done(),
                "need_audio": self.need_audio(rec), "delete_ok": dok,
                "drive_ready": self.drive_ready(),
                "local_deleted": bool(rec.get("local_deleted_at")),
                # v4.0.27 分声道: the recording's channel files (the phone deletes the whole group only when each one
                # is archived with the same size + md5) and how the transcript was split
                "parts": [{"name": p.get("name") or "", "md5": p["md5"], "size": p.get("size"), "role": p.get("role") or "",
                           "drive_ok": self.part_ok(p), "drive_size": p.get("drive_size"),
                           "drive_md5": norm_md5(p.get("drive_md5"))} for p in self.parts_of(rec)],
                "channels": self.channels_of(rec)}

    @staticmethod
    def channels_of(rec: Optional[dict]) -> dict:
        with contextlib.suppress(ValueError, TypeError):
            v = json.loads((rec or {}).get("channels") or "{}")
            return v if isinstance(v, dict) else {}
        return {}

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

    def sweep_staged(self, older_than: float = 3600):
        """Channel files staged by /upload_part whose recording never came (an aborted round): gone after an hour."""
        with contextlib.suppress(OSError):
            for f in os.listdir(self.tmp_dir):
                p = os.path.join(self.tmp_dir, f)
                if f.startswith("part-") and f.endswith(".staged"):
                    with contextlib.suppress(OSError):
                        if _now() - os.path.getmtime(p) > older_than:
                            os.remove(p)

    def tmp_files(self) -> list[str]:
        with contextlib.suppress(OSError):
            return sorted(os.listdir(self.tmp_dir))
        return []

    # -------------------------------------------------------------- pipeline
    def start(self, rid: str, audio: Optional[str] = None, parts: Optional[list] = None) -> bool:
        """parts (v4.0.27): [{path, name, md5, size}] - the recording's channel files, temp copies like audio."""
        t = self.running.get(rid)
        if t is not None and not t.done():
            for f in [audio] + [p["path"] for p in parts or []]:   # already working on it: these copies are not needed
                if f:
                    with contextlib.suppress(OSError):
                        os.remove(f)
            return False
        self.running[rid] = asyncio.get_running_loop().create_task(self.process(rid, audio, parts))
        return True

    async def wait_idle(self, timeout: float = 30):
        ts = [t for t in self.running.values() if not t.done()]
        if ts:
            await asyncio.wait_for(asyncio.gather(*ts, return_exceptions=True), timeout)

    async def process(self, rid: str, audio: Optional[str] = None, parts: Optional[list] = None):
        try:
            async with self.sem:
                await self._process(rid, audio, parts or [])
        except Exception as e:  # noqa: BLE001 - never kills the server; error type only
            log.warning("callrec %s: unexpected %s", rid, type(e).__name__)
            with contextlib.suppress(Exception):
                self._upd(rid, status="error", error=f"内部错误：{type(e).__name__}")
        finally:
            for f in [audio] + [p.get("path") for p in parts or []]:   # the temp audio goes whatever happened
                if f:
                    with contextlib.suppress(OSError):
                        os.remove(f)

    def swap(self) -> bool:
        return bool((self.store.kv_get(SETTINGS_KEY, {}) or {}).get("swap_channels"))

    async def transcribe_group(self, rid: str, audio: str, parts: list) -> str:
        """v4.0.27 分声道: both sides apart (channel files, or a stereo file) -> 「我/对方」; else the whole file as before
        (cam++ 说话人A/B). Records how it was split (channels) - names of TrollRecorder's files only, no text."""
        from . import callrec_split as SP
        work = tempfile.mkdtemp(prefix="aiw-callrec-split-", dir=self.tmp_dir)
        try:
            plan = None
            try:
                plan = await SP.prepare(audio, [{"path": p["path"], "name": p.get("name") or ""} for p in parts],
                                        work, self.swap())
            except SP.SplitFail as e:
                log.info("callrec %s: split skipped (%s), whole file instead", rid, type(e).__name__)
            if plan is None:
                self._upd(rid, channels=json.dumps({"mode": "mono", "parts": len(parts), "at": _now()}))
                return await self.transcribe(audio)
            try:
                r = await SP.transcribe(self.transcribe, plan)
            except SP.SplitFail as e:
                raise StepFail(str(e))
            self._upd(rid, channels=json.dumps({"mode": plan["mode"], "swap": plan["swap"], "src": plan["src"],
                                                "notes": r["notes"], "me": plan.get("me_levels"),
                                                "other": plan.get("other_levels"), "at": _now()}, ensure_ascii=False))
            return r["text"]
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def drive_parts(self, rid: str, parts: list, errs: list):
        """Archive each channel file next to the recording (<name>_我 / _对方 / _声道N) and check size + md5."""
        rec = self.get(rid)
        have = {p["md5"]: p for p in parts if p.get("path")}
        month = time.strftime("%Y-%m", time.localtime(float(rec.get("recorded_at") or _now())))
        base = os.path.splitext(drive_name(rec))[0]
        for i, p in enumerate(self.parts_of(rec), 1):
            if self.part_ok(p):
                continue
            src = have.get(p["md5"])
            if not src:
                errs.append("等待手机重新上传分声道文件以存入云盘")
                continue
            label = {"me": "我", "other": "对方"}.get(p.get("role") or "", f"声道{i}")
            ext = ext_of(p.get("name") or src["path"])
            try:
                j = await self.drive.upload(src["path"], f"{base}_{label}.{ext or 'm4a'}", p["md5"], month,
                                            MIME.get(ext, "application/octet-stream"))
                dsize, dmd5 = int(j.get("size") or -1), norm_md5(j.get("md5Checksum"))
                ok = dsize == int(p["size"]) and dmd5 == p["md5"]
                self.set_part(rid, p["md5"], drive_id=j.get("id") or "", drive_size=dsize, drive_md5=dmd5, drive_ok=ok)
                if not ok:
                    errs.append("分声道文件云盘核对不一致，录音保留在手机上")
            except StepFail as e:
                errs.append(f"分声道文件云盘上传失败：{e}")
            except Exception as e:  # noqa: BLE001
                errs.append(f"分声道文件云盘上传失败：{type(e).__name__}")

    async def _process(self, rid: str, audio: Optional[str], parts: Optional[list] = None):
        parts = parts or []
        rec = self.get(rid)
        if not rec:
            return
        errs: list[str] = []
        archive_only = self.should_archive_only(rec)
        if archive_only and not self.is_archive_only(rec):
            m = json.loads(rec.get("meta") or "{}") if (rec.get("meta") or "").startswith("{") else {}
            m["archive_only"] = True
            self._upd(rid, meta=json.dumps(m, ensure_ascii=False)[:2000])
            rec = self.get(rid)
        self._upd(rid, status="processing", attempts=int(rec.get("attempts") or 0) + 1)
        # a. transcript (skipped for archive-only historical recordings)
        if not archive_only and not rec.get("transcript_ok"):
            if audio:
                failed = True
                try:
                    text = await self.transcribe_group(rid, audio, parts)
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
        # b. summary (from the saved transcript; skipped for archive-only historical recordings)
        if not archive_only and rec.get("transcript_ok") and not rec.get("summary_ok"):
            try:
                s = await summarize(self.llm, rec.get("transcript") or "", rec)
                fix = {"summary": s["summary"], "todos": json.dumps(s["todos"], ensure_ascii=False), "summary_ok": 1}
                # Only use LLM counterpart when TrollRecorder / CallHistory did not provide a real name or phone number
                cur_cp = str(rec.get("counterpart") or "").strip()
                if s.get("counterpart") and (not cur_cp or _is_generic_counterpart(cur_cp)):
                    fix["counterpart"] = s["counterpart"]
                m = json.loads(rec.get("meta") or "{}") if (rec.get("meta") or "").startswith("{") else {}
                meta_changed = False
                if s.get("topic"):
                    m["topic"] = s["topic"]
                    meta_changed = True
                if s.get("me_speaker") in ("A", "B"):
                    m["me_speaker"] = s["me_speaker"]
                    meta_changed = True
                if s.get("todo_dues"):
                    m["todo_dues"] = s["todo_dues"]
                    meta_changed = True
                # Notify user when the other party left action items (never auto-adds to iOS Reminders!)
                if s["todos"] and self.notifier is not None and not m.get("todos_notified"):
                    m["todos_notified"] = True
                    meta_changed = True
                    who = (fix.get("counterpart") or rec.get("counterpart") or "").strip() or "对方"
                    t_dues = s.get("todo_dues") or {}
                    lines = "\n".join(
                        f"• {x}" + (f"（{t_dues[x]['due_label']}）" if x in t_dues and t_dues[x].get("due_label") else "")
                        for x in s["todos"][:6]
                    )
                    if len(s["todos"]) > 6:
                        lines += f"\n……共 {len(s['todos'])} 项"
                    ntitle = f"通话提醒：{who} 交代了 {len(s['todos'])} 件事"
                    nbody = f"{lines}\n点开可确认加入 iOS 提醒事项"
                    with contextlib.suppress(Exception):
                        await self.notifier.notify("callrec_todo", ntitle, nbody, deep=f"callrec/{rid}", level="timeSensitive")
                if meta_changed:
                    fix["meta"] = json.dumps(m, ensure_ascii=False)[:4000]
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
        if self.parts_of(rec) and not all(self.part_ok(p) for p in self.parts_of(rec)) and \
                (self.drive_ready() or audio):
            await self.drive_parts(rid, parts, errs)
        rec = self.get(rid)
        done = self.delete_ok(rec)
        final_status = ("archived" if archive_only else "done") if done else ("partial" if errs else "processing")
        self._upd(rid, status=final_status, error="；".join(errs)[:600])
        log.info("callrec %s: transcript=%s summary=%s drive=%s", rid, bool(rec.get("transcript_ok")),
                 bool(rec.get("summary_ok")), bool(rec.get("drive_ok")))

    # -------------------------------------------------------------- list / search
    def list(self, q: str = "", limit: int = 50, offset: int = 0, include_archived: bool = False) -> dict:
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        where, args = ("1=1" if include_archived else "status != 'archived'"), []
        q = (q or "").strip()
        if q:
            for w in q.split()[:5]:
                like = f"%{w}%"
                where += " AND (transcript LIKE ? OR summary LIKE ? OR counterpart LIKE ? OR todos LIKE ? OR file_name LIKE ? OR app LIKE ?)"
                args += [like] * 6
        total = self.store._x(f"SELECT COUNT(*) AS n FROM call_records WHERE {where}", tuple(args))[0]["n"]
        archived_count = self.store._x("SELECT COUNT(*) AS n FROM call_records WHERE status = 'archived'")[0]["n"]
        failed_count = self.store._x("SELECT COUNT(*) AS n FROM call_records WHERE status IN ('error','partial') OR (error != '' AND summary_ok = 0 AND status != 'archived')")[0]["n"]
        rows = self.store._x(f"SELECT * FROM call_records WHERE {where} ORDER BY recorded_at DESC LIMIT ? OFFSET ?",
                             (*args, limit, offset))
        return {"total": total, "archived_count": archived_count, "failed_count": failed_count,
                "items": [self.brief(r, q) for r in rows]}

    def cleanup_failed(self) -> int:
        """Delete failed / errored call records (never touches Google Drive files)."""
        rows = self.store._x(
            "SELECT id FROM call_records WHERE status IN ('error','partial') OR (error != '' AND summary_ok = 0 AND status != 'archived')"
        )
        n = 0
        for r in rows:
            rid = r["id"]
            t = self.running.get(rid)
            if t is not None and not t.done():
                continue
            self.store.delete("call_records", rid)
            n += 1
        return n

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
        todos_list = self._todos(r)
        todo_items = build_todo_items(todos_list, meta.get("todo_dues"), float(r.get("recorded_at") or 0))
        cp = r.get("counterpart") or ""
        if _is_generic_counterpart(cp):
            cp = ""
        return {"id": r["id"], "recorded_at": r.get("recorded_at"), "duration": r.get("duration") or 0,
                "counterpart": cp, "app": r.get("app") or "", "direction": r.get("direction") or "",
                "topic": meta.get("topic") or "", "summary": r.get("summary") or "", "todos": todos_list,
                "todo_items": todo_items,
                "reminders_added": [str(x) for x in (meta.get("reminders_added") or []) if str(x).strip()],
                "speakers_swapped": bool(meta.get("speakers_swapped")),
                "me_speaker": str(meta.get("me_speaker") or ""),
                "status": r.get("status") or "", "error": r.get("error") or "", "snippet": snip,
                "drive_ok": bool(r.get("drive_ok")), "drive_id": r.get("drive_file_id") or "",
                "local_deleted": bool(r.get("local_deleted_at")),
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
        b = self.brief(r)
        return {**b, "transcript": r.get("transcript") or "",
                "dialogue": parse_dialogue(r.get("transcript") or "", r.get("counterpart") or "", b.get("me_speaker") or "A"),
                "drive_id": r.get("drive_file_id") or "",
                "drive_link": r.get("drive_link") or "", "drive_folder": r.get("drive_folder") or "",
                "size": r.get("size"), "parts": self.parts_of(r),
                "local_deleted_at": r.get("local_deleted_at"), "state": self.status(r)}

    def swap_speakers(self, rid: str) -> Optional[dict]:
        """Flip 「我」 <-> counterpart/「对方」 across transcript, summary, and todos, and persist."""
        r = self.get(rid)
        if not r:
            return None
        meta = {}
        with contextlib.suppress(ValueError, TypeError):
            meta = json.loads(r.get("meta") or "{}")
            if not isinstance(meta, dict):
                meta = {}
        other_label = (r.get("counterpart") or "").strip() or "对方"
        turns = parse_dialogue(r.get("transcript") or "", r.get("counterpart") or "", str(meta.get("me_speaker") or "A"))
        out_lines: list[str] = []
        for t in turns:
            if t["role"] == "me":
                out_lines.append(f"{other_label}：{t['text']}")
            elif t["role"] == "other":
                out_lines.append(f"我：{t['text']}")
            else:
                out_lines.append(t["text"])
        new_transcript = "\n".join(out_lines) if out_lines else (r.get("transcript") or "")
        new_summary = _swap_speaker_prose(_clean_ab_labels(r.get("summary") or "", other_label, str(meta.get("me_speaker") or "A")), other_label)
        old_todos = self._todos(r)
        old_dues = meta.get("todo_dues") if isinstance(meta.get("todo_dues"), dict) else {}
        new_todos = [_swap_speaker_prose(_clean_ab_labels(str(x), other_label, str(meta.get("me_speaker") or "A")), other_label)
                     for x in old_todos]
        if old_dues:
            new_dues = {}
            for old_t, new_t in zip(old_todos, new_todos):
                if str(old_t) in old_dues:
                    new_dues[new_t] = old_dues[str(old_t)]
            meta["todo_dues"] = new_dues
        meta["speakers_swapped"] = not bool(meta.get("speakers_swapped"))
        meta.pop("me_speaker", None)
        self._upd(rid, transcript=new_transcript, summary=new_summary,
                  todos=json.dumps(new_todos, ensure_ascii=False),
                  meta=json.dumps(meta, ensure_ascii=False)[:4000])
        return self.full(rid)

    def mark_reminders_added(self, rid: str, items: list[str]) -> Optional[dict]:
        """Record which action items the user explicitly confirmed & added to iOS Reminders."""
        r = self.get(rid)
        if not r:
            return None
        meta = {}
        with contextlib.suppress(ValueError, TypeError):
            meta = json.loads(r.get("meta") or "{}")
            if not isinstance(meta, dict):
                meta = {}
        cur = [str(x) for x in (meta.get("reminders_added") or []) if str(x).strip()]
        for it in items or []:
            s = str(it or "").strip()
            if s and s not in cur:
                cur.append(s)
        meta["reminders_added"] = cur[:30]
        self._upd(rid, meta=json.dumps(meta, ensure_ascii=False)[:4000])
        return self.full(rid)

    def detach_drive_file(self, fid: str, also_record: bool = False) -> list[str]:
        """Clear references to a deleted Drive file from call_records (optionally removing the record itself)."""
        rows = self.store._x("SELECT * FROM call_records WHERE drive_file_id = ? OR parts LIKE ?", (fid, f"%{fid}%"))
        affected: list[str] = []
        for r in rows:
            rid = r["id"]
            if r.get("drive_file_id") == fid:
                affected.append(rid)
                if also_record:
                    self.store.delete("call_records", rid)
                    continue
                self._upd(rid, drive_ok=0, drive_file_id="", drive_link="", drive_folder="", drive_size=0, drive_md5="")
            parts = self.parts_of(r)
            changed = False
            for p in parts:
                if p.get("drive_id") == fid:
                    p["drive_ok"] = False
                    p["drive_id"] = ""
                    p["drive_link"] = ""
                    changed = True
            if changed and not (also_record and r.get("drive_file_id") == fid):
                self._upd(rid, parts=json.dumps(parts, ensure_ascii=False))
                if rid not in affected:
                    affected.append(rid)
        return affected

    def enrich_drive_files(self, files: list[dict]) -> list[dict]:
        """Attach local call_record summary / counterpart / duration to Drive file entries."""
        rows = self.store._x("SELECT id, drive_file_id, md5, counterpart, app, recorded_at, duration, summary, parts FROM call_records")
        by_fid: dict[str, dict] = {}
        by_md5: dict[str, dict] = {}
        for r in rows:
            if r.get("drive_file_id"):
                by_fid[r["drive_file_id"]] = r
            if r.get("md5"):
                by_md5[norm_md5(r["md5"])] = r
            for p in self.parts_of(r):
                if p.get("drive_id"):
                    by_fid[p["drive_id"]] = r
        out = []
        for f in files:
            rec = by_fid.get(f.get("id") or "") or by_md5.get(f.get("md5") or "")
            item = dict(f)
            if rec:
                item["record_id"] = rec["id"]
                item["counterpart"] = rec.get("counterpart") or ""
                item["app"] = rec.get("app") or ""
                item["recorded_at"] = rec.get("recorded_at") or 0
                item["duration"] = rec.get("duration") or 0
                item["summary"] = rec.get("summary") or ""
            out.append(item)
        return out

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
        allowed = ("enabled", "dirs", "dir", "watchdog", "recent", "pending", "keepalive", "app_version", "errors",
                   "split")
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
def mount(app, store, secrets, chat, auth, conns=None, llm=None, transcriber=None, drive=None, tmp_dir=None,
          local=None, notifier=None) -> CallRec:
    conns = conns if conns is not None else getattr(app.state, "connections", None)
    notifier = notifier if notifier is not None else getattr(app.state, "notifier", None)
    if llm is None and chat is not None:
        llm = lambda: main_llm(store, secrets)   # noqa: E731 - v4.0.25: summary + to-dos on the MAIN model
    # v4.0.27: 转写方式 = 云电脑本地（FunASR）or the omni model; tests hand in their own omni (transcriber) / local
    if local is None and transcriber is None:
        cloud, sessions = getattr(app.state, "cloud", None), getattr(app.state, "sessions", None)
        local = LocalTranscriber(store, CloudChannel(cloud, sessions) if cloud is not None and sessions is not None else None)
    if local is not None:
        transcriber = AsrRouter(store, transcriber or Transcriber(store, secrets), local, secrets)
    svc = CallRec(store, secrets, conns, llm, transcriber, drive, tmp_dir, notifier=notifier)
    app.state.callrec = svc
    with contextlib.suppress(Exception):
        if svc.drop_legacy_connection():
            log.info("callrec: removed the v4.0.24 google_callrec connection (now uses the 连接器 Google 云端硬盘)")

    def _rec(rid: str) -> dict:
        r = svc.get(rid)
        if not r:
            raise HTTPException(404, "没有这条通话记录")
        return r

    def _omni_ep() -> dict:
        tr = svc.transcribe
        tr = getattr(tr, "omni", tr)
        return tr.endpoint() if hasattr(tr, "endpoint") else asr_choice(store, secrets)

    def _local_view() -> dict:
        ls = local_settings(store)
        loc = svc.local
        mid = loc.machine()
        return {"engine": LOCAL_ENGINE, "label": LOCAL_LABEL, "machine": mid or "", "machine_name": loc.machine_name(mid),
                "machine_pref": ls["local_machine"], "machines": loc.machines(), "fallback_omni": ls["local_fallback_omni"],
                "status": {**loc.cached(mid), "machine": mid or ""} if mid else {"state": "no_machine", "detail": ""}}

    def _split_view() -> dict:
        """v4.0.27 分声道: the swap switch + how the latest recordings were split (no transcript)."""
        rows = store._x("SELECT * FROM call_records WHERE channels != '' AND channels IS NOT NULL "
                        "ORDER BY updated_at DESC LIMIT 1")
        last = svc.channels_of(rows[0]) if rows else {}
        if rows:
            last = {**last, "recorded_at": rows[0].get("recorded_at"), "parts": [p.get("name") for p in svc.parts_of(rows[0])]}
        return {"swap": svc.swap(), "last": last, "hint": SPLIT_HINT}

    @app.get("/api/callrec/settings", dependencies=[Depends(auth)])
    async def cr_settings():
        asr = asr_choice(store, secrets) if not hasattr(svc.transcribe, "endpoint") else svc.transcribe.endpoint()
        mode = svc.transcribe.mode() if hasattr(svc.transcribe, "mode") else "omni"
        omni = _omni_ep()
        drive_st = svc.google_state()
        return {**settings(store),
                "asr_mode": local_settings(store)["asr_mode"], "asr_mode_effective": mode,
                "asr_modes": [{"id": "local", "label": LOCAL_LABEL},
                              {"id": "omni", "label": f"主模型供应商（{omni.get('model') or DEFAULT_ASR}）"}],
                "local": _local_view(),
                "omni": {"model": omni.get("model") or "", "field": omni.get("field") or "", "provider": omni.get("provider") or ""},
                "asr": {"model": asr.get("model") or "", "field": asr.get("field") or "", "provider": asr.get("provider") or "",
                        "mode": mode},
                "summary_model": summary_choice(store) or "主模型（设置 › 模型 › 主模型）",
                "drive": drive_st, "google": drive_st,   # "google": the 4.0.24 clients' key
                "ffmpeg": bool(shutil.which("ffmpeg")), "devices": store.kv_get(DEVICE_KEY, {}) or {},
                "split": _split_view(),
                "delete_policy": "转写和摘要都已保存、云盘大小和 MD5 一致后，立即从手机删除"}

    @app.put("/api/callrec/settings", dependencies=[Depends(auth)])
    async def cr_put(body: dict = Body(...)):
        cur = store.kv_get(SETTINGS_KEY, {}) or {}
        cur.pop("asr_model", None)   # v4.0.25: the model comes from 设置 › 模型
        if "asr_mode" in body:       # v4.0.27: local | omni | "" (auto: local when a cloud machine is set up)
            m = str(body.get("asr_mode") or "")
            if m not in MODES + ("", "auto"):
                raise HTTPException(400, "asr_mode 只能是 local / omni")
            if m in MODES:
                cur["asr_mode"] = m
            else:
                cur.pop("asr_mode", None)
        if "local_machine" in body:
            mid = str(body.get("local_machine") or "")
            if mid and mid not in {m["id"] for m in svc.local.machines()}:
                raise HTTPException(400, "没有这台云电脑")
            cur["local_machine"] = mid
        if "local_fallback_omni" in body:
            cur["local_fallback_omni"] = bool(body.get("local_fallback_omni"))
        if "swap_channels" in body:   # v4.0.27 分声道「交换我/对方」
            cur["swap_channels"] = bool(body.get("swap_channels"))
        if "history_mode" in body:    # v4.0.28 历史旧录音仅转存删除（不转写/不写摘要）
            hm = str(body.get("history_mode") or "all").strip()
            if hm not in ("all", "from_now", "days"):
                raise HTTPException(400, "history_mode 只能是 all / from_now / days")
            cur["history_mode"] = hm
            if hm == "from_now":
                cur["history_cutoff_ts"] = float(body.get("history_cutoff_ts") or _now())
            elif hm == "days":
                try:
                    cur["history_archive_days"] = max(1, min(365, int(body.get("history_archive_days") or 1)))
                except (TypeError, ValueError):
                    raise HTTPException(400, "history_archive_days 要是数字")
            else:
                cur["history_cutoff_ts"] = 0
                cur["history_archive_days"] = 0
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
        parts = svc.clean_parts(body.get("parts"), md5)   # v4.0.27: channel files found next to it since
        if parts:
            rec = svc.merge_parts(rec, parts)
        if svc.in_backoff(rec) and not body.get("force"):
            # v4.0.26: transcription failed lately -> do not ask for the audio again before retry_at (the phone's
            # 「立即处理一次」sends force=true). Stops one failing file from being re-sent every round.
            return {"known": True, **svc.status(rec), "need_audio": False}
        # the steps that need no audio (summary from the saved transcript, Drive re-check) run now
        t = svc.running.get(rec["id"])
        if rec.get("transcript_ok") and not rec.get("summary_ok") and (t is None or t.done()):
            svc.start(rec["id"])
        return {"known": True, **svc.status(svc.get(rec["id"]))}

    async def _receive(request: Request, md5: str, size: int) -> str:
        """The request body into a temp file, checked against md5 + size; -> its path (removed on any error)."""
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
            return tmp
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    def _staged(group: str, md5: str) -> str:
        return os.path.join(svc.tmp_dir, f"part-{group}-{md5}.staged")

    @app.post("/api/callrec/upload_part", dependencies=[Depends(auth)])
    async def cr_upload_part(request: Request, group: str = "", md5: str = "", size: int = -1, name: str = ""):
        """v4.0.27 分声道: one channel file of a recording (group = the primary file's md5), sent BEFORE the primary's
        /upload; kept as a temp file until that upload picks it up (swept after an hour, never kept)."""
        group, md5 = norm_md5(group), norm_md5(md5)
        if not group or not md5 or size < 0:
            raise HTTPException(400, "缺少 group / md5 / size")
        if ext_of(name) not in AUDIO_EXT:
            raise HTTPException(400, "不是录音文件")
        svc.sweep_staged()
        tmp = await _receive(request, md5, size)
        os.replace(tmp, _staged(group, md5))
        return {"ok": True, "md5": md5, "size": size}

    @app.post("/api/callrec/upload", dependencies=[Depends(auth)])
    async def cr_upload(request: Request, md5: str = "", size: int = -1, name: str = "", device_id: str = "",
                        recorded_at: float = 0, duration: float = 0, meta: str = "", parts: str = ""):
        md5 = norm_md5(md5)
        if not md5 or size < 0:
            raise HTTPException(400, "缺少 md5 / size")
        if ext_of(name) not in AUDIO_EXT:
            raise HTTPException(400, "不是录音文件")
        try:
            mobj = json.loads(meta) if meta else {}
        except ValueError:
            mobj = {}
        try:   # v4.0.27: [{name, md5, size}] of the channel files sent before with /upload_part
            plist = svc.clean_parts(json.loads(parts) if parts else [], md5)
        except ValueError:
            raise HTTPException(400, "parts 不是 JSON")
        missing = [p["name"] for p in plist if not os.path.exists(_staged(md5, p["md5"]))]
        if missing:
            raise HTTPException(409, "分声道文件还没上传：" + "、".join(missing))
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
            rec = svc.ensure(md5, size, name, device_id, recorded_at, duration, mobj if isinstance(mobj, dict) else {},
                             plist)
            dest = svc.tmp_path(rec["id"] + "-" + uuid.uuid4().hex[:6], ext_of(name))
            os.replace(tmp, dest)
            tmp = ""
            jobs = []
            for p in plist:   # the staged channel files go with this run (and are removed with it)
                pd = svc.tmp_path(f"{rec['id']}-{uuid.uuid4().hex[:6]}-part", ext_of(p["name"]))
                with contextlib.suppress(OSError):
                    os.replace(_staged(md5, p["md5"]), pd)
                    jobs.append({**p, "path": pd})
            started = svc.start(rec["id"], dest, jobs)
            return {"id": rec["id"], "started": started, **svc.status(svc.get(rec["id"]))}
        finally:
            if tmp:
                with contextlib.suppress(OSError):
                    os.remove(tmp)

    @app.get("/api/callrec/items", dependencies=[Depends(auth)])
    async def cr_items(q: str = "", limit: int = 50, offset: int = 0, include_archived: int = 0):
        return svc.list(q, limit, offset, include_archived=bool(include_archived))

    @app.post("/api/callrec/cleanup_failed", dependencies=[Depends(auth)])
    async def cr_cleanup_failed():
        return {"ok": True, "deleted": svc.cleanup_failed()}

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

    @app.post("/api/callrec/items/{rid}/swap_speakers", dependencies=[Depends(auth)])
    async def cr_swap_speakers(rid: str):
        _rec(rid)
        return svc.swap_speakers(rid)

    @app.post("/api/callrec/items/{rid}/reminders_added", dependencies=[Depends(auth)])
    async def cr_reminders_added(rid: str, body: dict = Body(default={})):
        _rec(rid)
        raw = body.get("items") if isinstance(body, dict) else []
        if isinstance(raw, str):
            raw = [raw]
        return svc.mark_reminders_added(rid, raw if isinstance(raw, list) else [])

    @app.delete("/api/callrec/items/{rid}", dependencies=[Depends(auth)])
    async def cr_del(rid: str, delete_drive: int = 0, trash: int = 0):
        r = _rec(rid)
        drive_deleted: list[str] = []
        drive_errors: list[str] = []
        if delete_drive:
            fids: list[str] = []
            if r.get("drive_file_id"):
                fids.append(r["drive_file_id"])
            for p in svc.parts_of(r):
                if p.get("drive_id") and p["drive_id"] not in fids:
                    fids.append(p["drive_id"])
            for fid in fids:
                try:
                    await svc.drive.delete_file(fid, trash=bool(trash))
                    drive_deleted.append(fid)
                except Exception as e:  # noqa: BLE001
                    drive_errors.append(f"{fid}: {e}")
        store.delete("call_records", rid)
        return {"ok": True, "drive_deleted": drive_deleted, "drive_errors": drive_errors}

    @app.get("/api/callrec/drive/files", dependencies=[Depends(auth)])
    async def cr_drive_files(q: str = "", limit: int = 100):
        if not hasattr(svc.drive, "list_files"):
            raise HTTPException(501, "当前存储后端不支持列出云盘文件")
        try:
            files = await svc.drive.list_files(limit=limit, q=q)
        except StepFail as e:
            raise HTTPException(502, str(e))
        enriched = svc.enrich_drive_files(files)
        total_bytes = sum(int(f.get("size") or 0) for f in enriched)
        return {"files": enriched, "total": len(enriched), "total_bytes": total_bytes}

    @app.get("/api/callrec/drive/files/{fid}/audio", dependencies=[Depends(auth)])
    async def cr_drive_audio(fid: str, request: Request, download: int = 0):
        from fastapi.responses import StreamingResponse
        if not hasattr(svc.drive, "open_audio_stream"):
            raise HTTPException(501, "当前存储后端不支持在线播放")
        try:
            code, hdrs, gen = await svc.drive.open_audio_stream(fid, request.headers.get("range", ""))
        except StepFail as e:
            raise HTTPException(502, str(e))
        if code == 404 or gen is None:
            raise HTTPException(404 if code == 404 else 502, "云盘里找不到这个录音文件" if code == 404 else f"云盘读取失败（{code}）")
        fname = hdrs.pop("X-Aiw-File-Name", f"{fid}.m4a")
        disp = "attachment" if download else "inline"
        hdrs["Content-Disposition"] = f"{disp}; filename*=UTF-8''{fname}"
        return StreamingResponse(gen, status_code=code, headers=hdrs, media_type=hdrs.get("Content-Type", "audio/mp4"))

    @app.get("/api/callrec/items/{rid}/audio", dependencies=[Depends(auth)])
    async def cr_item_audio(rid: str, request: Request, download: int = 0):
        r = _rec(rid)
        fid = r.get("drive_file_id") or ""
        if not fid:
            raise HTTPException(404, "这条记录没有已上传的 Google 云盘录音")
        return await cr_drive_audio(fid, request, download=download)

    @app.delete("/api/callrec/drive/files/{fid}", dependencies=[Depends(auth)])
    async def cr_drive_del(fid: str, also_record: int = 0, trash: int = 0):
        if not hasattr(svc.drive, "delete_file"):
            raise HTTPException(501, "当前存储后端不支持删除云盘文件")
        try:
            res = await svc.drive.delete_file(fid, trash=bool(trash))
        except StepFail as e:
            raise HTTPException(502, str(e))
        affected = svc.detach_drive_file(fid, also_record=bool(also_record))
        return {**res, "affected_records": affected}

    @app.post("/api/callrec/test_asr", dependencies=[Depends(auth)])
    async def cr_test_asr(body: dict = Body(default={})):
        """设置 ›「测试转写」: ~1 s of built-in silence through the transcription in use (or body.mode: local | omni);
        omni: the upstream status + error as is; local: wake + upload + FunASR on the cloud machine, with the time."""
        tr = svc.transcribe
        if isinstance(tr, AsrRouter):
            return await tr.probe(str((body or {}).get("mode") or ""))
        if not hasattr(tr, "probe"):
            tr = Transcriber(store, secrets)
        return await tr.probe()

    @app.get("/api/callrec/local", dependencies=[Depends(auth)])
    async def cr_local(machine: str = "", refresh: int = 0, wake: int = 0):
        """本地转写安装状态 on the chosen (or first) cloud machine: none | installing | ready | failed (+ reason).
        refresh=1 asks the machine when it is running (wake=1 wakes it first); otherwise the last status seen."""
        return await svc.local.status(machine or None, refresh=bool(refresh), wake=bool(wake))

    @app.post("/api/callrec/local/install", dependencies=[Depends(auth)])
    async def cr_local_install(body: dict = Body(default={})):
        """「安装/更新本地转写」: wake the machine, copy asr-setup.sh + asr-server.py, install in the background; the API
        keeps the machine awake and reads the status until READY / FAILED."""
        mid = str((body or {}).get("machine") or "") or None
        if mid and mid not in {m["id"] for m in svc.local.machines()}:
            raise HTTPException(400, "没有这台云电脑")
        st = svc.local.start_install(mid, update=bool((body or {}).get("update")))
        if st.get("state") == "no_machine":
            raise HTTPException(409, st.get("detail") or "没有可用的云电脑")
        return st

    @app.post("/api/callrec/device", dependencies=[Depends(auth)])
    async def cr_device(body: dict = Body(...)):
        return svc.device_report(body)

    return svc
