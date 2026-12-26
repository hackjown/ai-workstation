import AppKit
import Foundation

/// v4.0.48 the Mac side of the device bridge (services/api/aiw_api/device_bridge.py), the same protocol the iPhone app speaks:
///   WS /ws/device?token=…  hello{device_id, platform:"mac", name, capabilities:["mac.control"], features}
///   srv call{id, tool, args, expires_at} -> result{id, ok, result|error};  srv cancel -> drop the running action
///   app status{features} when Stop / permissions change;  ping / pong
final class Bridge: NSObject, ObservableObject {
    static let shared = Bridge()

    @Published var online = false
    @Published var lastError = ""
    @Published var lastCall = ""
    @Published var running = 0

    private var task: URLSessionWebSocketTask?
    private var alive = false
    private var backoff: Double = 2
    private var pingTimer: Timer?
    private var jobs: [String: Task<Void, Never>] = [:]
    private var intents: [String: String] = [:]
    private let jobsLock = NSLock()

    func start() {
        guard !alive, Config.shared.configured else { return }
        alive = true
        backoff = 2
        connect()
        Task { await Safety.shared.refresh() }
    }

    func stop() {
        cancelAll()
        alive = false
        pingTimer?.invalidate(); pingTimer = nil
        task?.cancel(with: .goingAway, reason: nil); task = nil
        DispatchQueue.main.async { self.online = false }
    }

    func restart() { stop(); start() }

    static func isLAN(_ server: String) -> Bool {
        guard let h = URLComponents(string: server)?.host else { return false }
        return h.hasPrefix("192.168.") || h.hasPrefix("10.") || h.hasPrefix("172.") || h.hasSuffix(".local")
    }

    private func connect() {
        guard alive, let u = Config.shared.wsURL("/ws/device") else {
            if alive { AppLog.write("bridge: server address is not a valid URL: \(Config.shared.server)") }
            return
        }
        AppLog.write("bridge: connecting to \(Config.shared.server)/ws/device (device \(Config.shared.deviceId))")
        let t = URLSession.shared.webSocketTask(with: u)
        task = t
        t.resume()
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in   // v4.0.63: a silent hang shows too
            guard let self = self, self.alive, self.task === t, !self.online, self.lastError.isEmpty else { return }
            self.lastError = "10 秒没有回应（地址、端口或本地网络权限）"
            AppLog.write("bridge: no welcome after 10s")
        }
        sendHello()
        receive(t)
        DispatchQueue.main.async {
            self.pingTimer?.invalidate()
            let timer = Timer(timeInterval: 25, repeats: true) { [weak self] _ in self?.send(["type": "ping"]) }
            RunLoop.main.add(timer, forMode: .common)
            self.pingTimer = timer
        }
    }

    var features: JSON {
        let v = ProcessInfo.processInfo.operatingSystemVersion
        return ["macos": "\(v.majorVersion).\(v.minorVersion).\(v.patchVersion)", "version": Config.version,
                "permissions": ["accessibility": MacControl.accessibilityOK, "screen": MacControl.screenOK],
                "stopped": MacControl.shared.stopped, "arch": Self.arch, "screen_guide": true, "screen_annotate": true,
                // v4.0.58: the SkyLight mode (auto / all / off) and whether tree replies carry `seq`
                "skylight": SkyLight.available ? MacControl.shared.skylightMode : "unavailable", "seq": true,
                // v4.0.59: Chrome 直连 (CDP): the switch and each installed Chromium browser's state; mac_click text,
                // mac_open background
                "cdp": Cdp.shared.features(), "click_text": true, "open_background": true]
    }
    static var arch: String {
        #if arch(arm64)
        return "arm64"
        #else
        return "x86_64"
        #endif
    }

    private func sendHello() {
        send(["type": "hello", "device_id": Config.shared.deviceId, "platform": "mac",
              "name": Host.current().localizedName ?? "Mac", "capabilities": ["mac.control"], "features": features])
    }

    /// Stop pressed / permissions changed: the server's 设置 › Mac 控制 shows it
    func sendStatus() { send(["type": "status", "features": features]) }

    private func send(_ obj: JSON) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        task?.send(.string(s)) { _ in }
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] res in
            guard let self = self, t === self.task else { return }
            switch res {
            case .success(let m):
                var data: Data?
                if case .string(let s) = m { data = s.data(using: .utf8) }
                if case .data(let d) = m { data = d }
                if let d = data, let o = try? JSONSerialization.jsonObject(with: d) as? JSON { self.handle(o) }
                self.receive(t)
            case .failure(let e):
                self.cancelAll()
                let ns = e as NSError
                AppLog.write("bridge: disconnected/failed: \(ns.domain) \(ns.code) \(e.localizedDescription); retry in \(Int(self.backoff))s")
                DispatchQueue.main.async { self.online = false; self.lastError = "\(e.localizedDescription)（\(ns.code)）" }
                let wait = self.backoff
                self.backoff = min(self.backoff * 2, 60)
                DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in self?.connect() }
            }
        }
    }

    private func handle(_ m: JSON) {
        switch m["type"] as? String {
        case "welcome":
            if backoff != 2 || !online { AppLog.write("bridge: connected (welcome)") }
            backoff = 2
            DispatchQueue.main.async { self.online = true; self.lastError = "" }
        case "guide":
            DispatchQueue.main.async { GuidePanel.show(m) }
        case "guide_clear":
            DispatchQueue.main.async { GuidePanel.clear(m.s("id")) }
        case "annotate":
            DispatchQueue.main.async { GuidePanel.annotate(m) }
        case "annotate_clear":
            DispatchQueue.main.async { GuidePanel.clearAnnotations() }
        case "cancel":
            if let intent = m["intent"] as? String {
                jobsLock.lock()
                let pending = jobs.filter { intents[$0.key] == intent }
                jobsLock.unlock()
                for job in pending.values { job.cancel() }
            } else { cancelAll() }
        case "call":
            guard let id = m["id"] as? String, let tool = m["tool"] as? String else { return }
            if let exp = m.d("expires_at"), exp > 0, exp < Date().timeIntervalSince1970 { return }
            var payload = m["args"] as? JSON ?? [:]
            let live = m["live"] as? JSON ?? [:]
            payload["_live"] = live
            let args = payload
            DispatchQueue.main.async { self.lastCall = tool; self.running += 1 }
            jobsLock.lock()
            let job = Task { [weak self] in
                guard let self = self else { return }
                defer { self.finish(id) }
                if let why = Safety.shared.precheck(tool, args) {
                    self.send(["type": "result", "id": id, "ok": false, "error": why]); return
                }
                do {
                    let r = try await MacControl.shared.run(tool, args)
                    if Task.isCancelled {
                        self.send(["type": "result", "id": id, "ok": false, "error": "已按用户要求停止"]); return
                    }
                    if let why = Safety.shared.refusal(tool: tool, result: r) {
                        self.send(["type": "result", "id": id, "ok": false, "error": why]); return
                    }
                    self.send(["type": "result", "id": id, "ok": true, "result": r])
                } catch {
                    self.send(["type": "result", "id": id, "ok": false, "error": error.localizedDescription])
                }
            }
            jobs[id] = job; intents[id] = live["intent"] as? String; jobsLock.unlock()
        default:
            break
        }
    }

    private func finish(_ id: String) {
        jobsLock.lock(); jobs[id] = nil; intents[id] = nil; jobsLock.unlock()
        DispatchQueue.main.async { self.running = max(0, self.running - 1) }
    }

    /// the menu's Stop and the server's cancel (barge-in 「停」): every running action ends now
    func cancelAll() {
        MacControl.shared.cancel()
        jobsLock.lock(); let all = jobs.values; jobsLock.unlock()
        for j in all { j.cancel() }
    }
}
