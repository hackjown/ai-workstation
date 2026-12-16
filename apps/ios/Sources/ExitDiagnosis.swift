import Foundation
import UIKit

/// v4.0.40: why did iOS end aiw last time? The keep-alive log showed aiw being cold-launched by aiwhelper every minute
/// at night (02:47–02:54) without saying what had ended it. Now:
///   * every keep-alive heartbeat (and every foreground / background switch) writes a small "alive" snapshot:
///     time, state, keep-alive mode, memory footprint;
///   * on launch the previous snapshot is compared with the reports iOS left in /var/mobile/Library/Logs/CrashReporter
///     (the app is no-sandbox under TrollStore and may read them): an AIW crash report (exception / termination),
///     a JetsamEvent naming AIW (memory: per-process-limit, vm-pageshortage, …) or an ExcResource report;
///   * the result goes to AiwDiag [退出] and to its own list of the last 20 exits (自检 shows it), so it can no longer
///     roll out of the 200-line log.
enum ExitDiagnosis {
    private static let snapKey = "aiw.exit.snapshot"
    private static let historyKey = "aiw.exit.history"
    private static let crashDir = "/var/mobile/Library/Logs/CrashReporter"

    /// resident footprint in MB (what jetsam counts)
    static func footprintMB() -> Int {
        var info = task_vm_info_data_t()
        var count = mach_msg_type_number_t(MemoryLayout<task_vm_info_data_t>.size / MemoryLayout<natural_t>.size)
        let kr = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(mach_task_self_, task_flavor_t(TASK_VM_INFO), $0, &count)
            }
        }
        return kr == KERN_SUCCESS ? Int(info.phys_footprint / 1_048_576) : -1
    }

    /// v4.0.47: where the footprint sits, to tell a heap leak from graphics / caches after a background relaunch
    /// (4.0.46 log: +3–4 MB/s from 6 MB before any module started, once dropping 256 -> 29 MB by itself).
    /// 堆 = malloc in use; 内部 = anonymous memory (heap + graphics + stacks); 压缩; 可清理 = purgeable volatile; 线程数.
    static func memoryBreakdown() -> String {
        var info = task_vm_info_data_t()
        var count = mach_msg_type_number_t(MemoryLayout<task_vm_info_data_t>.size / MemoryLayout<natural_t>.size)
        let kr = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(mach_task_self_, task_flavor_t(TASK_VM_INFO), $0, &count)
            }
        }
        var stats = malloc_statistics_t()
        malloc_zone_statistics(nil, &stats)
        var threads: thread_act_array_t?
        var tc: mach_msg_type_number_t = 0
        var nThreads = -1
        if task_threads(mach_task_self_, &threads, &tc) == KERN_SUCCESS, let t = threads {
            nThreads = Int(tc)
            for i in 0..<Int(tc) { mach_port_deallocate(mach_task_self_, t[i]) }
            vm_deallocate(mach_task_self_, vm_address_t(UInt(bitPattern: t)), vm_size_t(Int(tc) * MemoryLayout<thread_t>.stride))
        }
        let mb = { (v: UInt64) in Int(v / 1_048_576) }
        guard kr == KERN_SUCCESS else { return "堆 \(stats.size_in_use / 1_048_576) MB，线程 \(nThreads)" }
        let other = Int64(info.internal) - Int64(stats.size_in_use)
        return "堆 \(stats.size_in_use / 1_048_576) MB，非堆匿名(图形/栈等) \(max(0, other) / 1_048_576) MB，压缩 \(mb(info.compressed)) MB，"
            + "可清理 \(mb(UInt64(info.purgeable_volatile_pmap))) MB，线程 \(nThreads)"
    }

    /// called from the keep-alive heartbeat and on state changes; cheap (one UserDefaults write)
    static func snapshot(_ note: String = "") {
        let state: String
        if Thread.isMainThread {
            switch UIApplication.shared.applicationState {
            case .active: state = "前台"
            case .inactive: state = "切换中"
            default: state = "后台"
            }
        } else {
            state = "?"
        }
        let d: [String: Any] = [
            "t": Date().timeIntervalSince1970,
            "launch": launchedAt,
            "state": state,
            "mode": KeepAlive.shared.modeSummary,
            "mb": footprintMB(),
            "note": note,
        ]
        UserDefaults.standard.set(d, forKey: snapKey)
    }

    static let launchedAt = Date().timeIntervalSince1970

    static var history: [String] { UserDefaults.standard.stringArray(forKey: historyKey) ?? [] }

    /// once per process, early in didFinishLaunching
    static func checkPreviousExit(backgroundLaunch: Bool) {
        let prev = UserDefaults.standard.dictionary(forKey: snapKey)
        snapshot("启动")
        guard let p = prev, let lastT = p["t"] as? Double, let prevLaunch = p["launch"] as? Double else { return }
        DispatchQueue.global(qos: .utility).async {
            let found = scanReports(since: prevLaunch - 5)
            let df = DateFormatter(); df.dateFormat = "MM-dd HH:mm:ss"
            let alive = Int(lastT - prevLaunch)
            let gap = Int(launchedAt - lastT)
            var line = "上次进程 \(df.string(from: Date(timeIntervalSince1970: prevLaunch))) 启动，活了约 \(alive) 秒，"
                + "最后一次心跳在 \(gap) 秒前（\(p["state"] ?? "?")，\(p["mode"] ?? "?")，内存 \(p["mb"] ?? "?") MB）。"
            if let f = found {
                line += "退出原因：\(f)"
            } else if (p["note"] as? String) == "正常退出" {
                line += "退出原因：正常退出"
            } else {
                line += "系统没有留下崩溃或内存报告：多半是被系统直接结束（后台断言失效后被回收，或被系统清理），"
                    + "本次\(backgroundLaunch ? "由后台守护拉起" : "由用户打开")"
            }
            AiwDiag.log("退出", line)
            var h = history
            h.append("\(df.string(from: Date())) \(line)")
            if h.count > 20 { h.removeFirst(h.count - 20) }
            UserDefaults.standard.set(h, forKey: historyKey)
        }
    }

    static func markCleanExit() { snapshot("正常退出") }

    /// the newest report about AIW written after `since`, in words; nil when there is none
    static func scanReports(since: Double) -> String? {
        let fm = FileManager.default
        var files: [(String, Date)] = []
        for dir in [crashDir, crashDir + "/Retired"] {
            guard let names = try? fm.contentsOfDirectory(atPath: dir) else { continue }
            for n in names where n.hasSuffix(".ips") || n.hasSuffix(".synced") {
                let low = n.lowercased()
                guard low.hasPrefix("aiw") || low.hasPrefix("jetsamevent") || low.hasPrefix("excresource")
                        || low.hasPrefix("exc_resource") else { continue }
                let path = dir + "/" + n
                guard let a = try? fm.attributesOfItem(atPath: path), let m = a[.modificationDate] as? Date,
                      m.timeIntervalSince1970 >= since else { continue }
                files.append((path, m))
            }
        }
        for (path, _) in files.sorted(by: { $0.1 > $1.1 }) {
            guard let data = fm.contents(atPath: path), data.count < 8_000_000,
                  let text = String(data: data, encoding: .utf8) else { continue }
            let name = (path as NSString).lastPathComponent
            if name.lowercased().hasPrefix("jetsamevent") {
                if let r = jetsamReason(text) { return "内存不足被系统杀掉（JetsamEvent：\(r)）" }
            } else if name.lowercased().hasPrefix("aiw") {
                return "崩溃 / 被看门狗结束（\(crashSummary(text))）"
            } else if text.contains("\"AIW\"") || text.contains("AIW.app") {
                return "资源超限报告（\(name)）"
            }
        }
        return nil
    }

    /// a JetsamEvent .ips: header line, then JSON with processes[]; the AIW entry carries "reason" when it was killed
    static func jetsamReason(_ text: String) -> String? {
        guard let body = secondJSON(text),
              let procs = body["processes"] as? [[String: Any]] else {
            return text.contains("\"name\" : \"AIW\"") && text.contains("\"reason\"") ? "原因未解析" : nil
        }
        for p in procs where (p["name"] as? String) == "AIW" {
            guard let reason = p["reason"] as? String else { continue }
            let mb = ((p["rpages"] as? Int) ?? 0) * 16 / 1024
            let words: [String: String] = [
                "per-process-limit": "超过单进程内存上限",
                "vm-pageshortage": "系统整体内存紧张",
                "highwater": "超过后台内存水位",
                "fc-thrashing": "文件缓存抖动",
                "jettisoned": "被系统回收",
                "vnode-limit": "打开文件过多",
                "idle-exit": "空闲退出",
            ]
            return "\(reason) · \(words[reason] ?? "其他")" + (mb > 0 ? " · 约 \(mb) MB" : "")
        }
        return nil
    }

    static func crashSummary(_ text: String) -> String {
        guard let body = secondJSON(text) else {
            // v4.0.49: the body did not parse (not a crash report, or cut short): say what kind of report it is and pull
            // the exception / termination fields out of the text, instead of the header's first 160 characters
            var parts: [String] = []
            if let nl = text.firstIndex(of: "\n"), let d = String(text[..<nl]).data(using: .utf8),
               let h = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] {
                let bt = (h["bug_type"] as? String) ?? "\(h["bug_type"] ?? "")"
                let kinds = ["309": "崩溃", "298": "内存不足(jetsam)", "385": "看门狗", "202": "CPU 超限", "142": "唤醒次数超限",
                             "145": "磁盘写入超限", "288": "卡死(stackshot)", "409": "进程终止"]
                parts.append("报告类型 \(bt)\(kinds[bt].map { "（\($0)）" } ?? "")")
                if let n = h["name"] as? String { parts.append(n) }
            }
            for key in ["\"type\"", "\"subtype\"", "\"indicator\"", "\"namespace\"", "\"reason\""] {
                if let r = text.range(of: key + " *: *\"[^\"]{1,120}\"", options: .regularExpression) {
                    parts.append(String(text[r]).replacingOccurrences(of: "\"", with: ""))
                }
            }
            let s = parts.joined(separator: " · ")
            return s.isEmpty ? String(text.prefix(160)) : String(s.prefix(300))
        }
        var parts: [String] = []
        if let e = body["exception"] as? [String: Any] {
            parts.append([e["type"], e["signal"], e["subtype"]].compactMap { $0 as? String }.joined(separator: " "))
        }
        if let t = body["termination"] as? [String: Any] {
            let code = (t["code"] as? Int).map { String(format: "0x%lx", $0) } ?? ""
            let ind = (t["indicator"] as? String) ?? ""
            let ns = (t["namespace"] as? String) ?? ""
            parts.append("\(ns) \(code) \(ind)".trimmingCharacters(in: .whitespaces))
            if let reasons = t["reasons"] as? [String] { parts.append(reasons.prefix(2).joined(separator: "; ")) }
        }
        if let f = body["faultingThread"] as? Int { parts.append("线程 \(f)") }
        let s = parts.filter { !$0.isEmpty }.joined(separator: " · ")
        return s.isEmpty ? "报告无法解析" : String(s.prefix(240))
    }

    /// .ips = one JSON header line + one JSON body
    private static func secondJSON(_ text: String) -> [String: Any]? {
        guard let nl = text.firstIndex(of: "\n") else { return nil }
        let rest = text[text.index(after: nl)...]
        guard let d = rest.data(using: .utf8) else { return nil }
        return (try? JSONSerialization.jsonObject(with: d)) as? [String: Any]
    }
}
