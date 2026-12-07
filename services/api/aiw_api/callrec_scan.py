"""v4.0.24 通话录音转文字: the phone-side rules, as a plain reference implementation.

CallRecorder.swift (the iOS app) applies exactly these rules to TrollRecorder's folder; they live here too so they can be
unit-tested (tests/test_v4024_call_recording.py checks the Swift file carries the same constants). Nothing on the
server calls the scanner; `may_delete` is the phone's final gate and mirrors callrec.CallRec.delete_ok.

  candidates     the directories probed in order (a path set in the app wins). TrollRecorder ≥ 2.14 keeps its data in
                 /var/mobile/Library/Preferences/wiki.qaq.trapp (release notes v2.15); a user report names the
                 Recordings/ folder inside it. Before 2.14 it was /var/mobile/Media/TrollRecorder.
  audio files    m4a / caf / wav / aac / mp3 (TrollRecorder writes m4a, caf or wav), not in a trash / temp / cache
                 folder, not a separate-channel file (保留通道: mic / speaker tracks next to the mixed file).
  finished       size > 0, size and mtime unchanged for STABLE_SECONDS across two looks, last change at least
                 MIN_AGE_SECONDS ago, and no call going on right now (a call may still be writing it). A file first seen
                 with its last change already STABLE_SECONDS + MIN_AGE_SECONDS old counts as finished at once.
  delete         only when the server says transcript AND summary are saved AND the Drive copy is verified, AND the
                 Drive size / md5 equal this file's, AND the file still has that size / md5 right before deleting.
  groups         v4.0.27 (callrec-split, 分声道转写): one recording = one group. TrollRecorder's 正式版「保留通道」
                 (Preserve All Channels) keeps each channel's audio file (microphone = 我, speaker = 对方) at the end of
                 a recording, next to the mixed file. In a folder holding a generic file (audio.mixed.m4a: one folder
                 per recording) every audio file of that folder belongs to the recording; elsewhere files whose names
                 differ only by a channel word (x.m4a, x_mic.caf, x_speaker.caf) form one group. The primary is the
                 mixed / generic file (else a plain file, else the first channel file); the rest are its parts, uploaded
                 and deleted together with it. part_role: mic/microphone/local/self/me/uplink/input/麦克风/本机 = me,
                 speaker/remote/other/peer/downlink/output/扬声器/对方 = other, combined/stereo/merged = combined;
                 two parts nobody can tell apart: the first by name = me (设置「交换我/对方」flips it).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Optional

TR_ROOT = "/var/mobile/Library/Preferences/wiki.qaq.trapp"
DCIM_ROOT = "/var/mobile/Media/DCIM/TrollRecorder"
CANDIDATES = [
    TR_ROOT + "/Recordings",
    TR_ROOT,
    "/var/mobile/Media/TrollRecorder/Recordings",   # TrollRecorder < 2.14
    "/var/mobile/Media/TrollRecorder",
    # v4.0.26: a user's TrollRecorder writes Recordings/<YYYY-MM-DD>/<numeric id>/audio.mixed.m4a under DCIM
    DCIM_ROOT + "/Recordings",
    DCIM_ROOT,
]
PHONE_BACKOFF = (600, 1800, 7200, 21600)   # = callrec.BACKOFF: 10 min, 30 min, 2 h, then every 6 h
AUDIO_EXTS = ("m4a", "caf", "wav", "aac", "mp3")
SKIP_DIRS = re.compile(r"^(\.?trash|\.trashes|recycle|回收站|已删除|deleted|tmp|temp|\.tmp|caches?|\.cache|backup)$", re.I)
CHANNEL_FILE = re.compile(r"(^|[._\-\s])(mic|microphone|speaker|uplink|downlink|channel ?[12]|ch[12]|麦克风|扬声器)([._\-\s]|$)", re.I)
STABLE_SECONDS = 30.0
MIN_AGE_SECONDS = 20.0
MAX_DEPTH = 4
# v4.0.27 分声道: which side a channel file is (keep in step with CallRecorder.swift + callrec_split.py)
ROLE_ME = re.compile(r"(^|[._\-\s])(mic|microphone|local|self|me|uplink|input|麦克风|本机|我)([._\-\s]|$)", re.I)
ROLE_OTHER = re.compile(r"(^|[._\-\s])(speaker|remote|other|peer|downlink|output|扬声器|对方)([._\-\s]|$)", re.I)
ROLE_COMBINED = re.compile(r"(^|[._\-\s])(combined|stereo|merged)([._\-\s]|$)", re.I)
CHANNEL_WORD = re.compile(r"[._\-\s]?(mic|microphone|speaker|uplink|downlink|channel ?[12]|ch[12]|麦克风|扬声器|local|remote|"
                          r"self|other|peer|me|input|output|本机|对方|我)(?=[._\-\s]|$)", re.I)


def norm_path(p: str) -> str:
    """/private/var/... and /var/... are the same folder on iOS (/var is a symlink): compare without /private."""
    p = (p or "").strip().rstrip("/") or "/"
    return p[len("/private"):] if p.startswith("/private/var/") or p == "/private/var" else p


def backoff_seconds(fails: int) -> int:
    return PHONE_BACKOFF[max(0, min(int(fails or 1), len(PHONE_BACKOFF)) - 1)]


DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GENERIC = re.compile(r"^(audio|recording|record|mixed|output)([._\-](mixed|merged|full))?$", re.I)


def display_name(path: str, mtime: float = 0) -> str:
    """What 最近处理 shows for a recording (CallRecorder.swift displayName). TrollRecorder's
    Recordings/<YYYY-MM-DD>/<id>/audio.mixed.m4a all share one file name -> "<date> HH:MM:SS · #<id>"; a 10- or
    13-digit id that is a plausible Unix time gives the recording time itself. Other names are shown as they are."""
    import time as _t
    name = os.path.basename(path)
    stem = os.path.splitext(name)[0]
    if not GENERIC.match(stem):
        return name
    parent = os.path.basename(os.path.dirname(path))
    grand = os.path.basename(os.path.dirname(os.path.dirname(path)))
    rid = parent if parent and not DATE_DIR.match(parent) else ""
    date = grand if DATE_DIR.match(grand) else (parent if DATE_DIR.match(parent) else "")
    ts = 0.0
    if rid.isdigit() and len(rid) in (10, 13):
        v = int(rid) / (1000 if len(rid) == 13 else 1)
        if 1_500_000_000 <= v <= 4_100_000_000:
            ts = v
    if ts:
        return _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(ts))
    hm = _t.strftime("%H:%M:%S", _t.localtime(mtime)) if mtime else ""
    out = " ".join(x for x in (date or (_t.strftime("%Y-%m-%d", _t.localtime(mtime)) if mtime else ""), hm) if x)
    return (out + (f" · #{rid}" if rid else "")).strip() or name


def is_recording(path: str) -> bool:
    name = os.path.basename(path)
    if name.startswith("."):
        return False
    stem, ext = os.path.splitext(name)
    if ext[1:].lower() not in AUDIO_EXTS:
        return False
    if CHANNEL_FILE.search(stem):
        return False
    return True


def scan(root: str, max_depth: int = MAX_DEPTH) -> list[str]:
    out: list[str] = []
    root = root.rstrip("/")
    base_depth = root.count("/")
    for d, dirs, files in os.walk(root):
        if d.count("/") - base_depth >= max_depth:
            dirs[:] = []
        dirs[:] = [x for x in dirs if not SKIP_DIRS.match(x) and not x.startswith(".")]
        for f in files:
            p = os.path.join(d, f)
            if is_recording(p):
                out.append(p)
    return sorted(out)


@dataclass
class Seen:
    size: int
    mtime: float
    since: float          # when this (size, mtime) was first observed


@dataclass
class Stability:
    """Remembers what each file looked like; a file is finished once it has not changed for STABLE_SECONDS."""
    stable_seconds: float = STABLE_SECONDS
    min_age: float = MIN_AGE_SECONDS
    seen: dict = field(default_factory=dict)

    def observe(self, path: str, size: int, mtime: float, now: float, in_call: bool = False) -> bool:
        prev: Optional[Seen] = self.seen.get(path)
        if prev is None or prev.size != size or prev.mtime != mtime:
            self.seen[path] = Seen(size, mtime, now)
            # first look at a file nobody has touched for stable + min_age seconds: already finished (a file being
            # written gets a new mtime all the time)
            return prev is None and not in_call and size > 0 and (now - mtime) >= self.stable_seconds + self.min_age
        if in_call or size <= 0:
            return False
        return (now - prev.since) >= self.stable_seconds and (now - mtime) >= self.min_age

    def forget(self, path: str):
        self.seen.pop(path, None)


def may_delete(local_size: int, local_md5: str, status: Optional[dict], now_size: Optional[int] = None,
               now_md5: Optional[str] = None) -> bool:
    """The phone's last check before removing the recording (CallRecorder.swift mayDelete)."""
    if not status:
        return False
    drive = status.get("drive") or {}
    md5 = (local_md5 or "").lower()
    if not (status.get("transcript_ok") and status.get("summary_ok") and status.get("drive_ok") and status.get("delete_ok")):
        return False
    if not md5 or str(drive.get("md5") or "").lower() != md5 or str(status.get("md5") or "").lower() != md5:
        return False
    try:
        if int(drive.get("size")) != int(local_size) or int(status.get("size")) != int(local_size):
            return False
    except (TypeError, ValueError):
        return False
    if now_size is not None and int(now_size) != int(local_size):
        return False
    if now_md5 is not None and now_md5.lower() != md5:
        return False
    return True


# ------------------------------------------------------------------------------------------------ v4.0.27 groups
def part_role(name: str) -> str:
    """me | other | combined | "" (cannot tell) from a channel file's name."""
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    me, other = bool(ROLE_ME.search(stem)), bool(ROLE_OTHER.search(stem))
    if me and not other:
        return "me"
    if other and not me:
        return "other"
    if ROLE_COMBINED.search(stem):
        return "combined"
    return ""


def assign_roles(names: list[str]) -> dict:
    """{name: me|other|combined|""} for a recording's parts: the named ones first, then the unnamed ones in name order
    fill whichever side is still empty (first = me). A side taken twice keeps only its first file (the rest "")."""
    out = {n: part_role(n) for n in names}
    taken = {}
    for n in sorted(names):
        r = out[n]
        if r in ("me", "other"):
            if r in taken:
                out[n] = ""
            else:
                taken[r] = n
    for n in sorted(names):
        if out[n] == "":
            for side in ("me", "other"):
                if side not in taken:
                    out[n], taken[side] = side, n
                    break
    return out


def is_audio(path: str) -> bool:
    name = os.path.basename(path)
    return not name.startswith(".") and os.path.splitext(name)[1][1:].lower() in AUDIO_EXTS


def group_key(path: str, generic_dirs: set) -> str:
    d, name = os.path.split(path)
    if d in generic_dirs:
        return d + "/"
    stem = os.path.splitext(name)[0]
    return d + "/" + (CHANNEL_WORD.sub("", stem) or stem).lower()


def primary_rank(path: str) -> tuple:
    stem = os.path.splitext(os.path.basename(path))[0]
    if GENERIC.match(stem):
        return (0 if "mix" in stem.lower() else 1, path)
    if CHANNEL_FILE.search(stem) or part_role(path) in ("me", "other"):
        return (4, path)
    if ROLE_COMBINED.search(stem):
        return (3, path)
    return (2, path)


def group_recordings(paths: list[str]) -> list[dict]:
    """[{primary, parts: [path], roles: {part name: role}}] from a flat list of audio files (any order)."""
    files = sorted(p for p in paths if is_audio(p))
    generic_dirs = {os.path.dirname(p) for p in files if GENERIC.match(os.path.splitext(os.path.basename(p))[0])}
    groups: dict[str, list[str]] = {}
    for p in files:
        groups.setdefault(group_key(p, generic_dirs), []).append(p)
    out = []
    for key in sorted(groups):
        members = sorted(groups[key], key=primary_rank)
        primary, parts = members[0], sorted(members[1:])
        out.append({"primary": primary, "parts": parts,
                    "roles": assign_roles([os.path.basename(x) for x in parts]) if parts else {}})
    return sorted(out, key=lambda g: g["primary"])


def scan_groups(root: str, max_depth: int = MAX_DEPTH) -> list[dict]:
    files: list[str] = []
    root = root.rstrip("/")
    base_depth = root.count("/")
    for d, dirs, names in os.walk(root):
        if d.count("/") - base_depth >= max_depth:
            dirs[:] = []
        dirs[:] = [x for x in dirs if not SKIP_DIRS.match(x) and not x.startswith(".")]
        files += [os.path.join(d, f) for f in names if is_audio(f)]
    return group_recordings(files)


def may_delete_group(primary: tuple, parts: list[tuple], status: Optional[dict], now: Optional[dict] = None) -> bool:
    """The whole recording may go only when the primary passes may_delete AND every part (name, size, md5) the phone
    holds is listed by the server with a verified Drive copy of the same size + md5 (now: path -> (size, md5) re-read
    right before deleting)."""
    size, md5 = primary[1], primary[2]
    now = now or {}
    ns, nm = now.get(primary[0], (None, None))
    if not may_delete(size, md5, status, ns, nm):
        return False
    srv = {str(p.get("md5") or "").lower(): p for p in (status or {}).get("parts") or [] if isinstance(p, dict)}
    for name, psize, pmd5 in parts:
        p = srv.get((pmd5 or "").lower())
        if not p or not p.get("drive_ok"):
            return False
        try:
            if int(p.get("drive_size")) != int(psize) or int(p.get("size")) != int(psize):
                return False
        except (TypeError, ValueError):
            return False
        if str(p.get("drive_md5") or "").lower() != (pmd5 or "").lower():
            return False
        if name in now and (int(now[name][0] or -1) != int(psize) or str(now[name][1] or "").lower() != pmd5.lower()):
            return False
    return True
