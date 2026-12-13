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
        if lines.count > 400 { lines.removeFirst(lines.count - 400) }   // v4.0.40: 200 -> 400
        UserDefaults.standard.set(lines, forKey: key)
    }
    static func lines(_ area: String? = nil, last n: Int = 60) -> [String] {
        let all = UserDefaults.standard.stringArray(forKey: key) ?? []
        let f = area.map { a in all.filter { $0.contains("[\(a)]") } } ?? all
        return Array(f.suffix(n))
    }
    static func clear() { UserDefaults.standard.removeObject(forKey: key) }
    /// v4.0.28: drop one area's lines (the removed offline voice wake's [唤醒] log)
    static func removeArea(_ area: String) {
        lock.lock(); defer { lock.unlock() }
        guard let all = UserDefaults.standard.stringArray(forKey: key) else { return }
        let kept = all.filter { !$0.contains("[\(area)]") }
        if kept.count != all.count { UserDefaults.standard.set(kept, forKey: key) }
    }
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
            // the interruption-ended notification does not always come: retry the audio loop every 20 s (coalesced)
            let w = Timer(timeInterval: 20, repeats: true) { _ in KeepAlive.shared.tryResumeAudio("定时重试") }
            w.tolerance = 5
            RunLoop.main.add(w, forMode: .common)
            self.watchdog = w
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

/// v4.0.25 外部通话/音频让路守卫：防止 Aiw 的后台静音保活（KeepAlive）或球球通话抢占微信语音/视频通话、系统电话、
/// FaceTime 等应用的音频会话（导致微信提示「当前被其他应用占用，通话已暂停」）。
///
/// v4.0.28：决策全部在 VoiceAudioPolicy（纯函数）。这里只采样信号并轮询（tick），因为：可混音会话在微信通话开始时
/// 收不到打断，silenceSecondaryAudioHint 通知只发给前台 App，打断 .ended 也经常不来。
/// - 采样：CXCallObserver、secondaryAudioShouldBeSilencedHint、isOtherAudioPlaying、未结束的打断（带时间，不再永久锁死）、
///   巨魔前台 App（微信/QQ/会议/电话…）、Aiw 是否在前台。
/// - 轮询只在「静音保活在跑/让路待恢复」或「球球语音通话进行中」时运行，其余时间计时器完全停止（updatePolling）；
///   亮屏每 1 秒、锁屏每 3 秒。静音保活遇真实通话退出、迹象消失稳定后恢复；球球通话由 CallEngine.checkMic 用同一份信号。
/// 让路期间保持 LocationKeepAlive 低功耗定位保活；绝不在外部迹象存在时调用 setActive(true)。
final class ExternalAudioGuard: NSObject, CXCallObserverDelegate {
    static let shared = ExternalAudioGuard()
    private let callObserver = CXCallObserver()
    /// uptime of the last interruption .began that has not ended (nil = none); expires per VoiceAudioPolicy
    private(set) var interruptedAt: TimeInterval?
    var externalInterrupted: Bool { interruptedAt != nil }
    private(set) var lastBeganAt: Date = .distantPast
    /// Monotonic counter bumped on every interruption .began so delayed .ended resumes cancel if another .began arrives.
    private(set) var interruptionSeq: Int = 0
    private var ticker: Timer?
    private var tickerInterval: TimeInterval = 0
    private var loopClearSince: TimeInterval?
    private var lastFront: String?
    private var lastFrontAt: TimeInterval = 0
    private(set) var lastSignals = AudioSignals()

    private override init() {
        super.init()
        callObserver.setDelegate(self, queue: .main)
        updatePolling()
    }

    /// True when a phone call, FaceTime, or CallKit VoIP call is active.
    var hasActiveSystemCall: Bool {
        callObserver.calls.contains { !$0.hasEnded }
    }

    private var uptime: TimeInterval { ProcessInfo.processInfo.systemUptime }

    /// the frontmost app via TrollStore SpringBoardServices (cached ~1 s; nil without TrollStore)
    private func frontBundle() -> String? {
        let now = uptime
        if now - lastFrontAt < 0.9 { return lastFront }
        lastFrontAt = now
        lastFront = nil
        // SpringBoardServices C RPC only (cheap, thread-safe); no AX fallback in a 1 s poll
        typealias Front = @convention(c) () -> Unmanaged<CFString>?
        if UIControl.shared.available,
           let f: Front = UIControl.sym("SBSCopyFrontmostApplicationDisplayIdentifier",
                                        ["/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices"]),
           let cf = f()?.takeRetainedValue() {
            let b = cf as String
            lastFront = b.isEmpty ? nil : b
        }
        return lastFront
    }

    /// v4.0.28: one snapshot of everything that says "someone else is using voice" (main thread)
    func sample() -> AudioSignals {
        let ses = AVAudioSession.sharedInstance()
        let fg = UIApplication.shared.applicationState == .active
        var s = AudioSignals()
        s.systemCall = hasActiveSystemCall
        s.silenceHint = ses.secondaryAudioShouldBeSilencedHint
        s.otherAudioPlaying = ses.isOtherAudioPlaying
        s.interruptedAt = interruptedAt
        s.foreground = fg
        s.voipAppFront = fg ? false : VoiceAudioPolicy.isVoipApp(frontBundle())
        s.now = uptime
        lastSignals = s
        return s
    }

    /// True when an external app (WeChat voice/video, FaceTime, phone call, etc.) owns voice/audio and the silent
    /// no-mic keep-alive loop must stay out of the way.
    func shouldYield() -> Bool {
        let s = Thread.isMainThread ? sample() : lastSignals
        return VoiceAudioPolicy.silentLoopMustYield(s)
    }

    /// Safe to resume audio only when no active call/other audio is present and no new interruption began during the settle delay.
    func canResumeAfterSettle(expectedSeq: Int) -> Bool {
        guard interruptionSeq == expectedSeq else { return false }
        if hasActiveSystemCall { return false }
        let ses = AVAudioSession.sharedInstance()
        if ses.secondaryAudioShouldBeSilencedHint || ses.isOtherAudioPlaying { return false }
        return true
    }

    /// Called by KeepAlive / CallEngine on AVAudioSession.interruptionNotification (.began) or silenceHint (.begin).
    func noteInterruptionBegan(_ source: String) {
        interruptionSeq += 1
        interruptedAt = uptime
        lastBeganAt = Date()
        AiwDiag.log("保活", "检测到外部语音/通话（\(source)），立即退出音频/麦克风让路")
        updatePolling()
    }

    /// Called on verified interruption (.ended), CallKit call end, silenceHint (.end), safe foreground return,
    /// or by tick() once the latch expired (an .ended that never came).
    func noteInterruptionEnded() {
        interruptedAt = nil
    }

    /// Release AVAudioSession cleanly so WeChat / Phone immediately regains exclusive mic & speaker.
    func deactivateSession() {
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    // MARK: v4.0.28 poll — only while the silent keep-alive or a 球球 call is running

    /// nil = nobody needs the poll (no silent keep-alive, no live 球球 call); else 1 s, or 3 s while the phone is locked
    private var wantedPollInterval: TimeInterval? {
        let callLive = CallEngine.current.map { !$0.ended } ?? false
        let locked = PhoneLock.locked ?? !UIApplication.shared.isProtectedDataAvailable
        return VoiceAudioPolicy.guardPollInterval(keepAliveActive: KeepAlive.shared.active, callLive: callLive, locked: locked)
    }

    /// (Re)start, retune or completely stop the poll timer. Called whenever keep-alive / call state changes.
    func updatePolling() {
        let go = {
            guard let iv = self.wantedPollInterval else { self.stopTicker(); return }
            if self.ticker != nil && self.tickerInterval == iv { return }
            self.ticker?.invalidate()
            let t = Timer(timeInterval: iv, repeats: true) { [weak self] _ in self?.tick() }
            t.tolerance = iv * 0.2
            RunLoop.main.add(t, forMode: .common)
            self.ticker = t
            self.tickerInterval = iv
        }
        if Thread.isMainThread { go() } else { DispatchQueue.main.async(execute: go) }
    }

    private func stopTicker() {
        ticker?.invalidate()
        ticker = nil
        tickerInterval = 0
        loopClearSince = nil
    }

    private func tick() {
        // nothing to arbitrate (no keep-alive, no call): stop the timer entirely
        guard let iv = wantedPollInterval else { stopTicker(); return }
        if iv != tickerInterval { updatePolling() }   // locked ↔ unlocked: 1 s ↔ 3 s
        let ka = KeepAlive.shared
        ka.touchHeartbeatIfNeeded()
        var s = sample()
        if interruptedAt != nil && VoiceAudioPolicy.interruptionLatchExpired(s) {
            AiwDiag.log("保活", "打断一直没有结束通知，外部语音迹象已消失 → 解除让路")
            noteInterruptionEnded()
            s.interruptedAt = nil
            lastSignals = s
        }
        let loopBlocked = VoiceAudioPolicy.silentLoopMustYield(s)
        loopClearSince = VoiceAudioPolicy.nextClearSince(loopClearSince, blocked: loopBlocked, now: s.now)
        ka.arbiterTick(s, mustYield: loopBlocked, clearSince: loopClearSince)
    }

    func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall) {
        if !call.hasEnded {
            noteInterruptionBegan("系统/VoIP 通话开始")
            KeepAlive.shared.yieldForExternalCall()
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
                }
            }
        }
    }
}
