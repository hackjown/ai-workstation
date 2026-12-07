"""v4.0.27 (branch callrec-local-asr) 通话录音 › 分声道转写 (TrollRecorder 正式版「保留通道」):

1. grouping (callrec_scan.group_recordings, mirrored by CallRecorder.swift): a folder with audio.mixed.* = one recording
   with all its audio files; elsewhere names differing only by a channel word; roles mic/... = 我, speaker/... = 对方,
   unknown pair = first by name is 我.
2. stereo split: one two-channel file -> left = 我, right = 对方 (ffmpeg pan), 16 kHz mono wav each.
3. both sides transcribed apart and merged by sentence time into 「我：」/「对方：」; 交换我/对方 flips them.
4. single-channel recordings fall back to the old path (cam++ 说话人A/B); a silent / failed side is noted.
5. the whole group is archived and deleted together: delete_ok needs every channel file's Drive copy verified.
6. nothing of the call (text, file contents) reaches the log; temp files never outlive a run.
"""
import asyncio
import json
import logging
import math
import os
import re
import struct
import subprocess
import wave

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiw_api import callrec as CR
from aiw_api import callrec_scan as SC
from aiw_api import callrec_split as SP
from aiw_api.crypto import SecretBox
from aiw_api.oauth import manager
from aiw_api.store import Store

from test_v4024_call_recording import ROOT, FakeDrive, FakeLLM, md5
from test_v4027_callrec_local_asr import SENTENCES, FakeChannel, _mk

FF = pytest.mark.skipif(not (os.path.exists("/usr/bin/ffmpeg") or __import__("shutil").which("ffmpeg")),
                        reason="needs ffmpeg")
IOS = ROOT / "apps/ios/Sources"
MIC = [(0.0, 1.0), (3.0, 4.0)]      # 我 talks at 0-1 s and 3-4 s
SPK = [(1.5, 2.5)]                   # 对方 at 1.5-2.5 s
SAYS = {"喂，你好。": 0.0, "我是张总，合同尾款下周二打款。": 1.5, "好的，再见。": 3.0}


def tone(path, segs, secs=5.0, rate=16000, freq=440, right=None):
    """A wav: a sine during segs (left / mono); right = segs for a second channel (stereo)."""
    nch = 2 if right is not None else 1
    frames = bytearray()
    for i in range(int(secs * rate)):
        t = i / rate
        v = [int(9000 * math.sin(2 * math.pi * freq * t)) if any(a <= t < b for a, b in segs) else 0]
        if right is not None:
            v.append(int(9000 * math.sin(2 * math.pi * 660 * t)) if any(a <= t < b for a, b in right) else 0)
        frames += struct.pack("<" + "h" * nch, *v)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return str(path)


def m4a(src, dst):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-c:a", "aac", "-b:a", "64k", dst],
                   check=True)
    return dst


def said(start):
    return min(SAYS, key=lambda k: abs(SAYS[k] - start))


class SplitASR:
    """A transcriber with sentence times: each speech region of a side is one sentence (text by when it starts)."""

    def __init__(self, fail_side=None, text="说话人A：喂。\n说话人B：你好。"):
        self.fail_side, self.text, self.calls, self.sides = fail_side, text, 0, []

    async def channel(self, path, lv):
        side = "me" if "side-me" in path else "other"
        self.sides.append(side)
        assert os.path.exists(path) and lv["regions"]
        if self.fail_side in (side, "both"):
            raise CR.StepFail(f"上游 503（{side}）")
        return [{"start": s, "end": e, "text": said(s), "unit": "s"} for s, e in lv["regions"]]

    async def __call__(self, path):
        self.calls += 1
        return self.text


@pytest.fixture
def env(tmp_path, monkeypatch):
    drive = FakeDrive()
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(drive.handler))
    store = Store(str(tmp_path / "c.db"))
    secrets = SecretBox(store, str(tmp_path))
    conns = manager(store, secrets)
    conns.set_provider_client("google", "cid.apps.googleusercontent.com", "sek")
    scope = "openid https://www.googleapis.com/auth/drive.readonly https://www.googleapis.com/auth/drive.file"
    conns.save({"id": "google", "connector": "gmail", "name": "Google", "method": "native", "provider": "google",
                "services": ["gmail", "gdrive"], "status": "ok", "scope": scope})
    secrets.put_json("oauth_tok_google", {"access_token": "tok-1", "refresh_token": "r", "expires_at": 4e9, "scope": scope})
    asr = SplitASR()
    app = FastAPI()
    tmp = tmp_path / "tmp"
    svc = CR.mount(app, store, secrets, None, lambda: None, conns=conns, llm=FakeLLM(), transcriber=asr, tmp_dir=str(tmp),
                   local=CR.LocalTranscriber(store, None))
    store.kv_set(CR.SETTINGS_KEY, {"asr_mode": "omni"})
    with TestClient(app) as c:
        yield {"svc": svc, "store": store, "drive": drive, "asr": asr, "tmp": tmp, "c": c, "dir": tmp_path}


def wait(svc):
    import time
    time.sleep(0.02)
    for _ in range(1000):
        if all(t.done() for t in svc.running.values()):
            return
        time.sleep(0.02)
    raise AssertionError("processing did not finish")


def group_files(d, mic=MIC, spk=SPK, silent_spk=False):
    d.mkdir(parents=True, exist_ok=True)
    mixed = tone(d / "mixed.wav", mic + spk)
    a = tone(d / "audio.mic.caf", mic)
    b = tone(d / "audio.speaker.caf", [] if silent_spk else spk, freq=660)
    return {"audio.mixed.m4a": open(mixed, "rb").read(), "audio.mic.caf": open(a, "rb").read(),
            "audio.speaker.caf": open(b, "rb").read()}


def send_group(c, files, primary="audio.mixed.m4a", stage=None):
    pdata = files[primary]
    parts = [{"name": n, "md5": md5(b), "size": len(b)} for n, b in files.items() if n != primary]
    for n, b in files.items():
        if n == primary or (stage is not None and n not in stage):
            continue
        r = c.post("/api/callrec/upload_part", params={"group": md5(pdata), "md5": md5(b), "size": len(b), "name": n},
                   content=b)
        assert r.status_code == 200, r.text
    return c.post("/api/callrec/upload", params={"md5": md5(pdata), "size": len(pdata), "name": primary,
                                                 "recorded_at": 1796536500.0, "duration": 5,
                                                 "parts": json.dumps(parts)}, content=pdata)


# --------------------------------------------------------------------------------------------- 1. grouping
def test_grouping_and_roles(tmp_path):
    r = tmp_path / "Recordings"
    files = ["2026-12-06/88/audio.mixed.m4a", "2026-12-06/88/audio.mic.caf", "2026-12-06/88/audio.speaker.caf",
             "2026-12-06/89/audio.mixed.m4a",                                             # mono only
             "2026-12-06/90/audio.mixed.m4a", "2026-12-06/90/0.caf", "2026-12-06/90/1.caf",   # unnamed channel files
             "flat/13800138000_1015.m4a", "flat/13800138000_1015_mic.caf", "flat/13800138000_1015-speaker.caf",
             "flat/wechat_黄艳.caf", "flat/notes.plist", ".Trash/old.m4a", "flat/.hidden.m4a"]
    for f in files:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        (r / f).write_bytes(b"x")
    gs = {os.path.relpath(g["primary"], r): (sorted(os.path.basename(p) for p in g["parts"]), g["roles"])
          for g in SC.scan_groups(str(r))}
    assert gs == {
        "2026-12-06/88/audio.mixed.m4a": (["audio.mic.caf", "audio.speaker.caf"],
                                          {"audio.mic.caf": "me", "audio.speaker.caf": "other"}),
        "2026-12-06/89/audio.mixed.m4a": ([], {}),
        "2026-12-06/90/audio.mixed.m4a": (["0.caf", "1.caf"], {"0.caf": "me", "1.caf": "other"}),
        "flat/13800138000_1015.m4a": (["13800138000_1015-speaker.caf", "13800138000_1015_mic.caf"],
                                      {"13800138000_1015-speaker.caf": "other", "13800138000_1015_mic.caf": "me"}),
        "flat/wechat_黄艳.caf": ([], {}),
    }
    # the older primary-only scan is unchanged (channel files are never recordings of their own)
    assert all("mic" not in p and "speaker" not in p for p in SC.scan(str(r)))
    for n, role in [("audio.local.m4a", "me"), ("audio.remote.m4a", "other"), ("rec_uplink.caf", "me"),
                    ("rec_downlink.caf", "other"), ("通话_麦克风.m4a", "me"), ("通话_扬声器.m4a", "other"),
                    ("audio.combined.m4a", "combined"), ("audio.x.m4a", "")]:
        assert SC.part_role(n) == role, n
    # one named side + one unknown: the unknown one takes the free side
    assert SC.assign_roles(["audio.speaker.caf", "audio.zz.caf"]) == {"audio.speaker.caf": "other", "audio.zz.caf": "me"}
    # sides() honours 交换我/对方
    parts = [{"path": "/a", "name": "audio.mic.caf"}, {"path": "/b", "name": "audio.speaker.caf"}]
    assert [p["path"] for p in SP.sides(parts)] == ["/a", "/b"]
    assert [p["path"] for p in SP.sides(parts, swap=True)] == ["/b", "/a"]
    assert SP.sides(parts[:1]) is None


# --------------------------------------------------------------------------------------------- 2. stereo split
@FF
def test_stereo_split_levels_and_swap(tmp_path):
    src = m4a(tone(tmp_path / "st.wav", MIC, right=SPK), str(tmp_path / "audio.mixed.m4a"))

    async def go(swap):
        w = tmp_path / ("w1" if swap else "w0")
        w.mkdir()
        assert await SP.channels(src) == 2
        plan = await SP.prepare(src, [], str(w), swap)
        lm, lo = await SP.levels(plan["me"]), await SP.levels(plan["other"])
        with wave.open(plan["me"]) as f:
            assert (f.getnchannels(), f.getframerate()) == (1, 16000)
        return plan, lm, lo
    plan, lm, lo = asyncio.run(go(False))
    assert plan["mode"] == "stereo" and plan["src"] == {"me": "左声道", "other": "右声道"}
    starts = lambda lv: [round(s) for s, _ in lv["regions"]]   # noqa: E731
    assert starts(lm) == [0, 3] and starts(lo) == [2] and not SP.silent(lm) and not SP.silent(lo)
    assert abs(lm["speech_s"] - 2.0) < 0.3 and abs(lo["speech_s"] - 1.0) < 0.3
    plan2, lm2, lo2 = asyncio.run(go(True))
    assert starts(lm2) == [2] and starts(lo2) == [0, 3] and plan2["src"]["me"] == "右声道"
    # a mono file is not split
    mono = tone(tmp_path / "mono.wav", MIC)
    (tmp_path / "w2").mkdir()
    assert asyncio.run(SP.prepare(mono, [], str(tmp_path / "w2"))) is None
    # silence detection on a silent side
    sil = tone(tmp_path / "sil.wav", [])
    assert SP.silent(asyncio.run(SP.levels(sil)))


def test_utterances_and_levels_parsing():
    out = ("[silencedetect] silence_start: 1.02\n[silencedetect] silence_end: 3.01 | silence_duration: 2\n"
           "[silencedetect] silence_start: 4.0\n[Parsed_volumedetect_1] max_volume: -8.2 dB\n")
    lv = SP.parse_levels(out, 5.0)
    assert lv["regions"] == [(0.0, 1.02), (3.01, 4.0)] and lv["max_db"] == -8.2 and abs(lv["speech_s"] - 2.01) < 1e-6
    assert SP.parse_levels("max_volume: -inf dB", 2.0)["max_db"] == -120.0
    u = SP.utterances([(0.0, 1.0), (1.5, 2.0), (5.0, 100.0)], 100.0)
    assert u[0] == (0.0, 2.25)                       # a short pause bridged, padded
    assert all(e - s <= SP.UTT_MAX + 2 * SP.UTT_PAD for s, e in u) and len(u) == 4


# --------------------------------------------------------------------------------------------- 3. merge
def test_merge_orders_by_time_and_joins():
    me = SP.norm_sentences([{"start": 0, "end": 900, "text": "喂，"}, {"start": 1000, "end": 1500, "text": "你好。"},
                            {"start": 5000, "end": 6000, "text": "说话人A：好的。"}])        # FunASR: ms; label dropped
    other = SP.norm_sentences([{"start": 2.0, "end": 4.0, "text": "我是张总。", "unit": "s"},
                               {"start": 6.5, "end": 7.0, "text": "  ", "unit": "s"}])
    assert SP.merge(me, other) == "我：喂，你好。\n对方：我是张总。\n我：好的。"
    assert SP.merge(me[:1], [], ["对方这一路几乎没有声音，可能没录到"]) == "（对方这一路几乎没有声音，可能没录到）\n我：喂，"
    # same start: 我 first
    assert SP.merge([{"start": 1, "text": "a"}], [{"start": 1, "text": "b"}]) == "我：a\n对方：b"


# --------------------------------------------------------------------------------------------- 4. end to end
@FF
def test_two_channel_files_end_to_end_archived_and_deletable(env):
    c, svc, drive = env["c"], env["svc"], env["drive"]
    files = group_files(env["dir"] / "g")
    r = send_group(c, files)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    wait(svc)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["transcript_ok"] and st["summary_ok"] and st["drive_ok"] and st["delete_ok"], st
    assert st["channels"]["mode"] == "files" and st["channels"]["src"] == {"me": "audio.mic.caf", "other": "audio.speaker.caf"}
    assert sorted(p["role"] for p in st["parts"]) == ["me", "other"] and all(p["drive_ok"] for p in st["parts"])
    tr = c.get(f"/api/callrec/items/{rid}").json()["transcript"]
    assert tr == "我：喂，你好。\n对方：我是张总，合同尾款下周二打款。\n我：好的，再见。"
    assert env["asr"].calls == 0 and sorted(env["asr"].sides) == ["me", "other"]
    names = sorted(f["name"] for f in drive.files.values() if not f.get("mimeType", "").endswith("folder"))
    base = names[0][:-len(".m4a")]
    assert re.fullmatch(r"通话录音_\d{8}_\d{6}", base) and names == [base + ".m4a", base + "_对方.caf", base + "_我.caf"]
    for p in st["parts"]:   # the archived copy is that very file
        f = next(f for f in drive.files.values() if (f.get("appProperties") or {}).get("aiw_md5") == p["md5"])
        assert f["_data"] == files[p["name"]]
    assert os.listdir(env["tmp"]) == []          # primary, channel files, split wavs: all gone
    s = c.get("/api/callrec/settings").json()["split"]
    assert s["last"]["mode"] == "files" and s["swap"] is False and "保留通道" in s["hint"]


@FF
def test_swap_setting_flips_me_and_other(env):
    c, svc = env["c"], env["svc"]
    assert c.put("/api/callrec/settings", json={"swap_channels": True}).json()["split"]["swap"] is True
    rid = send_group(c, group_files(env["dir"] / "g")).json()["id"]
    wait(svc)
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert d["transcript"] == "对方：喂，你好。\n我：我是张总，合同尾款下周二打款。\n对方：好的，再见。"
    assert d["state"]["channels"]["swap"] is True


@FF
def test_stereo_file_end_to_end(env):
    c, svc = env["c"], env["svc"]
    data = open(m4a(tone(env["dir"] / "st.wav", MIC, right=SPK), str(env["dir"] / "x.m4a")), "rb").read()
    r = c.post("/api/callrec/upload", params={"md5": md5(data), "size": len(data), "name": "audio.mixed.m4a",
                                              "recorded_at": 1796536500.0}, content=data)
    rid = r.json()["id"]
    wait(svc)
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert d["state"]["channels"]["mode"] == "stereo" and d["state"]["delete_ok"] and d["state"]["parts"] == []
    assert d["transcript"] == "我：喂，你好。\n对方：我是张总，合同尾款下周二打款。\n我：好的，再见。"


@FF
def test_single_channel_falls_back_to_speaker_labels(env):
    c, svc = env["c"], env["svc"]
    files = group_files(env["dir"] / "g")
    files.pop("audio.speaker.caf")             # mixed + only the microphone: cannot split
    rid = send_group(c, files).json()["id"]
    wait(svc)
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert d["transcript"] == "说话人A：喂。\n说话人B：你好。" and env["asr"].calls == 1 and env["asr"].sides == []
    assert d["state"]["channels"]["mode"] == "mono"
    assert d["state"]["delete_ok"] and [p["drive_ok"] for p in d["state"]["parts"]] == [True]   # still archived
    # a plain mono recording without parts: the old path, nothing else
    data = open(tone(env["dir"] / "m.wav", MIC), "rb").read()
    r = c.post("/api/callrec/upload", params={"md5": md5(data), "size": len(data), "name": "audio.mixed.m4a"}, content=data)
    wait(svc)
    assert c.get(f"/api/callrec/items/{r.json()['id']}").json()["state"]["channels"]["mode"] == "mono"


@FF
def test_silent_side_and_failed_side_are_noted(env):
    c, svc = env["c"], env["svc"]
    rid = send_group(c, group_files(env["dir"] / "g", silent_spk=True)).json()["id"]
    wait(svc)
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert d["transcript"] == "（对方这一路几乎没有声音，可能没录到）\n我：喂，你好。好的，再见。"
    assert d["state"]["transcript_ok"] and env["asr"].sides == ["me"]
    # one side's transcription fails: the other side is kept, the failure named
    env["asr"].fail_side = "other"
    rid2 = send_group(c, group_files(env["dir"] / "h", mic=[(0.0, 1.2)], spk=[(2.0, 3.0)])).json()["id"]
    wait(svc)
    t2 = c.get(f"/api/callrec/items/{rid2}").json()["transcript"]
    assert t2.startswith("（对方这一路转写失败：上游 503（other）") and t2.endswith("我：喂，你好。")
    # both fail: a failed transcription (back-off, the phone keeps every file)
    env["asr"].fail_side = "both"
    rid3 = send_group(c, group_files(env["dir"] / "k", mic=[(0.0, 0.8)], spk=[(2.0, 2.6)])).json()["id"]
    wait(svc)
    st = c.get(f"/api/callrec/items/{rid3}/status").json()
    assert not st["transcript_ok"] and not st["delete_ok"] and st["asr_fails"] == 1 and "两路都转写失败" in st["error"]
    assert os.listdir(env["tmp"]) == []


@FF
def test_local_split_runs_funasr_without_campp(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    ch = env["chan"]
    with TestClient(env["app"]) as c:
        rid = send_group(c, group_files(tmp_path / "g")).json()["id"]
        wait(env["svc"])
        d = c.get(f"/api/callrec/items/{rid}").json()
    subs = [x for x in ch.cmds if " submit " in x]
    assert len(subs) == 2 and all(x.endswith(" -1") for x in subs)          # speakers=-1: no cam++ on either side
    assert len(ch.pushed) == 2 and all(p.endswith(".wav") for p in ch.pushed) and ch.fs == {}
    lines = d["transcript"].split("\n")
    assert "说话人" not in d["transcript"] and [ln.split("：")[0] for ln in lines][:4] == ["我", "对方", "我", "对方"]
    assert d["state"]["channels"]["mode"] == "files" and d["state"]["delete_ok"] and env["omni"].calls == 0
    assert os.listdir(env["tmp"]) == []


def test_omni_side_goes_utterance_by_utterance(tmp_path, monkeypatch):
    seen = []

    async def one(self, ep, data, fmt, prompt=""):
        with wave.open(__import__("io").BytesIO(data)) as w:
            seen.append((round(w.getnframes() / 16000, 1), prompt))
        return f"第{len(seen)}句"
    monkeypatch.setattr(CR.Transcriber, "_one", one)
    monkeypatch.setattr(CR.Transcriber, "endpoint", lambda self: {"base": "http://x", "key": "k", "model": "qwen3.8-omni-flash"})
    wav = tone(tmp_path / "me.wav", MIC)
    lv = {"duration": 5.0, "regions": [(0.0, 1.0), (3.0, 4.0)]}
    rows = asyncio.run(CR.Transcriber(None, None).channel(wav, lv))
    assert [(r["start"], r["unit"]) for r in rows] == [(0.0, "s"), (2.75, "s")]
    assert [abs(a - b) < 0.11 for a, b in zip(sorted(x[0] for x in seen), [1.25, 1.5])] == [True, True]
    assert all(p == SP.ONE_SPEAKER_PROMPT for _, p in seen)
    assert "不要标注说话人" in SP.ONE_SPEAKER_PROMPT


# --------------------------------------------------------------------------------------------- 5. delete the group
@FF
def test_group_delete_gate(env):
    c, svc = env["c"], env["svc"]
    files = group_files(env["dir"] / "g")
    # the recording's upload names channel files that never arrived: refused, nothing kept
    r = send_group(c, files, stage={"audio.mic.caf"})
    assert r.status_code == 409 and "audio.speaker.caf" in r.json()["detail"]
    rid = send_group(c, files).json()["id"]
    wait(svc)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["delete_ok"]
    pm = {p["name"]: p for p in st["parts"]}
    mixed = files["audio.mixed.m4a"]
    local = [(n, len(b), md5(b)) for n, b in files.items() if n != "audio.mixed.m4a"]
    prim = ("audio.mixed.m4a", len(mixed), md5(mixed))
    assert SC.may_delete_group(prim, local, st)
    assert not SC.may_delete_group(prim, local, st, now={"audio.mic.caf": (len(files["audio.mic.caf"]), "0" * 32)})
    assert not SC.may_delete_group(prim, local + [("audio.extra.caf", 3, "f" * 32)], st)   # a file the server never saw
    # a channel file whose Drive copy is gone: no deleting, the phone sends the group again
    gone = next(k for k, f in env["drive"].files.items()
                if (f.get("appProperties") or {}).get("aiw_md5") == pm["audio.speaker.caf"]["md5"])
    env["drive"].files.pop(gone)
    svc.set_part(rid, pm["audio.speaker.caf"]["md5"], drive_ok=False)
    st2 = c.get(f"/api/callrec/items/{rid}/status").json()
    assert not st2["delete_ok"] and st2["need_audio"] and not SC.may_delete_group(prim, local, st2)
    assert c.post(f"/api/callrec/items/{rid}/deleted", json={"md5": md5(mixed)}).status_code == 409
    # re-sent: the transcript is kept (not transcribed again), only the missing copy is archived
    n = len(env["asr"].sides)
    send_group(c, files)
    wait(svc)
    st3 = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st3["delete_ok"] and len(env["asr"].sides) == n
    assert c.post(f"/api/callrec/items/{rid}/deleted", json={"md5": md5(mixed)}).status_code == 200
    # a recording first seen without its channel files: /check with them makes it need the audio again
    data = open(tone(env["dir"] / "m.wav", MIC, freq=500), "rb").read()
    rid4 = c.post("/api/callrec/upload", params={"md5": md5(data), "size": len(data), "name": "audio.mixed.m4a"},
                  content=data).json()["id"]
    wait(svc)
    assert c.get(f"/api/callrec/items/{rid4}/status").json()["delete_ok"]
    chk = c.post("/api/callrec/check", json={"md5": md5(data), "size": len(data),
                                             "parts": [{"name": "audio.mic.caf", "md5": "a" * 32, "size": 9}]}).json()
    assert chk["need_audio"] and not chk["delete_ok"] and chk["parts"][0]["name"] == "audio.mic.caf"
    assert os.listdir(env["tmp"]) == []


def test_staged_parts_are_swept(tmp_path):
    store = Store(str(tmp_path / "c.db"))
    svc = CR.CallRec(store, None, None, FakeLLM(), lambda p: None, FakeDrive(), str(tmp_path / "t"))
    old = tmp_path / "t" / f"part-{'a' * 32}-{'b' * 32}.staged"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    new = tmp_path / "t" / f"part-{'a' * 32}-{'c' * 32}.staged"
    new.write_bytes(b"x")
    svc.sweep_staged()
    assert not old.exists() and new.exists()
    assert CR.CallRec.clean_parts([{"name": "a.caf", "md5": "a" * 32, "size": 1}, {"name": "x.txt", "md5": "b" * 32, "size": 1},
                                   {"name": "p.caf", "md5": "c" * 32, "size": 1}, {"name": "dup.caf", "md5": "a" * 32, "size": 1},
                                   {"name": "../../etc/b.m4a", "md5": "d" * 32, "size": 2}], "c" * 32) == \
        [{"name": "a.caf", "md5": "a" * 32, "size": 1}, {"name": "b.m4a", "md5": "d" * 32, "size": 2}]


# --------------------------------------------------------------------------------------------- 6. privacy + wiring
@FF
def test_nothing_of_the_call_is_logged(env, caplog):
    caplog.set_level(logging.DEBUG)
    c, svc = env["c"], env["svc"]
    rid = send_group(c, group_files(env["dir"] / "g")).json()["id"]
    wait(svc)
    assert c.get(f"/api/callrec/items/{rid}").json()["transcript"]
    # the server's own log (httpx's TestClient request lines are the test client, not aiw)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("aiw"))
    assert "callrec split: mode=files" in ours
    for words in list(SAYS) + ["合同尾款", "audio.mic.caf", "audio.speaker.caf", "张总"]:
        assert words not in ours, words
    logs = [ln for ln in (ROOT / "services/api/aiw_api/callrec_split.py").read_text().splitlines()
            if re.search(r"\blog\.(info|warning|error|debug|exception)\(", ln)]
    assert logs
    for ln in logs:
        for bad in ("text", "name", "str(e)", "transcript", "notes)"):
            assert bad not in ln, ln


def test_vm_server_one_voice_mode(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("asr_server", ROOT / "deploy/vm/asr-server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.VER >= 2
    monkeypatch.setattr(m, "JOBS", tmp_path)
    svc = m.Service()
    (tmp_path / "j.wav").write_bytes(b"RIFF")
    assert svc.submit(str(tmp_path / "j.wav"), "j", -1)["ok"] and svc.q.get_nowait()[2] == -1
    assert svc.submit(str(tmp_path / "j.wav"), "k", -7)["ok"] and svc.q.get_nowait()[2] == -1

    class Model:
        def __init__(self):
            self.spk_model, self.kwargs, self.calls = object(), {"ncpu": 4}, []

        def generate(self, **kw):
            self.calls.append((self.spk_model, dict(kw)))
            return [{"text": "你好。", "sentence_info": [{"text": "你好。", "start": 120, "end": 900}]}]
    e = m.Engine()
    e.model, e.state = Model(), "ready"
    out = e._one_voice("x.wav")
    assert out[0]["sentence_info"][0]["start"] == 120
    mono = e._mono
    assert mono.spk_model is None and mono.kwargs["sentence_timestamp"] is True and e.model.spk_model is not None
    assert mono.calls[0][1]["sentence_timestamp"] is True and mono.calls[0][1].get("return_spk_res") is False
    sh = (ROOT / "deploy/vm/asr-setup.sh").read_text()
    assert 'submit "${2:?file}" "${3:?job}" "${4:-}"' in sh and "speakers" in sh and "srv_ver" in sh


def test_clients_wiring():
    cr = (IOS / "CallRecorder.swift").read_text()
    for k in ("/api/callrec/upload_part", 'name: "parts"', '"parts": partsBody', "static func group(", "mayDeleteParts(",
              "deleteFiles(", "channelCount(", "roleMe", "roleOther", "splitInfo", "groupMtime"):
        assert k in cr, k
    # same role words as callrec_scan
    for w in ("mic|microphone|local|self|me|uplink|input|麦克风|本机|我", "speaker|remote|other|peer|downlink|output|扬声器|对方"):
        assert w in cr and w in SC.ROLE_ME.pattern + SC.ROLE_OTHER.pattern, w
    # the parts gate comes before anything is removed, the recording itself goes last
    i_gate, i_parts, i_main = cr.index("mayDeleteParts(parts"), cr.index("deleteFiles(parts"), cr.index("deleteFile(path)")
    assert i_gate < i_parts < i_main
    view = (IOS / "CallRecorderView.swift").read_text()
    for k in ("交换我/对方", "swap_channels", "保留通道", "检测到分声道", "splitSection"):
        assert k in view, k
    js = (ROOT / "apps/web/callrec.js").read_text()
    for k in ("crSwap", "swap_channels", "交换我/对方", "检测到分声道", "splitBox"):
        assert k in js, k
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    assert "cmdCallrecRm(NSArray" in helper and "for (int i = 2; i < argc; i++)" in helper
