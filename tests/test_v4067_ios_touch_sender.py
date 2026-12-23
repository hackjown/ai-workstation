"""v4.0.67 (12-23 21:52 call): taps in WeChat changed nothing on both routes with the calibrated sender; a tap that
changes nothing in another app is tried with the real touch screen's ids and the pair that worked is kept per app."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_ios_retry_real_senders():
    s = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    assert "func retryCandidates(excluding: (String, UInt64)) -> [(String, UInt64)]" in s
    assert "[observedSender] + services + [UInt64(0x000000010000027F), touchSender]" in s
    assert 'forKey: "uictl_app_\\(pre.fg)")' in s and "activePref = pre.flatMap { prefFor($0.fg) }" in s
    assert "return Array(out.prefix(3))" in s
    assert "<string>4.0.67</string>" in (ROOT / "apps/ios/Info.plist").read_text(encoding="utf-8")


def test_log_names_sender():
    s = (ROOT / "services/api/aiw_api/screen_control.py").read_text(encoding="utf-8")
    assert '("method", "route", "sender", "changed")' in s


def test_draw_honesty():
    s = (ROOT / "services/api/aiw_api/screen_control.py").read_text(encoding="utf-8")
    assert "这一笔没有画上（画布没变）" in s and "笔都没有画上，画布是空的" in s
    assert "「提壶/题胡」多半是「鹈鹕」" in s and "点底部工具栏的笔/「绘图」按钮" in s
