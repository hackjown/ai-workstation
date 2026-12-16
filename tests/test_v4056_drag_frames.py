"""v4.0.56: screen_drag (key points smoothed locally), key hold, change-driven frames."""
import asyncio
import base64
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "agent-runtime"))

from aiw_api import device_bridge as DB  # noqa: E402
from aiw_api import screen_control as SC  # noqa: E402


def test_mac_drag_smooths_key_points():
    err, a = DB.validate_mac("mac_drag", {"points": [[100, 100], [200, 160], [300, 100]], "modifiers": "Shift"})
    assert err is None
    assert len(a["path"]) > 20 and len(a["dts"]) == len(a["path"]) - 1
    assert a["path"][0] == [100.0, 100.0] and a["path"][-1] == [300.0, 100.0]
    assert max(p[1] for p in a["path"]) > 150           # passes near the middle key point
    assert a["modifiers"] == "shift" and a["button"] == "left" and a["hold_ms"] == 80


def test_mac_drag_straight_and_errors():
    err, a = DB.validate_mac("mac_drag", {"points": [[0, 0], [100, 0], [100, 100]], "smooth": False, "duration_ms": 500})
    assert err is None and sum(a["dts"]) <= 520 and all(abs(p[1]) < 0.01 or abs(p[0] - 100) < 0.01 for p in a["path"])
    assert DB.validate_mac("mac_drag", {"points": [[1, 1]]})[0]
    assert DB.validate_mac("mac_drag", {"points": [[1, 1], [2, 2]], "modifiers": "fn"})[0]
    assert "mac_drag" in DB.MAC_ACTIONS


def test_mac_key_hold():
    assert DB.validate_mac("mac_key", {"keys": "space", "hold_ms": 800})[1] == {"keys": "space", "hold_ms": 800}
    assert DB.validate_mac("mac_key", {"keys": "left", "hold_ms": 99999})[1]["hold_ms"] == 5000
    assert DB.validate_mac("mac_key", {"keys": "cmd+t"})[1] == {"keys": "cmd+t"}


def test_route_screen_drag_and_hold():
    e, t, a = SC.route("mac", "screen_drag", {"points": [[1, 2], [3, 4]], "modifiers": "shift"})
    assert (e, t) == (None, "mac_drag") and a["modifiers"] == "shift"
    assert SC.route("mac", "screen_key", {"key": "space", "hold_ms": 500})[2] == {"keys": "space", "hold_ms": 500}
    e, t, a = SC.route("iphone", "screen_drag", {"points": [[10, 10], [50, 80], [90, 10]]})
    assert (e, t) == (None, "ui_drag") and a["space"] == "screen" and len(a["path"]) > 3
    assert SC.route("iphone", "screen_drag", {"points": [[1, 1]]})[0]
    assert "screen_drag" in SC.SCREEN_TOOLS
    assert SC.needs_confirm(None, "mac", "mac_drag", {"path": [[0, 0], [1, 1]]}, "") == ""


def _jpeg(color):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 40), color).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def test_frames_only_when_screen_changes():
    shots = [_jpeg((200, 200, 200))] * 3 + [_jpeg((20, 20, 20))]
    sent = []

    class Hub:
        async def capture(self, tool, args, dev, ttl=6.0):
            return {"ok": True, "result": {"jpeg_b64": shots.pop(0), "width": 64, "height": 40}}

    async def frame(b):
        sent.append(b)
        return True

    async def ctx(t):
        return True
    s = SC.ScreenControl(None, Hub(), frame, ctx, cfg={"fps": 1.0, "mac_fps": 1.0, "max_video_s": 600})
    s.device, s.device_id, s.active = "mac", "m", True
    run = asyncio.run
    assert run(s._frame()) is True          # first frame always goes
    assert run(s._frame()) is False         # same screen: skipped
    s.force_frame = True                    # right after an action: goes anyway
    assert run(s._frame()) is True
    assert run(s._frame()) is True          # changed screen
    assert len(sent) == 3 and s.stats.get("same") == 1
