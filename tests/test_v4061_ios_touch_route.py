"""v4.0.61 (field task 12-23, 微信找「旺角广告」): touches that reach other apps (root helper route, saved by a 自检
step that taps a row in 设置), screenshots in screen points, open_app already in front is not "no change", find-type
tasks stop once the target is seen, and apps without an AX tree skip the empty reads."""
import re
from pathlib import Path

from aiw_api.device_bridge import validate_ui

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios"
RT = ROOT / "services/agent-runtime/agent_runtime"


def _src(p):
    return p.read_text(encoding="utf-8")


def test_version():
    info = _src(IOS / "Info.plist")
    assert re.search(r"<string>4\.0\.[6-9]\d</string>", info) and re.search(r"<key>CFBundleVersion</key><string>1[3-9]\d</string>", info)


def test_helper_touch_command():
    m = _src(IOS / "Helper/aiwhelper.m")
    assert "static int cmdTouch(int argc, const char **argv)" in m
    assert '[cmd isEqualToString:@"touch"]' in m and "return cmdTouch(argc, argv);" in m
    body = m[m.index("static BOOL loadHIDApi("):m.index("static int cmdKeepaliveStop(")]
    for s in ("IOHIDEventSystemClientDispatchEvent", "IOHIDEventCreateDigitizerFingerEvent", "setInt(hand, 0xB0019, 1)",
              "(0x1 | 0x2 | 0x20)", "usleep((useconds_t)(ms * 1000))"):
        assert s in body, s
    ents = _src(IOS / "Helper/entitlements.plist")
    assert "com.apple.private.hid.client.event-dispatch" in ents and "com.apple.private.hid.client.service-protected" in ents


def test_app_routes():
    u = _src(IOS / "Sources/UIControl.swift")
    assert 'UserDefaults.standard.string(forKey: "uictl_route")' in u
    assert "private func helperGesture(_ steps: [Step]" in u and "AIWSpawnHelper(path, args, 15, &out, &err)" in u
    assert "func play(_ steps: [Step]" in u   # v4.0.68: internal so CanvasGestures.swift uses play() too
    # unlock keypad points never go on a helper command line; 自检 calibration stays on aiw's own window
    assert 'self.touchTap(p, hold: 0.07, route: "app")' in u
    assert 'touchTap(c, sender: s, coords: m, route: "app")' in u
    tap = u[u.index("private func tapVerified("):u.index("private func drag(")]
    assert "retryCandidates(excluding: (lastRoute, lastSender))" in tap   # v4.0.67 replaced the one other-route retry
    assert "uictl_app_" in tap


def test_selftest_cross_app_step():
    u = _src(IOS / "Sources/UIControl.swift")
    assert 'add("跨 App 点击（设置里点一行）", crossAppTap(), crossAppDetail, t0)' in u
    fn = u[u.index("private func crossAppTap()"):]
    assert 'UserDefaults.standard.set(ran, forKey: "uictl_route")' in fn and '"通用", "General"' in u


def test_screenshot_in_points():
    assert validate_ui("ui_screenshot", {}) == (None, {"max_side": 1280, "quality": 0.7, "space": "points"})
    assert "space" not in validate_ui("ui_screenshot", {"max_side": 1600})[1]   # explicit size: as asked
    u = _src(IOS / "Sources/UIControl.swift")
    assert '(a["space"] as? String) == "points"' in u and "Int(max(screen.width, screen.height).rounded())" in u
    p = _src(RT / "phone.py")
    assert "scale=1 时图片像素就是点" in p


def test_already_front_and_find_done():
    from agent_runtime.phone import Guard
    g = Guard(stop_after=2)
    r = {"changed": False, "method": "already_front", "foreground": "com.tencent.xin"}
    assert g.feed("device_ui_open_app", True, r, {"bundle_id": "com.tencent.xin"}) == (None, None)
    assert g.nochange == 0
    u = _src(IOS / "Sources/UIControl.swift")
    assert 'r["method"] as? String == "already_front"' in u and 'r["changed"] = true' in u
    assert "「找到 / 看看 / 有没有 / 在哪」这类任务" in _src(RT / "phone.py")


def test_empty_tree_apps_skip_reads():
    u = _src(IOS / "Sources/UIControl.swift")
    assert "private var emptyTree: [String: (count: Int, at: Date)]" in u
    snap = u[u.index("private func snapshot(store: Bool)"):]
    assert "if skipTree(fg0) {" in snap[:400]
    assert "!skipTree(post.fg)" in u
