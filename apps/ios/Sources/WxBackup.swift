import Foundation
import UIKit
import Network
import Security
import LocalAuthentication
import SQLite3
import CryptoKit

/// v4.0.94 微信加密备份到 115 网盘（设置 › 进阶 › 微信备份）。
///
/// 读：微信（com.tencent.xin）数据容器的 Documents/ 整个目录（所有账号：DB/*.sqlite、MM.sqlite、message_N.sqlite、
///     WCDB_Contact.sqlite、session…，Img/Audio/Video/OpenData/文件等全部媒体），只读，不注入微信、不改任何原文件。
///     数据库用 sqlite3_backup 从只读连接做一致性快照（含 WAL 里的新数据）；打不开的库（加密/损坏）退回「主库 + -wal
///     前后大小和 mtime 都没变」的原样拷贝。
/// 加密：WxCrypto（AWB1，AES-256-GCM 每 64 KiB 一段），根密钥在钥匙串（本机、解锁过一次后可读），恢复密钥给用户抄写。
///     115 上只有 <hmac 前两位>/<hmac40>.awb 和 manifests/manifest-时间.awb，看不出联系人和文件名。
/// 传：一次只处理一个文件 —— 加密到 aiw 自己的临时目录（同时算密文 SHA1/preid）→ 服务器代调 115 初始化（秒传 / 二次校验
///     / 拿 OSS 目标 + STS）→ 手机直接分片 PUT 到阿里云 OSS → 115 回调 → 服务器记账 → 删临时文件。
/// 断点：文件级（files/blobs 表：已传未变跳过，媒体只传新增，数据库变了按日期出新快照）+ 分片级（inflight：uploadId、已传
///     分片、临时密文；被杀/断网/拔电后下次先 ListParts 接着传，STS 过期自动换）。
/// 何时跑（用户硬约定：电量优先，不增加耗电，不加保活、不加预约唤醒）：只在「充电 + Wi‑Fi」时（可选「仅锁屏时」），
///     借已有的触发点顺带检查——保活心跳（KeepAlive.heartbeatTick，本来就在跑）、App 前后台切换、开始充电的系统通知；
///     不注册 BGTask、不加定时器、不申请后台断言。另有「立即备份」。条件一变（拔电、断 Wi‑Fi、解锁）就在当前分片后停下。
final class WxBackup: ObservableObject {
    static let shared = WxBackup()
    static let wechatBundle = "com.tencent.xin"
    static let defaultFolder = "aiw 微信备份"
    static let autoEvery: TimeInterval = 6 * 3600         // 自动备份的最小间隔（上一轮完整跑完之后）
    static let dbEvery: TimeInterval = 6 * 3600           // 同一个数据库两次快照的最小间隔（「立即备份」不受限）
    static let settleSeconds: TimeInterval = 60           // 刚改过的媒体文件等它写完再传
    static let partMin: Int64 = 8 << 20
    static let smallFileLimit: Int64 = 5 << 20            // ≤ 5 MiB 媒体走多路并发单次 PUT
    static let smallConcurrency = 6                       // 小文件并发数
    static let manifestEveryFiles = 500                   // 每传 500 个文件刷一次阶段清单
    static let manifestEverySecs: TimeInterval = 15 * 60  // 或每 15 分钟刷一次阶段清单

    // -------------------------------------------------------------- settings
    @Published var enabled: Bool { didSet { ud.set(enabled, forKey: "wxb.enabled"); monitor(enabled); if enabled { opportunity("开启") } } }
    @Published var folder: String { didSet { ud.set(folder, forKey: "wxb.folder") } }
    @Published var scope: String { didSet { ud.set(scope, forKey: "wxb.scope") } }          // all | text
    @Published var lockOnly: Bool { didSet { ud.set(lockOnly, forKey: "wxb.lockOnly") } }
    @Published var keepVersions: Int { didSet { ud.set(keepVersions, forKey: "wxb.keep") } }
    @Published var paused: Bool { didSet { ud.set(paused, forKey: "wxb.paused"); if paused { stopRequested = true } } }

    // -------------------------------------------------------------- status (UI + report)
    @Published var state = "idle"            // idle | waiting | running | error | done
    @Published var phase = ""
    @Published var current = ""
    @Published var doneBytes: Int64 = 0
    @Published var totalBytes: Int64 = 0
    @Published var doneFiles = 0
    @Published var totalFiles = 0
    @Published var speed: Double = 0
    @Published var lastSuccess: Double
    @Published var lastError: String
    @Published var waitReason = ""
    @Published var hasKey = false
    @Published var charging = false
    @Published var wifi = false
    @Published var locked = false
    @Published var uploadedTotal: Int64 = 0

    private let ud = UserDefaults.standard
    private let q = DispatchQueue(label: "aiw.wxbackup", qos: .utility)
    private var running = false
    private let runLock = NSLock()
    fileprivate var stopRequested = false
    private var pathMonitor: NWPathMonitor?
    private var observers: [NSObjectProtocol] = []
    private var lastReport: Date = .distantPast
    private var speedWindow: [(Date, Int64)] = []
    private lazy var session: URLSession = {
        let c = URLSessionConfiguration.default
        c.allowsCellularAccess = false            // 只走 Wi‑Fi
        c.allowsExpensiveNetworkAccess = false
        c.allowsConstrainedNetworkAccess = false
        c.timeoutIntervalForRequest = 120
        c.timeoutIntervalForResource = 600
        c.httpMaximumConnectionsPerHost = 8
        return URLSession(configuration: c)
    }()
    lazy var dir: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("wxbackup")
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        return base
    }()
    private lazy var tmpDir: URL = {
        let t = dir.appendingPathComponent("tmp")
        try? FileManager.default.createDirectory(at: t, withIntermediateDirectories: true)
        return t
    }()
    lazy var store = WxBackupStore(path: dir.appendingPathComponent("manifest.sqlite").path)

    private init() {
        let ud = UserDefaults.standard
        enabled = ud.bool(forKey: "wxb.enabled")
        folder = ud.string(forKey: "wxb.folder") ?? WxBackup.defaultFolder
        scope = ud.string(forKey: "wxb.scope") ?? "all"
        lockOnly = ud.bool(forKey: "wxb.lockOnly")
        keepVersions = ud.object(forKey: "wxb.keep") as? Int ?? 7
        paused = ud.bool(forKey: "wxb.paused")
        lastSuccess = ud.double(forKey: "wxb.lastSuccess")
        lastError = ud.string(forKey: "wxb.lastError") ?? ""
        hasKey = WxKeychain.load() != nil
        if store.ok {
            uploadedTotal = store.count("SELECT COALESCE(SUM(cipher_size), 0) FROM blobs WHERE deleted=0 AND kind != 'manifest'")
            let snap = readProgressFromStore()
            doneFiles = snap.doneFiles; doneBytes = snap.doneBytes
            totalFiles = snap.totalFiles; totalBytes = snap.totalBytes
        }
    }

    /// App 启动时调用一次（AiwApp）：开着才开始看电源 / Wi‑Fi（系统通知，不轮询）
    func boot() { if enabled { monitor(true) } }

    // ============================================================== conditions (event driven, no polling)
    private func monitor(_ on: Bool) {
        let go = { [self] in
            if on {
                guard pathMonitor == nil else { return }
                UIDevice.current.isBatteryMonitoringEnabled = true
                updateBattery()
                let pm = NWPathMonitor(requiredInterfaceType: .wifi)
                pm.pathUpdateHandler = { [weak self] p in
                    let w = p.status == .satisfied && !p.isExpensive
                    DispatchQueue.main.async {
                        guard let self = self else { return }
                        let was = self.wifi
                        self.wifi = w
                        if w && !was { self.opportunity("连上 Wi‑Fi") }
                        if !w { self.conditionChanged() }
                    }
                }
                pm.start(queue: q)
                pathMonitor = pm
                let nc = NotificationCenter.default
                observers.append(nc.addObserver(forName: UIDevice.batteryStateDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
                    guard let self = self else { return }
                    let was = self.charging
                    self.updateBattery()
                    if self.charging && !was { self.opportunity("开始充电") }
                    if !self.charging { self.conditionChanged() }
                })
                observers.append(nc.addObserver(forName: UIApplication.protectedDataWillBecomeUnavailableNotification, object: nil, queue: .main) { [weak self] _ in
                    self?.locked = true; self?.opportunity("锁屏")
                })
                observers.append(nc.addObserver(forName: UIApplication.protectedDataDidBecomeAvailableNotification, object: nil, queue: .main) { [weak self] _ in
                    self?.locked = false; self?.conditionChanged()
                })
                locked = PhoneLock.locked ?? !UIApplication.shared.isProtectedDataAvailable
            } else {
                pathMonitor?.cancel(); pathMonitor = nil
                observers.forEach { NotificationCenter.default.removeObserver($0) }
                observers.removeAll()
                stopRequested = true
            }
        }
        Thread.isMainThread ? go() : DispatchQueue.main.async(execute: go)
    }

    private func updateBattery() {
        let s = UIDevice.current.batteryState
        charging = s == .charging || s == .full
    }

    /// 条件是否满足；不满足时返回原因
    func conditionsOK(force: Bool = false) -> String? {
        if !enabled { return "未开启" }
        if paused { return "已暂停" }
        if !hasKey { return "还没生成加密密钥" }
        if !wifi { return "等 Wi‑Fi" }
        if force { return nil }
        if !charging { return "等充电" }
        if lockOnly && !locked { return "等锁屏" }
        return nil
    }

    private func conditionChanged() {
        if running, conditionsOK(force: forceRun) != nil { stopRequested = true }
    }

    /// 已有的触发点调用（保活心跳、前后台切换、开始充电、连上 Wi‑Fi、锁屏）。很便宜：不满足条件立即返回。
    func opportunity(_ reason: String) {
        let go = { [self] in
            guard enabled, !running else { return }
            if let why = conditionsOK() { waitReason = why; if state != "error" { state = "waiting" }; return }
            let interrupted = store.inflight() != nil || store.count("SELECT COUNT(*) FROM pending") > 0
            if !interrupted && Date().timeIntervalSince1970 - ud.double(forKey: "wxb.lastRunDone") < WxBackup.autoEvery {
                waitReason = "上次 \(WxBackup.ago(ud.double(forKey: "wxb.lastRunDone")))完成，\(Int(WxBackup.autoEvery / 3600)) 小时内不重复"
                return
            }
            start(force: false, reason: reason)
        }
        Thread.isMainThread ? go() : DispatchQueue.main.async(execute: go)
    }

    /// 「立即备份」：不等充电（仍然只走 Wi‑Fi），数据库不受 6 小时间隔限制
    func backupNow() {
        DispatchQueue.main.async { [self] in
            if paused { paused = false }
            if let why = conditionsOK(force: true) { lastError = why; state = "error"; return }
            start(force: true, reason: "立即备份")
        }
    }

    func pause() { paused = true }
    func resume() { paused = false; opportunity("继续") }

    private var forceRun = false
    private func start(force: Bool, reason: String) {
        runLock.lock()
        if running { runLock.unlock(); return }
        running = true
        runLock.unlock()
        forceRun = force
        stopRequested = false
        state = "running"; waitReason = ""; phase = "准备"
        AiwDiag.log("微信备份", "开始（\(reason)）")
        let bg = UIApplication.shared.beginBackgroundTask(withName: "aiw.wxbackup") { }
        Task.detached(priority: .utility) { [weak self] in
            guard let self = self else { return }
            let res: (String, String)
            do { try await self.runOnce(force: force); res = ("done", "") }
            catch let e as Stop { res = ("waiting", e.reason) }
            catch { res = ("error", error.localizedDescription) }
            let (outcome, err) = res
            await self.ui {
                self.runLock.lock(); self.running = false; self.runLock.unlock()
                self.state = outcome
                self.phase = ""; self.current = ""; self.speed = 0
                if outcome == "error" { self.lastError = err; self.ud.set(err, forKey: "wxb.lastError") }
                if outcome == "waiting" { self.waitReason = err }
                AiwDiag.log("微信备份", outcome == "done" ? "完成" : "\(outcome == "error" ? "失败" : "暂停")：\(err)")
                if bg != .invalid { UIApplication.shared.endBackgroundTask(bg) }
            }
            await self.report(force: true)
        }
    }

    struct Stop: Error { let reason: String }
    private func checkStop() throws {
        if stopRequested {
            let why = DispatchQueue.main.sync { conditionsOK(force: forceRun) } ?? (paused ? "已暂停" : "已停止")
            throw Stop(reason: why)
        }
    }

    private func readProgressFromStore() -> (doneFiles: Int, doneBytes: Int64, totalFiles: Int, totalBytes: Int64) {
        let base = store.rows("""
            SELECT COUNT(*) AS n, COALESCE(SUM(size + wal_size), 0) AS b
            FROM files WHERE NOT EXISTS (SELECT 1 FROM pending p WHERE p.path = files.path)
            """).first ?? [:]
        let pend = store.rows("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS b FROM pending").first ?? [:]
        let dn = Int((base["n"] as? Int64) ?? 0)
        let db = (base["b"] as? Int64) ?? 0
        let pn = Int((pend["n"] as? Int64) ?? 0)
        let pb = (pend["b"] as? Int64) ?? 0
        return (dn, db, dn + pn, db + pb)
    }

    private func refreshProgressFromStore() async {
        let snap = readProgressFromStore()
        await ui {
            self.doneFiles = snap.doneFiles; self.doneBytes = snap.doneBytes
            self.totalFiles = snap.totalFiles; self.totalBytes = snap.totalBytes
        }
    }

    private func cleanupOrphanTmp() {
        let keep = store.inflight()?["temp"] as? String
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: tmpDir.path) else { return }
        for fn in names where fn != keep {
            try? FileManager.default.removeItem(at: tmpDir.appendingPathComponent(fn))
        }
    }

    // ============================================================== the run
    private func runOnce(force: Bool) async throws {
        guard store.ok else { throw WxCrypto.Failure(message: "本地清单数据库打不开") }
        guard let root = WxKeychain.load() else { throw WxCrypto.Failure(message: "没有加密密钥") }
        let nkey = WxCrypto.nameKey(root)
        // 115 连接器要是好的
        let st = try await API.shared.obj("GET", "/api/wxbackup/status")
        let conn = st.o("connector")
        guard conn.s("status") == "ok" else {
            throw WxCrypto.Failure(message: conn.isEmpty ? "还没连接 115 网盘（设置 › 进阶 › 微信备份 › 连接 115）"
                                                         : "115 网盘\(conn.s("status_msg").isEmpty ? "需要重新扫码" : "：" + conn.s("status_msg"))")
        }
        guard let docs = WxBackup.wechatDocuments() else { throw WxCrypto.Failure(message: "没找到微信的数据目录（没装微信，或不是巨魔安装）") }

        cleanupOrphanTmp()

        // 1. 先把上次没传完的那个大文件传完（分片级断点）
        if store.inflight() != nil { try await finishInflight(root: root) }

        // 2. 断点优先：pending 里还有上次未传完的队列且范围未变时，直接跳过全盘 47 万文件扫描、立即续传
        let existingPending = store.count("SELECT COUNT(*) FROM pending")
        let lastScope = store.meta("scan_scope") ?? ""
        let scopeChanged = !lastScope.isEmpty && lastScope != scope
        if scopeChanged { store.run("DELETE FROM pending") }
        if existingPending == 0 || scopeChanged {
            await ui { self.phase = "扫描"; self.current = "" }
            try scan(docs: docs, force: force)
            store.setMeta("scan_scope", scope)
            try checkStop()
        }

        // 展示累计总进度（已备份 + 剩余待传），拔电续传时进度条不再清零
        await refreshProgressFromStore()
        await report(force: true)

        var uploadedSinceManifest = 0
        var lastManifestAt = Date()

        func maybeCheckpointManifest(forceNow: Bool) async throws {
            let needInitial = (store.meta("manifest_last") ?? "").isEmpty
                && store.count("SELECT COUNT(*) FROM blobs WHERE deleted=0 AND kind != 'manifest'") > 0
            let due = forceNow
                || needInitial
                || uploadedSinceManifest >= WxBackup.manifestEveryFiles
                || (uploadedSinceManifest > 0 && Date().timeIntervalSince(lastManifestAt) >= WxBackup.manifestEverySecs)
            guard due else { return }
            try checkStop()
            try await uploadManifest(root: root)
            uploadedSinceManifest = 0
            lastManifestAt = Date()
            await report(force: true)
        }

        // 3a. 优先把数据库（prio=0）传完，然后立刻出一份阶段清单，保证聊天文字库随时可预览/恢复
        while let p = store.rows("SELECT * FROM pending WHERE prio = 0 ORDER BY size LIMIT 1").first {
            try checkStop()
            let path = p["path"] as? String ?? ""
            do {
                if try await processOne(p, docs: docs, root: root, nkey: nkey) { uploadedSinceManifest += 1 }
            } catch let e as Stop { throw e }
            catch let e as OSSError { throw e }
            catch let e as APIError where e.message.contains("115") || e.message.contains("登录") { throw e }
            catch {
                AiwDiag.log("微信备份", "跳过 \(WxBackup.short(path))：\(error.localizedDescription)")
                await ui { self.lastError = "\(WxBackup.short(path))：\(error.localizedDescription)" }
            }
            store.run("DELETE FROM pending WHERE path=?", [path])
            let sz = p["size"] as? Int64 ?? 0
            await ui { self.doneFiles += 1; self.doneBytes += sz }
            await report(force: false)
        }
        // 数据库阶段结束：立刻上传一份阶段清单（或补传首份清单）
        try await maybeCheckpointManifest(forceNow: uploadedSinceManifest > 0)

        // 3b. 小媒体文件（≤ 5 MiB）：6 路并发单次 PUT 上传，大幅提速几十万零碎文件
        while true {
            try checkStop()
            let batch = store.rows("SELECT path, size FROM pending WHERE prio > 0 AND size <= ? ORDER BY size LIMIT 60",
                                   [WxBackup.smallFileLimit])
            if batch.isEmpty { break }
            let items: [(String, Int64)] = batch.map { ($0["path"] as? String ?? "", $0["size"] as? Int64 ?? 0) }
            try await withThrowingTaskGroup(of: (Bool, Int64, String).self) { group in
                var idx = 0
                func submitNext(_ g: inout ThrowingTaskGroup<(Bool, Int64, String), Error>) {
                    guard idx < items.count, !self.stopRequested else { return }
                    let (rel, sz) = items[idx]
                    idx += 1
                    g.addTask {
                        do {
                            let up = try await self.uploadSmallMedia(rel: rel, docs: docs, root: root, nkey: nkey)
                            self.store.run("DELETE FROM pending WHERE path=?", [rel])
                            return (up, sz, "")
                        } catch let e as Stop { throw e }
                        catch let e as OSSError { throw e }
                        catch let e as APIError where e.message.contains("115") || e.message.contains("登录") { throw e }
                        catch {
                            AiwDiag.log("微信备份", "跳过 \(WxBackup.short(rel))：\(error.localizedDescription)")
                            self.store.run("DELETE FROM pending WHERE path=?", [rel])
                            return (false, sz, "\(WxBackup.short(rel))：\(error.localizedDescription)")
                        }
                    }
                }
                for _ in 0..<min(WxBackup.smallConcurrency, items.count) { submitNext(&group) }
                do {
                    while let (uploaded, sz, skipErr) = try await group.next() {
                        if uploaded { uploadedSinceManifest += 1 }
                        await ui {
                            self.doneFiles += 1
                            self.doneBytes += sz
                            if !skipErr.isEmpty { self.lastError = skipErr }
                        }
                        await report(force: false)
                        submitNext(&group)
                    }
                } catch {
                    group.cancelAll()
                    throw error
                }
            }
            try await maybeCheckpointManifest(forceNow: false)
        }

        // 3c. 其余大媒体文件（> 5 MiB）：逐个分片上传，支持分片级断点续传
        while let p = store.rows("SELECT * FROM pending ORDER BY prio, size LIMIT 1").first {
            try checkStop()
            let path = p["path"] as? String ?? ""
            do {
                if try await processOne(p, docs: docs, root: root, nkey: nkey) { uploadedSinceManifest += 1 }
            } catch let e as Stop { throw e }
            catch let e as OSSError {
                throw e   // 网络/OSS 问题：留着 pending，下次接着来
            } catch let e as APIError where e.message.contains("115") || e.message.contains("登录") {
                throw e   // 115 登录失效等：停下，等重新扫码
            } catch {
                // 这个文件本身的问题（被删、读不了、空间不够）：记下，跳过，不挡后面的
                AiwDiag.log("微信备份", "跳过 \(WxBackup.short(path))：\(error.localizedDescription)")
                await ui { self.lastError = "\(WxBackup.short(path))：\(error.localizedDescription)" }
            }
            store.run("DELETE FROM pending WHERE path=?", [path])
            let sz = p["size"] as? Int64 ?? 0
            await ui { self.doneFiles += 1; self.doneBytes += sz }
            await report(force: false)
            try await maybeCheckpointManifest(forceNow: false)
        }

        // 4. 旧快照按保留份数删掉，然后传最终清单
        if uploadedSinceManifest > 0 || store.meta("manifest_dirty") == "1" {
            try await prune()
            try await uploadManifest(root: root)
        }
        let now = Date().timeIntervalSince1970
        ud.set(now, forKey: "wxb.lastRunDone")
        ud.set(now, forKey: "wxb.lastSuccess")
        ud.set("", forKey: "wxb.lastError")
        await ui { self.lastSuccess = now; self.lastError = "" }
    }

    // -------------------------------------------------------------- scan
    private func scan(docs: String, force: Bool) throws {
        store.exec("BEGIN")
        defer { store.exec("COMMIT") }
        let textOnly = scope == "text"
        let now = Date().timeIntervalSince1970
        var stack = [""]
        var visited = 0
        while let rel = stack.popLast() {
            let absDir = rel.isEmpty ? docs : docs + "/" + rel
            guard let d = opendir(absDir) else { continue }
            defer { closedir(d) }
            while let ent = readdir(d) {
                let name = withUnsafePointer(to: &ent.pointee.d_name) { $0.withMemoryRebound(to: CChar.self, capacity: Int(MAXNAMLEN) + 1) { String(cString: $0) } }
                if name == "." || name == ".." { continue }
                let r = rel.isEmpty ? name : rel + "/" + name
                var sb = stat()
                guard lstat(docs + "/" + r, &sb) == 0 else { continue }
                let mode = sb.st_mode & S_IFMT
                if mode == S_IFDIR { stack.append(r); continue }
                guard mode == S_IFREG else { continue }       // 符号链接、设备文件不跟
                visited += 1
                if visited % 5000 == 0 && stopRequested { return }
                let lower = name.lowercased()
                if lower.hasSuffix("-wal") || lower.hasSuffix("-shm") || lower.hasSuffix("-journal") { continue }
                let size = Int64(sb.st_size)
                let mtime = Double(sb.st_mtimespec.tv_sec) + Double(sb.st_mtimespec.tv_nsec) / 1e9
                let isDB = WxBackup.isDB(lower)
                if textOnly && !isDB { continue }
                let old = store.file(r)
                if isDB {
                    var wsb = stat()
                    let hasWal = lstat(docs + "/" + r + "-wal", &wsb) == 0
                    let wsize = hasWal ? Int64(wsb.st_size) : 0
                    let wm = hasWal ? Double(wsb.st_mtimespec.tv_sec) : 0
                    if let o = old, (o["size"] as? Int64) == size, abs((o["mtime"] as? Double ?? 0) - mtime) < 1,
                       (o["wal_size"] as? Int64 ?? 0) == wsize, abs((o["wal_mtime"] as? Double ?? 0) - wm) < 1 { continue }
                    if !force, let o = old, now - (o["uploaded_at"] as? Double ?? 0) < WxBackup.dbEvery { continue }
                    store.run("INSERT OR REPLACE INTO pending (path, kind, size, mtime, wal_size, wal_mtime, prio) VALUES (?,?,?,?,?,?,0)",
                              [r, "db", size + wsize, mtime, wsize, wm])
                } else {
                    if let o = old, (o["size"] as? Int64) == size, abs((o["mtime"] as? Double ?? 0) - mtime) < 1 { continue }
                    if now - mtime < WxBackup.settleSeconds { continue }   // 还在写
                    store.run("INSERT OR REPLACE INTO pending (path, kind, size, mtime, wal_size, wal_mtime, prio) VALUES (?,?,?,?,0,0,1)",
                              [r, "media", size, mtime])
                }
            }
        }
    }

    static func isDB(_ lower: String) -> Bool {
        lower.hasSuffix(".sqlite") || lower.hasSuffix(".sqlite3") || lower.hasSuffix(".db")
    }

    // -------------------------------------------------------------- one source file
    /// 返回 true = 传了至少一个 blob
    private func processOne(_ p: [String: Any], docs: String, root: Data, nkey: SymmetricKey) async throws -> Bool {
        let rel = p["path"] as? String ?? ""
        let kind = p["kind"] as? String ?? "media"
        let src = docs + "/" + rel
        await ui { self.current = WxBackup.short(rel); self.phase = kind == "db" ? "快照" : "加密" }
        if kind == "db" {
            let stamp = WxBackup.stamp()
            var units: [(String, String, Int64, Double)] = []   // (明文文件, 逻辑路径, 大小, mtime)
            var method = "backup"
            var cleanup: [String] = []
            defer { cleanup.forEach { try? FileManager.default.removeItem(atPath: $0) } }
            let snap = tmpDir.appendingPathComponent("snap-\(UUID().uuidString).sqlite").path
            try ensureSpace(Int64(p["size"] as? Int64 ?? 0) * 2 + (64 << 20))
            if WxBackup.snapshot(src: src, dst: snap) {
                cleanup.append(snap)
                units.append((snap, rel, WxBackup.fileSize(snap), Date().timeIntervalSince1970))
            } else {
                // 打不开（加密/损坏/锁住太久）：主库 + -wal 原样拷贝，前后大小和 mtime 一致才算数
                method = "raw"
                try? FileManager.default.removeItem(atPath: snap)
                let copies = try WxBackup.rawCopy(src: src, into: tmpDir.path)
                cleanup.append(contentsOf: copies.map { $0.0 })
                units = copies.map { ($0.0, $0.1 == "" ? rel : rel + $0.1, WxBackup.fileSize($0.0), $0.2) }
            }
            for u in units {
                try checkStop()
                try await uploadUnit(plain: u.0, path: u.1, kind: "db", version: stamp, size: u.2, mtime: u.3,
                                     method: method, root: root, nkey: nkey)
            }
            store.run("INSERT OR REPLACE INTO files (path, kind, size, mtime, wal_size, wal_mtime, blob, version, uploaded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      [rel, "db", (p["size"] as? Int64 ?? 0) - (p["wal_size"] as? Int64 ?? 0), p["mtime"] as? Double ?? 0,
                       p["wal_size"] as? Int64 ?? 0, p["wal_mtime"] as? Double ?? 0, "", stamp, Date().timeIntervalSince1970])
            return true
        }
        // 媒体：这次的大小 / mtime 要和扫描时一致（否则下次再说）
        var sb = stat()
        guard lstat(src, &sb) == 0 else { store.run("DELETE FROM files WHERE path=?", [rel]); return false }
        let size = Int64(sb.st_size), mtime = Double(sb.st_mtimespec.tv_sec) + Double(sb.st_mtimespec.tv_nsec) / 1e9
        let version = WxCrypto.mediaVersion(size: size, mtime: mtime)
        try ensureSpace(WxCrypto.cipherSize(size) + (64 << 20))
        try await uploadUnit(plain: src, path: rel, kind: "media", version: version, size: size, mtime: mtime, method: "file",
                             root: root, nkey: nkey)
        store.run("INSERT OR REPLACE INTO files (path, kind, size, mtime, wal_size, wal_mtime, blob, version, uploaded_at) VALUES (?,?,?,?,0,0,?,?,?)",
                  [rel, "media", size, mtime, WxCrypto.blobName(nameKey: nkey, path: rel, version: version), version,
                   Date().timeIntervalSince1970])
        return true
    }

    /// 并发路径：加密并上传单个小媒体文件（≤ 5 MiB），不写单行 inflight 表，失败自动清理临时密文
    private func uploadSmallMedia(rel: String, docs: String, root: Data, nkey: SymmetricKey) async throws -> Bool {
        try checkStop()
        let src = docs + "/" + rel
        var sb = stat()
        guard lstat(src, &sb) == 0 else { store.run("DELETE FROM files WHERE path=?", [rel]); return false }
        let size = Int64(sb.st_size)
        let mtime = Double(sb.st_mtimespec.tv_sec) + Double(sb.st_mtimespec.tv_nsec) / 1e9
        let version = WxCrypto.mediaVersion(size: size, mtime: mtime)
        let blob = WxCrypto.blobName(nameKey: nkey, path: rel, version: version)
        if store.rows("SELECT 1 FROM blobs WHERE blob=? AND deleted=0", [blob]).first == nil {
            try ensureSpace(WxCrypto.cipherSize(size) + (64 << 20))
            let tmp = tmpDir.appendingPathComponent(blob)
            defer { try? FileManager.default.removeItem(at: tmp) }
            let res = try WxCrypto.encryptFile(URL(fileURLWithPath: src), to: tmp, root: root, size: size,
                                               cancelled: { [weak self] in self?.stopRequested ?? true })
            let job: [String: Any] = ["blob": blob, "path": rel, "kind": "media", "version": version, "size": size,
                                      "mtime": mtime, "method": "file", "temp": tmp.lastPathComponent,
                                      "plain_sha1": res.plainSHA1, "cipher_sha1": res.cipherSHA1,
                                      "preid": res.preid, "cipher_size": res.cipherSize]
            await ui { self.phase = "并发上传"; self.current = WxBackup.short(rel) }
            var restarts = 0
            while true {
                try checkStop()
                var body: JSON = ["name": blob, "size": res.cipherSize, "sha1": res.cipherSHA1,
                                  "preid": res.preid, "folder": folder]
                var resp = try await API.shared.obj("POST", "/api/wxbackup/115/init", body, timeout: 60)
                if resp.s("status") == "sign_check" {
                    body["sign_key"] = resp.s("sign_key")
                    body["sign_val"] = try WxCrypto.rangeSHA1(tmp, range: resp.s("sign_check"))
                    resp = try await API.shared.obj("POST", "/api/wxbackup/115/init", body, timeout: 60)
                }
                if resp.s("status") == "done" {
                    try finishBlob(job, pick: resp.s("pick_code"), fileId: resp.s("file_id"), tmp: tmp, clearInflight: false)
                    break
                }
                guard resp.s("status") == "upload", let creds = OSSCreds(json: resp.o("token")) else {
                    throw WxCrypto.Failure(message: "115 初始化返回 \(resp.s("status"))")
                }
                let target = OSSTarget(endpoint: resp.s("endpoint"), bucket: resp.s("bucket"), object: resp.s("object"),
                                       callback: resp.s("callback"), callbackVar: resp.s("callback_var"))
                do {
                    try await uploadSingle(job, tmp: tmp, size: res.cipherSize, target: target, creds: creds,
                                           pickCode: resp.s("pick_code"), clearInflight: false)
                    break
                } catch OSSError.callbackFailed(let m) {
                    restarts += 1
                    AiwDiag.log("微信备份", "小文件 115 回调失败，重新初始化：\(m)")
                    if restarts > 2 { throw OSSError.callbackFailed(m) }
                    continue
                }
            }
        }
        store.run("INSERT OR REPLACE INTO files (path, kind, size, mtime, wal_size, wal_mtime, blob, version, uploaded_at) VALUES (?,?,?,?,0,0,?,?,?)",
                  [rel, "media", size, mtime, blob, version, Date().timeIntervalSince1970])
        return true
    }

    /// 加密一个明文文件 → 115。成功后写 blobs 表、删临时密文。
    private func uploadUnit(plain: String, path: String, kind: String, version: String, size: Int64, mtime: Double,
                            method: String, root: Data, nkey: SymmetricKey) async throws {
        let blob = WxCrypto.blobName(nameKey: nkey, path: path, version: version)
        if store.rows("SELECT 1 FROM blobs WHERE blob=? AND deleted=0", [blob]).first != nil { return }   // 已经传过这一版
        let tmp = tmpDir.appendingPathComponent(blob)
        await ui { self.phase = "加密" }
        let res = try WxCrypto.encryptFile(URL(fileURLWithPath: plain), to: tmp, root: root, size: size,
                                           cancelled: { [weak self] in self?.stopRequested ?? true })
        let job: [String: Any] = ["blob": blob, "path": path, "kind": kind, "version": version, "size": size, "mtime": mtime,
                                  "method": method, "temp": tmp.lastPathComponent, "plain_sha1": res.plainSHA1,
                                  "cipher_sha1": res.cipherSHA1, "preid": res.preid, "cipher_size": res.cipherSize]
        store.setInflight(job)
        try await upload(job)
    }

    // -------------------------------------------------------------- 115 / OSS
    private func finishInflight(root: Data) async throws {
        guard let job = store.inflight() else { return }
        let tmp = tmpDir.appendingPathComponent(job["temp"] as? String ?? "")
        if !FileManager.default.fileExists(atPath: tmp.path) || WxBackup.fileSize(tmp.path) != (job["cipher_size"] as? Int64 ?? -1) {
            store.setInflight(nil)   // 临时密文没了：这个文件回到 pending，下轮重新加密
            return
        }
        await ui { self.current = WxBackup.short(job["path"] as? String ?? ""); self.phase = "续传" }
        try await upload(job)
        // 媒体：这一版已在 115 上，记进 files、移出 pending（数据库不动：下次重新快照，保证主库和 -wal 是同一版）
        if (job["kind"] as? String) == "media", let p = job["path"] as? String {
            store.run("INSERT OR REPLACE INTO files (path, kind, size, mtime, wal_size, wal_mtime, blob, version, uploaded_at) VALUES (?,?,?,?,0,0,?,?,?)",
                      [p, "media", job["size"] as? Int64 ?? 0, job["mtime"] as? Double ?? 0, job["blob"] as? String ?? "",
                       job["version"] as? String ?? "", Date().timeIntervalSince1970])
            store.run("DELETE FROM pending WHERE path=?", [p])
        }
    }

    private func upload(_ jobIn: [String: Any]) async throws {
        var job = jobIn
        let tmp = tmpDir.appendingPathComponent(job["temp"] as? String ?? "")
        let blob = job["blob"] as? String ?? ""
        let csize = job["cipher_size"] as? Int64 ?? 0
        let csha = job["cipher_sha1"] as? String ?? ""
        await ui { self.phase = "上传" }
        // 清理旧版本创建的非 sequential 分片任务，避免续传时再次触发 115 code 10002 校验失败
        if job["upload_id"] != nil && (job["seq"] as? Bool) != true {
            job["upload_id"] = nil; job["target"] = nil; job["parts"] = nil
            store.setInflight(job)
        }
        var resp: JSON
        var restarts = 0
        while true {
            try checkStop()
            if job["upload_id"] == nil || job["target"] == nil {
                // 初始化：可能秒传，可能要二次校验
                var body: JSON = ["name": blob, "size": csize, "sha1": csha, "preid": job["preid"] ?? "", "folder": folder]
                resp = try await API.shared.obj("POST", "/api/wxbackup/115/init", body, timeout: 60)
                if resp.s("status") == "sign_check" {
                    body["sign_key"] = resp.s("sign_key")
                    body["sign_val"] = try WxCrypto.rangeSHA1(tmp, range: resp.s("sign_check"))
                    resp = try await API.shared.obj("POST", "/api/wxbackup/115/init", body, timeout: 60)
                }
                if resp.s("status") == "done" {
                    try finishBlob(job, pick: resp.s("pick_code"), fileId: resp.s("file_id"), tmp: tmp)
                    return
                }
                guard resp.s("status") == "upload", let creds = OSSCreds(json: resp.o("token")) else {
                    throw WxCrypto.Failure(message: "115 初始化返回 \(resp.s("status"))")
                }
                let target = OSSTarget(endpoint: resp.s("endpoint"), bucket: resp.s("bucket"), object: resp.s("object"),
                                       callback: resp.s("callback"), callbackVar: resp.s("callback_var"))
                let pickCode = resp.s("pick_code")
                // 小文件（≤ 5 MiB）：单次 PUT 直传 + 回调（OSS 原生算 ${sha1}，对几十万小文件提速 ~3x）
                if csize <= WxBackup.partMin {
                    do {
                        try await uploadSingle(job, tmp: tmp, size: csize, target: target, creds: creds, pickCode: pickCode)
                        return
                    } catch OSSError.callbackFailed(let m) {
                        restarts += 1
                        AiwDiag.log("微信备份", "小文件 115 回调失败，重新初始化：\(m)")
                        if restarts > 2 { throw OSSError.callbackFailed(m) }
                        continue
                    }
                }
                let cli = OSSClient(target: target, creds: creds, session: session)
                let uid = try await cli.initiate()
                job["target"] = ["endpoint": target.endpoint, "bucket": target.bucket, "object": target.object,
                                 "callback": target.callback, "callback_var": target.callbackVar]
                job["upload_id"] = uid
                job["seq"] = true
                job["parts"] = [String: String]()
                job["pick_code"] = pickCode
                job["creds"] = ["access_key_id": creds.id, "access_key_secret": creds.secret,
                                "security_token": creds.token, "expiration": creds.expiration]
                store.setInflight(job)
            }
            do {
                try await uploadParts(job, tmp: tmp, size: csize)
                return
            } catch OSSError.noSuchUpload {
                restarts += 1
                if restarts > 2 { throw OSSError.noSuchUpload }
                job["upload_id"] = nil; job["target"] = nil; job["parts"] = nil
                store.setInflight(job)
            } catch OSSError.callbackFailed(let m) {
                restarts += 1
                AiwDiag.log("微信备份", "115 回调失败，重新初始化：\(m)")
                if restarts > 2 { throw OSSError.callbackFailed(m) }
                job["upload_id"] = nil; job["target"] = nil; job["parts"] = nil
                store.setInflight(job)
            }
        }
    }

    private func uploadSingle(_ job: [String: Any], tmp: URL, size: Int64, target: OSSTarget, creds credsIn: OSSCreds,
                              pickCode: String, clearInflight: Bool = true) async throws {
        var creds = credsIn
        let data = try Data(contentsOf: tmp)
        guard Int64(data.count) == size else { throw WxCrypto.Failure(message: "临时密文读不全") }
        await ui { self.current = (job["path"] as? String).map { WxBackup.short($0) } ?? "" }
        func refreshToken() async throws {
            let r = try await API.shared.obj("POST", "/api/wxbackup/115/token", [:], timeout: 60)
            guard let c = OSSCreds(json: r.o("token")) else { throw OSSError.tokenExpired("换不到新凭证") }
            creds = c
        }
        var tries = 0
        var cbData = Data()
        while true {
            try checkStop()
            if creds.nearlyExpired { try await refreshToken() }
            let cli = OSSClient(target: target, creds: creds, session: session)
            do {
                cbData = try await cli.putObject(data: data)
                break
            } catch OSSError.tokenExpired(_) {
                try await refreshToken()
            } catch let e as OSSError {
                throw e
            } catch {
                tries += 1
                if tries >= 4 { throw error }
                try await Task.sleep(nanoseconds: UInt64(tries) * 2_000_000_000)
            }
        }
        await progressed(size)
        let cb = (try? JSONSerialization.jsonObject(with: cbData)) as? JSON ?? [:]
        let body: JSON = ["name": job["blob"] as? String ?? "", "size": size, "sha1": job["cipher_sha1"] as? String ?? "",
                          "folder": folder, "callback": cb, "pick_code": pickCode]
        let done = try await API.shared.obj("POST", "/api/wxbackup/115/complete", body, timeout: 60)
        try finishBlob(job, pick: done.s("pick_code"), fileId: done.s("file_id"), tmp: tmp, clearInflight: clearInflight)
    }

    private func uploadParts(_ jobIn: [String: Any], tmp: URL, size: Int64) async throws {
        var job = jobIn
        let t = job["target"] as? [String: String] ?? [:]
        let target = OSSTarget(endpoint: t["endpoint"] ?? "", bucket: t["bucket"] ?? "", object: t["object"] ?? "",
                               callback: t["callback"] ?? "", callbackVar: t["callback_var"] ?? "")
        guard var creds = OSSCreds(json: job["creds"] as? [String: Any] ?? [:]) else { throw OSSError.tokenExpired("缺凭证") }
        let uploadId = job["upload_id"] as? String ?? ""
        let partSize = max(WxBackup.partMin, ((size / 9000) / (1 << 20) + 1) << 20)
        let nParts = max(1, Int((size + partSize - 1) / partSize))
        var parts = job["parts"] as? [String: String] ?? [:]

        func refresh() async throws {
            let r = try await API.shared.obj("POST", "/api/wxbackup/115/resume", ["bucket": target.bucket, "object": target.object,
                                                                                 "upload_id": uploadId], timeout: 60)
            guard let c = OSSCreds(json: r.o("token")) else { throw OSSError.tokenExpired("换不到新凭证") }
            creds = c
            job["creds"] = ["access_key_id": c.id, "access_key_secret": c.secret, "security_token": c.token, "expiration": c.expiration]
            store.setInflight(job)
        }
        if creds.nearlyExpired { try await refresh() }
        var cli = OSSClient(target: target, creds: creds, session: session)
        // 续传：以 OSS 上真实存在的分片为准
        if !parts.isEmpty {
            do {
                let have = try await cli.listParts(uploadId: uploadId)
                parts = parts.filter { k, _ in
                    guard let n = Int(k), let h = have[n] else { return false }
                    let expect = n == nParts ? size - Int64(n - 1) * partSize : partSize
                    return h.1 == expect
                }
            } catch OSSError.tokenExpired(_) {
                try await refresh(); cli = OSSClient(target: target, creds: creds, session: session)
                let have = try await cli.listParts(uploadId: uploadId)
                parts = parts.filter { k, _ in Int(k).flatMap { have[$0] } != nil }
            }
            job["parts"] = parts
            store.setInflight(job)
        }
        let fh = try FileHandle(forReadingFrom: tmp)
        defer { try? fh.close() }
        await ui { self.current = (job["path"] as? String).map { WxBackup.short($0) } ?? "" }
        for n in 1...nParts where parts[String(n)] == nil {
            try checkStop()
            let off = Int64(n - 1) * partSize
            let len = Int(min(partSize, size - off))
            try fh.seek(toOffset: UInt64(off))
            guard let data = try fh.read(upToCount: len), data.count == len else { throw WxCrypto.Failure(message: "临时密文读不全") }
            var tries = 0
            while true {
                if creds.nearlyExpired { try await refresh(); cli = OSSClient(target: target, creds: creds, session: session) }
                do {
                    let etag = try await cli.uploadPart(uploadId: uploadId, number: n, data: data)
                    parts[String(n)] = etag
                    break
                } catch OSSError.tokenExpired(_) {
                    try await refresh(); cli = OSSClient(target: target, creds: creds, session: session)
                } catch let e as OSSError {
                    throw e
                } catch {
                    tries += 1
                    if tries >= 4 { throw error }
                    try await Task.sleep(nanoseconds: UInt64(tries) * 2_000_000_000)
                    try checkStop()
                }
            }
            job["parts"] = parts
            store.setInflight(job)          // 每个分片落一次盘：被杀后从这里接着传
            await progressed(Int64(len))
        }
        // 完成 → OSS 回调 115 → 服务器记账
        if creds.nearlyExpired { try await refresh(); cli = OSSClient(target: target, creds: creds, session: session) }
        let list = parts.compactMap { k, v in Int(k).map { ($0, v) } }
        let cbData: Data
        do { cbData = try await cli.complete(uploadId: uploadId, parts: list) }
        catch OSSError.tokenExpired(_) {
            try await refresh(); cli = OSSClient(target: target, creds: creds, session: session)
            cbData = try await cli.complete(uploadId: uploadId, parts: list)
        }
        let cb = (try? JSONSerialization.jsonObject(with: cbData)) as? JSON ?? [:]
        let body: JSON = ["name": job["blob"] as? String ?? "", "size": size, "sha1": job["cipher_sha1"] as? String ?? "",
                          "folder": folder, "callback": cb, "pick_code": job["pick_code"] as? String ?? ""]
        let done = try await API.shared.obj("POST", "/api/wxbackup/115/complete", body, timeout: 60)
        try finishBlob(job, pick: done.s("pick_code"), fileId: done.s("file_id"), tmp: tmp)
    }

    private func finishBlob(_ job: [String: Any], pick: String, fileId: String, tmp: URL, clearInflight: Bool = true) throws {
        store.run("""
            INSERT OR REPLACE INTO blobs (blob, path, kind, version, size, mtime, plain_sha1, cipher_sha1, cipher_size, pick_code,
              file_id, method, uploaded_at, deleted) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)
            """, [job["blob"] as? String ?? "", job["path"] as? String ?? "", job["kind"] as? String ?? "", job["version"] as? String ?? "",
                  job["size"] as? Int64 ?? 0, job["mtime"] as? Double ?? 0, job["plain_sha1"] as? String ?? "",
                  job["cipher_sha1"] as? String ?? "", job["cipher_size"] as? Int64 ?? 0, pick, fileId,
                  job["method"] as? String ?? "", Date().timeIntervalSince1970])
        store.setMeta("manifest_dirty", "1")
        if clearInflight { store.setInflight(nil) }
        try? FileManager.default.removeItem(at: tmp)
        let c = job["cipher_size"] as? Int64 ?? 0
        DispatchQueue.main.async { self.uploadedTotal += c }
    }

    // -------------------------------------------------------------- retention + manifest
    private func prune() async throws {
        guard keepVersions > 0 else { return }
        let paths = store.rows("SELECT path FROM blobs WHERE kind='db' AND deleted=0 GROUP BY path HAVING COUNT(DISTINCT version) > ?", [keepVersions])
        var drop: [String] = []
        for r in paths {
            guard let p = r["path"] as? String else { continue }
            let vs = store.rows("SELECT DISTINCT version FROM blobs WHERE path=? AND deleted=0 ORDER BY version DESC", [p]).compactMap { $0["version"] as? String }
            for v in vs.dropFirst(keepVersions) {
                drop += store.rows("SELECT blob FROM blobs WHERE path=? AND version=? AND deleted=0", [p, v]).compactMap { $0["blob"] as? String }
            }
        }
        let oldManifests = store.rows("SELECT blob FROM blobs WHERE kind='manifest' AND deleted=0 ORDER BY version DESC").dropFirst(10).compactMap { $0["blob"] as? String }
        drop += oldManifests
        for chunk in stride(from: 0, to: drop.count, by: 100) {
            let names = Array(drop[chunk..<min(drop.count, chunk + 100)])
            let r = try await API.shared.obj("POST", "/api/wxbackup/115/delete", ["names": names], timeout: 60)
            let skipped = Set((r["skipped"] as? [String]) ?? [])
            for n in names where !skipped.contains(n) { store.run("UPDATE blobs SET deleted=1 WHERE blob=?", [n]) }
        }
        if !drop.isEmpty { store.setMeta("manifest_dirty", "1") }
    }

    private func uploadManifest(root: Data) async throws {
        await ui { self.phase = "上传清单"; self.current = "" }
        let entries: [JSON] = store.rows("SELECT * FROM blobs WHERE deleted=0 AND kind != 'manifest' ORDER BY path, version").map { r -> JSON in
            ["p": r["path"] ?? "", "t": r["kind"] ?? "", "s": r["size"] ?? 0, "m": r["mtime"] ?? 0, "h": r["plain_sha1"] ?? "",
             "b": r["blob"] ?? "", "c": r["cipher_sha1"] ?? "", "z": r["cipher_size"] ?? 0, "k": r["pick_code"] ?? "",
             "f": r["file_id"] ?? "", "v": r["version"] ?? "", "x": r["method"] ?? ""]
        }
        let stamp = WxBackup.stamp()
        let devName: String = await onMain { UIDevice.current.name }
        let doc: JSON = ["v": 1, "created": ISO8601DateFormatter().string(from: Date()), "app": WxBackup.wechatBundle,
                         "root": "Documents", "kcv": WxCrypto.kcv(root), "device": devName,
                         "scope": scope, "folder": folder, "entries": entries]
        let json = try JSONSerialization.data(withJSONObject: doc)
        let enc = try WxCrypto.manifestData(json, root: root)
        let name = "manifest-\(stamp).awb"
        let tmp = tmpDir.appendingPathComponent(name)
        try enc.write(to: tmp)
        var sha = Insecure.SHA1(); sha.update(data: enc)
        var pre = Insecure.SHA1(); pre.update(data: enc.prefix(128 * 1024))
        let job: [String: Any] = ["blob": name, "path": "manifests/" + name, "kind": "manifest", "version": stamp,
                                  "size": Int64(json.count), "mtime": Date().timeIntervalSince1970, "method": "manifest",
                                  "temp": name, "plain_sha1": "", "cipher_sha1": WxCrypto.hex(Data(sha.finalize())).uppercased(),
                                  "preid": WxCrypto.hex(Data(pre.finalize())).uppercased(), "cipher_size": Int64(enc.count)]
        store.setInflight(job)
        try await upload(job)
        store.setMeta("manifest_dirty", "0")
        store.setMeta("manifest_last", name)
    }

    // -------------------------------------------------------------- progress / report
    private func progressed(_ n: Int64) async {
        await ui {
            let now = Date()
            self.speedWindow.append((now, n))
            self.speedWindow.removeAll { now.timeIntervalSince($0.0) > 20 }
            let bytes = self.speedWindow.reduce(Int64(0)) { $0 + $1.1 }
            let span = max(1, now.timeIntervalSince(self.speedWindow.first?.0 ?? now))
            self.speed = Double(bytes) / span
        }
        await report(force: false)
    }

    func report(force: Bool) async {
        let shouldSend: Bool = await onMain {
            guard force || Date().timeIntervalSince(self.lastReport) > 15 else { return false }
            self.lastReport = Date()
            return true
        }
        guard shouldSend else { return }
        let rep: JSON = await onMain { [self] () -> JSON in
            let progress: JSON = ["done_bytes": doneBytes, "total_bytes": totalBytes, "done_files": doneFiles, "total_files": totalFiles]
            let cond: JSON = ["charging": charging, "wifi": wifi, "locked": locked]
            return ["device": UIDevice.current.name, "enabled": enabled, "state": state, "phase": phase, "paused": paused,
             "progress": progress,
             "current": current.isEmpty ? "" : "（文件名只在手机上显示）", "speed_bps": Int(speed), "last_success": lastSuccess,
             "last_error": lastError, "next_reason": waitReason, "scope": scope, "folder": folder, "lock_only": lockOnly,
             "conditions": cond,
             "kcv": WxKeychain.load().map { WxCrypto.kcv($0) } ?? "", "uploaded_total": uploadedTotal,
             "version": Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? ""]
        }
        var r = rep
        r["pending_files"] = store.count("SELECT COUNT(*) FROM pending")
        r["app_found"] = WxBackup.wechatDocuments() != nil
        r["manifest"] = store.meta("manifest_last") ?? ""
        _ = try? await API.shared.obj("POST", "/api/wxbackup/report", r, timeout: 15)
    }

    private func ensureSpace(_ need: Int64) throws {
        let v = try? tmpDir.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
        if let free = v?.volumeAvailableCapacityForImportantUsage, free < need + (300 << 20) {
            throw WxCrypto.Failure(message: "手机剩余空间不够（这个文件需要约 \(ByteCountFormatter.string(fromByteCount: need, countStyle: .file)) 临时空间）")
        }
    }

    private func ui(_ f: @escaping () -> Void) async { await onMain(f) }
    private func onMain<T>(_ f: @escaping () -> T) async -> T {
        await withCheckedContinuation { c in DispatchQueue.main.async { c.resume(returning: f()) } }
    }

    // ============================================================== WeChat container + SQLite snapshot
    static func wechatDocuments() -> String? {
        var url: URL?
        var err: NSString?
        _ = AIWObjCTry({
            guard let cls = NSClassFromString("LSApplicationProxy") as AnyObject? else { return }
            let sel = NSSelectorFromString("applicationProxyForIdentifier:")
            guard cls.responds(to: sel), let p = cls.perform(sel, with: wechatBundle)?.takeUnretainedValue() as? NSObject,
                  p.responds(to: NSSelectorFromString("dataContainerURL")) else { return }
            url = p.value(forKey: "dataContainerURL") as? URL
        }, &err)
        if let u = url, FileManager.default.fileExists(atPath: u.appendingPathComponent("Documents").path) {
            return u.appendingPathComponent("Documents").path
        }
        let root = "/var/mobile/Containers/Data/Application"
        guard let d = opendir(root) else { return nil }
        defer { closedir(d) }
        while let ent = readdir(d) {
            let name = withUnsafePointer(to: &ent.pointee.d_name) { $0.withMemoryRebound(to: CChar.self, capacity: Int(MAXNAMLEN) + 1) { String(cString: $0) } }
            if name.hasPrefix(".") { continue }
            let meta = "\(root)/\(name)/.com.apple.mobile_container_manager.metadata.plist"
            if let o = NSDictionary(contentsOfFile: meta), (o["MCMMetadataIdentifier"] as? String) == wechatBundle {
                let docs = "\(root)/\(name)/Documents"
                return FileManager.default.fileExists(atPath: docs) ? docs : nil
            }
        }
        return nil
    }

    /// 微信 Documents 下的账号目录数（32 位 hex 名字）
    static func accountCount(_ docs: String) -> Int {
        ((try? FileManager.default.contentsOfDirectory(atPath: docs)) ?? []).filter { $0.count == 32 && $0.allSatisfy { $0.isHexDigit } }.count
    }

    /// sqlite3_backup：只读打开源库（WAL 里已提交的内容也会进快照），一次 step(-1) 在一个读事务里拷完 → 一致性快照。
    static func snapshot(src: String, dst: String) -> Bool {
        var s: OpaquePointer?, d: OpaquePointer?
        guard sqlite3_open_v2(src, &s, SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX, nil) == SQLITE_OK, let sdb = s else {
            if let s = s { sqlite3_close(s) }
            return false
        }
        defer { sqlite3_close(sdb) }
        sqlite3_busy_timeout(sdb, 3000)
        guard sqlite3_open_v2(dst, &d, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nil) == SQLITE_OK, let ddb = d else {
            if let d = d { sqlite3_close(d) }
            return false
        }
        defer { sqlite3_close(ddb) }
        guard let b = sqlite3_backup_init(ddb, "main", sdb, "main") else { return false }
        var rc: Int32 = SQLITE_OK
        for _ in 0..<20 {
            rc = sqlite3_backup_step(b, -1)
            if rc == SQLITE_BUSY || rc == SQLITE_LOCKED { usleep(250_000); continue }
            break
        }
        sqlite3_backup_finish(b)
        guard rc == SQLITE_DONE else { return false }
        sqlite3_exec(ddb, "PRAGMA journal_mode=DELETE", nil, nil, nil)   // 快照是单个自包含文件
        return true
    }

    /// 退路：原样拷主库和 -wal，前后大小/mtime 一致才算（最多 3 次）。返回 [(临时文件, 后缀 "" 或 "-wal", mtime)]
    static func rawCopy(src: String, into dir: String) throws -> [(String, String, Double)] {
        func sig(_ p: String) -> (Int64, Double)? {
            var sb = stat(); guard lstat(p, &sb) == 0 else { return nil }
            return (Int64(sb.st_size), Double(sb.st_mtimespec.tv_sec) + Double(sb.st_mtimespec.tv_nsec) / 1e9)
        }
        for _ in 0..<3 {
            let before = [sig(src), sig(src + "-wal")]
            var out: [(String, String, Double)] = []
            for (sfx, b) in zip(["", "-wal"], before) {
                guard let b = b else { continue }
                let dst = dir + "/raw-\(UUID().uuidString)"
                try FileManager.default.copyItem(atPath: src + sfx, toPath: dst)
                out.append((dst, sfx, b.1))
            }
            let after = [sig(src), sig(src + "-wal")]
            if zip(before, after).allSatisfy({ ($0.0?.0, $0.0?.1) == ($0.1?.0, $0.1?.1) }) { return out }
            out.forEach { try? FileManager.default.removeItem(atPath: $0.0) }
            usleep(500_000)
        }
        throw WxCrypto.Failure(message: "数据库一直在写，拷不到一致的副本")
    }

    static func fileSize(_ p: String) -> Int64 { var sb = stat(); return lstat(p, &sb) == 0 ? Int64(sb.st_size) : -1 }
    static func stamp() -> String {
        let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX"); f.timeZone = TimeZone(identifier: "UTC")
        f.dateFormat = "yyyyMMdd'T'HHmmss"
        return f.string(from: Date())
    }
    static func short(_ rel: String) -> String {
        // 账号目录名（32 位 hex）缩成「账号 xxxx」
        rel.split(separator: "/").map { s in s.count == 32 && s.allSatisfy { $0.isHexDigit } ? "账号\(s.prefix(4))" : String(s) }.joined(separator: "/")
    }
    static func ago(_ t: Double) -> String {
        guard t > 0 else { return "" }
        let s = Date().timeIntervalSince1970 - t
        if s < 3600 { return "\(Int(s / 60)) 分钟前" }
        if s < 86400 { return "\(Int(s / 3600)) 小时前" }
        return "\(Int(s / 86400)) 天前"
    }

    // ============================================================== key
    /// 第一次开启：生成根密钥，返回恢复密钥让用户抄写（只显示这一次，之后看需要 Face ID）
    func createKey() -> String? {
        if let k = WxKeychain.load() { return WxCrypto.recoveryKey(k) }
        let root = WxCrypto.randomBytes(32)
        guard WxKeychain.save(root) else { return nil }
        hasKey = true
        return WxCrypto.recoveryKey(root)
    }
    /// 换手机 / 重装：输入原来的恢复密钥，继续用同一把钥匙
    func importKey(_ text: String) throws {
        let root = try WxCrypto.parseRecoveryKey(text)
        guard WxKeychain.save(root) else { throw WxCrypto.Failure(message: "存不进钥匙串") }
        hasKey = true
    }
    func revealKey(_ done: @escaping (String?, String) -> Void) {
        let ctx = LAContext()
        ctx.localizedFallbackTitle = "输入密码"
        ctx.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: "查看微信备份的恢复密钥") { ok, err in
            DispatchQueue.main.async {
                if ok, let k = WxKeychain.load() { done(WxCrypto.recoveryKey(k), "") }
                else { done(nil, err?.localizedDescription ?? "没有通过验证") }
            }
        }
    }
}

/// 根密钥：钥匙串（本 App 的 access group），AfterFirstUnlockThisDeviceOnly —— 锁屏时也能备份，但不进 iCloud 钥匙串、不跟着备份走
enum WxKeychain {
    static let service = "com.hackjown.aiworkstation.wxbackup"
    static let account = "root-key-v1"
    static func load() -> Data? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnData as String: true,
                                kSecMatchLimit as String: kSecMatchLimitOne]
        var out: AnyObject?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data, d.count == 32 else { return nil }
        return d
    }
    static func save(_ d: Data) -> Bool {
        let base: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                   kSecAttrAccount as String: account]
        SecItemDelete(base as CFDictionary)
        var add = base
        add[kSecValueData as String] = d
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(add as CFDictionary, nil) == errSecSuccess
    }
}
