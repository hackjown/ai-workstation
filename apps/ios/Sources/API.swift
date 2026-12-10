import Foundation
import SwiftUI

typealias JSON = [String: Any]

extension Dictionary where Key == String, Value == Any {
    func s(_ k: String) -> String {
        guard let v = self[k], !(v is NSNull) else { return "" }
        return (v as? String) ?? "\(v)"
    }
    func d(_ k: String) -> Double { (self[k] as? Double) ?? Double(self[k] as? Int ?? 0) }
    func o(_ k: String) -> JSON { (self[k] as? JSON) ?? [:] }
    func a(_ k: String) -> [JSON] { (self[k] as? [JSON]) ?? [] }
    func b(_ k: String) -> Bool { (self[k] as? Bool) ?? ((self[k] as? Int) ?? 0 != 0) }
}

let amber = Color(red: 0xC8 / 255, green: 0x76 / 255, blue: 0x18 / 255)

struct APIError: LocalizedError { let message: String; var errorDescription: String? { message } }

/// Server address + admin token, kept on the phone. Every call is plain JSON over HTTP(S).
final class API: ObservableObject {
    static let shared = API()
    @Published var server: String = UserDefaults.standard.string(forKey: "server") ?? ""
    @Published var token: String = UserDefaults.standard.string(forKey: "token") ?? ""
    @Published var machine: String = UserDefaults.standard.string(forKey: "machine") ?? "ai-linux-001"
    var configured: Bool { !server.isEmpty && !token.isEmpty }

    func save(server: String, token: String) {
        var s = server.trimmingCharacters(in: .whitespacesAndNewlines)
        if !s.isEmpty && !s.contains("://") { s = "http://" + s }
        while s.hasSuffix("/") { s.removeLast() }
        self.server = s; self.token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        UserDefaults.standard.set(self.server, forKey: "server")
        UserDefaults.standard.set(self.token, forKey: "token")
    }
    func setMachine(_ m: String) { machine = m; UserDefaults.standard.set(m, forKey: "machine") }
    /// v4.0.8/4.0.10 「我的 iPhone」: where NEW tasks go — "auto" = detect by keywords (iPhone vs computer),
    /// "" = always the computer above (`machine`), "iphone:<device_id>" = always this phone through iPhone 界面控制.
    @Published var target: String = UserDefaults.standard.object(forKey: "task_target") as? String ?? "auto"
    func setTarget(_ t: String) { target = t; UserDefaults.standard.set(t, forKey: "task_target") }
    var taskMachine: String {
        if target.hasPrefix("iphone:") { return target }
        if target == "auto" { return "auto:\(machine)" }
        return machine
    }
    /// v4.0.21: the server used another computer because the picked one is offline or gone (machine_fallback
    /// {to, to_id, text}): follow it, so the next message doesn't carry the dead id again. A phone target is kept.
    func adoptFallback(_ fb: JSON) {
        var to = fb.s("to_id").isEmpty ? fb.s("to") : fb.s("to_id")
        if to.hasPrefix("auto:") { to = String(to.dropFirst(5)) }
        guard !to.isEmpty, !API.isPhoneTarget(to), !target.hasPrefix("iphone:") else { return }
        if Thread.isMainThread { if machine != to { setMachine(to) } }
        else { DispatchQueue.main.async { if self.machine != to { self.setMachine(to) } } }
    }
    /// v4.0.21: an older server answers 404 "machine not found" for a stale computer id: switch to its default
    /// (else first) computer, or to none so the server picks its own, and let the caller retry once.
    func resetStaleMachine() async {
        let ms = (try? await list("/api/machines")) ?? []
        let pick = (ms.first { $0.b("is_default") } ?? ms.first)?.s("id") ?? ""
        await MainActor.run { self.setMachine(pick) }
    }
    static func isStaleMachine(_ e: Error) -> Bool { (e as? APIError)?.message == "machine not found" }
    /// POST /api/tasks with the picked computer; follows a server-side fallback, and retries once after an old
    /// server's 404 "machine not found".
    func postTask(_ body: JSON) async throws -> JSON {
        var b = body
        do {
            let r = try await obj("POST", "/api/tasks", b)
            let fb = r.o("machine_fallback")
            if !fb.isEmpty { adoptFallback(fb) }
            return r
        } catch let e where API.isStaleMachine(e) {
            await resetStaleMachine()
            b["machine_id"] = taskMachine
            return try await obj("POST", "/api/tasks", b)
        }
    }
    static func isPhoneTarget(_ id: String) -> Bool { id.hasPrefix("iphone:") && id.count > 7 }
    static func isAutoTarget(_ id: String) -> Bool { id == "auto" || id.hasPrefix("auto:") }
    func signOut() { save(server: server, token: "") }

    func url(_ path: String, query: [URLQueryItem] = []) -> URL? {
        guard var c = URLComponents(string: server + path) else { return nil }
        if !query.isEmpty { let old = c.queryItems ?? []; c.queryItems = old + query }
        return c.url
    }
    func artifactURL(_ path: String, download: Bool = true) -> URL? {
        url("/api/artifacts", query: [URLQueryItem(name: "path", value: path), URLQueryItem(name: "download", value: download ? "true" : "false"),
                                       URLQueryItem(name: "token", value: token)])
    }
    func wsURL(_ path: String) -> URL? {
        let base = server.replacingOccurrences(of: "https://", with: "wss://").replacingOccurrences(of: "http://", with: "ws://")
        var c = URLComponents(string: base + path)
        var items = c?.queryItems ?? []
        items.append(URLQueryItem(name: "token", value: token))
        c?.queryItems = items
        return c?.url
    }

    @discardableResult
    func call(_ method: String, _ path: String, _ body: Any? = nil, timeout: TimeInterval = 30) async throws -> Any {
        guard let u = url(path) else { throw APIError(message: "服务器地址不对") }
        var r = URLRequest(url: u, timeoutInterval: timeout)
        r.httpMethod = method
        r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let body = body {
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
            r.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, resp) = try await URLSession.shared.data(for: r)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])) ?? [:]
        if code == 401 { throw APIError(message: "令牌不对或已失效") }
        if code >= 400 {
            let detail = (obj as? JSON)?.s("detail") ?? ""
            throw APIError(message: detail.isEmpty ? "请求失败（\(code)）" : detail)
        }
        return obj
    }
    /// POST a JSON body with upload progress (0…1) reported on the main thread; used for /api/uploads.
    func postWithProgress(_ path: String, _ body: JSON, timeout: TimeInterval = 900, progress: @escaping (Double) -> Void) async throws -> JSON {
        guard let u = url(path) else { throw APIError(message: "服务器地址不对") }
        var r = URLRequest(url: u, timeoutInterval: timeout)
        r.httpMethod = "POST"
        r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let payload = try JSONSerialization.data(withJSONObject: body)
        let (data, resp) = try await URLSession.shared.upload(for: r, from: payload, delegate: UploadProgress(progress))
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])) ?? [:]
        if code == 401 { throw APIError(message: "令牌不对或已失效") }
        if code == 413 { throw APIError(message: "文件太大（服务器上限 100MB）") }
        if code >= 400 {
            let detail = (obj as? JSON)?.s("detail") ?? ""
            throw APIError(message: detail.isEmpty ? "请求失败（\(code)）" : detail)
        }
        return (obj as? JSON) ?? [:]
    }
    /// v2 (3.5): a photo / video / file as the request body (POST /api/uploads/raw), streamed from disk with progress.
    func postFile(_ path: String, file: URL, contentType: String = "application/octet-stream", timeout: TimeInterval = 1800,
                  progress: @escaping (Double) -> Void) async throws -> JSON {
        guard let u = url(path) else { throw APIError(message: "服务器地址不对") }
        var r = URLRequest(url: u, timeoutInterval: timeout)
        r.httpMethod = "POST"
        r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        r.setValue(contentType, forHTTPHeaderField: "Content-Type")
        let (data, resp) = try await URLSession.shared.upload(for: r, fromFile: file, delegate: UploadProgress(progress))
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])) ?? [:]
        if code == 401 { throw APIError(message: "令牌不对或已失效") }
        if code == 404 { throw APIError(message: "服务器版本太旧，不支持大文件上传：请先更新服务器") }
        if code >= 400 {
            let detail = (obj as? JSON)?.s("detail") ?? ""
            throw APIError(message: code == 413 ? "文件太大（\(detail)）" : detail.isEmpty ? "上传失败（\(code)）" : detail)
        }
        return (obj as? JSON) ?? [:]
    }
    func list(_ path: String) async throws -> [JSON] { (try await call("GET", path) as? [JSON]) ?? [] }
    func obj(_ method: String, _ path: String, _ body: Any? = nil, timeout: TimeInterval = 30) async throws -> JSON {
        (try await call(method, path, body, timeout: timeout) as? JSON) ?? [:]
    }
}

final class UploadProgress: NSObject, URLSessionTaskDelegate {
    let report: (Double) -> Void
    init(_ report: @escaping (Double) -> Void) { self.report = report }
    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        guard totalBytesExpectedToSend > 0 else { return }
        let f = min(1, Double(totalBytesSent) / Double(totalBytesExpectedToSend))
        DispatchQueue.main.async { self.report(f) }
    }
}

/// A websocket that reconnects, sends periodic keepalive pings, and hands each JSON message to `onMessage` on the main thread.
final class Socket {
    private var task: URLSessionWebSocketTask?
    private var alive = false
    private var gen = 0
    private var pingTimer: Timer?
    private var inBackground = false
    private let urlProvider: () -> URL?
    var onMessage: (JSON) -> Void = { _ in }
    var onStateChange: (Bool) -> Void = { _ in }
    init(_ url: URL) { self.urlProvider = { url } }
    init(urlProvider: @escaping () -> URL?) { self.urlProvider = urlProvider }

    func start() {
        alive = true
        connect()
    }

    func stop() {
        alive = false
        gen += 1
        DispatchQueue.main.async {
            self.pingTimer?.invalidate()
            self.pingTimer = nil
            self.onStateChange(false)
        }
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
    }

    func reconnectIfNeeded() {
        guard alive else { return }
        if let t = task, t.state == .running {
            t.sendPing { [weak self] err in
                if err != nil {
                    DispatchQueue.main.async { self?.connect() }
                }
            }
            return
        }
        connect()
    }

    func send(_ obj: JSON) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        task?.send(.string(s)) { _ in }
    }

    func setBackground(_ bg: Bool) {
        DispatchQueue.main.async {
            guard self.inBackground != bg else { return }
            self.inBackground = bg
            if self.alive && self.task != nil {
                self.schedulePingTimer(gen: self.gen)
            }
        }
    }

    private func schedulePingTimer(gen myGen: Int) {
        self.pingTimer?.invalidate()
        // v4.0.31: coalesce background radio wakeups (55s + 12s tolerance, single WS ping frame; no redundant JSON ping)
        let interval: TimeInterval = self.inBackground ? 55 : 25
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in
            guard let self = self, self.alive, self.gen == myGen, let cur = self.task else { return }
            cur.sendPing { [weak self] err in
                if err != nil {
                    DispatchQueue.main.async {
                        guard let self = self, self.alive, self.gen == myGen else { return }
                        self.onStateChange(false)
                        self.connect()
                    }
                }
            }
        }
        t.tolerance = self.inBackground ? 12 : 5
        RunLoop.main.add(t, forMode: .common)
        self.pingTimer = t
    }

    private func connect() {
        guard alive, let url = urlProvider() else { return }
        gen += 1
        let myGen = gen
        task?.cancel(with: .goingAway, reason: nil)
        let t = URLSession.shared.webSocketTask(with: url)
        task = t
        t.resume()
        DispatchQueue.main.async {
            self.onStateChange(true)
            self.schedulePingTimer(gen: myGen)
        }
        receive(t, gen: myGen)
    }

    private func receive(_ t: URLSessionWebSocketTask, gen myGen: Int) {
        t.receive { [weak self] res in
            guard let self = self, self.alive, self.gen == myGen else { return }
            switch res {
            case .success(let m):
                var data: Data?
                if case .string(let s) = m { data = s.data(using: .utf8) }
                if case .data(let d) = m { data = d }
                if let d = data, let o = try? JSONSerialization.jsonObject(with: d) as? JSON {
                    if o.s("kind") != "pong" {
                        DispatchQueue.main.async { self.onMessage(o) }
                    }
                }
                self.receive(t, gen: myGen)
            case .failure:
                DispatchQueue.main.async {
                    guard self.alive && self.gen == myGen else { return }
                    self.onStateChange(false)
                    DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
                        guard let self = self, self.alive, self.gen == myGen else { return }
                        self.connect()
                    }
                }
            }
        }
    }
}

func when(_ ts: Double) -> String {
    guard ts > 0 else { return "" }
    let d = Date(timeIntervalSince1970: ts)
    let f = DateFormatter(); f.locale = Locale(identifier: "zh_CN")
    f.dateFormat = Calendar.current.isDateInToday(d) ? "HH:mm" : "M/d HH:mm"
    return f.string(from: d)
}

let statusText: [String: String] = [
    "pending": "准备中", "running": "进行中", "paused": "已暂停", "takeover": "你在接管", "waiting_confirm": "等你确认",
    "waiting_input": "等你回答", "queued": "排队中", "interrupted": "已中断", "succeeded": "完成", "failed": "失败", "stopped": "已停止", "cancelled": "已删除"]
func isLive(_ s: String) -> Bool { ["pending", "running", "paused", "takeover", "waiting_confirm", "waiting_input", "queued"].contains(s) }
