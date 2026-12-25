"""v4.0.79: eliminate WeChat AX lag, fix cross-app touch sender poisoning & parent hand (x,y), and sync call timezone."""
from datetime import datetime, timezone
from pathlib import Path

from aiw_api import omni_call as oc
from aiw_api import screen_control as sc

ROOT = Path(__file__).resolve().parent.parent


def test_ios_wechat_ax_lag_and_iosurface_reuse():
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    # 1. WeChat / Douyin skip 25-depth recursive AX children walk and 2s contentWait polling
    assert 'static let noRecursiveWalkApps: Set<String> = ["com.tencent.xin", "com.ss.iphone.ugc.Aweme"]' in ui
    assert "if nodes.isEmpty && source.isEmpty && !noWalk && !pastDeadline()" in ui
    # 2. Global AX automation is turned off when screen control goes idle
    assert "func suspendAutomationIfIdle()" in ui
    assert "UIControl.shared.suspendAutomationIfIdle()" in ui
    # 3. Full-screen screenshot reuses IOSurface instead of allocating ~12MB per frame
    assert "reusableSurface(&shotSurface)" in ui and "reusableSurface(&sigSurface)" in ui


def test_ios_touch_sender_anti_poison_and_parent_hand_xy():
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    hm = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text(encoding="utf-8")

    # 1. Ephemeral per-boot sender IDs are never persisted to UserDefaults; legacy poisoned uictl_app_* is removed
    assert 'UserDefaults.standard.set("\\(lastRoute)|' not in ui
    assert 'UserDefaults.standard.removeObject(forKey: "uictl_app_' in ui
    assert "sessionAppPrefs" in ui and "lastWorkingPref" in ui

    # 2. Touch monitor strictly filters for real finger touches (0xB0009 Touch != 0), ignoring proximity digitizers
    assert "0xB0009 /* kIOHIDEventFieldDigitizerTouch */" in ui
    assert "primaryTouch + secondaryIntegrated" in ui

    # 3. Parent hand digitizer event carries real (x, y) + Position (0x4) mask in both Swift and root aiwhelper
    assert "mask, 0, x, y, 0, 0, 0, touching, touching, 0)" in ui
    assert "mask, 0, x, y, 0, 0, 0, touching, touching, 0);" in hm

    # 4. Swipe direction guidance clarifies Chinese "往上滑下一条" -> direction="down"
    assert "往上滑" in sc.NOTE and 'direction 必须填 "down"' in sc.NOTE


def test_call_timezone_evening_greeting_and_manual_override(monkeypatch):
    # 2026-12-25 14:28 UTC == 2026-12-25 22:28 Asia/Shanghai (Friday night!)
    ts_night = datetime(2026, 12, 25, 14, 28, tzinfo=timezone.utc).timestamp()
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.delenv("AIW_TZ", raising=False)

    # Default fallback (even when container TZ=UTC) must be Asia/Shanghai -> 22:28 晚上好!
    ti_default = oc.local_time_info("", None, now_ts=ts_night)
    assert ti_default["tz"] == "Asia/Shanghai"
    assert ti_default["hour"] == 22 and ti_default["period"] == "晚上"
    assert "晚上好" in ti_default["greet"] and "下午好" not in ti_default["greet"].split("（")[0]

    # 2026-12-25 10:30 UTC == 2026-12-25 18:30 Asia/Shanghai (used to say "早上好" on UTC!)
    ts_early_evening = datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc).timestamp()
    ti_1830 = oc.local_time_info("Asia/Shanghai", None, now_ts=ts_early_evening)
    assert ti_1830["hour"] == 18 and ti_1830["period"] == "晚上" and ti_1830["greet"].startswith("晚上好")

    # Client-reported tz (e.g., America/New_York: 14:28 UTC == 09:28 EST 上午) works automatically
    ti_ny = oc.local_time_info("America/New_York", None, now_ts=ts_night)
    assert ti_ny["tz"] == "America/New_York" and ti_ny["hour"] == 9 and ti_ny["period"] == "上午"

    # Explicit models.omni_timezone setting overrides client tz
    class FakeStore:
        def kv_get(self, k, default=None):
            if k == "models":
                return {"omni_timezone": "Asia/Tokyo"}
            return default or {}

        def all(self, *_a, **_k):
            return []

    class FakeChat:
        store = FakeStore()
        memory = None

        def agent_name(self):
            return "小秘"

        def recent_text(self, _n):
            return ""

    ti_override = oc.local_time_info("America/New_York", FakeChat(), now_ts=ts_night)
    assert ti_override["tz"] == "Asia/Tokyo" and ti_override["hour"] == 23

    inst = oc.instructions_for(FakeChat(), video=False, tz="Asia/Shanghai")
    assert "当前用户本地时间：" in inst and "Asia/Tokyo" in inst

    # Dockerfile sets TZ=Asia/Shanghai + tzdata; iOS and Web pass tz on start
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "TZ=Asia/Shanghai" in df and "tzdata" in df
    cv = (ROOT / "apps/ios/Sources/CallView.swift").read_text(encoding="utf-8")
    assert '"tz": TimeZone.current.identifier' in cv
    cjs = (ROOT / "apps/web/call.js").read_text(encoding="utf-8")
    assert "resolvedOptions().timeZone" in cjs
