import SwiftUI
import Speech
import AVFoundation
import AudioToolbox
import UIKit
import UserNotifications

// v4.0.23 本地离线语音唤醒（方案二：不经 Siri，直接喊「球球」拉起语音通话，适配 iOS 16+/17.0 巨魔版）
//
// 省电与稳定性设计：
// 1. 常驻层只跑极轻量 AVAudioEngine 输入 tap（bufferSize 4096，约 85ms 一帧）+ 1.2 秒环形缓冲 + 自适应噪声底噪 VAD。
//    环境安静时不启动 SFSpeechRecognitionTask，几乎不占 CPU/ANE，也不会撞到苹果 60 秒识别任务上限。
// 2. 检测到人声能量越过门限后，启动本地离线 SFSpeechAudioBufferRecognitionRequest（开启 contextualStrings
//    强化「球球/嘿球球」解码权重），把 1.2 秒环形缓冲先灌进去防止吃掉首字，再流式送入后续帧；
//    静音 1.8 秒或单窗口满 12 秒自动收口释放识别任务。
// 3. 命中唤醒词后：立刻停掉唤醒引擎释放麦克风 → 可选滴一声提示音 → 巨魔能力亮屏/（可选）自动解锁/拉起 Aiw 到前台
//    → 派发 DeepLinks(.call) 直接进入语音通话页，球球自动接通打招呼；通话结束后自动恢复监听。
// 4. 通话（CallEngine）、语音输入（SpeechInput）、系统来电/微信语音打断时自动让出麦克风，后台借助 LocationKeepAlive
//    防挂起，打断结束后由通知 + 8 秒 watchdog 自动恢复监听。

enum WakeMatcher {
    static let defaultPhrases = "球球,嘿球球,小球球"
    private static let qiuqiuAliases = ["球球", "求求", "秋秋", "丘丘", "球求", "求球"]

    static func parsePhrases(_ raw: String) -> [String] {
        let seps = CharacterSet(charactersIn: ",，、;；\n ")
        var out: [String] = []
        for piece in raw.components(separatedBy: seps) {
            let p = normalize(piece)
            if !p.isEmpty && !out.contains(p) { out.append(p) }
        }
        return out.isEmpty ? ["球球", "嘿球球", "小球球"] : out
    }

    static func normalize(_ s: String) -> String {
        let folded = s.lowercased()
        let allowed = folded.unicodeScalars.filter {
            CharacterSet.alphanumerics.contains($0) || ($0.value >= 0x4E00 && $0.value <= 0x9FFF)
        }
        return String(String.UnicodeScalarView(allowed))
    }

    static func contextualStrings(for phrases: [String]) -> [String] {
        var out = phrases
        if phrases.contains(where: { $0.contains("球球") }) {
            for extra in ["球球", "嘿球球", "小球球", "球球在吗", "喂球球"] where !out.contains(extra) {
                out.append(extra)
            }
        }
        return out
    }

    /// Returns the matched phrase if transcript contains any wake phrase (or common Chinese homophones for 球球).
    static func match(_ transcript: String, phrases: [String]) -> String? {
        let norm = normalize(transcript)
        guard !norm.isEmpty else { return nil }
        for p in phrases {
            if !p.isEmpty && norm.contains(p) { return p }
        }
        if phrases.contains(where: { $0.contains("球球") }) {
            for alias in qiuqiuAliases {
                if norm.contains(alias) { return "球球" }
            }
        }
        return nil
    }
}

final class VoiceWake: NSObject, ObservableObject {
    static let shared = VoiceWake()

    private enum Keys {
        static let enabled = "aiw.wake.enabled"
        static let phrases = "aiw.wake.phrases"
        static let onlyCharging = "aiw.wake.only_charging"
        static let sensitivity = "aiw.wake.sensitivity"
        static let chime = "aiw.wake.chime"
        static let openVideo = "aiw.wake.video"
        static let autoUnlock = "aiw.wake.auto_unlock"
    }

    @Published var enabled: Bool {
        didSet {
            UserDefaults.standard.set(enabled, forKey: Keys.enabled)
            if enabled {
                requestPermissionsAndStart()
            } else {
                stopEngine(reason: "用户关闭语音唤醒")
                refreshState()
            }
        }
    }
    @Published var phrasesText: String {
        didSet { UserDefaults.standard.set(phrasesText, forKey: Keys.phrases) }
    }
    @Published var onlyCharging: Bool {
        didSet {
            UserDefaults.standard.set(onlyCharging, forKey: Keys.onlyCharging)
            evaluateBatteryAndRun()
        }
    }
    /// "high" | "medium" | "low"
    @Published var sensitivity: String {
        didSet { UserDefaults.standard.set(sensitivity, forKey: Keys.sensitivity) }
    }
    @Published var chime: Bool {
        didSet { UserDefaults.standard.set(chime, forKey: Keys.chime) }
    }
    @Published var openVideo: Bool {
        didSet { UserDefaults.standard.set(openVideo, forKey: Keys.openVideo) }
    }
    @Published var autoUnlock: Bool {
        didSet { UserDefaults.standard.set(autoUnlock, forKey: Keys.autoUnlock) }
    }

    @Published private(set) var listening = false
    @Published private(set) var recognizing = false
    @Published private(set) var stateText = "已关闭"
    @Published private(set) var level: CGFloat = 0
    @Published private(set) var lastHeard = ""
    @Published private(set) var lastTriggerAt: Date?
    @Published private(set) var error = ""

    private var pausedForCall = false
    private var pausedForSpeech = false
    private var interrupted = false
    private var observing = false

    private let audioQueue = DispatchQueue(label: "aiw.voicewake.audio")
    private var engine: AVAudioEngine?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var watchdog: Timer?

    // VAD + ring buffer state (accessed on audioQueue)
    private var ring: [AVAudioPCMBuffer] = []
    private var ringSeconds: Double = 0
    private let maxRingSeconds: Double = 1.25
    private var noiseFloor: Float = 0.008
    private var loudFrames = 0
    private var lastVoiceAt: Date = .distantPast
    private var windowStartedAt: Date = .distantPast
    private var windowActive = false
    private var windowGen: Int = 0
    private var lastTriggerDate: Date = .distantPast
    private var lastLevelPush: Date = .distantPast

    var phrases: [String] { WakeMatcher.parsePhrases(phrasesText) }

    var isCharging: Bool {
        let st = UIDevice.current.batteryState
        return st == .charging || st == .full
    }

    var waitingForCharger: Bool { onlyCharging && !isCharging }

    /// True when VoiceWake should own AVAudioSession (.playAndRecord) instead of KeepAlive's silent .playback loop.
    var shouldOwnAudio: Bool {
        enabled && !pausedForCall && !pausedForSpeech && !waitingForCharger && !interrupted && hasPermissions
    }

    private var hasPermissions: Bool {
        SFSpeechRecognizer.authorizationStatus() == .authorized
            && AVAudioSession.sharedInstance().recordPermission == .granted
    }

    private override init() {
        let d = UserDefaults.standard
        enabled = d.bool(forKey: Keys.enabled)
        phrasesText = d.string(forKey: Keys.phrases) ?? WakeMatcher.defaultPhrases
        onlyCharging = d.bool(forKey: Keys.onlyCharging)
        sensitivity = d.string(forKey: Keys.sensitivity) ?? "medium"
        chime = d.object(forKey: Keys.chime) as? Bool ?? true
        openVideo = d.bool(forKey: Keys.openVideo)
        autoUnlock = d.object(forKey: Keys.autoUnlock) as? Bool ?? true
        super.init()
        UIDevice.current.isBatteryMonitoringEnabled = true
        setupObservers()
        refreshState()
    }

    // MARK: - Lifecycle integration

    func syncLifecycle() {
        DispatchQueue.main.async {
            if self.enabled {
                self.requestPermissionsAndStart()
            } else {
                self.refreshState()
            }
        }
    }

    func ensureListening() {
        DispatchQueue.main.async {
            guard self.shouldOwnAudio else { self.refreshState(); return }
            if !self.listening || self.engine?.isRunning != true {
                self.startEngine()
            }
        }
    }

    func pauseForCall() {
        DispatchQueue.main.async {
            self.pausedForCall = true
            self.stopEngine(reason: "进入语音/视频通话")
            self.refreshState()
        }
    }

    func resumeAfterCall() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) {
            self.pausedForCall = false
            if self.shouldOwnAudio {
                self.startEngine()
            } else {
                self.refreshState()
            }
        }
    }

    func pauseForSpeechInput() {
        DispatchQueue.main.async {
            self.pausedForSpeech = true
            self.stopEngine(reason: "麦克风语音输入中")
            self.refreshState()
        }
    }

    func resumeAfterSpeechInput() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
            self.pausedForSpeech = false
            if self.shouldOwnAudio {
                self.startEngine()
            } else {
                self.refreshState()
            }
        }
    }

    // MARK: - Permissions & Observers

    private func requestPermissionsAndStart() {
        error = ""
        SFSpeechRecognizer.requestAuthorization { st in
            DispatchQueue.main.async {
                guard self.enabled else { return }
                guard st == .authorized else {
                    self.error = st == .restricted ? "此设备限制使用语音识别" : "请在 iPhone 设置 › Aiw 打开「语音识别」权限"
                    self.stateText = "权限未开启"
                    AiwDiag.log("唤醒", "语音识别权限未开启（\(st.rawValue)）")
                    return
                }
                AVAudioSession.sharedInstance().requestRecordPermission { ok in
                    DispatchQueue.main.async {
                        guard self.enabled else { return }
                        guard ok else {
                            self.error = "请在 iPhone 设置 › Aiw 打开「麦克风」权限"
                            self.stateText = "权限未开启"
                            AiwDiag.log("唤醒", "麦克风权限未开启")
                            return
                        }
                        self.evaluateBatteryAndRun()
                    }
                }
            }
        }
    }

    private func evaluateBatteryAndRun() {
        DispatchQueue.main.async {
            guard self.enabled else { self.stopEngine(reason: "已关闭"); self.refreshState(); return }
            if self.waitingForCharger {
                self.stopEngine(reason: "未充电，省电暂停")
                if KeepAlive.shared.wanted, UIApplication.shared.applicationState == .background {
                    KeepAlive.shared.start()
                }
                self.refreshState()
                return
            }
            if self.shouldOwnAudio {
                self.startEngine()
            } else {
                self.refreshState()
            }
        }
    }

    private func setupObservers() {
        guard !observing else { return }
        observing = true
        let nc = NotificationCenter.default
        nc.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, self.enabled, !self.pausedForCall, !self.pausedForSpeech,
                  let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
            if type == .began {
                self.interrupted = true
                self.stopEngine(reason: "系统音频被打断")
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("语音唤醒音频被打断")
                }
                self.refreshState()
            } else {
                self.interrupted = false
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.7) { [weak self] in
                    guard let self = self else { return }
                    if self.shouldOwnAudio {
                        self.startEngine()
                    }
                }
            }
        }
        nc.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, self.shouldOwnAudio,
                  let raw = n.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                  let reason = AVAudioSession.RouteChangeReason(rawValue: raw) else { return }
            if reason == .newDeviceAvailable || reason == .oldDeviceUnavailable || reason == .categoryChange {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
                    guard let self = self, self.shouldOwnAudio else { return }
                    if self.engine?.isRunning != true { self.startEngine() }
                }
            }
        }
        nc.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.shouldOwnAudio else { return }
            AiwDiag.log("唤醒", "媒体服务重置，重启监听")
            self.stopEngine(reason: "媒体服务重置")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
                self?.ensureListening()
            }
        }
        nc.addObserver(forName: .AVAudioEngineConfigurationChange, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.shouldOwnAudio else { return }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                guard let self = self, self.shouldOwnAudio else { return }
                if self.engine?.isRunning != true { self.startEngine() }
            }
        }
        nc.addObserver(forName: UIDevice.batteryStateDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.enabled, self.onlyCharging else { return }
            self.evaluateBatteryAndRun()
        }
    }

    // MARK: - Audio Engine + VAD-Gated On-Device Speech

    private func startEngine() {
        guard shouldOwnAudio else { refreshState(); return }
        guard CallEngine.current == nil || CallEngine.current?.ended == true else {
            pausedForCall = true
            refreshState()
            return
        }
        // Release KeepAlive's silent .playback loop so .playAndRecord owns the audio session cleanly
        KeepAlive.shared.yieldToWake()

        let rec = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN")) ?? SFSpeechRecognizer()
        guard let rec = rec, rec.isAvailable else {
            error = "离线语音识别暂不可用，请确认系统中文语音包已下载"
            stateText = "识别不可用"
            AiwDiag.log("唤醒", "SFSpeechRecognizer 不可用")
            return
        }
        recognizer = rec

        stopEngine(reason: nil, keepWatchdog: true)

        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(
                .playAndRecord,
                mode: .measurement,
                options: [.mixWithOthers, .defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP]
            )
            try session.setActive(true, options: [])
        } catch {
            self.error = "麦克风启动失败：\(error.localizedDescription)"
            self.stateText = "启动失败"
            AiwDiag.log("唤醒", "AVAudioSession 激活失败：\(error.localizedDescription)")
            if UIApplication.shared.applicationState != .active {
                LocationKeepAlive.shared.begin("语音唤醒启动失败")
            }
            startWatchdog()
            return
        }

        let eng = AVAudioEngine()
        let input = eng.inputNode
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else {
            self.error = "没有检测到可用麦克风"
            self.stateText = "无麦克风"
            return
        }

        audioQueue.sync {
            self.ring.removeAll()
            self.ringSeconds = 0
            self.loudFrames = 0
            self.windowActive = false
        }

        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 4096, format: fmt) { [weak self] buf, _ in
            self?.handleAudioBuffer(buf)
        }
        eng.prepare()
        do {
            try eng.start()
        } catch {
            input.removeTap(onBus: 0)
            self.error = "音频引擎启动失败：\(error.localizedDescription)"
            self.stateText = "启动失败"
            AiwDiag.log("唤醒", "AVAudioEngine 启动失败：\(error.localizedDescription)")
            startWatchdog()
            return
        }

        engine = eng
        listening = true
        error = ""
        interrupted = false
        LocationKeepAlive.shared.end("语音唤醒监听中")
        startWatchdog()
        refreshState()
        AiwDiag.log("唤醒", "已启动离线监听（词：\(phrases.joined(separator: "/"))，离线：\(rec.supportsOnDeviceRecognition ? "是" : "否")）")
    }

    private func stopEngine(reason: String?, keepWatchdog: Bool = false) {
        if !keepWatchdog {
            watchdog?.invalidate()
            watchdog = nil
        }
        audioQueue.sync {
            self.endRecognitionWindowLocked()
            self.ring.removeAll()
            self.ringSeconds = 0
            self.loudFrames = 0
        }
        if let eng = engine {
            eng.inputNode.removeTap(onBus: 0)
            if eng.isRunning { eng.stop() }
            engine = nil
        }
        listening = false
        recognizing = false
        level = 0
        if let r = reason, !r.isEmpty {
            AiwDiag.log("唤醒", "暂停监听：\(r)")
        }
    }

    private func startWatchdog() {
        guard watchdog == nil else { return }
        watchdog = Timer.scheduledTimer(withTimeInterval: 8.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            if !self.enabled {
                self.watchdog?.invalidate(); self.watchdog = nil
                return
            }
            if self.shouldOwnAudio && self.engine?.isRunning != true {
                AiwDiag.log("唤醒", "Watchdog 检测到监听中断，正在恢复")
                self.startEngine()
            }
        }
    }

    private func thresholdFor(_ floor: Float) -> Float {
        switch sensitivity {
        case "high":   return min(0.12, max(0.011, floor * 2.1))
        case "low":    return min(0.18, max(0.032, floor * 3.4))
        default:       return min(0.15, max(0.018, floor * 2.7))
        }
    }

    private func handleAudioBuffer(_ buf: AVAudioPCMBuffer) {
        guard let copy = Self.copyBuffer(buf) else { return }
        let rms = Self.rms(copy)
        let dur = Double(copy.frameLength) / max(1.0, copy.format.sampleRate)

        audioQueue.async { [weak self] in
            guard let self = self else { return }
            // Update live UI level at ~8 Hz while active
            let now = Date()
            if now.timeIntervalSince(self.lastLevelPush) >= 0.12 {
                self.lastLevelPush = now
                let lv = CGFloat(min(1.0, max(0.0, (20 * log10(max(rms, 1e-6)) + 55) / 45)))
                DispatchQueue.main.async { self.level = lv }
            }

            // Maintain 1.25 s pre-roll ring buffer
            self.ring.append(copy)
            self.ringSeconds += dur
            while self.ringSeconds > self.maxRingSeconds && self.ring.count > 1 {
                let drop = self.ring.removeFirst()
                self.ringSeconds -= Double(drop.frameLength) / max(1.0, drop.format.sampleRate)
            }

            let thr = self.thresholdFor(self.noiseFloor)
            let isVoice = rms >= thr

            if !self.windowActive {
                // Smoothly track ambient noise floor when quiet
                if !isVoice {
                    self.noiseFloor = self.noiseFloor * 0.94 + rms * 0.06
                    self.loudFrames = 0
                } else {
                    self.loudFrames += 1
                    if self.loudFrames >= 2 && now.timeIntervalSince(self.lastTriggerDate) > 4.0 {
                        self.startRecognitionWindowLocked(now: now)
                    }
                }
            } else {
                self.request?.append(copy)
                if isVoice {
                    self.lastVoiceAt = now
                }
                let silence = now.timeIntervalSince(self.lastVoiceAt)
                let elapsed = now.timeIntervalSince(self.windowStartedAt)
                if silence >= 1.8 || elapsed >= 11.5 {
                    self.endRecognitionWindowLocked()
                }
            }
        }
    }

    private func startRecognitionWindowLocked(now: Date) {
        guard let rec = recognizer, rec.isAvailable else { return }
        endRecognitionWindowLocked()
        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        req.taskHint = .dictation
        req.contextualStrings = WakeMatcher.contextualStrings(for: phrases)
        if rec.supportsOnDeviceRecognition {
            req.requiresOnDeviceRecognition = true
        }
        for b in ring { req.append(b) }

        windowGen += 1
        let gen = windowGen
        request = req
        windowActive = true
        windowStartedAt = now
        lastVoiceAt = now
        DispatchQueue.main.async {
            self.recognizing = true
            self.refreshState()
        }

        let currentPhrases = self.phrases
        task = rec.recognitionTask(with: req) { [weak self] result, err in
            guard let self = self else { return }
            if let r = result {
                let text = r.bestTranscription.formattedString
                if !text.isEmpty {
                    DispatchQueue.main.async { self.lastHeard = String(text.suffix(40)) }
                    if let hit = WakeMatcher.match(text, phrases: currentPhrases) {
                        self.audioQueue.async {
                            guard self.windowGen == gen else { return }
                            let now2 = Date()
                            guard now2.timeIntervalSince(self.lastTriggerDate) > 4.0 else { return }
                            self.lastTriggerDate = now2
                            self.endRecognitionWindowLocked()
                            DispatchQueue.main.async { self.triggerWake(matched: hit, heard: text) }
                        }
                        return
                    }
                }
                if r.isFinal {
                    self.audioQueue.async {
                        if self.windowGen == gen { self.endRecognitionWindowLocked() }
                    }
                }
            }
            if err != nil {
                self.audioQueue.async {
                    if self.windowGen == gen { self.endRecognitionWindowLocked() }
                }
            }
        }
    }

    private func endRecognitionWindowLocked() {
        windowActive = false
        loudFrames = 0
        request?.endAudio()
        request = nil
        task?.cancel()
        task = nil
        DispatchQueue.main.async {
            if self.recognizing {
                self.recognizing = false
                self.refreshState()
            }
        }
    }

    // MARK: - Trigger Voice Call

    private func triggerWake(matched: String, heard: String) {
        // Ignore if a call is already live
        if let cur = CallEngine.current, !cur.ended { return }
        lastTriggerAt = Date()
        stateText = "已唤醒「\(matched)」"
        AiwDiag.log("唤醒", "命中唤醒词「\(matched)」（识别：\(heard.prefix(30))），正在拉起\(openVideo ? "视频" : "语音")通话")

        // Immediately release mic before CallEngine grabs .playAndRecord/.voiceChat
        pausedForCall = true
        stopEngine(reason: nil)

        if chime {
            AudioServicesPlaySystemSound(1113)   // subtle Siri-like begin-recording chime
        }
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()

        let wantVideo = openVideo
        let wantUnlock = autoUnlock
        KeepAlive.shared.holdBackground(15)
        KeepAlive.shared.touchScreenAwake(seconds: 120)

        Task {
            // 1. If screen is off/locked and TrollStore is available, wake screen (and optionally auto-unlock)
            if UIControl.shared.available && PhoneLock.locked == true {
                if PhoneLock.screenOn == false {
                    await UIControl.shared.wakeKey()
                    try? await Task.sleep(nanoseconds: 350_000_000)
                }
                if wantUnlock && AutoUnlock.shared.enabled && AutoUnlock.shared.status.code == "on" {
                    _ = await AutoUnlock.shared.attempt()
                }
            }

            // 2. Bring Aiw to foreground from any other app or Home Screen via TrollStore launcher
            let inBg = await MainActor.run { UIApplication.shared.applicationState != .active }
            if inBg && UIControl.shared.available {
                let bid = Bundle.main.bundleIdentifier ?? "com.hackjown.aiworkstation"
                _ = try? await UIControl.shared.run("ui_open_app", ["bundle_id": bid, "verify": false])
                try? await Task.sleep(nanoseconds: 250_000_000)
            }

            // 3. Present CallView via DeepLinks (clears Settings/sheets & triggers .aiwOpenCall)
            await MainActor.run {
                DeepLinks.shared.pending = .call(video: wantVideo)
                if UIApplication.shared.applicationState == .active {
                    NotificationCenter.default.post(name: .aiwOpenCall, object: nil, userInfo: ["video": wantVideo])
                } else {
                    // Fallback notification when the app couldn't be brought to foreground (e.g. locked without AutoUnlock)
                    let c = UNMutableNotificationContent()
                    c.title = "球球已唤醒"
                    c.body = "点此立即进入\(wantVideo ? "视频" : "语音")通话"
                    c.sound = .default
                    c.userInfo = ["deep": wantVideo ? "video" : "call"]
                    UNUserNotificationCenter.current().add(
                        UNNotificationRequest(identifier: "aiw.wake.\(Int(Date().timeIntervalSince1970))", content: c, trigger: nil)
                    )
                }
            }

            // Safety net: if CallView somehow didn't launch within 6s (e.g. stayed locked without unlock), resume wake listening
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            await MainActor.run {
                if CallEngine.current == nil || CallEngine.current?.ended == true {
                    self.pausedForCall = false
                    if self.shouldOwnAudio { self.startEngine() } else { self.refreshState() }
                }
            }
        }
    }

    func testTrigger() {
        triggerWake(matched: phrases.first ?? "球球", heard: "手动测试唤醒")
    }

    private func refreshState() {
        if !enabled { stateText = "已关闭"; return }
        if !hasPermissions { stateText = "权限未开启"; return }
        if pausedForCall { stateText = "通话中暂停"; return }
        if pausedForSpeech { stateText = "语音输入中暂停"; return }
        if waitingForCharger { stateText = "待充电（省电暂停）"; return }
        if interrupted { stateText = "被打断，等待恢复"; return }
        if recognizing { stateText = "识别中…"; return }
        stateText = listening ? "监听中" : "准备中"
    }

    // MARK: - Audio Helpers

    private static func rms(_ buf: AVAudioPCMBuffer) -> Float {
        guard let ch = buf.floatChannelData?[0] else { return 0 }
        let n = Int(buf.frameLength)
        guard n > 0 else { return 0 }
        var sum: Float = 0
        var count = 0
        for i in stride(from: 0, to: n, by: 4) {
            let v = ch[i]
            sum += v * v
            count += 1
        }
        return count > 0 ? sqrt(sum / Float(count)) : 0
    }

    private static func copyBuffer(_ src: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        guard let dst = AVAudioPCMBuffer(pcmFormat: src.format, frameCapacity: src.frameLength) else { return nil }
        dst.frameLength = src.frameLength
        let chCount = Int(src.format.channelCount)
        let n = Int(src.frameLength)
        if let s = src.floatChannelData, let d = dst.floatChannelData {
            for c in 0..<chCount { memcpy(d[c], s[c], n * MemoryLayout<Float>.size) }
            return dst
        }
        if let s = src.int16ChannelData, let d = dst.int16ChannelData {
            for c in 0..<chCount { memcpy(d[c], s[c], n * MemoryLayout<Int16>.size) }
            return dst
        }
        return nil
    }
}

// MARK: - Settings UI

struct VoiceWakeSettingsView: View {
    @ObservedObject private var wake = VoiceWake.shared
    @State private var logs: [String] = []

    var body: some View {
        Form {
            Section(footer: Text("开启后不经过 Siri，直接喊「球球」即可自动亮屏切回 Aiw 并进入语音通话（离线识别，音频不上传）。\n提示：iOS 后台监听时状态栏会显示橙色麦克风点；全天常开约多耗 5–12% 电量，可开启下方「仅充电时监听」省电。")) {
                Toggle(isOn: $wake.enabled) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("离线语音唤醒")
                        Text(wake.stateText).font(.caption).foregroundColor(wake.listening ? .green : .secondary)
                    }
                }
                .tint(amber)
                if !wake.error.isEmpty {
                    Text(wake.error).font(.caption).foregroundColor(.red)
                }
                if wake.listening {
                    HStack(spacing: 10) {
                        Image(systemName: wake.recognizing ? "waveform.badge.mic" : "mic.fill")
                            .foregroundColor(wake.recognizing ? amber : .green)
                        GeometryReader { geo in
                            ZStack(alignment: .leading) {
                                Capsule().fill(Color.secondary.opacity(0.18))
                                Capsule().fill(wake.recognizing ? amber : Color.green)
                                    .frame(width: max(4, geo.size.width * wake.level))
                                    .animation(.linear(duration: 0.12), value: wake.level)
                            }
                        }.frame(height: 8)
                    }
                    if !wake.lastHeard.isEmpty {
                        LabeledContent("刚听到", value: wake.lastHeard).font(.caption)
                    }
                }
            }

            Section(header: Text("唤醒词与行为"), footer: Text("多个唤醒词用逗号分隔。默认自带「球球」常见谐音容错，建议保持 2–4 个字最准确。")) {
                TextField("唤醒词（逗号分隔）", text: $wake.phrasesText)
                    .textInputAutocapitalization(.never)
                Picker("唤醒后进入", selection: $wake.openVideo) {
                    Text("语音通话").tag(false)
                    Text("视频通话").tag(true)
                }
                Picker("灵敏度", selection: $wake.sensitivity) {
                    Text("低（防误触）").tag("low")
                    Text("中（推荐）").tag("medium")
                    Text("高（远场）").tag("high")
                }
                Toggle("唤醒提示音", isOn: $wake.chime).tint(amber)
            }

            Section(header: Text("省电与锁屏"), footer: Text("开启「锁屏自动解锁」后，如果已在「自动解锁」里保存了本机锁屏密码，黑屏喊球球可自动亮屏解锁并拉起通话界面。")) {
                Toggle("仅充电时监听（省电）", isOn: $wake.onlyCharging).tint(amber)
                Toggle("锁屏时尝试自动解锁进前台", isOn: $wake.autoUnlock).tint(amber)
            }

            Section {
                Button {
                    wake.testTrigger()
                } label: {
                    Label("立即测试拉起通话界面", systemImage: "phone.arrow.up.right")
                }
            }

            if !logs.isEmpty {
                Section(header: Text("最近唤醒日志")) {
                    ForEach(logs.suffix(12).reversed(), id: \.self) { line in
                        Text(line).font(.caption2.monospaced()).foregroundColor(.secondary)
                    }
                }
            }
        }
        .navigationTitle("语音唤醒")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear { logs = AiwDiag.lines("唤醒", last: 20) }
        .onChange(of: wake.stateText) { _ in logs = AiwDiag.lines("唤醒", last: 20) }
    }
}
