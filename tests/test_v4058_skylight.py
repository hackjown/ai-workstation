"""v4.0.58 (OpenSkydive v0.1.9 SkyLight route, opt-in): Chromium / Electron windows get a background click on the
SkyLight route, and mac_type / mac_key with `app` type into an app that is not in front without switching the front."""
from pathlib import Path

from aiw_api import device_bridge as DB

ROOT = Path(__file__).resolve().parent.parent
MAC = ROOT / "apps/mac/Sources"


def test_mac_type_app_validation():
    e, a = DB.validate_mac("mac_type", {"text": "你好", "app": " Cursor "})
    assert e is None and a["app"] == "Cursor"
    assert DB.validate_mac("mac_type", {"text": "x", "app": "Cursor", "index": 2})[0]
    assert DB.validate_mac("mac_type", {"text": "x", "app": "a/b"})[0]
    assert "app" not in DB.validate_mac("mac_type", {"text": "x"})[1]


def test_mac_key_app_validation():
    e, a = DB.validate_mac("mac_key", {"keys": "cmd+s", "app": "Code"})
    assert e is None and a["app"] == "Code"
    assert DB.validate_mac("mac_key", {"keys": "space", "app": "Code", "hold_ms": 300})[0]


def test_background_newline_is_high_risk():
    assert DB.device_risk("mac_type", {"text": "a\nb", "app": "Slack"})[0] == DB.RISK_HIGH
    assert DB.device_risk("mac_type", {"text": "a\nb"})[0] == DB.RISK_MEDIUM
    assert DB.device_risk("mac_key", {"keys": "return", "app": "Slack"})[0] == DB.RISK_HIGH
    assert DB.device_risk("mac_key", {"keys": "return"})[0] == DB.RISK_MEDIUM


def test_schema_and_mac_sources():
    assert "app" in DB.TOOLS["mac_type"][3] and "app" in DB.TOOLS["mac_key"][3]
    sl = (MAC / "SkyLight.swift").read_text()
    for s in ("SLEventPostToPid", "SLPSPostEventRecordTo", "SLSEventAuthenticationMessage", "MIT License", "Cua"):
        assert s in sl
    mc = (MAC / "MacControl.swift").read_text()
    assert '"skylight_route"' in mc and "bgType" in mc and "bgKey" in mc
    assert 'skylight: { self.useSkyLight(pid: $0) }' in mc       # second half of v4.0.58: per-window route
    assert "SkyLight 后台路线" in (MAC / "App.swift").read_text()
    assert 'route: "sl"' in (MAC / "BgPointer.swift").read_text() or '"sl")' in (MAC / "BgPointer.swift").read_text()
