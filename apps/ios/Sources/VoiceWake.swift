import SwiftUI
import Speech
import AVFoundation
import AudioToolbox
import Accelerate
import UIKit
import UserNotifications

// v4.0.23 本地离线语音唤醒（方案二：不经 Siri，直接喊「球球」拉起语音通话，适配 iOS 16+/17.0 巨魔版）
// v4.0.24 轻量离线声纹校验（Accelerate vDSP 43维 MFCC + 频带能量特征，本机录制 3 遍「球球」即启用）
//
// 省电与稳定性设计：
// 1. 常驻层只跑极轻量 AVAudioEngine 输入 tap（bufferSize 4096，约 85ms 一帧）+ 1.25 秒环形缓冲 + 自适应底噪 VAD。
//    环境安静时不启动 SFSpeechRecognitionTask，几乎不占 CPU/ANE，也不会撞到苹果 60 秒识别任务上限。
// 2. 检测到人声能量越过门限后，启动本地离线 SFSpeechAudioBufferRecognitionRequest（开启 contextualStrings
//    强化「球球/嘿球球」解码权重），把 1.25 秒环形缓冲先灌进去防止吃掉首字，再流式送入后续帧；
//    静音 1.8 秒或单窗口满 11.5 秒自动收口释放识别任务。
// 3. 命中唤醒词后：若已开启「仅本人声纹唤醒」，先用 Accelerate vDSP 提取本次语音的 43 维声纹特征与本机 3 遍模板比对
//    余弦相似度，过门槛才放行；放行后立刻释放麦克风 → 可选滴一声提示音 → 巨魔能力亮屏/（可选开关）自动解锁/拉起 Aiw
//    到前台 → 派发 DeepLinks(.call) 直接进入语音通话页，球球自动接通打招呼；通话结束后自动恢复监听。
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

// MARK: - On-Device Speaker Voiceprint (Accelerate vDSP, zero external dependencies)

struct VoiceprintProfile: Codable {
    var samples: [[Float]]
    var centroid: [Float]
    var enrolledAt: TimeInterval

    func score(against emb: [Float]) -> Float {
        guard emb.count == centroid.count, !emb.isEmpty else { return 0 }
        let cSim = VoiceprintDSP.cosine(emb, centroid)
        let bestSample = samples.map { VoiceprintDSP.cosine(emb, $0) }.max() ?? cSim
        return 0.6 * cSim + 0.4 * bestSample
    }
}

enum VoiceprintDSP {
    static let targetRate: Double = 16000
    private static let fftSize = 512
    private static let log2n: vDSP_Length = 9
    private static let frameLen = 400     // 25 ms @ 16 kHz
    private static let hopLen = 160       // 10 ms @ 16 kHz
    private static let numMels = 26
    private static let numCepstra = 13    // c1..c13 (drop c0 loudness for volume invariance)

    private static let hannWindow: [Float] = {
        var w = [Float](repeating: 0, count: frameLen)
        vDSP_hann_window(&w, vDSP_Length(frameLen), Int32(vDSP_HANN_NORM))
        return w
    }()

    private static let melBank: [[Float]] = {
        let bins = fftSize / 2 + 1
        func hzToMel(_ hz: Double) -> Double { 2595.0 * log10(1.0 + hz / 700.0) }
        func melToHz(_ m: Double) -> Double { 700.0 * (pow(10.0, m / 2595.0) - 1.0) }
        let lowMel = hzToMel(80.0), highMel = hzToMel(7600.0)
        var pts = [Int](repeating: 0, count: numMels + 2)
        for i in 0..<(numMels + 2) {
            let mel = lowMel + (highMel - lowMel) * Double(i) / Double(numMels + 1)
            let hz = melToHz(mel)
            pts[i] = min(bins - 1, max(0, Int(floor((Double(fftSize + 1) * hz) / targetRate))))
        }
        var bank = [[Float]](repeating: [Float](repeating: 0, count: bins), count: numMels)
        for m in 0..<numMels {
            let left = pts[m], center = max(pts[m] + 1, pts[m + 1]), right = max(center + 1, pts[m + 2])
            for k in left..<min(center, bins) {
                bank[m][k] = Float(k - left) / Float(max(1, center - left))
            }
            for k in center..<min(right, bins) {
                bank[m][k] = Float(right - k) / Float(max(1, right - center))
            }
        }
        return bank
    }()

    private static let dctMatrix: [[Float]] = {
        var mat = [[Float]](repeating: [Float](repeating: 0, count: numMels), count: numCepstra)
        let scale = sqrt(2.0 / Double(numMels))
        for k in 1...numCepstra {
            for n in 0..<numMels {
                mat[k - 1][n] = Float(scale * cos(Double.pi * Double(k) * (Double(n) + 0.5) / Double(numMels)))
            }
        }
        return mat
    }()

    /// Resample mono Float32 samples to 16 kHz via linear interpolation.
    static func resampleTo16k(_ samples: [Float], fromRate: Double) -> [Float] {
        guard !samples.isEmpty, fromRate > 0 else { return [] }
        if abs(fromRate - targetRate) < 1.0 { return samples }
        let ratio = fromRate / targetRate
        let outLen = max(1, Int(Double(samples.count) / ratio))
        var out = [Float](repeating: 0, count: outLen)
        let last = samples.count - 1
        for i in 0..<outLen {
            let pos = Double(i) * ratio
            let idx = min(last, Int(pos))
            let nxt = min(last, idx + 1)
            let frac = Float(pos - Double(idx))
            out[i] = samples[idx] * (1 - frac) + samples[nxt] * frac
        }
        return out
    }

    /// Extract mono 16 kHz Float32 samples from an AVAudioPCMBuffer.
    static func extract16k(_ buf: AVAudioPCMBuffer) -> [Float] {
        let n = Int(buf.frameLength)
        guard n > 0 else { return [] }
        var mono = [Float](repeating: 0, count: n)
        if let ch = buf.floatChannelData {
            memcpy(&mono, ch[0], n * MemoryLayout<Float>.size)
        } else if let ch = buf.int16ChannelData {
            var scale: Float = 1.0 / 32768.0
            vDSP_vflt16(ch[0], 1, &mono, 1, vDSP_Length(n))
            vDSP_vsmul(mono, 1, &scale, &mono, 1, vDSP_Length(n))
        } else {
            return []
        }
        return resampleTo16k(mono, fromRate: buf.format.sampleRate)
    }

    /// Extract a 43-dim L2-normalized speaker embedding from 16 kHz mono audio, or nil if too short/quiet.
    static func extractEmbedding(samples16k raw: [Float]) -> [Float]? {
        guard raw.count >= frameLen * 4 else { return nil }

        // 1. Pre-emphasis y[n] = x[n] - 0.97 * x[n-1]
        var x = [Float](repeating: 0, count: raw.count)
        x[0] = raw[0]
        for i in 1..<raw.count { x[i] = raw[i] - 0.97 * raw[i - 1] }

        // 2. Compute frame energies to trim silence and keep voiced speech frames
        let numFrames = (x.count - frameLen) / hopLen + 1
        guard numFrames >= 12 else { return nil }
        var energies = [Float](repeating: 0, count: numFrames)
        for f in 0..<numFrames {
            let off = f * hopLen
            var e: Float = 0
            x.withUnsafeBufferPointer { ptr in
                vDSP_svesq(ptr.baseAddress! + off, 1, &e, vDSP_Length(frameLen))
            }
            energies[f] = e / Float(frameLen)
        }
        let sortedE = energies.sorted()
        let p90 = sortedE[Int(Double(sortedE.count - 1) * 0.9)]
        guard p90 > 1e-6 else { return nil }
        let eThr = max(1e-6, p90 * 0.10)
        var voicedIndices: [Int] = []
        voicedIndices.reserveCapacity(numFrames)
        for f in 0..<numFrames where energies[f] >= eThr { voicedIndices.append(f) }
        guard voicedIndices.count >= 12 else { return nil }

        // 3. FFT + Mel filterbank + MFCC + 4 pitch/formant band energy ratios per voiced frame
        guard let fftSetup = vDSP_create_fftsetup(log2n, FFTRadix(kFFTRadix2)) else { return nil }
        defer { vDSP_destroy_fftsetup(fftSetup) }

        let halfN = fftSize / 2
        let bins = halfN + 1
        var realp = [Float](repeating: 0, count: halfN)
        var imagp = [Float](repeating: 0, count: halfN)
        var frameBuf = [Float](repeating: 0, count: fftSize)
        var power = [Float](repeating: 0, count: bins)
        var logMel = [Float](repeating: 0, count: numMels)

        var mfccs: [[Float]] = []
        mfccs.reserveCapacity(voicedIndices.count)
        var bandAccum = [Float](repeating: 0, count: 4)

        // Bin ranges for 4 pitch/timbre bands @ 16 kHz / 512 FFT (31.25 Hz/bin)
        let b1 = (3, 8)      // 94–250 Hz   (fundamental / male chest voice)
        let b2 = (8, 19)     // 250–594 Hz  (female fundamental / first formant)
        let b3 = (19, 64)    // 594–2000 Hz (vowel formants F1/F2)
        let b4 = (64, 243)   // 2000–7600 Hz (fricative / harmonic brilliance)

        for f in voicedIndices {
            let off = f * hopLen
            for i in 0..<frameLen { frameBuf[i] = x[off + i] * hannWindow[i] }
            for i in frameLen..<fftSize { frameBuf[i] = 0 }

            realp.withUnsafeMutableBufferPointer { rPtr in
                imagp.withUnsafeMutableBufferPointer { iPtr in
                    var split = DSPSplitComplex(realp: rPtr.baseAddress!, imagp: iPtr.baseAddress!)
                    frameBuf.withUnsafeBufferPointer { fPtr in
                        fPtr.baseAddress!.withMemoryRebound(to: DSPComplex.self, capacity: halfN) { cPtr in
                            vDSP_ctoz(cPtr, 2, &split, 1, vDSP_Length(halfN))
                        }
                    }
                    vDSP_fft_zrip(fftSetup, &split, 1, log2n, FFTDirection(kFFTDirection_Forward))
                    power[0] = split.realp[0] * split.realp[0]
                    power[halfN] = split.imagp[0] * split.imagp[0]
                    for k in 1..<halfN {
                        let re = split.realp[k], im = split.imagp[k]
                        power[k] = re * re + im * im
                    }
                }
            }

            // 4-band normalized log energy ratios
            func bandSum(_ r: (Int, Int)) -> Float {
                var s: Float = 0
                for k in r.0..<min(r.1, bins) { s += power[k] }
                return s
            }
            let e1 = bandSum(b1), e2 = bandSum(b2), e3 = bandSum(b3), e4 = bandSum(b4)
            let tot = max(1e-9, e1 + e2 + e3 + e4)
            bandAccum[0] += logf(max(1e-6, e1 / tot))
            bandAccum[1] += logf(max(1e-6, e2 / tot))
            bandAccum[2] += logf(max(1e-6, e3 / tot))
            bandAccum[3] += logf(max(1e-6, e4 / tot))

            // Mel energies -> log -> DCT-II (c1..c13)
            for m in 0..<numMels {
                var dot: Float = 0
                vDSP_dotpr(power, 1, melBank[m], 1, &dot, vDSP_Length(bins))
                logMel[m] = logf(max(1e-9, dot))
            }
            var c = [Float](repeating: 0, count: numCepstra)
            for k in 0..<numCepstra {
                var dot: Float = 0
                vDSP_dotpr(logMel, 1, dctMatrix[k], 1, &dot, vDSP_Length(numMels))
                c[k] = dot
            }
            mfccs.append(c)
        }

        // 4. Aggregate statistics across voiced frames -> 43-dim embedding
        let count = Float(mfccs.count)
        var mean = [Float](repeating: 0, count: numCepstra)
        for c in mfccs { for k in 0..<numCepstra { mean[k] += c[k] } }
        for k in 0..<numCepstra { mean[k] /= count }

        var std = [Float](repeating: 0, count: numCepstra)
        for c in mfccs {
            for k in 0..<numCepstra {
                let d = c[k] - mean[k]
                std[k] += d * d
            }
        }
        for k in 0..<numCepstra { std[k] = sqrt(std[k] / count) }

        var delta = [Float](repeating: 0, count: numCepstra)
        if mfccs.count > 1 {
            for i in 1..<mfccs.count {
                for k in 0..<numCepstra { delta[k] += abs(mfccs[i][k] - mfccs[i - 1][k]) }
            }
            for k in 0..<numCepstra { delta[k] /= Float(mfccs.count - 1) }
        }

        var bands = [Float](repeating: 0, count: 4)
        for j in 0..<4 { bands[j] = bandAccum[j] / count }

        // Combine with balanced weighting (timbre mean carries primary speaker identity)
        var emb: [Float] = []
        emb.reserveCapacity(numCepstra * 3 + 4)
        for k in 0..<numCepstra { emb.append(mean[k] * 1.2) }
        for k in 0..<numCepstra { emb.append(std[k] * 0.7) }
        for k in 0..<numCepstra { emb.append(delta[k] * 0.5) }
        for j in 0..<4 { emb.append(bands[j] * 0.9) }
        return l2Normalize(emb)
    }

    static func l2Normalize(_ v: [Float]) -> [Float]? {
        var sq: Float = 0
        vDSP_svesq(v, 1, &sq, vDSP_Length(v.count))
        let norm = sqrt(sq)
        guard norm > 1e-6 else { return nil }
        var inv = 1.0 / norm
        var out = [Float](repeating: 0, count: v.count)
        vDSP_vsmul(v, 1, &inv, &out, 1, vDSP_Length(v.count))
        return out
    }

    static func buildProfile(from samples: [[Float]]) -> VoiceprintProfile? {
        guard let first = samples.first, !first.isEmpty else { return nil }
        var avg = [Float](repeating: 0, count: first.count)
        for s in samples where s.count == first.count {
            for i in 0..<first.count { avg[i] += s[i] }
        }
        guard let centroid = l2Normalize(avg) else { return nil }
        return VoiceprintProfile(samples: samples, centroid: centroid, enrolledAt: Date().timeIntervalSince1970)
    }

    static func cosine(_ a: [Float], _ b: [Float]) -> Float {
        guard a.count == b.count, !a.isEmpty else { return 0 }
        var dot: Float = 0
        vDSP_dotpr(a, 1, b, 1, &dot, vDSP_Length(a.count))
        return max(-1, min(1, dot))
    }
}

// MARK: - VoiceWake Engine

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
        static let siriAutoUnlock = "aiw.wake.siri_auto_unlock"
        static let voiceprintOnly = "aiw.wake.voiceprint_only"
        static let voiceprintStrictness = "aiw.wake.voiceprint_strict"
        static let voiceprintData = "aiw.wake.voiceprint_v1"
    }

    @Published var enabled: Bool {
        didSet {
            UserDefaults.standard.set(enabled, forKey: Keys.enabled)
            if enabled {
                requestPermissionsAndStart()
            } else {
                stopEngine(reason: "用户关闭语音唤醒", deactivate: true)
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
    /// v4.0.25: allow Siri Shortcut (/api/devices/wake_call) to unlock the phone & open 球球 call while locked
    @Published var siriAutoUnlock: Bool {
        didSet { UserDefaults.standard.set(siriAutoUnlock, forKey: Keys.siriAutoUnlock) }
    }
    @Published var voiceprintOnly: Bool {
        didSet { UserDefaults.standard.set(voiceprintOnly, forKey: Keys.voiceprintOnly) }
    }
    /// "loose" (0.78) | "medium" (0.84) | "strict" (0.89)
    @Published var voiceprintStrictness: String {
        didSet { UserDefaults.standard.set(voiceprintStrictness, forKey: Keys.voiceprintStrictness) }
    }

    @Published private(set) var hasVoiceprint = false
    @Published private(set) var enrolling = false
    @Published private(set) var enrollStep = 0          // 1..3 while enrolling
    @Published private(set) var enrollHint = ""
    @Published private(set) var enrollError = ""
    @Published private(set) var lastScoreText = ""

    @Published private(set) var listening = false
    @Published private(set) var recognizing = false
    @Published private(set) var stateText = "已关闭"
    @Published private(set) var level: CGFloat = 0
    @Published private(set) var lastHeard = ""
    @Published private(set) var lastTriggerAt: Date?
    @Published private(set) var error = ""

    private var profile: VoiceprintProfile?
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

    // Enrollment capture state
    private var enrollEngine: AVAudioEngine?
    private var enrollSamples: [[Float]] = []
    private var enrollPCM: [Float] = []
    private var enrollCapturing = false
    private var enrollHeardVoice = false
    private var enrollVoiceAt: Date = .distantPast
    private var enrollTimeoutWork: DispatchWorkItem?

    // VAD + ring buffer + speaker verification PCM buffer (accessed on audioQueue)
    private var ring: [AVAudioPCMBuffer] = []
    private var ringSeconds: Double = 0
    private let maxRingSeconds: Double = 1.25
    private var windowPCM: [Float] = []
    private let maxWindowPCMSamples = 48000   // 3.0 s @ 16 kHz
    private var noiseFloor: Float = 0.008
    private var loudFrames = 0
    private var lastVoiceAt: Date = .distantPast
    private var windowStartedAt: Date = .distantPast
    private var windowActive = false
    private var windowGen: Int = 0
    private var lastTriggerDate: Date = .distantPast
    private var lastRejectDate: Date = .distantPast
    private var lastLevelPush: Date = .distantPast
    // v4.0.28 mic-taken detection (audioQueue): uptime of the last tap callback and the start of a run of pure-zero input
    private var lastTapUptime: TimeInterval = 0
    private var zeroSince: TimeInterval?
    // v4.0.28 arbiter state (main): how often another app took the mic, cooldown before trying again, listening since
    private var micStrikes = 0
    private var micCooldownUntil: TimeInterval = 0
    private var listeningSince: TimeInterval = 0

    var phrases: [String] { WakeMatcher.parsePhrases(phrasesText) }
    var voiceprintActive: Bool { voiceprintOnly && hasVoiceprint }

    var voiceprintThreshold: Float {
        switch voiceprintStrictness {
        case "loose":  return 0.78
        case "strict": return 0.89
        default:       return 0.84
        }
    }

    var isCharging: Bool {
        let st = UIDevice.current.batteryState
        return st == .charging || st == .full
    }

    var waitingForCharger: Bool { onlyCharging && !isCharging }

    /// True when VoiceWake should own AVAudioSession (.playAndRecord) instead of KeepAlive's silent .playback loop.
    var shouldOwnAudio: Bool {
        enabled && !enrolling && !pausedForCall && !pausedForSpeech && !waitingForCharger && !interrupted
            && ProcessInfo.processInfo.systemUptime >= micCooldownUntil
            && hasPermissions && !ExternalAudioGuard.shared.shouldYield(forMic: true)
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
        autoUnlock = d.bool(forKey: Keys.autoUnlock)
        siriAutoUnlock = d.object(forKey: Keys.siriAutoUnlock) as? Bool ?? true
        voiceprintOnly = d.bool(forKey: Keys.voiceprintOnly)
        voiceprintStrictness = d.string(forKey: Keys.voiceprintStrictness) ?? "medium"
        super.init()
        loadVoiceprint()
        UIDevice.current.isBatteryMonitoringEnabled = true
        setupObservers()
        refreshState()
    }

    private func loadVoiceprint() {
        guard let data = UserDefaults.standard.data(forKey: Keys.voiceprintData),
              let p = try? JSONDecoder().decode(VoiceprintProfile.self, from: data),
              !p.centroid.isEmpty else {
            profile = nil
            hasVoiceprint = false
            return
        }
        profile = p
        hasVoiceprint = true
    }

    func clearVoiceprint() {
        cancelEnrollment()
        profile = nil
        hasVoiceprint = false
        voiceprintOnly = false
        lastScoreText = ""
        UserDefaults.standard.removeObject(forKey: Keys.voiceprintData)
        AiwDiag.log("唤醒", "已清除本人声纹模板")
    }

    // MARK: - Guided 3-Sample Voiceprint Enrollment

    func startEnrollment() {
        guard !enrolling else { return }
        enrollError = ""
        AVAudioSession.sharedInstance().requestRecordPermission { ok in
            DispatchQueue.main.async {
                guard ok else {
                    self.enrollError = "请先在 iPhone 设置 › Aiw 打开「麦克风」权限"
                    return
                }
                self.beginEnrollmentSession()
            }
        }
    }

    private func beginEnrollmentSession() {
        stopEngine(reason: "录制本人声纹")
        KeepAlive.shared.yieldToWake()
        enrolling = true
        enrollSamples = []
        enrollStep = 1
        enrollError = ""
        let word = phrases.first ?? "球球"
        enrollHint = "请用平时说话的音量，清晰说出第 1/3 遍「\(word)」"
        refreshState()

        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playAndRecord, mode: .measurement, options: [.defaultToSpeaker, .allowBluetooth])
            try session.setActive(true, options: [])
        } catch {
            enrollError = "麦克风启动失败：\(error.localizedDescription)"
            cancelEnrollment()
            return
        }

        let eng = AVAudioEngine()
        let input = eng.inputNode
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else {
            enrollError = "未检测到可用麦克风"
            cancelEnrollment()
            return
        }

        audioQueue.sync {
            self.enrollPCM.removeAll()
            self.enrollHeardVoice = false
            self.enrollCapturing = true
        }

        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 2048, format: fmt) { [weak self] buf, _ in
            self?.handleEnrollBuffer(buf)
        }
        eng.prepare()
        do {
            try eng.start()
        } catch {
            input.removeTap(onBus: 0)
            enrollError = "录音引擎启动失败：\(error.localizedDescription)"
            cancelEnrollment()
            return
        }
        enrollEngine = eng
        scheduleEnrollTimeout()
        AiwDiag.log("唤醒", "开始录制本人声纹（共 3 遍）")
    }

    private func scheduleEnrollTimeout() {
        enrollTimeoutWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self = self, self.enrolling else { return }
            self.enrollError = "等待超时，未检测到清晰人声，请重试"
            self.cancelEnrollment()
        }
        enrollTimeoutWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 12.0, execute: w)
    }

    private func handleEnrollBuffer(_ buf: AVAudioPCMBuffer) {
        let rms = Self.rms(buf)
        let samples16 = VoiceprintDSP.extract16k(buf)
        let now = Date()
        let lv = CGFloat(min(1.0, max(0.0, (20 * log10(max(rms, 1e-6)) + 55) / 45)))
        DispatchQueue.main.async { self.level = lv }

        audioQueue.async { [weak self] in
            guard let self = self, self.enrollCapturing else { return }
            let isVoice = rms >= 0.022
            if !self.enrollHeardVoice {
                // Keep ~0.3 s pre-roll before voice onset
                self.enrollPCM.append(contentsOf: samples16)
                if self.enrollPCM.count > 4800 {
                    self.enrollPCM.removeFirst(self.enrollPCM.count - 4800)
                }
                if isVoice {
                    self.enrollHeardVoice = true
                    self.enrollVoiceAt = now
                }
            } else {
                self.enrollPCM.append(contentsOf: samples16)
                if isVoice { self.enrollVoiceAt = now }
                let silence = now.timeIntervalSince(self.enrollVoiceAt)
                if silence >= 0.55 || self.enrollPCM.count >= 35200 {   // <= 2.2s
                    self.enrollCapturing = false
                    let clip = self.enrollPCM
                    self.enrollPCM.removeAll()
                    self.enrollHeardVoice = false
                    self.processEnrollClip(clip)
                }
            }
        }
    }

    private func processEnrollClip(_ clip: [Float]) {
        let emb = VoiceprintDSP.extractEmbedding(samples16k: clip)
        DispatchQueue.main.async { [weak self] in
            guard let self = self, self.enrolling else { return }
            let word = self.phrases.first ?? "球球"
            guard let emb = emb else {
                self.enrollHint = "刚才声音太小或太短，请再清晰说一遍第 \(self.enrollStep)/3 遍「\(word)」"
                self.scheduleEnrollTimeout()
                self.audioQueue.async { self.enrollCapturing = true }
                return
            }
            self.enrollSamples.append(emb)
            if self.chime { AudioServicesPlaySystemSound(1113) }
            UIImpactFeedbackGenerator(style: .light).impactOccurred()

            if self.enrollSamples.count < 3 {
                self.enrollStep = self.enrollSamples.count + 1
                self.enrollHint = "已记录，请继续说出第 \(self.enrollStep)/3 遍「\(word)」"
                self.scheduleEnrollTimeout()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) {
                    guard self.enrolling else { return }
                    self.audioQueue.async { self.enrollCapturing = true }
                }
            } else {
                guard let prof = VoiceprintDSP.buildProfile(from: self.enrollSamples),
                      let data = try? JSONEncoder().encode(prof) else {
                    self.enrollError = "声纹生成失败，请重新录制"
                    self.cancelEnrollment()
                    return
                }
                UserDefaults.standard.set(data, forKey: Keys.voiceprintData)
                self.profile = prof
                self.hasVoiceprint = true
                self.voiceprintOnly = true
                self.lastScoreText = "已录入 3 遍声纹模板"
                AiwDiag.log("唤醒", "本人声纹录入完成（3 遍），已开启仅本人唤醒")
                self.finishEnrollment()
            }
        }
    }

    private func finishEnrollment() {
        enrollTimeoutWork?.cancel(); enrollTimeoutWork = nil
        audioQueue.sync {
            self.enrollCapturing = false
            self.enrollPCM.removeAll()
            self.enrollHeardVoice = false
        }
        if let eng = enrollEngine {
            eng.inputNode.removeTap(onBus: 0)
            if eng.isRunning { eng.stop() }
            enrollEngine = nil
        }
        enrolling = false
        enrollStep = 0
        enrollHint = ""
        level = 0
        if shouldOwnAudio {
            startEngine()
        } else {
            refreshState()
        }
    }

    func cancelEnrollment() {
        guard enrolling || enrollEngine != nil else { return }
        finishEnrollment()
    }

    // MARK: - Lifecycle integration

    func syncLifecycle() {
        DispatchQueue.main.async {
            if self.enabled && !self.enrolling {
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

    func yieldForExternalCall() {
        DispatchQueue.main.async {
            guard self.enabled || self.listening else { return }
            self.interrupted = true
            self.stopEngine(reason: "外部通话让路（微信/电话）", deactivate: true)
            if self.enabled && UIApplication.shared.applicationState != .active {
                LocationKeepAlive.shared.begin("外部通话期间暂停语音唤醒")
            }
            self.refreshState()
        }
    }

    /// v4.0.28: called every second by ExternalAudioGuard. The idle wake recorder is the lowest priority audio on the
    /// phone: on ANY sign of someone else's voice (WeChat call / 按住说话, phone, FaceTime, a VoIP app in front, other
    /// audio while Aiw is in the background, or our input going pure-zero / silent = the mic was taken) it releases the
    /// microphone at once, and only comes back after the signs are gone for VoiceAudioPolicy.wakeSettle seconds (with an
    /// exponential cooldown when the mic was taken from under us, since that is invisible otherwise).
    func arbiterTick(_ s: AudioSignals, mustYield: Bool, clearSince: TimeInterval?) {
        guard enabled, !enrolling, !pausedForCall, !pausedForSpeech else { return }
        if listening {
            if mustYield {
                yieldMic(reason: Self.yieldReason(s))
                return
            }
            let (sinceTap, zeroRun) = audioQueue.sync { () -> (TimeInterval, TimeInterval) in
                let tapAgo = self.lastTapUptime > 0 ? s.now - self.lastTapUptime : 0
                let z = self.zeroSince.map { s.now - $0 } ?? 0
                return (tapAgo, z)
            }
            if VoiceAudioPolicy.micLooksTaken(engineRunning: engine?.isRunning == true, sinceLastTap: sinceTap, zeroRun: zeroRun) {
                micStrikes += 1
                let wait = VoiceAudioPolicy.wakeBackoff(strikes: micStrikes)
                micCooldownUntil = s.now + wait
                yieldMic(reason: "麦克风被其他 App 占用（\(sinceTap >= 2 ? "无回调" : "输入全零")），\(Int(wait)) 秒后再试")
                return
            }
            if micStrikes > 0 && listeningSince > 0 && s.now - listeningSince > 120 { micStrikes = 0 }
            return
        }
        // released: come back only when nothing external is left (and the cooldown passed)
        guard interrupted else { return }   // only what we (or an interruption) released; other stops have their own paths
        guard !waitingForCharger, hasPermissions else { return }
        guard VoiceAudioPolicy.mayResume(clearSince: clearSince, now: s.now, settle: VoiceAudioPolicy.wakeSettle,
                                         cooldownUntil: micCooldownUntil) else { return }
        guard CallEngine.current == nil || CallEngine.current?.ended == true else { return }
        interrupted = false
        if shouldOwnAudio {
            AiwDiag.log("唤醒", "外部语音已结束（稳定 \(Int(VoiceAudioPolicy.wakeSettle)) 秒），恢复监听")
            startEngine()
        } else {
            refreshState()
        }
    }

    static func yieldReason(_ s: AudioSignals) -> String {
        if s.systemCall { return "系统/CallKit 通话" }
        if s.voipAppFront { return "前台是通话类 App（微信/QQ/会议/电话）" }
        if s.silenceHint { return "其他 App 独占音频" }
        if s.interruptedAt != nil { return "音频被打断" }
        if s.otherAudioPlaying { return "其他 App 正在出声" }
        return "外部语音"
    }

    /// v4.0.28: stop recording now and give the audio back; the background keep-alive falls back to the no-mic silent
    /// loop (or location while even that must yield)
    private func yieldMic(reason: String) {
        interrupted = true
        stopEngine(reason: "让出麦克风：\(reason)", deactivate: true)
        if UIApplication.shared.applicationState != .active {
            KeepAlive.shared.holdBackground(30)
            if KeepAlive.shared.wanted && !ExternalAudioGuard.shared.shouldYield(forMic: false) {
                KeepAlive.shared.start()   // silent .playback + .mixWithOthers, no microphone
            } else {
                LocationKeepAlive.shared.begin("语音唤醒让出麦克风（\(reason)）")
            }
        }
        refreshState()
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
            guard self.enabled else { self.stopEngine(reason: "已关闭", deactivate: true); self.refreshState(); return }
            if self.waitingForCharger {
                self.stopEngine(reason: "未充电，省电暂停", deactivate: true)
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
            guard let self = self, self.enabled, !self.enrolling, !self.pausedForCall, !self.pausedForSpeech,
                  let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
            if type == .began {
                self.interrupted = true
                KeepAlive.shared.holdBackground(30)
                ExternalAudioGuard.shared.noteInterruptionBegan("VoiceWake")
                self.stopEngine(reason: "用户使用语音/通话，退出麦克风", deactivate: true)
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("用户使用语音/通话，语音唤醒已退出")
                }
                self.refreshState()
            } else {
                // Wait 2.5 s and verify no new interruption began and no external call/audio is active
                let seq = ExternalAudioGuard.shared.interruptionSeq
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
                    guard let self = self, ExternalAudioGuard.shared.canResumeAfterSettle(expectedSeq: seq) else { return }
                    ExternalAudioGuard.shared.noteInterruptionEnded()
                    self.interrupted = false
                    if self.shouldOwnAudio {
                        self.startEngine()
                    } else {
                        self.refreshState()
                    }
                }
            }
        }
        nc.addObserver(forName: AVAudioSession.silenceSecondaryAudioHintNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, self.enabled, !self.enrolling,
                  let raw = n.userInfo?[AVAudioSessionSilenceSecondaryAudioHintTypeKey] as? UInt,
                  let type = AVAudioSession.SilenceSecondaryAudioHintType(rawValue: raw) else { return }
            if type == .begin {
                self.interrupted = true
                KeepAlive.shared.holdBackground(30)
                ExternalAudioGuard.shared.noteInterruptionBegan("VoiceWake(silenceHint)")
                self.stopEngine(reason: "外部语音占用，退出麦克风", deactivate: true)
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("外部语音占用，语音唤醒已退出")
                }
                self.refreshState()
            } else {
                let seq = ExternalAudioGuard.shared.interruptionSeq
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
                    guard let self = self, ExternalAudioGuard.shared.canResumeAfterSettle(expectedSeq: seq) else { return }
                    ExternalAudioGuard.shared.noteInterruptionEnded()
                    self.interrupted = false
                    if self.shouldOwnAudio {
                        self.startEngine()
                    } else {
                        self.refreshState()
                    }
                }
            }
        }
        nc.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, self.shouldOwnAudio, !self.interrupted,
                  let raw = n.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                  let reason = AVAudioSession.RouteChangeReason(rawValue: raw) else { return }
            // Never restart on .categoryChange (triggered when WeChat/Phone grabs .playAndRecord)
            if reason == .newDeviceAvailable || reason == .oldDeviceUnavailable {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                    guard let self = self, self.shouldOwnAudio, !self.interrupted else { return }
                    if self.engine?.isRunning != true { self.startEngine() }
                }
            }
        }
        nc.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.shouldOwnAudio else { return }
            AiwDiag.log("唤醒", "媒体服务重置，重启监听")
            self.stopEngine(reason: "媒体服务重置")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                self?.ensureListening()
            }
        }
        nc.addObserver(forName: .AVAudioEngineConfigurationChange, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.shouldOwnAudio, !self.interrupted else { return }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
                guard let self = self, self.shouldOwnAudio, !self.interrupted else { return }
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
            self.windowPCM.removeAll()
            self.loudFrames = 0
            self.windowActive = false
            self.lastTapUptime = ProcessInfo.processInfo.systemUptime   // the 2 s no-callback clock starts now
            self.zeroSince = nil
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
        listeningSince = ProcessInfo.processInfo.systemUptime
        error = ""
        interrupted = false
        LocationKeepAlive.shared.end("语音唤醒监听中")
        startWatchdog()
        refreshState()
        AiwDiag.log("唤醒", "已启动离线监听（词：\(phrases.joined(separator: "/"))，声纹：\(voiceprintActive ? "开" : "关")）")
    }

    private func stopEngine(reason: String?, keepWatchdog: Bool = false, deactivate: Bool = false) {
        if !keepWatchdog {
            watchdog?.invalidate()
            watchdog = nil
        }
        audioQueue.sync {
            self.endRecognitionWindowLocked()
            self.ring.removeAll()
            self.ringSeconds = 0
            self.windowPCM.removeAll()
            self.loudFrames = 0
            self.lastTapUptime = 0
            self.zeroSince = nil
        }
        if let eng = engine {
            eng.inputNode.removeTap(onBus: 0)
            if eng.isRunning { eng.stop() }
            engine = nil
        }
        if deactivate && !KeepAlive.shared.inCall {
            ExternalAudioGuard.shared.deactivateSession()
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
        watchdog = Timer.scheduledTimer(withTimeInterval: 10.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            if !self.enabled {
                self.watchdog?.invalidate(); self.watchdog = nil
                return
            }
            if self.interrupted || ExternalAudioGuard.shared.shouldYield(forMic: true) {
                // Never steal microphone back while interrupted by WeChat / Phone / external voice;
                // wait strictly for interruption .ended / CallKit end / silenceHint .end.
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
        let pureZero = Self.isPureZero(copy)
        let up = ProcessInfo.processInfo.systemUptime

        audioQueue.async { [weak self] in
            guard let self = self else { return }
            // v4.0.28: a running engine that delivers only exact zeros has lost the microphone to another app
            self.lastTapUptime = up
            if pureZero { if self.zeroSince == nil { self.zeroSince = up } } else { self.zeroSince = nil }
            let now = Date()
            if now.timeIntervalSince(self.lastLevelPush) >= 0.12 {
                self.lastLevelPush = now
                let lv = CGFloat(min(1.0, max(0.0, (20 * log10(max(rms, 1e-6)) + 55) / 45)))
                DispatchQueue.main.async { self.level = lv }
            }

            self.ring.append(copy)
            self.ringSeconds += dur
            while self.ringSeconds > self.maxRingSeconds && self.ring.count > 1 {
                let drop = self.ring.removeFirst()
                self.ringSeconds -= Double(drop.frameLength) / max(1.0, drop.format.sampleRate)
            }

            let thr = self.thresholdFor(self.noiseFloor)
            let isVoice = rms >= thr

            if !self.windowActive {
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
                self.appendWindowPCMLocked(copy)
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

    private func appendWindowPCMLocked(_ buf: AVAudioPCMBuffer) {
        let s16 = VoiceprintDSP.extract16k(buf)
        guard !s16.isEmpty else { return }
        windowPCM.append(contentsOf: s16)
        if windowPCM.count > maxWindowPCMSamples {
            windowPCM.removeFirst(windowPCM.count - maxWindowPCMSamples)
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
        windowPCM.removeAll()
        for b in ring {
            req.append(b)
            appendWindowPCMLocked(b)
        }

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
        let needVP = self.voiceprintActive
        let vpProfile = self.profile
        let vpThr = self.voiceprintThreshold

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

                            // Speaker voiceprint verification when enabled
                            if needVP, let prof = vpProfile {
                                let tailCount = min(self.windowPCM.count, 35200)   // last 2.2s containing wake word
                                let clip = Array(self.windowPCM.suffix(tailCount))
                                let score: Float
                                if let emb = VoiceprintDSP.extractEmbedding(samples16k: clip) {
                                    score = prof.score(against: emb)
                                } else {
                                    score = 0
                                }
                                let pct = String(format: "%.2f", score)
                                let thrStr = String(format: "%.2f", vpThr)
                                if score < vpThr {
                                    if now2.timeIntervalSince(self.lastRejectDate) > 1.5 {
                                        self.lastRejectDate = now2
                                        AiwDiag.log("唤醒", "声纹未通过（\(pct) < \(thrStr)），已忽略「\(hit)」")
                                        DispatchQueue.main.async {
                                            self.lastScoreText = "已拒绝（非本人 \(pct) < \(thrStr)）"
                                        }
                                    }
                                    self.endRecognitionWindowLocked()
                                    return
                                }
                                DispatchQueue.main.async {
                                    self.lastScoreText = "本人通过（相似度 \(pct)）"
                                }
                            }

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
        windowPCM.removeAll()
        DispatchQueue.main.async {
            if self.recognizing {
                self.recognizing = false
                self.refreshState()
            }
        }
    }

    // MARK: - Trigger Voice Call

    private func triggerWake(matched: String, heard: String) {
        if let cur = CallEngine.current, !cur.ended { return }
        lastTriggerAt = Date()
        stateText = "已唤醒「\(matched)」"
        AiwDiag.log("唤醒", "命中唤醒词「\(matched)」（识别：\(heard.prefix(30))），正在拉起\(openVideo ? "视频" : "语音")通话")

        pausedForCall = true
        stopEngine(reason: nil)

        if chime {
            AudioServicesPlaySystemSound(1113)
        }
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()

        let wantVideo = openVideo
        let wantUnlock = autoUnlock
        KeepAlive.shared.holdBackground(15)
        KeepAlive.shared.touchScreenAwake(seconds: 120)

        Task {
            // 1. If screen is off/locked and TrollStore is available, wake screen (and unlock only when switch is ON)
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

            // Safety net: if CallView didn't launch within 6s (e.g. stayed locked), resume wake listening
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            await MainActor.run {
                if CallEngine.current == nil || CallEngine.current?.ended == true {
                    self.pausedForCall = false
                    if self.shouldOwnAudio { self.startEngine() } else { self.refreshState() }
                }
            }
        }
    }

    /// v4.0.25: ready-to-paste URL for iOS Shortcuts 「获取 URL 内容」(runs on locked iPhone via "嘿 Siri，叫球球" without unlock prompt).
    func siriShortcutURL(video: Bool = false) -> String {
        let base = API.shared.server.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard !base.isEmpty, var comp = URLComponents(string: base + "/api/devices/wake_call") else { return "" }
        var q: [URLQueryItem] = []
        if !API.shared.token.isEmpty { q.append(URLQueryItem(name: "token", value: API.shared.token)) }
        let did = DeviceBridge.shared.deviceId
        if !did.isEmpty { q.append(URLQueryItem(name: "device_id", value: did)) }
        if video { q.append(URLQueryItem(name: "video", value: "1")) }
        comp.queryItems = q
        return comp.url?.absoluteString ?? ""
    }

    /// v4.0.25: invoked by DeviceBridge ("ui_wake_call") when the user says "嘿 Siri，叫球球" via Shortcuts.
    /// Waits briefly for Siri's overlay & audio session to dismiss, optionally runs AutoUnlock on a locked phone,
    /// brings Aiw to the foreground via TrollStore, and jumps straight into 球球 voice/video call.
    func handleRemoteWakeCall(_ args: [String: Any]) async -> [String: Any] {
        let wantVideo = (args["video"] as? Bool) ?? openVideo
        let reqUnlock = (args["unlock"] as? Bool) ?? true
        let rawDelay = (args["delay"] as? Double) ?? 1.8
        let delay = max(0.0, min(6.0, rawDelay))

        KeepAlive.shared.holdBackground(35)
        KeepAlive.shared.touchScreenAwake(seconds: 120)
        AiwDiag.log("唤醒", "收到 Siri 远程唤醒请求（视频：\(wantVideo ? "是" : "否")，锁屏自动解锁：\(siriAutoUnlock && reqUnlock ? "开" : "关")）")

        let wasLocked = (PhoneLock.locked == true)
        // Wait for Siri's banner / audio session to clear before reading SpringBoard or opening mic
        let waitSec = wasLocked ? delay : min(delay, 0.8)
        if waitSec > 0.05 {
            try? await Task.sleep(nanoseconds: UInt64(waitSec * 1_000_000_000))
        }

        // 1. If locked and Siri auto-unlock is enabled + AutoUnlock ready, wake & unlock safely via local Keychain
        var unlockNote = "already_unlocked"
        if UIControl.shared.available && PhoneLock.locked == true {
            if PhoneLock.screenOn == false {
                await UIControl.shared.wakeKey()
                try? await Task.sleep(nanoseconds: 450_000_000)
            }
            if reqUnlock && siriAutoUnlock && AutoUnlock.shared.enabled && AutoUnlock.shared.status.code == "on" {
                let res = await AutoUnlock.shared.attempt()
                let ok = (res["unlocked"] as? Bool) == true
                unlockNote = ok ? "unlocked" : ((res["reason"] as? String) ?? "failed")
                AiwDiag.log("唤醒", "Siri 唤醒自动解锁结果：\(ok ? "成功" : (res["error"] as? String ?? unlockNote))")
                if ok {
                    try? await Task.sleep(nanoseconds: 350_000_000)
                }
            } else {
                unlockNote = siriAutoUnlock ? "autounlock_not_ready" : "disabled"
                AiwDiag.log("唤醒", "手机处于锁屏，跳过自动解锁（\(unlockNote)）")
            }
        }

        // 2. Bring Aiw to foreground from Lock/Home/any other app via TrollStore launcher
        let inBg = await MainActor.run { UIApplication.shared.applicationState != .active }
        if inBg && UIControl.shared.available && PhoneLock.locked != true {
            let bid = Bundle.main.bundleIdentifier ?? "com.hackjown.aiworkstation"
            _ = try? await UIControl.shared.run("ui_open_app", ["bundle_id": bid, "verify": false])
            try? await Task.sleep(nanoseconds: 350_000_000)
        }

        // 3. Present CallView (or bring existing call back on screen)
        let activeCall = await MainActor.run { CallEngine.current != nil && CallEngine.current?.ended == false }
        await MainActor.run {
            ExternalAudioGuard.shared.noteInterruptionEnded()
            if self.chime && PhoneLock.locked != true {
                AudioServicesPlaySystemSound(1113)
            }
            if !activeCall {
                DeepLinks.shared.pending = .call(video: wantVideo)
                if UIApplication.shared.applicationState == .active {
                    NotificationCenter.default.post(name: .aiwOpenCall, object: nil, userInfo: ["video": wantVideo])
                } else {
                    let c = UNMutableNotificationContent()
                    c.title = "球球已唤醒"
                    c.body = "点此立即进入\(wantVideo ? "视频" : "语音")通话"
                    c.sound = .default
                    c.userInfo = ["deep": wantVideo ? "video" : "call"]
                    UNUserNotificationCenter.current().add(
                        UNNotificationRequest(identifier: "aiw.siri.wake.\(Int(Date().timeIntervalSince1970))", content: c, trigger: nil)
                    )
                }
            }
        }
        return ["ok": true, "unlocked": PhoneLock.locked == false, "unlock": unlockNote, "video": wantVideo]
    }

    func testTrigger() {
        triggerWake(matched: phrases.first ?? "球球", heard: "手动测试唤醒")
    }

    private func refreshState() {
        if enrolling { stateText = "正在录制声纹 (\(enrollStep)/3)"; return }
        if !enabled { stateText = "已关闭"; return }
        if !hasPermissions { stateText = "权限未开启"; return }
        if pausedForCall { stateText = "通话中暂停"; return }
        if pausedForSpeech { stateText = "语音输入中暂停"; return }
        if waitingForCharger { stateText = "待充电（省电暂停）"; return }
        if interrupted { stateText = "被打断，等待恢复"; return }
        if recognizing { stateText = "识别中…"; return }
        stateText = listening ? (voiceprintActive ? "监听中（本人声纹）" : "监听中") : "准备中"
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

    /// v4.0.28: every sample exactly 0 (a real microphone always has some noise floor)
    private static func isPureZero(_ buf: AVAudioPCMBuffer) -> Bool {
        let n = Int(buf.frameLength)
        guard n > 0 else { return false }
        if let ch = buf.floatChannelData?[0] {
            var peak: Float = 0
            vDSP_maxmgv(ch, 1, &peak, vDSP_Length(n))
            return peak == 0
        }
        if let ch = buf.int16ChannelData?[0] {
            for i in 0..<n where ch[i] != 0 { return false }
            return true
        }
        return false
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
    @ObservedObject private var unlock = AutoUnlock.shared
    @State private var logs: [String] = []
    @State private var copiedHint = ""

    var body: some View {
        Form {
            Section(header: Text("Siri 锁屏唤醒（推荐 · 省电高安全）"),
                    footer: Text("利用苹果原生「嘿 Siri」硬件声纹校验，无需常驻麦克风监听（零额外耗电、不显示橙点、不与微信冲突）。\n配置步骤：\n1. 下方「离线语音唤醒」可保持关闭；确认已开启「控制 iPhone 界面」与「自动解锁」并保存本机密码。\n2. 点上方复制地址，打开系统「快捷指令」新建名为「叫球球」的快捷指令，只添加 1 个操作「获取 URL 内容」并粘贴该地址。\n3. 锁屏时直接喊「嘿 Siri，叫球球」，iOS 不会提示先解锁，Aiw 收到后自动亮屏解锁并进入语音通话。")) {
                Toggle(isOn: $wake.siriAutoUnlock) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Siri 唤醒时自动解锁手机")
                        Text(unlock.enabled && unlock.status.code == "on"
                             ? "自动解锁已就绪 · 可锁屏直接进通话"
                             : "需先在「手机自动化 › 自动解锁」保存密码").font(.caption).foregroundColor(.secondary)
                    }
                }
                .tint(amber)
                Button {
                    let u = wake.siriShortcutURL(video: wake.openVideo)
                    if !u.isEmpty {
                        UIPasteboard.general.string = u
                        copiedHint = "已复制（含本机 Token，请仅粘贴到本机快捷指令）"
                    } else {
                        copiedHint = "请先连接 Aiw 服务器"
                    }
                } label: {
                    Label("复制 Siri 快捷指令地址（\(wake.openVideo ? "视频" : "语音")）", systemImage: "doc.on.doc")
                }
                if !copiedHint.isEmpty {
                    Text(copiedHint).font(.caption).foregroundColor(.secondary)
                }
            }

            Section(header: Text("内置离线语音唤醒（免 Siri）"),
                    footer: Text("开启后不经过 Siri，直接喊「球球」即可自动亮屏切回 Aiw 并进入语音通话（离线识别，音频不上传）。\n提示：iOS 后台监听时状态栏会显示橙色麦克风点；全天常开约多耗 5–12% 电量，可开启下方「仅充电时监听」省电。")) {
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
                if wake.listening || wake.enrolling {
                    HStack(spacing: 10) {
                        Image(systemName: wake.enrolling ? "person.wave.2.fill" : (wake.recognizing ? "waveform.badge.mic" : "mic.fill"))
                            .foregroundColor(wake.enrolling ? .red : (wake.recognizing ? amber : .green))
                        GeometryReader { geo in
                            ZStack(alignment: .leading) {
                                Capsule().fill(Color.secondary.opacity(0.18))
                                Capsule().fill(wake.enrolling ? Color.red : (wake.recognizing ? amber : Color.green))
                                    .frame(width: max(4, geo.size.width * wake.level))
                                    .animation(.linear(duration: 0.12), value: wake.level)
                            }
                        }.frame(height: 8)
                    }
                    if !wake.lastHeard.isEmpty && !wake.enrolling {
                        LabeledContent("刚听到", value: wake.lastHeard).font(.caption)
                    }
                }
            }

            Section(header: Text("本人声纹校验（防他人误唤醒）"),
                    footer: Text("录制 3 遍唤醒词提取本机离线声纹特征（不上传服务器）。命中唤醒词后相似度达标才放行；如本人偶尔被拒可调为「宽松」，如他人易触发可调为「严格」。")) {
                Toggle("仅本人声纹唤醒", isOn: $wake.voiceprintOnly)
                    .tint(amber)
                    .disabled(!wake.hasVoiceprint)
                if wake.enrolling {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            ProgressView().controlSize(.small)
                            Text("正在录制声纹（第 \(wake.enrollStep)/3 遍）").font(.subheadline.bold())
                        }
                        Text(wake.enrollHint).font(.caption).foregroundColor(.secondary)
                        Button("取消录制", role: .destructive) { wake.cancelEnrollment() }
                            .font(.caption)
                    }
                    .padding(.vertical, 4)
                } else {
                    Button {
                        wake.startEnrollment()
                    } label: {
                        Label(wake.hasVoiceprint ? "重新录制我的声音（3 遍）" : "录制我的声音（3 遍）",
                              systemImage: "person.wave.2")
                    }
                }
                if !wake.enrollError.isEmpty {
                    Text(wake.enrollError).font(.caption).foregroundColor(.red)
                }
                if wake.hasVoiceprint {
                    Picker("声纹严格度", selection: $wake.voiceprintStrictness) {
                        Text("宽松（0.78）").tag("loose")
                        Text("标准（0.84，推荐）").tag("medium")
                        Text("严格（0.89）").tag("strict")
                    }
                    if !wake.lastScoreText.isEmpty {
                        LabeledContent("最近比对", value: wake.lastScoreText).font(.caption)
                    }
                    Button("清除本人声纹", role: .destructive) { wake.clearVoiceprint() }
                }
            }

            Section(header: Text("唤醒词与行为"), footer: Text("多个唤醒词用逗号分隔。默认自带「球球」常见谐音容错，建议保持 2–4 个字最准确。")) {
                TextField("唤醒词（逗号分隔）", text: $wake.phrasesText)
                    .textInputAutocapitalization(.never)
                Picker("唤醒后进入", selection: $wake.openVideo) {
                    Text("语音通话").tag(false)
                    Text("视频通话").tag(true)
                }
                Picker("麦克风灵敏度", selection: $wake.sensitivity) {
                    Text("低（防误触）").tag("low")
                    Text("中（推荐）").tag("medium")
                    Text("高（远场）").tag("high")
                }
                Toggle("唤醒提示音", isOn: $wake.chime).tint(amber)
            }

            Section(header: Text("省电与锁屏"),
                    footer: Text(wake.autoUnlock && !wake.voiceprintActive
                                 ? "⚠ 当前未开启「仅本人声纹唤醒」，建议先录入声纹再开启锁屏自动解锁，避免他人喊唤醒词解锁手机。"
                                 : "开启「锁屏时尝试自动解锁进前台」且已在「自动解锁」里保存本机密码时，黑屏喊球球可自动亮屏解锁并直接进入通话界面；关闭则仅亮屏并通过通知进入。")) {
                Toggle("仅充电时监听（省电）", isOn: $wake.onlyCharging).tint(amber)
                Toggle(isOn: $wake.autoUnlock) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("锁屏时尝试自动解锁进前台")
                        Text(unlock.enabled && unlock.status.code == "on"
                             ? "自动解锁已就绪"
                             : "需先在「手机自动化 › 自动解锁」保存密码").font(.caption).foregroundColor(.secondary)
                    }
                }
                .tint(amber)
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
        .onChange(of: wake.lastScoreText) { _ in logs = AiwDiag.lines("唤醒", last: 20) }
        .onDisappear { wake.cancelEnrollment() }
    }
}
