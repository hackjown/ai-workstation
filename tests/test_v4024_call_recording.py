"""v4.0.24 通话录音转文字: TrollRecorder recordings -> transcript + summary + to-dos on the server, the audio archived to
Google Drive「aiw 通话录音/YYYY-MM」, and the phone deletes its copy ONLY when transcript AND summary are saved AND the
Drive copy's size + md5 match. Server temp audio never outlives a processing run.

Covers: new-file detection and the stability rule (callrec_scan, mirrored by CallRecorder.swift), transcript / summary
storage, summary failure -> no delete (then retried from the saved transcript without audio), Drive mismatch -> no
delete, all good -> delete allowed, temp audio cleanup on success and failure, list / search API, and the iOS / web /
build wiring (static). v4.0.25: Drive goes through the 连接器「Google 云端硬盘」connection (id "google", services gmail +
gdrive), see also test_v4025_callrec_reuse.py."""
import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiw_api import callrec as CR
from aiw_api import callrec_scan as SC
from aiw_api.crypto import SecretBox
from aiw_api.oauth import manager
from aiw_api.store import Store

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios/Sources"
AUDIO = b"RIFF" + os.urandom(4000)
GID = "google"   # the 连接器 native Google connection (Gmail / 日历 / 云端硬盘 share it)
GSCOPE = ("openid email https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/drive.readonly "
          "https://www.googleapis.com/auth/drive.file")


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


# ------------------------------------------------------------------------------------------- fakes
class FakeDrive:
    """Google Drive v3 (files.list / files.create / resumable upload / files.get) in memory, via httpx.MockTransport."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.n = 0
        self.corrupt = False      # md5Checksum reported wrong
        self.fail_upload = False  # 500 on the upload PUT
        self.uploads = 0
        self.pending: dict[str, dict] = {}
        self.auth_seen: set[str] = set()

    def _id(self):
        self.n += 1
        return f"f{self.n}"

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.auth_seen.add(req.headers.get("authorization", ""))
        if req.headers.get("authorization", "") in getattr(self, "reject", set()):
            return httpx.Response(401, json={"error": {"code": 401}})
        u = urlparse(str(req.url))
        q = parse_qs(u.query)
        if u.path == "/drive/v3/files" and req.method == "GET":
            qq = q.get("q", [""])[0]
            hits = []
            for f in self.files.values():
                if f.get("trashed"):
                    continue
                m = re.search(r"value='([0-9a-f]{32})'", qq)
                if "appProperties" in qq and m:
                    if (f.get("appProperties") or {}).get("aiw_md5") == m.group(1):
                        hits.append(f)
                    continue
                n = re.search(r"name = '([^']+)'", qq)
                p = re.search(r"'([^']+)' in parents", qq)
                mk = re.search(r"key='aiw' and value='(\w+)'", qq)   # v4.0.25: only folders aiw marked as its own
                if mk and (f.get("appProperties") or {}).get("aiw") != mk.group(1):
                    continue
                if n and f["name"] == n.group(1) and f.get("mimeType", "").endswith("folder") and \
                        (not p or p.group(1) in (f.get("parents") or [])):
                    hits.append(f)
            return httpx.Response(200, json={"files": hits})
        if u.path == "/drive/v3/files" and req.method == "POST":
            body = json.loads(req.content)
            fid = self._id()
            self.files[fid] = {"id": fid, **body}
            return httpx.Response(200, json={"id": fid})
        if u.path == "/upload/drive/v3/files" and req.method == "POST":
            body = json.loads(req.content)
            up = f"up{self._id()}"
            self.pending[up] = body
            return httpx.Response(200, headers={"location": f"https://www.googleapis.com/upload/drive/v3/files?upload_id={up}"})
        if u.path == "/upload/drive/v3/files" and req.method == "PUT":
            if self.fail_upload:
                return httpx.Response(500, json={"error": "boom"})
            up = q["upload_id"][0]
            meta = self.pending.pop(up)
            data = req.content
            fid = self._id()
            self.uploads += 1
            f = {"id": fid, **meta, "size": str(len(data)), "md5Checksum": "0" * 32 if self.corrupt else md5(data),
                 "webViewLink": f"https://drive.google.com/file/d/{fid}/view", "_data": data}
            self.files[fid] = f
            return httpx.Response(200, json={k: v for k, v in f.items() if not k.startswith("_")})
        m = re.fullmatch(r"/drive/v3/files/([\w]+)", u.path)
        if m and req.method == "GET":
            f = self.files.get(m.group(1))
            if not f:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={k: v for k, v in f.items() if not k.startswith("_")})
        return httpx.Response(404, json={"error": "unknown " + u.path})


class FakeLLM:
    def __init__(self, fail=False, text=None):
        self.fail, self.calls = fail, 0
        self.text = text or json.dumps({"summary": "张总确认周五前交付第二版方案，价格维持不变。", "todos": ["周四前把第二版方案发给张总"],
                                        "counterpart": "张总", "topic": "方案交付时间"}, ensure_ascii=False)

    async def complete(self, system, user, max_tokens=800):
        self.calls += 1
        if self.fail:
            raise RuntimeError("model down")
        return self.text


class FakeASR:
    def __init__(self, text="张总：方案周五前能给吗？我：可以，周四发您。", fail=False):
        self.text, self.fail, self.calls, self.paths = text, fail, 0, []

    async def __call__(self, path):
        self.calls += 1
        self.paths.append(path)
        assert os.path.exists(path)   # the temp audio exists while it is transcribed
        if self.fail:
            raise CR.StepFail("ASR down")
        return self.text


@pytest.fixture
def env(tmp_path, monkeypatch):
    drive = FakeDrive()
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(drive.handler))
    store = Store(str(tmp_path / "c.db"))
    secrets = SecretBox(store, str(tmp_path))
    conns = manager(store, secrets)
    conns.set_provider_client("google", "cid.apps.googleusercontent.com", "sek")
    conns.save({"id": GID, "connector": "gmail", "name": "Google", "method": "native",
                "provider": "google", "services": ["gmail", "gdrive"], "status": "ok"})
    secrets.put_json(f"oauth_tok_{GID}", {"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 3600,
                                          "scope": GSCOPE})
    app = FastAPI()
    llm, asr = FakeLLM(), FakeASR()
    tmp = tmp_path / "tmp"
    svc = CR.mount(app, store, secrets, None, lambda: None, conns=conns, llm=llm, transcriber=asr, tmp_dir=str(tmp))
    with TestClient(app) as c:   # one event loop for the whole test: background processing keeps running
        yield {"app": app, "svc": svc, "store": store, "drive": drive, "llm": llm, "asr": asr, "tmp": tmp, "conns": conns,
               "secrets": secrets, "c": c}


def upload(c: TestClient, data: bytes = AUDIO, name="13800138000_20261206_101500.m4a", **kw):
    params = {"md5": md5(data), "size": len(data), "name": name, "device_id": "iphone-x",
              "recorded_at": kw.pop("recorded_at", 1796536500.0), "duration": 63, **kw}
    return c.post("/api/callrec/upload", params=params, content=data)


def wait(env):
    # TestClient runs the app in its own loop thread: poll the background tasks from here
    time.sleep(0.02)
    for _ in range(400):
        if all(t.done() for t in env["svc"].running.values()):
            return
        time.sleep(0.02)
    raise AssertionError("processing did not finish")


# ------------------------------------------------------------------------------------------- phone-side rules
def test_new_file_detection(tmp_path):
    root = tmp_path / "wiki.qaq.trapp" / "Recordings"
    (root / "2026-12").mkdir(parents=True)
    (root / ".Trash").mkdir()
    (root / "回收站").mkdir()
    (root / "tmp").mkdir()
    for p in ("2026-12/13800138000_1015.m4a", "2026-12/wechat_黄艳.caf", "a.wav", "2026-12/x_mic.m4a",
              "2026-12/x-speaker.caf", ".Trash/old.m4a", "回收站/old2.m4a", "tmp/rec.m4a", "notes.plist", ".hidden.m4a",
              "2026-12/cover.jpg"):
        (root / p).write_bytes(b"x")
    found = [os.path.relpath(p, root) for p in SC.scan(str(root))]
    assert found == ["2026-12/13800138000_1015.m4a", "2026-12/wechat_黄艳.caf", "a.wav"]
    assert SC.CANDIDATES[0] == "/var/mobile/Library/Preferences/wiki.qaq.trapp/Recordings"
    assert "/var/mobile/Media/TrollRecorder" in SC.CANDIDATES


def test_stability_rule():
    st = SC.Stability()
    t0 = 1_000_000.0
    # first look at a fresh file: not finished
    assert not st.observe("/r/a.m4a", 100, t0 - 5, t0)
    # unchanged, but not long enough
    assert not st.observe("/r/a.m4a", 100, t0 - 5, t0 + 10)
    # still growing -> clock restarts
    assert not st.observe("/r/a.m4a", 200, t0 + 15, t0 + 20)
    assert not st.observe("/r/a.m4a", 200, t0 + 15, t0 + 45)          # 25 s stable only
    assert st.observe("/r/a.m4a", 200, t0 + 15, t0 + 51)              # 31 s stable, modified 36 s ago
    # a call going on: never finished, even if stable
    assert not st.observe("/r/a.m4a", 200, t0 + 15, t0 + 90, in_call=True)
    # a file first seen long after its last change (an old recording, or 立即处理一次): finished at once
    assert SC.Stability().observe("/r/old.m4a", 50, t0 - 3600, t0)
    assert not SC.Stability().observe("/r/old.m4a", 50, t0 - 3600, t0, in_call=True)
    assert not SC.Stability().observe("/r/new.m4a", 50, t0 - 49, t0)
    # empty file never
    st2 = SC.Stability()
    st2.observe("/r/e.m4a", 0, t0 - 500, t0)
    assert not st2.observe("/r/e.m4a", 0, t0 - 500, t0 + 100)
    # recently modified (younger than MIN_AGE) even if seen stable for long enough
    st3 = SC.Stability(stable_seconds=5, min_age=60)
    st3.observe("/r/b.m4a", 10, t0, t0)
    assert not st3.observe("/r/b.m4a", 10, t0, t0 + 30)
    assert st3.observe("/r/b.m4a", 10, t0, t0 + 61)


def test_may_delete_gate():
    m = md5(AUDIO)
    good = {"transcript_ok": True, "summary_ok": True, "drive_ok": True, "delete_ok": True, "md5": m, "size": len(AUDIO),
            "drive": {"md5": m, "size": len(AUDIO), "id": "f1"}}
    assert SC.may_delete(len(AUDIO), m, good, len(AUDIO), m)
    assert not SC.may_delete(len(AUDIO), m, {**good, "summary_ok": False})          # transcript ok, summary failed
    assert not SC.may_delete(len(AUDIO), m, {**good, "transcript_ok": False})
    assert not SC.may_delete(len(AUDIO), m, {**good, "drive_ok": False})
    assert not SC.may_delete(len(AUDIO), m, {**good, "drive": {"md5": "0" * 32, "size": len(AUDIO)}})
    assert not SC.may_delete(len(AUDIO), m, {**good, "drive": {"md5": m, "size": len(AUDIO) - 1}})
    assert not SC.may_delete(len(AUDIO), m, good, len(AUDIO) + 5, m)               # file changed since
    assert not SC.may_delete(len(AUDIO), m, good, len(AUDIO), "1" * 32)
    assert not SC.may_delete(len(AUDIO), m, None)


# ------------------------------------------------------------------------------------------- server pipeline
def test_full_pipeline_stores_and_allows_delete(env):
    c = env["c"]
    assert c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO)}).json() == \
        {"known": False, "need_audio": True, "delete_ok": False}
    r = upload(c)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["transcript_ok"] and st["summary_ok"] and st["drive_ok"] and st["delete_ok"] and not st["need_audio"]
    assert st["drive"]["md5"] == md5(AUDIO) and st["drive"]["size"] == len(AUDIO)
    assert SC.may_delete(len(AUDIO), md5(AUDIO), st, len(AUDIO), md5(AUDIO))
    full = c.get(f"/api/callrec/items/{rid}").json()
    assert "周四发您" in full["transcript"] and full["summary"].startswith("张总确认") and full["todos"] == ["周四前把第二版方案发给张总"]
    assert full["counterpart"] == "13800138000" and full["duration"] == 63 and full["topic"] == "方案交付时间"
    # Drive layout: aiw 通话录音 / YYYY-MM, original bytes, drive.file app properties
    d = env["drive"]
    folders = {f["name"]: f for f in d.files.values() if f.get("mimeType", "").endswith("folder")}
    month = time.strftime("%Y-%m", time.localtime(1796536500.0))
    assert set(folders) == {"aiw 通话录音", month} and folders[month]["parents"] == [folders["aiw 通话录音"]["id"]]
    audio = [f for f in d.files.values() if "_data" in f]
    assert len(audio) == 1 and audio[0]["_data"] == AUDIO and audio[0]["parents"] == [folders[month]["id"]]
    assert audio[0]["appProperties"]["aiw_md5"] == md5(AUDIO) and full["drive_folder"] == f"aiw 通话录音/{month}"
    # the temp audio is gone
    assert env["svc"].tmp_files() == []
    # the phone reports the deletion
    assert c.post(f"/api/callrec/items/{rid}/deleted", json={"md5": md5(AUDIO)}).json()["local_deleted"]
    # a second check of the same file: nothing to upload again
    again = c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO)}).json()
    assert again["known"] and not again["need_audio"] and again["delete_ok"]


def test_summary_fails_no_delete_then_retry_without_audio(env):
    env["llm"].fail = True
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["transcript_ok"] and not st["summary_ok"] and st["drive_ok"]
    assert not st["delete_ok"] and not SC.may_delete(len(AUDIO), md5(AUDIO), st, len(AUDIO), md5(AUDIO))
    assert "摘要失败" in c.get(f"/api/callrec/items/{rid}").json()["error"]
    assert c.post(f"/api/callrec/items/{rid}/deleted", json={}).status_code == 409   # the server refuses it too
    assert env["svc"].tmp_files() == []                                                # audio not kept for the retry
    # model back: the next check re-runs the summary from the saved transcript, no audio needed
    env["llm"].fail = False
    chk = c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO)}).json()
    assert chk["need_audio"] is False
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["summary_ok"] and st["delete_ok"] and env["asr"].calls == 1 and env["drive"].uploads == 1


def test_transcription_fails_no_delete_and_needs_audio(env):
    env["asr"].fail = True
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert not st["transcript_ok"] and not st["summary_ok"] and st["drive_ok"] and not st["delete_ok"] and st["need_audio"]
    assert env["svc"].tmp_files() == [] and env["llm"].calls == 0
    env["asr"].fail = False
    upload(c)
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["delete_ok"] and env["drive"].uploads == 1     # Drive copy reused, not uploaded twice


def test_empty_transcript_is_not_success(env):
    env["asr"].text = "   "
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert not st["transcript_ok"] and not st["delete_ok"]


def test_drive_md5_mismatch_no_delete(env):
    env["drive"].corrupt = True
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["transcript_ok"] and st["summary_ok"] and not st["drive_ok"] and not st["delete_ok"]
    assert "核对不一致" in c.get(f"/api/callrec/items/{rid}").json()["error"]
    assert env["svc"].tmp_files() == []


def test_drive_upload_error_no_delete_and_temp_removed(env):
    env["drive"].fail_upload = True
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert not st["drive_ok"] and not st["delete_ok"] and st["need_audio"]
    assert env["svc"].tmp_files() == []


def test_drive_not_authorized_no_delete(env):
    env["secrets"].delete(f"oauth_tok_{GID}")
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert not st["drive_ok"] and not st["delete_ok"]
    assert "未连接" in c.get(f"/api/callrec/items/{rid}").json()["error"]


def test_upload_integrity_and_tmp_cleanup(env):
    c = env["c"]
    bad = c.post("/api/callrec/upload", params={"md5": md5(b"other"), "size": len(AUDIO), "name": "a.m4a"}, content=AUDIO)
    assert bad.status_code == 422
    assert c.post("/api/callrec/upload", params={"md5": md5(AUDIO), "size": len(AUDIO), "name": "a.txt"},
                  content=AUDIO).status_code == 400
    assert env["svc"].tmp_files() == []
    # leftovers from a crash are swept at start-up
    (env["tmp"] / "cr-old-abc.m4a").write_bytes(b"x")
    CR.CallRec(env["store"], env["secrets"], env["conns"], env["llm"], env["asr"], tmp_dir=str(env["tmp"]))
    assert env["svc"].tmp_files() == []


def test_list_and_search(env):
    c = env["c"]
    upload(c, AUDIO, "13800138000_a.m4a", recorded_at=1796536500.0)
    wait(env)
    env["asr"].text = "李姐：明天下午三点来取快递，记得带身份证。"
    env["llm"].text = json.dumps({"summary": "李姐提醒明天下午三点取快递要带身份证。", "todos": ["明天 15:00 带身份证取快递"],
                                  "counterpart": "李姐", "topic": "取快递"}, ensure_ascii=False)
    other = b"RIFF" + os.urandom(3000)
    upload(c, other, "wechat_李姐.m4a", recorded_at=1796540000.0, meta=json.dumps({"app": "com.tencent.xin"}))
    wait(env)
    lst = c.get("/api/callrec/items").json()
    assert lst["total"] == 2 and [i["counterpart"] for i in lst["items"]] == ["李姐", "13800138000"]   # newest first
    assert lst["items"][0]["app"] == "微信" and lst["items"][0]["summary"].startswith("李姐") and "transcript" not in lst["items"][0]
    hit = c.get("/api/callrec/items", params={"q": "身份证"}).json()
    assert hit["total"] == 1 and "身份证" in hit["items"][0]["snippet"]
    assert c.get("/api/callrec/items", params={"q": "张总"}).json()["total"] == 1
    assert c.get("/api/callrec/items", params={"q": "13800138000"}).json()["total"] == 1
    assert c.get("/api/callrec/items", params={"q": "不存在的词"}).json()["total"] == 0
    rid = hit["items"][0]["id"]
    assert c.delete(f"/api/callrec/items/{rid}").json()["ok"]
    assert c.get("/api/callrec/items").json()["total"] == 1


def test_no_own_google_authorize_routes(env):
    """v4.0.25: the page has no Google authorisation of its own any more."""
    c = env["c"]
    assert c.post("/api/callrec/google/connect").status_code in (404, 405)
    assert c.delete("/api/callrec/google").status_code in (404, 405)
    s = c.get("/api/callrec/settings").json()
    assert s["drive"]["connected"] and s["drive"]["can_upload"] and s["drive"]["connection"] == GID
    assert "redirect_uri" not in s["drive"] and "has_client" not in s["drive"]
    assert "tok-1" not in json.dumps(s)   # the token never shows up in settings


def test_settings_and_device_report(env):
    c = env["c"]
    s = c.put("/api/callrec/settings", json={"asr_model": "ignored", "segment_seconds": 90}).json()
    assert "asr_model" not in s and s["segment_seconds"] == 90
    rep = {"device_id": "iphone-x", "enabled": True, "dir": {"path": SC.CANDIDATES[0], "readable": True, "files": 3},
           "watchdog": {"running": False, "processes": [], "last_launch": {"at": 1, "ok": False, "method": "FBSSystemService"}},
           "secret": "nope"}
    c.post("/api/callrec/device", json=rep)
    dev = c.get("/api/callrec/settings").json()["devices"]["iphone-x"]
    assert dev["watchdog"]["last_launch"]["method"] == "FBSSystemService" and "secret" not in dev


def test_transcriber_chat_and_whisper(tmp_path, monkeypatch):
    """The real Transcriber against a mocked OpenAI-compatible endpoint: chat/completions input_audio (SSE) for
    an *asr* 通话模型 (no prompt), /audio/transcriptions for whisper; segments joined."""
    seen = []

    def h(req: httpx.Request):
        seen.append(str(req.url))
        if req.url.path.endswith("/chat/completions"):
            body = json.loads(req.content)
            part = body["messages"][0]["content"][0]
            assert part["type"] == "input_audio" and part["input_audio"]["data"].startswith("data:audio/")
            assert len(body["messages"][0]["content"]) == 1   # an *asr* model gets no text prompt
            sse = 'data: {"choices":[{"delta":{"content":"你好"}}]}\n\ndata: {"choices":[{"delta":{"content":"，再见"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        if req.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "whisper 文本"})
        return httpx.Response(404)
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)   # no ffmpeg: one piece
    store = Store(str(tmp_path / "t.db"))
    store.kv_set("models", {"base_url": "https://gw.example/v1", "omni_model": "qwen3-asr-flash"})
    secrets = SecretBox(store, str(tmp_path))
    secrets.put("openai_api_key", "k")
    p = tmp_path / "a.wav"
    p.write_bytes(AUDIO)
    t = CR.Transcriber(store, secrets)
    assert asyncio.run(t(str(p))) == "你好，再见"
    store.kv_set("models", {"base_url": "https://gw.example/v1", "omni_model": "whisper-1"})
    assert asyncio.run(t(str(p))) == "whisper 文本"
    assert any(u.endswith("/audio/transcriptions") for u in seen)


def test_guess_meta():
    assert CR.guess_meta("+86 138-0013-8000 2026.m4a")["counterpart"] == "+8613800138000"
    g = CR.guess_meta("rec.m4a", {"name": "王经理", "app": "com.tencent.xin", "direction": "incoming"})
    assert g == {"counterpart": "王经理", "app": "微信", "direction": "呼入"}


# ------------------------------------------------------------------------------------------- wiring (static)
def test_server_wiring():
    main = (ROOT / "services/api/aiw_api/main.py").read_text()
    assert "_callrec.mount(app, store, secrets, chat, auth)" in main
    assert "apt-get install -y --no-install-recommends ffmpeg" in (ROOT / "Dockerfile").read_text()
    src = (ROOT / "services/api/aiw_api/callrec.py").read_text()
    # privacy: log lines carry ids, booleans and error types only - never transcript / summary / numbers / names
    logs = [ln for ln in src.splitlines() if re.search(r"\blog\.(info|warning|error|debug|exception)\(", ln)]
    assert logs
    for ln in logs:
        for bad in ('get("transcript")', 'get("summary")', "counterpart", "text", "file_name", "str(e)"):
            assert bad not in ln, ln


def test_ios_wiring():
    cr = (IOS / "CallRecorder.swift").read_text()
    # same rules as callrec_scan
    assert "/var/mobile/Library/Preferences/wiki.qaq.trapp/Recordings" in cr and "/var/mobile/Media/TrollRecorder" in cr
    assert f"stableSeconds: Double = {SC.STABLE_SECONDS:g}" in cr and f"minAge: Double = {SC.MIN_AGE_SECONDS:g}" in cr
    for e in SC.AUDIO_EXTS:
        assert f'"{e}"' in cr
    # the delete gate: transcript + summary + drive verified + local md5/size re-checked, else keep
    for k in ('s.b("transcript_ok")', 's.b("summary_ok")', 's.b("drive_ok")', 's.b("delete_ok")', "func mayDelete",
              "Insecure.MD5", "/api/callrec/check", "/api/callrec/upload", "/deleted"):
        assert k in cr, k
    assert cr.index("mayDelete(") < cr.index("removeItem(")
    # watchdog: process list, background launch first, foreground only when not in a call / not in use
    for k in ("proc_listallpids", "proc_pidpath", "TRCallMonitor", "wiki.qaq.trapp", "__ActivateSuspended",
              "SBSLaunchApplicationWithIdentifier", "PhoneLock.screenOn", "CXCallObserver", "1800"):
        assert k in cr, k
    # default off
    assert 'UserDefaults.standard.bool(forKey: "callrec.enabled")' in cr
    view = (IOS / "CallRecorderView.swift").read_text()
    for k in ("通话录音转文字", "Google 云端硬盘", "立即处理一次", "录音目录", "最近处理", "巨魔录音机进程", "设置 › 连接器"):
        assert k in view, k
    assert "/api/callrec/google" not in view and "OAuth 客户端" not in view and "转写模型名" not in view
    # CallRecorder promoted to top-level SettingsView; Siri wake moved into DeviceCapsView
    assert "CallRecorderEntrySection()" in (IOS / "SettingsView.swift").read_text()
    assert "CallRecorderEntrySection" not in (IOS / "PhoneEntries.swift").read_text()
    assert "SiriWakeSettingsView()" in (IOS / "DeviceBridge.swift").read_text()
    assert "SiriWakeSettingsView()" not in (IOS / "SettingsView.swift").read_text()
    # Feature-based TrollRecorder metadata reader + chat bubbles + swap + explicit Reminders approval + deep link
    assert "extractFeatures(" in cr and "scanTRSqlite(" in cr and "callrec-meta" in cr and "CNContactStore" in cr
    for k in ("对方交代给你的事", "加入提醒事项", "全部加入", "交换归属", "/swap_speakers", "/reminders_added", "EKReminder"):
        assert k in view, k
    assert 'case "callrec":' in (IOS / "DeepLink.swift").read_text()
    assert "case .callrec(let id):" in (IOS / "ThreadsView.swift").read_text()
    assert "CallRecorder.shared.boot()" in (IOS / "AiwApp.swift").read_text()
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    assert "callrec-rm" in helper and "callrec-procs" in helper and "callrec-meta" in helper and "wiki.qaq.trapp" in helper


def test_web_wiring():
    html = (ROOT / "apps/web/index.html").read_text()
    assert '<script src="callrec.js"></script>' in html
    js = (ROOT / "apps/web/callrec.js").read_text()
    for k in ("/api/callrec/items", "通话记录", "搜索", "设置 › 连接器", "交换归属", "对方交代给你的事"):
        assert k in js, k
    assert "/api/callrec/google" not in js and "重定向" not in js


def test_no_ab_in_summary_bubbles_swap_and_action_item_notify(env):
    """Summary never leaks A/B; dialogue renders 我/counterpart bubbles; swap_speakers flips cleanly;
    non-empty todos triggers a notification with deep link callrec/<id>, and reminders_added records user consent."""
    assert CR._clean_ab_labels("说话人A让B明天带A4纸去做B超，并把API文档给A。", "黄艳", "A") == "我让黄艳明天带A4纸去做B超，并把API文档给我。"
    assert CR._clean_ab_labels("A和B商量晚饭，B说让A去买菜。", "大姐", "B") == "大姐和我商量晚饭，我说让大姐去买菜。"
    assert not CR._is_good_llm_counterpart("幺哥、韩姐、圣姐")
    assert CR._is_good_llm_counterpart("高站长")

    class _Notifier:
        def __init__(self):
            self.sent = []
        async def notify(self, kind, title, body="", **kw):
            self.sent.append((kind, title, body, kw))
            return {"ok": True}

    notifier = _Notifier()
    env["svc"].notifier = notifier
    env["asr"].text = "说话人A：晚上记得买点水果。\n说话人B：好的，我下班就去买。"
    env["llm"].text = json.dumps({
        "summary": "说话人A提醒B晚上买水果，B答应下班就去买，我们明天一起吃。",
        "todos": ["下班顺路买水果给A"],
        "counterpart": "幺哥、韩姐、圣姐",
        "topic": "A提醒B买水果",
        "me_speaker": "B",
    }, ensure_ascii=False)
    c = env["c"]

    meta = json.dumps({"name": "黄艳", "app": "com.tencent.xin", "direction": "outgoing"}, ensure_ascii=False)
    r = upload(c, AUDIO, name="audio.mixed.m4a", meta=meta).json()
    wait(env)
    rid = r["id"]
    full = c.get(f"/api/callrec/items/{rid}").json()
    # TrollRecorder counterpart wins; LLM multi-person list ignored
    assert full["counterpart"] == "黄艳" and full["app"] == "微信" and full["direction"] == "呼出"
    # No A/B anywhere in summary, todos, or topic
    assert "说话人A" not in full["summary"] and "A" not in full["summary"] and "B" not in full["summary"]
    assert "黄艳" in full["summary"] and "我" in full["summary"]
    assert full["todos"] == ["下班顺路买水果给黄艳"]
    # Dialogue bubbles respect me_speaker="B" -> first turn is 黄艳 (other), second is 我 (me)
    assert [t["role"] for t in full["dialogue"]] == ["other", "me"]
    assert [t["speaker"] for t in full["dialogue"]] == ["黄艳", "我"]
    # Notification fired for action items with deep link to callrec/<rid>
    assert len(notifier.sent) == 1
    kind, title, body, kw = notifier.sent[0]
    assert kind == "callrec_todo" and "黄艳" in title and "下班顺路买水果给黄艳" in body and kw["deep"] == f"callrec/{rid}"

    # 1-tap swap speakers flips roles & prose without breaking 「我们」
    sw = c.post(f"/api/callrec/items/{rid}/swap_speakers").json()
    assert [t["role"] for t in sw["dialogue"]] == ["me", "other"]
    assert [t["speaker"] for t in sw["dialogue"]] == ["我", "黄艳"]
    assert "我们" in sw["summary"]

    # Explicit user approval marks reminder added
    rem = c.post(f"/api/callrec/items/{rid}/reminders_added", json={"items": sw["todos"]}).json()
    assert rem["reminders_added"] == sw["todos"]


def test_smart_todo_due_extraction_fallback_and_outgoing_contact(env):
    """Smart reminder time extraction (LLM + Chinese parser) + daytime/nighttime fallback,
    plus rejecting generic app names like '电话' so outgoing calls always show contact name or phone number."""
    from datetime import datetime

    # 1. Generic app name '电话' must NEVER win over phone number
    gm = CR.guess_meta("audio.mixed.m4a", {"name": "电话", "number": "13800138000", "app": "phone", "direction": "outgoing"})
    assert gm["counterpart"] == "13800138000" and gm["app"] == "电话" and gm["direction"] == "呼出"
    assert not CR._is_good_llm_counterpart("电话")
    assert not CR._is_good_llm_counterpart("微信")

    # 2. Deterministic Chinese due parser (anchor: Tue 2026-12-08 14:10)
    ref_day = datetime(2026, 12, 8, 14, 10, 0).timestamp()
    p1 = CR.parse_chinese_due("明天上午10点给张总回电话", ref_day)
    assert p1 is not None and datetime.fromtimestamp(p1["due_at"]).strftime("%Y-%m-%d %H:%M") == "2026-12-09 10:00"
    p2 = CR.parse_chinese_due("今晚7点半取快递", ref_day)
    assert p2 is not None and datetime.fromtimestamp(p2["due_at"]).strftime("%Y-%m-%d %H:%M") == "2026-12-08 19:30"
    p3 = CR.parse_chinese_due("半小时后发合同", ref_day)
    assert p3 is not None and datetime.fromtimestamp(p3["due_at"]).strftime("%Y-%m-%d %H:%M") == "2026-12-08 14:40"
    p4 = CR.parse_chinese_due("周五前把第二版方案发给张总", ref_day)
    assert p4 is not None and datetime.fromtimestamp(p4["due_at"]).strftime("%Y-%m-%d %H:%M") == "2026-12-11 09:00"
    assert CR.parse_chinese_due("买点水果", ref_day) is None

    # 3. Smart fallback: daytime -> +1h rounded to 5m; late night -> next 09:00
    fb_day = CR.fallback_due_ts(datetime(2026, 12, 8, 14, 12, 0).timestamp())
    assert fb_day["due_source"] == "fallback" and datetime.fromtimestamp(fb_day["due_at"]).strftime("%H:%M") == "15:15"
    fb_night = CR.fallback_due_ts(datetime(2026, 12, 8, 21, 20, 0).timestamp())
    assert fb_night["due_source"] == "fallback" and datetime.fromtimestamp(fb_night["due_at"]).strftime("%Y-%m-%d %H:%M") == "2026-12-09 09:00"

    # 4. End-to-end API returns todo_items with extracted + fallback times
    future_ts = time.time() + 7200
    future_str = datetime.fromtimestamp(future_ts).strftime("%Y-%m-%d %H:%M")
    env["llm"].text = json.dumps({
        "summary": "大姐让我两小时后发照片，并顺便帮她看下快递。",
        "todos": ["发照片给大姐", "帮大姐看下快递"],
        "todo_dues": [{"text": "发照片给大姐", "due": future_str, "label": "2小时后"}],
        "counterpart": "大姐",
        "topic": "发照片与看快递",
    }, ensure_ascii=False)
    meta = json.dumps({"name": "电话", "number": "13911112222", "app": "电话", "direction": "outgoing"}, ensure_ascii=False)
    r = upload(env["c"], b"RIFF" + os.urandom(3500), name="audio.mixed.m4a", meta=meta, recorded_at=time.time()).json()
    wait(env)
    full = env["c"].get(f"/api/callrec/items/{r['id']}").json()
    # Outgoing phone number kept (not '电话')
    assert full["counterpart"] == "13911112222"
    items = full["todo_items"]
    assert len(items) == 2
    assert items[0]["text"] == "发照片给大姐" and items[0]["due_source"] == "extracted" and items[0]["due_label"] == "2小时后"
    assert items[1]["text"] == "帮大姐看下快递" and items[1]["due_source"] == "fallback" and items[1]["due_at"] > time.time()

    # 5. iOS / helper wiring checks for EKAlarm + outgoing contact / AddressBook / ZHANDLE
    view = (IOS / "CallRecorderView.swift").read_text()
    assert "EKAlarm(absoluteDate:" in view and "dueDateComponents" in view and "todo_items" in view
    cr = (IOS / "CallRecorder.swift").read_text()
    assert '"电话"' in cr and "callrec-contact" in cr
    pc = (IOS / "PhoneControl.swift").read_text()
    assert "REMOTEPARTICIPANTHANDLES" in pc and "ZSERVICE_PROVIDER" in pc
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    assert "abResolveContactName" in helper and "callrec-contact" in helper and "REMOTEPARTICIPANTHANDLES" in helper
