"""v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate): real-time speech-to-speech translation over /ws/live-translate."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiw_api import live_translate as LT
from aiw_api import omni_call as OM
from aiw_api.crypto import SecretBox
from aiw_api.store import Store

ROOT = Path(__file__).resolve().parents[1]
IOS = ROOT / "apps/ios/Sources"
WEB = ROOT / "apps/web"


class FakeUpstreamWS:
    """In-memory mock of Gemini v1beta BidiGenerateContent WebSocket."""

    def __init__(self, script_responses: list[dict]):
        self.sent: list[dict] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        for item in script_responses:
            self.inbox.put_nowait(json.dumps(item, ensure_ascii=False))
        self.closed = False

    async def send(self, raw: str):
        msg = json.loads(raw)
        self.sent.append(msg)
        if "setup" in msg:
            await self.inbox.put(json.dumps({"setupComplete": {}}))

    async def recv(self) -> str:
        item = await self.inbox.get()
        if item is None:
            raise RuntimeError("closed")
        return item

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        if not self.closed:
            self.closed = True
            await self.inbox.put(None)


def test_build_setup_variants():
    cfg = {"translate_model": "gemini-4-live-translate"}
    # 1. Default instant voice replication: translationConfig MUST be inside generationConfig; omits speechConfig, tools, proactivity
    s1 = LT.build_setup(cfg, "en", voice="original", echo_target=False)["setup"]
    assert s1["model"] == "models/gemini-4-live-translate"
    assert "translationConfig" not in s1
    assert s1["generationConfig"] == {
        "responseModalities": ["AUDIO"],
        "translationConfig": {"targetLanguageCode": "en", "echoTargetLanguage": False},
    }
    assert "speechConfig" not in s1["generationConfig"]
    assert "tools" not in s1 and "proactivity" not in s1 and "systemInstruction" not in s1

    # 2. Preset voice + glossary + style + echo_target
    s2 = LT.build_setup(cfg, "ja", voice="Puck", echo_target=True, glossary="Aiw, 球球", style="商务正式")["setup"]
    assert s2["generationConfig"]["translationConfig"] == {"targetLanguageCode": "ja", "echoTargetLanguage": True}
    assert s2["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Puck"
    instr = s2["systemInstruction"]["parts"][0]["text"]
    assert "商务正式" in instr and "Aiw, 球球" in instr

    # 3. Minimal fallback setup omits optional fields and maps zh-CN -> zh-Hans
    s3 = LT.build_setup(cfg, "zh-CN", minimal=True)["setup"]
    assert "realtimeInputConfig" not in s3 and "contextWindowCompression" not in s3 and "sessionResumption" not in s3
    assert s3["generationConfig"]["translationConfig"]["targetLanguageCode"] == "zh-Hans"


def test_status_and_ws_translate_flow(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "aiw.db"))
    secrets = SecretBox(store, str(tmp_path))
    app = FastAPI()

    recorded_usage: list[dict] = []
    class _Usage:
        def record(self, row):
            recorded_usage.append(row)
    app.state.usage = _Usage()

    saved_msgs: list[tuple] = []
    class _Chat:
        def add(self, role, kind, content, meta=None):
            saved_msgs.append((role, kind, content, meta))
            return {"id": "msg-tr-1"}

    LT.mount(app, store, secrets, _Chat(), lambda: None, lambda _ws: True)
    c = TestClient(app)

    # Without Gemini key -> disabled
    st0 = c.get("/api/translate/status").json()
    assert not st0["enabled"] and "Gemini" in st0["message"]

    # Configure Gemini key
    secrets.put("omni_gemini_key", "test-gem-key")
    st1 = c.get("/api/translate/status").json()
    assert st1["enabled"] and st1["model"] == "gemini-4-live-translate"
    assert any(l["code"] == "zh-Hans" for l in st1["languages"])
    assert st1["voices"][0] == "original"

    # Mock upstream connections (1st: simultaneous -> zh-CN, 2nd: after set_target -> en)
    opened: list[FakeUpstreamWS] = []
    audio_b64 = base64.b64encode(b"\x01\x02" * 160).decode()

    async def fake_ws_open(url, headers, timeout, proxy):
        idx = len(opened)
        ws = FakeUpstreamWS([])
        opened.append(ws)
        if idx == 0:
            async def _push_turn():
                await asyncio.sleep(0.05)
                await ws.inbox.put(json.dumps({
                    "serverContent": {"inputTranscription": {"text": "Hello everyone"}}
                }))
                await ws.inbox.put(json.dumps({
                    "serverContent": {
                        "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio_b64}}]},
                        "outputTranscription": {"text": "大家好"},
                    }
                }))
                await ws.inbox.put(json.dumps({
                    "serverContent": {"turnComplete": True},
                    "usageMetadata": {"promptTokenCount": 120, "responseTokenCount": 45},
                }))
            asyncio.create_task(_push_turn())
        else:
            async def _push_turn2():
                await asyncio.sleep(0.05)
                await ws.inbox.put(json.dumps({
                    "serverContent": {
                        "inputTranscription": {"text": "你好"},
                        "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio_b64}}]},
                        "outputTranscription": {"text": "Hello"},
                        "turnComplete": True,
                    }
                }))
            asyncio.create_task(_push_turn2())
        return ws

    monkeypatch.setattr(OM, "ws_open", fake_ws_open)

    with c.websocket_connect("/ws/live-translate") as ws:
        ws.send_json({"type": "start", "mode": "face_to_face", "target": "zh-CN", "side": "b", "voice": "original", "audio_out": True})
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["target"] == "zh-Hans" and ready["voice"] == "original"

        # Send mic audio
        ws.send_json({"type": "audio", "data": audio_b64})

        # Receive source + audio + translation + turn_complete
        evs = []
        for _ in range(10):
            ev = ws.receive_json()
            evs.append(ev)
            if ev["type"] == "turn_complete":
                break
        assert any(e["type"] == "source" and "Hello everyone" in e["text"] for e in evs)
        assert any(e["type"] == "audio" and e["data"] == audio_b64 for e in evs)
        assert any(e["type"] == "translation" and "大家好" in e["text"] and e["target"] == "zh-Hans" for e in evs)

        # Turn off audio_out (captions-only) and switch target language -> en
        ws.send_json({"type": "set_target", "target": "en", "side": "a", "voice": "Puck", "audio_out": False, "glossary": "Aiw"})
        sw_evs = []
        for _ in range(10):
            ev = ws.receive_json()
            sw_evs.append(ev)
            if ev["type"] == "turn_complete":
                break
        assert any(e["type"] == "switched" and e["target"] == "en" and e["side"] == "a" and e["audio_out"] is False for e in sw_evs)
        # Captions-only: translation text arrives, PCM audio is suppressed
        assert any(e["type"] == "translation" and "Hello" in e["text"] for e in sw_evs)
        assert not any(e["type"] == "audio" for e in sw_evs)

        # Save bilingual record to chat
        ws.send_json({"type": "save"})
        saved = ws.receive_json()
        assert saved["type"] == "saved" and saved["id"] == "msg-tr-1" and saved["count"] >= 2

        ws.send_json({"type": "stop"})

    # Verify /api/translate/logs captures the session timeline and counters
    logs = c.get("/api/translate/logs").json()
    assert logs["sessions"] and logs["sessions"][0]["counts"].get("audio_in", 0) >= 1
    assert any("setupComplete" in ev for ev in logs["sessions"][0]["events"])
    assert "docker logs" in logs["log_hint"]

    # Verify two upstream sockets were opened with the right setups (translationConfig inside generationConfig, zh-CN -> zh-Hans)
    assert len(opened) == 2
    assert opened[0].sent[0]["setup"]["generationConfig"]["translationConfig"]["targetLanguageCode"] == "zh-Hans"
    assert "speechConfig" not in opened[0].sent[0]["setup"]["generationConfig"]
    assert opened[1].sent[0]["setup"]["generationConfig"]["translationConfig"]["targetLanguageCode"] == "en"
    assert opened[1].sent[0]["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Puck"
    assert "Aiw" in opened[1].sent[0]["setup"]["systemInstruction"]["parts"][0]["text"]

    # Verify chat message and usage recorded
    assert len(saved_msgs) == 1
    assert "大家好" in saved_msgs[0][2] and "Hello" in saved_msgs[0][2]
    assert any(u["model"] == "gemini-4-live-translate" and u["role"] == "translate" and u["input"] == 120 and u["output"] == 45 for u in recorded_usage)


def test_auto_bidirectional_zh_en_no_crosstalk(tmp_path, monkeypatch):
    """Selecting zh-Hans <-> en opens 2 streams and auto-detects Chinese->English and English->Chinese hands-free."""
    assert LT.detect_side_for_text("今天天气不错", "zh-Hans", "en") == "a"
    assert LT.detect_side_for_text("Hello everyone", "zh-Hans", "en") == "b"
    assert LT.detect_side_for_text("我们用 Aiw 测试", "zh-Hans", "en") == "a"
    assert LT.detect_side_for_text("こんにちは", "zh-Hans", "ja") == "b"
    assert LT.detect_side_for_text("Bonjour tout le monde", "en", "fr") is None

    store = Store(str(tmp_path / "aiw.db"))
    secrets = SecretBox(store, str(tmp_path))
    secrets.put("omni_gemini_key", "test-gem-key")
    app = FastAPI()
    LT.mount(app, store, secrets, None, lambda: None, lambda _ws: True)
    c = TestClient(app)

    opened: list[FakeUpstreamWS] = []
    audio_a = base64.b64encode(b"\x10\x20" * 160).decode()
    audio_b = base64.b64encode(b"\x30\x40" * 160).decode()

    async def fake_ws_open(url, headers, timeout, proxy):
        ws = FakeUpstreamWS([])
        opened.append(ws)
        return ws

    monkeypatch.setattr(OM, "ws_open", fake_ws_open)

    with c.websocket_connect("/ws/live-translate") as ws:
        ws.send_json({
            "type": "start", "mode": "simultaneous",
            "lang_a": "zh-Hans", "lang_b": "en", "auto_bidir": True, "audio_out": True,
        })
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["auto_bidir"] is True
        assert ready["lang_a"] == "zh-Hans" and ready["lang_b"] == "en"
        assert len(opened) == 2

        targets = [u.sent[0]["setup"]["generationConfig"]["translationConfig"]["targetLanguageCode"] for u in opened]
        assert set(targets) == {"en", "zh-Hans"}
        for u in opened:
            assert u.sent[0]["setup"]["generationConfig"]["translationConfig"]["echoTargetLanguage"] is False

        ws_a = next(u for u in opened if u.sent[0]["setup"]["generationConfig"]["translationConfig"]["targetLanguageCode"] == "en")
        ws_b = next(u for u in opened if u.sent[0]["setup"]["generationConfig"]["translationConfig"]["targetLanguageCode"] == "zh-Hans")

        # Turn 1: User speaks Chinese -> Stream A translates to English; Stream B stray echo is suppressed
        ws_a.inbox.put_nowait(json.dumps({"serverContent": {"inputTranscription": {"text": "今天天气真好"}}}))
        ws_b.inbox.put_nowait(json.dumps({"serverContent": {
            "inputTranscription": {"text": "今天天气真好"},
            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio_b}}]},
            "outputTranscription": {"text": "今天天气真好"},
            "turnComplete": True,
        }}))
        ws_a.inbox.put_nowait(json.dumps({"serverContent": {
            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio_a}}]},
            "outputTranscription": {"text": "The weather is really nice today."},
            "turnComplete": True,
        }}))

        t1_evs = []
        for _ in range(12):
            ev = ws.receive_json()
            t1_evs.append(ev)
            if ev["type"] == "turn_complete":
                break
        assert any(e["type"] == "translation" and "weather" in e["text"] and e["side"] == "a" and e["target"] == "en" for e in t1_evs)
        assert any(e["type"] == "audio" and e["data"] == audio_a and e["side"] == "a" for e in t1_evs)
        assert not any(e["type"] == "audio" and e["data"] == audio_b for e in t1_evs)

        # Turn 2: Speaker switches to English -> Stream B translates to Chinese automatically without set_target!
        ws_b.inbox.put_nowait(json.dumps({"serverContent": {
            "inputTranscription": {"text": "How are you doing?"},
            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio_b}}]},
            "outputTranscription": {"text": "你最近怎么样？"},
            "turnComplete": True,
        }}))

        t2_evs = []
        for _ in range(12):
            ev = ws.receive_json()
            t2_evs.append(ev)
            if ev["type"] == "turn_complete":
                break
        assert any(e["type"] == "translation" and "你最近怎么样" in e["text"] and e["side"] == "b" and e["target"] == "zh-Hans" for e in t2_evs)
        assert any(e["type"] == "audio" and e["data"] == audio_b and e["side"] == "b" for e in t2_evs)

        ws.send_json({"type": "stop"})


def test_silence_auto_flush_streams_live(monkeypatch):
    """Speech followed by >=1s of quiet automatically sends audioStreamEnd without waiting for Stop."""
    import struct
    now = [100.0]
    monkeypatch.setattr(LT.time, "time", lambda: now[0])

    fake_ws = FakeUpstreamWS([])
    async def fake_ws_open(url, headers, timeout, proxy):
        return fake_ws
    monkeypatch.setattr(OM, "ws_open", fake_ws_open)

    loud_b64 = base64.b64encode(struct.pack("<640h", *([4000] * 640))).decode()
    quiet_b64 = base64.b64encode(struct.pack("<640h", *([20] * 640))).decode()
    assert LT.pcm16_rms(loud_b64) > 0.1
    assert LT.pcm16_rms(quiet_b64) < 0.002

    async def _run():
        emitted = []
        async def emit(ev): emitted.append(ev)
        sess = LT.LiveTranslateSession({"gemini_key": "k"}, emit, target="en")
        await sess.start()
        # 1. Speak
        await sess.send_audio(loud_b64)
        now[0] += 0.2
        await sess.send_audio(loud_b64)
        # 2. Pause 1.2s -> should auto-send audioStreamEnd
        now[0] += 0.1
        await sess.send_audio(quiet_b64)
        now[0] += 1.15
        await sess.send_audio(quiet_b64)
        await sess.close()
        return fake_ws.sent

    sent = asyncio.run(_run())
    assert any(m.get("realtimeInput", {}).get("audioStreamEnd") is True for m in sent)


def test_ios_web_server_wiring():
    main = (ROOT / "services/api/aiw_api/main.py").read_text()
    assert "_live_tr.mount(" in main

    ios_tr = (IOS / "LiveTranslateView.swift").read_text()
    for k in ("/ws/live-translate", "/api/translate/logs", "AVAudioEngineConfigurationChange", "TranslateLogsSheet",
              "SheetChrome", "hBubbleFill", "systemGroupedBackground", "auto_bidir", "lastMeterUI",
              "原声克隆", "面对面双屏", "翻转对方屏", "rotationEffect", "术语表与风格", "set_target"):
        assert k in ios_tr, k
    assert "LazyVStack" not in ios_tr
    assert "实时翻译（同声传译）" in (IOS / "HomeChat.swift").read_text()
    assert 'case "translate":' in (IOS / "DeepLink.swift").read_text()
    assert "case .translate(" in (IOS / "ThreadsView.swift").read_text()
    # Root helper background auto-relaunch watchdog after WeChat/phone call exit
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    assert "keepalive-watch" in helper and "keepalive-stop" in helper and "__ActivateSuspended" in helper
    assert "armHelperWatchdog" in (IOS / "UIControl.swift").read_text()
    assert "AIWSpawnHelperDetached" in (IOS / "ObjCTry.m").read_text()
    assert "KeepAlive.shared.start()" in (IOS / "DesktopView.swift").read_text()

    js_tr = (WEB / "translate.js").read_text()
    for k in ("/ws/live-translate", "getDisplayMedia", "原声克隆", "标签页/屏幕音频", "面对面双语", "set_target", "auto_bidir"):
        assert k in js_tr, k
    assert "openLiveTranslate" in (WEB / "call.js").read_text()
    assert '<script src="translate.js"></script>' in (WEB / "index.html").read_text()
