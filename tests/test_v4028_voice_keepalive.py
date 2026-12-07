"""v4.0.28 语音控制切 App 不再中断 + 保活/语音唤醒不再和微信语音/视频通话抢麦克风.

Root causes in 4.0.27: (1) the idle wake recorder (.playAndRecord + .mixWithOthers) gets no interruption when a WeChat
call starts, the silence-hint notification only reaches foreground apps, and the 10 s watchdog only restarted a stopped
engine, it never stopped a running one - so Aiw kept the microphone in the background; (2) one interruption .began
latched ExternalAudioGuard forever (cleared only by .ended) and isOtherAudioPlaying counted as an "external call", so a
球球 call whose user switched to an app playing video/music/voice was stopped, deactivated and never restarted, iOS
suspended the silent app and the call dropped.

The decisions now live in VoiceAudioPolicy.swift (pure, Foundation only). These tests check (a) a Python mirror of the
policy against the scenarios that matter and (b) that the Swift source states the same rules and wires them in: a 1 s
poll in ExternalAudioGuard, mic-taken detection in VoiceWake, recover-not-die in CallEngine, a no-mic silent loop."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "apps/ios/Sources"


def _read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def _code(src: str) -> str:
    """The source without comments."""
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    return "\n".join(re.sub(r"(^|\s)//.*$", "", ln) for ln in src.splitlines())


def _func(src: str, head: str, end: str = "\n    }\n") -> str:
    body = src[src.index(head):]
    return body[:body.index(end)]


POLICY = _read("VoiceAudioPolicy.swift")
POLICY_CODE = _code(POLICY)
GUARD = _read("KeepAliveFallback.swift")
WAKE = _read("VoiceWake.swift")
CALL = _read("CallView.swift")
UIC = _read("UIControl.swift")


def _const(name: str) -> float:
    m = re.search(rf"static let {name}: TimeInterval = ([0-9.]+)", POLICY)
    assert m, name
    return float(m.group(1))


VOIP = set(re.findall(r'"([a-zA-Z0-9.]+)",\s*//', POLICY[POLICY.index("voipBundles"):POLICY.index("static func isVoipApp")]))


# ------------------------------------------------------------------------------------------------ Python mirror
@dataclass
class S:
    systemCall: bool = False
    silenceHint: bool = False
    otherAudioPlaying: bool = False
    interruptedAt: Optional[float] = None
    voipAppFront: bool = False
    foreground: bool = False
    now: float = 1000.0


def interruption_live(s):
    return s.interruptedAt is not None and s.now - s.interruptedAt < _const("interruptLatchMax")


def latch_expired(s):
    if s.interruptedAt is None:
        return True
    age = s.now - s.interruptedAt
    if age >= _const("interruptLatchMax"):
        return True
    return age >= _const("interruptLatchMin") and not (s.systemCall or s.silenceHint or s.otherAudioPlaying or s.voipAppFront)


def external_call_likely(s):
    return s.systemCall or interruption_live(s) or (s.voipAppFront and (s.silenceHint or s.otherAudioPlaying))


def idle_mic_must_yield(s):
    if external_call_likely(s) or s.silenceHint or s.voipAppFront:
        return True
    return (not s.foreground) and s.otherAudioPlaying


def silent_loop_must_yield(s):
    return external_call_likely(s) or s.silenceHint


def may_resume(clear_since, now, settle, cooldown_until=0.0):
    return clear_since is not None and now - clear_since >= settle and now >= cooldown_until


def next_clear_since(prev, blocked, now):
    return None if blocked else (prev if prev is not None else now)


def mic_looks_taken(running, since_tap, zero_run):
    return running and (since_tap >= 2.0 or zero_run >= 1.5)


def wake_backoff(strikes):
    if strikes <= 0:
        return 0.0
    return min(_const("wakeBackoffMax"), _const("wakeBackoffBase") * 2 ** (min(strikes, 10) - 1))


def call_on_began(s, was_suspended):
    if was_suspended:
        return "stale"
    if s.systemCall or s.voipAppFront:
        return "yieldExternal"
    return "recover"


def call_yield_holds(s):
    return s.systemCall or s.silenceHint or s.otherAudioPlaying


def call_may_restart(s, yielded):
    if s.systemCall:
        return False
    return not (yielded and call_yield_holds(s))


def call_retry_delay(attempt):
    return 0.5 if attempt <= 0 else min(_const("callRetryMax"), 0.5 * 2 ** min(attempt, 10))


# ------------------------------------------------------------------------------------------------ scenarios
def test_wechat_call_in_background_releases_idle_mic_without_any_notification():
    bg = S(foreground=False)
    # WeChat VoIP (no CallKit in China): only the polled properties / the front app say so
    assert idle_mic_must_yield(replace(bg, otherAudioPlaying=True))
    assert idle_mic_must_yield(replace(bg, silenceHint=True))
    assert idle_mic_must_yield(replace(bg, voipAppFront=True))           # 微信在前台（按住说话 / 接听界面）
    assert idle_mic_must_yield(replace(bg, systemCall=True))
    assert idle_mic_must_yield(replace(bg, interruptedAt=bg.now - 5))
    assert not idle_mic_must_yield(bg)                                     # quiet phone: wake may listen
    assert not idle_mic_must_yield(S(foreground=True, otherAudioPlaying=True))   # Aiw in front, a song mixes


def test_interruption_latch_no_longer_permanent():
    s = S(interruptedAt=1000.0, now=1005.0)
    assert interruption_live(s) and not latch_expired(s)
    assert latch_expired(replace(s, now=1000.0 + _const("interruptLatchMin")))            # .ended never came, all quiet
    assert not latch_expired(replace(s, now=1030.0, otherAudioPlaying=True))              # call audio still there
    assert latch_expired(replace(s, now=1000.0 + _const("interruptLatchMax"), otherAudioPlaying=True))
    assert not interruption_live(replace(s, now=1000.0 + _const("interruptLatchMax")))


def test_silent_loop_only_yields_for_calls_or_exclusive_audio():
    bg = S()
    assert not silent_loop_must_yield(bg)
    assert not silent_loop_must_yield(replace(bg, otherAudioPlaying=True))   # mixable silence coexists with music/video
    assert not silent_loop_must_yield(replace(bg, voipAppFront=True))        # WeChat open, no call: no mic used anyway
    assert silent_loop_must_yield(replace(bg, voipAppFront=True, otherAudioPlaying=True))
    assert silent_loop_must_yield(replace(bg, systemCall=True))
    assert silent_loop_must_yield(replace(bg, silenceHint=True))


def test_resume_needs_settle_and_cooldown():
    cs = None
    for t, blocked in [(0, True), (1, False), (2, False), (3, True), (4, False)]:
        cs = next_clear_since(cs, blocked, t)
    assert cs == 4
    settle = _const("wakeSettle")
    assert not may_resume(cs, 4 + settle - 0.1, settle)
    assert may_resume(cs, 4 + settle, settle)
    assert not may_resume(cs, 4 + settle, settle, cooldown_until=100)
    assert not may_resume(None, 1e9, settle)


def test_mic_taken_detection_and_backoff():
    assert mic_looks_taken(True, 2.0, 0) and mic_looks_taken(True, 0.1, 1.5)
    assert not mic_looks_taken(True, 0.5, 0.4) and not mic_looks_taken(False, 99, 99)
    assert [wake_backoff(n) for n in range(0, 7)] == [0, 30, 60, 120, 240, 300, 300]


def test_voice_control_call_survives_app_switch_and_other_audio():
    bg = S()
    # switching to Safari / a video app / music / Siri: recover, never yield, never latch
    for sig in (bg, replace(bg, otherAudioPlaying=True), replace(bg, silenceHint=True)):
        assert call_on_began(sig, False) == "recover"
        assert call_may_restart(sig, yielded=False)
    assert call_on_began(bg, True) == "stale"
    # a real call: yield; WeChat call = WeChat in front took the audio
    assert call_on_began(replace(bg, systemCall=True), False) == "yieldExternal"
    assert call_on_began(replace(bg, voipAppFront=True), False) == "yieldExternal"
    # yielded: stays down while the call's audio is there, comes back (by poll) once it is gone
    assert not call_may_restart(replace(bg, otherAudioPlaying=True), yielded=True)
    assert call_may_restart(bg, yielded=True)
    assert not call_may_restart(replace(bg, systemCall=True), yielded=False)
    assert [call_retry_delay(n) for n in range(0, 6)] == [0.5, 1, 2, 4, 8, 8]


def test_wechat_bundle_and_call_apps_listed():
    for b in ("com.tencent.xin", "com.tencent.mqq", "com.tencent.meeting", "com.apple.mobilephone", "com.apple.facetime"):
        assert b in VOIP, b
    assert "com.hackjown.aiworkstation" not in VOIP


# ------------------------------------------------------------------------------------------------ Swift source = the mirror
def test_policy_is_pure_and_states_the_same_rules():
    assert "import AVFoundation" not in POLICY and "import UIKit" not in POLICY and "import Foundation" in POLICY
    c = POLICY_CODE
    f = _func(c, "static func idleMicMustYield")
    assert "externalCallLikely(s) || s.silenceHint || s.voipAppFront" in f and "!s.foreground && s.otherAudioPlaying" in f
    f = _func(c, "static func externalCallLikely")
    assert "s.systemCall || interruptionLive(s)" in f and "s.voipAppFront && (s.silenceHint || s.otherAudioPlaying)" in f
    assert "externalCallLikely(s) || s.silenceHint" in _func(c, "static func silentLoopMustYield")
    f = _func(c, "static func callOnInterruptionBegan")
    assert f.index("wasSuspended") < f.index("s.systemCall") < f.index("s.voipAppFront") < f.index("return .recover")
    assert "otherAudioPlaying" not in f and "silenceHint" not in f            # 4.0.27's isOtherAudioPlaying mistake
    assert "s.systemCall || s.silenceHint || s.otherAudioPlaying" in _func(c, "static func callYieldHolds")
    f = _func(c, "static func callMayRestart")
    assert "if s.systemCall { return false }" in f and "if yielded && callYieldHolds(s) { return false }" in f
    assert "sinceLastTap >= 2.0 || zeroRun >= 1.5" in _func(c, "static func micLooksTaken")
    assert "now - c >= settle && now >= cooldownUntil" in _func(c, "static func mayResume")
    f = _func(c, "static func interruptionLatchExpired")
    assert "age >= interruptLatchMax" in f and "age >= interruptLatchMin" in f
    assert _const("wakeSettle") >= 3 and _const("callSettle") <= 2 and _const("interruptLatchMax") <= 180


def test_guard_polls_every_second_and_latch_is_timed():
    code = _code(GUARD)
    assert "private(set) var externalInterrupted = false" not in code
    assert "private(set) var interruptedAt: TimeInterval?" in code
    assert "Timer(timeInterval: 1.0, repeats: true)" in code and "RunLoop.main.add(t, forMode: .common)" in code
    tick = _func(code, "private func tick()")
    assert "VoiceAudioPolicy.interruptionLatchExpired(s)" in tick and "noteInterruptionEnded()" in tick
    assert "wake.arbiterTick(s, mustYield: micBlocked" in tick and "ka.arbiterTick(s, mustYield: loopBlocked" in tick
    samp = _func(code, "func sample()")
    for k in ("hasActiveSystemCall", "secondaryAudioShouldBeSilencedHint", "isOtherAudioPlaying", "VoiceAudioPolicy.isVoipApp"):
        assert k in samp, k
    sy = _func(code, "func shouldYield(forMic: Bool)")
    assert "VoiceAudioPolicy.idleMicMustYield(s)" in sy and "VoiceAudioPolicy.silentLoopMustYield(s)" in sy
    assert "SBSCopyFrontmostApplicationDisplayIdentifier" in _func(code, "private func frontBundle()")
    assert "noteInterruptionBegan" in code and "callObserver.setDelegate(self, queue: .main)" in code


def test_wake_releases_mic_on_poll_and_on_taken_mic():
    code = _code(WAKE)
    tick = _func(code, "func arbiterTick(_ s: AudioSignals")
    assert tick.index("if mustYield") < tick.index("VoiceAudioPolicy.micLooksTaken")
    assert "yieldMic(reason:" in tick and "VoiceAudioPolicy.wakeBackoff(strikes: micStrikes)" in tick
    assert "micCooldownUntil = s.now + wait" in tick
    assert "VoiceAudioPolicy.mayResume(clearSince: clearSince, now: s.now, settle: VoiceAudioPolicy.wakeSettle" in tick
    assert "guard interrupted else" in tick
    y = _func(code, "private func yieldMic(reason: String)")
    assert 'stopEngine(reason: "让出麦克风：' in y and "deactivate: true" in y and "KeepAlive.shared.start()" in y
    own = _func(code, "var shouldOwnAudio: Bool")
    assert "ProcessInfo.processInfo.systemUptime >= micCooldownUntil" in own
    tap = _func(code, "private func handleAudioBuffer(")
    assert "Self.isPureZero(copy)" in tap and "self.lastTapUptime = up" in tap and "self.zeroSince = nil" in tap
    assert "vDSP_maxmgv" in _func(code, "private static func isPureZero")
    stop = _func(code, "private func stopEngine(")
    assert "eng.inputNode.removeTap(onBus: 0)" in stop and "ExternalAudioGuard.shared.deactivateSession()" in stop


def test_keepalive_loop_never_records_and_comes_back_by_poll():
    ka = _code(UIC[UIC.index("final class KeepAlive"):])
    assert ".playAndRecord" not in ka and "category(.record" not in ka and "installTap" not in ka
    assert ka.count("setCategory(.playback, options: [.mixWithOthers])") >= 2
    t = _func(ka, "func arbiterTick(_ s: AudioSignals")
    assert "yieldForExternalCall()" in t and "resumeAfterExternalAudio(" in t
    assert "VoiceAudioPolicy.keepAliveSettle" in t and "guard !inCall" in t


def test_call_recovers_instead_of_dying_and_yields_only_to_real_calls():
    code = _code(CALL)
    obs = _func(code, "private func observeAudio()")
    began = obs[obs.index("if type == .began"):obs.index("} else {", obs.index("if type == .began"))]
    assert "VoiceAudioPolicy.callOnInterruptionBegan(ExternalAudioGuard.shared.sample(), wasSuspended: suspended)" in began
    assert "AVAudioSessionInterruptionReasonKey] as? UInt) == 1" in began
    assert "session.isOtherAudioPlaying" not in began and "isRealExternalCall" not in code
    rec = began[began.index("case .recover:"):]
    assert "deactivateSession" not in rec and "noteInterruptionBegan" not in rec and 'scheduleRestart("interruption (recover)")' in rec
    yld = began[began.index("case .yieldExternal:"):began.index("case .recover:")]
    assert "ExternalAudioGuard.shared.deactivateSession()" in yld and "self.engine.stop()" in yld
    # silence hint alone (a video / music) no longer drops the mixable call
    hint = obs[obs.index("silenceSecondaryAudioHintNotification"):obs.index("routeChangeNotification")]
    assert "guard sig.systemCall || sig.voipAppFront else" in hint
    sr = _func(code, "private func scheduleRestart(")
    assert "VoiceAudioPolicy.callMayRestart(ExternalAudioGuard.shared.sample(), yielded: self.interruptedByExternal)" in sr
    assert "shouldYield(forMic: true)" not in sr
    chk = _func(code, "private func checkMic()")
    stopped = chk[:chk.index("micLock.lock()")]
    assert "shouldYield(forMic: true)" not in stopped
    assert "KeepAlive.shared.holdBackground(25)" in stopped and "LocationKeepAlive.shared.begin(" in stopped
    assert "VoiceAudioPolicy.callYieldHolds(sig)" in stopped and "VoiceAudioPolicy.callSettle" in stopped
    assert "VoiceAudioPolicy.callRetryDelay(attempt: recoverAttempts)" in stopped
    assert "notifyRecovering()" in stopped
    # 提示 without a text note on the call screen (v3.9.38): the 球球 shows 接通中, a haptic when it is back
    assert "c.reconnecting || c.audioRecovering" in code and "@Published var audioRecovering" in code
    assert "UIImpactFeedbackGenerator(style: .light)" in _func(code, "private func startAudio(")
    # background never stops the call's engine
    bg = _func(code, "func setBackgrounded(_ bg: Bool)")
    assert "engine.stop" not in bg and "setActive(false" not in bg
    fg = obs[obs.index("didBecomeActiveNotification"):obs.index("mediaServicesWereResetNotification")]
    assert "VoiceAudioPolicy.callYieldHolds(sig)" in fg


def test_no_private_audio_grab_and_sources_balanced():
    for name, src in (("VoiceAudioPolicy.swift", POLICY), ("KeepAliveFallback.swift", GUARD), ("VoiceWake.swift", WAKE),
                      ("CallView.swift", CALL)):
        c = _code(src)
        for bad in ("AudioSessionSetProperty", "kill(", "mediaserverd", "setPrefersNoInterruptionsFromSystemAlerts"):
            assert bad not in c, (name, bad)
        assert c.count("{") == c.count("}") and c.count("(") == c.count(")"), name

