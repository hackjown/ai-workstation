"""v4.0.64 (OpenSkydive 352feb0 P0 speed): Mac frames captured at their own size + ImageIO JPEG, keyboard plan steps
skip the tree reads the next keyboard step does not need, the call's tree read runs beside its frames; and the Mac app
keeps its privacy grants across overwrites (designated requirement on the bundle id)."""
import re
from pathlib import Path

from aiw_api import screen_control as sc

ROOT = Path(__file__).resolve().parent.parent
MAC = ROOT / "apps/mac"


def _src(p):
    return p.read_text(encoding="utf-8")


def test_version():
    info = _src(MAC / "Info.plist")
    assert re.search(r"<string>4\.0\.[6-9]\d</string>", info) and re.search(r"<string>1[3-9]\d</string>", info)


def test_capture_at_frame_size_and_imageio_jpeg():
    m = _src(MAC / "Sources/MacControl.swift")
    assert "guard let img = try await capture(maxSide: cap)" in m
    assert "let k = maxSide > 0 ? min(1, maxSide / full) : 1" in m
    assert "CGImageDestinationCreateWithData(data, \"public.jpeg\" as CFString, 1, nil)" in m
    assert "NSBitmapImageRep(cgImage: scaled)" not in m


def test_quick_keyboard_steps():
    m = _src(MAC / "Sources/MacControl.swift")
    assert "@TaskLocal static var quick = false" in m and "if Self.quick { return \"\" }" in m
    assert "Self.$quick.withValue(true)" in m
    assert sc.blind_step({"key": "cmd+a"}) and sc.blind_step({"type": "hello"}) and sc.blind_step({"scroll": "down"})
    assert not sc.blind_step({"type": "x", "into": "搜索"}) and not sc.blind_step({"tap": "OK"})
    assert not sc.blind_step({"wait": {"ms": 300}}) and not sc.blind_step(None)
    d = _src(ROOT / "services/api/aiw_api/device_bridge.py")
    assert 'quick = bool((args or {}).get("quick")) and tool in ("mac_type", "mac_key", "mac_scroll", "mac_drag")' in d


def test_tree_beside_frames():
    s = _src(ROOT / "services/api/aiw_api/screen_control.py")
    assert "self._tree_job = asyncio.create_task(self._tree_context())" in s
    assert "tj, self._tree_job = getattr(self, \"_tree_job\", None), None" in s


def test_grants_survive_overwrite():
    b = _src(MAC / "build-app.sh")
    assert "-r='designated => identifier \"com.hackjown.aiworkstation.mac\"'" in b
