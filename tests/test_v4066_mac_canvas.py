"""v4.0.66 (12-23 21:27 call): a picture decides "changed" on Mac when the tree did not move (Excel cells, Freeform
strokes); return after typing outside chat apps runs without asking; the model draws when asked."""
from pathlib import Path

from aiw_api import screen_control as sc

ROOT = Path(__file__).resolve().parent.parent


def test_version():
    assert "<string>4.0.66</string>" in (ROOT / "apps/mac/Info.plist").read_text(encoding="utf-8")


def test_pixel_change():
    m = (ROOT / "apps/mac/Sources/MacControl.swift").read_text(encoding="utf-8")
    assert "pixBefore = await pixelSig()" in m and 'r["pixel_changed"] = true' in m
    assert "cfg.showsCursor = cursor" in m


def test_enter_outside_chat_apps():
    a = {"text": "月份", "enter": True}
    assert sc.needs_confirm(None, "mac", "mac_type", a, "", "Microsoft Excel") == ""
    assert sc.needs_confirm(None, "mac", "mac_type", a, "", "微信") != ""
    assert sc.needs_confirm(None, "mac", "mac_type", a, "", "Safari浏览器") != ""          # web chats send on return
    assert sc.needs_confirm(None, "mac", "mac_type", a, "", "") != ""          # front app unknown: ask
    assert sc.needs_confirm(None, "mac", "mac_type", {"text": "月份", "enter": True, "app": "Excel"}, "", "Microsoft Excel") != ""


def test_draw_prompt():
    s = (ROOT / "services/api/aiw_api/screen_control.py").read_text(encoding="utf-8")
    assert "用户要你画画时就动手画，不要推辞" in s
