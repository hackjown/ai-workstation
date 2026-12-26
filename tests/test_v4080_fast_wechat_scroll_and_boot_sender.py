"""v4.0.80: 0ms boot-bound real touch sender, ~350ms zero-AX WeChat swipes, clean retry notes & no double-scroll."""
from datetime import datetime, timezone
from pathlib import Path

from aiw_api import omni_call as oc
from aiw_api import screen_control as sc

ROOT = Path(__file__).resolve().parent.parent


def test_boot_bound_touch_sender_and_common_modes_monitor():
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    app = (ROOT / "apps/ios/Sources/AiwApp.swift").read_text(encoding="utf-8")
    assert 'sysctlbyname("kern.boottime"' in ui
    assert 'private static let bootSendersKey = "uictl_boot_senders"' in ui
    assert "loadBootSenders()" in ui and "saveBootSenders(" in ui
    assert "CFRunLoopMode.commonModes.rawValue" in ui
    assert "if UIControl.shared.available { _ = UIControl.shared }" in app


def test_fast_zero_ax_wechat_swipe_and_clean_retry_note():
    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    # Pure gestures skip pre-action 400ms AX read; WeChat/Douyin swipe & drag skip post-action AX read and exit waitStable early
    assert "isGesture ? pixelSnapshot() : snapshot(store: false)" in ui
    assert "fastScroll && midPd > 0.025" in ui
    # Winning retry clears stale "界面没有变化" note from initial failed attempt
    assert 'r.removeValue(forKey: "note")' in ui and 'out.removeValue(forKey: "note")' in ui


def test_scroll_describe_and_no_double_scroll_and_1114_morning():
    msg = sc.describe("ui_swipe", {"ok": True, "result": {"changed": True, "foreground": "com.tencent.xin"}})
    assert msg.startswith("已完成滚动") and "无需再补调 screen_drag" in msg
    assert "严禁在同一轮紧接着又补调一次 screen_drag" in sc.NOTE

    # 11:14 Asia/Shanghai (03:14 UTC) -> 上午好 (not 中午好); 12:00 Asia/Shanghai (04:00 UTC) -> 中午好
    ts_1114 = datetime(2026, 12, 26, 3, 14, tzinfo=timezone.utc).timestamp()
    ti_1114 = oc.local_time_info("Asia/Shanghai", None, now_ts=ts_1114)
    assert ti_1114["period"] == "上午" and ti_1114["greet"] == "上午好"

    ts_1200 = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc).timestamp()
    ti_1200 = oc.local_time_info("Asia/Shanghai", None, now_ts=ts_1200)
    assert ti_1200["period"] == "中午" and ti_1200["greet"] == "中午好"
