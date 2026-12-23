"""v4.0.68: fix iOS ui_drag/ui_draw bypassing root helper + real sender, auto-retry drag/draw/swipe senders,
auto-compute canvas pixel diff region, filter WeChat empty full-screen shells & off-screen nodes, skip checkSeq
on no-tree apps, serialize per-device screen actions, expose batch screen_draw and coordinate screen_type."""
import asyncio
from pathlib import Path

from aiw_api import device_bridge as db, screen_control as sc

ROOT = Path(__file__).resolve().parent.parent


def test_version_bumped():
    assert "<string>4.0.68</string>" in (ROOT / "apps/ios/Info.plist").read_text(encoding="utf-8")
    assert "<string>4.0.68</string>" in (ROOT / "apps/mac/Info.plist").read_text(encoding="utf-8")
    assert "versionName=4.0.68" in (ROOT / "apps/android/version.properties").read_text(encoding="utf-8")


def test_ios_canvas_uses_play_route_and_auto_region():
    cg = (ROOT / "apps/ios/Sources/CanvasGestures.swift").read_text(encoding="utf-8")
    draw_fn = cg[cg.index("func drawStrokes("):cg.index("func dragPath(")]
    drag_fn = cg[cg.index("func dragPath("):cg.index("private func fingerXY(")]
    assert "play(steps)" in draw_fn and '"route": lastRoute' in draw_fn and "Self.hex(lastSender)" in draw_fn
    assert "play(steps)" in drag_fn and '"route": lastRoute' in drag_fn and "Self.hex(lastSender)" in drag_fn
    assert 'if rect == nil, tool == "ui_drag"' in cg
    assert 'if rect == nil, tool == "ui_draw"' in cg
    assert "if pre.rect == nil && diff >= 12" in cg

    ui = (ROOT / "apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    assert 'func play(_ steps: [Step]' in ui and "private func play(" not in ui
    assert '["ui_drag", "ui_draw", "ui_swipe"].contains(tool)' in ui
    assert 'if skipTree(frontBundle() ?? "") { return }' in ui
    assert "n.frame.width >= sc.width * 0.95 && n.frame.height >= sc.height * 0.85" in ui
    assert 'else if offScreen { line += " (屏外)" }' in ui


def test_screen_draw_routing_and_norm_coords():
    assert "screen_draw" in sc.SCREEN_TOOLS

    class _S:
        screen_pts = (390.0, 844.0)
        _ev = lambda self, *a, **k: None  # noqa: E731
        _to_points = sc.ScreenControl._to_points

    s = _S()
    # screen_draw normalizes 0-1000 strokes -> screen points
    a = s._to_points("screen_draw", {"strokes": [[[0, 0], [500, 500], [1000, 1000]], [[200, 200], [800, 200]]]})
    assert a["strokes"] == [[[0.0, 0.0], [195.0, 422.0], [390.0, 844.0]], [[78.0, 168.8], [312.0, 168.8]]]

    err, tool, raw = sc.route("iphone", "screen_draw", a)
    assert err is None and tool == "ui_draw" and raw["space"] == "screen" and len(raw["strokes"]) == 2
    assert len(raw["strokes"][0]) > 3  # smoothed

    err_m, tool_m, raw_m = sc.route("mac", "screen_draw", a)
    assert err_m is None and tool_m == "mac_draw" and len(raw_m["strokes"]) == 2

    # screen_type supports nx/ny coordinates for no-AX apps (WeChat)
    t_a = s._to_points("screen_type", {"nx": 500, "ny": 100, "text": "文件传输助手", "enter": True})
    assert (t_a["x"], t_a["y"]) == (195.0, 84.4)
    err_t, tool_t, raw_t = sc.route("iphone", "screen_type", t_a)
    assert err_t is None and tool_t == "ui_type" and raw_t["x"] == 195.0 and raw_t["y"] == 84.4
    assert db.validate_ui("ui_type", raw_t)[0] is None
    assert db.validate_mac("mac_type", {"text": "hello", "x": 200, "y": 300, "enter": False})[0] is None


def test_exec_serialized_mac_draw_and_popover_hint():
    order = []

    class Hub:
        def last_tree(self, dev):
            return '[0] button "字重" value="非常细" (22,634,32,32) tap'

        async def call(self, tool, raw, ttl=20.0, device_id=None):
            order.append(("start", tool, raw.get("quick")))
            await asyncio.sleep(0.03)
            order.append(("end", tool))
            if tool == "ui_drag":
                return {"ok": True, "result": {"changed": False, "foreground": "com.apple.freeform",
                                               "tree": '[0] button "字重" value="非常细" (22,634,32,32) tap'}}
            return {"ok": True, "result": {"changed": True, "foreground": "com.apple.freeform"}}

    async def noop(*_a, **_k):
        return True

    ctrl = sc.ScreenControl(None, Hub(), noop, noop)
    ctrl.device, ctrl.device_id, ctrl.active = "iphone", "dev1", True
    ctrl.screen_pts = (390.0, 844.0)

    # Concurrent tap + drag on same device must run strictly serially (no interleaving)
    async def run_both():
        return await asyncio.gather(
            ctrl.run_tool("screen_tap", {"nx": 500, "ny": 300}),
            ctrl.run_tool("screen_drag", {"points": [[300, 400], [600, 400]]}),
        )

    res_tap, res_drag = asyncio.run(run_both())
    assert order[0][0] == "start" and order[1][0] == "end" and order[2][0] == "start" and order[3][0] == "end"
    assert "字重" in res_drag and "关掉设置框" in res_drag

    # Mac screen_draw sends intermediate strokes with quick=True and last without quick
    order.clear()
    ctrl.device = "mac"
    ctrl.screen_pts = (1440.0, 900.0)
    out = asyncio.run(ctrl.run_tool("screen_draw", {"strokes": [[[100, 100], [200, 200]], [[300, 300], [400, 400]]]}))
    assert "共画了 2 笔" in out
    starts = [x for x in order if x[0] == "start"]
    assert starts == [("start", "mac_drag", True), ("start", "mac_drag", None)]
