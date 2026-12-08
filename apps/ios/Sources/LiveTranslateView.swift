import SwiftUI
import AVFoundation
import UIKit

/// v4.0.29 Gemini 4 Live Translate (gemini-4-live-translate) over /ws/live-translate:
///  - 同声传译（支持自动双向互译，如 中文 ⇄ 英语：说中文译英文、说英文译中文；也支持「任意外语 → 目标语」单向听译）
///  - 面对面双屏模式：上下分屏（蓝=我 / 橙=对方），支持上方 180° 倒置给对面看，默认双向自动识别，也可点击锁定单方
///  - 实时流式双语字幕 + 原声克隆/预置音色语音同传 + 术语表与保存到小秘聊天。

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
        case "auto": return "auto"
        case "zh-cn", "zh": return "zh-Hans"
        case "zh-tw", "zh-hk": return "zh-Hant"
        case "yue-hk": return "yue"
        default: return code
        }
    }

    static func label(_ code: String) -> String {
        if code.lowercased() == "auto" { return "任意外语" }
        return all.first(where: { $0.code.lowercased() == code.lowercased() })?.name ?? code
    }

    static func nativeLabel(_ code: String) -> String {
        if code.lowercased() == "auto" { return "Auto" }
        return all.first(where: { $0.code.lowercased() == code.lowercased() })?.native ?? code
    }
}

struct TranslateTurn: Identifiable, Equatable {
    let id = UUID()
    let side: String      // "a" | "b"
    let srcLang: String
    let target: String
    var source: String
    var translation: String
}

final class LiveTranslateEngine: NSObject, ObservableObject {
    @Published var mode: String = "simultaneous"   // "simultaneous" | "face_to_face"
    // Language pair for simultaneous mode:
    //   langA == "auto" -> single-direction: any language -> langB
    //   langA != "auto" && langA != langB -> automatic bidirectional: langA ⇄ langB
    @Published var langA: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.langA") ?? "zh-Hans")
    @Published var langB: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.langB") ?? "en")
    // Face-to-face pair
    @Published var myLang: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.myLang") ?? "zh-Hans")
    @Published var peerLang: String = LiveTranslateLang.migrate(UserDefaults.standard.string(forKey: "aiw.tr.peerLang") ?? "en")
    @Published var f2fAuto: Bool = true            // face-to-face hands-free auto-bidirectional (default ON)
    @Published var activeSide: String = "a"        // manual side when f2fAuto == false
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
    @Published var liveSrcLang = ""
    @Published var liveTargetLang = ""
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
    private var sentCount = 0
    private var peakRms: Float = 0
    private var lastMeterUI: TimeInterval = 0
    private var audioStartedAt: TimeInterval = 0
    private var micStage = 0   // 0=normal with VP, 1=restarted with VP, 2=fallback without VP
    private var restartWork: DispatchWorkItem?

    override init() {
        super.init()
        refreshAudioRoute()
    }

    var isAutoBidir: Bool {
        if mode == "face_to_face" {
            return f2fAuto && myLang.lowercased() != peerLang.lowercased()
        }
        return langA != "auto" && langA.lowercased() != langB.lowercased()
    }

    var effectiveLangA: String {
        mode == "face_to_face" ? myLang : langA
    }

    var effectiveLangB: String {
        mode == "face_to_face" ? peerLang : langB
    }

    var effectiveTarget: String {
        if mode == "face_to_face" {
            return activeSide == "a" ? peerLang : myLang
        }
        return langB
    }

    func persistPrefs() {
        let d = UserDefaults.standard
        d.set(langA, forKey: "aiw.tr.langA")
        d.set(langB, forKey: "aiw.tr.langB")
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
        micLock.lock()
        isMuted = false
        tapCount = 0
        sentCount = 0
        peakRms = 0
        lastMeterUI = 0
        micLock.unlock()
        chunksSent = 0
        micLevel = 0
        micStage = 0
        vpOn = true
        error = ""
        lastServerError = ""
        notice = ""
        connecting = true
        seconds = 0
        AiwDiag.log("翻译", "开始启动 mode=\(mode) bidir=\(isAutoBidir) \(effectiveLangA)<->\(effectiveLangB) voice=\(voiceMode)")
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
            "lang_a": effectiveLangA,
            "lang_b": effectiveLangB,
            "auto_bidir": isAutoBidir,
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

    func swapSimLanguages() {
        if langA == "auto" {
            // Switch from 1-way auto -> zh-Hans ⇄ target (or zh-Hans ⇄ en)
            langA = (langB == "zh-Hans") ? "en" : "zh-Hans"
        } else {
            let tmp = langA
            langA = langB
            langB = tmp
        }
        applySettings()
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
            "lang_a": effectiveLangA,
            "lang_b": effectiveLangB,
            "auto_bidir": isAutoBidir,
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
        let changed = f2fAuto || (activeSide != s) || mode != "face_to_face"
        mode = "face_to_face"
        f2fAuto = false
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

    func toggleFaceAuto() {
        f2fAuto.toggle()
        if !running && !connecting && f2fAuto {
            start()
            return
        }
        if muted && f2fAuto { setMuted(false) }
        if running { applySettings() }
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
        liveSrcLang = ""
        liveTargetLang = ""
        notice = ""
    }

    func saveToChat() {
        commitLiveIfNeeded()
        guard !turns.isEmpty else { notice = "还没有可保存的翻译内容"; return }
        let payload: [[String: Any]] = turns.map {
            ["side": $0.side, "src_lang": $0.srcLang, "target": $0.target, "source": $0.source, "translation": $0.translation]
        }
        if running {
            send(["type": "save", "items": payload])
        } else {
            let title = mode == "face_to_face" ? "🌐 面对面实时翻译记录" : "🌐 实时同声传译记录"
            let lines = turns.map { it -> String in
                let who: String
                if mode == "face_to_face" {
                    who = it.side == "a" ? "【我】" : "【对方】"
                } else if !it.srcLang.isEmpty && !it.target.isEmpty {
                    who = "【\(LiveTranslateLang.label(it.srcLang))→\(LiveTranslateLang.label(it.target))】"
                } else {
                    who = ""
                }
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
                // Throttle UI meter publishes to 4 Hz so SwiftUI never thrashes during live streaming captions
                let up = ProcessInfo.processInfo.systemUptime
                micLock.lock()
                sentCount += 1
                if rms > peakRms { peakRms = rms }
                let shouldUI = (sentCount == 1) || (up - lastMeterUI >= 0.25)
                let cnt = sentCount
                let lvl = min(1.0, peakRms * 6.0)
                if shouldUI {
                    lastMeterUI = up
                    peakRms = 0
                }
                micLock.unlock()
                if shouldUI {
                    DispatchQueue.main.async {
                        self.chunksSent = cnt
                        self.micLevel = lvl
                    }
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
            let srcL = m.s("src_lang")
            let tgtL = m.s("target")
            DispatchQueue.main.async {
                self.liveSide = side
                if !srcL.isEmpty { self.liveSrcLang = srcL }
                if !tgtL.isEmpty { self.liveTargetLang = tgtL }
                if !txt.isEmpty { self.liveSource = txt }
            }
        case "translation":
            let txt = m.s("text")
            let side = m.s("side").isEmpty ? activeSide : m.s("side")
            let srcL = m.s("src_lang")
            let tgtL = m.s("target")
            DispatchQueue.main.async {
                self.liveSide = side
                if !srcL.isEmpty { self.liveSrcLang = srcL }
                if !tgtL.isEmpty { self.liveTargetLang = tgtL }
                if !txt.isEmpty { self.liveTranslation = txt }
            }
        case "turn_complete":
            let side = m.s("side")
            let srcL = m.s("src_lang")
            let tgtL = m.s("target")
            DispatchQueue.main.async {
                if !side.isEmpty { self.liveSide = side }
                if !srcL.isEmpty { self.liveSrcLang = srcL }
                if !tgtL.isEmpty { self.liveTargetLang = tgtL }
                self.commitLiveIfNeeded()
            }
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
            let tgt = liveTargetLang.isEmpty ? effectiveTarget : liveTargetLang
            let srcL = liveSrcLang.isEmpty ? (isAutoBidir ? (liveSide == "a" ? effectiveLangA : effectiveLangB) : "") : liveSrcLang
            turns.append(TranslateTurn(side: liveSide, srcLang: srcL, target: tgt, source: src, translation: tr))
        }
        liveSource = ""
        liveTranslation = ""
        liveSrcLang = ""
        liveTargetLang = ""
    }
}

struct LiveTranslateView: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var cs
    @StateObject private var eng: LiveTranslateEngine
    @State private var flipTop = false
    @State private var showGlossary = false
    @State private var showLogs = false

    private let myBlue = Color(red: 0.14, green: 0.49, blue: 0.96)
    private let peerOrange = Color(red: 0.91, green: 0.46, blue: 0.12)

    init(initialMode: String = "simultaneous", initialTarget: String? = nil) {
        _eng = StateObject(wrappedValue: {
            let e = LiveTranslateEngine()
            if initialMode == "face_to_face" || initialMode == "f2f" { e.mode = "face_to_face" }
            if let t = initialTarget, !t.isEmpty {
                let norm = LiveTranslateLang.migrate(t)
                e.langB = norm
                if e.langA.lowercased() == norm.lowercased() {
                    e.langA = (norm == "zh-Hans") ? "en" : "zh-Hans"
                }
            }
            return e
        }())
    }

    private var clockText: String {
        String(format: "%02d:%02d", eng.seconds / 60, eng.seconds % 60)
    }

    var body: some View {
        SheetChrome("实时翻译", close: { eng.stop(); dismiss() }, trailing: {
            HStack(spacing: 12) {
                if eng.running {
                    Text(clockText)
                        .font(.caption.monospacedDigit().weight(.medium))
                        .foregroundColor(.secondary)
                }
                Button { showLogs = true } label: {
                    Image(systemName: "doc.text.magnifyingglass")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundColor(.primary)
                }
                .accessibilityLabel("排查日志")

                Button { showGlossary = true } label: {
                    Image(systemName: "character.book.closed")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundColor(.primary)
                }
                .accessibilityLabel("术语表与风格")

                Button { eng.saveToChat() } label: {
                    Image(systemName: "square.and.arrow.down")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundColor((eng.turns.isEmpty && eng.liveTranslation.isEmpty) ? .secondary : amber)
                }
                .disabled(eng.turns.isEmpty && eng.liveTranslation.isEmpty)
                .accessibilityLabel("保存到聊天")
            }
        }) {
            ZStack {
                Color(.systemGroupedBackground).ignoresSafeArea()

                VStack(spacing: 0) {
                    // Unified top control panel (matches Aiw grouped card surface)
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
                        .padding(.horizontal, 16)

                        if eng.headphones {
                            Chip(text: "耳机同传中 · 无回声低延迟", color: okGreen, dot: true)
                        }
                        if !eng.error.isEmpty {
                            HStack(spacing: 6) {
                                Image(systemName: "exclamationmark.triangle.fill").font(.caption)
                                Text(eng.error).font(.caption).fixedSize(horizontal: false, vertical: true)
                            }
                            .foregroundColor(.white)
                            .padding(.horizontal, 12).padding(.vertical, 8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color.red.opacity(0.88))
                            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                            .padding(.horizontal, 16)
                        }
                        if !eng.notice.isEmpty {
                            Chip(text: eng.notice, color: okGreen)
                        }
                    }
                    .padding(.top, 8)
                    .padding(.bottom, 8)
                    .frame(maxWidth: .infinity)
                    .background(Color(.secondarySystemGroupedBackground))

                    if eng.mode == "simultaneous" {
                        simultaneousBody
                    } else {
                        faceToFaceBody
                    }
                }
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

    // MARK: - Mode 1: Simultaneous Translation (支持自动双向互译：如 中文 ⇄ 英语)
    private var simultaneousBody: some View {
        VStack(spacing: 0) {
            // Language pair + voice/caption controls on unified grouped header
            VStack(spacing: 8) {
                // Bidirectional language pair picker bar
                HStack(spacing: 8) {
                    Menu {
                        Button {
                            eng.langA = "auto"
                            eng.applySettings()
                        } label: {
                            if eng.langA == "auto" {
                                Label("任意外语（单向）", systemImage: "checkmark")
                            } else {
                                Text("任意外语（单向）")
                            }
                        }
                        Divider()
                        ForEach(LiveTranslateLang.all) { lang in
                            Button {
                                eng.langA = lang.code
                                if eng.langA.lowercased() == eng.langB.lowercased() {
                                    eng.langB = (lang.code == "zh-Hans") ? "en" : "zh-Hans"
                                }
                                eng.applySettings()
                            } label: {
                                if eng.langA == lang.code {
                                    Label("\(lang.name)（\(lang.native)）", systemImage: "checkmark")
                                } else {
                                    Text("\(lang.name)（\(lang.native)）")
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Text(LiveTranslateLang.label(eng.langA))
                                .lineLimit(1)
                            Image(systemName: "chevron.down").font(.caption2)
                        }
                        .font(.subheadline.weight(.semibold))
                        .foregroundColor(hStrong(cs))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 8)
                        .background(hAmber.opacity(cs == .dark ? 0.16 : 0.14))
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    }

                    Button {
                        eng.swapSimLanguages()
                    } label: {
                        Image(systemName: eng.isAutoBidir ? "arrow.left.arrow.right" : "arrow.right")
                            .font(.system(size: 13, weight: .bold))
                            .foregroundColor(hStrong(cs))
                            .frame(width: 32, height: 32)
                            .background(hBubbleFill(cs))
                            .overlay(Circle().stroke(hAmber.opacity(0.45), lineWidth: 1))
                            .clipShape(Circle())
                    }
                    .accessibilityLabel("交换语言")

                    Menu {
                        ForEach(LiveTranslateLang.all) { lang in
                            Button {
                                eng.langB = lang.code
                                if eng.langA != "auto" && eng.langA.lowercased() == eng.langB.lowercased() {
                                    eng.langA = (lang.code == "zh-Hans") ? "en" : "zh-Hans"
                                }
                                eng.applySettings()
                            } label: {
                                if eng.langB == lang.code {
                                    Label("\(lang.name)（\(lang.native)）", systemImage: "checkmark")
                                } else {
                                    Text("\(lang.name)（\(lang.native)）")
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Text(LiveTranslateLang.label(eng.langB))
                                .lineLimit(1)
                            Image(systemName: "chevron.down").font(.caption2)
                        }
                        .font(.subheadline.weight(.semibold))
                        .foregroundColor(hStrong(cs))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 8)
                        .background(hAmber.opacity(cs == .dark ? 0.16 : 0.14))
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    }
                }
                .padding(.horizontal, 16)

                // Secondary option pills: auto-bidir hint + voice + audio/caption
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        Chip(
                            text: eng.isAutoBidir
                                ? "自动双向 · 识别说话语言"
                                : "单向 · 任意外语 → \(LiveTranslateLang.label(eng.langB))",
                            color: eng.isAutoBidir ? okGreen : amber,
                            dot: eng.running
                        )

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
                            .padding(.horizontal, 9).padding(.vertical, 4)
                            .background(Color(.tertiarySystemFill))
                            .foregroundColor(.primary)
                            .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                        }

                        Button {
                            eng.toggleAudioOut()
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: eng.audioOut ? "speaker.wave.2.fill" : "captions.bubble.fill")
                                Text(eng.audioOut ? "语音+字幕" : "仅字幕")
                            }
                            .font(.caption.weight(.medium))
                            .padding(.horizontal, 9).padding(.vertical, 4)
                            .background(eng.audioOut ? myBlue.opacity(0.14) : Color(.tertiarySystemFill))
                            .foregroundColor(eng.audioOut ? myBlue : .secondary)
                            .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                        }
                    }
                    .padding(.horizontal, 16)
                }
            }
            .padding(.bottom, 10)
            .frame(maxWidth: .infinity)
            .background(Color(.secondarySystemGroupedBackground))

            Divider()

            // Live mic activity strip (throttled to 4Hz in engine so it never stalls streaming UI)
            if eng.running {
                HStack(spacing: 8) {
                    Circle()
                        .fill(eng.chunksSent > 0 ? okGreen : hAmber)
                        .frame(width: 7, height: 7)
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.secondary.opacity(0.18))
                        Capsule().fill(hAmber)
                            .frame(width: max(4, 52 * CGFloat(eng.micLevel)))
                    }
                    .frame(width: 52, height: 6)
                    Text(eng.chunksSent > 0
                         ? (eng.talking ? "正在播报译文…" : "实时聆听中 · \(eng.vpOn ? "AEC" : "直采")")
                         : "正在初始化麦克风…")
                        .font(.caption2.weight(.medium))
                        .foregroundColor(eng.chunksSent > 0 ? .secondary : hAmber)
                    Spacer()
                    Text("\(eng.chunksSent) 包")
                        .font(.caption2.monospacedDigit())
                        .foregroundColor(.secondary)
                    Button("日志") { showLogs = true }
                        .font(.caption2.weight(.semibold))
                        .foregroundColor(amber)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity)
                .background(Color(.secondarySystemGroupedBackground).opacity(0.75))
                Divider()
            }

            // Scrolling bilingual stream (regular VStack ensures instant word-by-word live updates)
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if eng.turns.isEmpty && eng.liveSource.isEmpty && eng.liveTranslation.isEmpty {
                            VStack(spacing: 12) {
                                Image(systemName: "globe")
                                    .font(.system(size: 40, weight: .light))
                                    .foregroundColor(hAmber)
                                    .frame(width: 72, height: 72)
                                    .background(hAmber.opacity(cs == .dark ? 0.14 : 0.12))
                                    .clipShape(Circle())
                                Text(eng.running
                                     ? (eng.isAutoBidir
                                        ? "正在聆听 · 说\(LiveTranslateLang.label(eng.langA))自动译\(LiveTranslateLang.label(eng.langB))，说\(LiveTranslateLang.label(eng.langB))自动译\(LiveTranslateLang.label(eng.langA))"
                                        : "正在聆听 · 请说非\(LiveTranslateLang.label(eng.langB))或播放外语声音…")
                                     : "点击下方按钮开始 Gemini 4 Live 实时同传")
                                    .font(.subheadline.weight(.medium))
                                    .foregroundColor(.primary)
                                    .multilineTextAlignment(.center)
                                Text(eng.isAutoBidir
                                     ? "已启用双向自动识别与原声克隆，边说边实时显示双语字幕"
                                     : "默认启用原声克隆（保留说话人音色与语速），边说边实时显示字幕")
                                    .font(.caption)
                                    .foregroundColor(.secondary)
                                    .multilineTextAlignment(.center)
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.horizontal, 24)
                            .padding(.top, 72)
                        }

                        ForEach(eng.turns) { t in
                            bilingualCard(
                                source: t.source,
                                translation: t.translation,
                                side: t.side,
                                srcLang: t.srcLang,
                                targetLang: t.target,
                                live: false
                            )
                        }

                        if !eng.liveSource.isEmpty || !eng.liveTranslation.isEmpty {
                            bilingualCard(
                                source: eng.liveSource,
                                translation: eng.liveTranslation,
                                side: eng.liveSide,
                                srcLang: eng.liveSrcLang,
                                targetLang: eng.liveTargetLang.isEmpty ? eng.effectiveTarget : eng.liveTargetLang,
                                live: true
                            )
                            .id("live-bottom")
                        } else {
                            Color.clear.frame(height: 1).id("live-bottom")
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 14)
                }
                .background(Color(.systemGroupedBackground))
                .onChange(of: eng.turns.count) { _ in
                    withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo("live-bottom", anchor: .bottom) }
                }
                .onChange(of: eng.liveSource) { _ in
                    proxy.scrollTo("live-bottom", anchor: .bottom)
                }
                .onChange(of: eng.liveTranslation) { _ in
                    proxy.scrollTo("live-bottom", anchor: .bottom)
                }
            }

            Divider()

            // Full-width edge-to-edge bottom transport bar (zero white side margins)
            HStack(spacing: 0) {
                Button {
                    eng.clearHistory()
                } label: {
                    VStack(spacing: 4) {
                        Image(systemName: "trash").font(.system(size: 18, weight: .medium))
                        Text("清空").font(.caption2)
                    }
                    .foregroundColor((eng.turns.isEmpty && eng.liveTranslation.isEmpty) ? .secondary.opacity(0.45) : .secondary)
                    .frame(width: 68, height: 48)
                }
                .disabled(eng.turns.isEmpty && eng.liveTranslation.isEmpty)

                Spacer(minLength: 8)

                Button {
                    if eng.running || eng.connecting { eng.stop() } else { eng.start() }
                } label: {
                    HStack(spacing: 8) {
                        if eng.connecting || eng.switching {
                            ProgressView().tint(eng.running ? .white : hInk)
                        } else {
                            Image(systemName: eng.running ? "stop.fill" : "mic.fill")
                        }
                        Text(eng.connecting ? "连接中…" : eng.switching ? "切换语言…" : eng.running ? "停止翻译" : "开始同声传译")
                            .font(.headline.weight(.semibold))
                    }
                    .foregroundColor(eng.running ? .white : hInk)
                    .padding(.horizontal, 28).padding(.vertical, 13)
                    .background(
                        Group {
                            if eng.running {
                                Capsule().fill(Color.red)
                            } else {
                                Capsule().fill(LinearGradient(colors: [hAmber2, hAmber], startPoint: .topLeading, endPoint: .bottomTrailing))
                            }
                        }
                    )
                    .shadow(color: (eng.running ? Color.red : hAmber).opacity(0.28), radius: 8, y: 3)
                }

                Spacer(minLength: 8)

                Button {
                    eng.toggleMute()
                } label: {
                    VStack(spacing: 4) {
                        Image(systemName: eng.muted ? "mic.slash.fill" : "mic.fill").font(.system(size: 18, weight: .medium))
                        Text(eng.muted ? "已静音" : "静音").font(.caption2)
                    }
                    .foregroundColor(eng.muted ? .orange : (eng.running ? .primary : .secondary.opacity(0.45)))
                    .frame(width: 68, height: 48)
                }
                .disabled(!eng.running)
            }
            .padding(.horizontal, 16)
            .padding(.top, 10)
            .padding(.bottom, 12)
            .frame(maxWidth: .infinity)
            .background(Color(.secondarySystemGroupedBackground).ignoresSafeArea(edges: .bottom))
        }
    }

    private func directionChipText(srcLang: String, targetLang: String) -> String {
        if !srcLang.isEmpty && !targetLang.isEmpty {
            return "\(LiveTranslateLang.label(srcLang)) → \(LiveTranslateLang.label(targetLang))"
        }
        if !targetLang.isEmpty {
            return "→ \(LiveTranslateLang.label(targetLang))"
        }
        return ""
    }

    private func bilingualCard(source: String, translation: String, side: String,
                               srcLang: String, targetLang: String, live: Bool) -> some View {
        let badge = directionChipText(srcLang: srcLang, targetLang: targetLang)
        let chipColor: Color = (side == "b") ? myBlue : amber
        return VStack(alignment: .leading, spacing: 8) {
            if live || !badge.isEmpty {
                HStack(spacing: 6) {
                    if !badge.isEmpty {
                        Chip(text: badge, color: chipColor, dot: live)
                    }
                    if live {
                        Text("实时翻译中")
                            .font(.caption2.weight(.semibold))
                            .foregroundColor(hStrong(cs))
                    }
                    Spacer()
                }
            }
            if !source.isEmpty {
                Text(source)
                    .font(.subheadline)
                    .foregroundColor(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            if !translation.isEmpty {
                Text(translation)
                    .font(.title3.weight(.semibold))
                    .foregroundColor(hBubbleText(cs))
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            } else if live {
                HStack(spacing: 8) {
                    BouncingDots()
                    Text("正在翻译…")
                        .font(.caption)
                        .foregroundColor(.secondary)
                }
                .padding(.top, 2)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(hBubbleFill(cs))
        .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(
                    live ? hAmber.opacity(cs == .dark ? 0.72 : 0.88)
                         : Color.primary.opacity(cs == .dark ? 0.10 : 0.06),
                    lineWidth: live ? 1.5 : 1
                )
        )
    }

    // MARK: - Mode 2: Face-to-Face Split Screen (面对面双屏，支持自动双向 + 上方 180° 翻转)
    private var faceToFaceBody: some View {
        VStack(spacing: 10) {
            // Top half: Peer's side (orange), optionally rotated 180° for the person across the table
            facePane(
                side: "b",
                langCode: eng.peerLang,
                targetCode: eng.myLang,
                accent: peerOrange,
                titlePrefix: "对方",
                onPickLang: { code in eng.peerLang = code; eng.applySettings() }
            )
            .rotationEffect(.degrees(flipTop ? 180 : 0))

            // Center control strip
            HStack(spacing: 8) {
                Button {
                    eng.toggleFaceAuto()
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: eng.f2fAuto ? "waveform.circle.fill" : "hand.tap")
                        Text(eng.f2fAuto ? "自动双向" : "手动切换")
                    }
                    .font(.caption.weight(.semibold))
                    .padding(.horizontal, 10).padding(.vertical, 6)
                    .background(eng.f2fAuto ? okGreen.opacity(0.16) : Color(.tertiarySystemFill))
                    .foregroundColor(eng.f2fAuto ? okGreen : .primary)
                    .clipShape(Capsule())
                }

                Button {
                    flipTop.toggle()
                } label: {
                    Label(flipTop ? "已翻转" : "翻转对方屏", systemImage: "arrow.up.arrow.down.circle")
                        .font(.caption.weight(.semibold))
                        .padding(.horizontal, 10).padding(.vertical, 6)
                        .background(flipTop ? hAmber.opacity(0.20) : Color(.tertiarySystemFill))
                        .foregroundColor(flipTop ? hStrong(cs) : .primary)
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
                    .background(Color(.tertiarySystemFill))
                    .foregroundColor(.primary)
                    .clipShape(Capsule())
                }

                Spacer(minLength: 4)

                Button {
                    eng.toggleAudioOut()
                } label: {
                    Image(systemName: eng.audioOut ? "speaker.wave.2.fill" : "speaker.slash.fill")
                        .font(.subheadline)
                        .foregroundColor(eng.audioOut ? myBlue : .secondary)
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
            .frame(maxWidth: .infinity)
            .background(Color(.secondarySystemGroupedBackground))
            .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))

            // Bottom half: My side (blue)
            facePane(
                side: "a",
                langCode: eng.myLang,
                targetCode: eng.peerLang,
                accent: myBlue,
                titlePrefix: "我",
                onPickLang: { code in eng.myLang = code; eng.applySettings() }
            )
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground).ignoresSafeArea(edges: .bottom))
    }

    private func facePane(side: String, langCode: String, targetCode: String, accent: Color,
                          titlePrefix: String, onPickLang: @escaping (String) -> Void) -> some View {
        let isAutoActive = eng.running && !eng.muted && eng.f2fAuto
        let isManualActive = eng.running && !eng.muted && !eng.f2fAuto && eng.activeSide == side
        let isListening = isAutoActive || isManualActive
        let otherSide = side == "a" ? "b" : "a"
        let latestForMe: (String, String, Bool) = {
            if eng.liveSide == otherSide && (!eng.liveTranslation.isEmpty || !eng.liveSource.isEmpty) {
                return (eng.liveTranslation, eng.liveSource, true)
            }
            if eng.liveSide == side && (!eng.liveSource.isEmpty || !eng.liveTranslation.isEmpty) {
                return (eng.liveSource, eng.liveTranslation, true)
            }
            if let last = eng.turns.last {
                if last.side == otherSide { return (last.translation, last.source, false) }
                return (last.source, last.translation, false)
            }
            return ("", "", false)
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
                    HStack(spacing: 5) {
                        Circle().fill(accent).frame(width: 8, height: 8)
                        Text("\(titlePrefix) · \(LiveTranslateLang.nativeLabel(langCode))")
                        Image(systemName: "chevron.down").font(.caption2)
                    }
                    .font(.subheadline.weight(.semibold))
                    .foregroundColor(accent)
                }
                Spacer()
                if isListening {
                    Chip(text: eng.switching ? "切换中…" : (eng.f2fAuto ? "自动识别中" : "正在聆听…"), color: accent, dot: true)
                }
            }
            .padding(.horizontal, 14)
            .padding(.top, 12)

            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    if latestForMe.0.isEmpty && latestForMe.1.isEmpty {
                        Text(eng.f2fAuto
                             ? "开启后双方直接说\(LiveTranslateLang.label(langCode))或\(LiveTranslateLang.label(targetCode))，自动识别并互译"
                             : "点击下方按钮说\(LiveTranslateLang.label(langCode))，自动实时译成\(LiveTranslateLang.label(targetCode))")
                            .font(.subheadline)
                            .foregroundColor(.secondary)
                            .padding(.top, 14)
                    } else {
                        if !latestForMe.0.isEmpty {
                            Text(latestForMe.0)
                                .font(.title2.weight(.bold))
                                .foregroundColor(hBubbleText(cs))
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
                if eng.f2fAuto {
                    if eng.running || eng.connecting {
                        eng.toggleMute()
                    } else {
                        eng.start()
                    }
                } else {
                    if isManualActive {
                        eng.setMuted(true)
                    } else {
                        eng.switchFaceSide(side)
                    }
                }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: isListening ? "waveform" : "mic.fill")
                    Text(
                        eng.f2fAuto
                        ? (isListening ? "双向聆听中（点此暂停）" : (eng.running ? "已静音（点此继续）" : "开始面对面自动互译"))
                        : (isManualActive
                           ? "正在说\(LiveTranslateLang.label(langCode))（点此暂停）"
                           : "说\(LiveTranslateLang.label(langCode)) → 译\(LiveTranslateLang.label(targetCode))")
                    )
                    .font(.subheadline.weight(.semibold))
                }
                .foregroundColor(.white)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 12)
                .background(isListening ? accent : accent.opacity(0.86))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            .padding(.horizontal, 14)
            .padding(.bottom, 12)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(hBubbleFill(cs))
        .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 18, style: .continuous)
                .stroke(accent.opacity(isListening ? 0.65 : 0.22), lineWidth: isListening ? 1.5 : 1)
        )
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
                        footer: Text("仅在单向听译（「任意外语 → 目标语」）时生效；双向互译模式会自动跳过目标语回声。")) {
                    Toggle("源语言与目标语言相同时仍复述", isOn: $eng.echoTarget)
                        .tint(amber)
                        .disabled(eng.isAutoBidir)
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
            "mode=\(eng.mode) bidir=\(eng.isAutoBidir) pair=\(eng.effectiveLangA)<->\(eng.effectiveLangB) voice=\(eng.voiceMode) running=\(eng.running) chunksSent=\(eng.chunksSent) vpOn=\(eng.vpOn) hp=\(eng.headphones)",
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
                    Text("模式：\(eng.mode) · 语言：\(eng.effectiveLangA) ⇄ \(eng.effectiveLangB) · 双向：\(eng.isAutoBidir ? "开" : "关")")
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
                            Text("[\(s.s("id"))] \(s.s("mode")) · \(s.s("target")) (\(s.s("voice")))")
                                .font(.caption.bold())
                            let c = s.o("counts")
                            Text("收音包 \(Int(c.d("audio_in"))) · 上游消息 \(Int(c.d("up_msgs"))) · 译文片 \(Int(c.d("translation_chunks"))) · 自动断句 \(Int(c.d("auto_flush"))) · 轮次 \(Int(c.d("turns")))")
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
