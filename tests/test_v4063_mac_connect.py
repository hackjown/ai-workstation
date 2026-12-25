"""v4.0.63: the Mac settings window shows the real connection state and the log records connect / failure."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAC = ROOT / "apps/mac/Sources"


def test_version():
    info = (ROOT / "apps/mac/Info.plist").read_text(encoding="utf-8")
    assert re.search(r"<string>4\.0\.[6-9]\d</string>", info) and re.search(r"<string>1[3-9]\d</string>", info)


def test_connect_status_and_log():
    b = (MAC / "Bridge.swift").read_text(encoding="utf-8")
    a = (MAC / "App.swift").read_text(encoding="utf-8")
    assert 'AppLog.write("bridge: connecting to' in b and 'AppLog.write("bridge: disconnected/failed:' in b
    assert "10 秒没有回应" in b and "static func isLAN(_ server: String) -> Bool" in b
    assert "@ObservedObject private var bridge = Bridge.shared" in a
    assert '"连不上：\\(bridge.lastError)"' in a and "隐私与安全性 › 本地网络" in a
