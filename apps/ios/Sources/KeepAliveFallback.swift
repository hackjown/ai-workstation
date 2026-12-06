import Foundation
import UIKit
import CoreLocation
import AVFoundation
import CallKit

/// v4.0.22 排查信息 log shared by 自动解锁 and the background keep-alive: a small ring buffer in UserDefaults (≤200 lines),
/// shown in 设置 › 📱 手机自动化 / 例程 › 自动解锁与后台保活（也在 设置 › 设备能力、全面控制电话 页，和对话页右上角「＋」› 例程 › 📱 手机自动化） and appended to 全面控制电话 › 自检. Never put a passcode,
/// a digit position or a tap point in here.
enum AiwDiag {
    private static let key = "aiw.diag.lines"
    private static let lock = NSLock()
    static func log(_ area: String, _ msg: String) {
        let df = DateFormatter(); df.dateFormat = "MM-dd HH:mm:ss"
        let line = "\(df.string(from: Date())) [\(area)] \(msg)"
        lock.lock(); defer { lock.unlock() }
        var lines = UserDefaults.standard.stringArray(forKey: key) ?? []
        lines.append(line)
        if lines.count > 200 { lines.removeFirst(lines.count - 200) }
        UserDefaults.standard.set(lines, forKey: key)
    }
    static func lines(_ area: String? = nil, last n: Int = 60) -> [String] {
        let all = UserDefaults.standard.stringArray(forKey: key) ?? []
        let f = area.map { a in all.filter { $0.contains("[\(a)]") } } ?? all
        return Array(f.suffix(n))
    }
    static func clear() { UserDefaults.standard.removeObject(forKey: key) }
}

/// v4.0.22 background keep-alive fallback (idea from Poki's BackgroundKeeper; own code). The silent mixable audio loop
/// (KeepAlive) is what keeps aiw running in the background. An AVAudioSession interruption (an incoming call, Siri,
/// another app taking the audio) stops it, and iOS may suspend aiw before the interruption ends. While the loop is
/// down, low-accuracy location updates (UIBackgroundModes location, allowsBackgroundLocationUpdates,
/// pausesLocationUpdatesAutomatically = false) keep the process alive; they stop as soon as the loop plays again.
/// Battery: 3 km accuracy, 1 km distance filter (cell / Wi-Fi only, no GPS), and only for the gap.
/// Not authorized (or the user switched the fallback off): skipped, the loop's own recovery is unchanged.
final class LocationKeepAlive: NSObject, CLLocationManagerDelegate {
    static let shared = LocationKeepAlive()
    private var mgr: CLLocationManager?
    private(set) var active = false
    private(set) var reason = ""
    private var since: Date?
    private var watchdog: Timer?

    /// 设置 switch, on by default (it does nothing without location permission)
    var enabled: Bool {
        get { UserDefaults.standard.object(forKey: "aiw.keepalive.location") as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "aiw.keepalive.location"); if !newValue { end("已关闭定位兜底") } }
    }

    private func manager() -> CLLocationManager {
        if let m = mgr { return m }
        let m = CLLocationManager()
        m.delegate = self
        m.desiredAccuracy = kCLLocationAccuracyThreeKilometers
        m.distanceFilter = 1000
        m.pausesLocationUpdatesAutomatically = false
        m.activityType = .other
        mgr = m
        return m
    }

    private var cachedAuth: CLAuthorizationStatus = .notDetermined
    /// on main: asks the manager; elsewhere (自检 on a background queue): the last value seen on main
    var authorization: CLAuthorizationStatus {
        if Thread.isMainThread { cachedAuth = manager().authorizationStatus }
        return cachedAuth
    }
    var authText: String {
        switch authorization {
        case .authorizedAlways: return "始终允许"
        case .authorizedWhenInUse: return "使用 App 期间（后台可能无法启动，建议改为「始终」）"
        case .denied: return "已拒绝"
        case .restricted: return "受限制"
        default: return "未询问"
        }
    }

    /// ask once, gracefully: When-in-use first, then (when the user taps again) Always. Main thread, foreground only.
    func requestPermission() {
        DispatchQueue.main.async {
            let m = self.manager()
            switch m.authorizationStatus {
            case .notDetermined: m.requestWhenInUseAuthorization()
            case .authorizedWhenInUse: m.requestAlwaysAuthorization()
            default: break
            }
        }
    }
    /// first-time ask when 控制 iPhone 界面 / 全面控制电话 is switched on (in the app, so a prompt can show)
    func requestIfUndetermined() {
        DispatchQueue.main.async {
            guard self.enabled, self.manager().authorizationStatus == .notDetermined,
                  UIApplication.shared.applicationState == .active else { return }
            self.manager().requestWhenInUseAuthorization()
        }
    }

    /// the audio loop went down: hold aiw with location until it plays again
    func begin(_ why: String) {
        DispatchQueue.main.async {
            guard !self.active else { return }
            guard self.enabled else { AiwDiag.log("保活", "音频保活中断（\(why)），定位兜底已关闭，跳过"); return }
            let m = self.manager()
            let st = m.authorizationStatus
            guard st == .authorizedAlways || st == .authorizedWhenInUse else {
                AiwDiag.log("保活", "音频保活中断（\(why)），没有定位权限（\(self.authText)），跳过定位兜底"); return
            }
            m.allowsBackgroundLocationUpdates = true
            m.showsBackgroundLocationIndicator = false
            m.startUpdatingLocation()
            self.active = true; self.reason = why; self.since = Date()
            AiwDiag.log("保活", "音频保活中断（\(why)）→ 临时开启定位保活（低精度）\(st == .authorizedWhenInUse ? "；仅使用期间授权，后台可能无效" : "")")
            self.watchdog?.invalidate()
            // the interruption-ended notification does not always come: retry the audio loop every 30 s
            self.watchdog = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { _ in KeepAlive.shared.tryResumeAudio("定时重试") }
        }
    }

    /// the audio loop plays again (or keep-alive was stopped): stop location
    func end(_ why: String) {
        DispatchQueue.main.async {
            self.watchdog?.invalidate(); self.watchdog = nil
            guard self.active else { return }
            self.mgr?.stopUpdatingLocation()
            self.mgr?.allowsBackgroundLocationUpdates = false
            let secs = Int(Date().timeIntervalSince(self.since ?? Date()))
            self.active = false; self.reason = ""; self.since = nil
            AiwDiag.log("保活", "\(why) → 停止定位保活（持续 \(secs) 秒）")
        }
    }

    var statusText: String {
        if !enabled { return "定位兜底：已关闭" }
        if active { return "定位兜底：运行中（\(reason)）" }
        return "定位兜底：待命 · 定位权限 \(authText)"
    }

    func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {}   // position unused
    func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        AiwDiag.log("保活", "定位保活出错：\((error as NSError).code)")
    }
    func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        AiwDiag.log("保活", "定位权限：\(authText)")
    }
}

/// v4.0.25 外部通话/音频让路守卫：防止 Aiw 的后台音频保活（KeepAlive）、离线语音唤醒（VoiceWake）或后台通话
/// 抢占微信语音/视频通话、系统电话、FaceTime 等应用的音频会话（导致微信提示「当前被其他应用占用，通话已暂停」）。
///
/// 判断依据（任一成立即让路，绝不调用 AVAudioSession.setActive(true)）：
/// 1. CXCallObserver 存在未结束的系统/CallKit 通话；
/// 2. AVAudioSession.secondaryAudioShouldBeSilencedHint == true（微信/QQ/腾讯会议等非 CallKit VoIP 正在通话）；
/// 3. 后台收到系统音频打断（.began）且尚未结束（或其它 App 仍在播放/占用音频，isOtherAudioPlaying == true）。
/// 让路期间保持 LocationKeepAlive 低功耗定位保活，不碰 AVAudioSession；等外部通话/打断真正结束后再恢复。
final class ExternalAudioGuard: NSObject, CXCallObserverDelegate {
    static let shared = ExternalAudioGuard()
    private let callObserver = CXCallObserver()
    private(set) var externalInterrupted = false
    private(set) var lastBeganAt: Date = .distantPast
    /// Monotonic counter bumped on every interruption .began so delayed .ended resumes cancel if another .began arrives.
    private(set) var interruptionSeq: Int = 0

    private override init() {
        super.init()
        callObserver.setDelegate(self, queue: .main)
    }

    /// True when a phone call, FaceTime, or CallKit VoIP call is active.
    var hasActiveSystemCall: Bool {
        callObserver.calls.contains { !$0.hasEnded }
    }

    /// True when an external app (WeChat voice/video, FaceTime, phone call, voice message, etc.) owns voice/audio
    /// and Aiw MUST stay completely off AVAudioSession until the system explicitly notifies that the interruption ended.
    func shouldYield(forMic: Bool) -> Bool {
        if hasActiveSystemCall { return true }
        if externalInterrupted { return true }
        let ses = AVAudioSession.sharedInstance()
        if ses.secondaryAudioShouldBeSilencedHint { return true }
        if forMic && UIApplication.shared.applicationState != .active && ses.isOtherAudioPlaying {
            return true
        }
        return false
    }

    /// Safe to resume audio only when no active call/other audio is present and no new interruption began during the settle delay.
    func canResumeAfterSettle(expectedSeq: Int) -> Bool {
        guard interruptionSeq == expectedSeq else { return false }
        if hasActiveSystemCall { return false }
        let ses = AVAudioSession.sharedInstance()
        if ses.secondaryAudioShouldBeSilencedHint || ses.isOtherAudioPlaying { return false }
        return true
    }

    /// Called by KeepAlive / VoiceWake / CallEngine on AVAudioSession.interruptionNotification (.began) or silenceHint (.begin).
    func noteInterruptionBegan(_ source: String) {
        interruptionSeq += 1
        externalInterrupted = true
        lastBeganAt = Date()
        AiwDiag.log("保活", "检测到外部语音/通话（\(source)），立即退出音频/麦克风让路")
    }

    /// Called ONLY on verified interruption (.ended), CallKit call end, silenceHint (.end), or safe foreground return.
    func noteInterruptionEnded() {
        externalInterrupted = false
    }

    /// Release AVAudioSession cleanly so WeChat / Phone immediately regains exclusive mic & speaker.
    func deactivateSession() {
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall) {
        if !call.hasEnded {
            noteInterruptionBegan("系统/VoIP 通话开始")
            KeepAlive.shared.yieldForExternalCall()
            VoiceWake.shared.yieldForExternalCall()
            CallEngine.current?.yieldForSystemCall()
        } else if !hasActiveSystemCall {
            let seq = interruptionSeq
            // All CallKit calls ended: clear flag and gently resume after a settle delay if no new interruption began
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
                guard let self = self, self.canResumeAfterSettle(expectedSeq: seq) else { return }
                self.noteInterruptionEnded()
                if let cur = CallEngine.current, !cur.ended {
                    cur.resumeAfterSystemCall()
                } else if UIApplication.shared.applicationState != .active {
                    KeepAlive.shared.resumeAfterExternalAudio("系统通话结束")
                } else {
                    VoiceWake.shared.ensureListening()
                }
            }
        }
    }
}
