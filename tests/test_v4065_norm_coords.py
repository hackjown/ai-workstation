"""v4.0.65 (12-23 21:19 call): picture positions as 0-1000 (nx/ny, drag points, out-of-screen x/y), act log names the
injection route, 无边记 by name."""
from pathlib import Path

from aiw_api import screen_control as sc

ROOT = Path(__file__).resolve().parent.parent


class _S:
    screen_pts = (390.0, 844.0)
    _ev = lambda self, *a, **k: None  # noqa: E731
    _to_points = sc.ScreenControl._to_points


def test_nx_ny_and_out_of_range():
    s = _S()
    a = s._to_points("screen_tap", {"nx": 500, "ny": 500})
    assert (a["x"], a["y"]) == (195.0, 422.0) and "nx" not in a
    a = s._to_points("screen_tap", {"x": 463, "y": 142})      # Gemini's 0-1000 in x/y
    assert (a["x"], a["y"]) == (180.6, 119.8)
    a = s._to_points("screen_tap", {"x": 50, "y": 265})       # inside the screen: screen points stay
    assert (a["x"], a["y"]) == (50, 265)
    a = s._to_points("screen_drag", {"points": [[0, 0], [1000, 1000]]})
    assert a["points"] == [[0.0, 0.0], [390.0, 844.0]]
    a = s._to_points("screen_drag", {"points": [[10, 10], [20, 20]], "normalized": False})
    assert a["points"] == [[10, 10], [20, 20]]


def test_aliases_and_loctable():
    assert sc.IPHONE_APPS.get("无边记") == "com.apple.freeform"
    assert "InfoPlist.loctable" in (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    assert "v4.0.65: which injection" in (ROOT / "services/api/aiw_api/screen_control.py").read_text(encoding="utf-8")
