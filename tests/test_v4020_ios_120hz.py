"""v4.0.20 iOS 120 Hz: Info.plist lifts the 60 Hz cap, no 30 fps TimelineView cap, 设置「强制 120Hz」 (default off)
keeps an 80-120 Hz CADisplayLink only in the foreground."""
import plistlib
import re
from pathlib import Path

IOS = Path(__file__).resolve().parents[1] / "apps" / "ios"
SRC = IOS / "Sources"


def test_plist_disables_minimum_frame_duration_app_only():
    assert plistlib.loads((IOS / "Info.plist").read_bytes())["CADisableMinimumFrameDurationOnPhone"] is True
    assert "CADisableMinimumFrameDurationOnPhone" not in plistlib.loads((IOS / "Share" / "Info.plist").read_bytes())


def test_no_30_or_60_fps_caps():
    for f in SRC.glob("*.swift"):
        s = f.read_text(encoding="utf-8")
        assert not re.search(r"minimumInterval:\s*1(?:\.0)?\s*/\s*(?:30|60)\b", s), f.name
        assert not re.search(r"preferredFramesPerSecond\s*=\s*(?:30|60)\b", s), f.name
    assert "minimumInterval: 1 / 120" in (SRC / "HomeV2.swift").read_text(encoding="utf-8")


def test_force_120hz_setting_and_display_link():
    hr = (SRC / "HighRefresh.swift").read_text(encoding="utf-8")
    assert "CAFrameRateRange(minimum: 80, maximum: 120, preferred: 120)" in hr
    assert "invalidate()" in hr and "Low Power Mode" in hr
    st = (SRC / "SettingsView.swift").read_text(encoding="utf-8")
    assert 'Toggle("强制 120Hz"' in st and "@AppStorage(HighRefresh.key) private var force120 = false" in st
    app = (SRC / "AiwApp.swift").read_text(encoding="utf-8")
    assert "HighRefresh.shared.update(enabled: force120, foreground: p == .active)" in app
