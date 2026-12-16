import Foundation
import UIKit
import CallKit
import CryptoKit
import AVFoundation
import Contacts
import SQLite3

/// v4.0.24 通话录音转文字 + 巨魔录音机守护.
///
/// aiw records nothing itself: 巨魔录音机 TrollRecorder (wiki.qaq.trapp, TrollStore) records phone / FaceTime / 微信 calls.
/// This class (default OFF, 设置 › 📱 手机自动化 / 例程 › 通话录音转文字):
///  1. finds TrollRecorder's folder (a path typed in the page wins, else the candidates below, probed in order; TrollRecorder
///     ≥ 2.14 keeps its data in /var/mobile/Library/Preferences/wiki.qaq.trapp, older versions in /var/mobile/Media/TrollRecorder);
///  2. every minute while aiw runs (and right after a call ends) looks for finished recordings: same size and mtime for
///     stableSeconds, last change ≥ minAge ago, no call going on (rules shared with services/api/aiw_api/callrec_scan.py);
///  3. sends each one to the aiw server (POST /api/callrec/check, then /api/callrec/upload with md5 + size): the server
///     transcribes it, writes the summary + to-dos, copies the original to the user's Google Drive「aiw 通话录音/YYYY-MM」and
///     deletes its own temp audio;
///  4. deletes the recording from the phone ONLY when mayDelete(): transcript AND summary saved AND Drive copy verified
///     by the server, AND the Drive size / md5 equal this file's, AND the file still has that size / md5 right now.
///     Anything else (summary failed, Drive failed, mismatch, no answer) keeps the file for the next round.
///     Only the audio file itself is removed (FileManager, else the root helper `aiwhelper callrec-rm`, which accepts only
///     audio files under TrollRecorder's folders); TrollRecorder's own database / metadata files are never touched.
///  5. 巨魔录音机守护 (watchdog), every 5 minutes: is TrollRecorder's background service running (process list with
///     proc_listallpids + proc_pidpath / proc_name, root helper `aiwhelper callrec-procs` when root processes are not
///     visible)? If not, launch TrollRecorder in the background (FBSSystemService __ActivateSuspended, then
///     SBSLaunchApplicationWithIdentifier suspended); only when that does not bring the service back AND no call is
///     going on AND the phone is not in use (screen off or locked), open it normally. Results are kept and shown.
///  6. v4.0.27 分声道 (callrec_scan.group_recordings): one recording = one group. TrollRecorder 正式版「保留通道」keeps the
///     microphone (我) and speaker (对方) channel files next to audio.mixed.m4a; they are uploaded with it
///     (/api/callrec/upload_part, then /api/callrec/upload?parts=), archived to Drive too, and the whole group is
///     deleted only when every file's Drive copy matches (mayDeleteParts). A stereo mixed file is split on the server.
/// Privacy: no audio, transcript or phone number goes to the console log; the page shows file names on the phone only.
final class CallRecorder: ObservableObject {
    static let shared = CallRecorder()

    // ---------------------------------------------------------------- constants (keep in step with callrec_scan.py)
    static let trBundle = "wiki.qaq.trapp"
    static let trRoot = "/var/mobile/Library/Preferences/wiki.qaq.trapp"
    static let candidates = [
        "/var/mobile/Library/Preferences/wiki.qaq.trapp/Recordings",
        "/var/mobile/Library/Preferences/wiki.qaq.trapp",
        "/var/mobile/Media/TrollRecorder/Recordings",
        "/var/mobile/Media/TrollRecorder",
        // v4.0.26: TrollRecorder writing Recordings/<YYYY-MM-DD>/<numeric id>/audio.mixed.m4a under DCIM (user report)
        "/var/mobile/Media/DCIM/TrollRecorder/Recordings",
        "/var/mobile/Media/DCIM/TrollRecorder",
    ]
    /// v4.0.26 (= callrec.BACKOFF / callrec_scan.PHONE_BACKOFF): after a failed run the same file (md5) waits
    /// 10 min, 30 min, 2 h, then every 6 h; 「立即处理一次」skips the wait (force)
    static let backoffSteps: [Double] = [600, 1800, 7200, 21600]
    static func backoffSeconds(_ fails: Int) -> Double { backoffSteps[max(0, min(max(fails, 1), backoffSteps.count) - 1)] }
    static let audioExts: Set<String> = ["m4a", "caf", "wav", "aac", "mp3"]
    static let skipDirs = try! NSRegularExpression(pattern: "^(\\.?trash|\\.trashes|recycle|回收站|已删除|deleted|tmp|temp|\\.tmp|caches?|\\.cache|backup)$", options: [.caseInsensitive])
    static let channelFile = try! NSRegularExpression(pattern: "(^|[._\\-\\s])(mic|microphone|speaker|uplink|downlink|channel ?[12]|ch[12]|麦克风|扬声器)([._\\-\\s]|$)", options: [.caseInsensitive])
    // v4.0.27 分声道 (= callrec_scan.ROLE_ME / ROLE_OTHER / ROLE_COMBINED / CHANNEL_WORD)
    static let roleMe = try! NSRegularExpression(pattern: "(^|[._\\-\\s])(mic|microphone|local|self|me|uplink|input|麦克风|本机|我)([._\\-\\s]|$)", options: [.caseInsensitive])
    static let roleOther = try! NSRegularExpression(pattern: "(^|[._\\-\\s])(speaker|remote|other|peer|downlink|output|扬声器|对方)([._\\-\\s]|$)", options: [.caseInsensitive])
    static let roleCombined = try! NSRegularExpression(pattern: "(^|[._\\-\\s])(combined|stereo|merged)([._\\-\\s]|$)", options: [.caseInsensitive])
    static let channelWord = try! NSRegularExpression(pattern: "[._\\-\\s]?(mic|microphone|speaker|uplink|downlink|channel ?[12]|ch[12]|麦克风|扬声器|local|remote|self|other|peer|me|input|output|本机|对方|我)(?=[._\\-\\s]|$)", options: [.caseInsensitive])
    static let stableSeconds: Double = 30
    static let minAge: Double = 20
    static let scanEvery: Double = 60
    /// v4.0.31 power: when no pending recordings exist, relax periodic scan to 15 min (CXCallObserver still triggers immediately after any call)
    static let idleScanEvery: Double = 900
    static let watchdogEvery: Double = 1800
    static let maxDepth = 4
    /// TrollRecorder's background service binaries seen so far (TRCallMonitor: the call monitor daemon in TRApp.app, named
    /// in TrollRecorder's own crash reports). Any other non-main executable of TRApp.app counts too.
    static let knownDaemons = ["TRCallMonitor"]

    // ---------------------------------------------------------------- settings (UserDefaults; the feature is OFF by default)
    @Published var enabled: Bool = UserDefaults.standard.bool(forKey: "callrec.enabled")
    @Published var customDir: String = UserDefaults.standard.string(forKey: "callrec.dir") ?? ""
    @Published var watchdogOn: Bool = UserDefaults.standard.object(forKey: "callrec.watchdog") as? Bool ?? true
    @Published var allowForeground: Bool = UserDefaults.standard.object(forKey: "callrec.foreground") as? Bool ?? true

    // ---------------------------------------------------------------- state shown in the page
    struct DirProbe: Identifiable { let id = UUID(); let path: String; let exists: Bool; let readable: Bool; let writable: Bool
        let files: Int; let via: String }
    /// one row of 最近处理: ONE row per file (key = md5, else path), updated in place with the latest result + count
    struct Event: Codable, Identifiable { var id = UUID(); var at: Date; var name: String; var result: String; var ok: Bool
        var key: String? = nil; var count: Int? = nil }
    struct Proc { let pid: Int32; let name: String; let path: String }
    struct Watch { var checkedAt: Date?; var running: Bool?; var processes: [String] = []; var via = ""
        var lastLaunchAt: Date?; var lastLaunchOK: Bool?; var lastLaunchText = ""; var deferred = ""; var installed: Bool?; var fails = 0 }
    @Published var probes: [DirProbe] = []
    @Published var activeDir = ""
    @Published var recent: [Event] = []
    @Published var watch = Watch()
    @Published var busy = false
    @Published var lastRun: Date?
    @Published var lastSummary = ""
    @Published var pendingCount = 0
    /// v4.0.27 分声道: what the latest recording looked like (channel files next to it / a stereo file / mono)
    @Published var splitInfo = ""

    private struct FileState: Codable { var size: Int64; var mtime: Double; var since: Double; var md5 = ""; var serverId = ""
        var attempts = 0; var nextTry: Double = 0; var lastError = "" }
    private var files: [String: FileState] = [:]
    /// per-file (md5) back-off after a failed run; survives the file list being rebuilt / an app restart
    private struct Backoff: Codable { var fails = 0; var nextTry: Double = 0; var lastError = ""; var at: Double = 0 }
    private var backoffs: [String: Backoff] = [:]
    private var timer: DispatchSourceTimer?
    private var currentScanInterval: Double = 0
    private let q = DispatchQueue(label: "aiw.callrec", qos: .utility)
    private let lock = NSLock()
    private var running = false
    private var lastWatchdog: Date = .distantPast
    private let calls = CXCallObserver()
    private var callDelegate: CallEnd?

    private init() {
        loadState()
        callDelegate = CallEnd { [weak self] in
            // a call ended: TrollRecorder finishes the file, then it has to stay still for stableSeconds
            self?.q.asyncAfter(deadline: .now() + CallRecorder.stableSeconds + CallRecorder.minAge + 5) { self?.kick(force: false) }
        }
        calls.setDelegate(callDelegate, queue: q)
    }

    // ---------------------------------------------------------------- lifecycle
    /// v4.0.51: what the recorder is doing right now, shown in the keep-alive heap report to attribute memory growth
    private static let phaseLock = NSLock()
    private static var _phase = "空闲"
    static var phase: String { phaseLock.lock(); defer { phaseLock.unlock() }; return _phase }
    static func setPhase(_ p: String) { phaseLock.lock(); _phase = p; _walked = 0; phaseLock.unlock() }
    /// v4.0.52: entries walk() has looked at in the current phase, shown next to the phase
    private static var _walked = 0
    static func countWalked() { phaseLock.lock(); _walked += 1; phaseLock.unlock() }
    static var phaseDetail: String { phaseLock.lock(); defer { phaseLock.unlock() }; return _walked > 0 ? "\(_phase)（已遍历 \(_walked) 项）" : _phase }

    func boot() { if enabled { start() } }

    func setEnabled(_ v: Bool) {
        enabled = v
        UserDefaults.standard.set(v, forKey: "callrec.enabled")
        v ? start() : stop()
    }
    func setCustomDir(_ s: String) {
        customDir = s.trimmingCharacters(in: .whitespacesAndNewlines)
        UserDefaults.standard.set(customDir, forKey: "callrec.dir")
        q.async { self.probe() }
    }
    func setWatchdog(_ v: Bool) { watchdogOn = v; UserDefaults.standard.set(v, forKey: "callrec.watchdog") }
    func setForeground(_ v: Bool) { allowForeground = v; UserDefaults.standard.set(v, forKey: "callrec.foreground") }

    func start() {
        guard timer == nil else { return }
        let t = DispatchSource.makeTimerSource(queue: q)
        currentScanInterval = CallRecorder.scanEvery
        t.schedule(deadline: .now() + 5, repeating: CallRecorder.scanEvery, leeway: .seconds(10))
        t.setEventHandler { [weak self] in self?.kick(force: false) }
        t.resume()
        timer = t
    }
    func stop() { timer?.cancel(); timer = nil; currentScanInterval = 0 }

    /// v4.0.31 power: fast 60 s cadence only while recordings are pending; 15 min + 60 s leeway when idle
    private func retuneTimer(hasPending: Bool) {
        let wanted = hasPending ? CallRecorder.scanEvery : CallRecorder.idleScanEvery
        q.async {
            guard let t = self.timer, self.currentScanInterval != wanted else { return }
            self.currentScanInterval = wanted
            let leeway: DispatchTimeInterval = hasPending ? .seconds(10) : .seconds(60)
            t.schedule(deadline: .now() + wanted, repeating: wanted, leeway: leeway)
        }
    }

    /// 立即处理一次 (force: the watchdog runs now and waiting retries are retried now)
    func runNow() { q.async { self.kick(force: true) } }

    private func kick(force: Bool) {
        guard enabled || force else { return }
        lock.lock()
        if running { lock.unlock(); return }
        running = true
        lock.unlock()
        let bg = beginBG()
        Task.detached(priority: .utility) {
            await self.round(force: force)
            self.finishRun()
            self.endBG(bg)
        }
    }
    /// synchronous on purpose: NSLock may not be taken directly inside an async context
    private func finishRun() { lock.lock(); running = false; lock.unlock() }
    private func beginBG() -> UIBackgroundTaskIdentifier {
        var id = UIBackgroundTaskIdentifier.invalid
        DispatchQueue.main.sync { id = UIApplication.shared.beginBackgroundTask(withName: "aiw.callrec") { } }
        return id
    }
    private func endBG(_ id: UIBackgroundTaskIdentifier) {
        guard id != .invalid else { return }
        DispatchQueue.main.async { UIApplication.shared.endBackgroundTask(id) }
    }
    private func ui(_ f: @escaping () -> Void) { DispatchQueue.main.async(execute: f) }

    // ---------------------------------------------------------------- one round
    private func round(force: Bool) async {
        ui { self.busy = true }
        if watchdogOn && (force || Date().timeIntervalSince(lastWatchdog) >= CallRecorder.watchdogEvery - 5) {
            lastWatchdog = Date()
            CallRecorder.setPhase("守护录音机")
            await watchdog(force: force)
        }
        // v4.0.53: the folder hardly ever moves; look again only every 30 min, on 「立即处理一次」, or when it is gone
        let cur = activeDirSync
        if force || cur.isEmpty || !FileManager.default.fileExists(atPath: cur) || Date().timeIntervalSince(lastProbe) >= 1800 {
            CallRecorder.setPhase("找录音目录")
            autoreleasepool { probe() }
            lastProbe = Date()
        }
        CallRecorder.setPhase("处理中")
        defer { CallRecorder.setPhase("空闲") }
        let dir = activeDirSync
        var done = 0, kept = 0
        if API.shared.configured, !dir.isEmpty {
            CallRecorder.setPhase("查通话状态")
            let inCall = autoreleasepool { callActive() }
            CallRecorder.setPhase("处理中")
            let now = Date().timeIntervalSince1970
            let roundStart = now
            var processedInPass = 0
            for f in listAudio(dir) {
                if !enabled { break }
                // If a new phone call started while clearing historical backlog, pause so the brand-new call gets handled first after hang-up
                if callActive() { break }
                // a group is finished when none of its files (mixed + channel files) changed for stableSeconds
                guard finished(f.path, size: f.groupSize, mtime: f.groupMtime, now: Date().timeIntervalSince1970, inCall: inCall) else { continue }
                if !force, let st = files[f.path] {
                    if st.nextTry > now { continue }
                    if !st.md5.isEmpty, let b = backoffs[st.md5], b.nextTry > now { continue }
                }
                guard let r = await handle(f, force: force) else { continue }
                if r { done += 1 } else { kept += 1 }
                processedInPass += 1
                // Every 8 backlog files, check if a brand-new recording appeared; if so, restart round newest-first immediately
                if processedInPass % 8 == 0 {
                    let newest = listAudio(dir, fresh: true).first
                    if let n = newest, n.groupMtime > roundStart { break }
                }
            }
        }
        // forget files that are gone
        let alive = Set(listAudio(dir).map { $0.path })
        files = files.filter { alive.contains($0.key) }
        let weekAgo = Date().timeIntervalSince1970 - 7 * 86400
        backoffs = backoffs.filter { $0.value.at > weekAgo }
        saveState()
        let pending = files.count
        retuneTimer(hasPending: pending > 0 || kept > 0)
        ui {
            self.busy = false; self.lastRun = Date(); self.pendingCount = pending
            self.lastSummary = done + kept == 0 ? "没有新的已完成录音" : "本轮：处理完并删除 \(done) 个，保留待重试 \(kept) 个"
        }
        await report()
    }

    /// the stability rule (callrec_scan.Stability.observe)
    private func finished(_ path: String, size: Int64, mtime: Double, now: Double, inCall: Bool) -> Bool {
        guard var st = files[path], st.size == size, st.mtime == mtime else {
            let first = files[path] == nil
            var n = files[path] ?? FileState(size: size, mtime: mtime, since: now)
            n.size = size; n.mtime = mtime; n.since = now; n.md5 = ""
            files[path] = n
            return first && !inCall && size > 0 && (now - mtime) >= CallRecorder.stableSeconds + CallRecorder.minAge
        }
        if inCall || size <= 0 { return false }
        st.size = size
        return (now - st.since) >= CallRecorder.stableSeconds && (now - mtime) >= CallRecorder.minAge
    }

    func callActive() -> Bool {
        if calls.calls.contains(where: { !$0.hasEnded }) { return true }
        return KeepAlive.shared.inCall
    }
    /// the user is on the phone right now: screen on and unlocked
    func phoneInUse() -> Bool { PhoneLock.screenOn == true && PhoneLock.locked == false }

    // ---------------------------------------------------------------- one file
    /// true = processed and deleted from the phone, false = kept for a later try, nil = skipped (still backing off)
    private func handle(_ f: AudioFile, force: Bool = false) async -> Bool? {
        let path = f.path, size = f.size, mtime = f.mtime
        let name = (path as NSString).lastPathComponent
        let shown = CallRecorder.displayName(path, mtime: mtime)
        var st = files[path] ?? FileState(size: size, mtime: mtime, since: Date().timeIntervalSince1970)
        st.attempts += 1
        /// transient = come back next round (the server is still working); otherwise back off per md5:
        /// 10 min, 30 min, 2 h, then every 6 h (retryAt / serverFails: what the server already counted)
        func keep(_ why: String, transient: Bool = false, retryAt: Double = 0, serverFails: Int = 0) -> Bool {
            let now = Date().timeIntervalSince1970
            st.lastError = why
            var fails = st.attempts
            if transient {
                st.nextTry = now + 60
            } else if !st.md5.isEmpty {
                var b = backoffs[st.md5] ?? Backoff()
                b.fails = serverFails > 0 ? max(b.fails, serverFails) : b.fails + 1
                b.nextTry = max(now + CallRecorder.backoffSeconds(b.fails), retryAt)
                b.lastError = why; b.at = now
                backoffs[st.md5] = b
                fails = b.fails; st.nextTry = b.nextTry
            } else {
                st.nextTry = max(now + CallRecorder.backoffSeconds(st.attempts), retryAt)
            }
            files[path] = st
            let f = DateFormatter(); f.dateFormat = "M/d HH:mm"
            let tail = transient ? "" : "（失败 \(fails) 次，\(f.string(from: Date(timeIntervalSince1970: st.nextTry))) 自动重试，可点「立即处理一次」）"
            log(st.md5.isEmpty ? path : st.md5, shown, why + tail, ok: false)
            return false
        }
        // readable in-process, else a root-helper copy into aiw's tmp
        var readPath = path
        var tmpCopy: String?
        if !FileManager.default.isReadableFile(atPath: path) {
            guard let c = helperCopy(path) else { return keep("读不到这个录音文件（无权限）") }
            readPath = c; tmpCopy = c
        }
        defer { if let t = tmpCopy { try? FileManager.default.removeItem(atPath: t) } }
        guard let md5 = CallRecorder.md5(readPath) else { return keep("计算 MD5 失败") }
        st.md5 = md5
        // v4.0.27 分声道: the recording's channel files (保留通道), read the same way (root-helper copies removed after)
        var parts: [PartFile] = []
        defer { for x in parts { if let t = x.tmp { try? FileManager.default.removeItem(atPath: t) } } }
        for p in f.parts {
            var rp = p.path, tc: String? = nil
            if !FileManager.default.isReadableFile(atPath: p.path) {
                guard let c = helperCopy(p.path) else { return keep("读不到分声道文件（无权限）") }
                rp = c; tc = c
            }
            guard let pm = CallRecorder.md5(rp) else { return keep("计算分声道文件 MD5 失败") }
            parts.append(PartFile(file: p, md5: pm, read: rp, tmp: tc))
        }
        let chans = CallRecorder.channelCount(readPath)
        let partNames = parts.map { ($0.file.path as NSString).lastPathComponent }
        let info = !parts.isEmpty ? "检测到分声道：\(parts.count) 个分通道文件（\(partNames.joined(separator: "、"))）"
            : chans == 2 ? "检测到分声道：双声道文件（左/右声道分开转写）"
            : "未检测到分声道（单声道混音，按说话人A/B区分；可在巨魔录音机打开「保留通道」）"
        ui { self.splitInfo = shown + "：" + info }
        if !force, let b = backoffs[md5], b.nextTry > Date().timeIntervalSince1970 {
            // the same recording under another path / after the list was rebuilt: still waiting, nothing to log
            st.attempts -= 1; st.nextTry = b.nextTry; files[path] = st
            return nil
        }
        do {
            let partsBody: [JSON] = parts.map { ["name": ($0.file.path as NSString).lastPathComponent, "md5": $0.md5, "size": $0.file.size] }
            var s = try await API.shared.obj("POST", "/api/callrec/check", ["md5": md5, "size": size, "name": name, "force": force,
                                                                          "parts": partsBody])
            if s.b("backoff") && !s.b("need_audio") && !s.b("transcript_ok") {
                // the server is backing off this file (transcription failed lately): do not re-send it
                let why = s.s("error").isEmpty ? "转写失败，等待重试" : s.s("error")
                return keep("已保留：" + why, retryAt: s.d("retry_at"), serverFails: Int(s.d("asr_fails")))
            }
            if s.b("need_audio") {
                // the channel files first: the recording's upload names them and the server takes them along
                for x in parts {
                    let pn = (x.file.path as NSString).lastPathComponent
                    var pc = URLComponents()
                    pc.queryItems = [URLQueryItem(name: "group", value: md5), URLQueryItem(name: "md5", value: x.md5),
                                     URLQueryItem(name: "size", value: String(x.file.size)), URLQueryItem(name: "name", value: pn)]
                    let pqs = (pc.percentEncodedQuery ?? "").replacingOccurrences(of: "+", with: "%2B")
                    _ = try await API.shared.postFile("/api/callrec/upload_part?" + pqs, file: URL(fileURLWithPath: x.read),
                                                      contentType: "audio/" + (pn as NSString).pathExtension.lowercased(), timeout: 1800) { _ in }
                }
                let partsJSON = (try? JSONSerialization.data(withJSONObject: partsBody)).flatMap { String(data: $0, encoding: .utf8) } ?? "[]"
                let meta = metaFor(path, mtime: mtime, readPath: readPath)
                var comps = URLComponents()
                comps.queryItems = [URLQueryItem(name: "md5", value: md5), URLQueryItem(name: "size", value: String(size)),
                                    URLQueryItem(name: "name", value: name),
                                    URLQueryItem(name: "device_id", value: DeviceBridge.shared.deviceId),
                                    URLQueryItem(name: "recorded_at", value: String(format: "%.0f", meta.start)),
                                    URLQueryItem(name: "duration", value: String(format: "%.1f", meta.duration)),
                                    URLQueryItem(name: "meta", value: meta.json),
                                    URLQueryItem(name: "parts", value: partsJSON)]
                // URLQueryItem leaves "+" alone, which a server reads as a space (+86 numbers in meta)
                let qs = (comps.percentEncodedQuery ?? "").replacingOccurrences(of: "+", with: "%2B")
                let ct = "audio/" + ((name as NSString).pathExtension.lowercased())
                s = try await API.shared.postFile("/api/callrec/upload?" + qs, file: URL(fileURLWithPath: readPath),
                                                  contentType: ct, timeout: 1800) { _ in }
            }
            let rid = s.s("id")
            st.serverId = rid
            // wait for the server (archive-only takes ~1-2s; full transcribe + summary takes longer), at most ~3 minutes
            var tries = 0
            while !rid.isEmpty && (s.b("processing") || s.s("status") == "new") && tries < 40 {
                let waitNs: UInt64 = tries < 4 ? 1_500_000_000 : 5_000_000_000
                try await Task.sleep(nanoseconds: waitNs)
                s = try await API.shared.obj("GET", "/api/callrec/items/\(rid)/status")
                tries += 1
            }
            if s.b("processing") { return keep("服务器还在处理，下一轮再看", transient: true) }
            // the delete gate: re-read the file right now
            let nowSize = CallRecorder.fileSize(path)
            let nowMd5 = tmpCopy == nil ? CallRecorder.md5(path) : (helperCopy(path).flatMap { c -> String? in
                defer { try? FileManager.default.removeItem(atPath: c) }
                return CallRecorder.md5(c)
            })
            guard CallRecorder.mayDelete(localSize: size, localMd5: md5, s, nowSize: nowSize, nowMd5: nowMd5) else {
                var why = s.s("error")
                if why.isEmpty {
                    why = !s.b("transcript_ok") ? "转写未完成" : !s.b("summary_ok") ? "摘要未完成" : !s.b("drive_ok") ? "云盘未核对通过" : "核对不一致"
                }
                return keep("已保留：" + why, retryAt: s.d("retry_at"), serverFails: Int(s.d("asr_fails")))
            }
            // v4.0.27: every channel file must be archived with the same size + md5, and still be that file right now
            var nowParts: [String: (Int64?, String?)] = [:]
            for x in parts {
                var nm: String? = nil
                if x.tmp == nil { nm = CallRecorder.md5(x.file.path) }
                else if let c = helperCopy(x.file.path) {
                    nm = CallRecorder.md5(c)
                    try? FileManager.default.removeItem(atPath: c)
                }
                nowParts[x.md5] = (CallRecorder.fileSize(x.file.path), nm)
            }
            guard CallRecorder.mayDeleteParts(parts.map { ($0.md5, $0.file.size) }, s, now: nowParts) else {
                return keep("已保留：分声道文件云盘未核对通过", retryAt: s.d("retry_at"))
            }
            // the whole group: channel files first, the recording last (a leftover recording alone is retried)
            guard deleteFiles(parts.map { $0.file.path }) else { return keep("核对通过，但分声道文件删除失败（权限），下次再试") }
            guard deleteFile(path) else { return keep("核对通过，但删除失败（权限），下次再试") }
            _ = try? await API.shared.obj("POST", "/api/callrec/items/\(rid)/deleted", ["md5": md5, "size": size])
            files[path] = nil
            backoffs[md5] = nil
            let summaryMsg = s.b("archive_only")
                ? "历史录音已仅转存云盘并核对一致，已从手机删除"
                : "已转写、摘要、存入云盘并核对一致，已从手机删除"
            log(md5, shown, summaryMsg + (parts.isEmpty ? "" : "（连同 \(parts.count) 个分声道文件）"), ok: true)
            return true
        } catch {
            return keep("上传/处理失败：\(error.localizedDescription)")
        }
    }

    /// The phone's last check before deleting (callrec_scan.may_delete). Every condition must hold.
    static func mayDelete(localSize: Int64, localMd5: String, _ s: JSON, nowSize: Int64?, nowMd5: String?) -> Bool {
        let md5 = localMd5.lowercased()
        let drive = s.o("drive")
        let contentOK = s.b("archive_only") || (s.b("transcript_ok") && s.b("summary_ok"))
        guard contentOK, s.b("drive_ok"), s.b("delete_ok") else { return false }
        guard !md5.isEmpty, drive.s("md5").lowercased() == md5, s.s("md5").lowercased() == md5 else { return false }
        guard Int64(drive.d("size")) == localSize, Int64(s.d("size")) == localSize else { return false }
        guard let ns = nowSize, ns == localSize, let nm = nowMd5, nm.lowercased() == md5 else { return false }
        return true
    }

    /// v4.0.27: each local channel file (md5, size) is listed by the server with a verified Drive copy of the same size
    /// + md5 (callrec_scan.may_delete_group), and right now still has that size + md5
    static func mayDeleteParts(_ local: [(String, Int64)], _ s: JSON, now: [String: (Int64?, String?)]) -> Bool {
        let srv = s.a("parts")
        for (md5, size) in local {
            let m = md5.lowercased()
            guard let p = srv.first(where: { $0.s("md5").lowercased() == m }), p.b("drive_ok"),
                  p.s("drive_md5").lowercased() == m, Int64(p.d("drive_size")) == size, Int64(p.d("size")) == size else { return false }
            guard let n = now[md5], let ns = n.0, ns == size, let nm = n.1, nm.lowercased() == m else { return false }
        }
        return true
    }

    /// several audio files of one recording: in-process first, the rest in one root-helper call (callrec-rm a b …)
    private func deleteFiles(_ paths: [String]) -> Bool {
        var left: [String] = []
        for p in paths { if (try? FileManager.default.removeItem(atPath: p)) == nil { left.append(p) } }
        if !left.isEmpty { _ = helper(["callrec-rm"] + left, timeout: 20) }
        return paths.allSatisfy { !FileManager.default.fileExists(atPath: $0) }
    }

    private func deleteFile(_ path: String) -> Bool {
        do { try FileManager.default.removeItem(atPath: path) } catch {
            if let r = helper(["callrec-rm", path], timeout: 15), r.b("ok") {} else { return false }
        }
        return !FileManager.default.fileExists(atPath: path)
    }

    // ---------------------------------------------------------------- metadata (counterpart / app / time)
    // Feature-based metadata reader for TrollRecorder (works across TR 1.x / 2.x / DCIM / Preferences layouts without hardcoding one schema)
    private struct Meta { let start: Double; let duration: Double; let json: String }
    private static let genericMetaNames: Set<String> = [
        "audio", "audio.mixed", "audio.mixed.m4a", "mixed", "merged", "recording", "record", "output",
        "mic", "microphone", "speaker", "uplink", "downlink", "local", "remote", "channel1", "channel2",
        "m4a", "aac", "wav", "caf", "mp3", "iphone", "ipad", "trollrecorder", "trapp", "wiki.qaq.trapp",
        "unknown", "未知", "未知对方", "default", "none", "null", "nil", "true", "false",
        // App / call-type / direction labels must NEVER be mistaken for a contact name
        "电话", "手机", "通话", "语音通话", "视频通话", "网络电话", "微信", "微信语音", "微信视频",
        "facetime", "facetime音频", "facetime视频", "phone", "call", "mobilephone", "incallservice",
        "telephony", "cellular", "wechat", "weixin", "qq", "whatsapp", "telegram", "dingtalk", "钉钉", "飞书",
        "去电", "来电", "呼出", "呼入", "已拨", "已接", "未接", "outgoing", "incoming", "missed", "dialed", "received"
    ]
    private static let phonePattern = try! NSRegularExpression(pattern: "^\\+?[0-9][0-9\\s\\-()]{2,24}$")
    private static let uuidPattern = try! NSRegularExpression(pattern: "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

    static func looksLikeWeChatId(_ s: String) -> Bool {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard t.count >= 6 && t.count <= 80 else { return false }
        let low = t.lowercased()
        return low.hasPrefix("wxid_") || low.hasPrefix("gh_") || low.hasSuffix("@chatroom") || low.hasSuffix("@openim")
    }

    static func isLocalOrSelfKey(_ k: String) -> Bool {
        if k.isEmpty { return false }
        if k.contains("local") || k.contains("senderidentity") || k.contains("sender_identity") ||
            k.contains("owner") || k.contains("myphone") || k.contains("mynumber") ||
            k.contains("myname") || k.contains("my_") || k.contains("self") ||
            k.contains("sim") || k.contains("carrier") || k.contains("subscription") ||
            k.contains("device") || k.contains("host") || k.contains("currentuser") ||
            k.contains("loginuser") || k.contains("from_me") || k.contains("me_") {
            return true
        }
        return k == "me" || k == "my" || k == "line"
    }

    static func dictIsLocalParticipant(_ dict: [String: Any]) -> Bool {
        for (rawKey, v) in dict {
            let k = rawKey.lowercased()
            if k == "islocal" || k == "is_local" || k == "isme" || k == "is_me" || k == "isself" || k == "is_self" {
                if let b = v as? Bool, b { return true }
                if let n = v as? NSNumber, n.boolValue { return true }
                if let s = v as? String, ["1", "true", "yes"].contains(s.lowercased()) { return true }
            }
            if (k == "role" || k == "side" || k == "type"), let s = v as? String {
                let low = s.lowercased()
                if low == "local" || low == "me" || low == "self" { return true }
            }
        }
        return false
    }

    /// Derive the device owner's own name from UIDevice.current.name (e.g. "庹正伟的iPhone" -> "庹正伟") so we never
    /// mistakenly label a stranger call with the owner's own name from local SIM/device/Me-card metadata.
    private static func ownerNameFromDevice() -> String {
        let dev = UIDevice.current.name.trimmingCharacters(in: .whitespacesAndNewlines)
        for sep in ["的iPhone", "的 iPhone", "的iPad", "的 iPad", "'s iPhone", "’s iPhone", "'s iPad"] {
            if let r = dev.range(of: sep, options: .caseInsensitive) {
                let prefix = String(dev[..<r.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
                if prefix.count >= 2 && prefix.count <= 20 { return prefix }
            }
        }
        return ""
    }

    static func isOwnerSelfName(_ s: String) -> Bool {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return false }
        let owner = ownerNameFromDevice()
        if !owner.isEmpty && t.caseInsensitiveCompare(owner) == .orderedSame { return true }
        let dev = UIDevice.current.name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !dev.isEmpty && t.caseInsensitiveCompare(dev) == .orderedSame { return true }
        return false
    }

    private static func digitsOnly(_ s: String) -> String {
        String(s.filter { $0.isASCII && $0.isNumber })
    }

    static func looksGenericName(_ s: String) -> Bool {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if t.isEmpty || t.count > 100 { return true }
        let low = t.lowercased()
        if low.hasPrefix("/") || low.hasPrefix("file://") || low.hasPrefix("http://") || low.hasPrefix("https://") { return true }
        if low.hasPrefix("com.apple.") || low.hasPrefix("com.tencent.") || low.hasPrefix("wiki.qaq.") { return true }
        if genericMetaNames.contains(low) { return true }
        for ext in [".m4a", ".caf", ".wav", ".mp3", ".aac", ".json", ".plist"] { if low.hasSuffix(ext) { return true } }
        if t.count == 36 && match(uuidPattern, t) { return true }
        return false
    }

    static func looksLikePhone(_ s: String) -> Bool {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard t.count >= 3 && t.count <= 26 else { return false }
        guard match(phonePattern, t) else { return false }
        let d = digitsOnly(t)
        guard d.count >= 3 && d.count <= 16 else { return false }
        if d.count == 4 && (d.hasPrefix("19") || d.hasPrefix("20") || d.hasPrefix("21")) { return false }
        if (d.count == 10 || d.count == 13) && !t.hasPrefix("+") && !t.contains("-") && !t.contains(" ") {
            if let c0 = d.first, c0 == "1", let c1 = d.dropFirst().first, c1 >= "5" && c1 <= "9" { return false }
        }
        return true
    }

    static func normalizeAppName(_ raw: String) -> String {
        let low = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if low.isEmpty { return "" }
        if low.contains("tencent.xin") || low.contains("wechat") || low.contains("微信") || low.contains("weixin") { return "微信" }
        if low.contains("facetime") { return "FaceTime" }
        if low.contains("mobilephone") || low.contains("incallservice") || low.contains("telephony") ||
            low.contains("cellular") || low == "phone" || low == "call" || low.contains("电话") { return "电话" }
        if low.contains("tencent.mqq") || low == "qq" { return "QQ" }
        if low.contains("whatsapp") { return "WhatsApp" }
        if low.contains("telegram") { return "Telegram" }
        if low.contains("dingtalk") || low.contains("钉钉") { return "钉钉" }
        if low.contains("feishu") || low.contains("lark") || low.contains("飞书") { return "飞书" }
        return ""
    }

    static func normalizeDirection(_ keyLow: String, _ val: Any) -> String {
        if let b = val as? Bool {
            if keyLow.contains("outgoing") || keyLow.contains("originated") { return b ? "outgoing" : "incoming" }
            if keyLow.contains("incoming") { return b ? "incoming" : "outgoing" }
            return ""
        }
        if let n = val as? NSNumber {
            let iv = n.intValue
            if keyLow.contains("outgoing") || keyLow.contains("originated") { return iv != 0 ? "outgoing" : "incoming" }
            if keyLow.contains("incoming") { return iv != 0 ? "incoming" : "outgoing" }
            return ""
        }
        guard let s = val as? String else { return "" }
        let low = s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if ["out", "outgoing", "呼出", "去电", "dialed"].contains(low) { return "outgoing" }
        if ["in", "incoming", "呼入", "来电", "received"].contains(low) { return "incoming" }
        if keyLow.contains("outgoing") || keyLow.contains("originated") {
            if ["1", "true", "yes"].contains(low) { return "outgoing" }
            if ["0", "false", "no"].contains(low) { return "incoming" }
        }
        return ""
    }

    private static func extractString(key k: String, value sv: String, into out: inout [String: String], nameScore: inout Int, numScore: inout Int) {
        if sv.isEmpty || sv.count > 160 { return }
        if isLocalOrSelfKey(k) { return }
        if k.contains("bundle") || k.contains("app") || k.contains("provider") ||
            k.contains("source") || k.contains("service") || k.contains("process") || k.contains("client") {
            let ap = normalizeAppName(sv)
            if !ap.isEmpty && (out["app"] ?? "").isEmpty { out["app"] = ap }
        }
        // WeChat internal ID (wxid_...): save as wxid and never treat as final display name
        if looksLikeWeChatId(sv) {
            if (out["wxid"] ?? "").isEmpty { out["wxid"] = sv }
            if (out["app"] ?? "").isEmpty { out["app"] = "微信" }
            return
        }
        var nsc = 0
        if k.contains("remote") || k.contains("caller") || k.contains("callee") ||
            k.contains("recipient") || k.contains("receiver") || k.contains("dialed") ||
            k.contains("destination") || k.contains("target") || k.contains("peer") ||
            k.contains("participant") || k == "to" {
            nsc = 4
        } else if k.contains("address") || k.contains("handle") {
            nsc = 2
        } else if k.contains("phone") || k.contains("number") || k.contains("tel") || k.contains("mobile") {
            nsc = 1
        }
        if nsc > 0 {
            if looksLikePhone(sv) {
                if nsc > numScore || (out["number"] ?? "").isEmpty { out["number"] = sv; numScore = nsc }
            } else if !looksGenericName(sv) && !isOwnerSelfName(sv) && nameScore < 2 && nsc >= 2 {
                out["name"] = sv; nameScore = 2
            }
        }
        // Never score app/bundle/provider/service/file keys as a contact name
        if k.contains("bundle") || k.contains("appname") || k.contains("provider") ||
            k.contains("service") || k.contains("process") || k.contains("filename") ||
            k.contains("filepath") || k.contains("dirname") {
            return
        }
        var score = 0
        if k.contains("localizedcaller") || k.contains("callername") || k.contains("calleename") ||
            k.contains("recipientname") || k.contains("receivername") || k.contains("contactname") ||
            k.contains("displayname") || k.contains("remark") || k.contains("nickname") ||
            k.contains("peername") || k.contains("remotename") || k.contains("participantname") ||
            k.contains("friendname") || k.contains("chatname") || k.contains("conversationname") ||
            k.contains("sessionname") || k.contains("wxname") || k.contains("wechatname") ||
            k.contains("toname") || k.contains("targetname") {
            score = 4
        } else if k.contains("caller") || k.contains("callee") || k.contains("recipient") ||
            k.contains("receiver") || k.contains("contact") || k.contains("peer") ||
            k.contains("remote") || k.contains("participant") || k.contains("counterpart") ||
            k.contains("alias") || k.contains("who") || k.contains("friend") ||
            k.contains("dialed") || k.contains("destination") || k.contains("target") ||
            k.contains("person") || k.contains("member") || k == "to" {
            score = 3
        } else if k == "name" {
            score = 1
        }
        if score > 0 && !looksGenericName(sv) {
            if looksLikePhone(sv) {
                if score > numScore || (out["number"] ?? "").isEmpty { out["number"] = sv; numScore = score }
            } else if !isOwnerSelfName(sv) && score > nameScore {
                out["name"] = sv; nameScore = score
            }
        }
    }

    static func extractFeatures(from obj: Any, parentKey: String = "", depth: Int = 0, into out: inout [String: String], nameScore: inout Int, numScore: inout Int) {
        guard depth <= 5 else { return }
        if isLocalOrSelfKey(parentKey) { return }
        if let arr = obj as? [Any] {
            for it in arr {
                if let rawStr = it as? String {
                    let sv = rawStr.trimmingCharacters(in: .whitespacesAndNewlines)
                    if sv.count > 2 && (sv.hasPrefix("{") || sv.hasPrefix("[")),
                       let jd = sv.data(using: .utf8),
                       let parsed = try? JSONSerialization.jsonObject(with: jd) {
                        extractFeatures(from: parsed, parentKey: parentKey, depth: depth + 1, into: &out, nameScore: &nameScore, numScore: &numScore)
                    } else {
                        extractString(key: parentKey, value: sv, into: &out, nameScore: &nameScore, numScore: &numScore)
                    }
                } else {
                    extractFeatures(from: it, parentKey: parentKey, depth: depth + 1, into: &out, nameScore: &nameScore, numScore: &numScore)
                }
            }
            return
        }
        guard let dict = obj as? [String: Any] else { return }
        if dictIsLocalParticipant(dict) { return }
        for (rawKey, v) in dict {
            let k = rawKey.lowercased()
            if isLocalOrSelfKey(k) { continue }
            if v is [String: Any] || v is [Any] {
                extractFeatures(from: v, parentKey: k, depth: depth + 1, into: &out, nameScore: &nameScore, numScore: &numScore)
                continue
            }
            if k.contains("direction") || k.contains("outgoing") || k.contains("incoming") || k.contains("originated") {
                if (out["direction"] ?? "").isEmpty {
                    let d = normalizeDirection(k, v)
                    if !d.isEmpty { out["direction"] = d }
                }
            }
            guard let rawStr = v as? String else { continue }
            let sv = rawStr.trimmingCharacters(in: .whitespacesAndNewlines)
            if sv.isEmpty || sv.count > 160 { continue }

            if sv.count > 2 && (sv.hasPrefix("{") || sv.hasPrefix("[")),
               let jd = sv.data(using: .utf8),
               let parsed = try? JSONSerialization.jsonObject(with: jd) {
                extractFeatures(from: parsed, parentKey: k, depth: depth + 1, into: &out, nameScore: &nameScore, numScore: &numScore)
                continue
            }
            extractString(key: k, value: sv, into: &out, nameScore: &nameScore, numScore: &numScore)
        }
    }

    private static func toUnixTs(_ raw: Double) -> Double {
        if raw <= 0 { return 0 }
        if raw > 1e12 && raw < 5e12 { return raw / 1000.0 }      // Unix ms
        if raw > 1.2e9 && raw < 4.5e9 { return raw }             // Unix s
        if raw > 3e8 && raw < 2e9 { return raw + 978307200.0 }   // Apple CFAbsoluteTime (CoreData)
        return 0
    }

    private static func readRowDict(_ stmt: OpaquePointer) -> [String: Any] {
        var row: [String: Any] = [:]
        let n = sqlite3_column_count(stmt)
        for i in 0..<n {
            guard let cn = sqlite3_column_name(stmt, i) else { continue }
            let k = String(cString: cn)
            switch sqlite3_column_type(stmt, i) {
            case SQLITE_TEXT:
                if let tv = sqlite3_column_text(stmt, i) { row[k] = String(cString: tv) }
            case SQLITE_INTEGER:
                row[k] = Int64(sqlite3_column_int64(stmt, i))
            case SQLITE_FLOAT:
                row[k] = sqlite3_column_double(stmt, i)
            case SQLITE_BLOB:
                if let b = sqlite3_column_blob(stmt, i) {
                    let sz = Int(sqlite3_column_bytes(stmt, i))
                    if sz > 0 && sz <= 65536 {
                        let data = Data(bytes: b, count: sz)
                        if let pl = try? PropertyListSerialization.propertyList(from: data, format: nil) {
                            row[k] = pl
                        } else if let str = String(data: data, encoding: .utf8), !str.isEmpty {
                            row[k] = str
                        }
                    }
                }
            default:
                break
            }
        }
        return row
    }

    private func scanTRSqlite(_ dbPath: String, audioPath: String, folderId: String, startTs: Double,
                              into out: inout [String: String], nameScore: inout Int, numScore: inout Int) {
        var db: OpaquePointer?
        guard sqlite3_open_v2(dbPath, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK, let db = db else {
            if let db = db { sqlite3_close(db) }
            return
        }
        defer { sqlite3_close(db) }

        var tables: [String] = []
        var tstmt: OpaquePointer?
        if sqlite3_prepare_v2(db, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'", -1, &tstmt, nil) == SQLITE_OK, let ts = tstmt {
            while sqlite3_step(ts) == SQLITE_ROW {
                if let tn = sqlite3_column_text(ts, 0) { tables.append(String(cString: tn)) }
            }
            sqlite3_finalize(ts)
        }

        let fname = (audioPath as NSString).lastPathComponent
        let genericFile = fname.lowercased().hasPrefix("audio.") || fname.lowercased() == "audio.m4a"
        var needles: [String] = []
        if folderId.count >= 4 && folderId != "Recordings" { needles.append(folderId) }
        if !genericFile && fname.count >= 4 { needles.append(fname) }

        for tbl in tables where !tbl.contains("\"") {
            var locCols: [String] = []
            var tsCols: [String] = []
            var hasContactFeature = false
            var pstmt: OpaquePointer?
            if sqlite3_prepare_v2(db, "PRAGMA table_info(\"\(tbl)\")", -1, &pstmt, nil) == SQLITE_OK, let ps = pstmt {
                while sqlite3_step(ps) == SQLITE_ROW {
                    guard let cn = sqlite3_column_text(ps, 1) else { continue }
                    let c = String(cString: cn)
                    let cl = c.lowercased()
                    if cl.contains("name") || cl.contains("caller") || cl.contains("callee") ||
                        cl.contains("recipient") || cl.contains("receiver") || cl.contains("dialed") ||
                        cl.contains("contact") || cl.contains("peer") || cl.contains("remote") ||
                        cl.contains("participant") || cl.contains("phone") || cl.contains("number") ||
                        cl.contains("handle") || cl.contains("address") || cl.contains("remark") ||
                        cl.contains("nick") || cl.contains("title") || cl.contains("meta") ||
                        cl.contains("info") || cl.contains("json") || cl.contains("extra") {
                        hasContactFeature = true
                    }
                    if cl.contains("path") || cl.contains("file") || cl.contains("dir") ||
                        cl.contains("folder") || cl.contains("url") || cl.contains("uuid") ||
                        cl.contains("ident") || cl == "id" || cl.contains("record_id") ||
                        cl.contains("recording_id") || cl.contains("key") {
                        locCols.append(c)
                    }
                    if cl.contains("date") || cl.contains("time") || cl.contains("created") ||
                        cl.contains("start") || cl.contains("recorded") || cl.contains("timestamp") ||
                        cl.hasSuffix("_at") || cl == "ts" {
                        tsCols.append(c)
                    }
                }
                sqlite3_finalize(ps)
            }
            guard hasContactFeature else { continue }

            var matched: [String: Any]?
            for lc in locCols where !lc.contains("\"") && matched == nil {
                for nd in needles {
                    var qstmt: OpaquePointer?
                    let sql = "SELECT * FROM \"\(tbl)\" WHERE CAST(\"\(lc)\" AS TEXT) LIKE ? LIMIT 1"
                    if sqlite3_prepare_v2(db, sql, -1, &qstmt, nil) == SQLITE_OK, let qs = qstmt {
                        let pat = "%\(nd)%"
                        sqlite3_bind_text(qs, 1, pat, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
                        if sqlite3_step(qs) == SQLITE_ROW { matched = CallRecorder.readRowDict(qs) }
                        sqlite3_finalize(qs)
                    }
                    if matched != nil { break }
                }
            }
            if matched == nil, startTs > 0, let tc = tsCols.first, !tc.contains("\"") {
                var qstmt: OpaquePointer?
                let sql = "SELECT * FROM \"\(tbl)\" ORDER BY \"\(tc)\" DESC LIMIT 200"
                var bestDiff = 121.0
                if sqlite3_prepare_v2(db, sql, -1, &qstmt, nil) == SQLITE_OK, let qs = qstmt {
                    let tsSet = Set(tsCols)
                    let colCount = sqlite3_column_count(qs)
                    while sqlite3_step(qs) == SQLITE_ROW {
                        var rowDiff = 999_999.0
                        for i in 0..<colCount {
                            guard let cn = sqlite3_column_name(qs, i) else { continue }
                            let k = String(cString: cn)
                            if !tsSet.contains(k) { continue }
                            let u = CallRecorder.toUnixTs(sqlite3_column_double(qs, i))
                            if u > 0 { rowDiff = min(rowDiff, abs(u - startTs)) }
                        }
                        if rowDiff < bestDiff {
                            bestDiff = rowDiff
                            matched = CallRecorder.readRowDict(qs)
                        }
                    }
                    sqlite3_finalize(qs)
                }
            }
            if let row = matched {
                CallRecorder.extractFeatures(from: row, into: &out, nameScore: &nameScore, numScore: &numScore)
                if !(out["name"] ?? "").isEmpty { return }
            }
        }
    }

    /// Resolve a phone number to an iOS Contacts display name if Contacts permission is ALREADY granted (never prompts in background).
    private static func resolveContactName(forPhone rawPhone: String) -> String {
        guard CNContactStore.authorizationStatus(for: .contacts) == .authorized else { return "" }
        let phone = rawPhone.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !phone.isEmpty else { return "" }
        let store = CNContactStore()
        let keys: [CNKeyDescriptor] = [
            CNContactGivenNameKey as CNKeyDescriptor,
            CNContactFamilyNameKey as CNKeyDescriptor,
            CNContactNicknameKey as CNKeyDescriptor,
            CNContactOrganizationNameKey as CNKeyDescriptor,
            CNContactFormatter.descriptorForRequiredKeys(for: .fullName)
        ]
        let pred = CNContact.predicateForContacts(matching: CNPhoneNumber(stringValue: phone))
        guard let list = try? store.unifiedContacts(matching: pred, keysToFetch: keys), let c = list.first else { return "" }
        if !c.nickname.isEmpty { return c.nickname }
        if let full = CNContactFormatter.string(from: c, style: .fullName)?.trimmingCharacters(in: .whitespacesAndNewlines), !full.isEmpty { return full }
        let combined = (c.familyName + c.givenName).trimmingCharacters(in: .whitespacesAndNewlines)
        if !combined.isEmpty { return combined }
        return c.organizationName
    }

    private func metaFor(_ path: String, mtime: Double, readPath: String) -> Meta {
        CallRecorder.setPhase("读元数据")
        defer { CallRecorder.setPhase("处理中") }
        return autoreleasepool { metaForInner(path, mtime: mtime, readPath: readPath) }
    }
    private func metaForInner(_ path: String, mtime: Double, readPath: String) -> Meta {
        var dur = 0.0
        let asset = AVURLAsset(url: URL(fileURLWithPath: readPath))
        let d = CMTimeGetSeconds(asset.duration)
        if d.isFinite && d > 0 { dur = d }
        let start = dur > 0 ? mtime - dur : mtime
        var m: [String: String] = [:]
        var nameScore = 0
        var numScore = 0
        let fm = FileManager.default
        let dir = (path as NSString).deletingLastPathComponent
        let folderId = (dir as NSString).lastPathComponent

        // 1. All .json / .plist sidecar files in the recording folder (handles metadata.json, info.plist, <stem>.json, etc.)
        if let entries = try? fm.contentsOfDirectory(atPath: dir).sorted() {
            for fn in entries where !fn.hasPrefix(".") {
                let ext = (fn as NSString).pathExtension.lowercased()
                guard ext == "json" || ext == "plist" else { continue }
                let fp = (dir as NSString).appendingPathComponent(fn)
                if let sz = (try? fm.attributesOfItem(atPath: fp)[.size] as? NSNumber)?.int64Value, sz > 512 * 1024 { continue }
                guard let data = fm.contents(atPath: fp) else { continue }
                let obj: Any? = ext == "plist"
                    ? (try? PropertyListSerialization.propertyList(from: data, format: nil))
                    : (try? JSONSerialization.jsonObject(with: data))
                if let obj = obj { CallRecorder.extractFeatures(from: obj, into: &m, nameScore: &nameScore, numScore: &numScore) }
            }
        }

        // 2. Embedded AVURLAsset metadata tags: only parse structured JSON payloads (never blindly scrape MP4 artist/album/label as caller name)
        if (m["name"] ?? "").isEmpty || (m["number"] ?? "").isEmpty {
            for item in asset.commonMetadata {
                guard let sv = item.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines), !sv.isEmpty else { continue }
                if sv.hasPrefix("{"), let jd = sv.data(using: .utf8), let parsed = try? JSONSerialization.jsonObject(with: jd) {
                    CallRecorder.extractFeatures(from: parsed, into: &m, nameScore: &nameScore, numScore: &numScore)
                } else if CallRecorder.looksLikeWeChatId(sv) {
                    if (m["wxid"] ?? "").isEmpty { m["wxid"] = sv }
                    if (m["app"] ?? "").isEmpty { m["app"] = "微信" }
                } else if CallRecorder.looksLikePhone(sv) && (m["number"] ?? "").isEmpty {
                    m["number"] = sv; numScore = max(numScore, 1)
                }
            }
        }

        // 3. Feature-based read-only SQLite scan across TrollRecorder's ancestor / candidate / container directories
        if (m["name"] ?? "").isEmpty {
            var scanDirs: [String] = []
            var cur = dir
            for _ in 0..<4 where cur.count > 1 {
                cur = (cur as NSString).deletingLastPathComponent
                if !scanDirs.contains(cur) { scanDirs.append(cur) }
            }
            for c in CallRecorder.candidates + trContainerDirs() {
                if !scanDirs.contains(c) { scanDirs.append(c) }
            }
            var seenDb = Set<String>()
            for sd in scanDirs where (m["name"] ?? "").isEmpty {
                guard let en = fm.enumerator(atPath: sd) else { continue }
                while let rel = en.nextObject() as? String {
                    if en.level > 2 { en.skipDescendants(); continue }
                    let ext = (rel as NSString).pathExtension.lowercased()
                    guard ["sqlite", "sqlite3", "db", "storedata"].contains(ext) else { continue }
                    let dbp = (sd as NSString).appendingPathComponent(rel)
                    let norm = CallRecorder.normPath(dbp)
                    if seenDb.contains(norm) { continue }
                    seenDb.insert(norm)
                    CallRecorder.setPhase("扫数据库 \((dbp as NSString).lastPathComponent)")
                    autoreleasepool { scanTRSqlite(dbp, audioPath: path, folderId: folderId, startTs: start, into: &m, nameScore: &nameScore, numScore: &numScore) }
                    if !(m["name"] ?? "").isEmpty { break }
                }
            }
        }

        // 4. Root-helper feature scan fallback (when TrollRecorder's sidecars / SQLite DB are root-only)
        if (m["name"] ?? "").isEmpty || (m["app"] ?? "").isEmpty || (m["number"] ?? "").isEmpty {
            if let r = helper(["callrec-meta", path, String(format: "%.0f", start)], timeout: 12), r.b("ok") {
                let hn = r.s("name"), hnum = r.s("number"), hwx = r.s("wxid"), hap = r.s("app"), hdir = r.s("direction")
                if !hn.isEmpty && !CallRecorder.looksGenericName(hn) && !CallRecorder.looksLikeWeChatId(hn) && !CallRecorder.isOwnerSelfName(hn) && (m["name"] ?? "").isEmpty {
                    m["name"] = hn
                }
                if !hnum.isEmpty && (m["number"] ?? "").isEmpty { m["number"] = hnum }
                if !hwx.isEmpty && (m["wxid"] ?? "").isEmpty { m["wxid"] = hwx }
                if !hap.isEmpty && (m["app"] ?? "").isEmpty { m["app"] = hap }
                if !hdir.isEmpty && (m["direction"] ?? "").isEmpty { m["direction"] = hdir }
            }
        }

        // 5. Authoritative CallHistory.storedata cross-check (picks closest call within 180s, weighting duration agreement).
        //    iOS ZCALLRECORD.ZADDRESS / REMOTEPARTICIPANTHANDLES always holds the REMOTE party (never local SIM),
        //    and CallKit calls (WeChat) carry either ZNAME or wxid_... handle.
        do {
            let h = PhoneControl.shared.callHistory(limit: 80, filter: "all")
            var bestIt: JSON?
            var bestScore = 181.0
            for it in (h["items"] as? [JSON]) ?? [] {
                let ts = it.d("timestamp")
                guard ts > 0 else { continue }
                let callDur = it.d("duration")
                let diffStart = abs(ts - start)
                let diffEnd = (callDur > 0 && mtime > 0) ? abs((ts + callDur) - mtime) : diffStart
                let timeDiff = min(diffStart, diffEnd)
                guard timeDiff < 180 else { continue }
                // Reward matching duration so adjacent calls never get swapped
                let durPenalty = (dur > 0 && callDur > 0) ? min(40.0, abs(dur - callDur) * 0.5) : 0.0
                let score = timeDiff + durPenalty
                if score < bestScore {
                    bestScore = score
                    bestIt = it
                }
            }
            if let it = bestIt {
                let nm = it.s("name"), num = it.s("number"), ap = it.s("app")
                let chDir = it.b("originated") ? "outgoing" : "incoming"
                if (m["direction"] ?? "").isEmpty { m["direction"] = chDir }
                if (m["app"] ?? "").isEmpty { m["app"] = ap.isEmpty ? "电话" : ap }
                if CallRecorder.looksLikeWeChatId(num) {
                    m["wxid"] = num
                    if (m["app"] ?? "").isEmpty { m["app"] = "微信" }
                    if !nm.isEmpty && !CallRecorder.looksGenericName(nm) && !CallRecorder.looksLikeWeChatId(nm) && !CallRecorder.isOwnerSelfName(nm) {
                        m["name"] = nm
                    }
                } else if CallRecorder.looksLikePhone(num) {
                    // For cellular calls, CallHistory.storedata ZADDRESS is always the authoritative remote number
                    m["number"] = num
                    m.removeValue(forKey: "name")
                } else if !nm.isEmpty && !CallRecorder.looksGenericName(nm) && !CallRecorder.looksLikeWeChatId(nm) && !CallRecorder.isOwnerSelfName(nm) && (m["name"] ?? "").isEmpty {
                    m["name"] = nm
                }
            }
        }

        // 6. Final resolution:
        //    - WeChat (wxid): resolve via WCDB_Contact.sqlite (remark -> nickname)
        //    - Cellular phone call (has phone number, not WeChat/VoIP): GOLDEN RULE — ONLY trust Contacts / AddressBook
        //      lookup for that exact remote number. If the number is NOT in Contacts (stranger/hotline like 02568323874,
        //      13016224875, 12345), discard any scraped sidecar/SIM/owner label and display the exact remote number!
        if let nm = m["name"], (CallRecorder.looksGenericName(nm) || CallRecorder.looksLikeWeChatId(nm) || CallRecorder.isOwnerSelfName(nm)) {
            if CallRecorder.looksLikeWeChatId(nm) && (m["wxid"] ?? "").isEmpty { m["wxid"] = nm }
            m.removeValue(forKey: "name")
        }
        let isWeChat = (m["app"] == "微信") || !(m["wxid"] ?? "").isEmpty
        if let wx = m["wxid"], !wx.isEmpty, (m["name"] ?? "").isEmpty {
            if let r = helper(["callrec-wechat", wx], timeout: 6), r.b("ok") {
                let wxName = r.s("name")
                if !wxName.isEmpty && !CallRecorder.looksGenericName(wxName) && !CallRecorder.looksLikeWeChatId(wxName) {
                    m["name"] = wxName
                }
            }
        }
        if !isWeChat, let num = m["number"], !num.isEmpty, CallRecorder.looksLikePhone(num) {
            var resolved = CallRecorder.resolveContactName(forPhone: num)
            if resolved.isEmpty, let r = helper(["callrec-contact", num], timeout: 5), r.b("ok") {
                resolved = r.s("name")
            }
            if !resolved.isEmpty && !CallRecorder.looksGenericName(resolved) && !CallRecorder.isOwnerSelfName(resolved) {
                m["name"] = resolved
            } else {
                // Stranger / hotline number not in Contacts: NEVER let a leaked SIM/owner/local label replace the number!
                m.removeValue(forKey: "name")
            }
        }
        // Always set counterpart preferring resolved contact/WeChat name, then remote phone number, then wxid
        if let nm = m["name"], !nm.isEmpty, !CallRecorder.looksGenericName(nm), !CallRecorder.looksLikeWeChatId(nm), !CallRecorder.isOwnerSelfName(nm) {
            m["counterpart"] = nm
        } else if let num = m["number"], !num.isEmpty, !CallRecorder.looksGenericName(num) {
            m["counterpart"] = num
        } else if let wx = m["wxid"], !wx.isEmpty {
            m["counterpart"] = wx
        }
        let numTag = (m["number"] ?? "").isEmpty ? "none" : "phone(\((m["number"] ?? "").count)d)"
        let wxTag = (m["wxid"] ?? "").isEmpty ? "none" : "wxid"
        let nmTag = (m["name"] ?? "").isEmpty ? "none" : "contact"
        AiwDiag.log("录音", "元数据：app=\(m["app"] ?? "") dir=\(m["direction"] ?? "") num=\(numTag) wx=\(wxTag) name=\(nmTag)")

        let json = (try? JSONSerialization.data(withJSONObject: m)).flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
        return Meta(start: start, duration: dur, json: json)
    }

    // ---------------------------------------------------------------- folder discovery
    struct AudioFile { let path: String; let size: Int64; let mtime: Double
        /// v4.0.27: the recording's channel files (保留通道), uploaded / deleted with it
        var parts: [AudioFile] = []
        var groupSize: Int64 { size + parts.reduce(0) { $0 + $1.size } }
        var groupMtime: Double { max(mtime, parts.map { $0.mtime }.max() ?? 0) }
    }
    private struct PartFile { let file: AudioFile; let md5: String; let read: String; let tmp: String? }
    func probeAsync() { q.async { self.probe() } }
    /// probes every candidate; picks the folder to watch (the typed path wins)
    func probe() {
        var list = (customDir.isEmpty ? [] : [customDir]) + CallRecorder.candidates
        CallRecorder.setPhase("找录音机容器")
        list += trContainerDirs()
        var seen = Set<String>(), out: [DirProbe] = []
        for p in list where !p.isEmpty && !seen.contains(CallRecorder.normPath(p)) {
            seen.insert(CallRecorder.normPath(p))
            CallRecorder.setPhase("找录音目录 \(p)")
            var isDir: ObjCBool = false
            let exists = FileManager.default.fileExists(atPath: p, isDirectory: &isDir) && isDir.boolValue
            let readable = exists && (try? FileManager.default.contentsOfDirectory(atPath: p)) != nil
            let writable = exists && access(p, W_OK) == 0
            var n = 0, via = ""
            // v4.0.53: a parent of a folder already found with recordings (DCIM/TrollRecorder vs …/Recordings) is not walked again
            let np = CallRecorder.normPath(p) + "/"
            if readable, out.contains(where: { $0.files > 0 && (CallRecorder.normPath($0.path) + "/").hasPrefix(np) }) {
                out.append(DirProbe(path: p, exists: exists, readable: true, writable: writable, files: 0, via: "aiw")); continue
            }
            if readable { n = CallRecorder.group(walk(p)).count; via = "aiw" }
            else if exists, let r = helper(["callrec-ls", p], timeout: 20), r.b("ok") {
                n = CallRecorder.group(r.a("files").map { AudioFile(path: $0.s("path"), size: 0, mtime: 0) }).count; via = "root helper"
            }
            out.append(DirProbe(path: p, exists: exists, readable: readable || via == "root helper", writable: writable, files: n, via: via))
        }
        var pick = ""
        if !customDir.isEmpty, let c = out.first(where: { CallRecorder.normPath($0.path) == CallRecorder.normPath(customDir) && $0.readable }) { pick = c.path }
        if pick.isEmpty { pick = out.first(where: { $0.readable && $0.files > 0 })?.path ?? "" }
        if pick.isEmpty { pick = out.first(where: { $0.readable && CallRecorder.candidates.contains($0.path) })?.path ?? "" }
        let chosen = pick, found = out
        ui { self.probes = found; self.activeDir = chosen }
        activeDirSync = chosen
    }
    private var activeDirSync = ""
    private var lastProbe = Date.distantPast
    /// TrollRecorder's own data container (Documents / Library), in case a build keeps recordings there
    private func trContainerDirs() -> [String] {
        let root = "/var/mobile/Containers/Data/Application"
        guard let ids = try? FileManager.default.contentsOfDirectory(atPath: root) else { return [] }
        for id in ids {
            let meta = "\(root)/\(id)/.com.apple.mobile_container_manager.metadata.plist"
            guard let d = FileManager.default.contents(atPath: meta),
                  let o = try? PropertyListSerialization.propertyList(from: d, format: nil) as? [String: Any],
                  (o["MCMMetadataIdentifier"] as? String) == CallRecorder.trBundle else { continue }
            return ["\(root)/\(id)/Documents", "\(root)/\(id)/Library"]
        }
        return []
    }
    private func listAudio(_ dir: String, fresh: Bool = false) -> [AudioFile] {
        CallRecorder.setPhase("列目录")
        defer { CallRecorder.setPhase("处理中") }
        // v4.0.53: one listing serves the whole round (it used to be taken 3+ times per round)
        if !fresh, dir == listCache.dir, Date().timeIntervalSince(listCache.at) < 20 { return listCache.files }
        let r = autoreleasepool { listAudioInner(dir) }
        listCache = (dir, Date(), r)
        return r
    }
    private var listCache: (dir: String, at: Date, files: [AudioFile]) = ("", .distantPast, [])
    private func listAudioInner(_ dir: String) -> [AudioFile] {
        guard !dir.isEmpty else { return [] }
        if FileManager.default.isReadableFile(atPath: dir), (try? FileManager.default.contentsOfDirectory(atPath: dir)) != nil {
            return CallRecorder.group(walk(dir))
        }
        guard let r = helper(["callrec-ls", dir], timeout: 20), r.b("ok") else { return [] }
        return CallRecorder.group(r.a("files").compactMap { f in
            let p = f.s("path"); guard CallRecorder.isAudio(p) else { return nil }
            return AudioFile(path: p, size: Int64(f.d("size")), mtime: f.d("mtime"))
        })
    }
    /// v4.0.53: plain readdir/lstat instead of FileManager. TrollRecorder keeps Recordings/<date>/<id>/… (≈9 000+
    /// entries on the user's phone); attributesOfItem built a Foundation dictionary for every entry and each round walked
    /// the tree 4+ times, which grew the heap by ~3 MB/s until iOS ended aiw in the background. Now only audio files
    /// allocate anything.
    private func walk(_ dir: String) -> [AudioFile] {
        var out: [AudioFile] = []
        func go(_ d: String, _ depth: Int) {
            guard depth < CallRecorder.maxDepth, let dp = opendir(d) else { return }
            defer { closedir(dp) }
            while let ent = readdir(dp) {
                let name: String = withUnsafePointer(to: &ent.pointee.d_name) {
                    $0.withMemoryRebound(to: CChar.self, capacity: Int(MAXNAMLEN) + 1) { String(cString: $0) }
                }
                if name.hasPrefix(".") { continue }
                CallRecorder.countWalked()
                let p = d.hasSuffix("/") ? d + name : d + "/" + name
                var type = ent.pointee.d_type
                var st = stat()
                var haveStat = false
                if type == DT_UNKNOWN { guard lstat(p, &st) == 0 else { continue }; haveStat = true
                    type = (st.st_mode & S_IFMT) == S_IFDIR ? UInt8(DT_DIR) : ((st.st_mode & S_IFMT) == S_IFREG ? UInt8(DT_REG) : 0) }
                if type == DT_DIR {
                    if CallRecorder.match(CallRecorder.skipDirs, name) { continue }
                    go(p, depth + 1)
                } else if type == DT_REG, CallRecorder.isAudio(name) {
                    if !haveStat { guard lstat(p, &st) == 0 else { continue } }
                    let mt = Double(st.st_mtimespec.tv_sec) + Double(st.st_mtimespec.tv_nsec) / 1e9
                    out.append(AudioFile(path: p, size: Int64(st.st_size), mtime: mt))
                }
            }
        }
        go(dir, 0)
        return out.sorted {
            if $0.groupMtime != $1.groupMtime { return $0.groupMtime > $1.groupMtime }
            return $0.path > $1.path
        }
    }
    /// /private/var/... == /var/... on iOS (/var is a symlink): compared without the /private prefix
    static func normPath(_ p: String) -> String {
        var s = p.trimmingCharacters(in: .whitespacesAndNewlines)
        while s.count > 1 && s.hasSuffix("/") { s.removeLast() }
        if s.hasPrefix("/private/var/") || s == "/private/var" { s.removeFirst("/private".count) }
        return s
    }
    static let dateDir = try! NSRegularExpression(pattern: "^\\d{4}-\\d{2}-\\d{2}$")
    static let genericStem = try! NSRegularExpression(pattern: "^(audio|recording|record|mixed|output)([._\\-](mixed|merged|full))?$", options: [.caseInsensitive])
    /// what 最近处理 shows (callrec_scan.display_name): TrollRecorder's <YYYY-MM-DD>/<id>/audio.mixed.m4a all share
    /// one name -> "<date> HH:mm:ss · #<id>" (a 10/13-digit id that is a Unix time -> that time); other names as they are
    static func displayName(_ path: String, mtime: Double) -> String {
        let name = (path as NSString).lastPathComponent
        guard match(genericStem, (name as NSString).deletingPathExtension) else { return name }
        let dir = (path as NSString).deletingLastPathComponent
        let parent = (dir as NSString).lastPathComponent
        let grand = ((dir as NSString).deletingLastPathComponent as NSString).lastPathComponent
        let rid = match(dateDir, parent) ? "" : parent
        let date = match(dateDir, grand) ? grand : (match(dateDir, parent) ? parent : "")
        let f = DateFormatter()
        if rid.count == 10 || rid.count == 13, rid.allSatisfy({ $0.isASCII && $0.isNumber }), let v0 = Double(rid) {
            let v = rid.count == 13 ? v0 / 1000 : v0
            if v >= 1_500_000_000 && v <= 4_100_000_000 {
                f.dateFormat = "yyyy-MM-dd HH:mm:ss"; return f.string(from: Date(timeIntervalSince1970: v))
            }
        }
        var parts: [String] = []
        if !date.isEmpty { parts.append(date) } else if mtime > 0 { f.dateFormat = "yyyy-MM-dd"; parts.append(f.string(from: Date(timeIntervalSince1970: mtime))) }
        if mtime > 0 { f.dateFormat = "HH:mm:ss"; parts.append(f.string(from: Date(timeIntervalSince1970: mtime))) }
        var out = parts.joined(separator: " ")
        if !rid.isEmpty { out += " · #" + rid }
        return out.isEmpty ? name : out
    }

    static func isRecording(_ path: String) -> Bool {
        let name = (path as NSString).lastPathComponent
        if name.hasPrefix(".") { return false }
        let ext = (name as NSString).pathExtension.lowercased()
        guard audioExts.contains(ext) else { return false }
        return !match(channelFile, (name as NSString).deletingPathExtension)
    }
    /// any audio file (the mixed recording or one of its channel files)
    static func isAudio(_ path: String) -> Bool {
        let name = (path as NSString).lastPathComponent
        return !name.hasPrefix(".") && audioExts.contains((name as NSString).pathExtension.lowercased())
    }
    static func stem(_ path: String) -> String { ((path as NSString).lastPathComponent as NSString).deletingPathExtension }
    /// me | other | combined | "" (callrec_scan.part_role)
    static func partRole(_ name: String) -> String {
        let st = stem(name)
        let me = match(roleMe, st), other = match(roleOther, st)
        if me && !other { return "me" }
        if other && !me { return "other" }
        return match(roleCombined, st) ? "combined" : ""
    }
    static func primaryRank(_ path: String) -> Int {
        let st = stem(path)
        if match(genericStem, st) { return st.lowercased().contains("mix") ? 0 : 1 }
        if match(channelFile, st) || ["me", "other"].contains(partRole(path)) { return 4 }
        return match(roleCombined, st) ? 3 : 2
    }
    /// v4.0.27 分声道 (callrec_scan.group_recordings): a folder holding a generic audio.mixed.* = one recording (all
    /// its audio files); elsewhere files whose names differ only by a channel word form one recording. The primary is
    /// the mixed / generic file, else a plain one, else the first channel file; the others are its parts.
    static func group(_ list: [AudioFile]) -> [AudioFile] {
        let fs = list.filter { isAudio($0.path) }.sorted { $0.path < $1.path }
        var genericDirs = Set<String>()
        for f in fs where match(genericStem, stem(f.path)) { genericDirs.insert((f.path as NSString).deletingLastPathComponent) }
        var groups: [String: [AudioFile]] = [:]
        for f in fs {
            let d = (f.path as NSString).deletingLastPathComponent
            var key = d + "/"
            if !genericDirs.contains(d) {
                let st = stem(f.path)
                let stripped = channelWord.stringByReplacingMatches(in: st, range: NSRange(st.startIndex..., in: st), withTemplate: "")
                key += (stripped.isEmpty ? st : stripped).lowercased()
            }
            groups[key, default: []].append(f)
        }
        var out: [AudioFile] = []
        for (_, members) in groups {
            let m = members.sorted { (primaryRank($0.path), $0.path) < (primaryRank($1.path), $1.path) }
            var p = m[0]
            p.parts = Array(m.dropFirst()).sorted { $0.path < $1.path }
            out.append(p)
        }
        // Process newest recordings first so brand-new calls are transcribed/summarized immediately ahead of old backlog
        return out.sorted {
            if $0.groupMtime != $1.groupMtime { return $0.groupMtime > $1.groupMtime }
            return $0.path > $1.path
        }
    }
    /// channels of an audio file (2 = a stereo / combined recording); 0 when it cannot be read
    static func channelCount(_ path: String) -> Int {
        guard let f = try? AVAudioFile(forReading: URL(fileURLWithPath: path)) else { return 0 }
        return Int(f.fileFormat.channelCount)
    }
    static func match(_ re: NSRegularExpression, _ s: String) -> Bool {
        re.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil
    }

    // ---------------------------------------------------------------- 巨魔录音机守护 (watchdog)
    private var trBundlePath: String?
    func findTRBundle() -> String? {
        if let p = trBundlePath, FileManager.default.fileExists(atPath: p) { return p }
        let root = "/var/containers/Bundle/Application"
        guard let ids = try? FileManager.default.contentsOfDirectory(atPath: root) else { return nil }
        for id in ids {
            guard let items = try? FileManager.default.contentsOfDirectory(atPath: "\(root)/\(id)") else { continue }
            for it in items where it.hasSuffix(".app") {
                let info = "\(root)/\(id)/\(it)/Info.plist"
                guard let d = FileManager.default.contents(atPath: info),
                      let o = try? PropertyListSerialization.propertyList(from: d, format: nil) as? [String: Any],
                      (o["CFBundleIdentifier"] as? String) == CallRecorder.trBundle else { continue }
                trBundlePath = "\(root)/\(id)/\(it)"
                trMainExe = (o["CFBundleExecutable"] as? String) ?? "TRApp"
                return trBundlePath
            }
        }
        return nil
    }
    private var trMainExe = "TRApp"

    /// TrollRecorder's processes: in-process first (proc_listallpids + proc_pidpath / proc_name), root helper when the
    /// service runs as root and is not visible to aiw.
    func trProcesses() -> (procs: [Proc], via: String) {
        let bundle = findTRBundle()
        var out: [Proc] = []
        typealias ListAll = @convention(c) (UnsafeMutableRawPointer?, Int32) -> Int32
        typealias PPath = @convention(c) (Int32, UnsafeMutableRawPointer?, UInt32) -> Int32
        if let list: ListAll = UIControl.sym("proc_listallpids") {
            let pp: PPath? = UIControl.sym("proc_pidpath")
            let n = list(nil, 0)
            if n > 0 {
                var pids = [Int32](repeating: 0, count: Int(n) + 64)
                let got = pids.withUnsafeMutableBytes { list($0.baseAddress, Int32($0.count)) }
                for pid in pids.prefix(Int(max(0, got))) where pid > 0 {
                    var path = ""
                    if let pp = pp {
                        var buf = [UInt8](repeating: 0, count: 4096)
                        let len = buf.withUnsafeMutableBytes { pp(pid, $0.baseAddress, UInt32($0.count)) }
                        if len > 0 { path = String(decoding: buf.prefix(Int(len)), as: UTF8.self) }
                    }
                    let name = UIControl.processName(pid) ?? (path as NSString).lastPathComponent
                    let mine = (bundle.map { !path.isEmpty && path.hasPrefix($0 + "/") } ?? false) || path.contains("/TRApp.app/")
                        || CallRecorder.knownDaemons.contains(name)
                    if mine { out.append(Proc(pid: pid, name: name, path: path)) }
                }
            }
        }
        if out.contains(where: { $0.name != trMainExe }) { return (out, "aiw") }
        // root processes may be invisible to aiw (mobile): ask the root helper
        if let r = helper(["callrec-procs"], timeout: 10), r.b("ok") {
            let ps = r.a("procs").map { Proc(pid: Int32($0.d("pid")), name: $0.s("name"), path: $0.s("path")) }
            return (ps, "root helper")
        }
        return (out, "aiw")
    }

    func serviceRunning(_ ps: [Proc]) -> Bool {
        ps.contains { CallRecorder.knownDaemons.contains($0.name) || ($0.name != trMainExe && !$0.name.isEmpty) }
    }

    private func watchdog(force: Bool) async {
        var w = await MainActor.run { self.watch }
        w.checkedAt = Date()
        w.installed = findTRBundle() != nil
        let (ps, via) = trProcesses()
        w.processes = ps.map { "\($0.name)(\($0.pid))" }
        w.via = via
        w.running = serviceRunning(ps)
        w.deferred = ""
        if w.installed == false {
            w.deferred = "没有找到巨魔录音机（wiki.qaq.trapp）"
        } else if w.running == false {
            // back off after repeated failures: every 30 minutes instead of every 5
            if !force, w.fails >= 3, let last = w.lastLaunchAt, Date().timeIntervalSince(last) < 1800 {
                w.deferred = "连续拉起失败 \(w.fails) 次，30 分钟后再试"
            } else {
                let (ok, text, deferred) = await relaunch()
                if deferred {
                    w.deferred = text
                } else {
                    w.lastLaunchAt = Date(); w.lastLaunchOK = ok; w.lastLaunchText = text
                    w.fails = ok ? 0 : w.fails + 1
                    let (ps2, via2) = trProcesses()
                    w.processes = ps2.map { "\($0.name)(\($0.pid))" }; w.via = via2; w.running = serviceRunning(ps2)
                    NSLog("aiw callrec watchdog: relaunch %@", ok ? "ok" : "failed")
                }
            }
        } else {
            w.fails = 0
        }
        let final = w
        await MainActor.run { self.watch = final }
    }

    /// -> (service came back, what happened, deferred)
    private func relaunch() async -> (Bool, String, Bool) {
        var tried: [String] = []
        let background: [(String, () -> String?)] = [("FBSSystemService 后台启动", { self.fbsSuspended() }),
                                                     ("SBSLaunchApplication 后台启动", { self.sbsSuspended() })]
        for (name, f) in background {
            if let err = f() { tried.append("\(name)：\(err)"); continue }
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            if serviceRunning(trProcesses().procs) { return (true, "\(name)成功（未打扰前台）", false) }
            tried.append("\(name)：已调用，服务仍未运行")
        }
        guard allowForeground else { return (false, tried.joined(separator: "；") + "；未允许前台打开", false) }
        if callActive() { return (false, "后台拉起没成功；正在通话，延后到挂断后再前台打开", true) }
        if phoneInUse() { return (false, "后台拉起没成功；你正在使用手机，延后到锁屏后再前台打开", true) }
        if let err = lsOpen() { tried.append("LSApplicationWorkspace 前台打开：\(err)") }
        else {
            try? await Task.sleep(nanoseconds: 8_000_000_000)
            if serviceRunning(trProcesses().procs) { return (true, "前台打开巨魔录音机后服务已运行", false) }
            tried.append("LSApplicationWorkspace 前台打开：已打开，服务仍未运行")
        }
        return (false, tried.joined(separator: "；"), false)
    }

    private func objcTry<T>(_ body: () -> T) -> (T?, String?) {
        var result: T?
        var nsErr: NSString?
        _ = AIWObjCTry({ result = body() }, &nsErr)
        return (result, nsErr as String?)
    }
    /// FrontBoard: launch suspended (no foreground). nil = the call went through.
    private func fbsSuspended() -> String? {
        let (res, ex) = objcTry { () -> String? in
            _ = dlopen("/System/Library/PrivateFrameworks/FrontBoardServices.framework/FrontBoardServices", RTLD_NOW)
            guard let cls = NSClassFromString("FBSSystemService") as AnyObject? else { return "FBSSystemService 不可用" }
            let shared = NSSelectorFromString("sharedService")
            guard cls.responds(to: shared), let svc = cls.perform(shared)?.takeUnretainedValue() as? NSObject else { return "sharedService 不可用" }
            let sel = NSSelectorFromString("openApplication:options:withResult:")
            guard svc.responds(to: sel) else { return "openApplication:options:withResult: 不可用" }
            typealias Open = @convention(c) (AnyObject, Selector, NSString, NSDictionary, AnyObject?) -> Void
            let opts: NSDictionary = ["__ActivateSuspended": true, "__UnlockDevice": false]
            unsafeBitCast(svc.method(for: sel), to: Open.self)(svc, sel, CallRecorder.trBundle as NSString, opts, nil)
            return nil
        }
        if let ex = ex { return "异常: \(ex)" }
        return res ?? nil
    }
    /// SpringBoardServices: SBSLaunchApplicationWithIdentifier(id, suspended = true)
    private func sbsSuspended() -> String? {
        typealias Launch = @convention(c) (CFString, UInt8) -> Int32
        let lib = ["/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices"]
        guard let f: Launch = UIControl.sym("SBSLaunchApplicationWithIdentifier", lib) else { return "符号不存在" }
        let rc = f(CallRecorder.trBundle as CFString, 1)
        return rc == 0 ? nil : "错误 \(rc)"
    }
    /// LaunchServices: a normal (foreground) open, only when no call is going on and the phone is not in use
    private func lsOpen() -> String? {
        let (res, ex) = objcTry { () -> String? in
            guard let cls = NSClassFromString("LSApplicationWorkspace") as AnyObject? else { return "LSApplicationWorkspace 不可用" }
            let dSel = NSSelectorFromString("defaultWorkspace")
            guard cls.responds(to: dSel), let ws = cls.perform(dSel)?.takeUnretainedValue() as? NSObject else { return "defaultWorkspace 不可用" }
            let open = NSSelectorFromString("openApplicationWithBundleID:")
            guard ws.responds(to: open) else { return "openApplicationWithBundleID: 不可用" }
            typealias BoolObj = @convention(c) (AnyObject, Selector, NSString) -> Bool
            return unsafeBitCast(ws.method(for: open), to: BoolObj.self)(ws, open, CallRecorder.trBundle as NSString) ? nil : "返回 NO"
        }
        if let ex = ex { return "异常: \(ex)" }
        return res ?? nil
    }

    // ---------------------------------------------------------------- root helper
    private func helper(_ args: [String], timeout: Int32) -> JSON? {
        let path = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
        guard FileManager.default.fileExists(atPath: path) else { return nil }
        var out: NSString?, err: NSString?
        let rc = AIWSpawnHelper(path, args, timeout, &out, &err)
        guard rc == 0, let s = out as String?, let d = s.data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? JSON else { return nil }
        return j
    }
    /// a root-helper copy of an unreadable recording into aiw's tmp (removed after use)
    private func helperCopy(_ path: String) -> String? {
        let dst = NSTemporaryDirectory() + "callrec-\(UUID().uuidString).callrec"
        guard let r = helper(["callrec-cp", path, dst], timeout: 60), r.b("ok"), FileManager.default.isReadableFile(atPath: dst) else { return nil }
        return dst
    }

    // ---------------------------------------------------------------- hashing
    static func md5(_ path: String) -> String? {
        setPhase("算MD5")
        defer { setPhase("处理中") }
        guard let h = FileHandle(forReadingAtPath: path) else { return nil }
        defer { try? h.close() }
        var ctx = Insecure.MD5()
        // v4.0.50: readData(ofLength:) hands back an autoreleased 1 MB buffer; without a pool per chunk every chunk of
        // the file stayed alive until the whole hash finished. Hashing a big recording on the utility queue (throttled
        // I/O, ~3 MB/s) grew the heap by the file's size (up to ~280 MB) until iOS ended aiw in the background.
        while true {
            let more: Bool = autoreleasepool {
                let d = h.readData(ofLength: 1 << 20)
                if d.isEmpty { return false }
                ctx.update(data: d)
                return true
            }
            if !more { break }
        }
        return ctx.finalize().map { String(format: "%02x", $0) }.joined()
    }
    static func fileSize(_ path: String) -> Int64? {
        if let a = try? FileManager.default.attributesOfItem(atPath: path) { return (a[.size] as? NSNumber)?.int64Value }
        return nil
    }

    // ---------------------------------------------------------------- persistence / log / report
    private var stateURL: URL {
        let d = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d.appendingPathComponent("callrec-state.json")
    }
    private struct Saved: Codable { var files: [String: FileState]; var recent: [Event]; var backoffs: [String: Backoff]? }
    private func loadState() {
        guard let d = try? Data(contentsOf: stateURL), let s = try? JSONDecoder().decode(Saved.self, from: d) else { return }
        files = s.files; backoffs = s.backoffs ?? [:]
        // 4.0.25 wrote one row per attempt (all named audio.mixed.m4a): drop those failure rows, keep the successes
        recent = s.recent.filter { $0.key != nil || $0.ok }
    }
    private func saveState() {
        let rec = DispatchQueue.main.sync { self.recent }
        if let d = try? JSONEncoder().encode(Saved(files: files, recent: rec, backoffs: backoffs)) { try? d.write(to: stateURL, options: .atomic) }
    }
    /// one row per file (key): a new result replaces that file's row, moves it to the top and counts the runs
    private func log(_ key: String, _ name: String, _ result: String, ok: Bool) {
        ui {
            var count = 1
            if let i = self.recent.firstIndex(where: { $0.key == key }) {
                count = (self.recent[i].count ?? 1) + 1
                self.recent.remove(at: i)
            }
            self.recent.insert(Event(at: Date(), name: name, result: result, ok: ok, key: key, count: count), at: 0)
            if self.recent.count > 30 { self.recent.removeLast(self.recent.count - 30) }
        }
    }

    static func j(_ b: Bool?) -> Any { b.map { $0 as Any } ?? NSNull() }

    /// the page's state to the server (web 通话记录 shows it): no file names, no numbers
    private func report() async {
        guard API.shared.configured else { return }
        let (w, rec, probes, dir, split) = await MainActor.run { (self.watch, self.recent, self.probes, self.activeDir, self.splitInfo) }
        let f = ISO8601DateFormatter()
        let body: JSON = [
            "device_id": DeviceBridge.shared.deviceId, "enabled": enabled, "keepalive": KeepAlive.shared.running,
            "app_version": Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "",
            "dir": ["path": dir, "readable": probes.first { $0.path == dir }?.readable ?? false, "files": probes.first { $0.path == dir }?.files ?? 0],
            "dirs": probes.map { ["path": $0.path, "exists": $0.exists, "readable": $0.readable, "writable": $0.writable, "files": $0.files, "via": $0.via] as JSON },
            // 分声道: what the latest recording looked like, without its date / id
            "pending": files.count, "split": split.components(separatedBy: "：").dropFirst().joined(separator: "："),
            // optionals become NSNull: JSONSerialization raises (crashes) on a Swift nil inside Any
            "watchdog": ["on": watchdogOn, "running": CallRecorder.j(w.running), "installed": CallRecorder.j(w.installed),
                         "processes": w.processes, "via": w.via, "checked_at": w.checkedAt.map { f.string(from: $0) } ?? "",
                         "deferred": w.deferred,
                         "last_launch": ["at": w.lastLaunchAt.map { f.string(from: $0) } ?? "", "ok": CallRecorder.j(w.lastLaunchOK),
                                         "text": w.lastLaunchText] as JSON] as JSON,
            "recent": rec.prefix(10).map { ["at": f.string(from: $0.at), "ok": $0.ok, "result": $0.result] as JSON },
        ]
        _ = try? await API.shared.obj("POST", "/api/callrec/device", body)
    }
}

/// CXCallObserver delegate: fires when a call has ended
private final class CallEnd: NSObject, CXCallObserverDelegate {
    let ended: () -> Void
    init(_ f: @escaping () -> Void) { ended = f }
    func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall) { if call.hasEnded { ended() } }
}
