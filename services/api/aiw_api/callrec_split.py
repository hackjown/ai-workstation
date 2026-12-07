"""v4.0.27 (callrec-split) 分声道转写: a call recorded with TrollRecorder's 正式版「保留通道」(Preserve All Channels)
keeps the microphone (我) and the speaker (对方) apart, so the transcript can say who said what without guessing.

What TrollRecorder writes (its README / release notes / Localizable.strings): 「组合模式/保留通道 — 分别保留和听取扬声器和
麦克风通道」; "At the end of recording, the audio files of each channel during recording are retained" (保留通道) and
"Automatically merge microphone and speaker into a single file" (组合 / Combined mode, a stereo file). The exact file
names of the channel files are not published, so both shapes are handled:

  files   the recording's folder (or name group, callrec_scan.group_recordings) holds channel files next to
          audio.mixed.m4a: mic / microphone / local / self / uplink = 我, speaker / remote / other / downlink = 对方
          (callrec_scan.assign_roles; two files nobody can tell apart: the first by name = 我)
  stereo  one file with two channels (ffprobe channels == 2): left = 我, right = 对方
  设置「交换我/对方」(settings swap_channels) flips either.

Each side is cut to 16 kHz mono wav with ffmpeg and transcribed on its own:
  local (cloud machine FunASR)  paraformer + vad + punc with sentence timestamps, NO cam++ (asr-server speakers=-1)
  omni                          the side is cut at its pauses (ffmpeg silencedetect) into utterances, each one sent
                                to the omni model with a one-speaker prompt; the utterance start is its time
then the sentences of both sides are merged by start time into 「我：…」/「对方：…」lines. A side that is (nearly) silent
or whose transcription failed is named in a first line in brackets; both failing = the transcription failed.
Nothing here logs audio, text or names (lengths and counts only).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import wave
from typing import Any, Optional

from . import callrec_scan as SC

log = logging.getLogger("aiw.callrec")

ME, OTHER = "我", "对方"
SILENCE_DB = float(os.environ.get("AIW_CALLREC_SILENCE_DB", "-40"))     # silencedetect noise floor
QUIET_MAX_DB = float(os.environ.get("AIW_CALLREC_QUIET_DB", "-50"))     # a side never louder than this = silent
MIN_SPEECH_S = 0.6                                                       # less speech than this = silent
UTT_GAP = 1.0          # pauses shorter than this stay inside one utterance (omni)
UTT_MAX = 45.0         # an utterance longer than this is cut (omni)
UTT_PAD = 0.25
UTT_LIMIT = 160        # more utterances than this: pauses up to 2.5 s are bridged
ONE_SPEAKER_PROMPT = ("请把这段录音逐字转写成文字：只有一个人在说话，只输出原话，不要标注说话人，不要总结、不要改写、不要加任何说明；"
                      "中文输出中文原话（保留口语、语气词），其他语言照原语言写出；没有人说话就什么都不输出。")


class SplitFail(RuntimeError):
    """Safe to show (no transcript)."""


# ------------------------------------------------------------------------------------------------ ffmpeg helpers
async def _run(args: list[str], timeout: float = 300) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            p.kill()
        raise SplitFail("ffmpeg 超时")
    return p.returncode, (out or b"").decode("utf-8", "replace") + (err or b"").decode("utf-8", "replace")


async def channels(path: str) -> int:
    """Audio channels of the first audio stream (ffprobe); 0 = unknown / no ffprobe."""
    fp = shutil.which("ffprobe")
    if not fp:
        return 0
    with contextlib.suppress(Exception):
        rc, out = await _run([fp, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                              "-of", "json", path], 60)
        if rc == 0:
            j = json.loads(out[out.index("{"):] if "{" in out else "{}")
            return int(((j.get("streams") or [{}])[0]).get("channels") or 0)
    return 0


async def to_mono16k(src: str, dst: str, pan: str = "") -> str:
    """src -> 16 kHz mono s16 wav; pan = "c0" / "c1" takes the left / right channel of a stereo file."""
    ff = shutil.which("ffmpeg")
    if not ff:
        raise SplitFail("服务器没有 ffmpeg，无法拆分声道")
    af = ["-af", f"pan=mono|c0={pan}"] if pan else ["-ac", "1"]
    rc, _ = await _run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn", *af, "-ar", "16000",
                        "-c:a", "pcm_s16le", dst], float(os.environ.get("AIW_FFMPEG_TIMEOUT", "300")))
    if rc != 0 or not os.path.exists(dst):
        raise SplitFail("音频解码失败（ffmpeg）")
    return dst


def wav_seconds(path: str) -> float:
    with contextlib.suppress(Exception):
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate() or 16000)
    return 0.0


def parse_levels(out: str, duration: float) -> dict:
    """ffmpeg silencedetect + volumedetect output -> {duration, max_db, regions: [(start, end)], speech_s}."""
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*(-?[\d.]+)", out)]
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", out)
    max_db = -120.0 if not m or m.group(1) == "-inf" else float(m.group(1))
    sil = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else duration
        sil.append((max(0.0, s), min(duration, e)))
    regions, t = [], 0.0
    for s, e in sorted(sil):
        if s - t > 0.05:
            regions.append((round(t, 3), round(s, 3)))
        t = max(t, e)
    if duration - t > 0.05:
        regions.append((round(t, 3), round(duration, 3)))
    return {"duration": round(duration, 3), "max_db": max_db, "regions": regions,
            "speech_s": round(sum(e - s for s, e in regions), 3)}


async def levels(wav: str) -> dict:
    ff = shutil.which("ffmpeg")
    dur = wav_seconds(wav)
    if not ff:
        return {"duration": dur, "max_db": 0.0, "regions": [(0.0, dur)] if dur else [], "speech_s": dur}
    rc, out = await _run([ff, "-hide_banner", "-nostats", "-i", wav, "-af",
                          f"silencedetect=n={SILENCE_DB:g}dB:d=0.5,volumedetect", "-f", "null", "-"], 300)
    return parse_levels(out, dur)


def silent(lv: dict) -> bool:
    return lv.get("max_db", 0) < QUIET_MAX_DB or lv.get("speech_s", 0) < MIN_SPEECH_S


def utterances(regions: list, duration: float, gap: float = UTT_GAP, max_len: float = UTT_MAX) -> list[tuple]:
    """Speech regions -> utterances (start, end): pauses shorter than gap bridged, long ones cut at max_len, padded."""
    out: list[list] = []
    for s, e in regions:
        if out and s - out[-1][1] < gap and e - out[-1][0] <= max_len:
            out[-1][1] = e
        else:
            out.append([s, e])
    cut = []
    for s, e in out:
        while e - s > max_len:
            cut.append((s, s + max_len))
            s += max_len
        cut.append((s, e))
    if len(cut) > UTT_LIMIT and gap < 2.5:
        return utterances(regions, duration, 2.5, max_len)
    return [(round(max(0.0, s - UTT_PAD), 3), round(min(duration, e + UTT_PAD), 3)) for s, e in cut if e - s >= 0.2]


def cut_wav(src: str, dst: str, start: float, end: float) -> str:
    with wave.open(src, "rb") as r:
        rate, n = r.getframerate(), r.getnframes()
        a, b = max(0, int(start * rate)), min(n, int(end * rate))
        r.setpos(a)
        frames = r.readframes(max(0, b - a))
        with wave.open(dst, "wb") as w:
            w.setnchannels(r.getnchannels())
            w.setsampwidth(r.getsampwidth())
            w.setframerate(rate)
            w.writeframes(frames)
    return dst


# ------------------------------------------------------------------------------------------------ plan
def sides(parts: list[dict], swap: bool = False) -> Optional[tuple[dict, dict]]:
    """(我 part, 对方 part) from [{path, name}], or None when the parts do not give both sides."""
    if len(parts) < 2:
        return None
    roles = SC.assign_roles([p["name"] for p in parts])
    me = next((p for p in sorted(parts, key=lambda x: x["name"]) if roles.get(p["name"]) == "me"), None)
    other = next((p for p in sorted(parts, key=lambda x: x["name"]) if roles.get(p["name"]) == "other"), None)
    if not me or not other:
        return None
    return (other, me) if swap else (me, other)


async def prepare(primary: str, parts: list[dict], work: str, swap: bool = False) -> Optional[dict]:
    """-> {mode: files|stereo, me: wav, other: wav, src: {...}} with both sides as 16 kHz mono wav in work, or None
    (mono: transcribe as before, cam++ 说话人A/B). parts: [{path, name}] (the group's other audio files)."""
    pair = sides(parts, swap)
    if pair:
        me = await to_mono16k(pair[0]["path"], os.path.join(work, "side-me.wav"))
        other = await to_mono16k(pair[1]["path"], os.path.join(work, "side-other.wav"))
        return {"mode": "files", "me": me, "other": other, "swap": swap,
                "src": {"me": pair[0]["name"], "other": pair[1]["name"]}}
    # one stereo file: the primary, else a combined part
    cands = [primary] + [p["path"] for p in parts if SC.part_role(p["name"]) == "combined"]
    for c in cands:
        if await channels(c) == 2:
            left, right = ("c1", "c0") if swap else ("c0", "c1")
            me = await to_mono16k(c, os.path.join(work, "side-me.wav"), left)
            other = await to_mono16k(c, os.path.join(work, "side-other.wav"), right)
            return {"mode": "stereo", "me": me, "other": other, "swap": swap,
                    "src": {"me": "右声道" if swap else "左声道", "other": "左声道" if swap else "右声道"}}
    return None


# ------------------------------------------------------------------------------------------------ merge
def norm_sentences(rows: Any) -> list[dict]:
    """[{start, end, text}] in seconds from FunASR sentence_info (ms) or our own utterances (s, flagged unit=s)."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        t = re.sub(r"^\s*说话人[A-Z0-9]+[：:]\s*", "", str(r.get("text") or "")).strip()
        if not t:
            continue
        k = 1.0 if r.get("unit") == "s" else 1000.0
        try:
            s, e = float(r.get("start") or 0) / k, float(r.get("end") or r.get("start") or 0) / k
        except (TypeError, ValueError):
            s = e = 0.0
        out.append({"start": s, "end": e, "text": t})
    return out


def merge(me: list[dict], other: list[dict], notes: Optional[list[str]] = None) -> str:
    """Both sides' sentences (seconds) -> 「我：…」/「对方：…」lines in time order; consecutive sentences of one side
    joined; notes first, in brackets."""
    rows = [(s["start"], 0, ME, s["text"]) for s in me] + [(s["start"], 1, OTHER, s["text"]) for s in other]
    lines: list[list] = []
    for _, _, who, t in sorted(rows, key=lambda r: (r[0], r[1])):
        if lines and lines[-1][0] == who:
            lines[-1][1] += t
        else:
            lines.append([who, t])
    body = "\n".join(f"{w}：{t}" for w, t in lines)
    head = "\n".join(f"（{n}）" for n in (notes or []) if n)
    return (head + "\n" + body).strip() if head else body


# ------------------------------------------------------------------------------------------------ transcribe
async def side_sentences(tr, wav: str, lv: dict) -> list[dict]:
    """One side through whatever the transcriber offers: .channel(wav, levels) -> sentences, else the plain
    __call__(wav) -> one sentence at the first speech."""
    if hasattr(tr, "channel"):
        return norm_sentences(await tr.channel(wav, lv))
    text = await tr(wav)
    start = lv["regions"][0][0] if lv.get("regions") else 0.0
    return norm_sentences([{"start": start, "end": lv.get("duration") or start, "text": text, "unit": "s"}])


async def transcribe(tr, plan: dict) -> dict:
    """-> {text, notes, me_n, other_n}. Raises SplitFail when no side produced text because both failed."""
    names = {"me": ME, "other": OTHER}
    got: dict = {}
    notes: list[str] = []
    errors: dict = {}
    for side in ("me", "other"):
        lv = await levels(plan[side])
        plan[side + "_levels"] = {k: lv[k] for k in ("duration", "max_db", "speech_s")}
        if silent(lv):
            notes.append(f"{names[side]}这一路几乎没有声音，可能没录到")
            got[side] = []
            continue
        try:
            got[side] = await side_sentences(tr, plan[side], lv)
        except Exception as e:  # noqa: BLE001 - StepFail / AsrHTTPError / SplitFail: shown, never the audio
            msg = str(e) if e.__class__.__name__ in ("StepFail", "AsrHTTPError", "SplitFail") else type(e).__name__
            errors[side] = msg
            notes.append(f"{names[side]}这一路转写失败：{msg[:160]}")
            got[side] = []
            continue
        if not got[side]:
            notes.append(f"{names[side]}这一路没有识别到说话")
    if len(errors) == 2:
        raise SplitFail(f"两路都转写失败：我 {errors['me'][:120]}；对方 {errors['other'][:120]}")
    if not got.get("me") and not got.get("other"):
        if errors:   # one side failed, the other had nothing: the transcription did not work
            raise SplitFail("；".join(notes))
        return {"text": "", "notes": notes, "me_n": 0, "other_n": 0}
    text = merge(got.get("me") or [], got.get("other") or [], notes)
    log.info("callrec split: mode=%s me=%d other=%d sentences, notes=%d", plan.get("mode"), len(got.get("me") or []),
             len(got.get("other") or []), len(notes))
    return {"text": text, "notes": notes, "me_n": len(got.get("me") or []), "other_n": len(got.get("other") or [])}
