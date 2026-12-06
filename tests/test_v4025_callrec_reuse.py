"""v4.0.25 (branch callrec-reuse) 通话录音转文字 reuses what aiw already has:

1. Google Drive: the 设置 › 连接器「Google 云端硬盘」connection (the native Google connection, id "google", services
   gmail + gdrive, scopes drive.readonly + drive.file) - no own google_callrec connection, no OAuth client / redirect on
   the page. Token refresh goes through Connections.access_token. Read-only grant -> page says re-authorise in 连接器,
   nothing uploaded, nothing deleted. Not connected -> transcript + summary kept, no delete, the phone is not asked for
   the audio again until the connector can take it.
2. Transcription model: from 设置 › 模型 (no ASR field there: the 通话模型 when it can transcribe over HTTP, else the
   main model's provider + qwen3-asr-flash). No model setting on the call-recording page.
"""
import asyncio
import json
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiw_api import callrec as CR
from aiw_api.crypto import SecretBox
from aiw_api.oauth import core as OC
from aiw_api.oauth import manager
from aiw_api.store import Store

from test_v4024_call_recording import AUDIO, ROOT, FakeASR, FakeDrive, FakeLLM, md5, upload, wait

RO = "https://www.googleapis.com/auth/drive.readonly"
FILE = "https://www.googleapis.com/auth/drive.file"


def _mk(tmp_path, monkeypatch, services=("gmail", "gdrive"), scope=f"openid email {RO} {FILE}", status="ok",
        token=True, legacy=False):
    drive = FakeDrive()
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(drive.handler))
    store = Store(str(tmp_path / "c.db"))
    secrets = SecretBox(store, str(tmp_path))
    conns = manager(store, secrets)
    conns.set_provider_client("google", "cid.apps.googleusercontent.com", "sek")
    if services is not None:
        conns.save({"id": "google", "connector": "gmail", "name": "Google", "method": "native", "provider": "google",
                    "services": list(services), "status": status, "scope": scope})
        if token:
            secrets.put_json("oauth_tok_google", {"access_token": "tok-1", "refresh_token": "r-1",
                                                  "expires_at": time.time() + 3600, "scope": scope})
    if legacy:   # what v4.0.24 left behind
        conns.save({"id": "google_callrec", "connector": "callrec_drive", "name": "Google 云盘（通话录音）",
                    "method": "native", "provider": "google", "services": ["callrec"], "status": "ok"})
        secrets.put_json("oauth_tok_google_callrec", {"access_token": "old", "refresh_token": "old-r"})
    app = FastAPI()
    llm, asr = FakeLLM(), FakeASR()
    tmp = tmp_path / "tmp"
    svc = CR.mount(app, store, secrets, None, lambda: None, conns=conns, llm=llm, transcriber=asr, tmp_dir=str(tmp))
    return {"app": app, "svc": svc, "store": store, "drive": drive, "llm": llm, "asr": asr, "tmp": tmp, "conns": conns,
            "secrets": secrets}


# ------------------------------------------------------------------------------------------- Drive via the connector
def test_upload_with_existing_drive_connector(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    n_conns = len(env["conns"].all())
    with TestClient(env["app"]) as c:
        env["c"] = c
        s = c.get("/api/callrec/settings").json()
        assert s["drive"]["connected"] and s["drive"]["can_upload"] and s["drive"]["connection"] == "google"
        assert s["drive"]["scope_kind"] == "drive.file" and s["drive"]["message"] == ""
        rid = upload(c, recorded_at=1796536500.0).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["transcript_ok"] and st["summary_ok"] and st["drive_ok"] and st["delete_ok"]
        assert st["drive"]["md5"] == md5(AUDIO) and st["drive"]["size"] == len(AUDIO)
        assert st["drive"]["folder"].startswith("aiw 通话录音/2026-")
    d = env["drive"]
    assert "Bearer tok-1" in d.auth_seen and d.uploads == 1
    folders = [f for f in d.files.values() if f.get("mimeType", "").endswith("folder")]
    assert {f["name"] for f in folders} == {"aiw 通话录音", "2026-12"}
    assert all(f["appProperties"]["aiw"] == CR.FOLDER_MARK for f in folders)
    audio = next(f for f in d.files.values() if f.get("_data"))
    sub = next(f for f in folders if f["name"] == "2026-12")
    assert audio["parents"] == [sub["id"]] and audio["_data"] == AUDIO
    # no second Google connection was created
    assert len(env["conns"].all()) == n_conns and env["conns"].get("google_callrec") is None
    assert env["svc"].tmp_files() == []


def test_folder_not_made_by_aiw_is_not_reused(tmp_path, monkeypatch):
    """drive.file can not write into a folder aiw did not create: a same-named user folder is ignored."""
    env = _mk(tmp_path, monkeypatch)
    env["drive"].files["u1"] = {"id": "u1", "name": "aiw 通话录音", "mimeType": "application/vnd.google-apps.folder"}
    with TestClient(env["app"]) as c:
        env["c"] = c
        rid = upload(c).json()["id"]
        wait(env)
        assert c.get(f"/api/callrec/items/{rid}/status").json()["delete_ok"]
    audio = next(f for f in env["drive"].files.values() if f.get("_data"))
    root = next(f for f in env["drive"].files.values() if f["name"] == "aiw 通话录音" and f["id"] != "u1")
    sub = env["drive"].files[audio["parents"][0]]
    assert sub["parents"] == [root["id"]]


def test_token_refresh_uses_connector_logic(tmp_path, monkeypatch):
    """An expired connector token is refreshed by Connections.access_token (one refresh, new token stored for every
    user of the connection); a 401 refreshes once with stale=<rejected>."""
    env = _mk(tmp_path, monkeypatch)
    tok = env["secrets"].get_json("oauth_tok_google")
    env["secrets"].put_json("oauth_tok_google", {**tok, "expires_at": time.time() - 10})
    calls = []

    async def fake_post(endpoint, form, client, proxy=""):
        calls.append(form)
        assert endpoint == "https://oauth2.googleapis.com/token" and form["grant_type"] == "refresh_token"
        return {"access_token": f"tok-{len(calls) + 1}", "expires_in": 3600}
    monkeypatch.setattr(OC, "_token_post", fake_post)
    with TestClient(env["app"]) as c:
        env["c"] = c
        rid = upload(c).json()["id"]
        wait(env)
        assert c.get(f"/api/callrec/items/{rid}/status").json()["delete_ok"]
        assert len(calls) == 1 and calls[0]["refresh_token"] == "r-1"
        assert "Bearer tok-2" in env["drive"].auth_seen and "Bearer tok-1" not in env["drive"].auth_seen
        new = env["secrets"].get_json("oauth_tok_google")
        assert new["access_token"] == "tok-2" and new["refresh_token"] == "r-1" and FILE in new["scope"]   # scope kept
        # 401 on the current token -> refreshed through the connector (stale), then OK
        env["drive"].reject = {"Bearer tok-2"}
        other = b"RIFF" + b"x" * 3000
        rid2 = upload(c, other, "b.m4a").json()["id"]
        wait(env)
        assert c.get(f"/api/callrec/items/{rid2}/status").json()["delete_ok"]
        assert len(calls) == 2 and "Bearer tok-3" in env["drive"].auth_seen


def test_not_connected_no_delete_and_no_reupload(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, services=("gmail",))   # Gmail connected, 云端硬盘 not
    with TestClient(env["app"]) as c:
        env["c"] = c
        s = c.get("/api/callrec/settings").json()
        assert not s["drive"]["can_upload"] and s["drive"]["message"] == "Google 云端硬盘：未连接（去 设置 › 连接器 连接）"
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["transcript_ok"] and st["summary_ok"] and not st["drive_ok"] and not st["delete_ok"]
        assert not st["need_audio"] and not st["drive_ready"]   # the phone keeps it and does not re-send it each round
        assert "未连接" in c.get(f"/api/callrec/items/{rid}").json()["error"]
        assert c.post(f"/api/callrec/items/{rid}/deleted", json={"md5": md5(AUDIO)}).status_code == 409
        assert env["drive"].uploads == 0 and env["svc"].tmp_files() == []
        # the user connects 云端硬盘 in 设置 › 连接器 -> the phone is asked for the audio again, then all checks pass
        rec = env["conns"].get("google")
        rec["services"] = ["gmail", "gdrive"]
        env["conns"].save(rec)
        chk = c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO)}).json()
        assert chk["known"] and chk["need_audio"] and not chk["delete_ok"]
        upload(c)
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["drive_ok"] and st["delete_ok"] and env["asr"].calls == 1   # transcript not redone


def test_no_connection_at_all(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, services=None)
    with TestClient(env["app"]) as c:
        env["c"] = c
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["summary_ok"] and not st["delete_ok"] and not st["need_audio"]
        assert env["svc"].tmp_files() == []


def test_needs_reauth_no_delete(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, status="needs_reauth")
    with TestClient(env["app"]) as c:
        env["c"] = c
        s = c.get("/api/callrec/settings").json()
        assert not s["drive"]["connected"] and "重新授权" in s["drive"]["message"] and "设置 › 连接器" in s["drive"]["message"]
        rid = upload(c).json()["id"]
        wait(env)
        assert not c.get(f"/api/callrec/items/{rid}/status").json()["delete_ok"]


def test_readonly_scope_is_reported_not_worked_around(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, scope=f"openid email {RO}")
    with TestClient(env["app"]) as c:
        env["c"] = c
        s = c.get("/api/callrec/settings").json()["drive"]
        assert s["connected"] and not s["can_upload"] and s["scope_kind"] == "readonly"
        assert "只读" in s["message"] and "设置 › 连接器" in s["message"]
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert not st["drive_ok"] and not st["delete_ok"] and "只读" in c.get(f"/api/callrec/items/{rid}").json()["error"]
    assert env["drive"].uploads == 0 and env["drive"].auth_seen == set()   # nothing sent with a read-only token
    assert len(env["conns"].all()) == 1


def test_full_drive_scope_and_scope_kinds():
    assert CR.scope_kind("https://www.googleapis.com/auth/drive") == "drive"
    assert CR.scope_kind(f"{RO} {FILE}") == "drive.file"
    assert CR.scope_kind(RO) == "readonly"
    assert CR.scope_kind("") == "unknown"
    assert CR.scope_kind("openid email") == "none"


def test_legacy_callrec_connection_removed_without_revoke(tmp_path, monkeypatch):
    revoked = []

    async def no_revoke(*a, **k):
        revoked.append(a)
        return True
    monkeypatch.setattr(OC, "revoke", no_revoke)
    env = _mk(tmp_path, monkeypatch, legacy=True)
    assert env["conns"].get("google_callrec") is None and env["secrets"].get_json("oauth_tok_google_callrec") is None
    assert env["conns"].get("google") is not None and env["secrets"].get_json("oauth_tok_google")["access_token"] == "tok-1"
    assert revoked == []


def test_oauth_routes_back_to_pre_4024():
    src = (ROOT / "services/api/aiw_api/oauth/routes.py").read_text()
    assert "callrec" not in src
    cr = (ROOT / "services/api/aiw_api/callrec.py").read_text()
    assert "google_connect" not in cr and "_authorize(" not in cr and "redirect_uri" not in cr


# ------------------------------------------------------------------------------------------- transcription model
def _models_env(tmp_path, models: dict, providers=None, keys=None):
    store = Store(str(tmp_path / "m.db"))
    secrets = SecretBox(store, str(tmp_path))
    store.kv_set("models", models)
    if providers:
        store.kv_set("providers", providers)
    for k, v in (keys or {}).items():
        secrets.put(k, v)
    return store, secrets


def test_models_settings_have_no_asr_field():
    """There is no 语音识别 / ASR field in 设置 › 模型 (MODEL_KEYS), so the fallback rule applies."""
    main = (ROOT / "services/api/aiw_api/main.py").read_text()
    keys = main[main.index("MODEL_KEYS = ("): main.index("*_pv.PROVIDER_FIELDS)")]
    assert "asr" not in keys.lower() and "stt" not in keys.lower() and "transcri" not in keys.lower()


def test_asr_from_main_model_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    # 通话模型 is a Gemini Live model (can not transcribe a file over HTTP) -> main provider + qwen3-asr-flash
    store, secrets = _models_env(tmp_path, {"model": "glm-5v-turbo", "base_url": "https://gw.example/v1",
                                            "omni_model": "gemini-4-live", "small_model": "qwen-flash"},
                                 keys={"openai_api_key": "main-key"})
    ch = CR.asr_choice(store, secrets)
    assert ch["model"] == "qwen3-asr-flash" and ch["base"] == "https://gw.example/v1" and ch["key"] == "main-key"
    assert "主模型" in ch["field"]
    assert CR.summary_choice(store) == "qwen-flash"
    # main model on a provider from 设置 › 模型 › 供应商 -> that provider's base URL / key
    store.kv_set("providers", [{"id": "bailian", "name": "百炼", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"}])
    secrets.put("provider_key_bailian", "bl-key")
    store.kv_set("models", {"model": "qwen3.8-max", "model_provider": "bailian", "base_url": "https://gw.example/v1"})
    ch = CR.asr_choice(store, secrets)
    assert ch["base"] == "https://dashscope.aliyuncs.com/compatible-mode/v1" and ch["key"] == "bl-key"
    assert ch["model"] == "qwen3-asr-flash"


def test_asr_from_call_model_when_it_can_transcribe(tmp_path):
    store, secrets = _models_env(
        tmp_path, {"model": "glm-5v-turbo", "base_url": "https://gw.example/v1",
                   "omni_model": "qwen3-omni-flash-realtime", "omni_model_provider": "bailian"},
        providers=[{"id": "bailian", "name": "百炼", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"}],
        keys={"openai_api_key": "main-key", "provider_key_bailian": "bl-key"})
    ch = CR.asr_choice(store, secrets)
    assert ch["model"] == "qwen3-omni-flash" and ch["key"] == "bl-key" and "omni_model" in ch["field"]
    assert CR._omni_can_transcribe("gemini-2.5-flash-native-audio") == ""
    assert CR._omni_can_transcribe("") == ""
    assert CR._omni_can_transcribe("qwen3-asr-flash-realtime") == "qwen3-asr-flash"


def test_transcriber_calls_main_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("AIW_CALLREC_ASR_MODEL", raising=False)
    seen = []

    def h(req: httpx.Request):
        seen.append((str(req.url), req.headers.get("authorization"), json.loads(req.content)["model"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "你好"}}]})
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(h))
    monkeypatch.setattr(CR.shutil, "which", lambda n: None)
    store, secrets = _models_env(tmp_path, {"base_url": "https://gw.example/v1", "omni_model": "gemini-4-live"},
                                 keys={"openai_api_key": "main-key"})
    store.kv_set(CR.SETTINGS_KEY, {"asr_model": "left-over-from-4.0.24"})   # ignored now
    p = tmp_path / "a.m4a"
    p.write_bytes(AUDIO)
    assert asyncio.run(CR.Transcriber(store, secrets)(str(p))) == "你好"
    assert seen == [("https://gw.example/v1/chat/completions", "Bearer main-key", "qwen3-asr-flash")]


def test_settings_page_shows_model_source_and_no_model_setting(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    env["store"].kv_set("models", {"base_url": "https://gw.example/v1", "small_model": "qwen-flash"})
    env["svc"].transcribe = CR.Transcriber(env["store"], env["secrets"])
    with TestClient(env["app"]) as c:
        s = c.get("/api/callrec/settings").json()
        assert s["asr"]["model"] and "设置 › 模型" in s["asr"]["field"] and s["summary_model"] == "qwen-flash"
        assert "asr_model" not in s and "default_asr_model" not in s
        s = c.put("/api/callrec/settings", json={"asr_model": "x"}).json()
        assert "asr_model" not in s and "asr_model" not in (env["store"].kv_get(CR.SETTINGS_KEY, {}) or {})
