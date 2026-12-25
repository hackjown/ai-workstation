import SwiftUI
import AVFoundation
import UIKit
import UserNotifications
import CoreImage

// v3.9.31 视频通话 (omni realtime voice + video call, like 豆包) over /ws/omni-call (services/api/aiw_api/omni_call.py).
// AVAudioSession .playAndRecord + .voiceChat and voice processing on the AVAudioEngine input (the system's echo
// cancellation, so the model does not hear itself); the input tap is converted to 16 kHz mono pcm16 and sent in 40 ms
// chunks; the model's 24 kHz pcm16 plays through an AVAudioPlayerNode, cut at once on speech_started (barge-in) or a
// tap on the captions (打断). The camera (front/back, can be turned off) gives a JPEG (≤720 px long edge, quality 0.6)
// at most once a second. A transcript with speak=true (a text-only model and no 朗读模型 on the server) is read out
// with AVSpeechSynthesizer. The server saves the call's transcript to the 小秘 chat at hang-up.
// v3.9.36 (a call where the server got camera frames but no microphone audio): the mic tap no longer goes through an
// AVAudioConverter that silently failed / gave 0 frames - each buffer is taken in whatever format it comes (Float32,
// Int16 or Int32, interleaved or not, 1 or more channels: the first channel that has signal is used, like
// channelMap [0]) and resampled to 16 kHz by hand with a fractional position kept across buffers. If no mic buffer
// (or only digital silence) arrives for 3 s a note said so (removed in v3.9.38) and the engine is
// restarted once without voice processing; the server's no_mic error does the same. AVAudioSession interruptions,
// route changes and AVAudioEngine configuration changes restart the engine. start says client "ios"; mute is told to
// the server so a muted mic is not reported as broken.
// v3.9.37 (every answer cut off mid-sentence on speaker: the model's own playback came back through the mic, Gemini's
// VAD took it for the user and interrupted): (1) the no-voice-processing fallback - which turns the system echo
// cancellation off - now only happens when the mic tap delivers NO callbacks at all for 3 s (or the server says no_mic
// and we really got no callbacks), never because the voice-processed signal is quiet (it is near-silent whenever
// nobody talks); which mode is active (vp on/off, why, any setVoiceProcessingEnabled error, input rate/channels,
// route) goes to the server as {"type":"client_audio"} so it shows in 通话诊断 (v3.9.37 also said it on screen).
// Playback stays on the same engine (player -> mainMixerNode of the voice-processing engine, session .voiceChat), so
// the AEC has its reference. (2) An echo gate (EchoGate, same rule as call.js callEchoGate): while the answer plays
// and 300 ms after it drains, mic chunks go out as zeros unless the mic is clearly louder than the echo (RMS >
// max(0.06, 3 x the echo level during playback) for >= 200 ms = a real barge-in). The server's ready.echo_gate
// (setting 防回声) or UserDefaults aiw.call.echoGate = "off" turns it off. (3) Playback: buffers complete on
// .dataPlayedBack; an engine restart (route / config change) re-schedules the buffers not yet played instead of
// dropping the tail of the answer; a stop by 打断 / interrupted bumps a generation so late completions are ignored.
// v3.9.38 (field log: AEC on at start, then 2.5 s later "restart without voice processing, why=no mic callbacks", and the
// whole call ran with AEC off although the mic then delivered a chunk every 40 ms): root cause - turning voice
// processing on and routing to the speaker make iOS reconfigure the audio unit a moment after our engine.start(); that
// posts AVAudioEngineConfigurationChange (and a route change), and AVAudioEngine STOPS itself on a configuration change.
// scheduleRestart() threw away every notification that came within 1 s of our own start ("no restart loop"), so the
// engine stayed stopped, the tap got nothing, and the 3 s check blamed voice processing. Now: a notification is decided
// when the debounced restart runs - skipped only while the engine is still running (it was our own start's echo),
// otherwise the engine is restarted with the SAME voice-processing mode (at most 4 such restarts in 10 s). Tap callbacks
// are counted per engine start (a generation captured by the tap closure, counted first thing in the callback, before
// the frames / mute / echo gate), measured from the moment engine.start() returned. The fallback is much more patient:
// 6 s with no tap callback -> restart WITH voice processing; only if that start also gives none for 6 s is voice
// processing dropped, and its reason is kept in its own field (vp_off_reason); each client_audio report carries its own
// why (start / the restart's reason / turn). Engine notifications go to the server too (event "engine"), so the 通话诊断
// timeline shows them. Nothing about the mic or the echo canceller is written on the call screen any more (the user
// asked for no reminder texts): only an error that ends the call is shown; the rest is in 通话诊断.

// v4.0.17 (field report: the call's voice dropped once aiw switched to another app for an iPhone task, the task went on):
// the call could only die on its first hiccup - (1) the session was not mixable, so the app aiw opened (video, music,
// WeChat voice) interrupted it; the engine stopped, and when no interruption-ended came the engine was never restarted,
// iOS then suspended the silent background app and the socket dropped; (2) any socket failure ran finish() at once and
// the server ended the call on the disconnect. Now: .mixWithOthers on the .playAndRecord/.voiceChat session; an engine
// watchdog (every second: a stopped engine is re-activated and restarted, also on interruption-ended and on coming back
// to the foreground); a socket that fails or stops answering pings reconnects with backoff and sends
// {"type":"resume","token"} so the server re-attaches the SAME call (omni_call.py keeps a dropped call parked for
// AIW_OMNI_RESUME_S, default 60 s); only 挂断 / a spoken goodbye / the server's "ended" ends it. The engine lives in
// CallEngine.current, so a CallView that SwiftUI tears down by accident does not hang up (HomeChat re-presents it).
// The middle of a voice call is the 球球 (MateView, mate.html) whose face follows the call: 接通中, 聆听, 听你说,
// 思考, 说话, 出错.

/// v3.9.37 echo gate on 40 ms chunks of 16 kHz pcm16 (see call.js callEchoGate for the same rule).
struct EchoGate {
    var on = true
    var floor: Float = 0.06, factor: Float = 3, cap: Float = 0.5
    var sustainMs = 200, warmMs = 300, releaseMs = 600, chunkMs = 40
    private(set) var echo: Float = 0
    private(set) var thr: Float = 0.06
    private(set) var gatedMs = 0
    private(set) var barges = 0
    private var open = false, loudMs = 0, quietMs = 0, playMs = 0
    private var held: [[Int16]] = []

    static func rms(_ c: [Int16]) -> Float {
        guard !c.isEmpty else { return 0 }
        var sq: Float = 0
        for v in c { let f = Float(v) / 32768; sq += f * f }
        return (sq / Float(c.count)).squareRoot()
    }

    /// The chunks to send now ([] = hold this one for a moment).
    mutating func feed(_ chunk: [Int16], playing: Bool) -> [[Int16]] {
        let r = EchoGate.rms(chunk)
        if !on || !playing {   // the answer is over: everything goes through, a held start of speech included
            let out = held + [chunk]
            held = []; open = false; loudMs = 0; quietMs = 0; playMs = 0
            return out
        }
        playMs += chunkMs
        thr = min(cap, max(floor, factor * echo))
        if open {   // a barge-in in progress
            if r > thr * 0.5 { quietMs = 0 } else { quietMs += chunkMs }
            if quietMs < releaseMs { return [chunk] }
            open = false; loudMs = 0; quietMs = 0
        }
        let warm = playMs <= warmMs
        if !warm && r > thr {
            held.append(chunk); loudMs += chunkMs
            if loudMs >= sustainMs {
                open = true; barges += 1; quietMs = 0
                let out = held
                held = []; loudMs = 0
                return out
            }
            return []
        }
        echo += (r - echo) * (warm ? 0.3 : 0.1)
        let out = (held + [chunk]).map { [Int16](repeating: 0, count: $0.count) }
        gatedMs += chunkMs * out.count
        held = []; loudMs = 0
        return out
    }
}

final class CallEngine: NSObject, ObservableObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    @Published var mode = ""          // "realtime" | "turn" | "gemini" (v3.9.32) once the server is ready
    @Published var model = ""
    @Published var userText = ""
    @Published var botText = "正在接通…"
    @Published var muted = false
    @Published var cameraOn = true
    @Published var front = true
    @Published var talking = false
    @Published var ended = false
    @Published var error = ""
    @Published var seconds = 0
    @Published var screenState: JSON = [:]
    @Published var guideImage: UIImage?
    @Published var thinking = false   // v4.0.17: the user finished a sentence / a tool runs, no answer yet (球球 思考)
    @Published var hearing = false    // v4.0.17: the user is talking (a partial user transcript)
    @Published var reconnecting = false
    @Published var audioRecovering = false   // v4.0.28: the engine was stopped by an interruption and is being restarted (球球 shows 接通中)
    @Published var wechatChat = ""    // v4.0.19 微信陪聊模式: "陪聊中：张三" / "陪聊暂停：张三", "" when off

    /// v4.0.17: the call in progress (survives its CallView being torn down; cleared at finish)
    static var current: CallEngine?
    private(set) var started = false
    private var userHungUp = false
    private var resumeToken = ""
    private var reconnectTries = 0
    private var reconnectSince: Date?
    private let linkLock = NSLock()   // guards task + linkUp (audio thread sends, main reconnects)
    private var linkUp = false
    private var lastPong = Date()
    private var watchdogAt: TimeInterval = 0
    private var interruptedByExternal = false   // v4.0.25: yield audio to real external phone / WeChat VoIP calls
    private var interruptedAt: TimeInterval = 0
    private var yieldClearSince: TimeInterval?    // v4.0.28: since when the external call's audio is gone (poll, not .ended)
    private var recoverAttempts = 0               // v4.0.28: automatic restarts since the engine went down (backoff)
    private var nextRecoverAt: TimeInterval = 0
    private var downSince: TimeInterval = 0       // v4.0.28: when the engine went down (0 = running)
    private var downNotified = false
    private var locBeganAt: TimeInterval = -1000
    var isAudioRunning: Bool { engine.isRunning }

    let capture = AVCaptureSession()
    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    private let outFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24000, channels: 1, interleaved: false)!
    private var rsRate: Double = 0              // v3.9.36 resampler state (audio thread only)
    private var rsPos: Double = 0
    private var rsTail: [Float] = []
    private let micLock = NSLock()              // guards the three stamps below (audio thread writes, main reads)
    private var audioStartAt: TimeInterval = 0  // when the engine (re)started
    private var micChecker: Timer?
    private var tapGen = 0                      // v3.9.38: bumped at every engine (re)start (micLock)
    private var tapCount = 0                    // tap callbacks of the current start, counted before anything else (micLock)
    private var lastTapAt: TimeInterval = 0     // last tap callback of the current start (micLock)
    private let stallSeconds: TimeInterval = 6  // no tap callback this long after engine.start() -> mic restart ladder
    private var micStage = 0                    // 0 normal, 1 restarted with voice processing, 2 voice processing dropped
    private var vpOffReason = ""                // why voice processing (AEC) is off, if it is (kept apart from why)
    private var autoRestarts: [TimeInterval] = []   // notification-driven restarts (loop guard)
    private var vpOn = true
    private var vpErr = ""                       // v3.9.37: why setVoiceProcessingEnabled failed, if it did
    private var audioWhy = "start"               // why the engine last (re)started (main thread)
    private var inRate: Double = 0
    private var inChans = 0
    private var gate = EchoGate()                // v3.9.37 (audio thread, under micLock)
    private var playEndAt: TimeInterval = 0      // when the queued answer should have finished playing (micLock)
    private let echoHold: TimeInterval = 0.3     // the gate stays shut this long after the answer drains
    private let playLock = NSLock()              // guards queued / playGen (socket thread, main, player callbacks)
    private var queued: [(id: Int, buf: AVAudioPCMBuffer)] = []
    private var playGen = 0
    private var bufSeq = 0
    private var observers: [NSObjectProtocol] = []
    private var restartWork: DispatchWorkItem?
    private var restartPending = false           // v3.9.38: a debounced restart is queued (main thread)
    private var task: URLSessionWebSocketTask?
    private let videoQueue = DispatchQueue(label: "aiw.call.video")
    private let ci = CIContext()
    private var lastFrame = Date.distantPast
    private var clock: Timer?
    private var pinger: Timer?
    private var pending = 0
    private var acc = Data()
    private let voice = AVSpeechSynthesizer()
    private var cameraReady = false
    private var isMuted = false       // read on the audio thread
    private var lastErr = ""          // v3.9.35: the server's last error, kept on screen when it ends the call

    // MARK: start / stop
    func start(video: Bool) {
        guard !started else { return }
        started = true
        CallEngine.current = self
        cameraOn = video
        KeepAlive.shared.enterCall()
        AVAudioSession.sharedInstance().requestRecordPermission { ok in
            DispatchQueue.main.async {
                guard ok else { self.fail("没有麦克风权限：到 设置 › Aiw 打开「麦克风」"); return }
                if video {
                    AVCaptureDevice.requestAccess(for: .video) { granted in
                        DispatchQueue.main.async {
                            if !granted { self.cameraOn = false }   // v3.9.38: no note, the call goes on by voice
                            self.begin()
                        }
                    }
                } else {
                    self.begin()
                }
            }
        }
    }

    private func begin() {
        do {
            let s = AVAudioSession.sharedInstance()
            try Self.setCallCategory()
            try s.setActive(true)
            try startAudio(voiceProcessing: true)
        } catch {
            fail("麦克风打不开：\(error.localizedDescription)")
            return
        }
        observeAudio()
        if cameraOn { startCamera() }
        connect()
        clock = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.seconds += 1 }
        pinger = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.send(["type": "ping"]); self?.checkLink() }
        micChecker = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.checkMic() }
        UIApplication.shared.isIdleTimerDisabled = true
    }

    /// v4.0.17: mixable, so another app's audio (the app aiw opened for an iPhone task) does not interrupt the call
    static func setCallCategory() throws {
        try AVAudioSession.sharedInstance().setCategory(.playAndRecord, mode: .voiceChat,
                                                        options: [.defaultToSpeaker, .allowBluetooth, .mixWithOthers])
    }

    /// v3.9.36: (re)builds the input tap and starts the engine. The input format is read after voice processing is
    /// switched (it can change the channel count and rate); the tap takes that format and onMic copes with any.
    private func startAudio(voiceProcessing: Bool, why: String = "start") throws {
        let input = engine.inputNode
        let carry = takeQueue()   // v3.9.37: the answer's buffers not yet played survive the restart
        micLock.lock()            // v3.9.38: a new start - the stall check pauses until engine.start() succeeded
        tapGen += 1
        let gen = tapGen
        tapCount = 0; lastTapAt = 0; audioStartAt = 0
        micLock.unlock()
        if engine.isRunning { engine.stop() }
        input.removeTap(onBus: 0)
        vpErr = ""
        if input.isVoiceProcessingEnabled != voiceProcessing {
            do {   // system AEC / noise suppression on the engine (input AND output: the player is the reference)
                try input.setVoiceProcessingEnabled(voiceProcessing)
            } catch {
                vpErr = error.localizedDescription
            }
        }
        vpOn = input.isVoiceProcessingEnabled
        if vpOn { input.isVoiceProcessingBypassed = false }
        let inFmt = input.outputFormat(forBus: 0)
        guard inFmt.sampleRate > 0, inFmt.channelCount > 0 else {
            throw NSError(domain: "aiw.call", code: 1, userInfo: [NSLocalizedDescriptionKey: "没有可用的麦克风"])
        }
        input.installTap(onBus: 0, bufferSize: 1024, format: inFmt) { [weak self] buf, _ in self?.onTap(buf, gen: gen) }
        if player.engine == nil { engine.attach(player) }
        // the answer plays through the SAME engine as the voice-processed mic (no separate output path), so the
        // system echo canceller hears what it has to remove
        engine.connect(player, to: engine.mainMixerNode, format: outFormat)
        engine.prepare()
        try engine.start()
        player.play()
        interruptedByExternal = false
        yieldClearSince = nil
        let wasDown = downSince > 0
        recoverAttempts = 0; nextRecoverAt = 0; downSince = 0; downNotified = false
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            if self.audioRecovering { self.audioRecovering = false }
            if wasDown { UIImpactFeedbackGenerator(style: .light).impactOccurred() }   // 提示：语音已恢复
        }
        LocationKeepAlive.shared.end("通话音频已恢复")
        micLock.lock()
        audioStartAt = ProcessInfo.processInfo.systemUptime
        playEndAt = 0
        micLock.unlock()
        audioWhy = why; inRate = inFmt.sampleRate; inChans = Int(inFmt.channelCount)
        DispatchQueue.main.async { [weak self] in self?.pending = 0 }   // before the carried buffers count again
        for b in carry { schedule(b) }
        if vpOn { vpOffReason = "" } else if vpOffReason.isEmpty {
            vpOffReason = vpErr.isEmpty ? why : "\(why): \(vpErr)"
        }
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            if !self.mode.isEmpty { self.reportAudio("restart", why: why) }   // the first start is reported at ready
        }
    }

    /// v3.9.37: what the audio path is (voice processing on/off and why, the echo gate's numbers) -> the server's
    /// 通话诊断 timeline.
    /// v3.9.38: `why` is this report's own reason (start / the restart's reason / turn / the engine event), never a
    /// leftover; why voice processing is off goes in vp_off_reason.
    private func reportAudio(_ event: String, why: String) {
        micLock.lock()
        let g = gate
        let taps = tapCount
        micLock.unlock()
        var o: JSON = ["type": "client_audio", "event": event, "vp": vpOn, "gate": g.on,
                       "echo": Double(g.echo), "thr": Double(g.thr), "gated_s": Double(g.gatedMs) / 1000, "barges": g.barges,
                       "why": why, "taps": taps, "mic_stage": micStage, "running": engine.isRunning]
        if !vpOn && !vpOffReason.isEmpty { o["vp_off_reason"] = vpOffReason }
        if !vpErr.isEmpty { o["err"] = vpErr }
        if inRate > 0 { o["rate"] = inRate; o["chans"] = inChans }
        let outs = AVAudioSession.sharedInstance().currentRoute.outputs.map { $0.portType.rawValue }
        if !outs.isEmpty { o["route"] = outs.joined(separator: ",") }
        send(o)
    }

    /// Restart the engine a moment after an interruption / route change / config change (they come in bursts).
    /// v3.9.38: voiceProcessing nil = a system notification (interruption / route / config). Those are decided when the
    /// debounced restart runs: our own start often posts one, and while the engine still runs that is skipped - but a
    /// configuration change STOPS AVAudioEngine, so a stopped engine is always restarted (same voice-processing mode),
    /// at most 4 times in 10 s. (v3.9.37 dropped every notification within 1 s of our start, which left the engine
    /// stopped after voice processing came up, and the silent tap then turned voice processing off.)
    private func scheduleRestart(_ why: String, voiceProcessing: Bool? = nil) {
        restartWork?.cancel()
        restartPending = true
        let w = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.restartPending = false
            guard !self.ended else { return }
            // v4.0.28: only a real external call keeps the 球球 call down (another app playing audio, Siri, an app switch
            // do not: the session is mixable and the user is in a voice-control call)
            if !VoiceAudioPolicy.callMayRestart(ExternalAudioGuard.shared.sample(), yielded: self.interruptedByExternal) {
                return
            }
            let now = ProcessInfo.processInfo.systemUptime
            if voiceProcessing == nil {
                self.micLock.lock()
                let started = self.audioStartAt
                self.micLock.unlock()
                let running = self.engine.isRunning
                if running && started > 0 && now - started < 1.5 {
                    self.reportAudio("engine", why: "\(why) ignored (engine running, just started)")
                    return
                }
                self.autoRestarts = self.autoRestarts.filter { now - $0 < 10 }
                if self.autoRestarts.count >= 4 && running {
                    self.reportAudio("engine", why: "\(why) ignored (restart limit)")
                    return
                }
                self.autoRestarts.append(now)
            }
            do {
                let ses = AVAudioSession.sharedInstance()
                if ses.category != .playAndRecord { try? Self.setCallCategory() }   // v4.0.17: someone changed it
                try? ses.setActive(true)
                try self.startAudio(voiceProcessing: voiceProcessing ?? self.vpOn, why: why)
            } catch {
                self.micLock.lock()   // let the stall ladder try again later instead of pausing for good
                self.audioStartAt = ProcessInfo.processInfo.systemUptime
                self.micLock.unlock()
                self.reportAudio("restart_failed", why: "\(why): \(error.localizedDescription)")   // log only, no note
            }
        }
        restartWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3, execute: w)
    }

    private func observeAudio() {
        let nc = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        observers.append(nc.addObserver(forName: AVAudioSession.interruptionNotification, object: session, queue: .main) { [weak self] n in
            guard let self = self, !self.ended,
                  let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
            if type == .began {
                // Keep process alive across app switches (e.g. WeChat 陪聊模式) & real external calls
                KeepAlive.shared.holdBackground(25)
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("通话音频临时中断")
                }
                self.interruptedAt = ProcessInfo.processInfo.systemUptime
                // AVAudioSession.InterruptionReason.appWasSuspended (= 1), by raw value: the case is deprecated on iOS 16+
                let suspended = (n.userInfo?[AVAudioSessionInterruptionReasonKey] as? UInt) == 1
                // v4.0.28: decided by VoiceAudioPolicy - only a real call (CallKit / a call app in front took the audio)
                // yields; an app switch, another app's video / music / voice message, Siri is a recoverable interruption:
                // no deactivate, no global latch, the engine restarts with backoff (checkMic) instead of the call dying.
                switch VoiceAudioPolicy.callOnInterruptionBegan(ExternalAudioGuard.shared.sample(), wasSuspended: suspended) {
                case .stale:
                    self.reportAudio("engine", why: "interruption began (app was suspended)")
                    if !self.engine.isRunning { self.scheduleRestart("interruption (stale)") }
                case .yieldExternal:
                    self.interruptedByExternal = true
                    self.yieldClearSince = nil
                    self.markDown()
                    ExternalAudioGuard.shared.noteInterruptionBegan("CallEngine")
                    if self.engine.isRunning { self.engine.stop() }
                    ExternalAudioGuard.shared.deactivateSession()
                    self.reportAudio("engine", why: "interruption began (yielded to external voice/call)")
                case .recover:
                    self.markDown()
                    self.reportAudio("engine", why: "interruption began (recover)")
                    self.scheduleRestart("interruption (recover)")
                }
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                    guard let self = self, !self.ended else { return }
                    let sig = ExternalAudioGuard.shared.sample()
                    guard VoiceAudioPolicy.callMayRestart(sig, yielded: self.interruptedByExternal) else { return }
                    self.interruptedByExternal = false
                    ExternalAudioGuard.shared.noteInterruptionEnded()
                    self.scheduleRestart("interruption")
                }
            }
        })
        observers.append(nc.addObserver(forName: AVAudioSession.silenceSecondaryAudioHintNotification, object: session, queue: .main) { [weak self] n in
            guard let self = self, !self.ended,
                  let raw = n.userInfo?[AVAudioSessionSilenceSecondaryAudioHintTypeKey] as? UInt,
                  let type = AVAudioSession.SilenceSecondaryAudioHintType(rawValue: raw) else { return }
            if type == .begin {
                // v4.0.28: our call session is mixable - another app's exclusive audio alone (a video, music) is no
                // reason to drop the user's voice-control call; only a real call does
                let sig = ExternalAudioGuard.shared.sample()
                guard sig.systemCall || sig.voipAppFront else {
                    self.reportAudio("engine", why: "secondary audio hint (kept, mixable)")
                    return
                }
                KeepAlive.shared.holdBackground(30)
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("外部音频占用，通话临时让路")
                }
                self.markDown()
                self.yieldClearSince = nil
                self.interruptedByExternal = true
                self.interruptedAt = ProcessInfo.processInfo.systemUptime
                ExternalAudioGuard.shared.noteInterruptionBegan("CallEngine(silenceHint)")
                if self.engine.isRunning { self.engine.stop() }
                ExternalAudioGuard.shared.deactivateSession()
                self.reportAudio("engine", why: "secondary audio silenced (yielded)")
            } else {
                let seq = ExternalAudioGuard.shared.interruptionSeq
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                    guard let self = self, !self.ended,
                          ExternalAudioGuard.shared.canResumeAfterSettle(expectedSeq: seq) else { return }
                    self.interruptedByExternal = false
                    ExternalAudioGuard.shared.noteInterruptionEnded()
                    if !self.engine.isRunning {
                        self.scheduleRestart("secondary audio ended")
                    }
                }
            }
        })
        observers.append(nc.addObserver(forName: AVAudioSession.routeChangeNotification, object: session, queue: .main) { [weak self] n in
            guard let self = self, !self.ended,
                  let raw = n.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                  let reason = AVAudioSession.RouteChangeReason(rawValue: raw) else { return }
            switch reason {
            case .newDeviceAvailable, .oldDeviceUnavailable, .routeConfigurationChange:
                self.scheduleRestart("route (\(reason.rawValue))")
            default:
                break   // .categoryChange / .override come from our own setup
            }
        })
        // v4.0.17: back in front (or the media server restarted): a stopped engine starts again at once
        observers.append(nc.addObserver(forName: UIApplication.didBecomeActiveNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, !self.ended else { return }
            // v4.0.28: back in Aiw - but a WeChat call still running (minimized) keeps its audio
            let sig = ExternalAudioGuard.shared.sample()
            if !VoiceAudioPolicy.callYieldHolds(sig) { self.interruptedByExternal = false }
            if !self.engine.isRunning && VoiceAudioPolicy.callMayRestart(sig, yielded: self.interruptedByExternal) {
                self.recoverAttempts = 0; self.nextRecoverAt = 0
                self.scheduleRestart("foreground (engine stopped)")
            }
            if !self.linkUp && !self.reconnecting { self.reconnect("foreground") }
        })
        observers.append(nc.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: session, queue: .main) { [weak self] _ in
            guard let self = self, !self.ended else { return }
            try? Self.setCallCategory()
            self.scheduleRestart("media services reset")
        })
        observers.append(nc.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
            guard let self = self, !self.ended else { return }
            self.scheduleRestart(self.engine.isRunning ? "config" : "config (engine stopped)")
        })
    }

    /// v4.0.25: called by ExternalAudioGuard when a system/CallKit call starts or ends during an active 球球 call
    func yieldForSystemCall() {
        DispatchQueue.main.async {
            guard !self.ended else { return }
            KeepAlive.shared.holdBackground(25)
            if UIApplication.shared.applicationState != .active {
                LocationKeepAlive.shared.begin("系统通话让路")
            }
            self.interruptedByExternal = true
            self.yieldClearSince = nil
            self.markDown()
            self.interruptedAt = ProcessInfo.processInfo.systemUptime
            if self.engine.isRunning { self.engine.stop() }
            ExternalAudioGuard.shared.deactivateSession()
            self.reportAudio("engine", why: "yielded to CallKit call")
        }
    }

    func resumeAfterSystemCall() {
        DispatchQueue.main.async {
            guard !self.ended, !ExternalAudioGuard.shared.hasActiveSystemCall else { return }
            self.interruptedByExternal = false
            if !self.engine.isRunning {
                self.scheduleRestart("CallKit call ended")
            }
        }
    }

    /// Every second (v3.9.38): the mic restart ladder, only on tap callbacks that really stopped - measured from the
    /// moment engine.start() returned, per start. 6 s without a callback -> restart WITH voice processing; only when
    /// that start also gives none for 6 s, voice processing (AEC) is dropped. A quiet or all-zero voice-processed signal
    /// never counts (it is near-silent whenever nobody talks), mute does not stop callbacks, and nothing goes on screen.
    private func checkMic() {
        guard !ended, !restartPending else { return }   // never escalate twice on one stall
        let now = ProcessInfo.processInfo.systemUptime
        // v4.0.17 watchdog: an engine stopped by an interruption that never "ended" (another app took the audio while
        // aiw drove it, e.g. WeChat 陪聊模式) is restarted once no real external call holds exclusive audio
        if !engine.isRunning {
            markDown()
            // v4.0.28: keep the process alive while the engine is down in the background (no audio = iOS suspends us
            // and the socket, then the server, drop the call): renew the background task + location fallback
            if UIApplication.shared.applicationState != .active {
                KeepAlive.shared.holdBackground(25)
                if !LocationKeepAlive.shared.active && now - locBeganAt >= 30 {
                    locBeganAt = now
                    LocationKeepAlive.shared.begin("球球通话音频恢复中")
                }
                if !downNotified && now - downSince >= 10 { downNotified = true; notifyRecovering() }
            }
            let sig = ExternalAudioGuard.shared.sample()
            if interruptedByExternal {
                // yielded to a real call: poll until its audio is gone for callSettle (an .ended may never come)
                yieldClearSince = VoiceAudioPolicy.nextClearSince(yieldClearSince, blocked: VoiceAudioPolicy.callYieldHolds(sig), now: now)
                guard VoiceAudioPolicy.mayResume(clearSince: yieldClearSince, now: now, settle: VoiceAudioPolicy.callSettle) else { return }
                interruptedByExternal = false
                yieldClearSince = nil
                ExternalAudioGuard.shared.noteInterruptionEnded()
                recoverAttempts = 0; nextRecoverAt = 0
                AiwDiag.log("保活", "外部通话声音已结束，球球通话恢复")
            }
            guard VoiceAudioPolicy.callMayRestart(sig, yielded: interruptedByExternal) else { return }
            if now >= nextRecoverAt {
                nextRecoverAt = now + VoiceAudioPolicy.callRetryDelay(attempt: recoverAttempts)
                recoverAttempts += 1
                watchdogAt = now
                scheduleRestart("watchdog (engine stopped)")
            }
            return
        }
        if downSince > 0 {   // v4.0.28: the interruption did not stop the (mixable) engine after all: nothing to recover
            downSince = 0; downNotified = false; recoverAttempts = 0; nextRecoverAt = 0
            if audioRecovering { audioRecovering = false }
        }
        micLock.lock()
        let started = audioStartAt, last = lastTapAt, taps = tapCount
        micLock.unlock()
        guard started > 0 else { return }   // a (re)start is under way
        guard now - max(last, started) >= stallSeconds else {
            if micStage == 1 && taps > 0 && now - started > 30 { micStage = 0 }   // the VP restart worked: start over
            return
        }
        let what = taps == 0 ? "no mic callbacks" : "mic callbacks stopped"
        if micStage == 0 {
            micStage = 1
            scheduleRestart("\(what) \(Int(stallSeconds))s, restart with voice processing", voiceProcessing: true)
        } else if micStage == 1 && vpOn {
            micStage = 2
            vpOffReason = "\(what) \(Int(stallSeconds))s after the voice-processing restart"
            scheduleRestart(vpOffReason, voiceProcessing: false)
        }
    }

    /// v4.0.28: the engine is down (interrupted / yielded): 球球 shows 接通中 until it runs again
    private func markDown() {
        if downSince == 0 { downSince = ProcessInfo.processInfo.systemUptime; downNotified = false }
        if !audioRecovering { audioRecovering = true }
    }

    /// v4.0.28: in the background for 10 s without call audio: one local notification (not on the call screen)
    private func notifyRecovering() {
        let c = UNMutableNotificationContent()
        c.title = "球球语音被打断"
        c.body = interruptedByExternal ? "正在让路给其他通话，结束后自动恢复；点此回到球球通话" : "正在自动恢复；点此回到球球通话"
        c.userInfo = ["deep": cameraOn ? "video" : "call"]
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "aiw.call.recovering", content: c, trigger: nil))
    }

    func hangup() {
        guard !ended else { return }
        userHungUp = true
        send(["type": "hangup"])
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
            if let s = self, !s.ended { s.finish() }   // the server answers "ended" after saving the transcript
        }
    }

    func finish() {
        guard !ended else { return }
        ended = true
        screenState = [:]; guideImage = nil
        stopPlayback()
        clock?.invalidate(); pinger?.invalidate(); micChecker?.invalidate()
        restartWork?.cancel()
        observers.forEach { NotificationCenter.default.removeObserver($0) }
        observers.removeAll()
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        videoQueue.async { if self.capture.isRunning { self.capture.stopRunning() } }
        linkLock.lock()
        let t = task
        task = nil; linkUp = false
        linkLock.unlock()
        t?.cancel(with: .normalClosure, reason: nil)
        reconnecting = false
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        LocationKeepAlive.shared.end("通话已结束")
        UIApplication.shared.isIdleTimerDisabled = false
        if CallEngine.current === self { CallEngine.current = nil }
        KeepAlive.shared.leaveCall()
    }

    /// v4.0.17: the view went away without 挂断 (SwiftUI rebuilt the screen behind the cover): the call goes on
    var userEnded: Bool { userHungUp || ended }

    private func fail(_ msg: String) {
        error = msg
        finish()
    }

    // MARK: socket
    private func connect() {
        openSocket(first: ["type": "start", "video": cameraOn, "client": "ios", "ua": Self.ua,
                           "tz": TimeZone.current.identifier])
    }

    private static var ua: String {
        let ver = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "?"
        return "aiw-ios/\(ver) iOS \(UIDevice.current.systemVersion) \(UIDevice.current.model)"
    }

    /// v4.0.17: a new socket whose first message is start (a new call) or resume (the same call after a drop). Nothing
    /// else goes out on it before that first message (linkUp), so the server always sees start / resume first.
    private func openSocket(first: JSON) {
        guard let u = API.shared.wsURL("/ws/omni-call") else { fail("服务器地址不对"); return }
        let t = URLSession.shared.webSocketTask(with: u)
        t.maximumMessageSize = 4 * 1024 * 1024
        linkLock.lock()
        let old = task
        task = t; linkUp = false
        linkLock.unlock()
        old?.cancel(with: .goingAway, reason: nil)
        t.resume()
        if let d = try? JSONSerialization.data(withJSONObject: first), let s = String(data: d, encoding: .utf8) {
            t.send(.string(s)) { _ in }
        }
        linkLock.lock()
        if task === t { linkUp = true }
        linkLock.unlock()
        lastPong = Date()
        if isMuted { send(["type": "mute", "on": true]) }
        receive(t)
    }

    private func send(_ obj: JSON) {
        linkLock.lock()
        let t = linkUp ? task : nil
        linkLock.unlock()
        guard let t = t, let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        t.send(.string(s)) { _ in }
    }

    /// v4.0.17: the socket dropped (background, network change) but nobody hung up: reconnect with backoff
    /// (0.5, 1, 2, 4 … 8 s) and resume the same call; give up after ~55 s (the server keeps the call ~60 s).
    private func reconnect(_ why: String) {
        guard !ended, !userHungUp else { return }
        guard !resumeToken.isEmpty else {   // never got ready: nothing to resume
            if mode.isEmpty && error.isEmpty { error = "通话没接通" }
            finish(); return
        }
        if reconnectSince == nil { reconnectSince = Date() }
        if Date().timeIntervalSince(reconnectSince!) > 55 {
            if error.isEmpty { error = "网络断开太久，通话已结束" }
            finish(); return
        }
        reconnecting = true
        linkLock.lock(); linkUp = false; linkLock.unlock()
        let wait = min(8, 0.5 * pow(2, Double(reconnectTries)))
        reconnectTries += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in
            guard let self = self, !self.ended, !self.userHungUp else { return }
            self.openSocket(first: ["type": "resume", "token": self.resumeToken, "client": "ios", "ua": Self.ua,
                                    "video": self.cameraOn, "why": String(why.prefix(60))])
        }
    }

    /// v4.0.17: every 10 s with the app ping: a socket that stopped answering for 25 s is treated as dropped
    private func checkLink() {
        guard !ended, !reconnecting else { return }
        linkLock.lock()
        let t = linkUp ? task : nil
        linkLock.unlock()
        guard let t = t else { return }
        t.sendPing { [weak self] err in
            DispatchQueue.main.async {
                guard let self = self, !self.ended else { return }
                if err == nil { self.lastPong = Date() }
            }
        }
        if Date().timeIntervalSince(lastPong) > 25 {
            reportAudio("engine", why: "socket silent 25s, reconnect")
            t.cancel(with: .goingAway, reason: nil)   // its receive fails -> reconnect
        }
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] r in
            guard let self = self else { return }
            self.linkLock.lock()
            let current = self.task === t
            self.linkLock.unlock()
            guard current else { return }   // v4.0.17: an old socket replaced by a reconnect
            switch r {
            case .success(let m):
                var data: Data?
                switch m {
                case .string(let s): data = s.data(using: .utf8)
                case .data(let d): data = d
                @unknown default: data = nil
                }
                if let d = data, let o = try? JSONSerialization.jsonObject(with: d) as? JSON {
                    if o.s("type") == "audio" { self.play(o.s("data")) }   // straight to the player, no hop to main
                    else { DispatchQueue.main.async { self.on(o) } }
                }
                self.receive(t)
            case .failure:
                DispatchQueue.main.async {
                    guard !self.ended else { return }
                    if self.userHungUp { self.finish(); return }
                    self.reconnect("socket failed")   // v4.0.17: was finish() - the call ended on any hiccup
                }
            }
        }
    }

    private func on(_ o: JSON) {
        switch o.s("type") {
        case "screen_state":
            guideImage = Data(base64Encoded: o.s("jpeg")).flatMap { UIImage(data: $0) }
            screenState = o.filter { $0.key != "jpeg" }
        case "ready":
            if o.b("screen_control") && screenState.isEmpty { screenState = ["state": "ready"] }
            let resumed = o.b("resumed")
            if !o.s("resume_token").isEmpty { resumeToken = o.s("resume_token") }
            reconnecting = false; reconnectTries = 0; reconnectSince = nil; lastPong = Date()
            if resumed {   // v4.0.17: the same call after a drop - keep the captions, tell 通话诊断
                if !engine.isRunning { scheduleRestart("resumed (engine stopped)") }
                reportAudio("resume", why: "resumed")
                return
            }
            mode = o.s("mode"); model = o.s("model")   // v3.9.38: a ready note is in 通话诊断, not on screen
            // v3.9.37 防回声: the server's echo_gate (absent = on), and a local override
            let off = (o["echo_gate"] as? Bool) == false || UserDefaults.standard.string(forKey: "aiw.call.echoGate") == "off"
            micLock.lock()
            gate.on = !off
            micLock.unlock()
            reportAudio("start", why: audioWhy)   // vp on/off (+ vp_off_reason), gate on/off, input format, route
            botText = "已接通，说话吧"
        case "speech_started":
            stopPlayback()
            hearing = true; thinking = false
        case "transcript":
            if o.s("role") == "user" {
                userText = o.s("text")
                if o.b("final") { botText = ""; hearing = false; thinking = true } else { hearing = true }
            } else {
                botText = o.s("text")
                hearing = false; thinking = false
                if o.b("final") && o.b("speak") { say(o.s("text")) }
            }
        case "wechat_chat":   // v4.0.19 微信陪聊模式
            let st = o.s("state")
            wechatChat = (st == "active" || st == "paused") ? (st == "paused" ? "陪聊暂停：" : "陪聊中：") + o.s("contact") : ""
        case "tool":
            if o.s("status") == "running" && !talking { thinking = true }   // v3.9.38: no note on screen
        case "error":
            // v3.9.38: only an error that ends the call is shown (before ready, disabled, or at "ended" below); the
            // rest - no_mic included - stays in 通话诊断. no_mic still nudges the restart ladder when the tap is silent.
            lastErr = o.s("message")
            if o.s("code") == "disabled" || mode.isEmpty { error = o.s("message") }
            if o.s("code") == "no_mic" && micStage == 0 {
                micLock.lock()
                let started = audioStartAt, last = lastTapAt
                micLock.unlock()
                if started > 0 && ProcessInfo.processInfo.systemUptime - max(last, started) >= stallSeconds {
                    micStage = 1
                    scheduleRestart("server no_mic, restart with voice processing", voiceProcessing: true)
                }
            }
        case "ended":
            userHungUp = true   // v4.0.17: the server ended it: never reconnect
            // v3.9.35: a call the server ended (model gone, quota, no response…) stays on screen with the reason
            // instead of closing at once, so the user sees why; a normal hang-up still closes the view
            let r = o.s("reason")
            if error.isEmpty && !lastErr.isEmpty && r != "hangup" && r != "disconnect" { error = lastErr }
            finish()
        default:
            break
        }
    }

    // MARK: audio
    /// v3.9.38: every tap callback of the current engine start is counted first, whatever it holds.
    private func onTap(_ buf: AVAudioPCMBuffer, gen: Int) {
        micLock.lock()
        let current = gen == tapGen
        if current { tapCount += 1; lastTapAt = ProcessInfo.processInfo.systemUptime }
        micLock.unlock()
        if current { onMic(buf) }
    }

    private func onMic(_ buf: AVAudioPCMBuffer) {
        let frames = Int(buf.frameLength)
        let chans = Int(buf.format.channelCount)
        let rate = buf.format.sampleRate
        guard frames > 0, chans > 0, rate > 0 else { return }
        let mono = monoSamples(buf, frames: frames, chans: chans)
        if rate != rsRate { rsRate = rate; rsPos = 0; rsTail = [] }   // the route changed the rate: start over
        let ratio = rate / 16000
        let raw = rsTail + mono
        var pos = rsPos
        var out = [Int16]()
        out.reserveCapacity(Int(Double(raw.count) / ratio) + 1)
        while pos + ratio <= Double(raw.count) {   // average each 1/16000 s window (a box filter) to 16 kHz
            let a = Int(pos)
            let b = max(a + 1, Int(pos + ratio))
            var sum: Float = 0
            for j in a..<b { sum += raw[j] }
            var v = sum / Float(b - a)
            if v.isNaN { v = 0 }
            v = max(-1, min(1, v))
            out.append(Int16(v < 0 ? v * 32768 : v * 32767))
            pos += ratio
        }
        let used = min(Int(pos), raw.count)
        rsTail = Array(raw[used...])
        rsPos = pos - Double(used)
        out.withUnsafeBufferPointer { acc.append(Data(buffer: $0)) }
        while acc.count >= 1280 {   // 40 ms of 16 kHz pcm16
            let chunk = Data(acc.prefix(1280))
            acc.removeFirst(1280)
            if isMuted { continue }
            // v3.9.37 echo gate: while the answer plays (and 300 ms after), zeros unless clearly louder than the echo
            var samples = [Int16](repeating: 0, count: 640)
            chunk.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
                for i in 0..<640 { samples[i] = Int16(bitPattern: UInt16(raw[2 * i]) | (UInt16(raw[2 * i + 1]) << 8)) }
            }
            micLock.lock()
            let playing = ProcessInfo.processInfo.systemUptime < playEndAt + echoHold
            let outs = gate.feed(samples, playing: playing)
            micLock.unlock()
            for c in outs {
                let d = c.withUnsafeBufferPointer { Data(buffer: $0) }
                send(["type": "audio", "data": d.base64EncodedString()])
            }
        }
    }

    /// One channel of the tap buffer as Float in -1...1, whatever its sample format and layout: the first channel
    /// with signal (voice processing can hand over several channels with the voice in the first).
    private func monoSamples(_ buf: AVAudioPCMBuffer, frames: Int, chans: Int) -> [Float] {
        let inter = buf.format.isInterleaved
        let stride = inter ? chans : 1
        var best = [Float](repeating: 0, count: frames)
        for c in 0..<chans {
            var ch = [Float](repeating: 0, count: frames)
            if let f = buf.floatChannelData {
                let p = inter ? f[0] + c : f[c]
                for i in 0..<frames { ch[i] = p[i * stride] }
            } else if let q = buf.int16ChannelData {
                let p = inter ? q[0] + c : q[c]
                for i in 0..<frames { ch[i] = Float(p[i * stride]) / 32768 }
            } else if let q = buf.int32ChannelData {
                let p = inter ? q[0] + c : q[c]
                for i in 0..<frames { ch[i] = Float(p[i * stride]) / 2147483648 }
            } else {
                return best
            }
            if ch.contains(where: { $0 != 0 }) { return ch }
            if c == 0 { best = ch }
        }
        return best
    }

    private func play(_ b64: String) {
        guard let d = Data(base64Encoded: b64), d.count >= 2 else { return }
        let n = d.count / 2
        guard let buf = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: AVAudioFrameCount(n)),
              let dst = buf.floatChannelData?[0] else { return }
        buf.frameLength = AVAudioFrameCount(n)
        d.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
            for i in 0..<n {
                let v = Int16(bitPattern: UInt16(raw[2 * i]) | (UInt16(raw[2 * i + 1]) << 8))
                dst[i] = Float(v) / 32768
            }
        }
        schedule(buf)
    }

    /// v3.9.37: queue one answer buffer on the player. Each buffer is remembered until it has really been played
    /// (.dataPlayedBack), so an engine restart can re-schedule the rest; playEndAt (for the echo gate) moves on by
    /// its length. A completion from before a stop (generation changed) is ignored.
    private func schedule(_ buf: AVAudioPCMBuffer) {
        let dur = Double(buf.frameLength) / outFormat.sampleRate
        playLock.lock()
        bufSeq += 1
        let id = bufSeq, gen = playGen
        queued.append((id: id, buf: buf))
        playLock.unlock()
        micLock.lock()
        playEndAt = max(ProcessInfo.processInfo.systemUptime, playEndAt) + dur
        micLock.unlock()
        DispatchQueue.main.async { self.pending += 1; self.talking = true; self.thinking = false; self.hearing = false }
        player.scheduleBuffer(buf, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            guard let s = self else { return }
            s.playLock.lock()
            let current = gen == s.playGen
            if current { s.queued.removeAll { $0.id == id } }
            let left = s.queued.count
            s.playLock.unlock()
            guard current else { return }
            DispatchQueue.main.async {
                s.pending = max(0, s.pending - 1)
                if left == 0 {
                    s.pending = 0
                    s.talking = false
                    s.micLock.lock()
                    s.playEndAt = min(s.playEndAt, ProcessInfo.processInfo.systemUptime)
                    s.micLock.unlock()
                    s.reportAudio("turn", why: "turn")
                }
            }
        }
        if engine.isRunning && !player.isPlaying { player.play() }
    }

    /// The buffers not yet played (and a new generation, so the stop that follows does not count them as played).
    private func takeQueue() -> [AVAudioPCMBuffer] {
        playLock.lock()
        let rest = queued.map { $0.buf }
        queued.removeAll()
        playGen += 1
        playLock.unlock()
        return rest
    }

    func stopPlayback() {
        _ = takeQueue()   // 打断 / interrupted: drop the rest of the answer
        player.stop()
        if engine.isRunning { player.play() }
        pending = 0
        talking = false
        micLock.lock()   // the room still rings for a moment: the echo gate holds echoHold more
        playEndAt = min(playEndAt, ProcessInfo.processInfo.systemUptime)
        micLock.unlock()
        if voice.isSpeaking { voice.stopSpeaking(at: .immediate) }
    }

    private func say(_ text: String) {
        let u = AVSpeechUtterance(string: text)
        u.voice = AVSpeechSynthesisVoice(language: "zh-CN")
        voice.speak(u)
    }

    func screenCommand(_ action: String) {
        if action == "stop" {
            screenState["state"] = "stopping"
            guideImage = nil
        }
        send(["type": "screen_command", "action": action, "enabled": !screenState.b("teaching"),
              "token": screenState.s("token")])
    }

    func interrupt() {
        stopPlayback()
        send(["type": "interrupt"])
    }

    func toggleMute() {
        muted.toggle()
        isMuted = muted
        send(["type": "mute", "on": muted])
    }

    // MARK: camera
    private func configureCamera() {
        capture.beginConfiguration()
        if capture.canSetSessionPreset(.hd1280x720) { capture.sessionPreset = .hd1280x720 }
        for i in capture.inputs { capture.removeInput(i) }
        let pos: AVCaptureDevice.Position = front ? .front : .back
        if let dev = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: pos),
           let inp = try? AVCaptureDeviceInput(device: dev), capture.canAddInput(inp) {
            capture.addInput(inp)
        }
        if capture.outputs.isEmpty {
            let out = AVCaptureVideoDataOutput()
            out.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            out.alwaysDiscardsLateVideoFrames = true
            out.setSampleBufferDelegate(self, queue: videoQueue)
            if capture.canAddOutput(out) { capture.addOutput(out) }
        }
        if let c = capture.outputs.first?.connection(with: .video) {
            if c.isVideoOrientationSupported { c.videoOrientation = .portrait }
            if c.isVideoMirroringSupported { c.automaticallyAdjustsVideoMirroring = false; c.isVideoMirrored = front }
        }
        capture.commitConfiguration()
        cameraReady = true
    }

    private func startCamera() {
        videoQueue.async {
            self.configureCamera()
            if !self.capture.isRunning { self.capture.startRunning() }
        }
    }

    /// v4.0.11: seamlessly switch between voice-only and video mid-call (request camera permission on first turn-on).
    func toggleCamera() {
        if cameraOn {
            cameraOn = false
            videoQueue.async { if self.capture.isRunning { self.capture.stopRunning() } }
            send(["type": "video", "on": false])
            return
        }
        let status = AVCaptureDevice.authorizationStatus(for: .video)
        if status == .authorized {
            cameraOn = true
            startCamera()
            send(["type": "video", "on": true])
        } else if status == .notDetermined {
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    guard !self.ended else { return }
                    if granted {
                        self.cameraOn = true
                        self.startCamera()
                        self.send(["type": "video", "on": true])
                    }
                }
            }
        }
    }

    /// v4.0.11: pause camera capture while app is in background (e.g. controlling WeChat/other apps),
    /// keeping full-duplex voice audio running; resume camera when back in foreground.
    func setBackgrounded(_ bg: Bool) {
        guard !ended else { return }
        if bg {
            if cameraOn { videoQueue.async { if self.capture.isRunning { self.capture.stopRunning() } } }
        } else {
            if cameraOn { startCamera() }
        }
    }

    func flipCamera() {
        front.toggle()
        if cameraOn { videoQueue.async { self.configureCamera() } }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        let now = Date()
        guard now.timeIntervalSince(lastFrame) >= 1.0, let px = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        lastFrame = now
        var img = CIImage(cvPixelBuffer: px)
        let e = img.extent
        let k = min(1, 720 / max(e.width, e.height))
        if k < 1 { img = img.transformed(by: CGAffineTransform(scaleX: k, y: k)) }
        guard let cg = ci.createCGImage(img, from: img.extent),
              let jpg = UIImage(cgImage: cg).jpegData(compressionQuality: 0.6), jpg.count < 190_000 else { return }
        send(["type": "frame", "data": jpg.base64EncodedString()])
    }
}

/// The camera picture behind the call (AVCaptureVideoPreviewLayer, aspect fill).
struct CallCameraPreview: UIViewRepresentable {
    let session: AVCaptureSession
    final class PreviewView: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var preview: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    }
    func makeUIView(context: Context) -> PreviewView {
        let v = PreviewView()
        v.preview.session = session
        v.preview.videoGravity = .resizeAspectFill
        v.backgroundColor = .black
        return v
    }
    func updateUIView(_ uiView: PreviewView, context: Context) {}
}

private struct CallScreenPanel: View {
    @ObservedObject var c: CallEngine
    private var m: JSON { c.screenState }
    private var status: String {
        let prefix = ["mac": "Mac · ", "iphone": "iPhone · "][m.s("device")] ?? ""
        let label = ["paused": "已暂停", "stopped": "已停止", "stopping": "停止中", "confirm": "待口头确认",
                     "expired": "未确认填入，请重看", "filled": "已输入，请核对", "transfer": "跨端填入"]
        return prefix + (label[m.s("state")] ?? (m.b("teaching") ? "只读教学" : "屏幕控制"))
    }
    var body: some View {
        VStack(spacing: 8) {
            HStack {
                Text(status).font(.footnote).lineLimit(2).minimumScaleFactor(0.8)
                Spacer()
                Button(m.b("teaching") ? "退出教学" : "教学") { c.screenCommand("teaching") }
                    .buttonStyle(.bordered)
                Button("停止操作") { c.screenCommand("stop") }
                    .buttonStyle(.borderedProminent).tint(.red)
            }
            if let image = c.guideImage {
                Image(uiImage: image).resizable().scaledToFit()
                    .overlay(GeometryReader { g in
                        Circle().stroke(Color.orange, lineWidth: 4).frame(width: 26, height: 26)
                            .position(x: g.size.width * CGFloat(m.d("nx") / 1000),
                                      y: g.size.height * CGFloat(m.d("ny") / 1000))
                    })
                    .frame(maxHeight: 220)
                HStack {
                    Text(m.s("hint")).lineLimit(3)
                    Button("收起") { c.screenCommand("dismiss") }
                }
            } else if m.s("state") == "transfer" {
                Text((m.s("target") == "mac" ? "Mac" : "iPhone") + " · " + m.s("app") + " · " + m.s("field"))
                    .font(.caption).lineLimit(2)
                ScrollView { Text(m.s("text")).frame(maxWidth: .infinity, alignment: .leading) }.frame(height: 74)
                HStack {
                    Button("取消") { c.screenCommand("dismiss") }
                    Button("确认填入，不发送") { c.screenCommand("fill") }.buttonStyle(.borderedProminent)
                }
            }
        }
        .font(.subheadline).padding(12)
        .background(Color.black.opacity(0.68), in: RoundedRectangle(cornerRadius: 18))
        .padding(.horizontal, 16)
    }
}

struct CallView: View {
    var video: Bool = true
    @StateObject private var c: CallEngine
    init(video: Bool = true) {
        self.video = video
        // v4.0.17: a call still in progress (its view was torn down without 挂断) is picked up again, not restarted
        let live = CallEngine.current.flatMap { $0.ended ? nil : $0 }
        _c = StateObject(wrappedValue: live ?? CallEngine())
    }

    /// v4.0.17 the 球球's face (mate-map ids): 01 接通中, 31 听你说, 30 思考, 39 说话, 34 出错, 02 聆听
    private var mood: String {
        if !c.error.isEmpty { return "34" }
        if c.mode.isEmpty || c.reconnecting || c.audioRecovering { return "01" }
        if c.talking { return "39" }
        if c.thinking { return "30" }
        if c.hearing { return "31" }
        return "02"
    }
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        ZStack {
            Color(red: 0.06, green: 0.07, blue: 0.08).ignoresSafeArea()
            if c.cameraOn { CallCameraPreview(session: c.capture).ignoresSafeArea() }
            VStack(spacing: 14) {
                HStack(spacing: 10) {
                    Text(c.mode.isEmpty ? "连接中…" : "\(c.mode == "realtime" ? "实时" : c.mode == "gemini" ? "Gemini" : "轮流") · \(c.model)")
                        .font(.footnote).padding(.horizontal, 12).padding(.vertical, 4)
                        .background(Color.black.opacity(0.42)).clipShape(Capsule())
                    Text(String(format: "%02d:%02d", c.seconds / 60, c.seconds % 60))
                        .font(.footnote.monospacedDigit()).padding(.horizontal, 12).padding(.vertical, 4)
                        .background(Color.black.opacity(0.42)).clipShape(Capsule())
                    if !c.wechatChat.isEmpty {
                        Text(c.wechatChat)
                            .font(.footnote).lineLimit(1).padding(.horizontal, 12).padding(.vertical, 4)
                            .background(Color.green.opacity(0.42)).clipShape(Capsule())
                    }
                }
                .padding(.top, 8)
                Spacer()
                if !c.screenState.isEmpty && !c.ended {
                    CallScreenPanel(c: c)
                }
                if !c.cameraOn && c.guideImage == nil && c.screenState.s("state") != "transfer" {
                    // v4.0.17: the real 球球 (MateView = mate.html, the home's white face in the amber ring), its face
                    // following the call, breathing a little bigger while it talks
                    MateView(status: "", threadId: nil, bus: false, animate: true, mood: mood)
                        .frame(width: 168, height: 168)
                        .scaleEffect(c.talking ? 1.06 : 1.0)
                        .animation(c.talking ? .easeInOut(duration: 0.6).repeatForever(autoreverses: true) : .easeOut(duration: 0.3),
                                   value: c.talking)
                        .accessibilityLabel("球球")
                }
                Spacer()
                VStack(spacing: 6) {
                    if !c.error.isEmpty {
                        Text(c.error).font(.body).multilineTextAlignment(.center).foregroundColor(.orange)
                    }
                    Text(c.userText).font(.subheadline).opacity(0.72).lineLimit(2)
                    Text(c.botText).font(.title3).lineLimit(4).multilineTextAlignment(.center)
                }
                .shadow(color: .black.opacity(0.7), radius: 3)
                .padding(.horizontal, 18)
                .contentShape(Rectangle())
                .onTapGesture { c.interrupt() }
                .accessibilityHint("点一下打断")
                HStack(spacing: 22) {
                    roundButton(c.muted ? "mic.slash.fill" : "mic.fill", on: c.muted, label: c.muted ? "取消静音" : "静音") { c.toggleMute() }
                    roundButton(c.cameraOn ? "video.fill" : "video.slash.fill", on: !c.cameraOn, label: c.cameraOn ? "关摄像头" : "开摄像头") { c.toggleCamera() }
                    if c.cameraOn {
                        roundButton("arrow.triangle.2.circlepath.camera", on: false, label: "切换前后摄像头") { c.flipCamera() }
                    }
                    Button {
                        if c.ended { dismiss() } else { c.hangup() }
                    } label: {
                        Image(systemName: c.ended ? "xmark" : "phone.down.fill").font(.system(size: 24))
                            .frame(width: 62, height: 62).background(Color.red).foregroundColor(.white).clipShape(Circle())
                    }
                    .accessibilityLabel(c.ended ? "关闭" : "挂断")
                }
                .padding(.bottom, 24)
            }
            .foregroundColor(.white)
        }
        .onAppear { c.start(video: video) }   // no-op for a call that is already running
        // v4.0.17: only a hang-up ends the call; a view SwiftUI tears down by itself leaves it running (HomeChat shows it again)
        .onDisappear { if c.userEnded { c.finish() } }
        .onChange(of: scenePhase) { p in c.setBackgrounded(p == .background) }
        .onChange(of: c.ended) { e in if e && c.error.isEmpty { dismiss() } }
    }

    private func roundButton(_ sym: String, on: Bool, label: String, _ act: @escaping () -> Void) -> some View {
        Button(action: act) {
            Image(systemName: sym).font(.system(size: 22))
                .frame(width: 62, height: 62)
                .background(on ? Color.white : Color.white.opacity(0.16))
                .foregroundColor(on ? .black : .white)
                .clipShape(Circle())
        }
        .accessibilityLabel(label)
    }
}
