import Foundation
import SQLite3
import Contacts

/// v4.0.29 通话联系人: who a TrollRecorder recording was with, READ ONLY (TrollRecorder's files are never written).
///
/// Sources, best first (CallRecorder.metaFor picks):
///  1. the recording's own folder (Recordings/<date>/<id>/): every non-audio file that parses as a plist / JSON
///     (*.plist, *.json, Info.plist, metadata*, *.trmeta, any small file), nested dicts / arrays walked, NSKeyedArchiver
///     $objects resolved; plus the files one level up (<date>/), which count only when they name this recording;
///  2. TrollRecorder's data root (/var/mobile/Library/Preferences/wiki.qaq.trapp) and its app container (Documents /
///     Library): *.sqlite / *.db / *.plist / *.json. A database is copied to aiw's tmp first (with its -wal / -shm) and
///     opened read-only; a table with name / number columns whose row names the recording id / path, or whose time is
///     within 90 s of the recording, is used (Core Data Z_ relationship columns followed one step);
///  3. the address book (only when aiw already has Contacts access): the contact name of a number found above.
/// None of TrollRecorder's file formats is documented: the key names below are a heuristic, not a known schema.
/// The 巨魔元数据诊断 page shows which files / keys / tables were found so a missing name can be traced.
enum TRMeta {
    static let timeWindow: Double = 90
    static let maxFileBytes = 2 * 1024 * 1024
    static let maxDBBytes: Int64 = 80 * 1024 * 1024
    static let audioExts: Set<String> = ["m4a", "caf", "wav", "aac", "mp3", "amr", "flac", "ogg", "opus"]

    // ------------------------------------------------------------------------------------------- key classification
    enum Kind { case name(Int), number, direction, app, time, ident }
    private static let notName = ["file", "path", "app", "bundle", "device", "codec", "format", "folder", "audio", "url",
                                  "ext", "mime", "version", "model", "host", "service", "provider", "type", "class",
                                  "entity", "key", "label", "channel", "recorder", "image", "icon", "font", "sound"]
    /// a key (or column) -> what it holds; name(q): q = how sure (3 contact / remark, 2 name, 1 title)
    static func classify(_ key: String) -> Kind? {
        var k = key.lowercased().replacingOccurrences(of: "_", with: "").replacingOccurrences(of: "-", with: "")
        if k.hasPrefix("z") && key.hasPrefix("Z") && key.uppercased() == key { k.removeFirst() }   // Core Data ZNAME
        if k.contains("direction") || k.contains("isoutgoing") || k == "outgoing" || k == "incoming" || k.contains("originated")
            || k == "isincoming" { return .direction }
        if k.contains("phonenumber") || k == "number" || k.hasSuffix("number") || k == "address" || k.hasSuffix("address")
            || k.contains("handle") || k.contains("callerid") || k == "phone" || k == "tel" || k == "msisdn" {
            if k.contains("version") || k.contains("build") || k.contains("serial") || k.contains("ip") && k.count <= 9 { return nil }
            return .number
        }
        if k.contains("remark") || k.contains("nickname") || k.contains("contactname") || k.contains("displayname")
            || k.contains("callername") || k.contains("peername") || k.contains("personname") || k.contains("fullname")
            || k == "contact" { return .name(3) }
        if k == "name" || (k.hasSuffix("name") && ["contact", "caller", "peer", "person", "remote", "other", "partner",
                                                   "callee", "friend", "user", "nick"].contains(where: { k.contains($0) })) {
            return .name(2)
        }
        if k == "title" || k == "subtitle" { return .name(1) }
        if k.hasSuffix("name") && !notName.contains(where: { k.contains($0) }) { return .name(1) }
        if k == "app" || k.contains("bundleid") || k.contains("bundleidentifier") || k == "provider" || k == "source"
            || k == "type" || k == "calltype" || k == "apptype" || k.contains("appname") { return .app }
        if k.contains("date") || k.contains("time") || k.contains("start") || k.contains("created") || k.contains("begin")
            || k.contains("timestamp") { return .time }
        if k == "id" || k.hasSuffix("id") || k.contains("uuid") || k.contains("path") || k.contains("file") || k.contains("url")
            || k.contains("folder") || k.contains("identifier") || k == "pk" { return .ident }
        return nil
    }

    static let genericValues: Set<String> = ["recording", "record", "audio", "phone", "phone call", "call", "wechat", "微信",
                                             "facetime", "电话", "通话", "录音", "通话录音", "unknown", "未知", "null", "nil",
                                             "none", "(null)", "incoming", "outgoing", "true", "false", "mixed"]
    static func plausibleName(_ s: String) -> Bool {
        let v = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !v.isEmpty, v.count <= 60, !v.contains("/"), !v.contains("\n") else { return false }
        if genericValues.contains(v.lowercased()) { return false }
        if v.range(of: "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-", options: .regularExpression) != nil { return false }   // UUID
        if v.range(of: "^\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}", options: .regularExpression) != nil { return false }  // a date
        if v.range(of: "\\.(m4a|caf|wav|aac|mp3|plist|json|db|sqlite)$", options: [.regularExpression, .caseInsensitive]) != nil { return false }
        if v.hasPrefix("com.") || v.hasPrefix("wiki.") { return false }
        return !looksLikeNumber(v)
    }
    static func looksLikeNumber(_ s: String) -> Bool {
        let v = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if v.range(of: "^[^@\\s]+@[^@\\s]+\\.[A-Za-z]{2,}$", options: .regularExpression) != nil { return true }
        guard v.range(of: "^\\+?[0-9 ()\\-]{3,}$", options: .regularExpression) != nil else { return false }
        return v.filter { $0.isNumber }.count >= 3
    }
    static func cleanNumber(_ s: String) -> String {
        let v = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if v.contains("@") { return v }
        return v.filter { $0.isNumber || $0 == "+" }
    }
    /// 13800138000 -> 138****8000 (the diagnostic page only)
    static func mask(_ n: String) -> String {
        let c = cleanNumber(n)
        guard c.count >= 7 else { return c.isEmpty ? "" : String(repeating: "*", count: c.count) }
        return String(c.prefix(3)) + "****" + String(c.suffix(4))
    }
    /// a stored time -> Unix seconds (Unix s / ms, Core Data reference date, plist Date, ISO string)
    static func unixTime(_ v: Any) -> Double? {
        if let d = v as? Date { return d.timeIntervalSince1970 }
        var x: Double?
        if let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() { x = n.doubleValue }
        else if let s = v as? String {
            if let d = Double(s) { x = d }
            else {
                let iso = ISO8601DateFormatter()
                if let d = iso.date(from: s) { return d.timeIntervalSince1970 }
                let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX")
                for fmt in ["yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd'T'HH:mm:ss", "yyyy/MM/dd HH:mm:ss"] {
                    f.dateFormat = fmt; if let d = f.date(from: s) { return d.timeIntervalSince1970 }
                }
            }
        }
        guard let t = x, t > 0 else { return nil }
        if t >= 1_400_000_000_000 && t <= 4_200_000_000_000 { return t / 1000 }      // Unix ms
        if t >= 1_400_000_000 && t <= 4_200_000_000 { return t }                    // Unix s
        if t >= 400_000_000 && t < 1_400_000_000 { return t + 978_307_200 }         // Core Data / NSDate reference
        return nil
    }

    // ------------------------------------------------------------------------------------------- one candidate record
    /// one dict (or one table row) that holds contact fields
    struct Record {
        var names: [(String, Int, String)] = []    // value, quality, key
        var numbers: [(String, String)] = []       // value, key
        var direction = ""; var directionKey = ""
        var app = ""; var appKey = ""
        var times: [Double] = []
        var strings: [String] = []                 // every short string (ids / paths) to match the recording against
        var hasContact: Bool { !names.isEmpty || !numbers.isEmpty }
        mutating func add(_ key: String, _ v: Any) {
            guard let kind = classify(key) else {
                if let s = v as? String, s.count <= 300 { strings.append(s) }
                return
            }
            switch kind {
            case .name(let q):
                if let s = v as? String {
                    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
                    if plausibleName(t) { names.append((t, q, key)) }
                    else if looksLikeNumber(t) { numbers.append((cleanNumber(t), key)) }
                    if s.count <= 300 { strings.append(s) }
                }
            case .number:
                if let s = v as? String, looksLikeNumber(s) { numbers.append((cleanNumber(s), key)) }
                else if let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(), n.int64Value >= 10000 {
                    numbers.append((String(n.int64Value), key))
                }
            case .direction:
                if let b = v as? NSNumber {
                    let lk = key.lowercased()
                    let outFlag = lk.contains("outgoing") || lk.contains("originated")
                    let inFlag = lk.contains("incoming")
                    if outFlag { direction = b.boolValue ? "outgoing" : "incoming" }
                    else if inFlag { direction = b.boolValue ? "incoming" : "outgoing" }
                    else { direction = b.intValue == 1 ? "outgoing" : b.intValue == 0 ? "incoming" : "" }
                } else if let s = v as? String {
                    let l = s.lowercased()
                    if l.contains("out") || s.contains("呼出") || s.contains("去电") { direction = "outgoing" }
                    else if l.contains("in") || s.contains("呼入") || s.contains("来电") { direction = "incoming" }
                }
                if !direction.isEmpty { directionKey = key }
            case .app:
                if let s = v as? String, !s.isEmpty, s.count <= 80 {
                    let l = s.lowercased()
                    if l.contains("tencent.xin") || l.contains("wechat") || s.contains("微信") { app = "com.tencent.xin" }
                    else if l.contains("facetime") { app = "facetime" }
                    else if l.contains("mobilephone") || l == "phone" || l.contains("cellular") || l.contains("telephony") || s == "电话" { app = "phone" }
                    else if l.contains(".") && !l.contains(" ") { app = s }
                    if !app.isEmpty { appKey = key }
                }
            case .time:
                if let t = unixTime(v) { times.append(t) }
            case .ident:
                if let s = v as? String, s.count <= 300 { strings.append(s) }
                else if let n = v as? NSNumber { strings.append(n.stringValue) }
            }
        }
        var bestName: (String, String)? {
            guard let b = names.max(by: { $0.1 < $1.1 }) else { return nil }
            return (b.0, b.2)
        }
        func mentions(_ rid: String) -> Bool {
            guard !rid.isEmpty else { return false }
            return strings.contains { s in s == rid || s.hasSuffix("/" + rid) || s.contains("/" + rid + "/") || (rid.count >= 6 && s.contains(rid)) }
        }
        func near(_ t: Double) -> Double? {
            times.map { abs($0 - t) }.filter { $0 <= TRMeta.timeWindow }.min()
        }
    }

    /// walks a parsed plist / JSON: every dict becomes a Record (its direct scalar children), all of them returned
    static func records(_ root: Any, keys: inout [String]) -> [Record] {
        var out: [Record] = []
        var ks: [String] = keys
        defer { keys = ks }
        var objects: [Any]? = nil
        if let d = root as? [String: Any], d["$archiver"] != nil, let o = d["$objects"] as? [Any] { objects = o }
        var budget = 20000
        func resolve(_ v: Any) -> Any {
            guard let objs = objects else { return v }
            let desc = String(describing: v)
            if desc.contains("CFKeyedArchiverUID") || desc.hasPrefix("<CFKeyedArchiverUID"),
               let r = desc.range(of: "value = (\\d+)", options: .regularExpression) {
                let num = desc[r].filter { $0.isNumber }
                if let i = Int(num), i >= 0, i < objs.count { return objs[i] }
            }
            return v
        }
        func walk(_ v0: Any, _ path: String, _ depth: Int) {
            budget -= 1
            guard budget > 0, depth < 12 else { return }
            let v = resolve(v0)
            if let d = v as? [String: Any] {
                var rec = Record()
                for (k, x0) in d where !k.hasPrefix("$") || k == "$top" {
                    let x = resolve(x0)
                    let kp = path.isEmpty ? k : path + "." + k
                    if ks.count < 400, !ks.contains(kp) { ks.append(kp) }
                    if x is [String: Any] || x is [Any] { walk(x, kp, depth + 1) }
                    else { rec.add(k, x) }
                }
                // NSKeyedArchiver dictionaries: NS.keys / NS.objects
                if let nsKeys = d["NS.keys"] as? [Any], let vs = d["NS.objects"] as? [Any], nsKeys.count == vs.count {
                    for (kk, vv) in zip(nsKeys, vs) {
                        if let k = resolve(kk) as? String {
                            let x = resolve(vv)
                            let kp = path.isEmpty ? k : path + "." + k
                            if ks.count < 400, !ks.contains(kp) { ks.append(kp) }
                            if x is [String: Any] || x is [Any] { walk(x, kp, depth + 1) } else { rec.add(k, x) }
                        }
                    }
                }
                if rec.hasContact || !rec.times.isEmpty || !rec.strings.isEmpty { out.append(rec) }
            } else if let a = v as? [Any] {
                for (i, x) in a.prefix(5000).enumerated() { walk(x, path + "[\(i < 1 ? "0" : "*")]", depth + 1) }
            }
        }
        walk(root, "", 0)
        return out
    }

    /// a small non-audio file -> its plist / JSON object (nil when it is neither)
    static func parse(_ path: String) -> Any? {
        guard let a = try? FileManager.default.attributesOfItem(atPath: path), (a[.type] as? FileAttributeType) == .typeRegular,
              let size = (a[.size] as? NSNumber)?.intValue, size > 1, size <= maxFileBytes,
              let data = FileManager.default.contents(atPath: path) else { return nil }
        if let o = try? PropertyListSerialization.propertyList(from: data, format: nil), o is [String: Any] || o is [Any] { return o }
        if let o = try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed]), o is [String: Any] || o is [Any] { return o }
        return nil
    }

    // ------------------------------------------------------------------------------------------- result + diagnostics
    struct Found {
        var name = ""; var nameKey = ""; var nameFrom = ""
        var number = ""; var numberKey = ""; var numberFrom = ""
        var direction = ""; var app = ""
        var nameSource = ""   // trollrecorder | contacts
        mutating func take(_ r: Record, from: String) {
            if name.isEmpty, let n = r.bestName { name = n.0; nameKey = n.1; nameFrom = from }
            if number.isEmpty, let p = r.numbers.first { number = p.0; numberKey = p.1; numberFrom = from }
            if direction.isEmpty { direction = r.direction }
            if app.isEmpty { app = r.app }
        }
    }
    struct FileDiag: Identifiable { let id = UUID(); let name: String; let keys: [String]; let note: String }
    struct DBDiag: Identifiable { let id = UUID(); let path: String; let tables: [String]; let note: String }
    struct Diag {
        var recording = ""; var folder = ""; var files: [FileDiag] = []; var dbs: [DBDiag] = []
        var used: [String] = []; var result = ""; var contacts = ""; var at = Date()
    }

    /// the recording's own folder (+ sub folders) and the level above it
    static func folderLookup(audio: String, rid: String, start: Double, diag: inout Diag) -> Found {
        var found = Found()
        let dir = (audio as NSString).deletingLastPathComponent
        let parent = (dir as NSString).deletingLastPathComponent
        func files(in d: String, depth: Int) -> [String] {
            guard let names = try? FileManager.default.contentsOfDirectory(atPath: d) else { return [] }
            var out: [String] = []
            for n in names.sorted() where !n.hasPrefix(".") || n.hasSuffix(".plist") || n.hasSuffix(".json") {
                let p = (d as NSString).appendingPathComponent(n)
                var isDir: ObjCBool = false
                guard FileManager.default.fileExists(atPath: p, isDirectory: &isDir) else { continue }
                if isDir.boolValue { if depth > 0 { out += files(in: p, depth: depth - 1) }; continue }
                if audioExts.contains((n as NSString).pathExtension.lowercased()) { continue }
                out.append(p)
            }
            return out
        }
        // own folder: any record counts (a file there is about this recording); prefer one that names it
        let own = files(in: dir, depth: 2)
        if own.isEmpty, !FileManager.default.isReadableFile(atPath: dir) {
            diag.files.append(FileDiag(name: (dir as NSString).lastPathComponent + "/", keys: [], note: "文件夹不可读（无权限）"))
        }
        for p in own.prefix(40) {
            let rel = String(p.dropFirst(dir.count + 1))
            guard FileManager.default.isReadableFile(atPath: p) else { diag.files.append(FileDiag(name: rel, keys: [], note: "不可读（无权限）")); continue }
            guard let o = parse(p) else { diag.files.append(FileDiag(name: rel, keys: [], note: "不是 plist / JSON")); continue }
            var keys: [String] = []
            let recs = records(o, keys: &keys)
            diag.files.append(FileDiag(name: rel, keys: keys, note: "plist/JSON"))
            let sorted = recs.filter { $0.hasContact }.sorted { a, b in
                (a.mentions(rid) ? 1 : 0, a.names.map { $0.1 }.max() ?? 0) > (b.mentions(rid) ? 1 : 0, b.names.map { $0.1 }.max() ?? 0)
            }
            for r in sorted { found.take(r, from: rel) }
            if found.direction.isEmpty, let r = recs.first(where: { !$0.direction.isEmpty }) { found.direction = r.direction }
            if found.app.isEmpty, let r = recs.first(where: { !$0.app.isEmpty }) { found.app = r.app }
        }
        // the level above: only records that name this recording (or are within 90 s of it)
        if found.name.isEmpty {
            for p in files(in: parent, depth: 0).prefix(20) {
                let rel = "../" + (p as NSString).lastPathComponent
                guard let o = parse(p) else { diag.files.append(FileDiag(name: rel, keys: [], note: "不是 plist / JSON 或不可读")); continue }
                var keys: [String] = []
                let recs = records(o, keys: &keys)
                diag.files.append(FileDiag(name: rel, keys: Array(keys.prefix(80)), note: "上一级"))
                if let r = pick(recs, rid: rid, start: start) { found.take(r, from: rel) }
            }
        }
        return found
    }

    /// the record naming the recording id, else the one closest in time (within 90 s)
    static func pick(_ recs: [Record], rid: String, start: Double) -> Record? {
        let cands = recs.filter { $0.hasContact }
        if let r = cands.first(where: { $0.mentions(rid) }) { return r }
        guard start > 0 else { return nil }
        return cands.compactMap { r in r.near(start).map { (r, $0) } }.min { $0.1 < $1.1 }?.0
    }

    // ------------------------------------------------------------------------------------------- TrollRecorder's data
    static let dataRoots = ["/var/mobile/Library/Preferences/wiki.qaq.trapp", "/var/mobile/Media/TrollRecorder",
                            "/var/mobile/Media/DCIM/TrollRecorder"]
    static let skipDir = try! NSRegularExpression(pattern: "^(\\d{4}-\\d{2}-\\d{2}|\\d{4}-\\d{2}|\\d{6,}|recordings?|caches?|tmp|temp|\\.trash.*|回收站)$", options: [.caseInsensitive])
    /// *.sqlite / *.db / *.plist / *.json under the data roots (recording folders skipped), read-only
    static func dataFiles(extra: [String]) -> [String] {
        var out: [String] = []
        func go(_ d: String, _ depth: Int) {
            guard depth <= 3, out.count < 60, let names = try? FileManager.default.contentsOfDirectory(atPath: d) else { return }
            for n in names.sorted() {
                let p = (d as NSString).appendingPathComponent(n)
                var isDir: ObjCBool = false
                guard FileManager.default.fileExists(atPath: p, isDirectory: &isDir) else { continue }
                if isDir.boolValue {
                    if CallRecorder.match(skipDir, n) { continue }
                    go(p, depth + 1); continue
                }
                let e = (n as NSString).pathExtension.lowercased()
                if ["sqlite", "sqlite3", "db", "plist", "json", "store", "realm"].contains(e) { out.append(p) }
            }
        }
        for r in dataRoots + extra { go(r, 0) }
        return out
    }

    /// one database snapshot: copy (+ -wal / -shm) to aiw's tmp, open read-only, every table with contact columns
    struct DBTable { let name: String; let cols: [String]; var rows: [Record] }
    static func readDB(_ path: String, diag: inout [DBDiag]) -> [DBTable] {
        let fm = FileManager.default
        let short = path.replacingOccurrences(of: "/var/mobile/Library/Preferences/", with: "…/")
        guard fm.isReadableFile(atPath: path) else { diag.append(DBDiag(path: short, tables: [], note: "不可读（无权限）")); return [] }
        if let a = try? fm.attributesOfItem(atPath: path), let sz = (a[.size] as? NSNumber)?.int64Value, sz > maxDBBytes {
            diag.append(DBDiag(path: short, tables: [], note: "太大，跳过")); return []
        }
        let tmpDir = NSTemporaryDirectory() + "trmeta-\(UUID().uuidString)"
        try? fm.createDirectory(atPath: tmpDir, withIntermediateDirectories: true)
        defer { try? fm.removeItem(atPath: tmpDir) }
        let base = (path as NSString).lastPathComponent
        let dst = (tmpDir as NSString).appendingPathComponent(base)
        do { try fm.copyItem(atPath: path, toPath: dst) } catch {
            diag.append(DBDiag(path: short, tables: [], note: "复制失败")); return []
        }
        for sfx in ["-wal", "-shm"] where fm.fileExists(atPath: path + sfx) { try? fm.copyItem(atPath: path + sfx, toPath: dst + sfx) }
        var db: OpaquePointer?
        var rc = sqlite3_open_v2(dst, &db, SQLITE_OPEN_READONLY, nil)
        if rc != SQLITE_OK {
            if let d = db { sqlite3_close(d) }; db = nil
            rc = sqlite3_open_v2("file:" + dst + "?immutable=1", &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil)
        }
        guard rc == SQLITE_OK, let h = db else {
            if let d = db { sqlite3_close(d) }
            diag.append(DBDiag(path: short, tables: [], note: "不是 SQLite 或打不开")); return []
        }
        defer { sqlite3_close(h) }
        func query(_ sql: String, limit: Int = 4000, _ row: (OpaquePointer) -> Void) {
            var st: OpaquePointer?
            guard sqlite3_prepare_v2(h, sql, -1, &st, nil) == SQLITE_OK, let s = st else { return }
            defer { sqlite3_finalize(s) }
            var n = 0
            while n < limit && sqlite3_step(s) == SQLITE_ROW { row(s); n += 1 }
        }
        func text(_ s: OpaquePointer, _ i: Int32) -> String { sqlite3_column_text(s, i).map { String(cString: $0) } ?? "" }
        var names: [String] = []
        query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'") { names.append(text($0, 0)) }
        var tables: [DBTable] = []
        var shown: [String] = []
        for t in names.prefix(60) {
            var cols: [String] = []
            query("PRAGMA table_info(\"\(t.replacingOccurrences(of: "\"", with: "\"\""))\")") { cols.append(text($0, 1)) }
            shown.append("\(t)(\(cols.prefix(24).joined(separator: ",")))")
            tables.append(DBTable(name: t, cols: cols, rows: []))
        }
        diag.append(DBDiag(path: short, tables: shown, note: "SQLite，\(names.count) 张表"))
        // rows of the tables that hold contact columns, or relate to one (Core Data Z<ENTITY> columns)
        let tableSet = Set(names.map { $0.uppercased() })
        for i in tables.indices {
            let cols = tables[i].cols
            let contactish = cols.contains { c in
                switch classify(c) { case .some(.name(_)), .some(.number): return true; default: return false }
            }
            let related = cols.contains { tableSet.contains($0.uppercased()) && $0.uppercased() != tables[i].name.uppercased() }
            guard contactish || related else { continue }
            var rows: [Record] = []
            let q = "SELECT * FROM \"\(tables[i].name.replacingOccurrences(of: "\"", with: "\"\""))\""
            query(q) { s in
                var r = Record()
                for (ci, c) in cols.enumerated() {
                    let idx = Int32(ci)
                    switch sqlite3_column_type(s, idx) {
                    case SQLITE_INTEGER, SQLITE_FLOAT:
                        let v = sqlite3_column_double(s, idx)
                        r.add(c, NSNumber(value: v))
                        // keep the raw value for relationship columns / Z_PK
                        if v.isFinite, abs(v) < 9e15, tableSet.contains(c.uppercased()) || c.uppercased() == "Z_PK" || c.lowercased() == "id" {
                            r.strings.append("\(c.uppercased())=\(Int64(v))")
                        }
                    case SQLITE_TEXT:
                        let v = text(s, idx)
                        if !v.isEmpty { r.add(c, v) }
                    default: break
                    }
                }
                rows.append(r)
            }
            tables[i].rows = rows
        }
        // follow Core Data relationships one step: a row's ZCONTACT=5 takes the contact fields of ZCONTACT's Z_PK=5
        var byPk: [String: [String: Record]] = [:]
        for t in tables where !t.rows.isEmpty {
            var m: [String: Record] = [:]
            for r in t.rows where r.hasContact {
                if let pk = r.strings.first(where: { $0.hasPrefix("Z_PK=") || $0.hasPrefix("ID=") }) { m[String(pk.split(separator: "=").last ?? "")] = r }
            }
            if !m.isEmpty { byPk[t.name.uppercased()] = m }
        }
        for i in tables.indices {
            for j in tables[i].rows.indices {
                let r = tables[i].rows[j]
                for s in r.strings {
                    let parts = s.split(separator: "=", maxSplits: 1).map(String.init)
                    guard parts.count == 2, parts[0] != "Z_PK", parts[0] != "ID", let other = byPk[parts[0]]?[parts[1]] else { continue }
                    if tables[i].rows[j].names.isEmpty { tables[i].rows[j].names = other.names }
                    if tables[i].rows[j].numbers.isEmpty { tables[i].rows[j].numbers = other.numbers }
                }
            }
        }
        return tables.filter { !$0.rows.isEmpty }
    }

    /// everything readable in TrollRecorder's data (databases + plists outside the recording folders), cached 60 s
    struct Snapshot { var at: Date; var sources: [(String, [Record])]; var dbs: [DBDiag] }
    private static var cache: Snapshot?
    private static let lock = NSLock()
    static func snapshot(extra: [String], fresh: Bool = false) -> Snapshot {
        lock.lock(); defer { lock.unlock() }
        if !fresh, let c = cache, Date().timeIntervalSince(c.at) < 60 { return c }
        var dbs: [DBDiag] = []
        var sources: [(String, [Record])] = []
        for p in dataFiles(extra: extra) {
            let e = (p as NSString).pathExtension.lowercased()
            let short = (p as NSString).lastPathComponent
            if ["plist", "json"].contains(e) {
                guard let o = parse(p) else { continue }
                var keys: [String] = []
                let recs = records(o, keys: &keys).filter { $0.hasContact }
                if !recs.isEmpty { sources.append((short, recs)) }
                dbs.append(DBDiag(path: short, tables: Array(keys.prefix(40)), note: "plist/JSON，\(recs.count) 条含联系人字段"))
            } else {
                for t in readDB(p, diag: &dbs) {
                    let rows = t.rows.filter { $0.hasContact }
                    if !rows.isEmpty { sources.append(("\(short):\(t.name)", rows)) }
                }
            }
        }
        let s = Snapshot(at: Date(), sources: sources, dbs: dbs)
        cache = s
        return s
    }

    /// the data-root lookup for one recording (id / path / time)
    static func dataLookup(rid: String, path: String, start: Double, snap: Snapshot) -> (Found, String)? {
        var best: (Record, String, Double)?
        for (src, recs) in snap.sources {
            for r in recs {
                if r.mentions(rid) || (!path.isEmpty && r.strings.contains(where: { $0.hasSuffix(path) || path.hasSuffix($0) && $0.count > 12 })) {
                    var f = Found(); f.take(r, from: src); return (f, src)
                }
                if start > 0, let d = r.near(start), d < (best?.2 ?? .infinity) { best = (r, src, d) }
            }
        }
        if let b = best { var f = Found(); f.take(b.0, from: b.1); return (f, b.1) }
        return nil
    }

    // ------------------------------------------------------------------------------------------- address book
    /// only when aiw already has Contacts access (never asks from the background)
    static var contactsAllowed: Bool {
        let st = CNContactStore.authorizationStatus(for: .contacts)
        if #available(iOS 18.0, *) { if st == .limited { return true } }
        return st == .authorized
    }
    static func contactName(for number: String) -> String? {
        guard contactsAllowed, !number.isEmpty, !number.contains("@") else { return nil }
        let store = CNContactStore()
        let keys: [CNKeyDescriptor] = [CNContactFormatter.descriptorForRequiredKeys(for: .fullName), CNContactNicknameKey as CNKeyDescriptor,
                    CNContactOrganizationNameKey as CNKeyDescriptor]
        var variants = [number]
        let digits = number.filter { $0.isNumber }
        if digits.hasPrefix("86") && digits.count == 13 { variants.append(String(digits.dropFirst(2))) }
        else if digits.count == 11 && digits.hasPrefix("1") { variants.append("+86" + digits) }
        for v in variants {
            let pred = CNContact.predicateForContacts(matching: CNPhoneNumber(stringValue: v))
            if let c = (try? store.unifiedContacts(matching: pred, keysToFetch: keys))?.first {
                let n = CNContactFormatter.string(from: c, style: .fullName) ?? ""
                let name = !n.isEmpty ? n : !c.nickname.isEmpty ? c.nickname : c.organizationName
                if !name.isEmpty { return name }
            }
        }
        return nil
    }
}
