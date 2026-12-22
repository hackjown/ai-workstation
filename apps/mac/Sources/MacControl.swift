import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ScreenCaptureKit

/// v4.0.48 「我的 Mac」 tools (services/api/aiw_api/device_bridge.py TOOLS mac_*): the frontmost window's accessibility tree
/// (AXUIElement), AXPress / clicks / keys / scrolling (CGEvent), opening apps and links (NSWorkspace) and screenshots
/// (ScreenCaptureKit on macOS 14+, CGWindowList on 13). Coordinates are screen points of the main display, origin top-left
/// (the same space CGEvent and AX frames use). Every action returns the frontmost app, `changed` and the new tree.
final class MacControl: ObservableObject {
    static let shared = MacControl()

    struct Node {
        let el: AXUIElement
        let role: String
        let label: String
        let value: String
        let frame: CGRect
        let depth: Int
        let pressable: Bool
    }

    @Published var stopped = UserDefaults.standard.bool(forKey: "stopped")
    @Published var lastAction = ""
    /// v4.0.57 后台点击（不动鼠标）: coordinate clicks go to the window under the point as events posted to its app
    /// (BgPointer); the menu-bar switch turns it off. A click that changed nothing is retried with the real pointer.
    @Published var bgClicks = UserDefaults.standard.object(forKey: "bg_clicks") as? Bool ?? true
    /// v4.0.58 SkyLight 后台路线 (SkyLight.swift): "auto" (default) = Chromium / Electron windows only, "all" = every app
    /// window, "off". Covered windows get the SkyLight click and scroll, and mac_type / mac_key with `app` type into them
    /// in the background.
    ///
    /// Why auto is the default: OpenSkydive made SkyLight the default route for Electron targets on 2026-12-19 after
    /// measuring Obsidian and Discord at 3/3 click, 3/3 CJK / emoji type (read back through AX) and 3/3 key, with zero
    /// front-app switches, while the public route switched the front app 3/3 times (their bench/skylight/apps-results.json).
    /// Chromium drops the public background events BgPointer posts, so without SkyLight every click into an Electron app
    /// or Chrome ended up on the real pointer anyway. Native AppKit apps take the public route fine, and SkyLight is a
    /// private API, so they stay off it unless the user picks "all". Nothing is posted when a SkyLight symbol is missing
    /// (SkyLight.available), and a click / scroll that changed nothing still falls back to the real pointer.
    /// The old v4.0.58 switch (skylight_route, default off): on -> "all", an explicit off -> "off".
    @Published var skylightMode: String = MacControl.loadSkylightMode()
    static let skylightModes = ["auto", "all", "off"]
    private static func loadSkylightMode() -> String {
        let d = UserDefaults.standard
        if let m = d.string(forKey: "skylight_mode"), skylightModes.contains(m) { return m }
        if let old = d.object(forKey: "skylight_route") as? Bool { return old ? "all" : "off" }
        return "auto"
    }
    /// the SkyLight route is on for some windows
    var skylight: Bool { skylightMode != "off" && SkyLight.available }
    /// whether a window of this process gets the SkyLight route (OpenSkydive InputRoute.useSkyLight(for:))
    func useSkyLight(pid: pid_t) -> Bool {
        guard SkyLight.available else { return false }
        switch skylightMode {
        case "all": return true
        case "auto": return SkyLight.isChromium(pid: pid)
        default: return false
        }
    }
    /// v4.0.58 画面序号: the seq of the tree the last tree() read, and the read's limits (a check reads with the same ones)
    private var lastSeq = ""
    private var lastLimits = (depth: 30, nodes: 250)
    private var lastNodes: [Node] = []
    private let nodesLock = NSLock()
    private var generation = 0            // bumped by cancel(): a running action checks it between steps

    static let actionTools: Set<String> = ["mac_open", "mac_press", "mac_click", "mac_type", "mac_key", "mac_scroll", "mac_drag"]

    // MARK: permissions
    static var accessibilityOK: Bool { AXIsProcessTrusted() }
    static var screenOK: Bool { CGPreflightScreenCaptureAccess() }
    static func askAccessibility() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
    }
    static func askScreen() { _ = CGRequestScreenCaptureAccess() }

    // MARK: stop / cancel
    func setStopped(_ on: Bool) {
        DispatchQueue.main.async {
            self.stopped = on
            UserDefaults.standard.set(on, forKey: "stopped")
        }
        if on { cancel() }
    }
    func setBgClicks(_ on: Bool) {
        DispatchQueue.main.async {
            self.bgClicks = on
            UserDefaults.standard.set(on, forKey: "bg_clicks")
        }
    }
    func setSkylightMode(_ m: String) {
        guard Self.skylightModes.contains(m) else { return }
        DispatchQueue.main.async {
            self.skylightMode = m
            UserDefaults.standard.set(m, forKey: "skylight_mode")
        }
    }
    func cancel() { generation &+= 1 }
    private func check(_ gen: Int) throws {
        if generation != gen || Task.isCancelled { throw MacError("已按用户要求停止") }
    }

    // MARK: entry
    func run(_ tool: String, _ a: JSON) async throws -> JSON {
        if stopped && tool != "mac_screenshot" && tool != "mac_tree" {
            throw MacError("用户在 Mac 菜单栏按了「停止」：现在不执行任何操作（在菜单栏点「继续」后再试）")
        }
        if (tool == "mac_screenshot") ? !Self.screenOK : !Self.accessibilityOK {
            throw MacError(tool == "mac_screenshot"
                           ? "Mac 没有授权「屏幕录制」：系统设置 › 隐私与安全性 › 屏幕与系统音频录制 里打开 aiw"
                           : "Mac 没有授权「辅助功能」：系统设置 › 隐私与安全性 › 辅助功能 里打开 aiw")
        }
        let gen = generation
        DispatchQueue.main.async { self.lastAction = tool }
        switch tool {
        case "mac_tree": return try tree(maxDepth: a.i("max_depth") ?? 30, maxNodes: a.i("max_nodes") ?? 250)
        case "mac_screenshot": return try await screenshot(maxSide: a.i("max_side") ?? 1440, quality: a.d("quality") ?? 0.6)
        case "mac_open": return try await openAction(a, gen)
        case "mac_press": return try await press(a.i("index") ?? -1, gen, pointer: a.s("pointer"), seq: a.s("seq"))
        case "mac_click": return try await click(a, gen)
        case "mac_type":
            if !a.s("app").isEmpty { return try await bgType(a, gen) }
            return try await typeAction(a, gen)
        case "mac_key":
            if !a.s("app").isEmpty { return try await bgKey(a, gen) }
            return try await keyAction(a.s("keys"), gen, holdMs: a.i("hold_ms") ?? 0)
        case "mac_scroll": return try await scroll(a, gen)
        case "mac_drag": return try await drag(a, gen)
        default: throw MacError("这台 Mac 不支持 \(tool)")
        }
    }

    // MARK: AX helpers
    private func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
        var v: AnyObject?
        return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
    }
    private func str(_ el: AXUIElement, _ name: String) -> String {
        guard let v = attr(el, name) else { return "" }
        if let s = v as? String { return s }
        if let n = v as? NSNumber { return n.stringValue }
        return ""
    }
    private func frameOf(_ el: AXUIElement) -> CGRect {
        var p = CGPoint.zero, sz = CGSize.zero
        if let v = attr(el, kAXPositionAttribute as String), CFGetTypeID(v) == AXValueGetTypeID() {
            AXValueGetValue(v as! AXValue, .cgPoint, &p)
        }
        if let v = attr(el, kAXSizeAttribute as String), CFGetTypeID(v) == AXValueGetTypeID() {
            AXValueGetValue(v as! AXValue, .cgSize, &sz)
        }
        return CGRect(origin: p, size: sz)
    }
    private func actions(_ el: AXUIElement) -> [String] {
        var names: CFArray?
        guard AXUIElementCopyActionNames(el, &names) == .success, let arr = names as? [String] else { return [] }
        return arr
    }
    private func children(_ el: AXUIElement) -> [AXUIElement] {
        (attr(el, kAXChildrenAttribute as String) as? [AXUIElement]) ?? []
    }
    private static let skipRoles: Set<String> = ["AXUnknown", "AXGrowArea", "AXLayoutItem"]
    private static let containerRoles: Set<String> = ["AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea", "AXSplitter",
                                                      "AXUnknown", "AXList", "AXOutline", "AXTable", "AXRow", "AXColumn", "AXCell"]

    private func role(_ r: String) -> String {
        var s = r.hasPrefix("AX") ? String(r.dropFirst(2)) : r
        if let f = s.first { s = f.lowercased() + s.dropFirst() }
        return s
    }

    private func frontApp() -> NSRunningApplication? { NSWorkspace.shared.frontmostApplication }

    private func readNodes(maxDepth: Int, maxNodes: Int) -> ([Node], String) {
        guard let app = frontApp() else { return ([], "") }
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(ax, 1.5)
        var root: AXUIElement = ax
        var title = ""
        var inWindow = false
        if let w = attr(ax, kAXFocusedWindowAttribute as String), CFGetTypeID(w) == AXUIElementGetTypeID() {
            root = (w as! AXUIElement)
            inWindow = true
            title = str(root, kAXTitleAttribute as String)
        } else if let ws = attr(ax, kAXWindowsAttribute as String) as? [AXUIElement], let w = ws.first {
            root = w
            inWindow = true
            title = str(root, kAXTitleAttribute as String)
        }
        var out: [Node] = []
        let deadline = Date().addingTimeInterval(2.5)
        // v4.0.55: only what is on screen (a long web page's off-screen links used to fill the node budget, so the
        // visible ones never got an index), and no static text that only repeats its link's / button's label
        let view = inWindow ? frameOf(root) : CGRect.null
        func walk(_ el: AXUIElement, _ depth: Int, _ parentLabel: String = "") {
            if out.count >= maxNodes || depth > maxDepth || Date() > deadline { return }
            let r = str(el, kAXRoleAttribute as String)
            if Self.skipRoles.contains(r) && depth > 0 { return }
            var label = str(el, kAXTitleAttribute as String)
            if label.isEmpty { label = str(el, kAXDescriptionAttribute as String) }
            if label.isEmpty { label = str(el, kAXHelpAttribute as String) }
            if label.isEmpty { label = str(el, "AXPlaceholderValue") }
            var value = ""
            if let v = attr(el, kAXValueAttribute as String) {
                if let s = v as? String { value = s } else if let n = v as? NSNumber { value = n.stringValue }
            }
            let acts = actions(el)
            let pressable = acts.contains(kAXPressAction as String) || acts.contains("AXConfirm") || acts.contains("AXOpen")
            let f = frameOf(el)
            if depth > 0, !view.isNull, f.width > 1, f.height > 1, !f.intersects(view) {
                // off screen: a web page's content below / above the window; a container there holds nothing visible
                if depth > 2 || r != "AXScrollArea" { return }
            }
            let informative = !label.isEmpty || !value.isEmpty || pressable
                || ["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXCheckBox", "AXRadioButton",
                    "AXPopUpButton", "AXMenuButton", "AXLink", "AXImage", "AXWebArea"].contains(r)
            let visible = f.width > 1 && f.height > 1
            let echo = r == "AXStaticText" && !parentLabel.isEmpty && (value == parentLabel || label == parentLabel)
            var mine = parentLabel
            if ((informative && visible) || depth == 0) && !echo {
                out.append(Node(el: el, role: role(r), label: label, value: value, frame: f, depth: depth, pressable: pressable))
                if pressable || r == "AXLink" || r == "AXButton" { mine = label.isEmpty ? value : label }
            }
            for c in children(el) { walk(c, depth + 1, mine); if out.count >= maxNodes { return } }
        }
        walk(root, 0)
        return (out, title)
    }

    private func render(_ nodes: [Node]) -> String {
        var lines: [String] = []
        for (i, n) in nodes.enumerated() {
            var line = "[\(i)] \(String(repeating: " ", count: min(n.depth, 12)))\(n.role)"
            if !n.label.isEmpty { line += " \"\(clean(n.label, 80))\"" }
            if !n.value.isEmpty && n.value != n.label {
                let entry = ["textField", "textArea", "searchField", "comboBox"].contains(n.role)
                line += entry ? " value=\"\(clean(n.value, 60))\"" : " value=\"\(clean(n.value, 40))\""
            } else if n.value.isEmpty && ["textField", "textArea", "searchField"].contains(n.role) {
                line += " (空)"
            }
            line += " (\(Int(n.frame.minX)),\(Int(n.frame.minY)),\(Int(n.frame.width)),\(Int(n.frame.height)))"
            if n.pressable { line += " tap" }
            lines.append(line)
        }
        return lines.joined(separator: "\n")
    }
    private func clean(_ s: String, _ n: Int) -> String {
        String(s.replacingOccurrences(of: "\n", with: " ").replacingOccurrences(of: "\"", with: "'").prefix(n))
    }

    private func screenPoints() -> [Int] {
        let f = NSScreen.screens.first?.frame ?? .zero
        return [Int(f.width), Int(f.height)]
    }

    func tree(maxDepth: Int = 30, maxNodes: Int = 250) throws -> JSON {
        let (nodes, title) = readNodes(maxDepth: maxDepth, maxNodes: maxNodes)
        let app = frontApp()
        let seq = Self.seqOf(nodes, foreground: app?.bundleIdentifier ?? "", title: title)
        nodesLock.lock(); lastNodes = nodes; lastSeq = seq; lastLimits = (depth: maxDepth, nodes: maxNodes); nodesLock.unlock()
        return ["tree": render(nodes), "nodes": nodes.count, "foreground": app?.bundleIdentifier ?? "",
                "foreground_name": app?.localizedName ?? "", "window_title": title, "screen": screenPoints(), "seq": seq]
    }

    /// v4.0.58 画面序号 (seq): a short hash of what an index points at - each node's role and depth, the label of the
    /// pressable ones, the frontmost app and the window title (digits dropped: an unread count in a title is not a new
    /// screen). Values, plain text and frames are left out on purpose, so a ticking clock or a progress label does not
    /// make every index stale; a list whose rows were replaced or a new page does change it. FNV-1a, 8 hex digits.
    static func seqOf(_ nodes: [Node], foreground: String, title: String) -> String {
        var h: UInt32 = 2166136261
        func eat(_ s: String) { for b in s.utf8 { h ^= UInt32(b); h = h &* 16777619 } ; h ^= 0x1F; h = h &* 16777619 }
        eat(foreground)
        eat(String(title.unicodeScalars.filter { !CharacterSet.decimalDigits.contains($0) }))
        for n in nodes { eat("\(n.depth)\(n.role)" + (n.pressable ? n.label : "")) }
        return String(format: "%08x", h)
    }

    /// v4.0.58: an index action that carries `seq` runs only on the screen the model saw. A fresh read with the same
    /// limits as the last tree; a different seq refuses (the server answers with the new tree), the same one replaces the
    /// remembered nodes with the fresh ones. "STALE" at the start of the error is the server's marker.
    private func checkSeq(_ want: String) throws {
        guard !want.isEmpty else { return }
        nodesLock.lock(); let lim = lastLimits; nodesLock.unlock()
        let r = try tree(maxDepth: lim.depth, maxNodes: lim.nodes)
        let now = r.s("seq")
        if now != want {
            throw MacError("STALE 画面已经变了（序号 \(want) → \(now)），这一步没有执行：按最新控件树重新选序号")
        }
    }

    /// after an action: read the tree every ~80 ms and return as soon as it changed and held still for one read (or at
    /// `wait`, the old fixed pause, now the ceiling); at least 150 ms first so the app can start reacting. v4.0.58:
    /// before, it always slept `wait` (0.35-1.5 s) and read once.
    private func after(_ before: String, _ extra: JSON = [:], wait: Double = 0.45) async -> JSON {
        let t0 = Date()
        let ceiling = max(0.15, wait)
        try? await Task.sleep(nanoseconds: 150_000_000)
        var r = (try? tree()) ?? [:]
        var prev = Self.key(r)
        var changed = prev != before
        while Date().timeIntervalSince(t0) < ceiling {
            try? await Task.sleep(nanoseconds: 80_000_000)
            let r2 = (try? tree()) ?? r
            let k2 = Self.key(r2)
            r = r2
            if k2 != before && k2 == prev { changed = true; break }   // changed, and still for one read
            changed = k2 != before
            prev = k2
        }
        r["changed"] = changed
        r["settle_ms"] = Int(Date().timeIntervalSince(t0) * 1000)
        for (k, v) in extra { r[k] = v }
        return r
    }
    private static func key(_ r: JSON) -> String { r.s("tree") + "|" + r.s("foreground") + "|" + r.s("window_title") }
    private func snapshot() -> String {
        let r = (try? tree()) ?? [:]
        return r.s("tree") + "|" + r.s("foreground") + "|" + r.s("window_title")
    }

    // MARK: open
    private func openAction(_ a: JSON, _ gen: Int) async throws -> JSON {
        let before = snapshot()
        var tried: [String] = []
        let url = a.s("url"), bid = a.s("bundle_id"), name = a.s("app")
        let startFront = frontApp()?.bundleIdentifier ?? ""
        if !url.isEmpty, let u = URL(string: url) {
            tried.append("url")
            let ok = await MainActor.run { NSWorkspace.shared.open(u) }
            if ok { return await after(before, ["opened": true, "method": "url", "tried": tried], wait: 1.2) }
        }
        try check(gen)
        if !bid.isEmpty, let appURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bid) {
            tried.append("bundle_id")
            if await openApp(appURL) { return await after(before, ["opened": true, "method": "bundle_id", "tried": tried], wait: 1.0) }
        }
        try check(gen)
        if !name.isEmpty {
            tried.append("name")
            if let appURL = findApp(name), await openApp(appURL) {
                return await after(before, ["opened": true, "method": "name", "tried": tried], wait: 1.0)
            }
            // Spotlight: cmd+space, the name, return
            tried.append("spotlight")
            try post(keyCombo: "cmd+space")
            try await Task.sleep(nanoseconds: 600_000_000)
            try check(gen)
            typeText(name)
            try await Task.sleep(nanoseconds: 700_000_000)
            try check(gen)
            try post(keyCombo: "return")
            let r = await after(before, ["method": "spotlight", "tried": tried], wait: 1.5)
            var out = r
            out["opened"] = (r.s("foreground") != startFront) || (r["changed"] as? Bool ?? false)
            return out
        }
        var r = await after(before, ["tried": tried], wait: 0.2)
        r["opened"] = false
        return r
    }
    private func openApp(_ url: URL) async -> Bool {
        await withCheckedContinuation { (c: CheckedContinuation<Bool, Never>) in
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = true
            NSWorkspace.shared.openApplication(at: url, configuration: cfg) { app, err in c.resume(returning: app != nil && err == nil) }
        }
    }
    private func findApp(_ name: String) -> URL? {
        let fm = FileManager.default
        let dirs = ["/Applications", "/System/Applications", "/System/Applications/Utilities", "/Applications/Utilities",
                    NSHomeDirectory() + "/Applications"]
        let want = name.lowercased().replacingOccurrences(of: ".app", with: "")
        for d in dirs {
            guard let items = try? fm.contentsOfDirectory(atPath: d) else { continue }
            for it in items where it.hasSuffix(".app") {
                let base = String(it.dropLast(4))
                let url = URL(fileURLWithPath: d).appendingPathComponent(it)
                let disp = (Bundle(url: url)?.localizedInfoDictionary?["CFBundleDisplayName"] as? String)
                    ?? (Bundle(url: url)?.infoDictionary?["CFBundleDisplayName"] as? String) ?? ""
                if base.lowercased() == want || disp.lowercased() == want || FileManager.default.displayName(atPath: url.path).lowercased()
                    .replacingOccurrences(of: ".app", with: "") == want {
                    return url
                }
            }
        }
        return nil
    }

    // MARK: press / click
    private func node(_ i: Int) -> Node? {
        nodesLock.lock(); defer { nodesLock.unlock() }
        return i >= 0 && i < lastNodes.count ? lastNodes[i] : nil
    }
    private func press(_ index: Int, _ gen: Int, pointer: String = "", seq: String = "") async throws -> JSON {
        try checkSeq(seq)
        if node(index) == nil { _ = try tree() }
        guard let n = node(index) else { throw MacError("没有序号 \(index) 的元素：先 mac_tree 再按") }
        let before = snapshot()
        try check(gen)
        let center = CGPoint(x: n.frame.midX, y: n.frame.midY)
        var method = "ax_press"
        let err = AXUIElementPerformAction(n.el, kAXPressAction as CFString)
        if err != .success {
            method = try clickAt(center, button: "left", count: 1, pointer: pointer)
        }
        var r = await after(before, ["method": method, "pressed": "\(n.role) \(n.label)".trimmingCharacters(in: .whitespaces)])
        if (r["changed"] as? Bool) == false && method == "ax_press" {   // an AXPress that did nothing: a click
            try check(gen)
            let how = try clickAt(center, button: "left", count: 1, pointer: pointer)
            method = "ax_press+" + how
            r = await after(before, ["method": method])
        }
        if (r["changed"] as? Bool) == false && (method.hasSuffix("bg") || method.hasSuffix("sl")) {   // v4.0.57: the app ignored the background click
            try check(gen)
            _ = try clickAt(center, button: "left", count: 1, pointer: "real")
            r = await after(before, ["method": method + "+real"])
        }
        return r
    }
    private func click(_ a: JSON, _ gen: Int) async throws -> JSON {
        guard let x = a.d("x"), let y = a.d("y") else { throw MacError("mac_click 要给 x、y") }
        let before = snapshot()
        try check(gen)
        let p = CGPoint(x: x, y: y)
        let button = a.s("button").isEmpty ? "left" : a.s("button")
        let count = max(1, min(3, a.i("count") ?? 1))
        let method = try clickAt(p, button: button, count: count, pointer: a.s("pointer"))
        var r = await after(before, ["method": method])
        // v4.0.57: a background single click that changed nothing (Electron, a canvas, an inactive text view) once more
        // with the real pointer; never for a double click (it would become a triple)
        if (method == "bg" || method == "sl") && count == 1 && (r["changed"] as? Bool) == false {
            try check(gen)
            _ = try clickAt(p, button: button, count: 1, pointer: "real")
            r = await after(before, ["method": "bg+real"])
        }
        return r
    }
    /// "bg" = posted to the window's app, the pointer stayed; "sl" = the same on the SkyLight route (Chromium);
    /// "real" = the real pointer moved and clicked
    @discardableResult
    private func clickAt(_ p: CGPoint, button: String, count: Int, pointer: String = "real") throws -> String {
        try refuseTarget(at: p)
        if bgClicks && pointer != "real" && Self.accessibilityOK {
            let r = BgPointer.click(at: p, button: button, count: count, skylight: { self.useSkyLight(pid: $0) })
            if r.ok { return r.route }
        }
        let right = button == "right"
        let down: CGEventType = right ? .rightMouseDown : .leftMouseDown
        let up: CGEventType = right ? .rightMouseUp : .leftMouseUp
        let btn: CGMouseButton = right ? .right : .left
        guard let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: btn) else {
            throw MacError("不能生成鼠标事件")
        }
        move.post(tap: .cghidEventTap)
        usleep(30_000)
        for c in 1...count {
            guard let d = CGEvent(mouseEventSource: nil, mouseType: down, mouseCursorPosition: p, mouseButton: btn),
                  let u = CGEvent(mouseEventSource: nil, mouseType: up, mouseCursorPosition: p, mouseButton: btn) else { continue }
            d.setIntegerValueField(.mouseEventClickState, value: Int64(c))
            u.setIntegerValueField(.mouseEventClickState, value: Int64(c))
            d.post(tap: .cghidEventTap)
            usleep(40_000)
            u.post(tap: .cghidEventTap)
            usleep(60_000)
        }
        return "real"
    }

    // MARK: type / keys
    private func typeAction(_ a: JSON, _ gen: Int) async throws -> JSON {
        let text = a.s("text")
        guard !text.isEmpty else { throw MacError("text 不能为空") }
        if a.i("index") != nil { try checkSeq(a.s("seq")) }
        let before = snapshot()
        if let i = a.i("index"), let n = node(i) {
            // v4.0.55: a real click first - a field inside a web page (Safari / Chrome) ignores AXFocused, so the typing
            // used to go nowhere; then select all and type over it (like the iPhone's ui_type)
            AXUIElementSetAttributeValue(n.el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
            if n.frame.width > 1 && n.frame.height > 1 {
                try clickAt(CGPoint(x: n.frame.midX, y: n.frame.midY), button: "left", count: 1)
                usleep(150_000)
            }
            if ["textField", "textArea", "searchField", "comboBox"].contains(n.role) {
                try post(keyCombo: "cmd+a")
                usleep(60_000)
            }
            usleep(80_000)
        }
        try check(gen)
        typeText(text, gen: gen)
        try check(gen)
        var extra: JSON = ["typed": text.count]
        if a.b("enter") {
            usleep(150_000)
            try post(keyCombo: "return")
            extra["enter"] = true
        }
        return await after(before, extra)
    }

    // MARK: v4.0.58 background typing / keys into an app that is not in front (SkyLight route)
    private func bgTarget(_ a: JSON) throws -> BgKeys.Target {
        guard SkyLight.available else { throw MacError("这台 Mac 不支持 SkyLight 后台输入（\(SkyLight.status)），去掉 app 改在前台输入") }
        guard skylightMode != "off" else {
            throw MacError("后台输入已关：在 Mac 菜单栏把「SkyLight 后台路线」改成「自动」或「所有 App」，或去掉 app 改在前台输入")
        }
        guard let t = BgKeys.find(app: a.s("app")) else { throw MacError("没找到正在运行的「\(a.s("app"))」窗口") }
        // v4.0.58 per-target safety (OpenSkydive #65): the app that would get the keys, not only the front one
        if let why = Safety.shared.targetRefusal(t.app) { throw MacError(why) }
        if t.app.processIdentifier == frontApp()?.processIdentifier {
            throw MacError("「\(t.app.localizedName ?? a.s("app"))」已经在最前面：去掉 app 直接输入")
        }
        guard useSkyLight(pid: t.app.processIdentifier) else {
            throw MacError("「\(t.app.localizedName ?? a.s("app"))」不是 Chrome / Electron 类 App，「自动」模式下不后台输入："
                           + "去掉 app 改在前台输入，或在菜单栏选「所有 App」")
        }
        return t
    }

    /// v4.0.58 per-target safety: a click or scroll at a point goes to the app whose window is under it, which may not be
    /// the front app (a background click never activates it). That app is checked against the same deny list.
    private func refuseTarget(at p: CGPoint) throws {
        guard let t = BgPointer.target(at: p), let app = NSRunningApplication(processIdentifier: t.pid),
              app.processIdentifier != frontApp()?.processIdentifier else { return }
        if let why = Safety.shared.targetRefusal(app) { throw MacError(why) }
    }
    private func bgType(_ a: JSON, _ gen: Int) async throws -> JSON {
        let text = a.s("text")
        guard !text.isEmpty else { throw MacError("text 不能为空") }
        let t = try bgTarget(a)
        try check(gen)
        let (ok, landed) = try BgKeys.type(t, text: text, enter: a.b("enter"), isCancelled: { self.generation != gen })
        let name = t.app.localizedName ?? a.s("app")
        if !ok && landed.isEmpty {
            throw MacError("后台没输进「\(name)」（它当前没有聚焦的输入框，或不接受后台输入）：先切到前台再用 mac_type")
        }
        var r: JSON = ["route": "skylight", "app": name, "front_unchanged": true, "verified": ok, "typed": text.count]
        if !ok { r["landed"] = String(landed.prefix(80)); r["note"] = "只输进了一部分，不要重发同样的字" }
        if a.b("enter") { r["enter"] = true }
        return r
    }
    private func bgKey(_ a: JSON, _ gen: Int) async throws -> JSON {
        let t = try bgTarget(a)
        try check(gen)
        BgKeys.key(t, combo: try keyEvents(a.s("keys")))
        return ["route": "skylight", "app": t.app.localizedName ?? a.s("app"), "keys": a.s("keys"),
                "front_unchanged": true, "verified": false]
    }

    /// unicode text through keyboard events (works for CJK and every layout), in small chunks
    private func typeText(_ text: String, gen: Int? = nil) {
        let units = Array(text.utf16)
        var i = 0
        while i < units.count {
            if let g = gen, g != generation { return }
            var end = min(i + 16, units.count)
            if end < units.count, UTF16.isLeadSurrogate(units[end - 1]) { end -= 1 }   // never split a surrogate pair
            var chunk = Array(units[i..<end])
            if let d = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
               let u = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) {
                d.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: &chunk)
                u.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: &chunk)
                d.post(tap: .cghidEventTap)
                u.post(tap: .cghidEventTap)
            }
            usleep(25_000)
            i = end
        }
    }

    private func keyAction(_ keys: String, _ gen: Int, holdMs: Int = 0) async throws -> JSON {
        let before = snapshot()
        try check(gen)
        if holdMs > 0 {
            // v4.0.56: press and hold (games: arrow keys / space); the key always comes back up, even on 停
            let (d, u) = try keyEvents(keys)
            d.post(tap: .cghidEventTap)
            defer { u.post(tap: .cghidEventTap) }
            var left = min(5000, holdMs)
            while left > 0 {
                try check(gen)
                let step = min(50, left)
                try? await Task.sleep(nanoseconds: UInt64(step) * 1_000_000)
                left -= step
            }
        } else {
            try post(keyCombo: keys)
        }
        return await after(before, ["keys": keys, "hold_ms": holdMs], wait: 0.5)
    }

    // MARK: drag (v4.0.56: the server smooths the key points into a dense path; here it is played back)
    static let modKeys: [String: (CGKeyCode, CGEventFlags)] = [
        "shift": (0x38, .maskShift), "cmd": (0x37, .maskCommand), "option": (0x3A, .maskAlternate), "ctrl": (0x3B, .maskControl),
    ]
    private func drag(_ a: JSON, _ gen: Int) async throws -> JSON {
        let raw = (a["path"] as? [Any]) ?? []
        var pts: [CGPoint] = []
        for p in raw {
            if let q = p as? [Any], q.count >= 2, let x = (q[0] as? NSNumber)?.doubleValue, let y = (q[1] as? NSNumber)?.doubleValue {
                pts.append(CGPoint(x: x, y: y))
            }
        }
        guard pts.count >= 2 else { throw MacError("mac_drag 要给 path（至少两个点）") }
        let dts = ((a["dts"] as? [Any]) ?? []).compactMap { ($0 as? NSNumber)?.intValue }
        let right = a.s("button") == "right"
        let btn: CGMouseButton = right ? .right : .left
        let downT: CGEventType = right ? .rightMouseDown : .leftMouseDown
        let dragT: CGEventType = right ? .rightMouseDragged : .leftMouseDragged
        let upT: CGEventType = right ? .rightMouseUp : .leftMouseUp
        var flags: CGEventFlags = []
        var mods: [CGKeyCode] = []
        for m in a.s("modifiers").lowercased().split(separator: "+") {
            if let mk = Self.modKeys[String(m)] { flags.insert(mk.1); mods.append(mk.0) }
        }
        let before = snapshot()
        try check(gen)
        func mouse(_ t: CGEventType, _ p: CGPoint) {
            if let e = CGEvent(mouseEventSource: nil, mouseType: t, mouseCursorPosition: p, mouseButton: btn) {
                e.flags = flags
                e.post(tap: .cghidEventTap)
            }
        }
        func key(_ code: CGKeyCode, _ down: Bool) {
            if let e = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) { e.flags = down ? flags : []; e.post(tap: .cghidEventTap) }
        }
        if let mv = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: pts[0], mouseButton: btn) {
            mv.post(tap: .cghidEventTap)
        }
        usleep(30_000)
        for c in mods { key(c, true) }
        mouse(downT, pts[0])
        var last = pts[0]
        defer {   // the button and the modifiers always come back up, even on 停
            mouse(upT, last)
            for c in mods.reversed() { key(c, false) }
        }
        let hold = max(0, min(1500, a.i("hold_ms") ?? 80))
        if hold > 0 { try? await Task.sleep(nanoseconds: UInt64(hold) * 1_000_000) }
        for i in 1..<pts.count {
            try check(gen)
            mouse(dragT, pts[i])
            last = pts[i]
            let dt = i - 1 < dts.count ? dts[i - 1] : 8
            usleep(useconds_t(max(2, min(200, dt)) * 1000))
        }
        usleep(40_000)
        return await after(before, ["points": pts.count], wait: 0.4)
    }

    static let keyCodes: [String: CGKeyCode] = [
        "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09,
        "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14,
        "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E,
        "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23, "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29,
        "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F, "`": 0x32,
        "return": 0x24, "enter": 0x24, "tab": 0x30, "space": 0x31, "delete": 0x33, "backspace": 0x33, "escape": 0x35,
        "esc": 0x35, "forwarddelete": 0x75, "home": 0x73, "end": 0x77, "pageup": 0x74, "pagedown": 0x79,
        "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
        "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60, "f6": 0x61, "f7": 0x62, "f8": 0x64, "f9": 0x65,
        "f10": 0x6D, "f11": 0x67, "f12": 0x6F,
    ]
    static let denied: Set<String> = ["ctrl+cmd+q", "opt+cmd+escape", "shift+cmd+q", "opt+shift+cmd+q"]

    func post(keyCombo: String) throws {
        let (d, u) = try keyEvents(keyCombo)
        d.post(tap: .cghidEventTap)
        usleep(30_000)
        u.post(tap: .cghidEventTap)
    }

    func keyEvents(_ keyCombo: String) throws -> (CGEvent, CGEvent) {
        var flags: CGEventFlags = []
        var main = ""
        var mods: [String] = []
        for p in keyCombo.lowercased().replacingOccurrences(of: " ", with: "").split(separator: "+", omittingEmptySubsequences: false) {
            let s = String(p)
            switch s {
            case "cmd", "command": flags.insert(.maskCommand); mods.append("cmd")
            case "ctrl", "control": flags.insert(.maskControl); mods.append("ctrl")
            case "opt", "option", "alt": flags.insert(.maskAlternate); mods.append("opt")
            case "shift": flags.insert(.maskShift); mods.append("shift")
            case "fn": flags.insert(.maskSecondaryFn); mods.append("fn")
            case "": main = "+"   // "cmd++"
            default: main = s
            }
        }
        let order = ["ctrl", "opt", "shift", "cmd", "fn"]
        let norm = (order.filter { mods.contains($0) } + [main]).joined(separator: "+")
        if Self.denied.contains(norm) { throw MacError("不允许按 \(norm)") }
        let code: CGKeyCode
        if let c = Self.keyCodes[main] {
            code = c
        } else if main == "+" {
            code = 0x18; flags.insert(.maskShift)
        } else {
            throw MacError("不认识的键 \(main)")
        }
        guard let d = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true),
              let u = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false) else { throw MacError("不能生成按键事件") }
        d.flags = flags
        u.flags = flags
        return (d, u)
    }

    // MARK: scroll
    /// v4.0.58 后台滚动: with x, y on a window the SkyLight mode covers, the wheel events go to that window's app on the
    /// SkyLight route (SkyLightScroll) and the real pointer stays put; "sl". A scroll that changed nothing there is done
    /// again with the real pointer ("sl+real"); without x, y, with the mode off or no SkyLight, the real pointer as
    /// before ("real").
    private func scroll(_ a: JSON, _ gen: Int) async throws -> JSON {
        let before = snapshot()
        let n = Int32(max(1, min(20, a.i("amount") ?? 5)))
        let dir = a.s("direction")
        guard ["up", "down", "left", "right"].contains(dir) else { throw MacError("direction 只能是 up/down/left/right") }
        var point: CGPoint?
        if let x = a.d("x"), let y = a.d("y") { point = CGPoint(x: x, y: y) }
        if let p = point { try refuseTarget(at: p) }
        let info: JSON = ["direction": dir, "amount": Int(n)]
        if let p = point, bgClicks, a.s("pointer") != "real", Self.accessibilityOK, let t = BgPointer.target(at: p),
           useSkyLight(pid: t.pid) {
            let local = CGPoint(x: p.x - t.bounds.minX, y: p.y - t.bounds.minY)
            // one wheel notch of the real scroll below = 3 lines, about 40 px
            if SkyLightScroll.scroll(pid: t.pid, windowID: t.windowID, global: p, local: local, direction: dir,
                                     pixels: Int(n) * 40, isCancelled: { self.generation != gen }) {
                try check(gen)
                let r = await after(before, info.merging(["method": "sl"]) { $1 }, wait: 0.35)
                if (r["changed"] as? Bool) != false { return r }
                try check(gen)
                try realScroll(dir, n, at: p, gen)
                return await after(before, info.merging(["method": "sl+real"]) { $1 }, wait: 0.35)
            }
        }
        try realScroll(dir, n, at: point, gen)
        return await after(before, info.merging(["method": "real"]) { $1 }, wait: 0.35)
    }
    private func realScroll(_ dir: String, _ n: Int32, at point: CGPoint?, _ gen: Int) throws {
        if let p = point,
           let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left) {
            move.post(tap: .cghidEventTap)
            usleep(40_000)
        }
        // direction = the content the user wants to see: down = what is below (the wheel goes negative)
        var dy: Int32 = 0, dx: Int32 = 0
        switch dir {
        case "down": dy = -1
        case "up": dy = 1
        case "right": dx = -1
        default: dx = 1
        }
        for _ in 0..<n {
            try check(gen)
            if let e = CGEvent(scrollWheelEvent2Source: nil, units: .line, wheelCount: 2, wheel1: dy * 3, wheel2: dx * 3, wheel3: 0) {
                e.post(tap: .cghidEventTap)
            }
            usleep(35_000)
        }
    }

    // MARK: screenshot
    private func screenshot(maxSide: Int, quality: Double) async throws -> JSON {
        guard let img = try await capture() else { throw MacError("截屏失败（检查「屏幕录制」授权）") }
        let screen = NSScreen.screens.first?.frame.size ?? CGSize(width: img.width, height: img.height)
        let side = CGFloat(max(img.width, img.height))
        let k = min(1.0, CGFloat(max(400, min(2400, maxSide))) / side)
        let w = Int(CGFloat(img.width) * k), h = Int(CGFloat(img.height) * k)
        guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
            throw MacError("截屏缩放失败")
        }
        ctx.interpolationQuality = .medium
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
        guard let scaled = ctx.makeImage() else { throw MacError("截屏缩放失败") }
        let rep = NSBitmapImageRep(cgImage: scaled)
        guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: max(0.3, min(0.95, quality))]) else {
            throw MacError("JPEG 编码失败")
        }
        let app = frontApp()
        return ["jpeg_b64": data.base64EncodedString(), "width": w, "height": h,
                "scale": Double(w) / Double(max(1, screen.width)), "screen": [Int(screen.width), Int(screen.height)],
                "foreground": app?.bundleIdentifier ?? "", "foreground_name": app?.localizedName ?? ""]
    }

    private func capture() async throws -> CGImage? {
        if #available(macOS 14.0, *) {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) ?? content.displays.first else { return nil }
            // never show aiw's own menu-bar panel in the frame
            let mine = content.applications.filter { $0.bundleIdentifier == Bundle.main.bundleIdentifier }
            let filter = SCContentFilter(display: display, excludingApplications: mine, exceptingWindows: [])
            let cfg = SCStreamConfiguration()
            cfg.width = display.width * 2
            cfg.height = display.height * 2
            cfg.showsCursor = true
            return try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
        }
        return legacyCapture()
    }

    @available(macOS, deprecated: 14.0)
    private func legacyCapture() -> CGImage? {
        CGWindowListCreateImage(CGRect.infinite, .optionOnScreenOnly, kCGNullWindowID, [.bestResolution])
    }
}
