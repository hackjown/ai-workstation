"""Schedules for routines: 5-field cron ("0 9 * * 1-5"), "every 30m" / "every 2h",
or "daily 09:00". Evaluated in AIW_TZ (default Asia/Shanghai)."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo


def tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("AIW_TZ", "Asia/Shanghai"))


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
        if part in ("*", ""):
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        if a < lo or b > hi or a > b:
            raise ValueError(f"cron field out of range: {spec}")
        out.update(range(a, b + 1, step))
    return out


def validate(schedule: str) -> str:
    next_run(schedule, datetime.now(tz()).timestamp())
    return schedule.strip()


def next_run(schedule: str, after_ts: float) -> float:
    s = (schedule or "").strip().lower()
    m = re.fullmatch(r"every\s+(\d+)\s*(m|min|minutes?|h|hours?)", s)
    if m:
        n = int(m.group(1)) * (60 if m.group(2).startswith("h") else 1)
        if n < 5:
            raise ValueError("minimum interval is 5 minutes")
        return after_ts + n * 60
    m = re.fullmatch(r"daily\s+(\d{1,2}):(\d{2})", s)
    if m:
        s = f"{int(m.group(2))} {int(m.group(1))} * * *"
    parts = s.split()
    if len(parts) != 5:
        raise ValueError("schedule must be cron (5 fields), 'every 30m' or 'daily 09:00'")
    mins, hours, dom, mon, dow = (_field(parts[0], 0, 59), _field(parts[1], 0, 23), _field(parts[2], 1, 31),
                                  _field(parts[3], 1, 12), _field(parts[4].replace("7", "0"), 0, 6))
    t = datetime.fromtimestamp(after_ts, tz()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        if (t.minute in mins and t.hour in hours and t.day in dom and t.month in mon
                and (t.weekday() + 1) % 7 in dow):
            return t.timestamp()
        t += timedelta(minutes=1)
    raise ValueError("schedule never fires")


# ------------------------------------------------------------------ v4.0.0: a schedule said in words
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NUM = r"(\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_DOW = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0, "末": None}
_TIME_RE = re.compile(r"(凌晨|清晨|早上|早晨|早|上午|中午|午|下午|傍晚|晚上|晚|夜里|半夜)?\s*" + _NUM +
                      r"\s*(?:[:：点時时]|(?=\s*(?:am|pm|a\.m\.|p\.m\.)))\s*(\d{1,2}|半|一刻|三刻|[零〇一二三四五六七八九十]{1,3})?\s*分?"
                      r"\s*(am|pm|a\.m\.|p\.m\.)?", re.I)
_CRON_RE = re.compile(r"(?<![\w*/,-])((?:[\d*/,-]+\s+){4}[\d*/,-]+)(?![\w*/,-])")


def _cn_int(s: str) -> int:
    s = str(s).strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN_DIGIT.get(a, 1) if a else 1) * 10 + (_CN_DIGIT.get(b, 0) if b else 0)
    return _CN_DIGIT.get(s, -1) if len(s) == 1 else -1


def _clock(text: str) -> Optional[tuple]:
    """(hour, minute) of the first time of day in the text: 8点 / 早上7:30 / 晚上9点半 / 下午三点一刻 / 8am."""
    for m in _TIME_RE.finditer(text or ""):
        part, h, mi, ampm = m.group(1) or "", _cn_int(m.group(2)), m.group(3), (m.group(4) or "").lower()
        if not (0 <= h <= 24):
            continue
        if mi in (None, ""):
            minute = 0
        elif mi == "半":
            minute = 30
        elif mi == "一刻":
            minute = 15
        elif mi == "三刻":
            minute = 45
        else:
            minute = _cn_int(mi)
        if not (0 <= minute <= 59):
            continue
        if part in ("下午", "傍晚", "晚上", "晚", "夜里") or ampm.startswith("p"):
            if h < 12:
                h += 12
            elif part in ("晚上", "晚", "夜里") and h == 12:
                h = 0
        elif part in ("中午", "午") and h < 6:
            h += 12
        elif part == "半夜" and h == 12:
            h = 0
        elif ampm.startswith("a") and h == 12:
            h = 0
        if h == 24:
            h = 0
        return h, minute
    return None


def from_text(text: str, default_daily: bool = False) -> Optional[str]:
    """A schedule from the user's words -> 'daily 08:00' / 'every 2h' / 'every 30m' / 5-field cron; None if none.
    「每天 8 点」「每天早上7:30」「每 2 小时」「每隔30分钟」「每周一 9 点」「工作日 8:30」「0 8 * * *」.
    default_daily: a time of day alone (「8点运行」) means every day."""
    t = str(text or "").strip()
    if not t:
        return None
    low = t.lower()
    for pat in (r"every\s+\d+\s*(?:m|min|minutes?|h|hours?)\b", r"daily\s+\d{1,2}:\d{2}"):
        m = re.search(pat, low)
        if m:
            with _suppress():
                return validate(m.group(0))
    m = _CRON_RE.search(t)
    if m:
        with _suppress():
            return validate(m.group(1))
    m = re.search(r"每\s*(?:隔)?\s*(半|" + _NUM[1:-1] + r")?\s*(?:个)?\s*(小时|钟头|分钟|分)", t)
    if m and not re.search(r"(小时|钟头|分钟|分)\s*(以内|之内|内)", t[m.end():m.end() + 3]):
        n_s, unit = m.group(1), m.group(2)
        if unit in ("小时", "钟头"):
            if n_s == "半":
                return "every 30m"
            n = _cn_int(n_s) if n_s else 1
            if n > 0:
                return f"every {n}h"
        else:
            n = _cn_int(n_s) if n_s and n_s != "半" else -1
            if n >= 5:
                return f"every {n}m"
    m = re.search(r"every\s+(\d+)\s*(hour|hr|minute|min)s?", low)
    if m:
        return f"every {m.group(1)}{'h' if m.group(2).startswith('h') else 'm'}"
    if re.search(r"\bhourly\b|每小时|每个小时", low):
        return "every 1h"
    clk = _clock(t)
    dows: Optional[str] = None
    if re.search(r"工作日|周一(到|至|-|~)周五|星期一(到|至|-|~)星期五|weekdays?", t, re.I):
        dows = "1-5"
    elif re.search(r"周末|weekends?", t, re.I):
        dows = "0,6"
    else:
        days = re.findall(r"(?:每|逢)?(?:周|星期|礼拜)([一二三四五六日天])", t)
        if days and re.search(r"每\s*(?:个)?\s*(?:周|星期|礼拜)|逢(?:周|星期)", t):
            ds = sorted({_DOW[d] for d in days if _DOW.get(d) is not None})
            dows = ",".join(str(d) for d in ds) if ds else None
    if dows:
        h, mi = clk or (9, 0)
        return f"{mi} {h} * * {dows}"
    daily = re.search(r"每天|每日|天天|每早|每晚|每个?早上|每个?晚上|每天早|daily|every\s*day|each\s*day", t, re.I)
    if clk and (daily or default_daily):
        return f"daily {clk[0]:02d}:{clk[1]:02d}"
    if daily and not clk:
        if re.search(r"每晚|每个?晚上", t):
            return "daily 21:00"
        return "daily 08:00"
    return None


def describe(schedule: str) -> str:
    """'daily 08:00' -> 每天 08:00; 'every 2h' -> 每 2 小时; cron -> 按 cron「…」."""
    s = (schedule or "").strip().lower()
    m = re.fullmatch(r"daily\s+(\d{1,2}):(\d{2})", s)
    if m:
        return f"每天 {int(m.group(1)):02d}:{m.group(2)}"
    m = re.fullmatch(r"every\s+(\d+)\s*(m|min|minutes?|h|hours?)", s)
    if m:
        return f"每 {m.group(1)} {'小时' if m.group(2).startswith('h') else '分钟'}"
    parts = s.split()
    if len(parts) == 5 and parts[2] == parts[3] == "*" and parts[0].isdigit() and parts[1].isdigit():
        hm = f"{int(parts[1]):02d}:{int(parts[0]):02d}"
        if parts[4] == "*":
            return f"每天 {hm}"
        if parts[4] == "1-5":
            return f"工作日 {hm}"
        if parts[4] in ("0,6", "6,0"):
            return f"周末 {hm}"
        names = "日一二三四五六"
        with _suppress():
            ds = [names[int(x) % 7] for x in parts[4].split(",")]
            return "每周" + "、".join(ds) + f" {hm}"
    return f"按 cron「{schedule}」"


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, typ, exc, tb):
        return typ is not None and issubclass(typ, (ValueError, IndexError))
