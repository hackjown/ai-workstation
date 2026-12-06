"""v4.0.26 (branch callrec-500) 通话录音转写返回 500:

1. an HTTP error from the transcription API keeps the gateway's error code / message (scrubbed: no key, no Base64 / audio,
   <= 200 chars) in the failure reason and in ONE log line (no transcript / audio);
2. 400 / 422 / 500 -> the same audio again with a leaner body (no reasoning_effort / stream_options, then stream=false);
   the variant that works is remembered (kv callrec_asr_variant) and used first next time; never another model;
3. a failed transcription backs off per file (md5): 10 min, 30 min, 2 h, then every 6 h; /api/callrec/check answers
   need_audio=false meanwhile unless force=true (the phone's 立即处理一次); the phone keeps ONE 最近处理 row per file;
4. TrollRecorder's /var/mobile/Media/DCIM/TrollRecorder/Recordings/<date>/<id>/audio.mixed.m4a is probed (also with
   the /private prefix), shown as date + id, and allowed by the root helper's callrec-rm;
5. POST /api/callrec/test_asr: 1 s of built-in silence -> the upstream status + error.
"""
import asyncio
import json
import logging
import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from aiw_api import callrec as CR
from aiw_api import callrec_scan as SC

from test_v4024_call_recording import AUDIO, ROOT, md5, upload, wait
from test_v4025_callrec_reuse import _mk, _models_env

IOS = ROOT / "apps/ios/Sources"
KEY = "sk-secretkey1234567890abcdef"


def _env(tmp_path):
    store, secrets = _models_env(tmp_path, {"model": "qwen3.8-max", "base_url": "https://gw.example/v1"},
                                 keys={"openai_api_key": KEY})
    return store, secrets


def _ok_sse(text="你好"):
    sse = 'data: {"choices":[{"delta":{"content":"%s"}}]}\n\ndata: [DONE]\n\n' % text
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())


# --------------------------------------------------------------------------------------------- 1. error body
def test_error_detail_extracts_and_scrubs():
    b64 = "QUFB" * 40
    raw = json.dumps({"error": {"message": f"InternalError.Algo: bad input data:audio/wav;base64,{b64} key {KEY} "
                                           "Authorization: Bearer abcdefghijklmnop " + "x" * 400,
                                "code": "internal_error", "type": "server_error"}}).encode()
    d = CR.error_detail(raw)
    assert d["code"] == "internal_error" and d["message"].startswith("InternalError.Algo: bad input")
    assert len(d["message"]) <= 200 and b64 not in d["message"] and KEY not in d["message"]
    assert "abcdefghijklmnop" not in d["message"] and "base64," not in d["message"]
    # DashScope native shape, plain string error, HTML page, SSE error event
    assert CR.error_detail('{"code":"InvalidParameter","message":"reasoning_effort none is invalid","request_id":"r1"}') \
        == {"code": "InvalidParameter", "message": "reasoning_effort none is invalid"}
    assert CR.error_detail('{"error":"upstream timeout"}')["message"] == "upstream timeout"
    assert CR.error_detail(b"<html><h1>500 Internal Server Error</h1></html>")["message"] == "500 Internal Server Error"
    assert CR.error_detail('data: {"error":{"message":"boom","code":"x"}}') == {"code": "x", "message": "boom"}
    assert "api_key=***" in CR.scrub("bad api_key=abc123def")


def test_500_reason_carries_upstream_message_and_logs_one_line(tmp_path, monkeypatch, caplog):
    def h(req):
        return httpx.Response(500, json={"error": {"message": "model qwen3.8-omni-flash does not support input_audio",
                                                   "code": "unsupported"}})
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    store, secrets = _env(tmp_path)
    p = tmp_path / "a.mp3"
    p.write_bytes(AUDIO)
    caplog.set_level(logging.WARNING, logger="aiw.callrec")
    with pytest.raises(CR.StepFail) as ei:
        asyncio.run(CR.Transcriber(store, secrets)(str(p)))
    msg = str(ei.value)
    assert msg.startswith("转写接口返回 500：") and "unsupported" in msg and "does not support input_audio" in msg
    lines = [r.getMessage() for r in caplog.records if r.name == "aiw.callrec"]
    assert lines and all("HTTP 500" in ln and "unsupported" in ln for ln in lines)
    for ln in lines:
        assert KEY not in ln and "base64" not in ln and "你好" not in ln


# --------------------------------------------------------------------------------------------- 2. lean retry
def test_lean_retry_and_variant_is_remembered(tmp_path, monkeypatch):
    bodies = []

    def h(req):
        b = json.loads(req.content)
        bodies.append(b)
        if "reasoning_effort" in b or "stream_options" in b:
            return httpx.Response(500, json={"error": {"message": "Unrecognized request argument", "code": "500"}})
        return _ok_sse("段一")
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    store, secrets = _env(tmp_path)
    p = tmp_path / "a.mp3"
    p.write_bytes(AUDIO)
    tr = CR.Transcriber(store, secrets)
    assert asyncio.run(tr(str(p))) == "段一"
    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "none" and "stream_options" in bodies[0]
    lean = bodies[1]
    assert "reasoning_effort" not in lean and "stream_options" not in lean and lean["stream"] is True
    assert {b["model"] for b in bodies} == {"qwen3.8-omni-flash"}   # same model, no fallback
    assert lean["messages"][0]["content"][0]["input_audio"]["data"] == bodies[0]["messages"][0]["content"][0]["input_audio"]["data"]
    assert list((store.kv_get(CR.VARIANT_KEY) or {}).values()) == ["lean"]
    bodies.clear()
    assert asyncio.run(CR.Transcriber(store, secrets)(str(p))) == "段一"
    assert len(bodies) == 1 and "reasoning_effort" not in bodies[0]   # starts with the remembered variant


def test_nonstream_last_resort(tmp_path, monkeypatch):
    seen = []

    def h(req):
        b = json.loads(req.content)
        seen.append((b["stream"], "reasoning_effort" in b))
        if b["stream"]:
            return httpx.Response(422, json={"detail": "stream not supported for this model"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "非流式"}}]})
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    store, secrets = _env(tmp_path)
    p = tmp_path / "a.mp3"
    p.write_bytes(AUDIO)
    assert asyncio.run(CR.Transcriber(store, secrets)(str(p))) == "非流式"
    assert seen == [(True, True), (True, False), (False, False)]
    assert list(store.kv_get(CR.VARIANT_KEY).values()) == ["lean_nostream"]


def test_all_variants_fail_and_401_is_not_retried(tmp_path, monkeypatch):
    calls = []
    status = {"v": 500}

    def h(req):
        calls.append(json.loads(req.content)["model"])
        return httpx.Response(status["v"], json={"error": {"message": "nope", "code": "E"}})
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    store, secrets = _env(tmp_path)
    p = tmp_path / "a.mp3"
    p.write_bytes(AUDIO)
    with pytest.raises(CR.StepFail, match="500"):
        asyncio.run(CR.Transcriber(store, secrets)(str(p)))
    assert len(calls) == 3 and set(calls) == {"qwen3.8-omni-flash"}   # 3 variants, not 6, no other model
    assert not store.kv_get(CR.VARIANT_KEY)
    calls.clear()
    status["v"] = 401
    with pytest.raises(CR.StepFail, match="401"):
        asyncio.run(CR.Transcriber(store, secrets)(str(p)))
    assert len(calls) == 1


# --------------------------------------------------------------------------------------------- 3. back-off / dedupe
def test_backoff_schedule():
    assert [CR.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 9)] == [600, 1800, 7200, 21600, 21600, 21600]
    assert CR.BACKOFF == SC.PHONE_BACKOFF
    assert [SC.backoff_seconds(n) for n in (1, 2, 3, 4, 8)] == [600, 1800, 7200, 21600, 21600]


def test_failed_transcription_backs_off_per_md5_and_force_retries(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    env["asr"].fail = True
    with TestClient(env["app"]) as c:
        env["c"] = c
        body = {"md5": md5(AUDIO), "size": len(AUDIO), "name": "audio.mixed.m4a"}
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["asr_fails"] == 1 and st["backoff"] and 590 < st["retry_at"] - time.time() <= 600
        # the next rounds: no new audio asked for, no new record, no new transcription
        for _ in range(5):
            chk = c.post("/api/callrec/check", json=body).json()
            assert chk["known"] and chk["need_audio"] is False and chk["backoff"] and chk["id"] == rid
        assert env["asr"].calls == 1
        assert c.get("/api/callrec/items").json()["total"] == 1
        # 立即处理一次 -> force
        chk = c.post("/api/callrec/check", json={**body, "force": True}).json()
        assert chk["need_audio"] is True
        upload(c)
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["asr_fails"] == 2 and 1790 < st["retry_at"] - time.time() <= 1800 and env["asr"].calls == 2
        # back-off over (time passes) -> asked again; success resets it
        env["store"]._x("UPDATE call_records SET next_try_at=? WHERE id=?", (time.time() - 1, rid))
        assert c.post("/api/callrec/check", json=body).json()["need_audio"] is True
        env["asr"].fail = False
        upload(c)
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["transcript_ok"] and st["asr_fails"] == 0 and not st["backoff"] and st["delete_ok"]
    assert env["svc"].tmp_files() == []


def test_drive_name_for_generic_trollrecorder_file():
    rec = {"file_name": "audio.mixed.m4a", "recorded_at": time.mktime((2026, 12, 6, 14, 20, 5, 0, 0, -1))}
    assert CR.drive_name(rec) == "通话录音_20261206_142005.m4a"
    assert CR.drive_name({"file_name": "13800138000_1015.m4a"}) == "13800138000_1015.m4a"


def test_phone_dedupes_recent_and_backs_off_by_md5():
    cr = (IOS / "CallRecorder.swift").read_text()
    # backoff steps = server's, keyed by md5, force from 立即处理一次
    assert "static let backoffSteps: [Double] = [600, 1800, 7200, 21600]" in cr
    assert "backoffs[st.md5]" in cr and "backoffs[md5] = nil" in cr and '"force": force' in cr
    assert "func runNow() { q.async { self.kick(force: true) } }" in cr
    assert 'if !st.md5.isEmpty, let b = backoffs[st.md5], b.nextTry > now { continue }' in cr
    assert "120 * pow(2" not in cr   # the 4.0.25 2-minute back-off is gone
    # one row per file in 最近处理: an existing row with the same key is replaced and counted
    assert "firstIndex(where: { $0.key == key })" in cr and "count = (self.recent[i].count ?? 1) + 1" in cr
    view = (IOS / "CallRecorderView.swift").read_text()
    assert "e.count" in view


# --------------------------------------------------------------------------------------------- 4. paths
def test_dcim_trollrecorder_candidates_and_scan(tmp_path):
    assert "/var/mobile/Media/DCIM/TrollRecorder/Recordings" in SC.CANDIDATES
    assert "/var/mobile/Media/DCIM/TrollRecorder" in SC.CANDIDATES
    assert SC.norm_path("/private/var/mobile/Media/DCIM/TrollRecorder/Recordings/") == \
        "/var/mobile/Media/DCIM/TrollRecorder/Recordings"
    root = tmp_path / "DCIM" / "TrollRecorder" / "Recordings"
    for rid in ("1796536500123", "88"):
        d = root / "2026-12-06" / rid
        d.mkdir(parents=True)
        (d / "audio.mixed.m4a").write_bytes(b"x")
        (d / "audio.mic.m4a").write_bytes(b"x")       # separate channel: not a recording
    found = [p.split("Recordings/")[1] for p in SC.scan(str(root))]
    assert found == ["2026-12-06/1796536500123/audio.mixed.m4a", "2026-12-06/88/audio.mixed.m4a"]
    found2 = SC.scan(str(tmp_path / "DCIM" / "TrollRecorder"))   # from the TrollRecorder root (one level deeper)
    assert len(found2) == 2
    # display names: date + id / the time in a timestamp id, never the shared audio.mixed.m4a
    n1 = SC.display_name("/private/var/mobile/Media/DCIM/TrollRecorder/Recordings/2026-12-06/88/audio.mixed.m4a",
                         time.mktime((2026, 12, 6, 14, 20, 5, 0, 0, -1)))
    assert n1 == "2026-12-06 14:20:05 · #88"
    n2 = SC.display_name("/x/Recordings/2026-12-06/1796536500123/audio.mixed.m4a", 1)
    assert n2 == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1796536500.123))
    assert SC.display_name("/x/13800138000_1015.m4a") == "13800138000_1015.m4a"


def test_ios_and_helper_know_dcim():
    cr = (IOS / "CallRecorder.swift").read_text()
    for c in SC.CANDIDATES:
        assert f'"{c}"' in cr, c
    assert "static func displayName(" in cr and "static func normPath(" in cr and '"/private/var/"' in cr
    assert "CallRecorder.displayName(path, mtime: mtime)" in cr
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    roots = helper[helper.index("static NSArray<NSString *> *trRoots"):helper.index("static NSString *realPath")]
    assert '@"/var/mobile/Media/DCIM/TrollRecorder"' in roots
    assert "realpath(" in helper   # compared after resolving symlinks (/var -> /private/var)
    rm = helper[helper.index("static int cmdCallrecRm"):]
    assert "underTR(path)" in rm[:600] and "isAudio(path)" in rm[:600]


# --------------------------------------------------------------------------------------------- 5. 测试转写
def test_test_asr_endpoint_shows_upstream_status(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    drive_handler = env["drive"].handler
    sent = []
    mode = {"v": "fail"}

    def h(req):
        if req.url.host == "gw.example":
            b = json.loads(req.content)
            sent.append(b)
            if mode["v"] == "fail":
                return httpx.Response(500, json={"error": {"message": "Internal error: audio decode failed",
                                                           "code": "InternalError"}})
            return _ok_sse("")
        return drive_handler(req)
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    env["store"].kv_set("models", {"model": "qwen3.8-max", "base_url": "https://gw.example/v1"})
    env["secrets"].put("openai_api_key", KEY)
    with TestClient(env["app"]) as c:   # the mounted transcriber is a fake: the endpoint uses the real one
        r = c.post("/api/callrec/test_asr").json()
        assert r["ok"] is False and r["status"] == 500 and r["code"] == "InternalError"
        assert "audio decode failed" in r["error"] and r["model"] == "qwen3.8-omni-flash" and r["host"] == "gw.example"
        assert [a["variant"] for a in r["attempts"]] == ["full", "lean", "lean_nostream"]
        assert all(a["status"] == 500 for a in r["attempts"])
        assert KEY not in json.dumps(r)
        part = sent[0]["messages"][0]["content"][0]["input_audio"]
        assert part["format"] == "wav" and part["data"].startswith("data:audio/wav;base64,")
        assert len(CR.silence_wav()) == 32044   # 1 s, 16 kHz mono s16
        mode["v"] = "ok"
        r = c.post("/api/callrec/test_asr").json()
        assert r["ok"] is True and r["status"] == 200 and r["attempts"][-1]["status"] == 200
    view = (IOS / "CallRecorderView.swift").read_text()
    assert "测试转写" in view and "/api/callrec/test_asr" in view
    assert "/api/callrec/test_asr" in (ROOT / "apps/web/callrec.js").read_text()


def test_privacy_of_new_log_lines():
    src = (ROOT / "services/api/aiw_api/callrec.py").read_text()
    for ln in src.splitlines():
        if re.search(r"\blog\.(info|warning|error)\(", ln) and "callrec asr" in ln:
            for bad in ("text", "transcript", "b64", "uri", "key", "data"):
                assert bad not in ln.split(",", 1)[1], ln
