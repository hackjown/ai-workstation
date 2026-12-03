"""v4.0.4: Gemini 4 Live (gemini-4-live) for the omni call: the new default model (a saved explicit model is kept),
fast mode (no thinkingConfig / thinkingLevel in setup), setup.proactivity {proactiveAudio, proactiveVideo} only for
gemini-4* video calls (and a retry without it when the server refuses the field), the extended voice library
(GET /v1beta/voices?type=prebuilt through the relay, paginated, cached 24 h, silent fallback to the curated list),
omni_gemini_proactive_video settings round-trip / validation, and the web settings wiring."""
import asyncio
import json

import httpx
import pytest

from aiw_api import omni_call as oc
from test_v3932_gemini_live import FakeGemini, app, cfg, set_models  # noqa: F401  (app is a fixture)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    oc._RT_FAIL.clear()
    oc._ACTIVE.clear()
    oc._VOICES.clear()
    oc._KNOWN_VOICES.clear()
    yield
    oc.TRANSPORT = None
    oc._VOICES.clear()
    oc._KNOWN_VOICES.clear()


H = {"Authorization": "Bearer tok"}


def _setup(model="gemini-4-live", video=True, **kw):
    g = oc.GeminiBackend(cfg(gemini_model=model, **kw), None, None, "hi", video)
    return g.setup()["setup"]


# ------------------------------------------------------------------------------------------------ default model
def test_default_model_is_gemini_4_live_and_saved_model_is_kept(app):
    assert oc.DEFAULT_GEMINI_MODEL == "gemini-4-live"
    assert oc.GEMINI_DEFAULTS["gemini_model"] == "gemini-4-live"
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-4-live"
    set_models(app, omni_gemini_model="")          # empty = the new default
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-4-live"
    set_models(app, omni_gemini_model="gemini-3.8-live")   # an explicit saved model is not rewritten
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-3.8-live"
    assert oc.gemini_live_name("gemini-4-live") and oc.gemini4_name("models/gemini-4-live")
    assert not oc.gemini4_name("gemini-3.8-live") and not oc.gemini4_name("gemini-2.5-flash-native-audio")


# ------------------------------------------------------------------------------------------------ setup
def test_setup_fast_mode_and_proactivity_only_for_gemini_4_video():
    s = _setup()
    assert s["model"] == "models/gemini-4-live"
    gc = s["generationConfig"]
    assert "thinkingConfig" not in gc and "thinkingLevel" not in json.dumps(s) and "thinkingBudget" not in json.dumps(s)
    assert gc["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Kore"
    assert s["proactivity"] == {"proactiveAudio": True, "proactiveVideo": True}
    assert "proactivity" not in _setup(video=False)                     # voice-only call
    assert "proactivity" not in _setup(model="gemini-3.8-live")         # older models do not support it
    assert "proactivity" not in _setup(model="gemini-3.8-live", gemini_proactive_video="on")
    assert "proactivity" not in _setup(gemini_proactive_video="off")
    assert _setup(gemini_proactive_video="on")["proactivity"]["proactiveVideo"] is True
    assert _setup(gemini_proactive_video="auto")["proactivity"]["proactiveVideo"] is True
    # a pre-v4.0.4 config dict without the key still works (with_defaults)
    c = cfg()
    c.pop("gemini_proactive_video", None)
    assert oc.proactive_video_on(oc.with_defaults({**c, "gemini_model": "gemini-4-live"}), True)


def test_proactivity_refused_retries_without_it():
    bad = FakeGemini(reject="Invalid JSON payload received. Unknown name \"proactivity\" at 'setup'")

    async def run():
        g = oc.GeminiBackend(cfg(gemini_model="gemini-4-live", gemini_url=bad.url), oc._noop_emit, None, "hi", True)
        try:
            await g.start()
        except Exception as e:  # noqa: BLE001
            return g, e
        finally:
            await g.close()
        return g, None
    g, err = asyncio.run(run())
    # both connections were tried: the first with proactivity, the second without (the fake rejects every setup)
    assert len(bad.conns) == 2
    assert "proactivity" in bad.conns[0]["setup"] and "proactivity" not in bad.conns[1]["setup"]
    assert g.proactive is False and err is not None


def test_probe_sends_the_video_setup_and_reports_proactive_video():
    up = FakeGemini()

    async def run():
        return await oc.probe(cfg(gemini_model="gemini-4-live", gemini_url=up.url))
    r = asyncio.run(run())
    assert r["gemini"]["ok"] and r["gemini"]["model"] == "gemini-4-live" and r["gemini"]["proactive_video"] is True
    assert up.conns[0]["setup"]["proactivity"]["proactiveVideo"] is True
    up2 = FakeGemini()
    r = asyncio.run(oc.probe(cfg(gemini_model="gemini-3.8-live", gemini_url=up2.url)))
    assert r["gemini"]["ok"] and "proactivity" not in up2.conns[0]["setup"]


# ------------------------------------------------------------------------------------------------ voices
def _voices_transport(calls, pages=None, status=200):
    pages = pages or [
        {"voices": [{"type": "prebuilt", "id": "Puck", "display_name": "Puck"},
                    {"type": "prebuilt", "id": "Xiaomei", "display_name": "Xiaomei", "language_code": "zh-CN",
                     "gender": "female", "description": "Warm, bright"}],
         "next_page_token": "p2"},
        {"voices": [{"type": "prebuilt", "id": "Arthur", "language_code": "en-GB"},
                    {"type": "replicated", "id": "voice_abc"}]},
    ]

    def handler(req: httpx.Request):
        calls.append(req)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "nope"}})
        i = 1 if req.url.params.get("page_token") == "p2" else 0
        return httpx.Response(200, json=pages[i])
    return httpx.MockTransport(handler)


def test_voices_base_from_live_url_and_relay():
    assert oc.voices_base("") == "https://generativelanguage.googleapis.com"
    assert oc.voices_base("https://relay.example.com/") == "https://relay.example.com"
    assert oc.voices_base("wss://r.example.com/gl/ws/google.ai.generativelanguage.v1beta.GenerativeService."
                          "BidiGenerateContent") == "https://r.example.com/gl"
    assert oc.voices_base("ws://127.0.0.1:9") == "http://127.0.0.1:9"


def test_voices_fetch_paginates_merges_and_caches():
    calls = []
    oc.TRANSPORT = _voices_transport(calls)
    c = cfg(gemini_model="gemini-4-live", gemini_url="https://relay.example.com")
    r = asyncio.run(oc.gemini_voice_list(c))
    assert r["source"] == "api" and r["default"] == "Puck"
    assert r["voices"][:len(oc.GEMINI_VOICES)] == oc.GEMINI_VOICES          # curated first
    assert r["voices"].count("Puck") == 1 and "Xiaomei" in r["voices"] and "Arthur" in r["voices"]
    assert "voice_abc" not in r["voices"]                                   # not a prebuilt voice
    assert "zh-CN" in r["labels"]["Xiaomei"] and "female" in r["labels"]["Xiaomei"]
    assert len(calls) == 2 and calls[0].url.host == "relay.example.com" and calls[0].url.path == "/v1beta/voices"
    assert calls[0].url.params["type"] == "prebuilt" and calls[0].headers["x-goog-api-key"] == "AIzaTEST"
    assert calls[1].url.params["page_token"] == "p2"
    # cached: no new request within 24 h
    asyncio.run(oc.gemini_voice_list(c))
    assert len(calls) == 2
    # expired cache -> fetched again; refresh=True forces it
    k = next(iter(oc._VOICES))
    oc._VOICES[k]["t"] -= oc.VOICES_TTL + 1
    asyncio.run(oc.gemini_voice_list(c))
    assert len(calls) == 4
    asyncio.run(oc.gemini_voice_list(c, refresh=True))
    assert len(calls) == 6
    # a fetched voice is accepted as a per-call choice
    assert oc.is_gemini_voice("Xiaomei") and oc.is_gemini_voice("Kore") and not oc.is_gemini_voice("Nobody")


def test_voices_fallback_silently_and_not_for_old_models_or_without_key():
    calls = []
    oc.TRANSPORT = _voices_transport(calls, status=404)
    c = cfg(gemini_model="gemini-4-live", gemini_url="https://relay.example.com")
    r = asyncio.run(oc.gemini_voice_list(c))
    assert r["source"] == "builtin" and r["voices"] == oc.GEMINI_VOICES and len(calls) == 1
    asyncio.run(oc.gemini_voice_list(c))          # the failure is cached for VOICES_FAIL_TTL
    assert len(calls) == 1
    k = next(iter(oc._VOICES))
    oc._VOICES[k]["t"] -= oc.VOICES_FAIL_TTL + 1
    asyncio.run(oc.gemini_voice_list(c))
    assert len(calls) == 2

    def boom(req):
        raise httpx.ConnectError("no route")
    oc.TRANSPORT = httpx.MockTransport(boom)
    oc._VOICES.clear()
    assert asyncio.run(oc.gemini_voice_list(c))["voices"] == oc.GEMINI_VOICES
    n = len(calls)
    oc.TRANSPORT = _voices_transport(calls)
    assert asyncio.run(oc.gemini_voice_list(cfg(gemini_model="gemini-3.8-live")))["source"] == "builtin"
    assert asyncio.run(oc.gemini_voice_list(cfg(gemini_model="gemini-4-live", gemini_key="")))["source"] == "builtin"
    assert len(calls) == n


# ------------------------------------------------------------------------------------------------ settings / API
def test_settings_round_trip_status_and_voices_endpoint(app):
    from fastapi.testclient import TestClient
    calls = []
    with TestClient(app) as c:
        m = c.get("/api/settings/models", headers=H).json()
        assert not m.get("omni_gemini_proactive_video")
        st = c.get("/api/omni/status", headers=H).json()
        assert st["gemini"]["model"] == "gemini-4-live" and st["gemini"]["gemini4"] is True
        assert st["gemini"]["proactive_video"] is True
        r = c.put("/api/settings/models", headers=H, json={"omni_gemini_proactive_video": "off",
                                                          "omni_gemini_voice": "Xiaomei"})
        assert r.status_code == 200 and r.json()["omni_gemini_proactive_video"] == "off"
        m = c.get("/api/settings/models", headers=H).json()
        assert m["omni_gemini_proactive_video"] == "off" and m["omni_gemini_voice"] == "Xiaomei"
        cf = oc.config(app.state.store, app.state.secrets)
        assert cf["gemini_proactive_video"] == "off" and cf["gemini_voice"] == "Xiaomei"
        assert c.get("/api/omni/status", headers=H).json()["gemini"]["proactive_video"] is False
        assert c.patch("/api/settings/models", headers=H, json={"omni_gemini_proactive_video": "ON"}).status_code == 200
        assert oc.config(app.state.store, app.state.secrets)["gemini_proactive_video"] == "on"
        assert c.patch("/api/settings/models", headers=H, json={"omni_gemini_proactive_video": ""}).status_code == 200
        assert oc.config(app.state.store, app.state.secrets)["gemini_proactive_video"] == ""
        assert c.patch("/api/settings/models", headers=H, json={"omni_gemini_proactive_video": "maybe"}).status_code == 400
        assert c.patch("/api/settings/models", headers=H, json={"omni_gemini_voice": "<script>"}).status_code == 400
        # voices endpoint: no key = curated; with a key = the extended library
        assert c.get("/api/omni/gemini/voices").status_code == 401
        r = c.get("/api/omni/gemini/voices", headers=H).json()
        assert r["source"] == "builtin" and r["voices"] == oc.GEMINI_VOICES
        app.state.secrets.put("omni_gemini_key", "AIzaV")
        oc.TRANSPORT = _voices_transport(calls)
        r = c.get("/api/omni/gemini/voices", headers=H).json()
        assert r["source"] == "api" and "Xiaomei" in r["voices"] and calls[0].headers["x-goog-api-key"] == "AIzaV"
        assert calls[0].url.host == "generativelanguage.googleapis.com"
        c.get("/api/omni/gemini/voices?refresh=1", headers=H)
        assert len(calls) == 4


def test_web_settings_wired():
    import pathlib
    import shutil
    import subprocess
    root = pathlib.Path(__file__).resolve().parents[1]
    web = root / "apps" / "web"
    ui = (web / "ui.js").read_text(encoding="utf-8")
    assert '留空 = gemini-3.8-live' not in ui and '留空 = gemini-4-live' in ui and 'placeholder="gemini-4-live"' in ui
    assert 'name="omni_gemini_proactive_video"' in ui and 'list="gemVoiceList"' in ui
    assert "/api/omni/gemini/voices" in ui and "loadGemVoices(false)" in ui
    app_js = (web / "app.js").read_text(encoding="utf-8")
    assert "body.omni_gemini_proactive_video" in app_js
    if shutil.which("node"):
        for f in ("app.js", "ui.js"):
            r = subprocess.run(["node", "--check", str(web / f)], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------------------------------------ v4.0.5
def test_call_slot_with_old_gemini_live_follows_the_new_default(app):
    set_models(app, omni_model="gemini-3.8-live", omni_gemini_model="")
    c = oc.config(app.state.store, app.state.secrets)
    assert c["gemini_route"] and c["gemini_model"] == "gemini-4-live"
    set_models(app, omni_model="gemini-3.8-live", omni_gemini_model="gemini-4-live")
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-4-live"
    set_models(app, omni_model="gemini-3.8-live", omni_gemini_model="gemini-3.8-live")   # explicit old: kept
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-3.8-live"
    set_models(app, omni_model="gemini-4-live", omni_gemini_model="")
    assert oc.config(app.state.store, app.state.secrets)["gemini_model"] == "gemini-4-live"
    # a Gemini Live name in the DashScope realtime / TTS fields is ignored
    set_models(app, omni_model="gemini-3.8-live", omni_realtime_model="gemini-4-live", omni_tts_model="gemini-4-live")
    c = oc.config(app.state.store, app.state.secrets)
    assert c["rt_model"] != "gemini-4-live" and c["tts_model"] == ""


def test_proactive_call_sends_one_opening_turn_after_the_first_frame():
    fake = FakeGemini()

    async def run():
        g = oc.GeminiBackend(cfg(gemini_model="gemini-4-live", gemini_url=fake.url), oc._noop_emit, None, "hi", True)
        await g.start()
        await g.frame("AAAA")
        await asyncio.sleep(1.0)
        await g.close()
    asyncio.run(run())
    got = fake.conns[0]["got"]
    turns = [e for e in got if "clientContent" in e]
    assert len(turns) == 1 and turns[0]["clientContent"]["turnComplete"] is True
    assert "打招呼" in turns[0]["clientContent"]["turns"][0]["parts"][0]["text"]
    vid = next(i for i, e in enumerate(got) if "video" in e.get("realtimeInput", {}))
    assert got.index(turns[0]) > vid


def test_no_opening_turn_without_proactive_video():
    fake = FakeGemini()

    async def run():
        g = oc.GeminiBackend(cfg(gemini_model="gemini-3.8-live", gemini_url=fake.url), oc._noop_emit, None, "hi", True)
        await g.start()
        await g.frame("AAAA")
        await asyncio.sleep(0.8)
        await g.close()
    asyncio.run(run())
    assert not [e for e in fake.conns[0]["got"] if "clientContent" in e]
