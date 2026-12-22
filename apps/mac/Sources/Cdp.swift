import AppKit
import ApplicationServices
import Foundation

// v4.0.59 Chrome 直连（CDP 快速路线）. The approach (find the browser's DevTools port in its DevToolsActivePort file, talk
// Chrome DevTools Protocol over a loopback-only WebSocket, attach to the page with Target.attachToTarget {flatten: true},
// find elements by accessible name / text in the DOM, click their centre with Input.dispatchMouseEvent, insert text with
// Input.insertText, open sites in a background tab with Target.createTarget {background: true} and "lease" that tab) is
// ported from OpenSkydive v0.1.39-v0.1.41 (src/web-core/web-cdp.js, src/web-core/cdp-ws.js, src/executor/web-route.js,
// docs/browser-control.md), MIT License, Copyright (c) OpenSkydive contributors
// (https://github.com/Mars-CRM-Agent/OpenSkydive). The in-page FIND script below is adapted from their FIND.
//
// How a Chromium browser exposes CDP without a command-line flag (Chrome 136+ ignores --remote-debugging-port on the
// default profile): since Chrome 144 the user turns on chrome://inspect/#remote-debugging once; Chrome then listens on
// 127.0.0.1 and writes "<port>\n/devtools/browser/<id>" to <user data dir>/DevToolsActivePort. That server has NO HTTP
// /json endpoints (404) and refuses page sockets (403): only the browser socket works, and Chrome asks the user to
// "Allow" every new WebSocket connection. So, unlike OpenSkydive (which tries /json/list first), aiw connects straight to
// the browser socket named in the file, keeps ONE connection per browser (one Allow prompt, not one per action), never
// opens a second one while the first waits for Allow, waits 60 s after a refused / dropped connection before trying again
// on its own, and drops the connection after 30 idle minutes. A browser started with --remote-debugging-port and its own
// --user-data-dir can be named in the defaults key cdp_ports ("chrome=9222,edge=9333"); then /json/version gives the URL.
//
// Safety (on top of Safety.swift's app rules): every page is checked before any input (Safety.webRefusal: bank /
// payment / securities / crypto sites, payment screens, password managers and browser password / payment settings,
// extension pages); text never goes into password or card fields; the result carries only the page's origin + path.

/// One Chromium browser aiw knows how to reach.
struct CdpBrowserInfo {
    let id: String
    let name: String
    let bundle: String
    let dir: String        // under ~/Library/Application Support
    let scheme: String     // its internal pages: chrome://, edge://, brave://
}

enum CdpCatalog {
    static let all: [CdpBrowserInfo] = [
        CdpBrowserInfo(id: "chrome", name: "Google Chrome", bundle: "com.google.Chrome", dir: "Google/Chrome", scheme: "chrome"),
        CdpBrowserInfo(id: "chrome-beta", name: "Google Chrome Beta", bundle: "com.google.Chrome.beta", dir: "Google/Chrome Beta", scheme: "chrome"),
        CdpBrowserInfo(id: "chrome-dev", name: "Google Chrome Dev", bundle: "com.google.Chrome.dev", dir: "Google/Chrome Dev", scheme: "chrome"),
        CdpBrowserInfo(id: "chrome-canary", name: "Google Chrome Canary", bundle: "com.google.Chrome.canary", dir: "Google/Chrome Canary", scheme: "chrome"),
        CdpBrowserInfo(id: "edge", name: "Microsoft Edge", bundle: "com.microsoft.edgemac", dir: "Microsoft Edge", scheme: "edge"),
        CdpBrowserInfo(id: "brave", name: "Brave", bundle: "com.brave.Browser", dir: "BraveSoftware/Brave-Browser", scheme: "brave"),
        CdpBrowserInfo(id: "chromium", name: "Chromium", bundle: "org.chromium.Chromium", dir: "Chromium", scheme: "chrome"),
        CdpBrowserInfo(id: "vivaldi", name: "Vivaldi", bundle: "com.vivaldi.Vivaldi", dir: "Vivaldi", scheme: "vivaldi"),
        CdpBrowserInfo(id: "arc", name: "Arc", bundle: "company.thebrowser.Browser", dir: "Arc/User Data", scheme: "arc"),
        CdpBrowserInfo(id: "opera", name: "Opera", bundle: "com.operasoftware.Opera", dir: "com.operasoftware.Opera", scheme: "opera"),
    ]

    static func of(bundle: String) -> CdpBrowserInfo? {
        let b = bundle.lowercased()
        return b.isEmpty ? nil : all.first { $0.bundle.lowercased() == b }
    }

    static func of(app: NSRunningApplication?) -> CdpBrowserInfo? { of(bundle: app?.bundleIdentifier ?? "") }

    /// cdp_ports (defaults) or AIW_BROWSER_CDP (environment): "chrome=9222,edge=9333", for a browser started with
    /// --remote-debugging-port and a separate --user-data-dir (whose DevToolsActivePort aiw cannot know)
    static func manualPorts() -> [String: Int] {
        let raw = (UserDefaults.standard.string(forKey: "cdp_ports") ?? "") + "," + (ProcessInfo.processInfo.environment["AIW_BROWSER_CDP"] ?? "")
        var m: [String: Int] = [:]
        for part in raw.split(separator: ",") {
            let kv = part.split(separator: "=").map { $0.trimmingCharacters(in: .whitespaces) }
            if kv.count == 2, let p = Int(kv[1]), p > 0, p < 65536 { m[kv[0].lowercased()] = p }
        }
        return m
    }

    static func activeFile(_ b: CdpBrowserInfo) -> URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support")
            .appendingPathComponent(b.dir).appendingPathComponent("DevToolsActivePort")
    }

    /// (port, browser socket path) from DevToolsActivePort, or a manual port (path nil: ask /json/version)
    static func activePort(_ b: CdpBrowserInfo) -> (port: Int, path: String?)? {
        if let p = manualPorts()[b.id] { return (p, nil) }
        guard let s = try? String(contentsOf: activeFile(b), encoding: .utf8) else { return nil }
        let lines = s.split(whereSeparator: \.isNewline).map { String($0).trimmingCharacters(in: .whitespaces) }
        guard let first = lines.first, let port = Int(first), port > 0, port < 65536 else { return nil }
        let path = lines.count > 1 && lines[1].hasPrefix("/devtools/browser/") ? lines[1] : nil
        return (port, path)
    }

    static func installed() -> [CdpBrowserInfo] {
        all.filter { NSWorkspace.shared.urlForApplication(withBundleIdentifier: $0.bundle) != nil }
    }

    static func running(_ b: CdpBrowserInfo) -> NSRunningApplication? {
        NSRunningApplication.runningApplications(withBundleIdentifier: b.bundle).first
    }

    static func isLoopback(_ u: URL) -> Bool {
        let h = (u.host ?? "").lowercased()
        return h == "127.0.0.1" || h == "localhost" || h == "::1" || h == "[::1]"
    }
}

/// a callback that runs once (the first of a reply, a timeout or a close wins)
final class CdpOnce<T> {
    private let lock = NSLock()
    private var fired = false
    private let fn: (T) -> Void
    init(_ fn: @escaping (T) -> Void) { self.fn = fn }
    func fire(_ v: T) {
        lock.lock()
        if fired { lock.unlock(); return }
        fired = true
        lock.unlock()
        fn(v)
    }
}

/// A loopback-only CDP WebSocket (URLSessionWebSocketTask). "ready" = the first command answered, which on the
/// chrome://inspect server happens only after the user clicked Allow.
final class CdpSocket: NSObject, URLSessionWebSocketDelegate {
    let url: URL
    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private let lock = NSLock()
    private var nextId = 0
    private var waiters: [Int: (Result<JSON, Error>) -> Void] = [:]
    private var readyWaiters: [(Bool) -> Void] = []
    private(set) var ready = false
    private(set) var closed = false
    private(set) var closeReason = ""
    var lastUse = Date()
    var onClose: ((String) -> Void)?
    var onEvent: ((String, JSON) -> Void)?

    init(url: URL) {
        self.url = url
        super.init()
    }

    func start() {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]          // loopback: never through a proxy
        cfg.timeoutIntervalForRequest = 120          // the Allow prompt may take a while
        let s = URLSession(configuration: cfg, delegate: self, delegateQueue: nil)
        session = s
        let t = s.webSocketTask(with: url)
        t.maximumMessageSize = 32 << 20
        task = t
        t.resume()
        receive(t)
        Task { [weak self] in
            guard let self = self else { return }
            do {
                _ = try await self.call("Browser.getVersion", timeout: 120)
                self.lock.lock(); self.ready = true; let ws = self.readyWaiters; self.readyWaiters = []; self.lock.unlock()
                ws.forEach { $0(true) }
            } catch {
                self.shut("no answer: \(error.localizedDescription)")
            }
        }
    }

    func waitReady(_ timeout: Double) async -> Bool {
        await withCheckedContinuation { (c: CheckedContinuation<Bool, Never>) in
            let once = CdpOnce<Bool> { c.resume(returning: $0) }
            lock.lock()
            if ready || closed { let v = ready; lock.unlock(); once.fire(v); return }
            readyWaiters.append { once.fire($0) }
            lock.unlock()
            DispatchQueue.global().asyncAfter(deadline: .now() + max(0.05, timeout)) { once.fire(false) }
        }
    }

    func call(_ method: String, _ params: JSON = [:], session sid: String? = nil, timeout: Double = 8) async throws -> JSON {
        lock.lock(); let isClosed = closed; lock.unlock()
        if isClosed { throw MacError("CDP 连接已断开") }
        lastUse = Date()
        return try await withCheckedThrowingContinuation { (c: CheckedContinuation<JSON, Error>) in
            let once = CdpOnce<Result<JSON, Error>> { c.resume(with: $0) }
            lock.lock(); nextId += 1; let id = nextId; waiters[id] = { once.fire($0) }; lock.unlock()
            var msg: JSON = ["id": id, "method": method, "params": params]
            if let s = sid { msg["sessionId"] = s }
            guard let d = try? JSONSerialization.data(withJSONObject: msg), let str = String(data: d, encoding: .utf8) else {
                drop(id); once.fire(.failure(MacError("CDP 参数编码失败"))); return
            }
            task?.send(.string(str)) { [weak self] err in
                if let err = err { self?.drop(id); once.fire(.failure(err)) }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [weak self] in
                self?.drop(id); once.fire(.failure(MacError("CDP \(method) 超时")))
            }
        }
    }

    private func drop(_ id: Int) { lock.lock(); waiters[id] = nil; lock.unlock() }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] res in
            guard let self = self else { return }
            switch res {
            case .success(let m):
                var data: Data?
                switch m {
                case .string(let s): data = s.data(using: .utf8)
                case .data(let d): data = d
                @unknown default: data = nil
                }
                if let d = data, let o = (try? JSONSerialization.jsonObject(with: d)) as? JSON {
                    if let id = (o["id"] as? NSNumber)?.intValue {
                        self.lock.lock(); let w = self.waiters.removeValue(forKey: id); self.lock.unlock()
                        if let e = o["error"] as? JSON {
                            w?(.failure(MacError("CDP: \(e.s("message"))")))
                        } else {
                            w?(.success(o["result"] as? JSON ?? [:]))
                        }
                    } else if let method = o["method"] as? String {
                        self.onEvent?(method, o["params"] as? JSON ?? [:])
                    }
                }
                self.receive(t)
            case .failure(let e):
                self.shut(e.localizedDescription)
            }
        }
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
                    reason: Data?) {
        shut("closed (\(closeCode.rawValue))")
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        shut(error?.localizedDescription ?? "ended")
    }

    func close() { shut("closed by aiw") }

    private func shut(_ why: String) {
        lock.lock()
        if closed { lock.unlock(); return }
        closed = true
        closeReason = why
        let ws = waiters.values; waiters = [:]
        let rs = readyWaiters; readyWaiters = []
        lock.unlock()
        for w in ws { w(.failure(MacError("CDP 连接已断开（\(why)）"))) }
        rs.forEach { $0(false) }
        task?.cancel(with: .goingAway, reason: nil)
        session?.invalidateAndCancel()
        onClose?(why)
    }
}

/// One browser: its single connection, attached page sessions and the tab aiw opened in the background (lease).
final class CdpBrowser {
    let info: CdpBrowserInfo
    private let lock = NSLock()
    private var sock: CdpSocket?
    private var endpoint = ""
    private var sessions: [String: String] = [:]   // targetId -> sessionId
    private var failedAt: Date?
    var lease: String?                              // targetId of the tab aiw opened in the background
    var state = "idle"                              // idle | no_port | connecting | connected | failed

    init(_ info: CdpBrowserInfo) { self.info = info }

    var connected: Bool { lock.lock(); defer { lock.unlock() }; return sock?.ready == true && sock?.closed == false }
    var waitingAllow: Bool { lock.lock(); defer { lock.unlock() }; return sock != nil && sock?.ready == false && sock?.closed == false }

    /// the ready socket, waiting at most `wait` s; nil = no port / waiting for Allow / refused
    func socket(wait: Double, force: Bool = false) async -> CdpSocket? {
        guard let ep = CdpCatalog.activePort(info) else {
            lock.lock(); let old = sock; sock = nil; sessions = [:]; state = "no_port"; lock.unlock()
            old?.close()
            return nil
        }
        let key = "\(ep.port)\(ep.path ?? "")"
        lock.lock()
        if let s = sock, !s.closed, endpoint == key {
            lock.unlock()
            return await s.waitReady(wait) ? s : nil
        }
        if let f = failedAt, Date().timeIntervalSince(f) < 60, !force { lock.unlock(); return nil }
        let old = sock
        sock = nil; sessions = [:]
        lock.unlock()
        old?.close()

        var wsURL: URL?
        if let path = ep.path {
            wsURL = URL(string: "ws://127.0.0.1:\(ep.port)\(path)")
        } else {
            wsURL = await Self.versionURL(port: ep.port)
        }
        guard let u = wsURL, CdpCatalog.isLoopback(u) else {
            lock.lock(); failedAt = Date(); state = "failed"; lock.unlock()
            return nil
        }
        let s = CdpSocket(url: u)
        s.onClose = { [weak self, weak s] why in
            guard let self = self else { return }
            self.lock.lock()
            if self.sock === s { self.sock = nil; self.sessions = [:]; self.failedAt = Date(); self.state = "failed" }
            self.lock.unlock()
            AppLog.write("cdp \(self.info.id): connection ended (\(why))")
            DispatchQueue.main.async { CdpState.shared.refresh() }
        }
        s.onEvent = { [weak self] method, p in
            guard let self = self else { return }
            if method == "Target.detachedFromTarget" || method == "Target.targetDestroyed" {
                let sid = p.s("sessionId"), tid = p.s("targetId")
                self.lock.lock()
                for (k, v) in self.sessions where v == sid || k == tid { self.sessions[k] = nil }
                if !tid.isEmpty && self.lease == tid { self.lease = nil }
                self.lock.unlock()
            }
        }
        lock.lock(); sock = s; endpoint = key; state = "connecting"; lock.unlock()
        AppLog.write("cdp \(info.id): connecting to 127.0.0.1:\(ep.port) (the browser may ask to allow remote debugging)")
        DispatchQueue.main.async { CdpState.shared.refresh() }
        s.start()
        let ok = await s.waitReady(wait)
        if ok {
            lock.lock(); state = "connected"; failedAt = nil; lock.unlock()
            AppLog.write("cdp \(info.id): connected")
            DispatchQueue.main.async { CdpState.shared.refresh() }
        }
        return ok ? s : nil
    }

    /// GET /json/version on a port started with --remote-debugging-port (loopback, no proxy)
    static func versionURL(port: Int) async -> URL? {
        guard let u = URL(string: "http://127.0.0.1:\(port)/json/version") else { return nil }
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        let s = URLSession(configuration: cfg)
        defer { s.finishTasksAndInvalidate() }
        var r = URLRequest(url: u, timeoutInterval: 1.5)
        r.httpMethod = "GET"
        guard let res = try? await s.data(for: r), let o = (try? JSONSerialization.jsonObject(with: res.0)) as? JSON,
              let ws = o["webSocketDebuggerUrl"] as? String else { return nil }
        return URL(string: ws)
    }

    func disconnect() {
        lock.lock(); let s = sock; sock = nil; sessions = [:]; state = "idle"; lock.unlock()
        s?.close()
    }

    func idleCheck(maxIdle: Double) {
        lock.lock(); let s = sock; lock.unlock()
        if let s = s, s.ready, Date().timeIntervalSince(s.lastUse) > maxIdle {
            AppLog.write("cdp \(info.id): idle for \(Int(maxIdle / 60)) min, disconnecting")
            disconnect()
        }
    }

    struct Target { let id: String; let url: String; let title: String }

    /// every page target (devtools:// excluded; chrome:// and extension pages stay in, so the safety check sees them
    /// instead of aiw silently picking another tab)
    func pages(_ s: CdpSocket) async throws -> [Target] {
        let r = try await s.call("Target.getTargets", [:], timeout: 4)
        let infos = r["targetInfos"] as? [JSON] ?? []
        return infos.filter { $0.s("type") == "page" && !$0.s("url").hasPrefix("devtools://") }
            .map { Target(id: $0.s("targetId"), url: $0.s("url"), title: $0.s("title")) }
    }

    func attach(_ s: CdpSocket, _ targetId: String) async throws -> String {
        lock.lock(); let have = sessions[targetId]; lock.unlock()
        if let sid = have { return sid }
        let r = try await s.call("Target.attachToTarget", ["targetId": targetId, "flatten": true], timeout: 5)
        let sid = r.s("sessionId")
        guard !sid.isEmpty else { throw MacError("CDP 没有返回 sessionId") }
        lock.lock(); sessions[targetId] = sid; lock.unlock()
        return sid
    }

    func forgetSession(_ targetId: String) { lock.lock(); sessions[targetId] = nil; lock.unlock() }
}

/// A page (tab) aiw talks to: CSS-pixel input, in-page scripts.
final class CdpPage {
    let browser: CdpBrowser
    let sock: CdpSocket
    let session: String
    let targetId: String
    var url: String
    var title: String
    var text: String
    // viewport mapping: screen point p -> CSS ((p - origin) * ratio); ratio = 0 when the page has no on-screen area
    var origin = CGPoint.zero
    var ratio: Double = 0

    init(browser: CdpBrowser, sock: CdpSocket, session: String, targetId: String, info: JSON) {
        self.browser = browser; self.sock = sock; self.session = session; self.targetId = targetId
        url = info.s("url"); title = info.s("title"); text = info.s("text")
    }

    /// origin + path only (no query or fragment: tokens stay on this Mac)
    var safeURL: String { CdpPage.strip(url) }
    static func strip(_ u: String) -> String {
        guard var c = URLComponents(string: u) else { return String(u.prefix(200)) }
        c.query = nil; c.fragment = nil; c.user = nil; c.password = nil
        return String((c.string ?? u).prefix(200))
    }

    func css(_ p: CGPoint) -> CGPoint {
        CGPoint(x: ((p.x - origin.x) * ratio).rounded(), y: ((p.y - origin.y) * ratio).rounded())
    }

    func send(_ method: String, _ params: JSON = [:], timeout: Double = 8) async throws -> JSON {
        try await sock.call(method, params, session: session, timeout: timeout)
    }

    /// run `fn` (a JS function source) with JSON args in the page; its returned value
    func eval(_ fn: String, _ args: [Any] = [], timeout: Double = 6) async throws -> Any? {
        let a = (try? JSONSerialization.data(withJSONObject: args)).flatMap { String(data: $0, encoding: .utf8) } ?? "[]"
        let r = try await send("Runtime.evaluate", ["expression": "(\(fn))(...\(a))", "returnByValue": true, "awaitPromise": true],
                               timeout: timeout)
        if let ex = r["exceptionDetails"] as? JSON { throw MacError("页面脚本出错：\(ex.s("text"))") }
        let v = (r["result"] as? JSON)?["value"]
        return v is NSNull ? nil : v
    }

    func refreshInfo() async throws -> JSON {
        let v = try await eval(CdpJS.info) as? JSON ?? [:]
        url = v.s("url"); title = v.s("title"); text = v.s("text")
        return v
    }

    func signature() async throws -> String { (try await eval(CdpJS.signature, timeout: 3) as? String) ?? "" }

    func hit(_ p: CGPoint) async throws -> JSON? { try await eval(CdpJS.hit, [Double(p.x), Double(p.y)]) as? JSON }

    func find(_ text: String) async throws -> JSON? { try await eval(CdpJS.find, [text]) as? JSON }

    func items() async -> [String] { ((try? await eval(CdpJS.items)) as? [String]) ?? [] }

    func focusInfo() async throws -> JSON? { try await eval(CdpJS.focus) as? JSON }

    func selectAll() async { _ = try? await eval(CdpJS.selectAll) }

    func click(_ p: CGPoint, button: String = "left", count: Int = 1) async throws {
        let btn = button == "right" ? "right" : "left"
        let x = Double(p.x), y = Double(p.y)
        _ = try await send("Input.dispatchMouseEvent", ["type": "mouseMoved", "x": x, "y": y])
        for c in 1...max(1, min(3, count)) {
            _ = try await send("Input.dispatchMouseEvent", ["type": "mousePressed", "x": x, "y": y, "button": btn, "clickCount": c])
            _ = try await send("Input.dispatchMouseEvent", ["type": "mouseReleased", "x": x, "y": y, "button": btn, "clickCount": c])
        }
    }

    func insertText(_ text: String) async throws { _ = try await send("Input.insertText", ["text": text], timeout: 10) }

    func wheel(_ p: CGPoint, dx: Double, dy: Double) async throws {
        _ = try await send("Input.dispatchMouseEvent", ["type": "mouseWheel", "x": Double(p.x), "y": Double(p.y), "deltaX": dx, "deltaY": dy])
    }

    /// single keys without modifiers (return, tab, escape, arrows, delete …); false = not one CDP sends here
    static let keyMap: [String: (key: String, code: String, vk: Int, text: String?)] = [
        "return": ("Enter", "Enter", 13, "\r"), "enter": ("Enter", "Enter", 13, "\r"), "tab": ("Tab", "Tab", 9, nil),
        "escape": ("Escape", "Escape", 27, nil), "esc": ("Escape", "Escape", 27, nil), "space": (" ", "Space", 32, " "),
        "delete": ("Backspace", "Backspace", 8, nil), "backspace": ("Backspace", "Backspace", 8, nil),
        "forwarddelete": ("Delete", "Delete", 46, nil), "left": ("ArrowLeft", "ArrowLeft", 37, nil),
        "up": ("ArrowUp", "ArrowUp", 38, nil), "right": ("ArrowRight", "ArrowRight", 39, nil),
        "down": ("ArrowDown", "ArrowDown", 40, nil), "home": ("Home", "Home", 36, nil), "end": ("End", "End", 35, nil),
        "pageup": ("PageUp", "PageUp", 33, nil), "pagedown": ("PageDown", "PageDown", 34, nil),
    ]

    @discardableResult
    func key(_ name: String) async throws -> Bool {
        guard let k = Self.keyMap[name.lowercased()] else { return false }
        var down: JSON = ["type": k.text == nil ? "rawKeyDown" : "keyDown", "key": k.key, "code": k.code,
                          "windowsVirtualKeyCode": k.vk, "nativeVirtualKeyCode": k.vk]
        if let t = k.text { down["text"] = t; down["unmodifiedText"] = t }
        _ = try await send("Input.dispatchKeyEvent", down)
        _ = try await send("Input.dispatchKeyEvent", ["type": "keyUp", "key": k.key, "code": k.code,
                                                       "windowsVirtualKeyCode": k.vk, "nativeVirtualKeyCode": k.vk])
        return true
    }
}

/// In-page scripts (raw strings: JS backslashes stay as written).
enum CdpJS {
    static let info = #"""
    () => ({ url: location.href, title: document.title, vis: document.visibilityState, w: innerWidth, h: innerHeight,
             sx: screenX, sy: screenY, ow: outerWidth, oh: outerHeight,
             text: ((document.body && document.body.innerText) || "").slice(0, 3000) })
    """#

    static let signature = #"""
    () => { const a = document.activeElement;
      return [location.href, document.title, a ? a.tagName + "#" + (a.id || "") + (a.getAttribute("name") || "") : "",
              ((document.body && document.body.innerText) || "").length, Math.round(scrollY), Math.round(scrollX),
              document.getElementsByTagName("*").length].join("|"); }
    """#

    // the element under a viewport point (open shadow roots followed); a password field's value is never read
    static let hit = #"""
    (x, y) => { let e = document.elementFromPoint(x, y); if (!e) return null;
      for (let i = 0; i < 8 && e.shadowRoot; i++) { const n = e.shadowRoot.elementFromPoint(x, y); if (!n || n === e) break; e = n; }
      const h = e.closest("a,button,input,textarea,select,[role],[contenteditable],label,summary,iframe") || e;
      const pw = (h.getAttribute("type") || "").toLowerCase() === "password";
      const l = (h.getAttribute("aria-label") || h.getAttribute("placeholder") || h.getAttribute("title") || h.getAttribute("alt")
                 || h.innerText || (pw ? "" : h.value) || "").replace(/\s+/g, " ").trim();
      return { tag: h.tagName.toLowerCase(), label: l.slice(0, 80), type: (h.getAttribute("type") || "").toLowerCase(),
               src: h.tagName === "IFRAME" ? String(h.src || "").slice(0, 200) : "" }; }
    """#

    // after OpenSkydive web-cdp.js FIND (MIT): score visible interactive elements by how their accessible text matches
    // (exact 3, prefix 2, contains 1; shorter label wins a tie), scroll the best into view, return its centre
    static let find = #"""
    (want) => {
      const norm = (s) => String(s || "").replace(/\s+/g, " ").trim().toLowerCase();
      const w = norm(want);
      const label = (e) => norm(e.getAttribute("aria-label") || e.getAttribute("placeholder") || e.getAttribute("title")
        || e.getAttribute("alt") || (e.labels && e.labels[0] && e.labels[0].innerText) || e.innerText
        || ((e.getAttribute("type") || "").toLowerCase() === "password" ? "" : e.value) || "");
      const sel = "a,button,input,textarea,select,[role=button],[role=link],[role=textbox],[role=tab],[role=menuitem],[role=option],[role=checkbox],[contenteditable=true],[tabindex],summary,label";
      let best = null, score = 0;
      for (const e of document.querySelectorAll(sel)) {
        const r = e.getBoundingClientRect();
        if (r.width < 2 || r.height < 2 || getComputedStyle(e).visibility === "hidden") continue;
        const l = label(e);
        const s = l === w ? 3 : l.startsWith(w) ? 2 : l.includes(w) ? 1 : 0;
        if (s > score || (s === score && s && best && l.length < best.l.length)) { best = { e, l }; score = s; }
      }
      if (!best) return null;
      best.e.scrollIntoView({ block: "center", inline: "center" });
      const r = best.e.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, label: best.l.slice(0, 80), tag: best.e.tagName.toLowerCase(),
               type: (best.e.getAttribute("type") || "").toLowerCase(), score };
    }
    """#

    // what a background page offers (the front window's tree does not show it): up to 60 visible interactive labels
    static let items = #"""
    () => { const out = [];
      const sel = "a,button,input,textarea,select,[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[contenteditable=true],summary";
      for (const e of document.querySelectorAll(sel)) {
        const r = e.getBoundingClientRect();
        if (r.width < 2 || r.height < 2 || r.bottom < 0 || r.top > innerHeight) continue;
        const t = (e.getAttribute("type") || "").toLowerCase();
        const l = (e.getAttribute("aria-label") || e.getAttribute("placeholder") || e.getAttribute("title") || e.innerText
                   || (t === "password" ? "" : e.value) || "").replace(/\s+/g, " ").trim().slice(0, 40);
        if (!l) continue;
        out.push(e.tagName.toLowerCase() + (e.tagName === "INPUT" && t ? ":" + t : "") + " \"" + l + "\"");
        if (out.length >= 60) break; }
      return out; }
    """#

    static let focus = #"""
    () => { let a = document.activeElement;
      for (let i = 0; i < 8 && a && a.shadowRoot && a.shadowRoot.activeElement; i++) a = a.shadowRoot.activeElement;
      if (!a) return null;
      return { tag: a.tagName.toLowerCase(), type: (a.getAttribute("type") || "").toLowerCase(),
               auto: (a.getAttribute("autocomplete") || "").toLowerCase(),
               name: ((a.getAttribute("name") || "") + " " + (a.id || "") + " " + (a.getAttribute("aria-label") || "")).toLowerCase(),
               editable: !!(a.isContentEditable || /^(input|textarea)$/i.test(a.tagName)),
               src: a.tagName === "IFRAME" ? String(a.src || "").slice(0, 200) : "" }; }
    """#

    static let selectAll = #"""
    () => { const a = document.activeElement; if (!a) return false;
      if (/^(input|textarea)$/i.test(a.tagName) && a.select) { a.select(); return true; }
      if (a.isContentEditable) { document.execCommand("selectAll"); return true; }
      return false; }
    """#
}

/// The web area (page viewport) of a Chromium window, from its accessibility tree.
enum CdpAX {
    struct Area { let frame: CGRect; let url: String; let title: String }

    private static func attr(_ el: AXUIElement, _ n: String) -> AnyObject? {
        var v: AnyObject?
        return AXUIElementCopyAttributeValue(el, n as CFString, &v) == .success ? v : nil
    }
    private static func str(_ el: AXUIElement, _ n: String) -> String { (attr(el, n) as? String) ?? "" }
    private static func element(_ v: AnyObject?) -> AXUIElement? {
        guard let v = v, CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return (v as! AXUIElement)
    }
    static func frame(_ el: AXUIElement) -> CGRect {
        var p = CGPoint.zero, sz = CGSize.zero
        if let v = attr(el, kAXPositionAttribute as String), CFGetTypeID(v) == AXValueGetTypeID() { AXValueGetValue(v as! AXValue, .cgPoint, &p) }
        if let v = attr(el, kAXSizeAttribute as String), CFGetTypeID(v) == AXValueGetTypeID() { AXValueGetValue(v as! AXValue, .cgSize, &sz) }
        return CGRect(origin: p, size: sz)
    }
    private static func area(_ w: AXUIElement) -> Area {
        var url = ""
        if let v = attr(w, "AXURL") {
            if let u = v as? URL { url = u.absoluteString } else if let s = v as? String { url = s }
        }
        var title = str(w, kAXTitleAttribute as String)
        if title.isEmpty { title = str(w, kAXDescriptionAttribute as String) }
        return Area(frame: frame(w), url: url, title: title)
    }

    /// the top-level AXWebArea under a screen point of this app (the outermost one: iframes are nested web areas)
    static func webArea(pid: pid_t, at p: CGPoint) -> Area? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 1.0)
        var hit: AXUIElement?
        guard AXUIElementCopyElementAtPosition(app, Float(p.x), Float(p.y), &hit) == .success, var cur = hit else { return nil }
        var top: AXUIElement?
        for _ in 0..<80 {
            if str(cur, kAXRoleAttribute as String) == "AXWebArea" { top = cur }
            guard let parent = element(attr(cur, kAXParentAttribute as String)) else { break }
            cur = parent
        }
        guard let w = top else { return nil }
        let a = area(w)
        return a.frame.width > 4 && a.frame.height > 4 && a.frame.contains(p) ? a : nil
    }

    /// the top-level web area of the app's focused (else main, else first) window, and that window's frame
    static func mainWebArea(pid: pid_t) -> (Area, CGRect)? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 1.0)
        var win = element(attr(app, kAXFocusedWindowAttribute as String)) ?? element(attr(app, kAXMainWindowAttribute as String))
        if win == nil, let ws = attr(app, kAXWindowsAttribute as String) as? [AXUIElement] { win = ws.first }
        guard let w = win else { return nil }
        var queue: [(AXUIElement, Int)] = [(w, 0)]
        var seen = 0
        while !queue.isEmpty && seen < 600 {
            let (el, d) = queue.removeFirst()
            seen += 1
            if str(el, kAXRoleAttribute as String) == "AXWebArea" {
                let a = area(el)
                if a.frame.width > 4 && a.frame.height > 4 { return (a, frame(w)) }
            }
            if d < 12, let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { queue.append((k, d + 1)) }
            }
        }
        return nil
    }
}

/// The tabs a CDP click focused (OpenSkydive web-route.js: text goes over CDP only right after a CDP element click on
/// that app, so it lands in the element the click focused; any other input there hands focus back to the native route).
enum CdpFocus {
    struct Entry { let browser: String; let targetId: String; let at: Date }
    private static let lock = NSLock()
    private static var map: [pid_t: Entry] = [:]
    static func set(_ pid: pid_t, _ e: Entry) { lock.lock(); map[pid] = e; lock.unlock() }
    static func get(_ pid: pid_t, maxAge: Double = 180) -> Entry? {
        lock.lock(); defer { lock.unlock() }
        guard let e = map[pid], Date().timeIntervalSince(e.at) < maxAge else { return nil }
        return e
    }
    static func clear(_ pid: pid_t? = nil) {
        lock.lock()
        if let p = pid { map[p] = nil } else { map.removeAll() }
        lock.unlock()
    }
}

/// The CDP route: browsers, page picking, background tabs.
final class Cdp {
    static let shared = Cdp()
    private let lock = NSLock()
    private var browsers: [String: CdpBrowser] = [:]
    private var timer: Timer?
    static let idleLimit: Double = 30 * 60
    /// how long an action waits for a connection before it falls back to the other routes (the first connection waits
    /// for the user's Allow in the browser and goes on in the background)
    static let actionWait: Double = 2.5

    var enabled: Bool { UserDefaults.standard.object(forKey: "cdp_enabled") as? Bool ?? true }

    func browser(_ info: CdpBrowserInfo) -> CdpBrowser {
        lock.lock(); defer { lock.unlock() }
        if let b = browsers[info.id] { return b }
        let b = CdpBrowser(info)
        browsers[info.id] = b
        return b
    }

    func existing(_ id: String) -> CdpBrowser? { lock.lock(); defer { lock.unlock() }; return browsers[id] }

    func startIdleTimer() {
        DispatchQueue.main.async {
            self.timer?.invalidate()
            let t = Timer(timeInterval: 60, repeats: true) { [weak self] _ in
                guard let self = self else { return }
                self.lock.lock(); let all = Array(self.browsers.values); self.lock.unlock()
                for b in all { b.idleCheck(maxIdle: Self.idleLimit) }
            }
            RunLoop.main.add(t, forMode: .common)
            self.timer = t
        }
    }

    func disconnectAll() {
        lock.lock(); let all = Array(browsers.values); lock.unlock()
        for b in all { b.disconnect() }
        CdpFocus.clear()
        DispatchQueue.main.async { CdpState.shared.refresh() }
    }

    /// the menu's 连接: every installed browser with remote debugging on, waiting up to 60 s for Allow
    func connectAll() async -> [String] {
        var out: [String] = []
        for info in CdpCatalog.installed() where CdpCatalog.running(info) != nil && CdpCatalog.activePort(info) != nil {
            let ok = await browser(info).socket(wait: 60, force: true) != nil
            out.append("\(info.name)：\(ok ? "已连接" : "没连上")")
        }
        DispatchQueue.main.async { CdpState.shared.refresh() }
        return out
    }

    static func norm(_ u: String) -> String {
        var s = u
        if let i = s.firstIndex(of: "#") { s = String(s[..<i]) }
        while s.hasSuffix("/") { s.removeLast() }
        return s.lowercased()
    }

    /// The tab shown in a window: candidates by the web area's URL, else title; each scored by URL (4), title (2),
    /// visible (2) and window position (3); a unique best of at least 5 wins, anything else is not this route (nil).
    func page(_ info: CdpBrowserInfo, area: CdpAX.Area, window: CGRect?) async throws -> CdpPage? {
        guard enabled else { return nil }
        let b = browser(info)
        guard let s = await b.socket(wait: Self.actionWait) else { return nil }
        let all = try await b.pages(s)
        let wantURL = Self.norm(area.url), wantTitle = area.title.trimmingCharacters(in: .whitespaces)
        var cands = all.filter { !wantURL.isEmpty && Self.norm($0.url) == wantURL }
        if cands.isEmpty && !wantTitle.isEmpty { cands = all.filter { $0.title == wantTitle } }
        if cands.isEmpty && wantURL.isEmpty && wantTitle.isEmpty { cands = all }
        var best: (CdpPage, Int)?
        var tie = false
        for t in cands.prefix(8) {
            guard let sid = try? await b.attach(s, t.id) else { continue }
            let pg = CdpPage(browser: b, sock: s, session: sid, targetId: t.id, info: [:])
            guard let v = try? await pg.refreshInfo() else { b.forgetSession(t.id); continue }
            var score = 0
            if !wantURL.isEmpty && Self.norm(pg.url) == wantURL { score += 4 }
            if !wantTitle.isEmpty && pg.title == wantTitle { score += 2 }
            if v.s("vis") == "visible" { score += 2 }
            if let w = window, let sx = v.d("sx"), let sy = v.d("sy"), let ow = v.d("ow"), let oh = v.d("oh"),
               abs(sx - w.minX) < 14, abs(sy - w.minY) < 14, abs(ow - w.width) < 14, abs(oh - w.height) < 14 { score += 3 }
            let ratio = (v.d("w") ?? 0) / max(1, area.frame.width)
            let fitsH = abs((v.d("h") ?? 0) - area.frame.height * ratio) <= max(24, (v.d("h") ?? 0) * 0.12)
            guard ratio > 0.2 && ratio < 5 && fitsH else { continue }
            pg.origin = area.frame.origin
            pg.ratio = ratio
            if best == nil || score > best!.1 { best = (pg, score); tie = false } else if score == best!.1 { tie = true }
        }
        guard let pick = best, pick.1 >= 5, !tie else { return nil }
        return pick.0
    }

    /// a page by target id (the leased tab, a tab a CDP click focused); its info refreshed
    func page(_ info: CdpBrowserInfo, targetId: String) async throws -> CdpPage? {
        guard enabled else { return nil }
        let b = browser(info)
        guard let s = await b.socket(wait: Self.actionWait) else { return nil }
        guard try await b.pages(s).contains(where: { $0.id == targetId }) else {
            if b.lease == targetId { b.lease = nil }
            return nil
        }
        let sid = try await b.attach(s, targetId)
        let pg = CdpPage(browser: b, sock: s, session: sid, targetId: targetId, info: [:])
        _ = try await pg.refreshInfo()
        return pg
    }

    /// opens url in a background tab (no focus taken) and leases it; waits up to 10 s for its title
    func openBackground(_ info: CdpBrowserInfo, url: String) async throws -> CdpPage? {
        guard enabled else { return nil }
        let b = browser(info)
        guard let s = await b.socket(wait: Self.actionWait) else { return nil }
        let r = try await s.call("Target.createTarget", ["url": url, "background": true], timeout: 6)
        let tid = r.s("targetId")
        guard !tid.isEmpty else { return nil }
        b.lease = tid
        let end = Date().addingTimeInterval(10)
        while Date() < end {
            let ti = (try? await s.call("Target.getTargetInfo", ["targetId": tid], timeout: 3))?["targetInfo"] as? JSON ?? [:]
            let t = ti.s("title"), u = ti.s("url")
            if !t.isEmpty && t != u && !u.hasPrefix("about:blank") { break }
            try? await Task.sleep(nanoseconds: 300_000_000)
        }
        let sid = try await b.attach(s, tid)
        let pg = CdpPage(browser: b, sock: s, session: sid, targetId: tid, info: [:])
        _ = try? await pg.refreshInfo()
        return pg
    }

    func closeTarget(_ page: CdpPage) async {
        _ = try? await page.sock.call("Target.closeTarget", ["targetId": page.targetId], timeout: 3)
        if page.browser.lease == page.targetId { page.browser.lease = nil }
    }

    /// for the bridge's status (设置 › Mac 控制): the switch and each installed browser's state
    func features() -> JSON {
        var list: [JSON] = []
        for info in CdpCatalog.installed() {
            let b = existing(info.id)
            let st: String
            if CdpCatalog.running(info) == nil { st = "not_running" }
            else if CdpCatalog.activePort(info) == nil { st = "no_port" }
            else if b?.connected == true { st = "connected" }
            else if b?.waitingAllow == true { st = "waiting_allow" }
            else { st = b?.state == "failed" ? "failed" : "ready" }
            list.append(["id": info.id, "name": info.name, "state": st])
        }
        return ["enabled": enabled, "browsers": list]
    }
}

/// what the menu-bar panel shows about the CDP route
final class CdpState: ObservableObject {
    static let shared = CdpState()
    @Published var enabled: Bool = UserDefaults.standard.object(forKey: "cdp_enabled") as? Bool ?? true
    @Published var lines: [String] = []
    @Published var note = ""

    func setEnabled(_ on: Bool) {
        UserDefaults.standard.set(on, forKey: "cdp_enabled")
        enabled = on
        if !on { Cdp.shared.disconnectAll() }
        refresh()
        Bridge.shared.sendStatus()
    }

    func refresh() {
        let f = Cdp.shared.features()
        let words = ["not_running": "没在运行", "no_port": "没开远程调试", "connected": "已直连 ✓",
                     "waiting_allow": "等你在浏览器里点「允许」", "failed": "连接被拒绝或已断开（可点「连接」重试）",
                     "ready": "已开远程调试，用到时自动连接"]
        let l = ((f["browsers"] as? [JSON]) ?? []).map { "\($0.s("name"))：\(words[$0.s("state")] ?? $0.s("state"))" }
        if Thread.isMainThread { lines = l } else { DispatchQueue.main.async { self.lines = l } }
    }

    /// opens chrome://inspect/#remote-debugging in Chrome (and copies it, in case the browser refuses an internal
    /// page from outside)
    func openSetup(_ id: String = "chrome") {
        let info = CdpCatalog.all.first { $0.id == id } ?? CdpCatalog.all[0]
        let link = "\(info.scheme)://inspect/#remote-debugging"
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(link, forType: .string)
        if let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: info.bundle), let u = URL(string: link) {
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = true
            NSWorkspace.shared.open([u], withApplicationAt: app, configuration: cfg) { _, _ in }
        }
        note = "已复制 \(link)：若浏览器没自动打开这个页面，把它粘贴到地址栏回车"
    }
}
