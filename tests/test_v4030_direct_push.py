"""v4.0.30 Aiw native iOS direct push over /ws/events?client=ios (offline catch-up, bundled sounds, smart Bark fallback)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aiw_api.config import Settings
from aiw_api.main import build_app

ROOT = Path(__file__).resolve().parents[1]
IOS = ROOT / "apps/ios"
WEB = ROOT / "apps/web"


def _make_app(tmp_path):
    s = Settings(
        db_path=str(tmp_path / "aiw.db"),
        artifacts_dir=str(tmp_path / "art"),
        web_dir=str(tmp_path / "noweb"),
        api_token="tok-direct-push",
    )
    return build_app(s)


def test_direct_push_bark_modes_and_offline_catchup(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    notifier = app.state.notifier
    bark_calls: list[dict] = []

    async def fake_bark(c, bark, title, body, kind, deep, cfg, level=None):
        bark_calls.append({"bark": bark, "title": title, "kind": kind, "deep": deep, "level": level})
        return True

    monkeypatch.setattr(notifier, "_bark", fake_bark)
    hdr = {"Authorization": "Bearer tok-direct-push"}

    with TestClient(app) as c:
        # Configure Bark URL with default bark_mode = "fallback"
        r = c.put("/api/settings/notify", headers=hdr, json={
            "bark_url": "https://api.day.app/testkey",
            "bark_mode": "fallback",
        })
        assert r.status_code == 200 and r.json()["bark_mode"] == "fallback" and r.json()["app_online"] is False

        # 1. While iOS app is OFFLINE -> Bark fallback fires!
        t0 = time.time() - 0.05
        r1 = c.post("/api/settings/notify/test", headers=hdr)
        assert r1.status_code == 200
        time.sleep(0.05)
        assert len(bark_calls) == 1

        # 2. iOS app connects to /ws/events?client=ios&after=<t0> -> immediately catches up missed unread notification!
        with c.websocket_connect(f"/ws/events?token=tok-direct-push&client=ios&after={t0:.3f}") as ws:
            catchup = ws.receive_json()
            assert catchup["kind"] == "notification" and catchup.get("catchup") is True
            n = catchup["notification"]
            assert n["title"] == "Aiw" and n["deep"] == "chat" and n["sound"] == "aiw-tixing" and n["group"] == "Aiw"

            # Verify GET /api/settings/notify reports app_online == True
            st = c.get("/api/settings/notify", headers=hdr).json()
            assert st["app_online"] is True and st["app_clients"] >= 1

            # Verify ping/pong keepalive
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["kind"] == "pong"

            # 3. While iOS app is ONLINE & bark_mode == "fallback" -> direct push delivers, Bark is SKIPPED (no duplicate!)
            r2 = c.post("/api/settings/notify/test", headers=hdr)
            assert r2.status_code == 200
            live = ws.receive_json()
            assert live["kind"] == "notification" and not live.get("catchup")
            time.sleep(0.05)
            assert len(bark_calls) == 1   # still 1 — Bark was skipped!

            # 4. Switch bark_mode == "always" -> BOTH direct push and Bark fire!
            c.put("/api/settings/notify", headers=hdr, json={"bark_mode": "always"})
            c.post("/api/settings/notify/test", headers=hdr)
            live2 = ws.receive_json()
            assert live2["kind"] == "notification"
            time.sleep(0.05)
            assert len(bark_calls) == 2

            # 5. Switch bark_mode == "off" -> pure Aiw direct push, Bark never fires even after disconnect!
            c.put("/api/settings/notify", headers=hdr, json={"bark_mode": "off"})

        # After iOS disconnects: app_online is False, bark_mode == "off" still skips Bark
        assert c.get("/api/settings/notify", headers=hdr).json()["app_online"] is False
        c.post("/api/settings/notify/test", headers=hdr)
        time.sleep(0.05)
        assert len(bark_calls) == 2


def test_direct_push_ios_web_and_ipa_sound_wiring():
    aiw_app = (IOS / "Sources/AiwApp.swift").read_text()
    for k in ("client=ios&after=", "deliverLocalNotification", "interruptionLevel = .timeSensitive",
              "threadIdentifier", "UNNotificationSoundName", "ensureConnected()"):
        assert k in aiw_app, k

    api_swift = (IOS / "Sources/API.swift").read_text()
    assert "c?.queryItems ?? []" in api_swift and "reconnectIfNeeded()" in api_swift and "sendPing" in api_swift

    desktop = (IOS / "Sources/DesktopView.swift").read_text()
    assert "Hub.shared.ensureConnected()" in desktop

    settings_v = (IOS / "Sources/SettingsView.swift").read_text()
    assert "DirectPushSection()" in settings_v and "bark_mode" in settings_v and "中文语音（锁屏也响）" in settings_v

    build_sh = (IOS / "build-ipa.sh").read_text()
    assert "cp ../web/sounds/aiw-*.caf $APP/" in build_sh

    ui_js = (WEB / "ui.js").read_text()
    app_js = (WEB / "app.js").read_text()
    assert "bark_mode" in ui_js and "Aiw 原生直推" in ui_js
    assert "bark_mode" in app_js


def test_distinct_voice_sounds_per_notification_type():
    from aiw_api import notify as N

    cases = [
        ("done", "任务完成", "task/1", "aiw-wancheng"),
        ("done", "自动化完成：每日备份", "chat", "aiw-zidonghua"),
        ("done", "手机例程完成：每日签到", "chat", "aiw-zidonghua"),
        ("failed", "任务失败", "task/2", "aiw-shibai"),
        ("confirm", "需要你确认", "task/3", "aiw-shouquan"),
        ("callrec_todo", "通话提醒：黄艳 交代了 2 件事", "callrec/r1", "aiw-tonghua"),
        ("reply", "Cue 回复了", "bots", "aiw-yinqing"),
        ("reply", "引擎群聊「开发群」", "bots", "aiw-qunliao"),
        ("reply", "小秘回复了", "chat?m=1", "aiw-huifu"),
        ("checkin", "自动签到 3/3 成功", "chat", "aiw-qiandao"),
        ("watch", "京东降价：耳机", "monitor/w1", "aiw-jiangjia"),
        ("watch", "订单已提交：耳机", "monitor/w1", "aiw-xiadan"),
        ("watch_error", "监控出错了", "monitor/w1", "aiw-jiankong"),
        ("event", "15 分钟后：产品会", "chat", "aiw-richeng"),
        ("review", "每日回顾", "chat", "aiw-huigu"),
        ("health", "今日健康小结", "chat", "aiw-jiankang"),
        ("muse_auth_expired", "Meta Muse 登录已过期", "bots", "aiw-denglu"),
        ("connector", "Google 需要重新授权", "chat", "aiw-denglu"),
        ("xhs_login", "小红书需要登录一次", "chat", "aiw-xiaohongshu"),
        ("test", "Aiw", "chat", "aiw-tixing"),
    ]
    sounds_dir = WEB / "sounds"
    for kind, title, path, expected in cases:
        got = N.sound_for(kind, title, path)
        assert got == expected, (kind, title, path, got, expected)
        assert (sounds_dir / f"{got}.caf").stat().st_size > 10000
    assert len(N.SOUNDS) == 22
    for fname, _label in N.SOUNDS.values():
        assert (sounds_dir / f"{fname}.caf").stat().st_size > 10000

