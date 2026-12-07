"""v4.0.28 语音控制切 App 不再中断 + 保活不再和微信语音/视频通话抢音频；离线语音唤醒整体删除，只保留 Siri 唤醒球球.

Root causes in 4.0.27: (1) the idle offline wake recorder (.playAndRecord + .mixWithOthers) kept the microphone in the
background while WeChat calls started - that whole engine is gone now (only 「嘿 Siri，叫球球」 + 自动解锁 remain);
(2) one interruption .began latched ExternalAudioGuard forever (cleared only by .ended) and isOtherAudioPlaying counted
as an "external call", so a 球球 call whose user switched to an app playing video/music/voice was stopped, deactivated
and never restarted, iOS suspended the silent app and the call dropped.

The decisions live in VoiceAudioPolicy.swift (pure, Foundation only). These tests check (a) a Python mirror of the
policy against the scenarios that matter and (b) that the Swift source states the same rules and wires them in: a poll
in ExternalAudioGuard that runs only while the silent keep-alive or a 球球 call is running (3 s while locked),
recover-not-die in CallEngine, a no-mic silent loop, and Siri wake + auto-unlock still in place."""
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
SIRI = _read("SiriWake.swift")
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


def silent_loop_must_yield(s):
    return external_call_likely(s) or s.silenceHint


def may_resume(clear_since, now, settle, cooldown_until=0.0):
    return clear_since is not None and now - clear_since >= settle and now >= cooldown_until


def next_clear_since(prev, blocked, now):
    return None if blocked else (prev if prev is not None else now)


def guard_poll_interval(keepalive_active, call_live, locked):
    if not (keepalive_active or call_live):
        return None
    return _const("lockedPollInterval") if locked else _const("pollInterval")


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
    settle = _const("keepAliveSettle")
    assert not may_resume(cs, 4 + settle - 0.1, settle)
    assert may_resume(cs, 4 + settle, settle)
    assert not may_resume(cs, 4 + settle, settle, cooldown_until=100)
    assert not may_resume(None, 1e9, settle)


def test_poll_runs_only_for_keepalive_or_call_and_slows_when_locked():
    assert guard_poll_interval(False, False, False) is None                # idle: timer fully stopped
    assert guard_poll_interval(False, False, True) is None
    assert guard_poll_interval(True, False, False) == 1.0                   # silent keep-alive running / yielded
    assert guard_poll_interval(False, True, False) == 1.0                   # 球球 voice call live
    assert guard_poll_interval(True, False, True) == 3.0                    # locked: every 3 s
    assert guard_poll_interval(False, True, True) == 3.0
    assert guard_poll_interval(True, True, True) == 3.0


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
    f = _func(c, "static func externalCallLikely")
    assert "s.systemCall || interruptionLive(s)" in f and "s.voipAppFront && (s.silenceHint || s.otherAudioPlaying)" in f
    assert "externalCallLikely(s) || s.silenceHint" in _func(c, "static func silentLoopMustYield")
    f = _func(c, "static func callOnInterruptionBegan")
    assert f.index("wasSuspended") < f.index("s.systemCall") < f.index("s.voipAppFront") < f.index("return .recover")
    assert "otherAudioPlaying" not in f and "silenceHint" not in f            # 4.0.27's isOtherAudioPlaying mistake
    assert "s.systemCall || s.silenceHint || s.otherAudioPlaying" in _func(c, "static func callYieldHolds")
    f = _func(c, "static func callMayRestart")
    assert "if s.systemCall { return false }" in f and "if yielded && callYieldHolds(s) { return false }" in f
    assert "now - c >= settle && now >= cooldownUntil" in _func(c, "static func mayResume")
    f = _func(c, "static func interruptionLatchExpired")
    assert "age >= interruptLatchMax" in f and "age >= interruptLatchMin" in f
    assert _const("keepAliveSettle") >= 2 and _const("callSettle") <= 2 and _const("interruptLatchMax") <= 180


def test_guard_polls_only_while_keepalive_or_call_and_latch_is_timed():
    code = _code(GUARD)
    assert "private(set) var externalInterrupted = false" not in code
    assert "private(set) var interruptedAt: TimeInterval?" in code
    # policy: nil (= stop) unless keep-alive / call; 3 s while locked
    f = _func(POLICY_CODE, "static func guardPollInterval(")
    assert "guard keepAliveActive || callLive else { return nil }" in f
    assert "return locked ? lockedPollInterval : pollInterval" in f
    assert _const("pollInterval") == 1 and _const("lockedPollInterval") == 3
    # the guard never starts an unconditional 1 s timer any more
    assert "Timer(timeInterval: 1.0" not in code and "func startTicker" not in code and "startTicker()" not in code
    want = _func(code, "private var wantedPollInterval: TimeInterval?")
    assert "KeepAlive.shared.active" in want and "CallEngine.current" in want and "PhoneLock.locked" in want
    assert "VoiceAudioPolicy.guardPollInterval(" in want
    up = _func(code, "func updatePolling()")
    assert "guard let iv = self.wantedPollInterval else { self.stopTicker(); return }" in up
    assert "Timer(timeInterval: iv, repeats: true)" in up and "RunLoop.main.add(t, forMode: .common)" in up
    assert "ticker?.invalidate()" in _func(code, "private func stopTicker()")
    tick = _func(code, "private func tick()")
    assert tick.index("guard let iv = wantedPollInterval else { stopTicker(); return }") < tick.index("sample()")
    assert "if iv != tickerInterval { updatePolling() }" in tick
    assert "VoiceAudioPolicy.interruptionLatchExpired(s)" in tick and "noteInterruptionEnded()" in tick
    assert "ka.arbiterTick(s, mustYield: loopBlocked" in tick and "wake" not in tick.lower()
    assert "updatePolling()" in _func(code, "func noteInterruptionBegan(")
    samp = _func(code, "func sample()")
    for k in ("hasActiveSystemCall", "secondaryAudioShouldBeSilencedHint", "isOtherAudioPlaying", "VoiceAudioPolicy.isVoipApp"):
        assert k in samp, k
    sy = _func(code, "func shouldYield() -> Bool")
    assert "VoiceAudioPolicy.silentLoopMustYield(s)" in sy and "forMic" not in code
    assert "SBSCopyFrontmostApplicationDisplayIdentifier" in _func(code, "private func frontBundle()")
    assert "noteInterruptionBegan" in code and "callObserver.setDelegate(self, queue: .main)" in code
    # keep-alive and call state changes re-evaluate the poll
    ka = _code(UIC[UIC.index("final class KeepAlive"):])
    assert "var active: Bool { player != nil || suspendedByExternal }" in ka
    for fn in ("func enterCall()", "func leaveCall()", "func stop()", "func yieldForExternalCall()", "func resumeAfterExternalAudio("):
        assert "ExternalAudioGuard.shared.updatePolling()" in _func(ka, fn), fn
    assert "ExternalAudioGuard.shared.updatePolling()" in ka[ka.index("    func start()"):ka.index("    func stop()")]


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
    for name, src in (("VoiceAudioPolicy.swift", POLICY), ("KeepAliveFallback.swift", GUARD), ("SiriWake.swift", SIRI),
                      ("CallView.swift", CALL)):
        c = _code(src)
        for bad in ("AudioSessionSetProperty", "kill(", "mediaserverd", "setPrefersNoInterruptionsFromSystemAlerts"):
            assert bad not in c, (name, bad)
        assert c.count("{") == c.count("}") and c.count("(") == c.count(")"), name



# ------------------------------------------------------------------------------------------------ voice wake removed, Siri kept
WAKE_SYMBOLS = ("VoiceWake", "WakeMatcher", "VoiceprintDSP", "VoiceprintProfile", "VoiceWakeSettingsView",
                "pauseForSpeechInput", "resumeAfterSpeechInput", "idleMicMustYield", "micLooksTaken", "wakeBackoff",
                "wakeSettle", "yieldToWake", "shouldOwnAudio", "ensureListening")


def _all_sources():
    for d in (ROOT / "apps/ios", ROOT / "apps/web", ROOT / "services"):
        for p in d.rglob("*"):
            if p.suffix in (".swift", ".plist", ".js", ".html", ".py", ".sh", ".m", ".h") and "vendor" not in p.parts:
                yield p


def test_offline_voice_wake_is_gone_and_unreferenced():
    assert not (SRC / "VoiceWake.swift").exists()
    for p in _all_sources():
        t = p.read_text(encoding="utf-8", errors="ignore")
        for sym in WAKE_SYMBOLS:
            assert sym not in t, (str(p.relative_to(ROOT)), sym)
    # no engine left anywhere: no wake recorder, no speech-recognizer wake loop, no MFCC
    for p in SRC.glob("*.swift"):
        c = _code(p.read_text(encoding="utf-8"))
        assert "contextualStrings" not in c and "MFCC" not in c, p.name
    # settings: Siri wake moved into 设备能力 (DeviceCapsView in DeviceBridge.swift), no offline wake / voiceprint UI
    st = _read("SettingsView.swift")
    db = _read("DeviceBridge.swift")
    assert "SiriWakeSettingsView()" in db and "SiriWakeSettingsView()" not in st
    assert "离线直接喊" not in st and "声纹" not in st and "离线直接喊" not in db and "声纹" not in db
    assert "声纹录制" not in SIRI and "Toggle(\"仅本人声纹唤醒\"" not in SIRI
    # old UserDefaults keys are purged at launch, Siri settings migrated first
    purge = _func(_code(SIRI), "static func purgeLegacyWakeSettings()")
    assert "for k in legacyWakeKeys { d.removeObject(forKey: k) }" in purge and 'AiwDiag.removeArea("唤醒")' in purge
    assert purge.index('"aiw.wake.siri_auto_unlock"') < purge.index("removeObject")
    for k in ("aiw.wake.enabled", "aiw.wake.phrases", "aiw.wake.voiceprint_v1", "aiw.wake.voiceprint_only",
              "aiw.wake.only_charging", "aiw.wake.siri_auto_unlock", "aiw.wake.auto_unlock"):
        assert f'"{k}"' in SIRI[SIRI.index("legacyWakeKeys"):SIRI.index("@Published var autoUnlock")], k
    assert "Self.purgeLegacyWakeSettings()" in _func(SIRI, "private init()")
    assert "_ = SiriWake.shared" in _read("AiwApp.swift")
    assert "func removeArea(_ area: String)" in GUARD
    # keep-alive only for 控制 iPhone 界面 / 全面控制电话 now
    assert "var wanted: Bool { DeviceBridge.shared.uiControlOn || DeviceBridge.shared.phoneControlOn }" in UIC
    assert "let keep = uiControlOn || phoneControlOn\n" in _read("DeviceBridge.swift")
    # microphone permission stays for voice calls / voice input
    plist = (ROOT / "apps/ios/Info.plist").read_text(encoding="utf-8")
    assert "NSMicrophoneUsageDescription" in plist and "唤醒" not in plist


def test_siri_wake_and_auto_unlock_kept():
    db = _read("DeviceBridge.swift")
    assert 'case "ui_wake_call":' in db and "return await SiriWake.shared.handleRemoteWakeCall(a)" in db
    h = _func(SIRI, "func handleRemoteWakeCall(")
    assert "AutoUnlock.shared.attempt()" in h and "UIControl.shared.wakeKey()" in h and '"ui_open_app"' in h
    assert "DeepLinks.shared.pending = .call(video: wantVideo)" in h and "aiwOpenCall" in h
    assert "/api/devices/wake_call" in _func(SIRI, "func shortcutURL(")
    assert (SRC / "AutoUnlock.swift").exists() and "func attempt()" in _read("AutoUnlock.swift")
    intents = _read("AppIntents.swift")
    assert "struct StartVoiceCallIntent: AppIntent" in intents and "AppShortcut(intent: StartVoiceCallIntent()" in intents
    server = (ROOT / "services/api/aiw_api/device_bridge.py").read_text(encoding="utf-8")
    assert '"/api/devices/wake_call"' in server and '"ui_wake_call"' in server
    # 6257760: device-bridge heartbeat / reconnect after Siri interrupts the keep-alive
    assert "func pingOrReconnect()" in db and "DeviceBridge.shared.pingOrReconnect()" in UIC
