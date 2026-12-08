import Foundation
import SwiftUI
import UIKit
import CallKit
import Contacts
import AVFoundation
import SQLite3
import Darwin

/// v4.0.12 全面控制电话（巨魔方案 1）：
/// - 实时来电监听：CXCallObserver + TelephonyUtilities.framework (TUCallCenter, 动态加载 + AIWObjCTry 兜底防闪退)
/// - 陌生来电智能策略：关闭 / 仅黑名单 / 拦截全部陌生来电（通讯录与白名单放行）/ 陌生来电自动接听并免提外放语音提示或自定义录音
/// - 完整通话控制：拨号、接听、挂断/拒接、静音/取消静音、切换免提/听筒、发送 DTMF 按键音（客服转人工）
/// - 通话记录读取：通过巨魔 root helper (aiwhelper callhistory) 读取系统 CallHistory.storedata
final class PhoneControl: NSObject, ObservableObject, CXCallObserverDelegate, AVSpeechSynthesizerDelegate, AVAudioPlayerDelegate {
    static let shared = PhoneControl()

    enum ScreenMode: String, CaseIterable, Identifiable {
        case off = "off"
        case blacklist = "blacklist"
        case blockStranger = "block_stranger"
        case autoAnswerPlay = "auto_answer_play"

        var id: String { rawValue }
        var label: String {
            switch self {
            case .off: return "关闭自动拦截"
            case .blacklist: return "仅拦截黑名单"
            case .blockStranger: return "拦截全部陌生来电"
            case .autoAnswerPlay: return "陌生来电自动接听并免提播报/放录音"
            }
        }
        var shortDesc: String {
            switch self {
            case .off: return "所有来电正常响铃，只响应手动/AI 指令"
            case .blacklist: return "命中黑名单号码或号段前缀时自动挂断"
            case .blockStranger: return "不在通讯录且不在白名单的陌生号码自动挂断，并推送摘要给 AIW"
            case .autoAnswerPlay: return "陌生来电自动接听并切免提，播放你录制的录音或文字提示（注意：会外放）"
            }
        }
    }

    struct CallLogEntry: Codable, Identifiable {
        let id: String
        let number: String
        let action: String   // blocked / auto_answered / allowed
        let reason: String
        let at: Double
        /// v4.0.22: the full trace for 排查信息 (entitlement, CX, every TU poll, hang-up attempts); old logs decode as nil
        var detail: String? = nil
    }

    /// v4.0.22: what one incoming call went through (q only), shown in full when its 拦截记录 row is tapped
    final class CallDiag {
        let cxUUID: String
        let started = Date()
        var lines: [String] = []
        var polls = 0
        var lastReport = ""
        var hangup = "未尝试挂断"
        init(cxUUID: String) { self.cxUUID = cxUUID }
        func add(_ line: String) { lines.append(String(format: "+%.2fs ", Date().timeIntervalSince(started)) + line) }
        func render(header: String) -> String {
            ([header, "CX 通话 UUID：\(cxUUID)", "TU 轮询次数：\(polls)", "挂断：\(hangup)", "—— 过程 ——"] + lines)
                .joined(separator: "\n")
        }
    }

    @Published var mode: ScreenMode = .off
    @Published var blacklist: [String] = []
    @Published var whitelist: [String] = []
    @Published var greetingText: String = "您好，机主现在不方便接听，如果是快递或外卖请放在门口或驿站，推销请勿打扰，重要事项请发短信，谢谢。"
    @Published var autoHangupAfterPlay: Bool = true
    /// v4.0.17: 黑名单始终拦截 - the blacklist works in every mode (also 关闭), default on
    @Published var blacklistAlways: Bool = true
    @Published var logs: [CallLogEntry] = []
    @Published var isRecordingGreeting: Bool = false
    @Published var isPlayingTest: Bool = false
    @Published var hasCustomRecording: Bool = false
    /// v4.0.22 实验：TU 取不到通话时改用 CoreTelephony 旧私有函数（_CTCallCopyAllCalls / CTCallCopyAddress / CTCallDisconnect）
    @Published var ctFallback: Bool = false

    private let observer = CXCallObserver()
    private let q = DispatchQueue(label: "aiw.phonecontrol", qos: .userInitiated)
    private let synth = AVSpeechSynthesizer()
    private var greetingPlayer: AVAudioPlayer?
    private var greetingRecorder: AVAudioRecorder?
    private var monitoring = false
    private var handledCallUUIDs: Set<String> = []
    private var shouldHangupAfterSpeech = false
    private var tuLoaded = false
    private var tuCenter: NSObject?          // v4.0.17: created once on main at startMonitoring (main thread only)
    private var polling: Set<String> = []    // v4.0.17: CXCall uuids whose TU call is being polled (q only)
    private var diags: [String: CallDiag] = [:]   // v4.0.22: per CXCall uuid (q only)

    private let kMode = "phone_ctrl_mode"
    private let kBlack = "phone_ctrl_blacklist"
    private let kWhite = "phone_ctrl_whitelist"
    private let kGreet = "phone_ctrl_greeting"
    private let kAutoHangup = "phone_ctrl_auto_hangup"
    private let kLogs = "phone_ctrl_logs"
    private let kBlackAlways = "phone_ctrl_black_always"
    private let kCTFallback = "phone_ctrl_ct_fallback"

    var greetingFileURL: URL {
        let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first!
        return docs.appendingPathComponent("aiw_call_greeting.m4a")
    }

    private override init() {
        super.init()
        synth.delegate = self
        loadConfig()
    }

    // MARK: - Persistence
    private func loadConfig() {
        let ud = UserDefaults.standard
        if let raw = ud.string(forKey: kMode), let m = ScreenMode(rawValue: raw) { mode = m }
        blacklist = ud.stringArray(forKey: kBlack) ?? []
        whitelist = ud.stringArray(forKey: kWhite) ?? []
        if let g = ud.string(forKey: kGreet), !g.isEmpty { greetingText = g }
        if ud.object(forKey: kAutoHangup) != nil { autoHangupAfterPlay = ud.bool(forKey: kAutoHangup) }
        if ud.object(forKey: kBlackAlways) != nil { blacklistAlways = ud.bool(forKey: kBlackAlways) }
        ctFallback = ud.bool(forKey: kCTFallback)
        if let d = ud.data(forKey: kLogs), let arr = try? JSONDecoder().decode([CallLogEntry].self, from: d) {
            logs = arr
        }
        hasCustomRecording = FileManager.default.fileExists(atPath: greetingFileURL.path)
    }

    func saveConfig() {
        let ud = UserDefaults.standard
        ud.set(mode.rawValue, forKey: kMode)
        ud.set(blacklist, forKey: kBlack)
        ud.set(whitelist, forKey: kWhite)
        ud.set(greetingText, forKey: kGreet)
        ud.set(autoHangupAfterPlay, forKey: kAutoHangup)
        ud.set(blacklistAlways, forKey: kBlackAlways)
        ud.set(ctFallback, forKey: kCTFallback)
        if let d = try? JSONEncoder().encode(Array(logs.prefix(50))) { ud.set(d, forKey: kLogs) }
        hasCustomRecording = FileManager.default.fileExists(atPath: greetingFileURL.path)
    }

    // MARK: - Monitoring
    /// v4.0.17: screening is on when a mode is set, or when 黑名单始终拦截 is on and the blacklist has entries
    var screeningActive: Bool { mode != .off || (blacklistAlways && !blacklist.isEmpty) }

    func startMonitoring() {
        guard !monitoring else { return }
        monitoring = true
        observer.setDelegate(self, queue: q)
        _ = loadTelephonyUtilities()
        // v4.0.17: create TUCallCenter on the main thread now (its first sharedInstance often has an empty call list and
        // it only starts posting status notifications once it exists), so the first ring already finds the call
        onMain { () -> Void in
            _ = self.tuCallCenter()
            _ = self.tuCallsMain()
        }
        let nc = NotificationCenter.default
        for name in ["TUCallCenterCallStatusChangedInternalNotification", "TUCallCenterCallStatusChangedNotification"] {
            nc.addObserver(self, selector: #selector(onTUCallChanged(_:)), name: Notification.Name(name), object: nil)
        }
    }

    func stopMonitoring() {
        guard monitoring else { return }
        monitoring = false
        observer.setDelegate(nil, queue: nil)
        NotificationCenter.default.removeObserver(self)
    }

    @objc private func onTUCallChanged(_ n: Notification) {
        q.async {
            // v4.0.22: a TU status change while a CXCall rings is the fastest moment to read its number
            if let id = self.polling.first, let d = self.diags[id] {
                d.add("收到 TU 通知 \(n.name.rawValue)")
                let r = self.evaluateIncomingCalls(cxUUID: id, lastTry: false, diag: d)
                if r == .handled || r == .skipped { self.polling.remove(id) }
            } else {
                _ = self.evaluateIncomingCalls()
            }
        }
    }

    func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall) {
        let id = call.uuid.uuidString
        if call.hasEnded {
            handledCallUUIDs.remove(id)
            polling.remove(id)
            if let d = diags.removeValue(forKey: id) { d.add("CX：通话结束") }
            return
        }
        // v4.0.17: CXCall is the ringing signal (!outgoing, !connected, !ended); the TUCall is then polled every
        // 200 ms for up to ~3 s (it often appears a moment later, with its number filled in later still)
        if !call.isOutgoing && !call.hasConnected && !polling.contains(id) {
            guard DeviceBridge.shared.enabled("phone.control"), screeningActive else { return }
            polling.insert(id)
            KeepAlive.shared.holdBackground(10)
            // v4.0.22: CXCallObserver (public) is the reliable ring signal; look at TU right away, then keep polling
            let d = CallDiag(cxUUID: id)
            d.add("CXCallObserver 看到来电（outgoing=\(call.isOutgoing) connected=\(call.hasConnected)）")
            diags[id] = d
            pollIncoming(cxUUID: id, attempt: 0)
        }
    }

    /// v4.0.17: one look at the TU calls; again 200 ms later until handled, the call stopped ringing or ~3 s passed
    private func pollIncoming(cxUUID: String, attempt: Int) {
        q.asyncAfter(deadline: .now() + (attempt == 0 ? 0 : 0.2)) {
            guard self.polling.contains(cxUUID) else { return }
            let d = self.diags[cxUUID] ?? CallDiag(cxUUID: cxUUID)
            self.diags[cxUUID] = d
            let stillRinging = self.observer.calls.contains { $0.uuid.uuidString == cxUUID && !$0.hasConnected && !$0.hasEnded }
            if !stillRinging { self.polling.remove(cxUUID); d.add("CX：已不在响铃（接通/结束），停止轮询"); return }
            var r = self.evaluateIncomingCalls(cxUUID: cxUUID, lastTry: attempt >= 14, diag: d)
            if r == .notFound && attempt >= 14 && self.ctFallback {
                r = self.evaluateViaCoreTelephony(diag: d)
            }
            if r != .notFound || attempt >= 14 {
                self.polling.remove(cxUUID)
                if r == .notFound {
                    let ent = Self.callServicesEntitlement()
                    self.recordEvent(number: "未知号码", action: "diag",
                                     reason: "来电约 3 秒内没从系统电话服务（TUCallCenter）取到响铃的通话，共查 \(attempt + 1) 次，未能判断是否拦截"
                                        + (ent.ok ? "" : "（本安装包缺少 callservicesd 通话权限，点开看详情）"),
                                     notify: false, detail: d.render(header: self.diagHeader()))
                }
                return
            }
            self.pollIncoming(cxUUID: cxUUID, attempt: attempt + 1)
        }
    }

    // MARK: - TelephonyUtilities Private API Bridge (safe ObjC @try, main thread)
    private func loadTelephonyUtilities() -> Bool {
        if tuLoaded { return true }
        let h1 = dlopen("/System/Library/PrivateFrameworks/TelephonyUtilities.framework/TelephonyUtilities", RTLD_NOW | RTLD_GLOBAL)
        let h2 = dlopen("/System/Library/Frameworks/CoreTelephony.framework/CoreTelephony", RTLD_NOW | RTLD_GLOBAL)
        tuLoaded = (h1 != nil || h2 != nil)
        return tuLoaded
    }

    /// v4.0.17: every TUCallCenter / TUCall call runs on the main thread (TelephonyUtilities is not thread safe; the
    /// 4.0.9 crash was AX on a background thread). Already on main: run inline, never sync onto main (deadlock).
    private func onMain<T>(_ body: () -> T) -> T {
        if Thread.isMainThread { return body() }
        return DispatchQueue.main.sync(execute: body)
    }

    private func safeObjC<T>(_ body: () -> T) -> (T?, String?) {
        var result: T?
        var nsErr: NSString?
        _ = AIWObjCTry({ result = body() }, &nsErr)
        return (result, nsErr as String?)
    }

    /// call on main only
    private func tuCallCenter() -> NSObject? {
        _ = loadTelephonyUtilities()
        if let cc = tuCenter { return cc }
        let (obj, _) = safeObjC { () -> NSObject? in
            guard let cls = NSClassFromString("TUCallCenter") as? NSObject.Type else { return nil }
            let sel = NSSelectorFromString("sharedInstance")
            guard cls.responds(to: sel), let u = cls.perform(sel) else { return nil }
            return u.takeUnretainedValue() as? NSObject
        }
        tuCenter = obj ?? nil
        return tuCenter
    }

    /// call on main only
    private func tuCallsMain() -> [NSObject] { tuSnapshotMain(cxUUID: nil).0 }

    /// v4.0.22: every TUCallCenter source of calls, each counted in the report (which ones exist, how many each gave,
    /// which were nil), so 排查信息 shows exactly where the call list came up empty. Call on main only.
    private func tuSnapshotMain(cxUUID: String?) -> ([NSObject], String) {
        guard NSClassFromString("TUCallCenter") != nil else { return ([], "TUCallCenter 类未加载") }
        guard let cc = tuCallCenter() else { return ([], "TUCallCenter.sharedInstance = nil") }
        var out: [NSObject] = []
        var rep: [String] = []
        func add(_ objs: [NSObject]) { for o in objs where !out.contains(where: { $0 === o }) { out.append(o) } }
        let (_, err) = safeObjC { () -> Void in
            for name in ["currentAudioAndVideoCalls", "currentCalls", "displayedCalls", "currentAudioCalls", "incomingCalls"] {
                let sel = NSSelectorFromString(name)
                guard cc.responds(to: sel) else { rep.append("\(name)=无此方法"); continue }
                let arr = cc.perform(sel)?.takeUnretainedValue() as? [NSObject]
                rep.append("\(name)=\(arr.map { String($0.count) } ?? "nil")")
                add(arr ?? [])
            }
            for name in ["incomingCall", "frontmostCall"] {
                let sel = NSSelectorFromString(name)
                guard cc.responds(to: sel) else { rep.append("\(name)=无此方法"); continue }
                let c = cc.perform(sel)?.takeUnretainedValue() as? NSObject
                rep.append("\(name)=\(c == nil ? "nil" : "有")")
                if let c = c { add([c]) }
            }
            // TUCallStatusRinging = 4: callsWithStatus:(int) / callWithStatus:(int) need an int argument (IMP cast)
            typealias IntArgFn = @convention(c) (NSObject, Selector, Int32) -> Unmanaged<AnyObject>?
            for name in ["callsWithStatus:", "callWithStatus:"] {
                let sel = NSSelectorFromString(name)
                guard cc.responds(to: sel), let imp = class_getMethodImplementation(type(of: cc), sel) else {
                    rep.append("\(name)(4)=无此方法"); continue
                }
                let v = unsafeBitCast(imp, to: IntArgFn.self)(cc, sel, 4)?.takeUnretainedValue()
                if let arr = v as? [NSObject] { rep.append("\(name)(4)=\(arr.count)"); add(arr) }
                else if let c = v as? NSObject { rep.append("\(name)(4)=有"); add([c]) }
                else { rep.append("\(name)(4)=nil") }
            }
            // the CXCall uuid is the TUCall's callUUID / uniqueProxyIdentifier for cellular calls
            if let id = cxUUID {
                for name in ["callWithCallUUID:", "callWithUniqueProxyIdentifier:"] {
                    let sel = NSSelectorFromString(name)
                    guard cc.responds(to: sel) else { rep.append("\(name)=无此方法"); continue }
                    var c = cc.perform(sel, with: id)?.takeUnretainedValue() as? NSObject
                    if c == nil { c = cc.perform(sel, with: id.lowercased())?.takeUnretainedValue() as? NSObject }
                    rep.append("\(name)=\(c == nil ? "nil" : "有")")
                    if let c = c { add([c]) }
                }
            }
        }
        if let err = err { rep.append("异常：\(err.prefix(80))") }
        return (out, "TU 共 \(out.count) 通：" + rep.joined(separator: " "))
    }

    private func tuCalls() -> [NSObject] { onMain { self.tuCallsMain() } }
    private func tuSnapshot(cxUUID: String?) -> ([NSObject], String) { onMain { self.tuSnapshotMain(cxUUID: cxUUID) } }

    /// v4.0.17: one property of a private object, only if its getter exists, inside @try; nil when it cannot be read
    private func prop(_ o: NSObject, _ keys: [String]) -> Any? {
        for k in keys {
            guard o.responds(to: NSSelectorFromString(k)) else { continue }
            var v: Any?
            var nsErr: NSString?
            _ = AIWObjCTry({ v = o.value(forKey: k) }, &nsErr)
            if nsErr == nil, let v = v, !(v is NSNull) { return v }
        }
        return nil
    }
    private func propString(_ o: NSObject, _ keys: [String]) -> String {
        if let s = prop(o, keys) as? String { return s }
        if let s = prop(o, keys) as? NSString { return s as String }
        return ""
    }
    private func propBool(_ o: NSObject, _ keys: [String]) -> Bool? {
        if let n = prop(o, keys) as? NSNumber { return n.boolValue }
        if let b = prop(o, keys) as? Bool { return b }
        return nil
    }
    private func propInt(_ o: NSObject, _ keys: [String]) -> Int? {
        if let n = prop(o, keys) as? NSNumber { return n.intValue }
        if let i = prop(o, keys) as? Int { return i }
        return nil
    }

    /// v4.0.17: each key read on its own (it used to be one @try for all: one missing key gave [:], status 0, never a
    /// match). Runs on main.
    private func callInfo(_ call: NSObject) -> [String: Any] {
        onMain { () -> [String: Any] in
            var info: [String: Any] = [:]
            var number = ""
            var src = ""
            var missing: [String] = []   // v4.0.22: which keys came back nil, for 排查信息
            let handleObj = prop(call, ["handle"]) as? NSObject
            if handleObj == nil { missing.append("handle") }
            if let h = handleObj {
                for k in ["normalizedValue", "value"] {
                    let v = propString(h, [k])
                    if v.contains(where: { $0.isNumber }) { number = v; src = "handle.\(k)"; break }
                }
            }
            if number.isEmpty {
                for k in ["destinationID", "callerNameFromNetwork", "displayName"] {
                    let v = propString(call, [k])
                    if v.contains(where: { $0.isNumber }) { number = v; src = k; break }
                }
            }
            if number.isEmpty { missing.append("号码(handle.normalizedValue/value/destinationID/callerNameFromNetwork/displayName)") }
            info["number"] = number
            info["number_source"] = src
            info["display_name"] = propString(call, ["displayName", "callerNameFromNetwork"])
            info["uuid"] = propString(call, ["callUUID", "uniqueProxyIdentifier"])
            if let st = propInt(call, ["status", "callStatus"]) { info["status"] = st } else { missing.append("status") }   // 1 active 2 held 3 dialing 4 ringing 5 disconnecting 6 disconnected
            if let v = propBool(call, ["isIncoming", "incoming"]) { info["incoming"] = v } else { missing.append("isIncoming") }
            if let v = propBool(call, ["isOutgoing", "outgoing"]) { info["outgoing"] = v }
            if let v = propBool(call, ["isConnected", "hasConnected", "connected"]) { info["connected"] = v }
            if let v = propBool(call, ["isUplinkMuted", "uplinkMuted"]) { info["muted"] = v }
            info["missing"] = missing
            return info
        }
    }

    /// v4.0.17: ringing = status 4, or incoming and not connected and not disconnecting/ended
    private func isRinging(_ info: [String: Any]) -> Bool {
        let st = info["status"] as? Int
        if st == 4 { return true }
        if let st = st, [1, 2, 5, 6].contains(st) { return false }
        let inc = (info["incoming"] as? Bool) ?? ((info["outgoing"] as? Bool).map { !$0 } ?? false)
        let conn = (info["connected"] as? Bool) ?? false
        return inc && !conn
    }

    // MARK: - Screening Logic
    static func normalizeNumber(_ raw: String) -> String {
        var digits = raw.filter { $0.isNumber || $0 == "+" }
        if digits.hasPrefix("+86") { digits = String(digits.dropFirst(3)) }
        else if digits.hasPrefix("0086") { digits = String(digits.dropFirst(4)) }
        else if digits.hasPrefix("+") { digits = String(digits.dropFirst()) }
        return digits
    }

    private func matchesList(_ normalized: String, list: [String]) -> String? {
        guard !normalized.isEmpty else { return nil }
        for item in list {
            let n = Self.normalizeNumber(item)
            if n.isEmpty { continue }
            if normalized == n || normalized.hasPrefix(n) || (normalized.count >= 7 && normalized.hasSuffix(n) && n.count >= 7) {
                return item
            }
        }
        return nil
    }

    private func isInContacts(_ normalized: String) -> Bool {
        guard !normalized.isEmpty else { return false }
        let status = CNContactStore.authorizationStatus(for: .contacts)
        guard status == .authorized else { return false }
        let store = CNContactStore()
        let keys: [CNKeyDescriptor] = [CNContactPhoneNumbersKey as CNKeyDescriptor]
        var found = false
        let req = CNContactFetchRequest(keysToFetch: keys)
        try? store.enumerateContacts(with: req) { contact, stop in
            for p in contact.phoneNumbers {
                let cn = Self.normalizeNumber(p.value.stringValue)
                if !cn.isEmpty && (cn == normalized || (cn.count >= 7 && normalized.count >= 7 && cn.suffix(8) == normalized.suffix(8))) {
                    found = true
                    stop.pointee = true
                    break
                }
            }
        }
        return found
    }

    enum EvalResult { case handled, skipped, notFound, noNumber }

    /// Runs on q. TU calls are read on main (callInfo / tuCalls hop there).
    @discardableResult
    private func evaluateIncomingCalls(cxUUID: String? = nil, lastTry: Bool = true, diag: CallDiag? = nil) -> EvalResult {
        guard DeviceBridge.shared.enabled("phone.control"), screeningActive else {
            diag?.add("跳过：全面控制电话未开启或没有拦截规则"); return .skipped
        }
        let (calls, report) = tuSnapshot(cxUUID: cxUUID)
        if let d = diag {
            d.polls += 1
            if report != d.lastReport { d.add("第 \(d.polls) 次查 TU：\(report)"); d.lastReport = report }
        }
        var ringing: (NSObject, [String: Any])?
        for c in calls {
            let info = callInfo(c)
            if let d = diag, d.polls == 1 || lastTry {
                let miss: [String] = (info["missing"] as? [String]) ?? []
                let st: String = (info["status"] as? Int).map { String($0) } ?? "nil"
                let inc: String = (info["incoming"] as? Bool).map { $0 ? "true" : "false" } ?? "nil"
                let srcRaw: String = (info["number_source"] as? String) ?? ""
                let src: String = srcRaw.isEmpty ? "无" : srcRaw
                let missText: String = miss.isEmpty ? "" : " 取不到：" + miss.joined(separator: "、")
                d.add("TU 通话：status=" + st + " incoming=" + inc + " 号码来源=" + src + missText)
            }
            if isRinging(info) { ringing = (c, info); break }
        }
        if ringing == nil, cxUUID != nil {
            // CXCallObserver says it rings: the one incoming, not connected TU call is it even without a status
            let cands = calls.map { ($0, callInfo($0)) }.filter {
                (($0.1["incoming"] as? Bool) ?? false) && !(($0.1["connected"] as? Bool) ?? false)
            }
            if cands.count == 1 { ringing = cands[0] }
        }
        guard let found = ringing else { return .notFound }
        let call = found.0, info = found.1
        let foundNum: String = (info["number"] as? String) ?? ""
        diag?.add("找到响铃的 TU 通话，号码=" + (foundNum.isEmpty ? "（空）" : foundNum))
        let uid = (info["uuid"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? cxUUID ?? UUID().uuidString
        guard !handledCallUUIDs.contains(uid) else { return .skipped }
        let rawNumber = (info["number"] as? String) ?? ""
        let norm = Self.normalizeNumber(rawNumber)
        if norm.isEmpty && !lastTry { return .noNumber }   // the number often arrives a moment later: look again
        let detailFor: () -> String? = { diag.map { $0.render(header: self.diagHeader()) } }

        // Whitelist always allowed
        if matchesList(norm, list: whitelist) != nil {
            handledCallUUIDs.insert(uid)
            return .handled
        }
        if let hit = matchesList(norm, list: blacklist) {
            handledCallUUIDs.insert(uid)
            let (ok, how) = disconnectTUCall(call)
            diag?.hangup = how
            diag?.add("命中黑名单 \(hit)，挂断：\(how)")
            recordEvent(number: rawNumber.isEmpty ? "未知号码" : rawNumber, action: ok ? "blocked" : "block_failed",
                        reason: "命中黑名单 \(hit)（\(how)）", detail: detailFor())
            if ok { verifyHungUp(uid: uid, number: rawNumber, hit: hit) }
            return .handled
        }
        if mode == .off || mode == .blacklist {
            handledCallUUIDs.insert(uid)
            if norm.isEmpty && !blacklist.isEmpty {
                recordEvent(number: "未知/隐藏号码", action: "diag", reason: "取不到来电号码（已试 handle.normalizedValue / value / destinationID / callerNameFromNetwork），无法匹配黑名单", notify: false, detail: detailFor())
            }
            return .handled
        }
        if isInContacts(norm) {
            handledCallUUIDs.insert(uid)
            return .handled
        }
        // Stranger call!
        handledCallUUIDs.insert(uid)
        let displayNum = rawNumber.isEmpty ? "未知/隐藏号码" : rawNumber
        if mode == .blockStranger {
            let (ok, how) = disconnectTUCall(call)
            diag?.hangup = how
            recordEvent(number: displayNum, action: ok ? "blocked" : "block_failed", reason: "陌生来电自动拦截（\(how)）", detail: detailFor())
        } else if mode == .autoAnswerPlay {
            _ = answerTUCall(call)
            recordEvent(number: displayNum, action: "auto_answered", reason: "陌生来电自动接听并免提播报")
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                self.setSpeaker(true)
                self.playGreeting(text: nil, hangupAfter: self.autoHangupAfterPlay)
            }
        }
        return .handled
    }

    /// v4.0.17: 0.8 s after a blacklist hang-up: still ringing -> try disconnectAllCalls once and say so in the log
    private func verifyHungUp(uid: String, number: String, hit: String) {
        q.asyncAfter(deadline: .now() + 0.8) {
            let still = self.tuCalls().contains {
                let i = self.callInfo($0)
                return ((i["uuid"] as? String) ?? "") == uid && self.isRinging(i)
            }
            guard still else { return }
            let ok: Bool = self.onMain { () -> Bool in
                guard let cc = self.tuCallCenter() else { return false }
                let (r, _) = self.safeObjC { () -> Bool in
                    let sel = NSSelectorFromString("disconnectAllCalls")
                    if cc.responds(to: sel) { _ = cc.perform(sel); return true }
                    return false
                }
                return r ?? false
            }
            self.recordEvent(number: number.isEmpty ? "未知号码" : number, action: ok ? "blocked" : "block_failed",
                             reason: "命中黑名单 \(hit)：首次挂断后仍在响铃，已改用 disconnectAllCalls\(ok ? "" : "（不可用）")", notify: false)
        }
    }

    private func recordEvent(number: String, action: String, reason: String, notify: Bool = true, detail: String? = nil) {
        let now = Date().timeIntervalSince1970
        let entry = CallLogEntry(id: UUID().uuidString, number: number, action: action, reason: reason, at: now, detail: detail)
        DispatchQueue.main.async {
            self.logs.insert(entry, at: 0)
            if self.logs.count > 50 { self.logs = Array(self.logs.prefix(50)) }
            self.saveConfig()
        }
        NSLog("aiw phone: \(action) \(number) \(reason)")
        guard notify else { return }
        DeviceBridge.shared.sendPhoneEvent([
            "number": number,
            "action": action,
            "reason": reason,
            "at": now,
        ])
    }

    // MARK: - v4.0.22 排查 / 自检

    /// SecTaskCopyValueForEntitlement on our own task (Security.framework, no public iOS header: dlsym).
    /// (readable, value): readable=false when the SecTask functions could not be found.
    static func entitlementValue(_ key: String) -> (Bool, Any?) {
        typealias CreateFn = @convention(c) (CFAllocator?) -> Unmanaged<AnyObject>?
        typealias CopyFn = @convention(c) (AnyObject, CFString, UnsafeMutablePointer<Unmanaged<CFError>?>?) -> Unmanaged<AnyObject>?
        guard let h = dlopen("/System/Library/Frameworks/Security.framework/Security", RTLD_NOW),
              let c = dlsym(h, "SecTaskCreateFromSelf"), let v = dlsym(h, "SecTaskCopyValueForEntitlement") else { return (false, nil) }
        guard let task = unsafeBitCast(c, to: CreateFn.self)(nil)?.takeRetainedValue() else { return (false, nil) }
        return (true, unsafeBitCast(v, to: CopyFn.self)(task, key as CFString, nil)?.takeRetainedValue())
    }

    static func describeEntitlement(_ key: String) -> String {
        let (readable, v) = entitlementValue(key)
        guard readable else { return "\(key)：无法读取（SecTask 不可用）" }
        guard let v = v else { return "\(key)：没有" }
        if let arr = v as? [Any] { return "\(key)：数组 [\(arr.map { "\($0)" }.joined(separator: ", "))]" }
        if let n = v as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() { return "\(key)：\(n.boolValue ? "true" : "false")（布尔）" }
        return "\(key)：\(v)"
    }

    /// ok = callservicesd entitlement is an array that holds access-calls and modify-calls (what callservicesd checks)
    static func callServicesEntitlement() -> (ok: Bool, text: String) {
        let key = "com.apple.telephonyutilities.callservicesd"
        let (readable, v) = entitlementValue(key)
        let text = describeEntitlement(key)
        guard readable else { return (true, text) }   // cannot tell: do not claim it is missing
        if let arr = v as? [String], arr.contains("access-calls"), arr.contains("modify-calls") { return (true, text) }
        return (false, text + " ✗ 需要数组且含 access-calls / modify-calls，否则系统电话服务不给本 App 任何通话")
    }

    /// the lines every 排查信息 starts with
    func diagHeader() -> String {
        let info = Bundle.main.infoDictionary ?? [:]
        let ver = "\(info["CFBundleShortVersionString"] ?? "?") (\(info["CFBundleVersion"] ?? "?"))"
        let ent = Self.callServicesEntitlement()
        return [
            "App \(ver) · iOS \(UIDevice.current.systemVersion)",
            "权限 " + ent.text,
            "TelephonyUtilities 已加载：\(tuLoaded ? "是" : "否") · TUCallCenter 类：\(NSClassFromString("TUCallCenter") != nil ? "有" : "无") · 实例：\(tuCenter != nil ? "有" : "无")",
            "CXCallObserver 当前通话数：\(observer.calls.count) · 监听中：\(monitoring ? "是" : "否") · CoreTelephony 备用：\(ctFallback ? "开" : "关")",
        ].joined(separator: "\n")
    }

    private func callBool(_ target: AnyObject, _ name: String) -> Bool? {
        let sel = NSSelectorFromString(name)
        guard let cls = object_getClass(target), class_respondsToSelector(cls, sel),
              let imp = class_getMethodImplementation(cls, sel) else { return nil }
        typealias F = @convention(c) (AnyObject, Selector) -> Bool
        var r: Bool?
        var err: NSString?
        _ = AIWObjCTry({ r = unsafeBitCast(imp, to: F.self)(target, sel) }, &err)
        return err == nil ? r : nil
    }

    /// 自检: entitlement + TU reachability without a call. Safe from any thread (TU parts hop to main).
    func selfCheck() -> String {
        _ = loadTelephonyUtilities()
        var out: [String] = ["【全面控制电话 自检】", diagHeader(), "", "—— 权限 ——"]
        for k in ["com.apple.telephonyutilities.callservicesd", "com.apple.coretelephony.Calls.allow",
                  "com.apple.CommCenter.fine-grained", "platform-application", "com.apple.private.security.no-sandbox"] {
            out.append(Self.describeEntitlement(k))
        }
        out.append("")
        out.append("—— 系统电话服务（TUCallCenter）——")
        let tuLines: [String] = onMain { () -> [String] in
            var l: [String] = []
            guard let cc = self.tuCallCenter() else { l.append("TUCallCenter.sharedInstance 取不到 ✗"); return l }
            l.append("TUCallCenter.sharedInstance：有 ✓")
            let sels = ["currentCalls", "incomingCall", "callsWithStatus:", "callWithCallUUID:", "disconnectCall:", "disconnectAllCalls", "answerCall:"]
            l.append("方法：" + sels.map { "\($0)\(cc.responds(to: NSSelectorFromString($0)) ? "✓" : "✗")" }.joined(separator: " "))
            if let has = self.callBool(cc, "hasCurrentCalls") { l.append("hasCurrentCalls=\(has)") }
            l.append(self.tuSnapshotMain(cxUUID: nil).1 + "（没有来电时为 0 属正常）")
            // providers / capabilities come from callservicesd over XPC: present = the daemon talks to us
            var providers = "取不到"
            let (_, perr) = self.safeObjC { () -> Void in
                let pmSel = NSSelectorFromString("providerManager")
                guard cc.responds(to: pmSel), let pm = cc.perform(pmSel)?.takeUnretainedValue() as? NSObject else { return }
                let tp = pm.responds(to: NSSelectorFromString("telephonyProvider")) ? pm.perform(NSSelectorFromString("telephonyProvider"))?.takeUnretainedValue() : nil
                let list = pm.responds(to: NSSelectorFromString("providers")) ? pm.perform(NSSelectorFromString("providers"))?.takeUnretainedValue() as? [Any] : nil
                providers = "telephonyProvider=\(tp == nil ? "nil" : "有") providers=\(list.map { String($0.count) } ?? "nil")"
            }
            l.append("通话提供方（callservicesd 下发）：\(providers)\(perr != nil ? " 异常 \(perr!.prefix(60))" : "")")
            if let capCls = NSClassFromString("TUCallCapabilities") {
                let caps = ["supportsTelephonyCalls", "supportsPrimaryCalling", "isTelephonyAvailable"].compactMap { n -> String? in
                    self.callBool(capCls as AnyObject, n).map { "\(n)=\($0)" }
                }
                l.append("TUCallCapabilities：\(caps.isEmpty ? "无可读项" : caps.joined(separator: " "))")
            }
            return l
        }
        out += tuLines
        out.append("")
        out.append("—— 其它 ——")
        let ct = coreTelephonySymbols()
        out.append("CoreTelephony 旧函数：_CTCallCopyAllCalls\(ct.copyAll != nil ? "✓" : "✗") CTCallCopyAddress\(ct.copyAddress != nil ? "✓" : "✗") CTCallDisconnect\(ct.disconnect != nil ? "✓" : "✗") CTCallGetStatus\(ct.getStatus != nil ? "✓" : "✗")")
        out.append("phone.control 开关：\(DeviceBridge.shared.enabled("phone.control") ? "开" : "关") · 拦截生效：\(screeningActive ? "是" : "否") · 后台保活：\(KeepAlive.shared.running ? "运行中" : "未运行")")
        out.append("黑名单 \(blacklist.count) 条 · 白名单 \(whitelist.count) 条 · 模式：\(mode.label)")
        out.append("后台保活兜底：\(LocationKeepAlive.shared.statusText)")   // v4.0.22
        let keep = AiwDiag.lines("保活", last: 10)
        if !keep.isEmpty { out.append("保活记录："); out += keep }
        out.append("")
        let ent = Self.callServicesEntitlement()
        if !ent.ok {
            out.append("结论：✗ 当前安装包的 callservicesd 权限不对（旧版是 true），系统电话服务不会把来电交给本 App，所以拦截不到。请安装 4.0.22 及以后的安装包。")
        } else if !tuLines.contains(where: { $0.contains("sharedInstance：有") }) {
            out.append("结论：✗ 系统电话服务（TUCallCenter）不可用，无法拦截。")
        } else {
            out.append("结论：权限和系统电话服务看起来正常。没有来电时只能查到这里；请用一个黑名单号段的来电实测，再点开拦截记录看详情。")
        }
        return out.joined(separator: "\n")
    }

    // MARK: - v4.0.22 CoreTelephony 备用（实验，默认关）
    private struct CTSyms {
        let copyAll: UnsafeMutableRawPointer?, copyAddress: UnsafeMutableRawPointer?
        let disconnect: UnsafeMutableRawPointer?, getStatus: UnsafeMutableRawPointer?
    }
    private func coreTelephonySymbols() -> CTSyms {
        let h = dlopen("/System/Library/Frameworks/CoreTelephony.framework/CoreTelephony", RTLD_NOW | RTLD_GLOBAL)
        return CTSyms(copyAll: dlsym(h, "_CTCallCopyAllCalls"), copyAddress: dlsym(h, "CTCallCopyAddress"),
                      disconnect: dlsym(h, "CTCallDisconnect"), getStatus: dlsym(h, "CTCallGetStatus"))
    }

    /// Old private CoreTelephony C API (iOS 4-12 era tweaks). Only runs when the user turned it on and every symbol
    /// exists; signatures are the long-published ones but untested on current iOS, hence opt-in. Runs on q.
    private func evaluateViaCoreTelephony(diag: CallDiag) -> EvalResult {
        let ct = coreTelephonySymbols()
        guard let pAll = ct.copyAll, let pAddr = ct.copyAddress, let pDisc = ct.disconnect else {
            diag.add("CoreTelephony 备用：系统里没有这些函数，跳过"); return .notFound
        }
        typealias CopyAllFn = @convention(c) () -> Unmanaged<CFArray>?
        typealias CopyAddrFn = @convention(c) (CFAllocator?, UnsafeRawPointer) -> Unmanaged<CFString>?
        typealias DiscFn = @convention(c) (UnsafeRawPointer) -> Void
        typealias StatusFn = @convention(c) (UnsafeRawPointer) -> Int32
        guard let arr = unsafeBitCast(pAll, to: CopyAllFn.self)()?.takeRetainedValue() else {
            diag.add("CoreTelephony 备用：_CTCallCopyAllCalls 返回空"); return .notFound
        }
        let n = CFArrayGetCount(arr)
        diag.add("CoreTelephony 备用：\(n) 通")
        for i in 0..<n {
            guard let raw = CFArrayGetValueAtIndex(arr, i) else { continue }
            let st = ct.getStatus.map { unsafeBitCast($0, to: StatusFn.self)(raw) }
            if let st = st, st != 4 { continue }   // kCTCallStatusIncoming (ringing) = 4
            let number: String = unsafeBitCast(pAddr, to: CopyAddrFn.self)(nil, raw).map { $0.takeRetainedValue() as String } ?? ""
            let norm = Self.normalizeNumber(number)
            diag.add("CoreTelephony 备用：status=\(st.map { String($0) } ?? "?") 号码=\(number.isEmpty ? "（空）" : number)")
            guard !norm.isEmpty, !handledCallUUIDs.contains(diag.cxUUID) else { continue }
            handledCallUUIDs.insert(diag.cxUUID)
            if matchesList(norm, list: whitelist) != nil { return .handled }
            let hit = matchesList(norm, list: blacklist)
            let stranger = hit == nil && mode == .blockStranger && !isInContacts(norm)
            guard hit != nil || stranger else { return .handled }
            unsafeBitCast(pDisc, to: DiscFn.self)(raw)
            diag.hangup = "已用 CTCallDisconnect 挂断（CoreTelephony 备用，结果未回读）"
            recordEvent(number: number, action: "blocked",
                        reason: hit.map { "命中黑名单 \($0)（CoreTelephony 备用挂断）" } ?? "陌生来电自动拦截（CoreTelephony 备用挂断）",
                        detail: diag.render(header: diagHeader()))
            return .handled
        }
        return .notFound
    }

    // MARK: - Call Control Primitives (main thread, @try)
    private func answerTUCall(_ call: NSObject) -> Bool {
        onMain { () -> Bool in
            guard let cc = self.tuCallCenter() else { return false }
            let (ok, _) = self.safeObjC { () -> Bool in
                let sel = NSSelectorFromString("answerCall:")
                if cc.responds(to: sel) { _ = cc.perform(sel, with: call); return true }
                let sel2 = NSSelectorFromString("answerCallWithHoldFrontmostCall:")
                if cc.responds(to: sel2) { _ = cc.perform(sel2, with: call); return true }
                return false
            }
            return ok ?? false
        }
    }

    /// v4.0.17: (ok, which selector) - tries disconnectCall:, the call's own disconnect, disconnectCurrentCallAndActivateHeld,
    /// then disconnectAllCalls; the name goes into 拦截记录 so a failure can be traced
    private func disconnectTUCall(_ call: NSObject) -> (Bool, String) {
        onMain { () -> (Bool, String) in
            guard let cc = self.tuCallCenter() else { return (false, "TUCallCenter 不可用") }
            var tried: [String] = []
            let attempts: [(String, () -> Bool)] = [
                ("disconnectCall:", {
                    let sel = NSSelectorFromString("disconnectCall:")
                    guard cc.responds(to: sel) else { return false }
                    _ = cc.perform(sel, with: call); return true
                }),
                ("TUCall.disconnect", {
                    let sel = NSSelectorFromString("disconnect")
                    guard call.responds(to: sel) else { return false }
                    _ = call.perform(sel); return true
                }),
                ("disconnectCurrentCallAndActivateHeld", {
                    let sel = NSSelectorFromString("disconnectCurrentCallAndActivateHeld")
                    guard cc.responds(to: sel) else { return false }
                    _ = cc.perform(sel); return true
                }),
                ("disconnectAllCalls", {
                    let sel = NSSelectorFromString("disconnectAllCalls")
                    guard cc.responds(to: sel) else { return false }
                    _ = cc.perform(sel); return true
                }),
            ]
            for (name, f) in attempts {
                let (r, err) = self.safeObjC(f)
                if r == true && err == nil { return (true, "已用 \(name) 挂断") }
                tried.append(err != nil ? "\(name) 异常 \(err!.prefix(60))" : "\(name) 不可用")
            }
            return (false, "挂断失败：" + tried.joined(separator: "；"))
        }
    }

    func dial(number: String) -> (Bool, String) {
        let cleaned = number.filter { $0.isNumber || "+*#,;".contains($0) }
        guard !cleaned.isEmpty else { return (false, "号码为空") }
        // Try TUCallCenter first (direct dial without confirmation dialog when entitled), fallback to tel://
        let direct: Bool = onMain { () -> Bool in   // v4.0.17: TelephonyUtilities on the main thread only
            guard let cc = self.tuCallCenter() else { return false }
            let (ok, _) = self.safeObjC { () -> Bool in
                if let reqCls = NSClassFromString("TUDialRequest") as? NSObject.Type,
                   let hCls = NSClassFromString("TUHandle") as? NSObject.Type,
                   let pmSel = Optional(NSSelectorFromString("providerManager")),
                   cc.responds(to: pmSel),
                   let pm = cc.perform(pmSel)?.takeUnretainedValue() as? NSObject,
                   let tpSel = Optional(NSSelectorFromString("telephonyProvider")),
                   pm.responds(to: tpSel),
                   let prov = pm.perform(tpSel)?.takeUnretainedValue() as? NSObject {
                    let hAlloc = hCls.perform(NSSelectorFromString("alloc"))?.takeUnretainedValue() as? NSObject
                    let hInit = NSSelectorFromString("initWithType:value:")
                    let reqAlloc = reqCls.perform(NSSelectorFromString("alloc"))?.takeUnretainedValue() as? NSObject
                    let reqInit = NSSelectorFromString("initWithProvider:")
                    if let reqObj = reqAlloc, reqObj.responds(to: reqInit),
                       let req = reqObj.perform(reqInit, with: prov)?.takeUnretainedValue() as? NSObject {
                        if let hObj = hAlloc, hObj.responds(to: hInit) {
                            typealias InitFn = @convention(c) (NSObject, Selector, Int, NSString) -> NSObject?
                            if let imp = class_getMethodImplementation(hCls, hInit) {
                                let fn = unsafeBitCast(imp, to: InitFn.self)
                                if let handle = fn(hObj, hInit, 2 /* PhoneNumber */, cleaned as NSString) {
                                    req.setValue(handle, forKey: "handle")
                                }
                            }
                        }
                        let dSel = NSSelectorFromString("dialWithRequest:completion:")
                        if cc.responds(to: dSel) {
                            _ = cc.perform(dSel, with: req, with: nil)
                            return true
                        }
                    }
                }
                return false
            }
            return ok == true
        }
        if direct { return (true, "已通过系统电话服务直拨 \(cleaned)") }
        guard let url = URL(string: "tel://" + cleaned) else { return (false, "号码格式不对") }
        DispatchQueue.main.async { UIApplication.shared.open(url, options: [:], completionHandler: nil) }
        return (true, "已拉起系统拨号 \(cleaned)")
    }

    func answerActive() -> (Bool, String) {
        let calls = tuCalls()
        if let inc = calls.first(where: { isRinging(callInfo($0)) }) {
            if answerTUCall(inc) { return (true, "已接听来电") }
        }
        return (false, "当前没有正在响铃的来电（或缺少电话服务私有权限）")
    }

    func hangupAll() -> (Bool, String) {
        let calls = tuCalls()
        if calls.isEmpty {
            let ok: Bool = onMain { () -> Bool in
                guard let cc = self.tuCallCenter() else { return false }
                let (r, _) = self.safeObjC { () -> Bool in
                    let sel = NSSelectorFromString("disconnectAllCalls")
                    if cc.responds(to: sel) { _ = cc.perform(sel); return true }
                    return false
                }
                return r == true
            }
            return ok ? (true, "已挂断") : (false, "当前没有进行中的通话")
        }
        var n = 0
        var last = ""
        for c in calls { let r = disconnectTUCall(c); last = r.1; if r.0 { n += 1 } }
        return (n > 0, n > 0 ? "已挂断 \(n) 通电话" : last)
    }

    func setMuted(_ mute: Bool) -> (Bool, String) {
        let calls = tuCalls()
        guard let active = calls.first else { return (false, "当前没有进行中的通话") }
        let ok: Bool = onMain { () -> Bool in
            let (r, err) = self.safeObjC { () -> Bool in
                active.setValue(mute, forKey: "uplinkMuted")
                return true
            }
            return r == true && err == nil
        }
        return (ok, ok ? (mute ? "已静音麦克风" : "已取消静音") : "系统通话对象不支持静音")
    }

    func setSpeaker(_ on: Bool) {
        let s = AVAudioSession.sharedInstance()
        try? s.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetooth, .mixWithOthers])
        try? s.setActive(true)
        try? s.overrideOutputAudioPort(on ? .speaker : .none)
    }

    func sendDTMF(_ digits: String) -> (Bool, String) {
        let calls = tuCalls()
        guard let active = calls.first else { return (false, "当前没有进行中的通话，无法发送按键音") }
        let sel = NSSelectorFromString("playDTMFToneForKey:")
        guard onMain({ active.responds(to: sel) }) else { return (false, "当前系统通话对象不支持发送 DTMF") }
        var sent = 0
        for ch in digits {
            if ch == "," || ch == ";" {
                Thread.sleep(forTimeInterval: 0.8)
                continue
            }
            guard let ascii = ch.asciiValue else { continue }
            onMain { () -> Void in
                _ = self.safeObjC {
                    typealias DTMFFn = @convention(c) (NSObject, Selector, UInt8) -> Void
                    if let imp = class_getMethodImplementation(type(of: active), sel) {
                        let fn = unsafeBitCast(imp, to: DTMFFn.self)
                        fn(active, sel, ascii)
                    }
                }
            }
            sent += 1
            Thread.sleep(forTimeInterval: 0.25)
        }
        return (sent > 0, "已发送按键音 \(digits)")
    }

    // MARK: - Greeting Recording & Playback
    func playGreeting(text: String? = nil, hangupAfter: Bool = false) {
        shouldHangupAfterSpeech = hangupAfter
        DispatchQueue.main.async {
            self.setSpeaker(true)
            let customText = (text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if customText.isEmpty && FileManager.default.fileExists(atPath: self.greetingFileURL.path) {
                do {
                    let p = try AVAudioPlayer(contentsOf: self.greetingFileURL)
                    p.delegate = self
                    p.volume = 1.0
                    p.play()
                    self.greetingPlayer = p
                    self.isPlayingTest = true
                    return
                } catch {
                    NSLog("aiw greeting player failed: \(error)")
                }
            }
            let speakText = customText.isEmpty ? self.greetingText : customText
            if self.synth.isSpeaking { self.synth.stopSpeaking(at: .immediate) }
            let u = AVSpeechUtterance(string: speakText)
            u.voice = AVSpeechSynthesisVoice(language: "zh-CN")
            u.rate = 0.50
            u.volume = 1.0
            self.isPlayingTest = true
            self.synth.speak(u)
        }
    }

    func stopGreetingPlayback() {
        shouldHangupAfterSpeech = false
        greetingPlayer?.stop()
        greetingPlayer = nil
        if synth.isSpeaking { synth.stopSpeaking(at: .immediate) }
        DispatchQueue.main.async { self.isPlayingTest = false }
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { self.isPlayingTest = false }
        if shouldHangupAfterSpeech {
            shouldHangupAfterSpeech = false
            q.asyncAfter(deadline: .now() + 0.5) { _ = self.hangupAll() }
        }
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        DispatchQueue.main.async { self.isPlayingTest = false }
        if shouldHangupAfterSpeech {
            shouldHangupAfterSpeech = false
            q.asyncAfter(deadline: .now() + 0.5) { _ = self.hangupAll() }
        }
    }

    func startRecordingGreeting() -> String? {
        let s = AVAudioSession.sharedInstance()
        do {
            try s.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker])
            try s.setActive(true)
            let settings: [String: Any] = [
                AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
                AVSampleRateKey: 16000,
                AVNumberOfChannelsKey: 1,
                AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
            ]
            let rec = try AVAudioRecorder(url: greetingFileURL, settings: settings)
            rec.record()
            greetingRecorder = rec
            DispatchQueue.main.async { self.isRecordingGreeting = true }
            return nil
        } catch {
            return "录音启动失败：\(error.localizedDescription)"
        }
    }

    func stopRecordingGreeting() {
        greetingRecorder?.stop()
        greetingRecorder = nil
        DispatchQueue.main.async {
            self.isRecordingGreeting = false
            self.hasCustomRecording = FileManager.default.fileExists(atPath: self.greetingFileURL.path)
        }
    }

    func deleteRecordingGreeting() {
        try? FileManager.default.removeItem(at: greetingFileURL)
        DispatchQueue.main.async { self.hasCustomRecording = false }
    }

    // MARK: - Call History (in-process read-only SQLite via sandbox path exception — no posix_spawn)
    func callHistory(limit: Int = 20, filter: String = "all") -> [String: Any] {
        let cap = max(1, min(100, limit))
        let dbPath = "/var/mobile/Library/CallHistoryDB/CallHistory.storedata"
        var db: OpaquePointer?
        guard sqlite3_open_v2(dbPath, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let handle = db else {
            let msg = db.flatMap { sqlite3_errmsg($0) }.map { String(cString: $0) } ?? "无法打开通话记录数据库"
            if let db = db { sqlite3_close(db) }
            // Fallback to TrollStore root helper if mobile UID cannot open CallHistory.storedata directly
            let helper = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
            if FileManager.default.fileExists(atPath: helper) {
                var outStr: NSString?, errStr: NSString?
                let rc = AIWSpawnHelper(helper, ["callhistory", "\(cap)", filter], 15, &outStr, &errStr)
                if rc == 0, let s = outStr as String?, let d = s.data(using: .utf8),
                   let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
                    return obj
                }
            }
            return ["ok": false, "error": "读取系统通话记录失败：\(msg)"]
        }
        defer { sqlite3_close(handle) }
        let whereClause: String
        switch filter {
        case "missed": whereClause = "ZORIGINATED = 0 AND ZANSWERED = 0"
        case "incoming": whereClause = "ZORIGINATED = 0"
        case "outgoing": whereClause = "ZORIGINATED = 1"
        default: whereClause = "1=1"
        }
        var hasSvcProvider = false
        var pStmt: OpaquePointer?
        if sqlite3_prepare_v2(handle, "PRAGMA table_info(ZCALLRECORD)", -1, &pStmt, nil) == SQLITE_OK, let ps = pStmt {
            while sqlite3_step(ps) == SQLITE_ROW {
                if let cn = sqlite3_column_text(ps, 1),
                   String(cString: cn).uppercased() == "ZSERVICE_PROVIDER" {
                    hasSvcProvider = true
                }
            }
            sqlite3_finalize(ps)
        }
        // Load ZHANDLE fallback map (iOS 15-17 stores some outgoing/CallKit/FaceTime numbers in ZHANDLE instead of ZADDRESS)
        var remoteHandles: [Int64: String] = [:]
        var jStmt: OpaquePointer?
        var joinTbl = ""
        if sqlite3_prepare_v2(handle, "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%REMOTEPARTICIPANTHANDLES%'", -1, &jStmt, nil) == SQLITE_OK, let js = jStmt {
            if sqlite3_step(js) == SQLITE_ROW, let tn = sqlite3_column_text(js, 0) {
                joinTbl = String(cString: tn)
            }
            sqlite3_finalize(js)
        }
        if !joinTbl.isEmpty && !joinTbl.contains("\"") {
            var callCol = "", handleCol = ""
            var jpStmt: OpaquePointer?
            if sqlite3_prepare_v2(handle, "PRAGMA table_info(\"\(joinTbl)\")", -1, &jpStmt, nil) == SQLITE_OK, let jps = jpStmt {
                while sqlite3_step(jps) == SQLITE_ROW {
                    if let cn = sqlite3_column_text(jps, 1) {
                        let c = String(cString: cn)
                        let cu = c.uppercased()
                        if cu.contains("CALL") && callCol.isEmpty { callCol = c }
                        else if cu.contains("HANDLE") && handleCol.isEmpty { handleCol = c }
                    }
                }
                sqlite3_finalize(jps)
            }
            if !callCol.isEmpty && !handleCol.isEmpty {
                let hSql = "SELECT j.\"\(callCol)\", COALESCE(h.ZVALUE,'') FROM \"\(joinTbl)\" j JOIN ZHANDLE h ON h.Z_PK = j.\"\(handleCol)\" WHERE COALESCE(h.ZVALUE,'') != '' ORDER BY j.\"\(callCol)\" DESC LIMIT 600"
                var hStmt: OpaquePointer?
                if sqlite3_prepare_v2(handle, hSql, -1, &hStmt, nil) == SQLITE_OK, let hs = hStmt {
                    while sqlite3_step(hs) == SQLITE_ROW {
                        let pk = sqlite3_column_int64(hs, 0)
                        if remoteHandles[pk] == nil, let pv = sqlite3_column_text(hs, 1) {
                            let sv = String(cString: pv).trimmingCharacters(in: .whitespacesAndNewlines)
                            if !sv.isEmpty { remoteHandles[pk] = sv }
                        }
                    }
                    sqlite3_finalize(hs)
                }
            }
        }

        let svcExpr = hasSvcProvider ? "COALESCE(ZSERVICE_PROVIDER,'')" : "''"
        let sql = "SELECT Z_PK, ZADDRESS, COALESCE(ZDATE,0), COALESCE(ZDURATION,0), COALESCE(ZANSWERED,0), COALESCE(ZORIGINATED,0), COALESCE(ZNAME,''), COALESCE(ZLOCATION,''), COALESCE(ZISO_COUNTRY_CODE,''), \(svcExpr) FROM ZCALLRECORD WHERE \(whereClause) ORDER BY ZDATE DESC LIMIT \(cap)"
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(handle, sql, -1, &stmt, nil) == SQLITE_OK, let st = stmt else {
            let msg = sqlite3_errmsg(handle).map { String(cString: $0) } ?? "查询失败"
            return ["ok": false, "error": "查询通话记录失败：\(msg)"]
        }
        defer { sqlite3_finalize(st) }
        let iso = ISO8601DateFormatter()
        var items: [[String: Any]] = []
        func colStr(_ idx: Int32) -> String {
            let tp = sqlite3_column_type(st, idx)
            if tp == SQLITE_TEXT, let p = sqlite3_column_text(st, idx) {
                return String(cString: p).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            if tp == SQLITE_BLOB, let b = sqlite3_column_blob(st, idx) {
                let sz = Int(sqlite3_column_bytes(st, idx))
                if sz > 0 && sz <= 256, let s = String(bytes: Data(bytes: b, count: sz), encoding: .utf8) {
                    return s.trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
            return ""
        }
        while sqlite3_step(st) == SQLITE_ROW {
            let pk = sqlite3_column_int64(st, 0)
            var addr = colStr(1)
            if addr.isEmpty { addr = remoteHandles[pk] ?? "" }
            let coreDate = sqlite3_column_double(st, 2)
            let dur = Int(sqlite3_column_double(st, 3))
            let answered = sqlite3_column_int(st, 4) != 0
            let originated = sqlite3_column_int(st, 5) != 0
            let unixTs = coreDate > 0 ? coreDate + 978307200.0 : 0
            let timeStr = unixTs > 0 ? iso.string(from: Date(timeIntervalSince1970: unixTs)) : ""
            let kind = originated ? "outgoing" : (answered ? "incoming" : "missed")
            let rawName = colStr(6)
            let nm = CallRecorder.looksGenericName(rawName) ? "" : rawName
            let svc = colStr(9)
            items.append([
                "number": addr,
                "time": timeStr,
                "timestamp": unixTs,
                "duration": dur,
                "answered": answered,
                "originated": originated,
                "kind": kind,
                "name": nm,
                "app": CallRecorder.normalizeAppName(svc),
                "service": svc,
                "location": colStr(7),
                "country": colStr(8),
            ])
        }
        return ["ok": true, "count": items.count, "items": items]
    }

    // MARK: - DeviceBridge Tool Dispatch
    func run(_ tool: String, _ a: [String: Any]) async throws -> [String: Any] {
        return try await withCheckedThrowingContinuation { (cont: CheckedContinuation<[String: Any], Error>) in
            q.async {
                cont.resume(returning: self.runSync(tool, a))
            }
        }
    }

    private func statusPayload() -> [String: Any] {
        let cxCalls = observer.calls.map { [
            "uuid": $0.uuid.uuidString,
            "outgoing": $0.isOutgoing,
            "connected": $0.hasConnected,
            "ended": $0.hasEnded,
            "on_hold": $0.isOnHold,
        ] as [String: Any] }
        let tu = tuCalls().map { callInfo($0) }
        let recentLogs = logs.prefix(15).map { [
            "number": $0.number, "action": $0.action, "reason": $0.reason, "at": $0.at
        ] as [String: Any] }
        return [
            "ok": true,
            "monitoring": monitoring,
            "mode": mode.rawValue,
            "mode_label": mode.label,
            "blacklist_always": blacklistAlways,
            "screening": screeningActive,
            "keepalive": KeepAlive.shared.running,
            "blacklist": blacklist,
            "whitelist": whitelist,
            "greeting_text": greetingText,
            "has_custom_recording": FileManager.default.fileExists(atPath: greetingFileURL.path),
            "auto_hangup_after_play": autoHangupAfterPlay,
            "active_calls": tu.isEmpty ? cxCalls : tu,
            "recent_logs": recentLogs,
        ]
    }

    private func runSync(_ tool: String, _ a: [String: Any]) -> [String: Any] {
        switch tool {
        case "phone_status":
            return statusPayload()
        case "phone_history":
            let lim = Int(DeviceBridge.number(a["limit"]) ?? 20)
            let flt = (a["filter"] as? String) ?? "all"
            return callHistory(limit: lim, filter: flt)
        case "phone_control":
            let act = ((a["action"] as? String) ?? "").lowercased()
            switch act {
            case "dial":
                let r = dial(number: (a["number"] as? String) ?? "")
                return ["ok": r.0, "message": r.1]
            case "answer":
                let r = answerActive()
                return ["ok": r.0, "message": r.1]
            case "hangup":
                let r = hangupAll()
                return ["ok": r.0, "message": r.1]
            case "mute":
                let r = setMuted(true)
                return ["ok": r.0, "message": r.1]
            case "unmute":
                let r = setMuted(false)
                return ["ok": r.0, "message": r.1]
            case "speaker":
                setSpeaker(true)
                return ["ok": true, "message": "已切换为免提扬声器"]
            case "earpiece":
                setSpeaker(false)
                return ["ok": true, "message": "已切换回听筒"]
            case "dtmf":
                let r = sendDTMF((a["digits"] as? String) ?? "")
                return ["ok": r.0, "message": r.1]
            case "play_greeting":
                playGreeting(text: a["text"] as? String, hangupAfter: false)
                return ["ok": true, "message": "已开始免提播放语音提示"]
            default:
                return ["ok": false, "error": "不支持的电话动作：\(act)"]
            }
        case "phone_rules":
            let op = ((a["op"] as? String) ?? "get").lowercased()
            switch op {
            case "get":
                return statusPayload()
            case "set_mode":
                guard let raw = a["mode"] as? String, let m = ScreenMode(rawValue: raw) else {
                    return ["ok": false, "error": "无效的拦截模式"]
                }
                DispatchQueue.main.sync {
                    self.mode = m
                    if let ba = a["blacklist_always"] as? Bool { self.blacklistAlways = ba }
                    self.saveConfig()
                    self.startMonitoring()
                }
                return ["ok": true, "mode": m.rawValue, "mode_label": m.label]
            case "add_blacklist":
                let num = ((a["number"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                guard !num.isEmpty else { return ["ok": false, "error": "号码不能为空"] }
                DispatchQueue.main.sync {
                    if !self.blacklist.contains(num) { self.blacklist.append(num); self.saveConfig() }
                }
                return ["ok": true, "blacklist": blacklist]
            case "remove_blacklist":
                let num = ((a["number"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                DispatchQueue.main.sync {
                    self.blacklist.removeAll { $0 == num }
                    self.saveConfig()
                }
                return ["ok": true, "blacklist": blacklist]
            case "add_whitelist":
                let num = ((a["number"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                guard !num.isEmpty else { return ["ok": false, "error": "号码不能为空"] }
                DispatchQueue.main.sync {
                    if !self.whitelist.contains(num) { self.whitelist.append(num); self.saveConfig() }
                }
                return ["ok": true, "whitelist": whitelist]
            case "remove_whitelist":
                let num = ((a["number"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                DispatchQueue.main.sync {
                    self.whitelist.removeAll { $0 == num }
                    self.saveConfig()
                }
                return ["ok": true, "whitelist": whitelist]
            case "set_greeting":
                DispatchQueue.main.sync {
                    if let g = a["greeting_text"] as? String, !g.isEmpty { self.greetingText = g }
                    if let ah = a["auto_hangup_after_play"] as? Bool { self.autoHangupAfterPlay = ah }
                    self.saveConfig()
                }
                return ["ok": true, "greeting_text": greetingText, "auto_hangup_after_play": autoHangupAfterPlay]
            case "self_check":   // v4.0.22 自检
                return ["ok": true, "report": selfCheck()]
            case "clear_logs":
                DispatchQueue.main.sync {
                    self.logs.removeAll()
                    self.saveConfig()
                }
                return ["ok": true]
            default:
                return ["ok": false, "error": "不支持的规则操作：\(op)"]
            }
        default:
            return ["ok": false, "error": "不支持的电话工具：\(tool)"]
        }
    }
}

// MARK: - iOS Settings UI for TrollStore Phone Control

struct PhoneControlSection: View {
    @ObservedObject var pc = PhoneControl.shared
    var body: some View {
        Section(header: Text("全面控制电话（巨魔）"),
                footer: Text("支持陌生来电实时识别与自动拦截、通讯录白名单放行、自动接听后免提播报/放录音、通话控制（接听/挂断/静音/免提/转人工按键音）与通话记录查询。")) {
            NavigationLink {
                PhoneControlSettingsView()
            } label: {
                HStack {
                    Text("陌生来电拦截与语音设置")
                    Spacer()
                    Text(pc.mode.label).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
            }
        }
    }
}

struct PhoneControlSettingsView: View {
    @ObservedObject var pc = PhoneControl.shared
    static func actionLabel(_ a: String) -> String {
        switch a {
        case "blocked": return "已拦截"
        case "auto_answered": return "已自动接听"
        case "block_failed": return "拦截失败"
        case "diag": return "排查信息"
        default: return a
        }
    }
    @State private var newBlack = ""
    @State private var newWhite = ""
    @State private var recErr = ""
    @State private var diagSheet: PhoneDiagSheet.Content?   // v4.0.22 排查信息 / 自检 full text
    @State private var selfChecking = false

    /// v4.0.22: everything one 拦截记录 row knows, as the sheet shows and copies it
    static func fullText(_ it: PhoneControl.CallLogEntry) -> String {
        let df = DateFormatter(); df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        var t = "时间：\(df.string(from: Date(timeIntervalSince1970: it.at)))\n号码：\(it.number)\n处置：\(actionLabel(it.action))\n说明：\(it.reason)"
        if let d = it.detail, !d.isEmpty { t += "\n\n\(d)" }
        else { t += "\n\n（这条记录来自旧版本，没有详细过程。请装新版后再来一通电话，或点「自检」。）" }
        return t
    }

    var body: some View {
        Form {
            AutoUnlockEntrySection()   // v4.0.23: 自动解锁与后台保活 also reachable here (PhoneEntries.swift)
            Section(header: Text("陌生来电处理策略"), footer: Text(pc.mode.shortDesc)) {
                Picker("处理模式", selection: $pc.mode) {
                    ForEach(PhoneControl.ScreenMode.allCases) { m in
                        Text(m.label).tag(m)
                    }
                }
                .onChange(of: pc.mode) { _ in
                    pc.saveConfig()
                    pc.startMonitoring()
                }
                Toggle("黑名单始终拦截（任何模式下都生效）", isOn: $pc.blacklistAlways)
                    .onChange(of: pc.blacklistAlways) { _ in pc.saveConfig(); pc.startMonitoring() }
            }

            Section(header: Text("自检"),
                    footer: Text("不用来电，检查本安装包的通话权限、系统电话服务（TUCallCenter）能否连上。结果可复制发给开发者。")) {
                Button {
                    selfChecking = true
                    pc.startMonitoring()
                    DispatchQueue.global(qos: .userInitiated).async {
                        let r = pc.selfCheck()
                        DispatchQueue.main.async {
                            selfChecking = false
                            diagSheet = PhoneDiagSheet.Content(title: "自检结果", text: r)
                        }
                    }
                } label: {
                    HStack {
                        Text("自检")
                        Spacer()
                        if selfChecking { ProgressView() }
                    }
                }
                .disabled(selfChecking)
                Toggle("实验：TU 取不到时用 CoreTelephony 备用取号/挂断", isOn: $pc.ctFallback)
                    .onChange(of: pc.ctFallback) { _ in pc.saveConfig() }
            }

            Section(header: Text("自动接听语音 / 录音（外放模式）"),
                    footer: Text("优先播放你录制的语音文件；未录制时使用下方中文文案播报。由于 iOS 非越狱基带限制，播放会切到免提扬声器外放。")) {
                HStack {
                    Button(pc.isRecordingGreeting ? "停止录制" : (pc.hasCustomRecording ? "重新录制语音" : "录制我的应答录音")) {
                        if pc.isRecordingGreeting {
                            pc.stopRecordingGreeting()
                        } else {
                            recErr = pc.startRecordingGreeting() ?? ""
                        }
                    }
                    .foregroundStyle(pc.isRecordingGreeting ? .red : .accentColor)
                    Spacer()
                    if pc.hasCustomRecording && !pc.isRecordingGreeting {
                        Button("删除录音", role: .destructive) { pc.deleteRecordingGreeting() }
                            .font(.caption)
                    }
                }
                if !recErr.isEmpty { Text(recErr).font(.caption).foregroundStyle(.red) }
                TextField("备用播报文案", text: $pc.greetingText, axis: .vertical)
                    .lineLimit(2...5)
                    .onChange(of: pc.greetingText) { _ in pc.saveConfig() }
                Toggle("播完提示音后自动挂断", isOn: $pc.autoHangupAfterPlay)
                    .onChange(of: pc.autoHangupAfterPlay) { _ in pc.saveConfig() }
                Button(pc.isPlayingTest ? "停止试听" : "试听当前应答语音") {
                    if pc.isPlayingTest { pc.stopGreetingPlayback() } else { pc.playGreeting(text: nil, hangupAfter: false) }
                }
            }

            Section(header: Text("黑名单（支持完整号码或号段前缀如 400 / 95）"),
                    footer: Text("aiw 需要在后台存活才能拦截（打开「全面控制电话」后自动静音保活）。拦截记录里的「排查信息 / 拦截失败」会写明取号来源和用了哪种挂断方式。")) {
                HStack {
                    TextField("输入号码或前缀", text: $newBlack).keyboardType(.phonePad)
                    Button("添加") {
                        let s = newBlack.trimmingCharacters(in: .whitespacesAndNewlines)
                        guard !s.isEmpty else { return }
                        if !pc.blacklist.contains(s) { pc.blacklist.append(s); pc.saveConfig() }
                        newBlack = ""
                    }
                }
                ForEach(pc.blacklist, id: \.self) { num in
                    HStack {
                        Text(num)
                        Spacer()
                        Button("移除", role: .destructive) {
                            pc.blacklist.removeAll { $0 == num }; pc.saveConfig()
                        }.font(.caption)
                    }
                }
            }

            Section(header: Text("白名单（通讯录联系人自动放行，可再补充常用号段）")) {
                HStack {
                    TextField("输入放行号码或前缀", text: $newWhite).keyboardType(.phonePad)
                    Button("添加") {
                        let s = newWhite.trimmingCharacters(in: .whitespacesAndNewlines)
                        guard !s.isEmpty else { return }
                        if !pc.whitelist.contains(s) { pc.whitelist.append(s); pc.saveConfig() }
                        newWhite = ""
                    }
                }
                ForEach(pc.whitelist, id: \.self) { num in
                    HStack {
                        Text(num)
                        Spacer()
                        Button("移除", role: .destructive) {
                            pc.whitelist.removeAll { $0 == num }; pc.saveConfig()
                        }.font(.caption)
                    }
                }
            }

            if !pc.logs.isEmpty {
                Section(header: Text("最近来电处置记录")) {
                    ForEach(pc.logs.prefix(20)) { it in
                        // v4.0.22: the whole row opens the full 排查信息 (with a copy button)
                        Button {
                            diagSheet = PhoneDiagSheet.Content(title: Self.actionLabel(it.action), text: Self.fullText(it))
                        } label: {
                            VStack(alignment: .leading, spacing: 2) {
                                HStack {
                                    Text(it.number).font(.subheadline.weight(.medium)).foregroundStyle(.primary)
                                    Spacer()
                                    Text(Self.actionLabel(it.action))
                                        .font(.caption)
                                        .foregroundStyle(it.action == "blocked" ? .red : (it.action == "auto_answered" ? .orange : .secondary))
                                    Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.tertiary)
                                }
                                Text(it.reason).font(.caption).foregroundStyle(.secondary).multilineTextAlignment(.leading)
                                Text(it.detail == nil ? "点开查看" : "点开查看完整排查信息").font(.caption2).foregroundStyle(.blue)
                            }
                        }
                        .buttonStyle(.plain)
                    }
                    Button("清空记录", role: .destructive) {
                        pc.logs.removeAll(); pc.saveConfig()
                    }
                }
            }
        }
        .navigationTitle("全面控制电话")
        .navigationBarTitleDisplayMode(.inline)
        .sheet(item: $diagSheet) { c in PhoneDiagSheet(content: c) }
    }
}

/// v4.0.22: full 排查信息 / 自检 text, selectable, with 复制排查信息
struct PhoneDiagSheet: View {
    struct Content: Identifiable {
        let id = UUID()
        let title: String
        let text: String
    }
    let content: Content
    @Environment(\.dismiss) private var dismiss
    @State private var copied = false
    init(content: Content) { self.content = content }   // v4.0.22: also opened from AutoUnlock.swift

    var body: some View {
        NavigationView {
            ScrollView {
                Text(content.text)
                    .font(.system(.footnote, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding()
            }
            .navigationTitle(content.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(copied ? "已复制" : "复制排查信息") {
                        UIPasteboard.general.string = content.text
                        copied = true
                    }
                }
            }
        }
    }
}
