import Foundation
import SQLite3

/// v4.0.94 微信加密备份 · 手机本地清单（SQLite，在 aiw 自己的 Application Support/wxbackup/ 里，不在微信容器里）。
///
///   files    每个源文件当前的状态（大小、mtime、数据库还记 -wal 的大小/mtime），用来判断「已传未变跳过」
///   blobs    每个已上传的加密文件（115 上的 blob 名、密文 SHA1/大小、pick_code、file_id、明文 SHA1、版本）——清单的来源
///   pending  这一轮要传的文件（扫描时写入，传完一条删一条；被杀/断网后下次接着传）
///   inflight 正在传的那一个文件：临时密文路径、OSS 目标、uploadId、已传分片 —— 分片级断点
final class WxBackupStore {
    private var db: OpaquePointer?
    private let lock = NSRecursiveLock()
    private static let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

    init(path: String) {
        if sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX, nil) != SQLITE_OK {
            db = nil
            return
        }
        exec("PRAGMA journal_mode=WAL")
        exec("""
        CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, kind TEXT, size INTEGER, mtime REAL, wal_size INTEGER,
          wal_mtime REAL, blob TEXT, version TEXT, uploaded_at REAL);
        CREATE TABLE IF NOT EXISTS blobs (blob TEXT PRIMARY KEY, path TEXT, kind TEXT, version TEXT, size INTEGER, mtime REAL,
          plain_sha1 TEXT, cipher_sha1 TEXT, cipher_size INTEGER, pick_code TEXT, file_id TEXT, method TEXT,
          uploaded_at REAL, deleted INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ix_blobs_path ON blobs(path);
        CREATE TABLE IF NOT EXISTS pending (path TEXT PRIMARY KEY, kind TEXT, size INTEGER, mtime REAL, wal_size INTEGER,
          wal_mtime REAL, prio INTEGER);
        CREATE TABLE IF NOT EXISTS inflight (id INTEGER PRIMARY KEY CHECK (id = 1), json TEXT);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """)
    }
    deinit { if let db = db { sqlite3_close(db) } }
    var ok: Bool { db != nil }

    @discardableResult
    func exec(_ sql: String) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return sqlite3_exec(db, sql, nil, nil, nil) == SQLITE_OK
    }

    @discardableResult
    func run(_ sql: String, _ args: [Any?] = []) -> Bool {
        lock.lock(); defer { lock.unlock() }
        var st: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &st, nil) == SQLITE_OK, let s = st else { return false }
        defer { sqlite3_finalize(s) }
        bind(s, args)
        let rc = sqlite3_step(s)
        return rc == SQLITE_DONE || rc == SQLITE_ROW
    }

    func rows(_ sql: String, _ args: [Any?] = []) -> [[String: Any]] {
        lock.lock(); defer { lock.unlock() }
        var st: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &st, nil) == SQLITE_OK, let s = st else { return [] }
        defer { sqlite3_finalize(s) }
        bind(s, args)
        var out: [[String: Any]] = []
        while sqlite3_step(s) == SQLITE_ROW {
            var r: [String: Any] = [:]
            for i in 0..<sqlite3_column_count(s) {
                let name = String(cString: sqlite3_column_name(s, i))
                switch sqlite3_column_type(s, i) {
                case SQLITE_INTEGER: r[name] = sqlite3_column_int64(s, i)
                case SQLITE_FLOAT: r[name] = sqlite3_column_double(s, i)
                case SQLITE_TEXT: r[name] = String(cString: sqlite3_column_text(s, i))
                default: break
                }
            }
            out.append(r)
        }
        return out
    }

    private func bind(_ s: OpaquePointer, _ args: [Any?]) {
        for (i, a) in args.enumerated() {
            let idx = Int32(i + 1)
            switch a {
            case nil: sqlite3_bind_null(s, idx)
            case let v as Int: sqlite3_bind_int64(s, idx, Int64(v))
            case let v as Int64: sqlite3_bind_int64(s, idx, v)
            case let v as Double: sqlite3_bind_double(s, idx, v)
            case let v as Bool: sqlite3_bind_int64(s, idx, v ? 1 : 0)
            case let v as String: sqlite3_bind_text(s, idx, v, -1, WxBackupStore.transient)
            default: sqlite3_bind_text(s, idx, "\(a!)", -1, WxBackupStore.transient)
            }
        }
    }

    // ------------------------------------------------------------ helpers
    func meta(_ k: String) -> String? { rows("SELECT v FROM meta WHERE k=?", [k]).first?["v"] as? String }
    func setMeta(_ k: String, _ v: String) { run("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", [k, v]) }

    func file(_ path: String) -> [String: Any]? { rows("SELECT * FROM files WHERE path=?", [path]).first }

    func inflight() -> [String: Any]? {
        guard let s = rows("SELECT json FROM inflight WHERE id=1").first?["json"] as? String,
              let d = s.data(using: .utf8), let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return nil }
        return o
    }
    func setInflight(_ o: [String: Any]?) {
        guard let o = o, let d = try? JSONSerialization.data(withJSONObject: o), let s = String(data: d, encoding: .utf8) else {
            run("DELETE FROM inflight"); return
        }
        run("INSERT OR REPLACE INTO inflight (id, json) VALUES (1, ?)", [s])
    }

    func count(_ sql: String, _ args: [Any?] = []) -> Int64 {
        (rows(sql, args).first?.values.first as? Int64) ?? 0
    }
}
