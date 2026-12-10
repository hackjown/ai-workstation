"""v4.0.31 iOS 后台常驻深度省电优化（不破坏任何功能）.

Verifies:
1. TrollStore native zero-audio background assertion (`BKSProcessAssertion` / `RBSAssertion` with
   `PreventSuspend | AllowIdleSleep`, `com.apple.multitasking.unlimitedassertions`) is attempted first
   so Audio DSP sleeps and `ExternalAudioGuard` 1s/3s polling stops completely when idle.
2. Silent WAV fallback uses a 60s cached buffer (60x fewer loop wakeups than 1s) and `LocationKeepAlive`
   uses a real 1000m `distanceFilter` + 20s coalesced retry timer.
3. Heartbeat file updates use in-place `utimes()` (`AIWTouchFileMtime`) every ~60s instead of atomic
   temp-file writes every 8s; `aiwhelper keepalive-watch` sleeps 30s with a 180s stale threshold.
4. Both WebSockets (`DeviceBridge` + `Hub`/`Socket`) switch to aligned 55s + 12s tolerance pings in
   background using a single RFC 6455 `sendPing` frame (no redundant JSON double-packets).
5. `CallRecorder` relaxes idle scanning to 15 min (`idleScanEvery = 900`) and watchdog to 30 min
   (`watchdogEvery = 1800`), while keeping 60s fast cadence when recordings are pending.
6. Hidden background UI wakeups are eliminated: `MateView` pauses standalone (`bus == false`)
   `WKWebView` animations when inactive; `HomeStage` and `DesktopPane` no longer run `.autoconnect()`
   background timers.
"""
import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios"
SRC = IOS / "Sources"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_trollstore_native_assertion_entitlements_and_objc():
    ent = plistlib.loads((IOS / "entitlements.plist").read_bytes())
    assert ent.get("com.apple.multitasking.unlimitedassertions") is True
    assert ent.get("com.apple.multitasking.systemappassertions") is True
    assert ent.get("com.apple.runningboard.assertions.frontboard") is True
    assert "com.apple.runningboard" in ent.get("com.apple.security.exception.mach-lookup.global-name", [])
    # TrollStore forbidden entitlements must still be absent
    for banned in ("com.apple.private.cs.debugger", "dynamic-codesigning", "com.apple.private.skip-library-validation"):
        assert banned not in ent

    hdr = _read(SRC / "ObjCTry.h")
    impl = _read(SRC / "ObjCTry.m")
    for sym in (
        "AIWAcquireNativeBackgroundAssertion",
        "AIWReleaseNativeBackgroundAssertion",
        "AIWNativeBackgroundAssertionValid",
        "AIWSetNativeAssertionInvalidationHandler",
        "AIWTouchFileMtime",
    ):
        assert sym in hdr and sym in impl, sym
    assert "BKSProcessAssertion" in impl and "RBSAssertion" in impl
    assert "(1u << 0) | (1u << 2)" in impl  # PreventSuspend | AllowIdleSleep (no PreventThrottleDownCPU)
    assert "utimes(" in impl


def test_keepalive_prefers_native_zero_audio_and_60s_wav_fallback():
    ui = _read(SRC / "UIControl.swift")
    ka = ui[ui.index("final class KeepAlive"):]
    assert "AIWAcquireNativeBackgroundAssertion" in ka
    assert "AIWReleaseNativeBackgroundAssertion" in ka
    assert "AIWNativeBackgroundAssertionValid" in ka
    assert "AIWTouchFileMtime(Self.watchHbPath)" in ka
    assert "var running: Bool { nativeAssertionActive || player?.isPlaying == true || inCall }" in ka
    assert "var active: Bool { player != nil || suspendedByExternal }" in ka
    assert "if self.nativeAssertionActive && self.player == nil" in ka
    assert "rate * 60" in ka and "cachedSilentWav" in ka
    assert "now - lastHbAt >= 55" in ka
    assert 'stamp.write(toFile: Self.watchHbPath, atomically: true' not in ka

    au = _read(SRC / "AutoUnlock.swift")
    assert "KeepAlive.shared.modeSummary" in au


def test_location_fallback_and_watchdog_power_fixes():
    fb = _read(SRC / "KeepAliveFallback.swift")
    assert "m.distanceFilter = 1000" in fb
    assert "kCLDistanceFilterNone" not in fb
    assert "Timer(timeInterval: 20, repeats: true)" in fb
    assert "w.tolerance = 5" in fb

    helper = _read(IOS / "Helper/aiwhelper.m")
    assert "sleep(30);" in helper
    assert "if (age >= 180)" in helper
    assert "sleep(5);" not in helper


def test_aligned_background_websocket_heartbeats():
    api = _read(SRC / "API.swift")
    assert "func setBackground(_ bg: Bool)" in api
    assert "let interval: TimeInterval = self.inBackground ? 55 : 25" in api
    assert "t.tolerance = self.inBackground ? 12 : 5" in api
    assert 'self.send(["type": "ping"])' not in api

    db = _read(SRC / "DeviceBridge.swift")
    assert "let wanted: TimeInterval = self.inBackground ? 55 : 25" in db
    assert "t.tolerance = self.inBackground ? 12 : 5" in db
    assert "let staleAfter = max(60, pingInterval * 2.5)" in db
    assert 'send(["type": "ping"])' not in db

    app = _read(SRC / "AiwApp.swift")
    assert "hub.setBackground(false)" in app and "hub.setBackground(true)" in app


def test_call_recorder_relaxes_when_idle():
    cr = _read(SRC / "CallRecorder.swift")
    assert "static let idleScanEvery: Double = 900" in cr
    assert "static let watchdogEvery: Double = 1800" in cr
    assert "private func retuneTimer(hasPending: Bool)" in cr
    assert "retuneTimer(hasPending: pending > 0 || kept > 0)" in cr


def test_background_ui_timers_and_standalone_webview_paused():
    mate = _read(SRC / "MateView.swift")
    assert "let act = phase == .active && !still && animate" in mate
    assert "aiwMate.active(\\(act))" in mate

    home = _read(SRC / "HomeV2.swift")
    assert "Timer.publish(every: 4.5" not in home
    assert '.task(id: "\\(phase == .active)-\\(typing)-\\(m.greet.count > 1)")' in home

    desk = _read(SRC / "DesktopView.swift")
    assert "Timer.publish(every: 1.5" not in desk
    assert '.task(id: "\\(open)-\\(phase == .active)-\\(taking)")' in desk
    assert "Hub.shared.setBackground(true)" in desk
