"""v4.0.23 语音转文字回读 (voice readback).

A call user says 「把黄艳的语音转成文字」: the call hands an iPhone task to aiw (create_aiw_task target=iphone). In
4.0.22 the phone agent converted the voice on the phone and ended with done(summary="已将语音转为文字"), so the call
heard 「任务已完成」 and nobody ever read the transcript out. This module is what both sides need to agree on:

* is_voice_goal(goal): the task is about reading / converting a WeChat voice message;
* the done summary's shape for such a task: one line per voice 「黄艳说：<转写原文>」, or 「转文字失败：<原因>」;
* parse_summary(summary) -> [(sender, transcript)] and failed_summary(summary) for the call side (aiw_api/omni_call),
  which reads the transcript out (「黄艳说：……」, then 「怎么回？」) or says why it failed;
* DONE_NOTE: the one-time rejection note the loop gives a done whose summary carries neither.
"""
from __future__ import annotations

import re

_VOICE = r"(?:语音|voice)"
_WANT = (r"(?:转(?:成|为|换成|换为)?\s*文字|转文|文字|说了?(?:些)?(?:什么|啥)|讲了?(?:些)?(?:什么|啥)|内容|念|读|听)")
_GOAL_RE = re.compile(rf"{_VOICE}.{{0,40}}?{_WANT}|{_WANT}.{{0,20}}?{_VOICE}|转文字", re.I | re.S)

# 「黄艳说：你好」 / 「黄艳说「你好」」 / 「黄艳说:"你好"」; a list may number its lines (1. / 1、 / - )
_LINE_RE = re.compile(r"(?:^|(?<=[。！!？?：:\s]))\s*(?:[-*•·]|\d{1,2}[.、)）])?\s*(?:「)?(?P<s>[^\s：:，,。「」\"“”]{1,24}?)(?:」)?\s*说\s*"
                      r"(?:[:：]\s*[「\"“]?|[「\"“])(?P<t>.+?)[」\"”]?\s*$")
_FAIL_RE = re.compile(r"转文字失败|转换失败|没(?:能|有)?转(?:成|出)|无法(?:识别|转换|转文字)|未(?:能)?识别|识别失败|"
                      r"没找到.{0,12}语音|找不到.{0,12}语音|没有.{0,6}语音")
_NOT_SENDERS = {"用户", "我", "你", "语音", "内容", "原文", "结果", "任务"}

DONE_NOTE = ("REJECTED: this task is to read / convert a WeChat voice message to text, but your done summary does not carry "
             "the transcript. Read the converted text from the voice bubble's label in the latest tree (call device_ui_tree "
             "again if it is not there yet), then call done with summary lines exactly like 「黄艳说：<转写原文>」 (the "
             "original words, not a summary). If it really could not be converted, call done with "
             "summary=\"转文字失败：<原因>\".")


def is_voice_goal(goal: str) -> bool:
    g = str(goal or "")
    return bool(g) and bool(_GOAL_RE.search(g)) and ("语音" in g or "转文字" in g or "voice" in g.lower())


def parse_summary(summary: str) -> list:
    """[(sender, transcript)] for every 「某某说：原文」 line of a done summary / task result."""
    out = []
    for ln in re.split(r"[\n；;]+", str(summary or "")):
        m = _LINE_RE.search(ln)
        if not m:
            continue
        s, t = m.group("s").strip(), m.group("t").strip().strip("「」\"“” ")
        if not t or s in _NOT_SENDERS or len(t) < 1:
            continue
        out.append((s, t))
    return out


def failed_summary(summary: str) -> bool:
    return bool(_FAIL_RE.search(str(summary or "")))


def done_ok(summary: str) -> bool:
    """A done summary a voice task may end with: a transcript line or a stated failure."""
    return bool(parse_summary(summary)) or failed_summary(summary)


__all__ = ["is_voice_goal", "parse_summary", "failed_summary", "done_ok", "DONE_NOTE"]
