import SwiftUI
import AVFoundation
import UIKit

/// v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate) over /ws/live-translate:
///  - 同声传译（听译模式）：自动检测源语言 -> 实时流式双语字幕 + 原声克隆/预置音色语音同传（支持仅字幕模式 & 耳机无回声同传）
///  - 面对面双屏模式：上下分屏（蓝=我 / 橙=对方），支持上方 180° 倒置给对面看，一键切换发言方，支持术语表与保存到小秘聊天。

struct LiveTranslateLang: Identifiable, Hashable {
    let code: String
    let name: String
    let native: String
    var id: String { code }

    static let all: [LiveTranslateLang] = [
        .init(code: "zh-Hans", name: "中文", native: "简体中文"),
        .init(code: "en", name: "英语", native: "English"),
        .init(code: "ja", name: "日语", native: "日本語"),
        .init(code: "ko", name: "韩语", native: "한국어"),
        .init(code: "zh-Hant", name: "繁体中文", native: "繁體中文"),
        .init(code: "yue", name: "粤语", native: "粵語"),
        .init(code: "fr", name: "法语", native: "Français"),
        .init(code: "de", name: "德语", native: "Deutsch"),
        .init(code: "es", name: "西班牙语", native: "Español"),
        .init(code: "ru", name: "俄语", native: "Русский"),
        .init(code: "th", name: "泰语", native: "ไทย"),
        .init(code: "vi", name: "越南语", native: "Tiếng Việt"),
        .init(code: "ar", name: "阿拉伯语", native: "العربية"),
        .init(code: "pt", name: "葡萄牙语", native: "Português"),
        .init(code: "it", name: "意大利语", native: "Italiano"),
        .init(code: "id", name: "印尼语", native: "Bahasa Indonesia"),
        .init(code: "ms", name: "马来语", native: "Bahasa Melayu"),
        .init(code: "hi", name: "印地语", native: "हिन्दी"),
        .init(code: "tr", name: "土耳其语", native: "Türkçe"),
    ]

    static func migrate(_ code: String) -> String {
        switch code.lowercased() {
        case "zh-cn", "zh": return "zh-Hans"
        case "zh-tw", "zh-hk": return "zh-Hant"
        case "yue-hk": return "yue"
        default: return code
        }
    }

    static func label(_ code: String) -> String {
        all.first(where: { $0.code.lowercased() == code.lowercased() })?.name ?? code
    }
    static func nativeLabel(_ code: String) -> String {
        all.first(where: { $0.code.lowercased() == code.lowercased() })?.native ?? code
    }
}

struct TranslateTurn: Identifiable, Equatable {
    let id = UUID()
    let side: String      // "a" (me / simultaneous) | "b" (peer)
    let target: String
    var source: String
    var translation: String
}

final class LiveTranslateEngine: NSObject, ObservableObject {
    @Published var mode: String = "simultaneous"   // "simultaneous" | "face_to_face"
    @Published var targetLang: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.target") ?? "zh-Hans")
    @Published var myLang: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.myLang") ?? "zh-Hans")
    @Published var peerLang: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.peerLang") ?? "en")
    @Published var activeSide: String = "a"        // face_to_face: "a" = I speak myLang -> peerLang; "b" = peer speaks peerLang -> myLang
    @Published var voiceMode: String = UserDefaults.standard.string(forKey: "aiw.tr.voice") ?? "original"
    @Published var audioOut: Bool = true
    @Published var echoTarget: Bool = false
    @Published var glossary: String = UserDefaults.standard.string(forKey: "aiw.tr.glossary") ?? ""
    @Published var style: String = UserDefaults.standard.string(forKey: "aiw.tr.style") ?? ""

    @Published var running = false
    @Published var connecting = false
    @Published var switching = false
    @Published var muted = false
    @Published var talking = false
    @Published var headphones = false
    @Published var seconds = 0
    @Published var model = "gemini-4-live-translate"
    @Published var error = ""
    @Published var notice = ""

    @Published var turns: [TranslateTurn] = []
    @Published var liveSource = ""
    @Published var liveTranslation = ""
    @Published var liveSide = "a"
    @Published var micLevel: Float = 0
    @Published var chunksSent: Int = 0
    @Published var vpOn: Bool = true

    static let voiceOptions: [(String, String)] = [
        ("original", "原声克隆（推荐）"),
        ("Puck", "Puck（男声）"),
        ("Kore", "Kore（女声）"),
        ("Aoede", "Aoede（柔和）"),
        ("Zephyr", "Zephyr（清亮）"),
        ("Charon", "Charon（沉稳）"),
    ]

    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    private let outFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24000, channels: 1, interleaved: false)!
    private var task: URLSessionWebSocketTask?
    private let linkLock = NSLock()
    private var linkUp = false
    private let micLock = NSLock()
    private var isMuted = false
    private var gate = EchoGate()
    private var serverEchoGate = true
    private var playEndAt: TimeInterval = 0
    private var rsRate: Double = 0
    private var rsPos: Double = 0
    private var rsTail: [Float] = []
    private var acc = Data()
    private let playLock = NSLock()
    private var playGen = 0
    private var pendingBufs = 0
    private var clock: Timer?
    private var pinger: Timer?
    private var micCheckTimer: Timer?
    private var observers: [NSObjectProtocol] = []
    private var stopping = false
    private var lastServerError = ""
    private var tapGen = 0
    private var tapCount = 0
    private var audioStartedAt: TimeInterval = 0
    private var micStage = 0   // 0=normal with VP, 1=restarted with VP, 2=fallback without VP
    private var restartWork: DispatchWorkItem?

    override init() {
        super.init()
        refreshAudioRoute()
    }

    var effectiveTarget: String {
        if mode == "face_to_face" {
            return activeSide == "a" ? peerLang : myLang
        }
        return targetLang
    }

    func persistPrefs() {
        let d = UserDefaults.standard
        d.set(targetLang, forKey: "aiw.tr.target")
        d.set(myLang, forKey: "aiw.tr.myLang")
        d.set(peerLang, forKey: "aiw.tr.peerLang")
        d.set(voiceMode, forKey: "aiw.tr.voice")
        d.set(glossary, forKey: "aiw.tr.glossary")
        d.set(style, forKey: "aiw.tr.style")
    }

    func refreshAudioRoute() {
        let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
        let hp = outputs.contains {
            [.headphones, .bluetoothA2DP, .bluetoothHFP, .bluetoothLE, .usbAudio].contains($0.portType)
        }
        DispatchQueue.main.async {
            self.headphones = hp
            self.micLock.lock()
            self.gate.on = self.serverEchoGate && !hp
            self.micLock.unlock()
        }
    }

    func start() {
        guard !running && !connecting else { return }
        persistPrefs()
        stopping = false
        muted = false
        micLock.lock(); isMuted = false; tapCount = 0; micLock.unlock()
        chunksSent = 0
        micLevel = 0
        micStage = 0
        vpOn = true
        error = ""
        lastServerError = ""
        notice = ""
        connecting = true
        seconds = 0
        AiwDiag.log("翻译", "开始启动 mode=\(mode) target=\(effectiveTarget) voice=\(voiceMode)")
        KeepAlive.shared.enterCall()

        AVAudioSession.sharedInstance().requestRecordPermission { [weak self] ok in
            DispatchQueue.main.async {
                guard let self = self, !self.stopping else { return }
                guard ok else {
                    self.connecting = false
                    self.error = "没有麦克风权限，请在系统设置中允许 AIW 使用麦克风"
                    KeepAlive.shared.leaveCall()
                    return
                }
                Task { await self.checkStatusAndBegin() }
            }
        }
    }

    @MainActor
    private func checkStatusAndBegin() async {
        guard !stopping else { return }
        do {
            let st = try await API.shared.obj("GET", "/api/translate/status")
            guard !stopping else { return }
            if !st.b("enabled") {
                connecting = false
                error = st.s("message").isEmpty ? "实时翻译未配置 Gemini API Key" : st.s("message")
                KeepAlive.shared.leaveCall()
                return
            }
        } catch {
            guard !stopping else { return }
            let msg = error.localizedDescription
            connecting = false
            if msg.contains("404") || msg.contains("Not Found") {
                self.error = "服务器尚未更新到支持实时翻译的版本（/api/translate/status 返回 404），请先更新服务器容器"
            } else {
                self.error = "无法连接翻译服务：\(msg)"
            }
            KeepAlive.shared.leaveCall()
            return
        }
        beginSession()
    }

    private func beginSession() {
        guard let wsURL = API.shared.wsURL("/ws/live-translate") else {
            connecting = false
            error = "未配置服务器地址"
            KeepAlive.shared.leaveCall()
            return
        }
        do {
            try setupAudio()
        } catch {
            connecting = false
            self.error = "音频启动失败：\(error.localizedDescription)"
            KeepAlive.shared.leaveCall()
            return
        }

        let t = URLSession.shared.webSocketTask(with: wsURL)
        linkLock.lock(); task = t; linkUp = false; linkLock.unlock()
        t.resume()
        receive(t)
        let startMsg: [String: Any] = [
            "type": "start",
            "mode": mode,
            "target": effectiveTarget,
            "side": mode == "face_to_face" ? activeSide : "a",
            "voice": voiceMode,
            "echo_target": echoTarget,
            "audio_out": audioOut,
            "glossary": glossary,
            "style": style,
        ]
        sendRaw(t, startMsg)

        clock?.invalidate()
        clock = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            guard let self = self, self.running else { return }
            self.seconds += 1
        }
        pinger?.invalidate()
        pinger = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in
            self?.send(["type": "ping"])
        }
        micCheckTimer?.invalidate()
        micCheckTimer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] _ in
            self?.checkMicHealth()
        }
    }

    func stop() {
        stopping = true
        restartWork?.cancel(); restartWork = nil
        clock?.invalidate(); clock = nil
        pinger?.invalidate(); pinger = nil
        micCheckTimer?.invalidate(); micCheckTimer = nil
        for o in observers { NotificationCenter.default.removeObserver(o) }
        observers.removeAll()
        send(["type": "stop"])
        linkLock.lock()
        let t = task; task = nil; linkUp = false
        linkLock.unlock()
        t?.cancel(with: .normalClosure, reason: nil)
        stopAudio(deactivateSession: true)
        KeepAlive.shared.leaveCall()
        DispatchQueue.main.async {
            self.commitLiveIfNeeded()
            self.running = false
            self.connecting = false
            self.switching = false
            self.talking = false
            self.micLevel = 0
        }
    }

    func toggleMute() {
        muted.toggle()
        micLock.lock(); isMuted = muted; micLock.unlock()
        send(["type": "mute", "muted": muted])
    }

    func setMuted(_ v: Bool) {
        muted = v
        micLock.lock(); isMuted = v; micLock.unlock()
        send(["type": "mute", "muted": v])
    }

    func toggleAudioOut() {
        audioOut.toggle()
        if !audioOut { stopPlayback() }
        send(["type": "audio_out", "enabled": audioOut])
    }

    func applySettings() {
        persistPrefs()
        guard running else { return }
        switching = true
        stopPlayback()
        commitLiveIfNeeded()
        send([
            "type": "set_target",
            "target": effectiveTarget,
            "side": mode == "face_to_face" ? activeSide : "a",
            "voice": voiceMode,
            "echo_target": echoTarget,
            "glossary": glossary,
            "style": style,
            "audio_out": audioOut,
        ])
    }

    func switchFaceSide(_ side: String) {
        let s = side == "b" ? "b" : "a"
        let changed = (activeSide != s) || mode != "face_to_face"
        mode = "face_to_face"
        activeSide = s
        if !running && !connecting {
            start()
            return
        }
        if muted { setMuted(false) }
        if changed && running {
            applySettings()
        }
    }

    func swapFaceLanguages() {
        let tmp = myLang
        myLang = peerLang
        peerLang = tmp
        persistPrefs()
        if running && mode == "face_to_face" {
            applySettings()
        }
    }

    func clearHistory() {
        turns = []
        liveSource = ""
        liveTranslation = ""
        notice = ""
    }

    func saveToChat() {
        commitLiveIfNeeded()
        guard !turns.isEmpty else { notice = "还没有可保存的翻译内容"; return }
        let payload: [[String: Any]] = turns.map {
            ["side": $0.side, "target": $0.target, "source": $0.source, "translation": $0.translation]
        }
        if running {
            send(["type": "save", "items": payload])
        } else {
            // Save directly via chat send if translation already stopped
            let title = mode == "face_to_face" ? "🌐 面对面实时翻译记录" : "🌐 实时同声传译记录"
            let lines = turns.map { it -> String in
                let who = mode == "face_to_face" ? (it.side == "a" ? "【我】" : "【对方】") : ""
                var p: [String] = []
                if !it.source.isEmpty { p.append("\(who)原文：\(it.source)") }
                if !it.translation.isEmpty { p.append("\(who)译文：\(it.translation)") }
                return p.joined(separator: "\n")
            }.joined(separator: "\n\n")
            UIPasteboard.general.string = "\(title)\n\n\(lines)"
            notice = "会话已结束，双语记录已复制到剪贴板"
        }
    }

    // MARK: - Audio Engine (16kHz PCM16 in, 24kHz PCM16 out, system AEC + EchoGate + config-change auto-recovery)
    private func setupAudio(voiceProcessing: Bool = true) throws {
        stopAudio(deactivateSession: false)
        let s = AVAudioSession.sharedInstance()
        try s.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP])
        try s.setPreferredSampleRate(16000)
        try s.setPreferredIOBufferDuration(0.02)
        try s.setActive(true)
        refreshAudioRoute()

        let input = engine.inputNode
        var vpEnabled = false
        if voiceProcessing {
            do { try input.setVoiceProcessingEnabled(true); vpEnabled = true }
            catch { AiwDiag.log("翻译", "开启回声消除(VP)失败，降级关闭：\(error.localizedDescription)") }
        } else {
            try? input.setVoiceProcessingEnabled(false)
        }
        DispatchQueue.main.async { self.vpOn = vpEnabled }

        if !engine.attachedNodes.contains(player) { engine.attach(player) }
        engine.connect(player, to: engine.mainMixerNode, format: outFormat)

        let hwFmt = input.outputFormat(forBus: 0)
        rsRate = hwFmt.sampleRate > 0 ? hwFmt.sampleRate : 48000
        rsPos = 0
        rsTail = []
        acc.removeAll(keepingCapacity: true)

        micLock.lock()
        tapGen += 1
        let gen = tapGen
        tapCount = 0
        audioStartedAt = ProcessInfo.processInfo.systemUptime
        micLock.unlock()

        input.removeTap(onBus: 0)
        // Passing nil format lets AVAudioEngine pick the active hardware format even after VP reconfiguration
        input.installTap(onBus: 0, bufferSize: 1024, format: nil) { [weak self] buf, _ in
            self?.onMicBuffer(buf, gen: gen)
        }
        engine.prepare()
        try engine.start()
        player.play()
        AiwDiag.log("翻译", "音频引擎已启动 vp=\(vpEnabled) rate=\(Int(hwFmt.sampleRate)) ch=\(hwFmt.channelCount)")

        if observers.isEmpty {
            let nc = NotificationCenter.default
            observers.append(nc.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] _ in
                guard let self = self, !self.stopping else { return }
                self.refreshAudioRoute()
                if (self.running || self.connecting) && !self.engine.isRunning {
                    self.scheduleAudioRestart("routeChange", voiceProcessing: self.vpOn)
                }
            })
            // Critical on iOS: setVoiceProcessingEnabled(true) often triggers AVAudioEngineConfigurationChange right after start()
            // and stops AVAudioEngine silently unless we observe and restart it!
            observers.append(nc.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
                guard let self = self, !self.stopping, (self.running || self.connecting) else { return }
                self.scheduleAudioRestart("configChange", voiceProcessing: self.vpOn)
            })
            observers.append(nc.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] n in
                guard let self = self,
                      let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                      let kind = AVAudioSession.InterruptionType(rawValue: raw) else { return }
                if kind == .began {
                    self.engine.pause()
                    AiwDiag.log("翻译", "音频被打断，暂停采集")
                } else if kind == .ended && (self.running || self.connecting) && !self.stopping {
                    self.scheduleAudioRestart("interruptionEnded", voiceProcessing: self.vpOn)
                }
            })
        }
    }

    private func scheduleAudioRestart(_ why: String, voiceProcessing: Bool) {
        restartWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self = self, !self.stopping, (self.running || self.connecting) else { return }
            if why == "configChange" && self.engine.isRunning {
                // Already running after our own start — check if taps are arriving; no restart needed
                return
            }
            AiwDiag.log("翻译", "自动重启音频引擎（\(why)，vp=\(voiceProcessing)）")
            do {
                try self.setupAudio(voiceProcessing: voiceProcessing)
            } catch {
                AiwDiag.log("翻译", "重启音频引擎失败：\(error.localizedDescription)")
            }
        }
        restartWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35, execute: w)
    }

    private func checkMicHealth() {
        guard running && !stopping && !muted else { return }
        micLock.lock()
        let taps = tapCount
        let elapsed = ProcessInfo.processInfo.systemUptime - audioStartedAt
        micLock.unlock()
        if !engine.isRunning {
            scheduleAudioRestart("engineStopped", voiceProcessing: vpOn)
            return
        }
        guard taps == 0 && elapsed >= 3.5 else { return }
        if micStage == 0 {
            micStage = 1
            AiwDiag.log("翻译", "3.5 秒未收到麦克风回调，重启音频引擎（保持 AEC）")
            scheduleAudioRestart("noTap_stage1", voiceProcessing: true)
        } else if micStage == 1 {
            micStage = 2
            AiwDiag.log("翻译", "仍未收到麦克风回调，关闭 AEC 重试")
            scheduleAudioRestart("noTap_stage2_noVP", voiceProcessing: false)
        }
    }

    private func stopAudio(deactivateSession: Bool) {
        stopPlayback()
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        if deactivateSession {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func extractMono(_ buf: AVAudioPCMBuffer, frames: Int, chans: Int) -> [Float] {
        let inter = buf.format.isInterleaved
        let stride = inter ? chans : 1
        var fallback = [Float](repeating: 0, count: frames)
        for c in 0..<chans {
            var ch = [Float](repeating: 0, count: frames)
            if let f = buf.floatChannelData {
                let p = inter ? f[0] + c : f[c]
                for i in 0..<frames { ch[i] = p[i * stride] }
            } else if let q = buf.int16ChannelData {
                let p = inter ? q[0] + c : q[c]
                for i in 0..<frames { ch[i] = Float(p[i * stride]) / 32768.0 }
            } else if let q = buf.int32ChannelData {
                let p = inter ? q[0] + c : q[c]
                for i in 0..<frames { ch[i] = Float(p[i * stride]) / 2147483648.0 }
            } else {
                return fallback
            }
            if ch.contains(where: { $0 != 0 }) { return ch }
            if c == 0 { fallback = ch }
        }
        return fallback
    }

    private func onMicBuffer(_ buf: AVAudioPCMBuffer, gen: Int) {
        let frames = Int(buf.frameLength)
        let chans = Int(buf.format.channelCount)
        let rate = buf.format.sampleRate
        guard frames > 0, chans > 0, rate > 0 else { return }

        micLock.lock()
        guard gen == tapGen else { micLock.unlock(); return }
        tapCount += 1
        let mutedNow = isMuted
        micLock.unlock()
        if mutedNow { return }

        let mono = extractMono(buf, frames: frames, chans: chans)
        if abs(rate - rsRate) > 1 {
            rsRate = rate; rsPos = 0; rsTail = []
        }

        let step = rate / 16000.0
        let src = rsTail + mono
        var out: [Int16] = []
        out.reserveCapacity(Int(Double(src.count) / step) + 1)
        var pos = rsPos
        while pos + 1 < Double(src.count) {
            let idx = Int(pos)
            let frac = Float(pos - Double(idx))
            var v = src[idx] + (src[idx + 1] - src[idx]) * frac
            if v.isNaN { v = 0 }
            let clamped = max(-1.0, min(1.0, v))
            out.append(Int16(clamped < 0 ? clamped * 32768.0 : clamped * 32767.0))
            pos += step
        }
        let consumed = min(src.count, Int(pos))
        rsTail = Array(src[consumed...])
        rsPos = pos - Double(consumed)

        guard !out.isEmpty else { return }
        out.withUnsafeBytes { acc.append(contentsOf: $0) }
        let chunkBytes = 640 * 2   // 40 ms @ 16 kHz mono Int16
        while acc.count >= chunkBytes {
            let slice = acc.prefix(chunkBytes)
            acc.removeFirst(chunkBytes)
            let samples: [Int16] = slice.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
            let rms = EchoGate.rms(samples)
            let now = Date().timeIntervalSince1970
            micLock.lock()
            let playing = now < playEndAt + 0.3
            let chunks = gate.feed(samples, playing: playing)
            micLock.unlock()
            for c in chunks {
                let data = c.withUnsafeBytes { Data($0) }
                send(["type": "audio", "data": data.base64EncodedString()])
                DispatchQueue.main.async {
                    self.chunksSent += 1
                    self.micLevel = min(1.0, rms * 6.0)
                }
            }
        }
    }

    private func playPCM24k(_ b64: String) {
        guard audioOut, let data = Data(base64Encoded: b64), data.count >= 2 else { return }
        let count = data.count / 2
        guard let buf = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: AVAudioFrameCount(count)),
              let dst = buf.floatChannelData?[0] else { return }
        buf.frameLength = AVAudioFrameCount(count)
        data.withUnsafeBytes { raw in
            let p = raw.bindMemory(to: Int16.self)
            for i in 0..<count { dst[i] = Float(p[i]) / 32768.0 }
        }
        let dur = Double(count) / 24000.0
        micLock.lock()
        let now = Date().timeIntervalSince1970
        playEndAt = max(playEndAt, now) + dur
        micLock.unlock()

        playLock.lock()
        let g = playGen
        pendingBufs += 1
        playLock.unlock()

        if !engine.isRunning { try? engine.start() }
        if !player.isPlaying { player.play() }
        DispatchQueue.main.async { self.talking = true }
        player.scheduleBuffer(buf, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            guard let self = self else { return }
            self.playLock.lock()
            if g == self.playGen {
                self.pendingBufs = max(0, self.pendingBufs - 1)
                let still = self.pendingBufs > 0
                self.playLock.unlock()
                if !still { DispatchQueue.main.async { self.talking = false } }
            } else {
                self.playLock.unlock()
            }
        }
    }

    private func stopPlayback() {
        playLock.lock()
        playGen += 1
        pendingBufs = 0
        playLock.unlock()
        micLock.lock()
        playEndAt = 0
        micLock.unlock()
        player.stop()
        if engine.isRunning { player.play() }
        DispatchQueue.main.async { self.talking = false }
    }

    // MARK: - WebSocket
    private func send(_ obj: [String: Any]) {
        linkLock.lock()
        let t = linkUp ? task : nil
        linkLock.unlock()
        guard let t = t else { return }
        sendRaw(t, obj)
    }

    private func sendRaw(_ t: URLSessionWebSocketTask, _ obj: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj),
              let s = String(data: d, encoding: .utf8) else { return }
        t.send(.string(s)) { _ in }
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] res in
            guard let self = self else { return }
            switch res {
            case .success(let msg):
                var data: Data?
                if case .string(let s) = msg { data = s.data(using: .utf8) }
                if case .data(let d) = msg { data = d }
                var endedNow = false
                if let d = data, let obj = try? JSONSerialization.jsonObject(with: d) as? JSON {
                    endedNow = (obj.s("type") == "ended")
                    self.handle(obj, from: t)
                }
                if !endedNow && !self.stopping { self.receive(t) }
            case .failure(let err):
                self.linkLock.lock()
                let isCurrent = (self.task === t)
                self.linkLock.unlock()
                guard isCurrent && !self.stopping else { return }
                DispatchQueue.main.async {
                    // Never overwrite a real server error (e.g. Gemini rejection) with POSIX "Socket is not connected"
                    if self.error.isEmpty {
                        self.error = self.lastServerError.isEmpty ? "翻译连接已断开：\(err.localizedDescription)" : self.lastServerError
                    }
                    self.stop()
                }
            }
        }
    }

    private func handle(_ m: JSON, from t: URLSessionWebSocketTask) {
        switch m.s("type") {
        case "ready":
            linkLock.lock()
            if task === t { linkUp = true }
            linkLock.unlock()
            serverEchoGate = m.b("echo_gate")
            refreshAudioRoute()
            DispatchQueue.main.async {
                self.model = m.s("model").isEmpty ? "gemini-4-live-translate" : m.s("model")
                self.connecting = false
                self.running = true
                self.switching = false
                self.error = ""
            }
        case "switched":
            DispatchQueue.main.async {
                self.switching = false
                self.error = ""
            }
        case "audio":
            playPCM24k(m.s("data"))
        case "speech_started":
            stopPlayback()
        case "source":
            let txt = m.s("text")
            let side = m.s("side").isEmpty ? activeSide : m.s("side")
            DispatchQueue.main.async {
                self.liveSide = side
                self.liveSource = txt
            }
        case "translation":
            let txt = m.s("text")
            let side = m.s("side").isEmpty ? activeSide : m.s("side")
            DispatchQueue.main.async {
                self.liveSide = side
                self.liveTranslation = txt
            }
        case "turn_complete":
            DispatchQueue.main.async { self.commitLiveIfNeeded() }
        case "saved":
            let cnt = Int(m.d("count"))
            DispatchQueue.main.async {
                self.notice = cnt > 0 ? "已保存 \(cnt) 条双语记录到小秘聊天" : "没有可保存的翻译内容"
            }
        case "diag_warn":
            let code = m.s("code")
            let msg = m.s("message")
            AiwDiag.log("翻译", "服务器警告(\(code))：\(msg)")
            if code == "no_mic" {
                DispatchQueue.main.async {
                    self.scheduleAudioRestart("server_no_mic", voiceProcessing: self.micStage < 1)
                }
            }
        case "error":
            let msg = m.s("message")
            AiwDiag.log("翻译", "服务器错误：\(msg)")
            DispatchQueue.main.async {
                self.switching = false
                if !msg.isEmpty {
                    self.lastServerError = msg
                    self.error = msg
                }
            }
        case "ended":
            DispatchQueue.main.async {
                if self.error.isEmpty && !self.lastServerError.isEmpty {
                    self.error = self.lastServerError
                }
                if !self.stopping { self.stop() }
            }
        default:
            break
        }
    }

    private func commitLiveIfNeeded() {
        let src = liveSource.trimmingCharacters(in: .whitespacesAndNewlines)
        let tr = liveTranslation.trimmingCharacters(in: .whitespacesAndNewlines)
        if !src.isEmpty || !tr.isEmpty {
            turns.append(TranslateTurn(side: liveSide, target: effectiveTarget, source: src, translation: tr))
        }
        liveSource = ""
        liveTranslation = ""
    }
}

struct LiveTranslateView: View {
    @Environment(\.dismiss) private var dismiss
    @StateObject private var eng = LiveTranslateEngine()
    @State private var flipTop = false
    @State private var showGlossary = false
    @State private var showLogs = false

    init(initialMode: String = "simultaneous", initialTarget: String? = nil) {
        _eng = StateObject(wrappedValue: {
            let e = LiveTranslateEngine()
            if initialMode == "face_to_face" || initialMode == "f2f" { e.mode = "face_to_face" }
            if let t = initialTarget, !t.isEmpty { e.targetLang = t }
            return e
        }())
    }

    private var clockText: String {
        String(format: "%02d:%02d", eng.seconds / 60, eng.seconds % 60)
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                // Top mode segmented control + status strip
                VStack(spacing: 8) {
                    Picker("模式", selection: Binding(get: { eng.mode }, set: { newMode in
                        eng.mode = newMode
                        if newMode == "simultaneous" && eng.muted { eng.setMuted(false) }
                        if eng.running { eng.applySettings() }
                    })) {
                        Text("同声传译（听译）").tag("simultaneous")
                        Text("面对面双屏").tag("face_to_face")
                    }
                    .pickerStyle(.segmented)
                    .padding(.horizontal)

                    if eng.headphones {
                        HStack(spacing: 6) {
                            Image(systemName: "airpodspro")
                            Text("耳机同传中 · 无回声低延迟")
                        }
                        .font(.caption.weight(.medium))
                        .foregroundColor(.green)
                        .padding(.horizontal, 10).padding(.vertical, 4)
                        .background(Color.green.opacity(0.12))
                        .clipShape(Capsule())
                    }
                    if !eng.error.isEmpty {
                        Text(eng.error)
                            .font(.caption)
                            .foregroundColor(.white)
                            .padding(.horizontal, 12).padding(.vertical, 6)
                            .frame(maxWidth: .infinity)
                            .background(Color.red.opacity(0.85))
                            .cornerRadius(8)
                            .padding(.horizontal)
                    }
                    if !eng.notice.isEmpty {
                        Text(eng.notice)
                            .font(.caption)
                            .foregroundColor(.green)
                            .padding(.horizontal)
                    }
                }
                .padding(.top, 6)
                .padding(.bottom, 8)

                if eng.mode == "simultaneous" {
                    simultaneousBody
                } else {
                    faceToFaceBody
                }
            }
            .navigationTitle("实时翻译")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .navigationBarLeading) {
                    Button { eng.stop(); dismiss() } label: {
                        Image(systemName: "xmark").font(.system(size: 16, weight: .semibold))
                    }
                }
                ToolbarItemGroup(placement: .navigationBarTrailing) {
                    if eng.running {
                        Text(clockText).font(.caption.monospacedDigit()).foregroundColor(.secondary)
                    }
                    Button { showLogs = true } label: { Image(systemName: "doc.text.magnifyingglass") }
                        .accessibilityLabel("排查日志")
                    Button { showGlossary = true } label: { Image(systemName: "character.book.closed") }
                        .accessibilityLabel("术语表与风格")
                    Button { eng.saveToChat() } label: { Image(systemName: "square.and.arrow.down") }
                        .disabled(eng.turns.isEmpty && eng.liveTranslation.isEmpty)
                        .accessibilityLabel("保存到聊天")
                }
            }
            .sheet(isPresented: $showGlossary) {
                GlossarySheet(eng: eng)
            }
            .sheet(isPresented: $showLogs) {
                TranslateLogsSheet(eng: eng)
            }
            .onDisappear {
                eng.stop()
            }
        }
    }

    // MARK: - Mode 1: Simultaneous Translation (同声传译 / 听译)
    private var simultaneousBody: some View {
        VStack(spacing: 0) {
            // Controls row: Target language, Voice mode, Audio/Caption toggle
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    Menu {
                        ForEach(LiveTranslateLang.all) { lang in
                            Button {
                                eng.targetLang = lang.code
                                eng.applySettings()
                            } label: {
                                if eng.targetLang == lang.code {
                                    Label("\(lang.name)（\(lang.native)）", systemImage: "checkmark")
                                } else {
                                    Text("\(lang.name)（\(lang.native)）")
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Text("自动 → \(LiveTranslateLang.label(eng.targetLang))")
                            Image(systemName: "chevron.down").font(.caption2)
                        }
                        .font(.subheadline.weight(.semibold))
                        .padding(.horizontal, 12).padding(.vertical, 7)
                        .background(amber.opacity(0.16))
                        .foregroundColor(amber)
                        .clipShape(Capsule())
                    }

                    Menu {
                        ForEach(LiveTranslateEngine.voiceOptions, id: \.0) { opt in
                            Button {
                                eng.voiceMode = opt.0
                                eng.applySettings()
                            } label: {
                                if eng.voiceMode == opt.0 {
                                    Label(opt.1, systemImage: "checkmark")
                                } else {
                                    Text(opt.1)
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: eng.voiceMode == "original" ? "waveform.badge.magnifyingglass" : "speaker.wave.2")
                            Text(eng.voiceMode == "original" ? "原声克隆" : eng.voiceMode)
                        }
                        .font(.caption.weight(.medium))
                        .padding(.horizontal, 10).padding(.vertical, 7)
                        .background(Color.secondary.opacity(0.14))
                        .foregroundColor(.primary)
                        .clipShape(Capsule())
                    }

                    Button {
                        eng.toggleAudioOut()
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: eng.audioOut ? "speaker.wave.2.fill" : "captions.bubble.fill")
                            Text(eng.audioOut ? "语音+字幕" : "仅字幕")
                        }
                        .font(.caption.weight(.medium))
                        .padding(.horizontal, 10).padding(.vertical, 7)
                        .background(eng.audioOut ? Color.blue.opacity(0.14) : Color.secondary.opacity(0.14))
                        .foregroundColor(eng.audioOut ? .blue : .secondary)
                        .clipShape(Capsule())
                    }
                }
                .padding(.horizontal)
                .padding(.vertical, 6)
            }

            Divider()

            if eng.running {
                HStack(spacing: 8) {
                    Circle()
                        .fill(eng.chunksSent > 0 ? Color.green : Color.orange)
                        .frame(width: 7, height: 7)
                    GeometryReader { g in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.secondary.opacity(0.18))
                            Capsule().fill(amber)
                                .frame(width: max(4, g.size.width * CGFloat(eng.micLevel)))
                        }
                    }
                    .frame(width: 48, height: 6)
                    Text(eng.chunksSent > 0
                         ? "收音中 · 已发 \(eng.chunksSent) 包 · \(eng.vpOn ? "AEC开" : "AEC关")"
                         : "正在初始化麦克风…")
                        .font(.caption2.monospacedDigit())
                        .foregroundColor(eng.chunksSent > 0 ? .secondary : .orange)
                    Spacer()
                    Button("日志") { showLogs = true }
                        .font(.caption2.weight(.semibold))
                        .foregroundColor(amber)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 5)
                .background(Color(.secondarySystemBackground))
            }

            // Scrolling bilingual stream
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 12) {
                        if eng.turns.isEmpty && eng.liveSource.isEmpty && eng.liveTranslation.isEmpty {
                            VStack(spacing: 10) {
                                Image(systemName: "globe")
                                    .font(.system(size: 42))
                                    .foregroundColor(amber.opacity(0.7))
                                Text(eng.running
                                     ? "正在聆听，请说非\(LiveTranslateLang.label(eng.targetLang))或播放外语声音…"
                                     : "点击下方按钮开始 Gemini 4 Live 实时同传")
                                    .font(.subheadline)
                                    .foregroundColor(.secondary)
                                Text(eng.running
                                     ? "当前目标语言为「\(LiveTranslateLang.label(eng.targetLang))」（说目标语言本身时默认不复述；想测中译英可点上方切到「英语」）"
                                     : "默认启用原声克隆（保留说话人音色与语速），首句延迟 < 2 秒")
                                    .font(.caption)
                                    .foregroundColor(.secondary)
                                    .multilineTextAlignment(.center)
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.top, 70)
                        }

                        ForEach(eng.turns) { t in
                            bilingualCard(source: t.source, translation: t.translation, live: false)
                        }

                        if !eng.liveSource.isEmpty || !eng.liveTranslation.isEmpty {
                            bilingualCard(source: eng.liveSource, translation: eng.liveTranslation, live: true)
                                .id("live-bottom")
                        } else {
                            Color.clear.frame(height: 1).id("live-bottom")
                        }
                    }
                    .padding()
                }
                .onChange(of: eng.turns.count) { _ in withAnimation { proxy.scrollTo("live-bottom", anchor: .bottom) } }
                .onChange(of: eng.liveTranslation) { _ in proxy.scrollTo("live-bottom", anchor: .bottom) }
            }

            Divider()

            // Bottom transport bar
            HStack(spacing: 20) {
                Button {
                    eng.clearHistory()
                } label: {
                    VStack(spacing: 3) {
                        Image(systemName: "trash").font(.title3)
                        Text("清空").font(.caption2)
                    }
                    .foregroundColor(.secondary)
                    .frame(width: 56)
                }
                .disabled(eng.turns.isEmpty && eng.liveTranslation.isEmpty)

                Button {
                    if eng.running || eng.connecting { eng.stop() } else { eng.start() }
                } label: {
                    HStack(spacing: 8) {
                        if eng.connecting || eng.switching {
                            ProgressView().tint(.white)
                        } else {
                            Image(systemName: eng.running ? "stop.fill" : "mic.fill")
                        }
                        Text(eng.connecting ? "连接中…" : eng.switching ? "切换语言…" : eng.running ? "停止翻译" : "开始同声传译")
                            .font(.headline)
                    }
                    .foregroundColor(.white)
                    .padding(.horizontal, 28).padding(.vertical, 14)
                    .background(eng.running ? Color.red : amber)
                    .clipShape(Capsule())
                }

                Button {
                    eng.toggleMute()
                } label: {
                    VStack(spacing: 3) {
                        Image(systemName: eng.muted ? "mic.slash.fill" : "mic.fill").font(.title3)
                        Text(eng.muted ? "已静音" : "静音").font(.caption2)
                    }
                    .foregroundColor(eng.muted ? .orange : .secondary)
                    .frame(width: 56)
                }
                .disabled(!eng.running)
            }
            .padding(.vertical, 14)
            .background(Color(.systemGroupedBackground))
        }
    }

    private func bilingualCard(source: String, translation: String, live: Bool) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            if !source.isEmpty {
                Text(source)
                    .font(.subheadline)
                    .foregroundColor(.secondary)
                    .textSelection(.enabled)
            }
            if !translation.isEmpty {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    if live {
                        Circle().fill(amber).frame(width: 7, height: 7)
                    }
                    Text(translation)
                        .font(.title3.weight(.semibold))
                        .foregroundColor(.primary)
                        .textSelection(.enabled)
                }
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(live ? amber.opacity(0.08) : Color(.secondarySystemBackground))
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    // MARK: - Mode 2: Face-to-Face Split Screen (面对面双屏，支持上方 180° 翻转)
    private var faceToFaceBody: some View {
        VStack(spacing: 0) {
            // Top half: Peer's side (orange), optionally rotated 180° for the person across the table
            facePane(
                side: "b",
                langCode: eng.peerLang,
                targetCode: eng.myLang,
                accent: Color(red: 0.91, green: 0.46, blue: 0.12),
                titlePrefix: "对方",
                onPickLang: { code in eng.peerLang = code; eng.applySettings() }
            )
            .rotationEffect(.degrees(flipTop ? 180 : 0))

            // Center control strip
            HStack(spacing: 12) {
                Button {
                    flipTop.toggle()
                } label: {
                    Label(flipTop ? "已翻转 180°" : "翻转对方屏", systemImage: "arrow.up.arrow.down.circle")
                        .font(.caption.weight(.semibold))
                        .padding(.horizontal, 10).padding(.vertical, 6)
                        .background(flipTop ? amber.opacity(0.2) : Color.secondary.opacity(0.14))
                        .foregroundColor(flipTop ? amber : .primary)
                        .clipShape(Capsule())
                }

                Button {
                    eng.swapFaceLanguages()
                } label: {
                    HStack(spacing: 4) {
                        Text(LiveTranslateLang.label(eng.myLang))
                        Image(systemName: "arrow.left.arrow.right")
                        Text(LiveTranslateLang.label(eng.peerLang))
                    }
                    .font(.caption.weight(.semibold))
                    .padding(.horizontal, 10).padding(.vertical, 6)
                    .background(Color.secondary.opacity(0.14))
                    .clipShape(Capsule())
                }

                Spacer()

                Button {
                    eng.toggleAudioOut()
                } label: {
                    Image(systemName: eng.audioOut ? "speaker.wave.2.fill" : "speaker.slash.fill")
                        .font(.subheadline)
                        .foregroundColor(eng.audioOut ? .blue : .secondary)
                }

                if eng.running {
                    Button { eng.stop() } label: {
                        Text("结束")
                            .font(.caption.weight(.bold))
                            .foregroundColor(.white)
                            .padding(.horizontal, 10).padding(.vertical, 6)
                            .background(Color.red)
                            .clipShape(Capsule())
                    }
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(Color(.systemGroupedBackground))

            // Bottom half: My side (blue)
            facePane(
                side: "a",
                langCode: eng.myLang,
                targetCode: eng.peerLang,
                accent: Color(red: 0.14, green: 0.49, blue: 0.96),
                titlePrefix: "我",
                onPickLang: { code in eng.myLang = code; eng.applySettings() }
            )
        }
    }

    private func facePane(side: String, langCode: String, targetCode: String, accent: Color,
                          titlePrefix: String, onPickLang: @escaping (String) -> Void) -> some View {
        let isSpeaking = eng.running && !eng.muted && eng.activeSide == side
        // What this person reads: translations produced by the OTHER side (into langCode) + their own spoken text
        let otherSide = side == "a" ? "b" : "a"
        let latestForMe: (String, String) = {
            if eng.liveSide == otherSide && (!eng.liveTranslation.isEmpty || !eng.liveSource.isEmpty) {
                return (eng.liveTranslation, eng.liveSource)
            }
            if eng.liveSide == side && !eng.liveSource.isEmpty {
                return (eng.liveSource, eng.liveTranslation)
            }
            if let last = eng.turns.last {
                if last.side == otherSide { return (last.translation, last.source) }
                return (last.source, last.translation)
            }
            return ("", "")
        }()

        return VStack(spacing: 8) {
            HStack {
                Menu {
                    ForEach(LiveTranslateLang.all) { lang in
                        Button { onPickLang(lang.code) } label: {
                            Text("\(lang.name)（\(lang.native)）")
                        }
                    }
                } label: {
                    HStack(spacing: 4) {
                        Circle().fill(accent).frame(width: 8, height: 8)
                        Text("\(titlePrefix) · \(LiveTranslateLang.nativeLabel(langCode))")
                        Image(systemName: "chevron.down").font(.caption2)
                    }
                    .font(.subheadline.weight(.semibold))
                    .foregroundColor(accent)
                }
                Spacer()
                if isSpeaking {
                    Text(eng.switching ? "切换中…" : "正在聆听…")
                        .font(.caption.weight(.semibold))
                        .foregroundColor(accent)
                }
            }
            .padding(.horizontal, 14)
            .padding(.top, 10)

            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    if latestForMe.0.isEmpty && latestForMe.1.isEmpty {
                        Text("点击下方按钮说\(LiveTranslateLang.label(langCode))，自动实时译成\(LiveTranslateLang.label(targetCode))")
                            .font(.subheadline)
                            .foregroundColor(.secondary)
                            .padding(.top, 16)
                    } else {
                        if !latestForMe.0.isEmpty {
                            Text(latestForMe.0)
                                .font(.title2.weight(.bold))
                                .foregroundColor(.primary)
                                .textSelection(.enabled)
                        }
                        if !latestForMe.1.isEmpty {
                            Text(latestForMe.1)
                                .font(.subheadline)
                                .foregroundColor(.secondary)
                                .textSelection(.enabled)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 16)
            }

            Button {
                if isSpeaking {
                    eng.setMuted(true)
                } else {
                    eng.switchFaceSide(side)
                }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: isSpeaking ? "waveform" : "mic.fill")
                    Text(isSpeaking
                         ? "正在说\(LiveTranslateLang.label(langCode))（点此暂停）"
                         : "说\(LiveTranslateLang.label(langCode)) → 译\(LiveTranslateLang.label(targetCode))")
                        .font(.subheadline.weight(.semibold))
                }
                .foregroundColor(.white)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 12)
                .background(isSpeaking ? accent : accent.opacity(0.85))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            .padding(.horizontal, 14)
            .padding(.bottom, 12)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(accent.opacity(isSpeaking ? 0.10 : 0.04))
    }
}

private struct GlossarySheet: View {
    @ObservedObject var eng: LiveTranslateEngine
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationStack {
            Form {
                Section(header: Text("翻译风格").textCase(nil),
                        footer: Text("可选：指定口语/商务/专业领域风格，Gemini 4 Live Translate 会在保持低延迟的前提下遵循此风格。")) {
                    TextField("例如：自然口语 / 商务正式 / 医疗会议同传", text: $eng.style)
                }
                Section(header: Text("专有名词 / 术语表").textCase(nil),
                        footer: Text("输入人名、公司名或专业术语（如「Aiw、球球、InstaBox」），避免被误译。")) {
                    TextEditor(text: $eng.glossary)
                        .frame(minHeight: 110)
                }
                Section(header: Text("高级选项").textCase(nil),
                        footer: Text("默认关闭：如果对方说的本身就是目标语言，不重复播报。")) {
                    Toggle("源语言与目标语言相同时仍复述", isOn: $eng.echoTarget)
                }
            }
            .navigationTitle("术语表与风格")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("应用") {
                        eng.applySettings()
                        dismiss()
                    }
                }
            }
        }
    }
}

private struct TranslateLogsSheet: View {
    @ObservedObject var eng: LiveTranslateEngine
    @Environment(\.dismiss) private var dismiss
    @State private var localLines: [String] = []
    @State private var serverSessions: [JSON] = []
    @State private var serverErr = ""
    @State private var copied = false

    private func reload() async {
        localLines = AiwDiag.lines("翻译", last: 80)
        do {
            let r = try await API.shared.obj("GET", "/api/translate/logs")
            serverSessions = r.a("sessions")
            serverErr = ""
        } catch {
            serverErr = "读取服务器翻译日志失败：\(error.localizedDescription)"
        }
    }

    private func combinedText() -> String {
        var out: [String] = [
            "=== iPhone 状态 ===",
            "mode=\(eng.mode) target=\(eng.effectiveTarget) voice=\(eng.voiceMode) running=\(eng.running) chunksSent=\(eng.chunksSent) vpOn=\(eng.vpOn) hp=\(eng.headphones)",
            "",
            "=== iPhone 翻译日志 ===",
        ]
        out.append(contentsOf: localLines.isEmpty ? ["（暂无）"] : localLines)
        out.append("")
        out.append("=== 服务器最近翻译会话 ===")
        for s in serverSessions.prefix(5) {
            out.append("[\(s.s("id"))] mode=\(s.s("mode")) target=\(s.s("target")) voice=\(s.s("voice")) counts=\(s.o("counts")) err=\(s.s("last_error"))")
            for ev in (s["events"] as? [String]) ?? [] {
                out.append("  " + ev)
            }
        }
        return out.joined(separator: "\n")
    }

    var body: some View {
        NavigationStack {
            List {
                Section(header: Text("本机实时状态").textCase(nil)) {
                    Text("模式：\(eng.mode) · 目标：\(eng.effectiveTarget) · 音色：\(eng.voiceMode)")
                        .font(.caption.monospaced())
                    Text("已发音频包：\(eng.chunksSent) · 回声消除(AEC)：\(eng.vpOn ? "开" : "关") · 耳机：\(eng.headphones ? "是" : "否")")
                        .font(.caption.monospaced())
                    Button(copied ? "已复制全部日志" : "一键复制全部日志") {
                        UIPasteboard.general.string = combinedText()
                        copied = true
                    }
                }
                Section(header: Text("iPhone 本机翻译日志").textCase(nil)) {
                    if localLines.isEmpty {
                        Text("暂无本机日志").foregroundColor(.secondary).font(.caption)
                    } else {
                        ForEach(Array(localLines.reversed().enumerated()), id: \.offset) { _, ln in
                            Text(ln).font(.caption2.monospaced()).textSelection(.enabled)
                        }
                    }
                }
                Section(header: Text("服务器实时翻译日志（/api/translate/logs）").textCase(nil),
                        footer: Text("也可在服务器终端执行：docker logs aiw-api 2>&1 | grep aiw.translate")) {
                    if !serverErr.isEmpty {
                        Text(serverErr).font(.caption).foregroundColor(.orange)
                    }
                    if serverSessions.isEmpty && serverErr.isEmpty {
                        Text("服务器暂无翻译会话记录").foregroundColor(.secondary).font(.caption)
                    }
                    ForEach(Array(serverSessions.prefix(5).enumerated()), id: \.offset) { _, s in
                        VStack(alignment: .leading, spacing: 4) {
                            Text("[\(s.s("id"))] \(s.s("mode")) → \(s.s("target")) (\(s.s("voice")))")
                                .font(.caption.bold())
                            let c = s.o("counts")
                            Text("收音包 \(Int(c.d("audio_in"))) · 上游消息 \(Int(c.d("up_msgs"))) · 译文音频 \(Int(c.d("audio_out"))) · 轮次 \(Int(c.d("turns")))")
                                .font(.caption2.monospaced()).foregroundColor(.secondary)
                            if !s.s("last_error").isEmpty {
                                Text("错误：\(s.s("last_error"))").font(.caption2).foregroundColor(.red)
                            }
                            ForEach(Array((((s["events"] as? [String]) ?? []).suffix(25)).enumerated()), id: \.offset) { _, ev in
                                Text(ev).font(.caption2.monospaced()).foregroundColor(.secondary).textSelection(.enabled)
                            }
                        }
                        .padding(.vertical, 2)
                    }
                }
            }
            .navigationTitle("翻译排查日志")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .navigationBarLeading) {
                    Button("关闭") { dismiss() }
                }
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button("刷新") { Task { await reload() } }
                }
            }
            .task { await reload() }
        }
    }
}
