import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ObjectiveC

/// v4.0.58 SkyLight 后台路线（菜单栏三档：自动 = Chrome / Electron，默认；所有 App；关）: background clicks, scrolls and
/// typing into Chromium views (Electron apps, Chrome / Edge / Brave) without moving the pointer or changing the front app. Chromium drops the public background
/// events BgPointer posts, so this route uses private SkyLight calls resolved with dlsym; when one is missing nothing
/// is posted and the caller keeps the public route / the real pointer.
///
/// Technique from OpenSkydive (https://github.com/Mars-CRM-Agent/OpenSkydive, MIT License, Copyright (c) 2026
/// OpenSkydive contributors; native/Sources/OSDNative/Pointer/SkyLight.swift, ChromiumClick.swift,
/// ElectronBackground.swift), itself after Cua Driver (https://github.com/trycua/cua, MIT License, Copyright (c) 2026
/// Cua AI, Inc.):
/// - `SLEventPostToPid` instead of CGEventPostToPid (it also marks the input live for Chromium / Catalyst);
/// - keyboard events carry an `SLSEventAuthenticationMessage` (macOS 15+ WindowServer requires it for Chromium);
/// - `SLPSPostEventRecordTo` tells only the target process that it became active and its window key; the user's front
///   app, key window and pointer stay as they were;
/// - a Chromium click: activated record, stamped mouseMoved, a primer down/up at (-1,-1) that opens Chromium's
///   user-activation gate, then the real down/up pair; fields 40 (pid), 51/91/92 (window), 58 (click group).
enum SkyLight {
    private typealias PostToPid = @convention(c) (pid_t, CGEvent) -> Void
    private typealias SetAuth = @convention(c) (CGEvent, UnsafeMutableRawPointer) -> Void
    private typealias SetWindowLocation = @convention(c) (CGEvent, Double, Double) -> Void
    private typealias PostRecord = @convention(c) (UnsafeRawPointer, UnsafeRawPointer) -> Int32
    private typealias MainConnection = @convention(c) () -> UInt32
    private typealias WindowOwner = @convention(c) (UInt32, UInt32, UnsafeMutablePointer<UInt32>) -> Int32
    private typealias ConnectionPSN = @convention(c) (UInt32, UnsafeMutableRawPointer) -> Int32
    private typealias AuthFactory = @convention(c) (UnsafeMutableRawPointer, UnsafeMutableRawPointer, UnsafeMutableRawPointer, Int32, UInt32) -> UnsafeMutableRawPointer?

    private static let loaded: Bool =
        dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_NOW) != nil
    private static func sym<T>(_ name: String, _: T.Type) -> T? {
        _ = loaded
        guard let p = dlsym(UnsafeMutableRawPointer(bitPattern: -2), name) else { return nil }
        return unsafeBitCast(p, to: T.self)
    }
    private static let postToPid = sym("SLEventPostToPid", PostToPid.self)
    private static let setAuth = sym("SLEventSetAuthenticationMessage", SetAuth.self)
    private static let setWindowLoc = sym("CGEventSetWindowLocation", SetWindowLocation.self)
    private static let postRecord = sym("SLPSPostEventRecordTo", PostRecord.self)
    private static let mainConnection = sym("CGSMainConnectionID", MainConnection.self)
    private static let windowOwner = sym("SLSGetWindowOwner", WindowOwner.self)
    private static let connectionPSN = sym("SLSGetConnectionPSN", ConnectionPSN.self)
    private static let msgSend = sym("objc_msgSend", AuthFactory.self)

    static var available: Bool { postToPid != nil }
    /// what is missing on this Mac, for the menu / errors
    static var status: String {
        if postToPid == nil { return "这台 Mac 没有 SLEventPostToPid" }
        if postRecord == nil { return "缺 SLPSPostEventRecordTo（只能发事件，不能后台激活窗口）" }
        return "可用"
    }

    static func post(_ event: CGEvent, to pid: pid_t, keyboard: Bool) {
        guard let postToPid else { event.postToPid(pid); return }
        if keyboard { attachAuthentication(event, pid: pid) }
        postToPid(pid, event)
    }

    @discardableResult
    static func setWindowLocation(_ event: CGEvent, _ point: CGPoint) -> Bool {
        guard let setWindowLoc else { return false }
        setWindowLoc(event, point.x, point.y)
        return true
    }

    private static func attachAuthentication(_ event: CGEvent, pid: pid_t) {
        let sel = NSSelectorFromString("messageWithEventRecord:pid:version:")
        guard let cls = NSClassFromString("SLSEventAuthenticationMessage"),
              class_respondsToSelector(object_getClass(cls), sel),
              let msgSend, let setAuth, let record = eventRecord(event) else { return }
        let clsPtr = Unmanaged.passUnretained(cls as AnyObject).toOpaque()
        guard let selPtr = UnsafeMutableRawPointer(bitPattern: UInt(bitPattern: unsafeBitCast(sel, to: Int.self))),
              let msg = msgSend(clsPtr, selPtr, record, pid, 0) else { return }
        setAuth(event, msg)
    }

    /// the SLSEventRecord * inside a CGEvent ({CFRuntimeBase, uint32_t, SLSEventRecord *}): offset 24 on 64-bit
    private static func eventRecord(_ event: CGEvent) -> UnsafeMutableRawPointer? {
        let base = Unmanaged.passUnretained(event).toOpaque()
        for offset in [24, 32, 16] {
            if let p = base.load(fromByteOffset: offset, as: UnsafeMutableRawPointer?.self) { return p }
        }
        return nil
    }

    @discardableResult
    static func postActivation(pid: pid_t, windowID: CGWindowID, active: Bool) -> Bool {
        var record = [UInt8](repeating: 0, count: 0xF8)
        record[0x04] = 0xF8
        record[0x08] = 0x0D   // NSEventTypeAppKitDefined
        withUnsafeBytes(of: windowID.littleEndian) { record.replaceSubrange(0x3C..<0x40, with: $0) }
        record[0x8A] = active ? 0x01 : 0x02
        return post(record: record, windowID: windowID)
    }

    /// the activated record, then the make-key pair: the window becomes key inside its app only (Monaco needs it)
    @discardableResult
    static func makeKey(pid: pid_t, windowID: CGWindowID) -> Bool {
        guard postActivation(pid: pid, windowID: windowID, active: true) else { return false }
        usleep(120_000)
        var ok = true
        for kind: UInt8 in [0x01, 0x02] {
            var record = [UInt8](repeating: 0, count: 0xF8)
            record[0x04] = 0xF8
            record[0x08] = kind
            record[0x3A] = 0x10
            for i in 0x20..<0x30 { record[i] = 0xFF }
            withUnsafeBytes(of: windowID.littleEndian) { record.replaceSubrange(0x3C..<0x40, with: $0) }
            ok = post(record: record, windowID: windowID) && ok
        }
        return ok
    }

    private static func post(record: [UInt8], windowID: CGWindowID) -> Bool {
        guard let postRecord, var psn = processSerialNumber(windowID: windowID) else { return false }
        let status = withUnsafeBytes(of: &psn) { p in record.withUnsafeBytes { postRecord(p.baseAddress!, $0.baseAddress!) } }
        return status == 0
    }

    private static func processSerialNumber(windowID: CGWindowID) -> (UInt32, UInt32)? {
        guard let mainConnection, let windowOwner, let connectionPSN else { return nil }
        var owner: UInt32 = 0
        guard windowOwner(mainConnection(), windowID, &owner) == 0, owner != 0 else { return nil }
        var psn: (UInt32, UInt32) = (0, 0)
        guard withUnsafeMutableBytes(of: &psn, { connectionPSN(owner, $0.baseAddress!) }) == 0 else { return nil }
        return psn
    }

    // MARK: Chromium detection
    private static var chromiumCache: [pid_t: Bool] = [:]
    private static let cacheLock = NSLock()
    private static let chromiumFrameworks = ["Electron Framework.framework", "Google Chrome Framework.framework",
                                             "Chromium Framework.framework", "Microsoft Edge Framework.framework",
                                             "Brave Browser Framework.framework", "Chromium Embedded Framework.framework",
                                             "Vivaldi Framework.framework", "Opera Framework.framework"]
    /// an Electron app or a Chromium browser (its bundle ships one of the Chromium frameworks)
    /// v4.0.58: also a stub-launched Electron app (Discord's updater stub keeps Electron in the versioned bundle that owns
    /// executableURL, not in the outer /Applications bundle), Contents/Resources/electron.icns, or a Chromium renderer
    /// child process - after OpenSkydive v0.1.22 AppResolver.isElectron (MIT, see the header above).
    static func isChromium(pid: pid_t) -> Bool {
        cacheLock.lock()
        if let v = chromiumCache[pid] { cacheLock.unlock(); return v }
        cacheLock.unlock()
        var v = false
        if let app = NSRunningApplication(processIdentifier: pid) {
            var roots: [URL] = []
            if let url = app.bundleURL { roots.append(url) }
            if let exe = app.executableURL {
                var cur = exe.deletingLastPathComponent()
                while cur.path != "/" && cur.path.count > 1 {
                    if cur.pathExtension == "app" { if !roots.contains(cur) { roots.append(cur) }; break }
                    cur = cur.deletingLastPathComponent()
                }
            }
            for url in roots where !v {
                let names = (try? FileManager.default.contentsOfDirectory(atPath: url.appendingPathComponent("Contents/Frameworks").path)) ?? []
                v = names.contains { chromiumFrameworks.contains($0)
                    || ($0.hasSuffix(" Framework.framework") && ($0.contains("Chrom") || $0.contains("Electron"))) }
                    || FileManager.default.fileExists(atPath: url.appendingPathComponent("Contents/Resources/electron.icns").path)
            }
            if !v { v = hasRendererChild(pid: pid) }
        }
        cacheLock.lock()
        if chromiumCache.count > 64 { chromiumCache.removeAll() }
        chromiumCache[pid] = v
        cacheLock.unlock()
        return v
    }

    private static func hasRendererChild(pid: pid_t) -> Bool {
        var kids = [pid_t](repeating: 0, count: 64)
        let bytes = proc_listchildpids(pid, &kids, Int32(kids.count * MemoryLayout<pid_t>.stride))
        let n = min(kids.count, Int(bytes) / MemoryLayout<pid_t>.stride)
        guard n > 0 else { return false }
        var buf = [CChar](repeating: 0, count: 4096)
        for i in 0..<n {
            guard proc_pidpath(kids[i], &buf, UInt32(buf.count)) > 0 else { continue }
            let path = String(cString: buf)
            if path.contains("Helper (Renderer).app") || path.contains("Electron Framework") { return true }
        }
        return false
    }
}

/// Background left click into a Chromium view on the SkyLight route (see SkyLight above).
enum ChromiumClick {
    private struct Step { let type: CGEventType; let offscreen: Bool; let clickState: Int64; let phase: Int64; let delayMs: UInt32 }

    /// false = nothing was posted (the route is unavailable)
    static func click(pid: pid_t, windowID: CGWindowID, global: CGPoint, local: CGPoint, count: Int) -> Bool {
        guard SkyLight.available else { return false }
        let activated = SkyLight.postActivation(pid: pid, windowID: windowID, active: true)
        usleep(50_000)
        defer { if activated { SkyLight.postActivation(pid: pid, windowID: windowID, active: false) } }
        let source = CGEventSource(stateID: .hidSystemState)
        let group = Int64(DispatchTime.now().uptimeNanoseconds % 1_000_000_000)
        var steps = [Step(type: .mouseMoved, offscreen: false, clickState: 0, phase: 2, delayMs: 15),
                     Step(type: .leftMouseDown, offscreen: true, clickState: 1, phase: 1, delayMs: 1),
                     Step(type: .leftMouseUp, offscreen: true, clickState: 1, phase: 2, delayMs: 100)]
        let pairs = min(max(count, 1), 2)
        for i in 1...pairs {
            steps.append(Step(type: .leftMouseDown, offscreen: false, clickState: Int64(i), phase: 3, delayMs: 1))
            steps.append(Step(type: .leftMouseUp, offscreen: false, clickState: Int64(i), phase: 3, delayMs: i < pairs ? 80 : 0))
        }
        for s in steps {
            let at = s.offscreen ? CGPoint(x: -1, y: -1) : global
            guard let ev = CGEvent(mouseEventSource: source, mouseType: s.type, mouseCursorPosition: at, mouseButton: .left) else {
                return false
            }
            for (f, v) in [(0, s.phase), (1, s.clickState), (3, 0), (7, 3), (40, Int64(pid)), (51, Int64(windowID)),
                           (91, Int64(windowID)), (92, Int64(windowID)), (58, group)] as [(UInt32, Int64)] {
                ev.setIntegerValueField(unsafeBitCast(f, to: CGEventField.self), value: v)
            }
            ev.flags = []
            SkyLight.setWindowLocation(ev, s.offscreen ? CGPoint(x: -1, y: -1) : local)
            SkyLight.post(ev, to: pid, keyboard: false)
            if s.delayMs > 0 { usleep(s.delayMs * 1000) }
        }
        return true
    }
}

/// Background typing and keys into a named app that is not in front (mac_type / mac_key with `app`), on the SkyLight
/// route: the app's window is made key inside that app only, its focused editable element gets the text as authenticated
/// key events, and the text is read back through AX. Nothing is resent when only part of it landed.
enum BgKeys {
    struct Target { let app: NSRunningApplication; let windowID: CGWindowID }

    static func find(app name: String) -> Target? {
        let q = name.lowercased().trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { return nil }
        let apps = NSWorkspace.shared.runningApplications.filter { $0.activationPolicy == .regular }
        let hit = apps.first { ($0.bundleIdentifier ?? "").lowercased() == q || ($0.localizedName ?? "").lowercased() == q }
            ?? apps.first { ($0.localizedName ?? "").lowercased().contains(q) }
        guard let a = hit, let win = mainWindow(pid: a.processIdentifier) else { return nil }
        return Target(app: a, windowID: win)
    }

    /// the app's front-most normal window (layer 0), on screen or not
    static func mainWindow(pid: pid_t) -> CGWindowID? {
        guard let info = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else { return nil }
        for w in info {
            guard (w[kCGWindowOwnerPID as String] as? Int).map({ pid_t($0) }) == pid,
                  (w[kCGWindowLayer as String] as? Int) == 0,
                  let num = w[kCGWindowNumber as String] as? Int,
                  let bd = w[kCGWindowBounds as String] as? NSDictionary,
                  let r = CGRect(dictionaryRepresentation: bd as CFDictionary), r.width > 50, r.height > 50 else { continue }
            return CGWindowID(num)
        }
        return nil
    }

    private static func axStr(_ el: AXUIElement, _ name: String) -> String {
        var v: AnyObject?
        guard AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success else { return "" }
        return (v as? String) ?? ""
    }

    /// Chromium builds its accessibility tree only when asked
    private static func enableAX(_ appEl: AXUIElement) {
        AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
    }

    private static func focused(_ appEl: AXUIElement) -> AXUIElement? {
        var v: AnyObject?
        guard AXUIElementCopyAttributeValue(appEl, kAXFocusedUIElementAttribute as CFString, &v) == .success,
              let o = v, CFGetTypeID(o) == AXUIElementGetTypeID() else { return nil }
        return (o as! AXUIElement)
    }

    private static func keyEvent(_ down: Bool, win: CGWindowID, code: CGKeyCode, flags: CGEventFlags, text: String?) -> CGEvent? {
        var nsFlags: NSEvent.ModifierFlags = []
        if flags.contains(.maskShift) { nsFlags.insert(.shift) }
        if flags.contains(.maskCommand) { nsFlags.insert(.command) }
        if flags.contains(.maskAlternate) { nsFlags.insert(.option) }
        if flags.contains(.maskControl) { nsFlags.insert(.control) }
        let chars = text ?? ""
        let ev = NSEvent.keyEvent(with: down ? .keyDown : .keyUp, location: .zero, modifierFlags: nsFlags,
                                  timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: Int(win), context: nil,
                                  characters: chars, charactersIgnoringModifiers: chars, isARepeat: false, keyCode: code)?.cgEvent
            ?? CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)
        guard let e = ev else { return nil }
        e.flags = flags
        if let t = text, !t.isEmpty {
            var u = Array(t.utf16)
            e.keyboardSetUnicodeString(stringLength: u.count, unicodeString: &u)
        }
        return e
    }

    private static func send(_ t: Target, code: CGKeyCode, flags: CGEventFlags = [], text: String? = nil) {
        let pid = t.app.processIdentifier
        if let d = keyEvent(true, win: t.windowID, code: code, flags: flags, text: text) { SkyLight.post(d, to: pid, keyboard: true) }
        usleep(5_000)
        if let u = keyEvent(false, win: t.windowID, code: code, flags: flags, text: text) { SkyLight.post(u, to: pid, keyboard: true) }
        usleep(5_000)
    }

    private static func withKeyWindow(_ t: Target, _ body: () throws -> Void) rethrows {
        let pid = t.app.processIdentifier
        let ok = SkyLight.makeKey(pid: pid, windowID: t.windowID)
        usleep(50_000)
        defer { if ok { SkyLight.postActivation(pid: pid, windowID: t.windowID, active: false) } }
        try body()
    }

    /// returns (verified, landed text)
    static func type(_ t: Target, text: String, enter: Bool, isCancelled: () -> Bool) throws -> (Bool, String) {
        let appEl = AXUIElementCreateApplication(t.app.processIdentifier)
        AXUIElementSetMessagingTimeout(appEl, 1.0)
        enableAX(appEl)
        var before = ""
        var el: AXUIElement?
        try withKeyWindow(t) {
            el = focused(appEl)
            before = el.map { axStr($0, kAXValueAttribute as String) } ?? ""
            for ch in text {
                if isCancelled() { throw MacError("已按用户要求停止") }
                switch ch {
                case "\n", "\r": send(t, code: 0x24)
                case "\t": send(t, code: 0x30)
                default:
                    let s = String(ch)
                    let code = MacControl.keyCodes[s.lowercased()] ?? 0
                    send(t, code: s.count == 1 && ch.isASCII ? code : 0,
                         flags: ch.isUppercase && ch.isASCII ? .maskShift : [], text: s)
                }
            }
            if enter { usleep(150_000); send(t, code: 0x24) }
        }
        guard let el else { return (false, "") }
        // readback (Chromium updates AXValue a little later)
        let deadline = Date().addingTimeInterval(0.9)
        var after = before
        repeat {
            after = axStr(el, kAXValueAttribute as String)
            if after.contains(text) && after != before { return (true, text) }
            usleep(30_000)
        } while Date() < deadline
        if after == before { return (false, "") }
        let landed = after.hasPrefix(before) ? String(after.dropFirst(before.count)) : after
        return (false, landed)
    }

    static func key(_ t: Target, combo: (CGEvent, CGEvent)) {
        let pid = t.app.processIdentifier
        withKeyWindow(t) {
            for e in [combo.0, combo.1] {
                e.setIntegerValueField(unsafeBitCast(UInt32(51), to: CGEventField.self), value: Int64(t.windowID))
                SkyLight.post(e, to: pid, keyboard: true)
                usleep(30_000)
            }
            usleep(60_000)
        }
    }
}

/// v4.0.58 后台滚动: the pixel ticks of one background scroll (after OpenSkydive v0.1.22 ScrollDelta, MIT, see the header
/// of this file). A wheel event of 60 px at most per tick, so WKWebView / Chromium treat it like a wheel or trackpad, not
/// one jump. direction = the content the user wants to see: down = negative dy, right = negative dx.
enum ScrollPlan {
    static let maxTick = 60
    static func ticks(direction: String, pixels: Int) -> [(dx: Int32, dy: Int32)] {
        let total = max(1, min(4000, pixels))
        let steps = max(1, (total + maxTick - 1) / maxTick)
        let d = direction.lowercased()
        guard ["up", "down", "left", "right"].contains(d) else { return [] }
        let sign: Int32 = (d == "up" || d == "left") ? 1 : -1
        let horizontal = d == "left" || d == "right"
        var out: [(dx: Int32, dy: Int32)] = []
        var left = total
        for i in 0..<steps {
            let mag = Int32((left + (steps - i) - 1) / (steps - i))
            left -= Int(mag)
            out.append(horizontal ? (dx: sign * mag, dy: 0) : (dx: 0, dy: sign * mag))
        }
        return out
    }
}

/// v4.0.58 后台滚动 on the SkyLight route: pixel scroll-wheel events posted to the window's app with SLEventPostToPid,
/// a window-local location and that process's own activation record, so the user's real pointer, front app and key
/// window stay as they were. Technique from OpenSkydive v0.1.22 (native/Sources/OSDNative/Pointer/SkyLightScroll.swift,
/// MIT License, Copyright (c) 2026 OpenSkydive contributors), after Cua Driver (MIT, Copyright (c) 2026 Cua AI, Inc.):
/// CGEventPostToPid drops scrollWheel for a background window on recent macOS; SLEventPostToPid with fields 40 (pid) and
/// 51/91/92 (window) plus CGEventSetWindowLocation delivers it. Their technique is general (WKWebView, Tauri, Electron,
/// Catalyst lists); MacControl.scroll uses it for the windows the SkyLight mode covers and checks the tree afterwards.
enum SkyLightScroll {
    /// false = SkyLight is missing or no event could be made (the caller scrolls with the real pointer)
    static func scroll(pid: pid_t, windowID: CGWindowID, global: CGPoint, local: CGPoint, direction: String, pixels: Int,
                       isCancelled: () -> Bool = { false }) -> Bool {
        guard SkyLight.available else { return false }
        let ticks = ScrollPlan.ticks(direction: direction, pixels: pixels)
        guard !ticks.isEmpty else { return false }
        let activated = SkyLight.postActivation(pid: pid, windowID: windowID, active: true)
        usleep(30_000)
        defer { if activated { SkyLight.postActivation(pid: pid, windowID: windowID, active: false) } }
        let source = CGEventSource(stateID: .hidSystemState)
        if let mv = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: global, mouseButton: .left) {
            stamp(mv, pid: pid, windowID: windowID, local: local)
            SkyLight.post(mv, to: pid, keyboard: false)
            usleep(15_000)
        }
        for (i, t) in ticks.enumerated() {
            if isCancelled() { return i > 0 }
            guard let ev = CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 2, wheel1: t.dy, wheel2: t.dx, wheel3: 0) else {
                return i > 0
            }
            ev.location = global
            stamp(ev, pid: pid, windowID: windowID, local: local)
            SkyLight.post(ev, to: pid, keyboard: false)
            if i + 1 < ticks.count { usleep(12_000) }
        }
        return true
    }

    private static func stamp(_ ev: CGEvent, pid: pid_t, windowID: CGWindowID, local: CGPoint) {
        for (f, v) in [(40, Int64(pid)), (51, Int64(windowID)), (91, Int64(windowID)), (92, Int64(windowID))] as [(UInt32, Int64)] {
            ev.setIntegerValueField(unsafeBitCast(f, to: CGEventField.self), value: v)
        }
        SkyLight.setWindowLocation(ev, local)
    }
}
