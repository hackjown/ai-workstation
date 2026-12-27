import Foundation
import UIKit
import SwiftUI
import AVFoundation
import IOSurface
import Darwin

/// v4.0.7 ui.control「控制 iPhone 界面（巨魔）」: the agent reads the frontmost app's accessibility tree, taps / types /
/// swipes / presses keys, opens apps by bundle id and grabs the whole screen. TrollStore installs keep the private
/// entitlements in apps/ios/entitlements.plist (ldid -S), which is what makes these private APIs answer:
///   AX tree     AXRuntime AXUIElement* (cross-process, numeric attributes 2001 label / 2003 frame / 2004 traits /
///               2006 value / 3022 explorerElements / 5001 children) after _AXSSetAutomationEnabled(1);
///               ObjC AXElement.primaryApp as the fallback          — com.apple.accessibility.api
///   touch/keys  IOHIDEventSystemClientDispatchEvent with synthetic digitizer / keyboard events
///                                                                  — com.apple.private.hid.client.event-dispatch
///   open app    LSApplicationWorkspace → SBSLaunchApplicationWithIdentifier → FBSSystemService → URL scheme, each
///               verified by the foreground bundle (v4.0.9; no "installed?" check)   — com.apple.springboard.launchapplications
///   AX actions  AXElement press / activate (ui_tap index), insertText: / AX value (ui_type) — before touch / paste (v4.0.9)
///   screenshot  CARenderServerRenderDisplay into an IOSurface      — com.apple.QuartzCore.global-capture
/// Every private symbol is looked up at run time (dlopen / dlsym / NSClassFromString); a missing one is a clear
/// error, never a crash. Outside TrollStore (no private entitlements) `available` is false and the capability is hidden.
/// Sources and the design (incl. the background keep-alive and the root-helper alternative): docs/ios-ui-control-research.md
final class UIControl {
    static let shared = UIControl()
    struct Fail: LocalizedError { let msg: String; var errorDescription: String? { msg } }

    private let q = DispatchQueue(label: "aiw.uicontrol", qos: .userInitiated)
    private let senderLock = NSLock()
    private static let RTLD_DEFAULT_ = UnsafeMutableRawPointer(bitPattern: -2)
    private static let bootSendersKey = "uictl_boot_senders"

    /// v4.0.80 / v4.0.82: kernel boot timestamp tag (v3 prefix purges older non-multitouch 0x100000918 ordering) —
    /// stays constant across app restarts/IPA upgrades on the same phone boot, and resets whenever iOS reboots.
    static let bootTag: String = {
        var bt = timeval(tv_sec: 0, tv_usec: 0)
        var sz = MemoryLayout<timeval>.size
        if sysctlbyname("kern.boottime", &bt, &sz, nil, 0) == 0, bt.tv_sec > 0 {
            return "v3-\(bt.tv_sec / 60)"
        }
        let approx = Int(Date().timeIntervalSince1970 - ProcessInfo.processInfo.systemUptime) / 120
        return "v3-up\(approx)"
    }()

    // ------------------------------------------------------------------ environment
    /// TrollStore puts a `_TrollStore` (or `_TrollStoreLite`) marker next to the .app it installed
    let isTrollStore: Bool
    /// the entitlements really reached the running process (a sideload / AltStore re-sign strips them)
    let hasHIDEntitlement: Bool, hasAXEntitlement: Bool, hasCaptureEntitlement: Bool
    /// shown in 设置 › 设备能力 and announced to the server only when true
    var available: Bool { isTrollStore || hasHIDEntitlement }

    private init() {
        let dir = Bundle.main.bundleURL.deletingLastPathComponent()
        isTrollStore = ["_TrollStore", "_TrollStoreLite"].contains { FileManager.default.fileExists(atPath: dir.appendingPathComponent($0).path) }
        hasHIDEntitlement = Self.entitlement("com.apple.private.hid.client.event-dispatch")
        hasAXEntitlement = Self.entitlement("com.apple.accessibility.api")
        hasCaptureEntitlement = Self.entitlement("com.apple.QuartzCore.global-capture")
        loadBootSenders()
        if isTrollStore || hasHIDEntitlement {
            // v4.0.81 / v4.0.82: attach HID Monitor client AFTER UIApplication / UIEventFetcher finishes initializing on main run loop
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
                self?.startTouchMonitor()
            }
        }
    }

    var status: [String: Any] {
        ["trollstore": isTrollStore, "hid": hasHIDEntitlement, "ax": hasAXEntitlement, "capture": hasCaptureEntitlement,
         "ios": UIDevice.current.systemVersion, "keepalive": KeepAlive.shared.running,
         "touch_sender": UserDefaults.standard.string(forKey: "uictl_sender") ?? "auto", "touch_coords": touchCoords,
         "touch_calibrated": touchCalibrated, "canvas": 1,   // v4.0.23: ui_draw / ui_drag / ui_pinch + region_change
         "selftest": UserDefaults.standard.string(forKey: "uictl_selftest_summary") ?? ""]
    }
    static func hex(_ v: UInt64) -> String { String(format: "0x%016llX", v) }

    private static func entitlement(_ key: String) -> Bool {
        typealias Create = @convention(c) (CFAllocator?) -> UnsafeMutableRawPointer?
        typealias Copy = @convention(c) (UnsafeMutableRawPointer, CFString, UnsafeMutableRawPointer?) -> Unmanaged<CFTypeRef>?
        _ = dlopen("/System/Library/Frameworks/Security.framework/Security", RTLD_NOW)
        guard let c: Create = sym("SecTaskCreateFromSelf"), let v: Copy = sym("SecTaskCopyValueForEntitlement"),
              let task = c(nil) else { return false }
        defer { Unmanaged<AnyObject>.fromOpaque(task).release() }
        guard let val = v(task, key as CFString, nil)?.takeRetainedValue() else { return false }
        return (val as? NSNumber)?.boolValue ?? true
    }

    static func sym<T>(_ name: String, _ libs: [String] = []) -> T? {
        for l in libs { _ = dlopen(l, RTLD_NOW | RTLD_GLOBAL) }
        guard let p = dlsym(RTLD_DEFAULT_, name) else { return nil }
        return unsafeBitCast(p, to: T.self)
    }

    /// Run synchronously on the main thread (re-entrant safe if already on main).
    private func onMain<T>(_ body: () -> T) -> T {
        if Thread.isMainThread { return body() }
        return DispatchQueue.main.sync(execute: body)
    }

    /// Run `body` inside Objective-C `@try/@catch` (optionally on main thread), never letting an NSException abort the app.
    private func safeObjC<T>(onMainThread: Bool = false, _ body: () -> T) -> (T?, String?) {
        var result: T?
        var nsErr: NSString?
        if onMainThread && !Thread.isMainThread {
            DispatchQueue.main.sync {
                _ = AIWObjCTry({ result = body() }, &nsErr)
            }
        } else {
            _ = AIWObjCTry({ result = body() }, &nsErr)
        }
        return (result, nsErr as String?)
    }

    /// screen in points (what the AX frames and the tools use), portrait
    var screen: CGSize {
        onMain {
            let b = UIScreen.main.bounds.size
            return CGSize(width: min(b.width, b.height), height: max(b.width, b.height))
        }
    }
    var nativeScale: Double { onMain { Double(UIScreen.main.nativeScale) } }
    private var nativeBoundsSize: CGSize { onMain { UIScreen.main.nativeBounds.size } }

    // ------------------------------------------------------------------ dispatch
    private var ticket: ScreenTicket?   // accessed only on q
    private var liveAction: Bool { !(ticket?.intent ?? "").isEmpty }

    func checkScreenAction() throws {
        guard let ticket = ticket else { return }
        if ticket.stopped { throw Fail(msg: "已停止或指令已过期") }
        if !ticket.foreground.isEmpty && ticket.foreground != frontBundle() {
            throw Fail(msg: "STALE 前台应用已改变，请重新查看")
        }
        let sz = screen
        if ticket.size.count == 2 && ticket.size != [Double(sz.width), Double(sz.height)] {
            throw Fail(msg: "STALE 屏幕尺寸已改变，请重新查看")
        }
    }

    func run(_ tool: String, _ a: [String: Any], ticket: ScreenTicket? = nil) async throws -> [String: Any] {
        guard available else { throw Fail(msg: "这个安装包不是巨魔（TrollStore）安装的，没有界面控制所需的私有权限") }
        if let why = PhoneSafety.precheck(tool, a, front: { self.frontBundle() }) { throw Fail(msg: why) }   // v4.0.23 安全限制
        return try await withCheckedThrowingContinuation { (c: CheckedContinuation<[String: Any], Error>) in
            q.async {
                self.ticket = ticket
                defer { self.ticket = nil }
                do {
                    if Self.actionTools.contains(tool) { try self.checkScreenAction() }
                    if ticket?.stopped == true { throw Fail(msg: "已取消") }
                    c.resume(returning: try self.runSync(tool, a))
                } catch { c.resume(throwing: error) }
            }
        }
    }

    /// v4.0.9: tools that act on the screen; each is followed by a verification read (changed / foreground / tree)
    static let actionTools: Set<String> = ["ui_open_app", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_draw", "ui_drag", "ui_pinch"]

    private func runSync(_ tool: String, _ a: [String: Any]) throws -> [String: Any] {
        KeepAlive.shared.touchScreenAwake()
        switch tool {
        case "ui_tree": return try tree(maxDepth: Self.int(a["max_depth"]) ?? 25, maxNodes: Self.int(a["max_nodes"]) ?? 300)
        case "ui_screenshot":
            // v4.0.61: space=points -> the image is exactly screen points (scale 1), so a position read off the image is
            // the x / y ui_tap takes; the model no longer divides by scale (12-23 it mixed the two up in WeChat)
            let pts = (a["space"] as? String) == "points"
            let side = pts ? Int(max(screen.width, screen.height).rounded()) : (Self.int(a["max_side"]) ?? 1280)
            return try screenshot(maxSide: side, quality: DeviceBridge.number(a["quality"]) ?? (pts ? 0.8 : 0.7))
        case "ui_selftest": return selfTestSync(remote: true)
        case "ui_cache_scan": return try cacheScanSync()
        case "ui_cache_clean": return try cacheCleanSync(a)
        default: break
        }
        guard Self.actionTools.contains(tool) else { throw Fail(msg: "不支持的界面工具 \(tool)") }
        let verify = (a["verify"] as? Bool) ?? true
        let cpre = canvasPre(tool, a)   // v4.0.23 画面模式 (CanvasGestures.swift): full-detail pixels before the action
        if tool == "ui_tap" { var r = try tapVerified(a, verify: verify); canvasPost(cpre, &r); return r }
        let isGesture = ["ui_swipe", "ui_drag", "ui_draw", "ui_pinch"].contains(tool)
        let pre = verify ? (isGesture ? pixelSnapshot() : snapshot(store: false)) : nil
        activePref = pre.flatMap { prefFor($0.fg) }   // v4.0.67 / v4.0.79: session-verified touch identity or lastWorkingPref
        defer { activePref = nil }
        try checkScreenAction()
        var r: [String: Any]
        switch tool {
        case "ui_open_app": r = try openApp(a["bundle_id"] as? String ?? "", url: a["url"] as? String, name: a["app"] as? String)
        case "ui_type": r = try type(a)
        case "ui_swipe": r = try swipe(a)
        case "ui_draw": r = try drawStrokes(a)
        case "ui_drag": r = try dragPath(a)
        case "ui_pinch": r = try pinch(a)
        default: r = try key(a["key"] as? String ?? "")
        }
        if let pre = pre {
            let fgAfter = frontBundle() ?? pre.fg
            // v4.0.80: WeChat/Douyin swipe & drag skip blocking 400ms post-AX query and exit waitStable as soon as scroll starts
            let fastScroll = ["ui_swipe", "ui_drag"].contains(tool)
            let pxOnly = fastScroll && Self.noRecursiveWalkApps.contains(fgAfter)
            let wantWait = (tool == "ui_open_app" && !Self.noRecursiveWalkApps.contains(fgAfter)) ? Self.openContentWait : 0
            let wSec = tool == "ui_open_app" ? 0.15 : (fastScroll ? 0.12 : 0.25)
            r.merge(verifyAfter(pre, wait: wSec, contentWait: wantWait, pixelsOnly: pxOnly, fastScroll: fastScroll)) { old, _ in old }
        }
        if tool == "ui_open_app", r["method"] as? String == "already_front" {
            // v4.0.61: the app was already in front: nothing to change, not a failed injection
            r["changed"] = true
            r["already_front"] = true
            r.removeValue(forKey: "note"); r.removeValue(forKey: "warning")
        }
        canvasPost(cpre, &r)
        // v4.0.68 / v4.0.80: record working touch route+sender across apps; if unchanged, drop poisoned pref and retry
        // across all distinct touch senders (helper first), stripping stale failure notes on success.
        let own = Bundle.main.bundleIdentifier ?? ""
        if let pre = pre, ["ui_drag", "ui_draw", "ui_swipe"].contains(tool), pre.fg != own {
            if r["changed"] as? Bool == true {
                rememberWorkingPref(app: pre.fg, route: lastRoute, sender: lastSender)
            } else if r["changed"] as? Bool == false {
                invalidatePref(app: pre.fg)
                let fastScroll = ["ui_swipe", "ui_drag"].contains(tool)
                let pxOnly = fastScroll && Self.noRecursiveWalkApps.contains(pre.fg)
                let origRoute = lastRoute
                let origSender = lastSender
                var won = false
                var tried = ["\(lastRoute)/\(Self.hex(lastSender))"]
                for (rt, sid) in retryCandidates(excluding: (lastRoute, lastSender)).prefix(8) {
                    try checkScreenAction()
                    activePref = (rt, sid)
                    let retryRes: [String: Any]
                    switch tool {
                    case "ui_draw": retryRes = try drawStrokes(a)
                    case "ui_drag": retryRes = try dragPath(a)
                    default: retryRes = try swipe(a)
                    }
                    var again = verifyAfter(pre, wait: 0.14, settleLimit: 0.25, pixelsOnly: pxOnly, fastScroll: fastScroll)
                    canvasPost(cpre, &again)
                    tried.append("\(lastRoute)/\(Self.hex(sid))")
                    if again["changed"] as? Bool == true {
                        r.removeValue(forKey: "note")
                        r.removeValue(forKey: "warning")
                    }
                    r.merge(retryRes) { _, b in b }
                    r.merge(again) { _, b in b }
                    r["route"] = lastRoute
                    r["sender"] = Self.hex(sid)
                    if again["changed"] as? Bool == true {
                        won = true
                        rememberWorkingPref(app: pre.fg, route: lastRoute, sender: sid)
                        AiwDiag.log("界面", "\(pre.fg) 里拖动/滑动改用 \(lastRoute) / sender \(Self.hex(sid)) 后生效，已记住")
                        break
                    }
                }
                if !won {
                    r["route"] = origRoute
                    r["sender"] = Self.hex(origSender)
                }
                r["tried"] = tried.joined(separator: ",")
            }
        }
        return r
    }
    static func int(_ v: Any?) -> Int? { DeviceBridge.number(v).map { Int($0) } }

    // ------------------------------------------------------------------ v4.0.22 自动解锁 (AutoUnlock.swift)
    /// v4.0.23 unlock-fix: what one lock-screen read saw. `nodes` stay in the caller (never stored as lastNodes, never
    /// logged); the rest (process, pid, source, counts) is diagnostics without any secret or coordinate.
    struct LockRead {
        var nodes: [(label: String, frame: CGRect)] = []
        var process = ""      // the process whose AX tree was read: "SpringBoard (com.apple.springboard)" on the lock screen
        var pid: Int32 = 0
        var source = ""       // springboard:explorerElements | axelement:systemApplication | front:… (fallback)
        var front = ""        // SBSCopyFrontmostApplicationDisplayIdentifier at the time (the app under the lock screen)
        var error = ""
        var partial = false
    }
    /// v4.0.23 unlock-fix: the lock screen and the passcode keypad belong to SpringBoard, not to the frontmost app.
    /// 4.0.22 read "the app at the screen centre" / AXElement.primaryApp, which on a locked phone can answer the app
    /// under the lock screen (or aiw itself) - then the keypad is never seen. Order now:
    ///   1. SpringBoard by pid (proc_listallpids + proc_name, AXUIElementCreateApplication(pid))
    ///   2. AXRuntime's ObjC AXElement.systemApplication (= SpringBoard)
    ///   3. the 4.0.22 path (app at position / primaryApp), marked "front:" in `source`
    /// Bigger limits than a normal read (the lock screen has widgets / notifications before the keypad's keys).
    static let lockMaxNodes = 500, lockMaxDepth = 30
    static let lockBudget: Double = 3.0
    func lockScreenRead() async -> LockRead {
        guard available else { var r = LockRead(); r.error = "没有巨魔权限"; return r }
        return await withCheckedContinuation { (c: CheckedContinuation<LockRead, Never>) in
            q.async { c.resume(returning: self.lockReadSync()) }
        }
    }
    /// compat (4.0.22 callers): nodes only
    func lockScreenNodes() async throws -> [(label: String, frame: CGRect)] {
        let r = await lockScreenRead()
        if r.nodes.isEmpty && !r.error.isEmpty { throw Fail(msg: r.error) }
        return r.nodes
    }
    private func lockReadSync() -> LockRead {
        if !automationOn { prepareNow() }
        var out = LockRead()
        out.front = frontBundle() ?? ""
        let sbPid = springBoardPid()
        let (res, ex) = safeObjC(onMainThread: true) { () -> ([Node], String, Int32, Bool) in
            self.readDeadline = Date().addingTimeInterval(Self.lockBudget)
            var nodes: [Node] = [], source = "", pid: Int32 = 0
            if let sb = sbPid, let create = self.ax.createApp, let app = create(sb) {
                _ = self.ax.timeout?(app, Self.axListTimeout)
                (nodes, source) = self.readApp(app, maxDepth: Self.lockMaxDepth, maxNodes: Self.lockMaxNodes)
                Unmanaged<AnyObject>.fromOpaque(app).release()
                source = "springboard:" + source; pid = sb
            }
            if nodes.isEmpty && !self.pastDeadline(), let o = self.objcElements(Self.lockMaxNodes, app: "systemApplication") {
                nodes = o.0; source = "axelement:systemApplication"; pid = o.1
            }
            if nodes.isEmpty && !self.pastDeadline() {
                let r = self.readOnce(maxDepth: Self.lockMaxDepth, maxNodes: Self.lockMaxNodes)
                nodes = r.0; source = "front:" + r.1; pid = r.2
            }
            let partial = self.pastDeadline()
            nodes = nodes.filter { !($0.label.isEmpty && $0.value.isEmpty && $0.frame == .zero) }
            return (nodes, source, pid, partial)
        }
        readDeadline = nil
        if let ex = ex { out.error = "读取锁屏控件树异常（已安全兜底）：\(ex)"; return out }
        guard let r = res else { out.error = "读取锁屏控件树没有结果"; return out }
        out.nodes = r.0.map { (label: $0.label, frame: $0.frame) }
        out.source = r.1; out.pid = r.2; out.partial = r.3
        let name = r.2 > 0 ? (Self.processName(r.2) ?? "pid \(r.2)") : "未知"
        out.process = name == "SpringBoard" ? "SpringBoard (com.apple.springboard)" : name
        if sbPid == nil { out.error = "找不到 SpringBoard 进程" }
        else if ax.createApp == nil { out.error = "AXUIElementCreateApplication 不可用" }
        return out
    }
    /// SpringBoard's pid (re-checked by name every time: a respring gives it a new pid). Needs no-sandbox (TrollStore).
    private var sbPidCache: Int32 = 0
    private func springBoardPid() -> Int32? {
        if sbPidCache > 0, Self.processName(sbPidCache) == "SpringBoard" { return sbPidCache }
        typealias ListAll = @convention(c) (UnsafeMutableRawPointer?, Int32) -> Int32
        guard let list: ListAll = Self.sym("proc_listallpids") else { return nil }
        let n = list(nil, 0)
        guard n > 0 else { return nil }
        var pids = [Int32](repeating: 0, count: Int(n) + 64)
        let got = pids.withUnsafeMutableBytes { list($0.baseAddress, Int32($0.count)) }
        for pid in pids.prefix(Int(max(0, got))) where pid > 0 {
            if Self.processName(pid) == "SpringBoard" { sbPidCache = pid; return pid }
        }
        return nil
    }
    static func processName(_ pid: Int32) -> String? {
        typealias PName = @convention(c) (Int32, UnsafeMutableRawPointer?, UInt32) -> Int32
        guard let f: PName = sym("proc_name") else { return nil }
        var buf = [UInt8](repeating: 0, count: 256)
        let len = buf.withUnsafeMutableBytes { f(pid, $0.baseAddress, UInt32($0.count)) }
        guard len > 0 else { return nil }
        return String(decoding: buf.prefix(Int(len)).prefix(while: { $0 != 0 }), as: UTF8.self)
    }
    /// raw synthetic taps at screen points (the passcode keypad's keys): no AX press, no verification read, no result
    /// carrying the points back - the caller holds the only copy. Stops at the first missing HID symbol.
    func rawTaps(_ pts: [CGPoint], gap: Double = 0.22) async throws {
        guard available else { throw Fail(msg: "没有巨魔权限") }
        try await withCheckedThrowingContinuation { (c: CheckedContinuation<Void, Error>) in
            q.async {
                do {
                    try self.needHID()
                    let s = self.screen
                    if pts.contains(where: { $0.x < 0 || $0.y < 0 || $0.x > s.width || $0.y > s.height }) { throw Fail(msg: "按键位置不在屏幕内") }
                    for p in pts { self.touchTap(p, hold: 0.07, route: "app"); Thread.sleep(forTimeInterval: gap) }   // v4.0.61: keypad points never go on a helper command line
                    c.resume(returning: ())
                } catch { c.resume(throwing: error) }
            }
        }
    }
    /// wake the display like a button press (consumer page 0x0C, Menu 0x40), only used while the screen is off
    func wakeKey() async {
        guard available else { return }
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            q.async { if (try? self.needHID()) != nil { self.keyPress(0x0C, 0x40) }; c.resume() }
        }
    }
    /// v4.0.23 unlock-fix: one Home button press (consumer page 0x0C, Menu 0x40 - the usage ui_key home uses and 4.0.8
    /// proved on a real phone). On a Touch ID (Home button) lock screen this brings up the passcode keypad; it also
    /// closes Control Center / Wallet opened over the lock screen. Callers keep ≥ 1.2 s between two presses so two
    /// presses are never read as a double-click (Wallet / Apple Pay on the lock screen).
    func homeKey() async -> Bool {
        guard available else { return false }
        return await withCheckedContinuation { (c: CheckedContinuation<Bool, Never>) in
            q.async {
                guard (try? self.needHID()) != nil else { c.resume(returning: false); return }
                self.keyPress(0x0C, 0x40, hold: 0.08)
                c.resume(returning: true)
            }
        }
    }

    // ------------------------------------------------------------------ verification (v4.0.9)
    struct Snap { let nodes: [Node]; let fg: String; let pix: [UInt8]; var pixelsOnly = false }
    private func pixelSnapshot() -> Snap {
        Snap(nodes: [], fg: frontBundle() ?? "", pix: pixelSig(), pixelsOnly: true)
    }
    /// a cheap look at the screen: the AX tree (≤200 nodes), the foreground bundle and a coarse luminance grid
    /// v4.0.18: the "before" look gets a short read budget and no empty-retry (it is only compared); the "after"
    /// look gets the full budget and the empty-tree retries (it becomes the tree the model works with)
    /// v4.0.61: apps whose accessibility tree comes back empty (WeChat) cost ~2-3 s per verification read (budget +
    /// empty retries) for nothing. After two empty reads in a row the app's reads are skipped for 20 s (pixels alone
    /// decide `changed`); one real read every 20 s notices when the tree comes back.
    static let noRecursiveWalkApps: Set<String> = ["com.tencent.xin", "com.ss.iphone.ugc.Aweme"]
    private var emptyTree: [String: (count: Int, at: Date)] = [:]
    static let emptySkipFor: Double = 20
    private func skipTree(_ fg: String) -> Bool {
        guard !fg.isEmpty, fg != "com.apple.springboard", let e = emptyTree[fg] else { return false }
        let needed = Self.noRecursiveWalkApps.contains(fg) ? 1 : 2
        guard e.count >= needed else { return false }
        return Date().timeIntervalSince(e.at) < Self.emptySkipFor
    }
    private func noteTree(_ fg: String, empty: Bool) {
        guard !fg.isEmpty else { return }
        if empty { let c = (emptyTree[fg]?.count ?? 0) + 1; emptyTree[fg] = (c, Date()) } else { emptyTree[fg] = nil }
    }
    private func snapshot(store: Bool) -> Snap {
        let fg0 = frontBundle() ?? ""
        if skipTree(fg0) {
            return Snap(nodes: [], fg: fg0, pix: pixelSig())
        }
        let fastApp = Self.noRecursiveWalkApps.contains(fg0)
        let bgt = fastApp ? 0.35 : (store ? Self.readBudget : Self.preReadBudget)
        let r = (try? readNodes(maxDepth: fastApp ? 4 : 25, maxNodes: fastApp ? 80 : 200, budget: bgt,
                                retries: (!fastApp && store) ? 1 : 0)) ?? ([], "", 0)
        if store && !r.0.isEmpty { lastNodes = r.0; lastLimits = (depth: 25, nodes: 200) }
        let fg = frontBundle() ?? ""
        if fg == fg0 { noteTree(fg, empty: r.0.filter { $0.frame.minY > 60 }.isEmpty) }
        return Snap(nodes: r.0, fg: fg, pix: pixelSig())
    }

    // ------------------------------------------------------------------ speed (v4.0.18)
    /// per AX message timeout (seconds): 4.0.17 used 2 (system wide) / 3 (app), and a children walk where every
    /// attribute hit it stacked up to 17-21 s per read on a real phone (WeChat right after launch / mid animation)
    static let axMsgTimeout: Float = 0.5
    /// one app-level list read (explorerElements / visibleElements) may take a little longer than one attribute
    static let axListTimeout: Float = 1.0
    /// a whole tree read stops walking after this many seconds and returns what it has (partial)
    static let readBudget: Double = 2.5
    static let preReadBudget: Double = 1.2
    /// an empty tree (mid transition) is read again after a short pause, at most this many times
    static let emptyRetries = 2
    static let emptyRetryWait: Double = 0.3
    /// screen settled = two pixel signatures in a row differ by less than this (1 %), checked every 0.12 s, ≤ settleMax
    static let stableDiff: Double = 0.01
    static let settleMax: Double = 0.55
    /// ui_open_app: wait up to this long for nodes below the status bar (the app's own content)
    static let openContentWait: Double = 2.0
    /// labels of a send button (input bar or the keyboard's return key) ui_type enter=true presses
    static let sendLabels: Set<String> = ["发送", "發送", "Send", "send", "SEND"]

    /// set on the main thread while readNodes walks; copy() answers nil after it, so a slow app cannot stall a read
    private var readDeadline: Date?
    private var lastReadPartial = false
    private func pastDeadline() -> Bool {
        guard let d = readDeadline else { return false }
        return Date() >= d
    }
    /// true when some node lies below the status bar (status bar items end at y ≈ 54 pt)
    static func hasContent(_ nodes: [Node]) -> Bool {
        nodes.contains { $0.frame.maxY > 60 && $0.frame.height > 0 }
    }
    /// wait until the screen stops moving (two signatures in a row < stableDiff apart), at most maxWait seconds.
    /// Without the capture entitlement there is nothing to compare: returns at once (the caller's fixed wait stands).
    private func waitStable(maxWait: Double) -> (ms: Int, stable: Bool) {
        let t0 = Date()
        var prev = pixelSig()
        guard !prev.isEmpty else { return (0, false) }
        while Date().timeIntervalSince(t0) < maxWait {
            Thread.sleep(forTimeInterval: 0.12)
            let cur = pixelSig()
            if Self.pixDiff(prev, cur) < Self.stableDiff {
                return (Int(Date().timeIntervalSince(t0) * 1000), true)
            }
            prev = cur
        }
        return (Int(Date().timeIntervalSince(t0) * 1000), false)
    }
    static func signature(_ nodes: [Node]) -> String {
        nodes.map { "\($0.label)|\($0.value)|\(Int($0.frame.minX)),\(Int($0.frame.minY)),\(Int($0.frame.width)),\(Int($0.frame.height))" }
            .joined(separator: "\n")
    }
    static func pixDiff(_ a: [UInt8], _ b: [UInt8]) -> Double {
        guard !a.isEmpty, a.count == b.count else { return 0 }
        var n = 0
        for i in 0..<a.count where abs(Int(a[i]) - Int(b[i])) > 24 { n += 1 }
        return Double(n) / Double(a.count)
    }
    /// read the screen again after an action and say whether anything changed. The tree comes back compact (≤60
    /// lines, ≤3000 chars) and becomes the one ui_tap's index refers to, so the model needs no extra ui_tree call.
    /// v4.0.18: after the short fixed wait, wait for the screen to settle (pixel diff, ≤1.2 s) before reading the
    /// tree, so a push / keyboard animation is not read half way; contentWait > 0 (open_app) keeps reading until the
    /// tree has more than the status bar.
    private func verifyAfter(_ pre: Snap, wait: Double, contentWait: Double = 0, settleLimit: Double? = nil,
                             pixelsOnly: Bool = false, fastScroll: Bool = false) -> [String: Any] {
        let t0 = Date()
        Thread.sleep(forTimeInterval: wait)
        let midPix = pixelSig()
        let midPd = Self.pixDiff(pre.pix, midPix)
        // v4.0.80: when scrolling/dragging already moved pixels visibly, return right away instead of stalling WeChat's
        // main thread waiting 550ms for momentum deceleration to stop.
        let settle: (ms: Int, stable: Bool) = (fastScroll && midPd > 0.025)
            ? (0, true)
            : waitStable(maxWait: settleLimit ?? Self.settleMax)
        // v4.0.69 / v4.0.79: clear emptyTree on visual transition except for non-AX table apps (WeChat/Douyin)
        if midPd > 0.015, let curFg = frontBundle(), !curFg.isEmpty {
            if !Self.noRecursiveWalkApps.contains(curFg) { emptyTree[curFg] = nil }
        }
        var post = pixelsOnly ? Snap(nodes: [], fg: frontBundle() ?? pre.fg, pix: settle.ms == 0 ? midPix : pixelSig(), pixelsOnly: true)
                              : snapshot(store: true)
        if contentWait > 0 && !pixelsOnly {
            let end = t0.addingTimeInterval(contentWait)
            while !Self.hasContent(post.nodes) && !skipTree(post.fg) && !Self.noRecursiveWalkApps.contains(post.fg) && Date() < end {
                Thread.sleep(forTimeInterval: 0.25)
                post = snapshot(store: true)
            }
        }
        let treeChanged = !pixelsOnly && !pre.pixelsOnly && Self.signature(pre.nodes) != Self.signature(post.nodes)
        let fgChanged = !pre.fg.isEmpty && !post.fg.isEmpty && pre.fg != post.fg
        let pd = Self.pixDiff(pre.pix, post.pix)
        let changed = treeChanged || fgChanged || pd > 0.02
        var out: [String: Any] = ["changed": changed, "foreground": post.fg,
                                  "diff": ["tree": treeChanged, "foreground": fgChanged, "screen": (pd * 1000).rounded() / 1000]]
        let (lines, _) = render(post.nodes)
        var text = "", shown = 0
        for l in lines.prefix(60) {
            if text.count + l.count > 3000 { break }
            text += (text.isEmpty ? "" : "\n") + l; shown += 1
        }
        if shown < lines.count { text += "\n…（还有 \(lines.count - shown) 个元素，要全部请调用 ui_tree）" }
        out["tree"] = text
        out["tree_count"] = lines.count
        if !post.nodes.isEmpty { out["seq"] = Self.seqOf(post.nodes, fg: post.fg) }   // v4.0.58: the indices in `tree`
        out["settle_ms"] = settle.ms
        out["verify_ms"] = Int(Date().timeIntervalSince(t0) * 1000)
        if lastReadPartial { out["tree_partial"] = true }
        if !changed { out["note"] = "界面没有变化，注入可能未生效，不要重复同样操作" }
        return out
    }

    // ------------------------------------------------------------------ open app
    /// v4.0.9: no installed check any more (inside the sandbox LSApplicationWorkspace answers "not installed" for every
    /// app, system or not). Launchers in turn, each followed by a ≤1.5 s wait for the foreground bundle to become the
    /// target; the answer is the real foreground bundle.
    /// v4.0.46: `url` (a deep link such as fliggy://… or an https universal link) is tried FIRST, so the app can land
    /// right on the page it names (a search, a chat); if it does not bring `bid` to the front the bundle-id launchers
    /// follow as before.
    private func openApp(_ bid: String, url: String? = nil, name: String? = nil, allowResolve: Bool = true) throws -> [String: Any] {
        guard !bid.isEmpty else { throw Fail(msg: "缺少 bundle_id") }
        var tried: [String] = []
        if let s = url?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty {
            if let err = openLink(s) {
                tried.append("链接 \(s.prefix(80))：\(err)")
            } else if waitFront(bid, 2.5) {
                return ["opened": true, "bundle_id": bid, "foreground": bid, "method": "url", "url": s]
            } else {
                tried.append("链接 \(s.prefix(80))：已打开但前台是 \(frontBundle() ?? "未知")")
            }
        }
        if frontBundle() == bid { return ["opened": true, "bundle_id": bid, "foreground": bid, "method": "already_front", "tried": tried] }
        let launchers: [(String, () -> String?)] = [
            ("LSApplicationWorkspace", { self.lsOpen(bid) }),
            ("SBSLaunchApplicationWithIdentifier", { self.sbsOpen(bid) }),
            ("FBSSystemService", { self.fbsOpen(bid) }),
            ("URL", { self.urlOpen(bid) }),
        ]
        for (name, f) in launchers {
            if let err = f() { tried.append("\(name): \(err)"); continue }
            if waitFront(bid, 1.5) { return ["opened": true, "bundle_id": bid, "foreground": bid, "method": name, "tried": tried] }
            tried.append("\(name): 调用成功但前台仍是 \(frontBundle() ?? "未知")")
        }
        // v4.0.62: a guessed bundle id (12-23 the call model said com.fliggy for 飞猪旅行 = com.taobao.travel) or an app
        // name: look it up among the installed apps by display name / bundle id words and open that one instead
        if allowResolve, let alt = Self.resolveApp(name ?? bid, also: bid), alt != bid {
            if PhoneSafety.appDenied(bundle: alt, name: name) {   // the safety list holds for a looked-up app too
                throw Fail(msg: PhoneSafety.refusal("「\(name ?? bid)」是银行/支付类 App，不能打开操作"))
            }
            var r = try openApp(alt, url: nil, name: nil, allowResolve: false)
            r["resolved_from"] = bid
            r["tried"] = tried + ((r["tried"] as? [String]) ?? [])
            return r
        }
        let fg = frontBundle() ?? "未知"
        throw Fail(msg: "打不开 \(bid)（当前前台 \(fg)）。尝试过：" + tried.joined(separator: "；"))
    }
    /// v4.0.62: installed apps' names (Info.plist + zh-Hans / zh_CN InfoPlist.strings), built once per launch
    private static var appNames: [String: [String]] = [:]
    private static func installedAppNames() -> [String: [String]] {
        if !appNames.isEmpty { return appNames }
        var out: [String: [String]] = [:]
        let fm = FileManager.default
        for root in ["/var/containers/Bundle/Application", "/Applications"] {
            guard let items = try? fm.contentsOfDirectory(atPath: root) else { continue }
            for item in items {
                let base = (root as NSString).appendingPathComponent(item)
                var dir: String?
                if item.hasSuffix(".app") { dir = base }
                else if let subs = try? fm.contentsOfDirectory(atPath: base), let hit = subs.first(where: { $0.hasSuffix(".app") }) {
                    dir = (base as NSString).appendingPathComponent(hit)
                }
                guard let d = dir, let info = NSDictionary(contentsOfFile: (d as NSString).appendingPathComponent("Info.plist")),
                      let b = info["CFBundleIdentifier"] as? String, !b.isEmpty else { continue }
                var names: [String] = []
                for k in ["CFBundleDisplayName", "CFBundleName"] { if let v = info[k] as? String, !v.isEmpty { names.append(v) } }
                for loc in ["zh-Hans.lproj", "zh_CN.lproj", "zh-Hans-CN.lproj", "Base.lproj", "en.lproj"] {
                    let f = ((d as NSString).appendingPathComponent(loc) as NSString).appendingPathComponent("InfoPlist.strings")
                    if let st = NSDictionary(contentsOfFile: f) {
                        for k in ["CFBundleDisplayName", "CFBundleName"] { if let v = st[k] as? String, !v.isEmpty { names.append(v) } }
                    }
                }
                // v4.0.65: Apple's own apps (无边记 = Freeform) keep their names in InfoPlist.loctable, keyed by locale
                if let lt = NSDictionary(contentsOfFile: (d as NSString).appendingPathComponent("InfoPlist.loctable")) {
                    for loc in ["zh_CN", "zh-Hans", "zh_Hans", "en"] {
                        if let m = lt[loc] as? [String: Any] {
                            for k in ["CFBundleDisplayName", "CFBundleName"] { if let v = m[k] as? String, !v.isEmpty { names.append(v) } }
                        }
                    }
                }
                out[b] = names
            }
        }
        appNames = out
        return out
    }
    static func resolveApp(_ query: String, also: String = "") -> String? {
        let stop: Set<String> = ["com", "cn", "net", "org", "ios", "iphone", "app", "apple", "www", "mobile"]
        func norm(_ x: String) -> String { x.lowercased().replacingOccurrences(of: " ", with: "") }
        let q = norm(query)
        let words = Set((query + "." + also).lowercased().split(whereSeparator: { ".-_ ".contains($0) }).map(String.init)
            .filter { $0.count >= 3 && !stop.contains($0) })
        var best: (String, Int)? = nil
        for (b, names) in installedAppNames() {
            let ns = names.map(norm)
            var score = 0
            if ns.contains(q) { score = 100 }
            else if q.count >= 2, ns.contains(where: { $0.count >= 2 && ($0.hasPrefix(q) || q.hasPrefix($0)) }) { score = 80 }
            else {
                let bw = Set(b.lowercased().split(separator: ".").map(String.init))
                let hits = words.filter { w in bw.contains(w) || ns.contains(where: { $0.contains(w) }) }
                if !hits.isEmpty { score = 50 + hits.count }
            }
            if score > 0, score > (best?.1 ?? 0) { best = (b, score) }
        }
        return best?.0
    }
    private func waitFront(_ bid: String, _ seconds: Double) -> Bool {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            Thread.sleep(forTimeInterval: 0.15)
            if frontBundle() == bid { return true }
        } while Date() < end
        return false
    }
    private func workspace() -> AnyObject? {
        let (ws, _) = safeObjC { () -> AnyObject? in
            guard let cls = NSClassFromString("LSApplicationWorkspace") as AnyObject? else { return nil }
            let dSel = NSSelectorFromString("defaultWorkspace")
            guard cls.responds(to: dSel) else { return nil }
            return cls.perform(dSel)?.takeUnretainedValue()
        }
        return ws ?? nil
    }
    /// nil = the launcher took the call
    private func lsOpen(_ bid: String) -> String? {
        let (res, ex) = safeObjC { () -> String? in
            guard let ws = self.workspace() as? NSObject else { return "LSApplicationWorkspace 不可用" }
            let open = NSSelectorFromString("openApplicationWithBundleID:")
            guard ws.responds(to: open) else { return "openApplicationWithBundleID: 不可用" }
            typealias BoolObj = @convention(c) (AnyObject, Selector, NSString) -> Bool
            return unsafeBitCast(ws.method(for: open), to: BoolObj.self)(ws, open, bid as NSString) ? nil : "返回 NO"
        }
        if let ex = ex { return "异常: \(ex)" }
        return res ?? nil
    }
    private func sbsOpen(_ bid: String) -> String? {
        typealias Launch = @convention(c) (CFString, UInt8) -> Int32
        typealias ErrStr = @convention(c) (Int32) -> Unmanaged<CFString>?
        let lib = ["/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices"]
        guard let f: Launch = Self.sym("SBSLaunchApplicationWithIdentifier", lib) else { return "符号不存在" }
        let rc = f(bid as CFString, 0)
        if rc == 0 { return nil }
        let es: ErrStr? = Self.sym("SBSApplicationLaunchingErrorString")
        if let es = es, let cf = es(rc)?.takeUnretainedValue() { return "错误 \(rc) \(cf as String)" }
        return "错误 \(rc)"
    }
    private func fbsOpen(_ bid: String) -> String? {
        let (res, ex) = safeObjC { () -> String? in
            _ = dlopen("/System/Library/PrivateFrameworks/FrontBoardServices.framework/FrontBoardServices", RTLD_NOW)
            guard let cls = NSClassFromString("FBSSystemService") as AnyObject? else { return "FBSSystemService 不可用" }
            let shared = NSSelectorFromString("sharedService")
            guard cls.responds(to: shared), let svc = cls.perform(shared)?.takeUnretainedValue() as? NSObject else { return "sharedService 不可用" }
            let sel = NSSelectorFromString("openApplication:options:withResult:")
            guard svc.responds(to: sel) else { return "openApplication:options:withResult: 不可用" }
            typealias Open = @convention(c) (AnyObject, Selector, NSString, NSDictionary, AnyObject?) -> Void
            let opts: NSDictionary = ["__UnlockDevice": true, "__ActivateSuspended": false]
            unsafeBitCast(svc.method(for: sel), to: Open.self)(svc, sel, bid as NSString, opts, nil)
            return nil
        }
        if let ex = ex { return "异常: \(ex)" }
        return res ?? nil
    }
    /// last resort, only for apps with a known URL scheme (设置: App-prefs: / prefs:root=)
    static let schemes: [String: [String]] = [
        "com.apple.Preferences": ["App-prefs:", "prefs:root=General"], "com.tencent.xin": ["weixin://"],
        "com.apple.mobilesafari": ["x-web-search://"], "com.apple.MobileSMS": ["sms:"], "com.apple.mobilenotes": ["mobilenotes://"],
        "com.apple.Maps": ["maps://"], "com.apple.AppStore": ["itms-apps://"], "com.alipay.iphoneclient": ["alipay://"],
        "com.taobao.taobao4iphone": ["taobao://"], "com.xingin.discover": ["xhsdiscover://"],
        "com.taobao.travel": ["fliggy://"], "ctrip.com": ["ctrip://"], "com.meituan.imeituan": ["imeituan://"],
        "com.dianping.dpscope": ["dianping://"],
    ]
    /// v4.0.46: open any link (scheme or https) the way urlOpen opens a bare scheme. nil = the system took it.
    private func openLink(_ s: String) -> String? {
        guard let u = URL(string: s) ?? s.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed).flatMap({ URL(string: $0) }),
              u.scheme != nil else { return "链接格式不对" }
        let (opened, _) = safeObjC { () -> Bool in
            if let ws = self.workspace() as? NSObject {
                let sel = NSSelectorFromString("openSensitiveURL:withOptions:")
                if ws.responds(to: sel) {
                    typealias Open = @convention(c) (AnyObject, Selector, NSURL, NSDictionary?) -> Bool
                    return unsafeBitCast(ws.method(for: sel), to: Open.self)(ws, sel, u as NSURL, nil)
                }
            }
            return false
        }
        if opened == true { return nil }
        var ok = false
        let sem = DispatchSemaphore(value: 0)
        DispatchQueue.main.async { UIApplication.shared.open(u, options: [:]) { ok = $0; sem.signal() } }
        _ = sem.wait(timeout: .now() + 2)
        return ok ? nil : "系统没有接受这个链接（App 没装或不认这个 scheme）"
    }
    private func urlOpen(_ bid: String) -> String? {
        guard let urls = Self.schemes[bid] else { return "没有已知的 URL scheme" }
        for s in urls {
            guard let u = URL(string: s) else { continue }
            let (opened, _) = safeObjC { () -> Bool in
                if let ws = self.workspace() as? NSObject {
                    let sel = NSSelectorFromString("openSensitiveURL:withOptions:")
                    if ws.responds(to: sel) {
                        typealias Open = @convention(c) (AnyObject, Selector, NSURL, NSDictionary?) -> Bool
                        return unsafeBitCast(ws.method(for: sel), to: Open.self)(ws, sel, u as NSURL, nil)
                    }
                }
                return false
            }
            if opened == true { return nil }
            var ok = false
            let sem = DispatchSemaphore(value: 0)
            DispatchQueue.main.async { UIApplication.shared.open(u, options: [:]) { ok = $0; sem.signal() } }
            _ = sem.wait(timeout: .now() + 2)
            if ok { return nil }
        }
        return "URL scheme 打开失败"
    }
    /// the foreground app: SpringBoardServices (thread-safe C RPC) -> self active check -> AXElement.primaryApp on main thread with @try/@catch
    func frontBundle() -> String? {
        typealias Front = @convention(c) () -> Unmanaged<CFString>?
        if let f: Front = Self.sym("SBSCopyFrontmostApplicationDisplayIdentifier",
                                   ["/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices"]),
           let cf = f()?.takeRetainedValue() {
            let s = cf as String
            if !s.isEmpty { return s }
        }
        let selfActive = onMain { UIApplication.shared.applicationState == .active }
        if selfActive, let own = Bundle.main.bundleIdentifier, !own.isEmpty {
            return own
        }
        let (axBid, _) = safeObjC(onMainThread: true) { () -> String? in
            if let cls = NSClassFromString("AXElement") as AnyObject? {
                let ps = NSSelectorFromString("primaryApp")
                if cls.responds(to: ps), let app = cls.perform(ps)?.takeUnretainedValue() as? NSObject {
                    let b = self.str(self.kv(app, "bundleId"))
                    if !b.isEmpty { return b }
                }
            }
            return nil
        }
        if let b = axBid ?? nil, !b.isEmpty { return b }
        return nil
    }

    // ------------------------------------------------------------------ accessibility tree
    private typealias AXRef = UnsafeMutableRawPointer
    private struct AX {
        typealias SysWide = @convention(c) () -> UnsafeMutableRawPointer?
        typealias CopyAttr = @convention(c) (UnsafeMutableRawPointer, UnsafeRawPointer, UnsafeMutablePointer<UnsafeMutableRawPointer?>) -> Int32
        typealias SetAttr = @convention(c) (UnsafeMutableRawPointer, UnsafeRawPointer, CFTypeRef) -> Int32
        typealias PerformAction = @convention(c) (UnsafeMutableRawPointer, Int32) -> Int32
        typealias AppAt = @convention(c) (UnsafeMutableRawPointer, UnsafeMutablePointer<UnsafeMutableRawPointer?>, Float, Float) -> Int32
        typealias GetPid = @convention(c) (UnsafeMutableRawPointer, UnsafeMutablePointer<Int32>) -> Int32
        typealias Timeout = @convention(c) (UnsafeMutableRawPointer, Float) -> Int32
        typealias ValType = @convention(c) (UnsafeRawPointer) -> Int32
        typealias ValGet = @convention(c) (UnsafeRawPointer, Int32, UnsafeMutableRawPointer) -> UInt8
        typealias ValTypeID = @convention(c) () -> UInt
        var sysWide: SysWide?, copy: CopyAttr?, set: SetAttr?, performAction: PerformAction?, appAt: AppAt?, pid: GetPid?, timeout: Timeout?
        var valType: ValType?, valGet: ValGet?, valTypeID: ValTypeID?
        /// v4.0.23 unlock-fix: AXUIElementCreateApplication(pid) - read SpringBoard (lock screen / passcode) by pid
        typealias CreateApp = @convention(c) (Int32) -> UnsafeMutableRawPointer?
        var createApp: CreateApp?
    }
    private lazy var ax: AX = {
        let libs = ["/System/Library/PrivateFrameworks/AXRuntime.framework/AXRuntime", "/usr/lib/libAccessibility.dylib",
                    "/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities"]
        var r = AX()
        r.sysWide = Self.sym("AXUIElementCreateSystemWide", libs)
        r.copy = Self.sym("AXUIElementCopyAttributeValue")
        r.set = Self.sym("AXUIElementSetAttributeValue")
        r.performAction = Self.sym("AXUIElementPerformAction")
        r.appAt = Self.sym("AXUIElementCopyApplicationAtPosition")
        r.pid = Self.sym("AXUIElementGetPid")
        r.timeout = Self.sym("AXUIElementSetMessagingTimeout")
        r.valType = Self.sym("AXValueGetType"); r.valGet = Self.sym("AXValueGetValue"); r.valTypeID = Self.sym("AXValueGetTypeID")
        r.createApp = Self.sym("AXUIElementCreateApplication")
        return r
    }()
    private var automationOn = false
    /// UIKit only builds its accessibility tree (labels for SpringBoard, SwiftUI, most apps) in automation mode
    func prepare() {
        q.async {
            if !self.automationOn {
                typealias SetB = @convention(c) (Int32) -> Void
                let libs = ["/usr/lib/libAccessibility.dylib"]
                if let f: SetB = Self.sym("_AXSSetAutomationEnabled", libs) { f(1); self.automationOn = true }
                if let f: SetB = Self.sym("_AXSApplicationAccessibilitySetEnabled", libs) { f(1) }
            }
            self.startTouchMonitor()
        }
    }

    /// ref: the AXUIElement (or the ObjC AXElement) itself, kept alive for ui_tap's AX press / ui_type's AX insert
    struct Node { let role: String; let label: String; let value: String; let frame: CGRect; let traits: UInt64; let depth: Int
                  var ref: AnyObject? = nil }
    private var lastNodes: [Node] = []
    /// v4.0.58 画面序号: the limits of the read lastNodes came from (a seq check reads again with the same ones)
    private var lastLimits = (depth: 25, nodes: 300)

    /// v4.0.58 画面序号 (seq, the server's device_bridge SEQ_INDEX_TOOLS): a short hash of what an index points at - each
    /// node's role and depth, the label of the tappable ones, and the foreground app. Values, plain labels and frames are
    /// left out on purpose, so a clock or a progress label does not make every index stale; replaced rows or a new page
    /// do change it. FNV-1a, 8 hex digits (the same recipe as the Mac's MacControl.seqOf).
    static func seqOf(_ nodes: [Node], fg: String) -> String {
        var h: UInt32 = 2166136261
        func eat(_ s: String) {
            for b in s.utf8 { h ^= UInt32(b); h = h &* 16777619 }
            h ^= 0x1F; h = h &* 16777619
        }
        eat(fg)
        for n in nodes { eat("\(n.depth)\(n.role)" + (tappable(n) ? n.label : "")) }
        return String(format: "%08x", h)
    }

    /// v4.0.58: an index action carrying `seq` runs only on the screen the model saw. A fresh read with the same limits:
    /// another seq refuses ("STALE", the server answers with the new tree); the same one keeps the fresh nodes. A read
    /// that ran out of time cannot safely resolve an index. Request a fresh observation instead.
    private func checkSeq(_ a: [String: Any]) throws {
        guard let want = a["seq"] as? String, !want.isEmpty else { return }
        if skipTree(frontBundle() ?? "") { throw Fail(msg: "STALE 当前页面无控件，先重新看图") }   // v4.0.68: apps without an AX tree (WeChat) must not stall 4.5s here
        let (nodes, _, _) = try readNodes(maxDepth: lastLimits.depth, maxNodes: lastLimits.nodes)
        guard !nodes.isEmpty, !lastReadPartial else { throw Fail(msg: "STALE 无法核对当前序号") }
        let now = Self.seqOf(nodes, fg: frontBundle() ?? "")
        if now != want { throw Fail(msg: "STALE 画面已经变了（序号 \(want) → \(now)），这一步没有执行：按最新控件树重新选序号") }
        lastNodes = nodes
    }

    private static func attr(_ n: Int) -> UnsafeRawPointer { UnsafeRawPointer(bitPattern: n)! }

    private func copy(_ el: AXRef, _ n: Int) -> AnyObject? {
        guard let f = ax.copy, !pastDeadline() else { return nil }
        var out: UnsafeMutableRawPointer?
        guard f(el, Self.attr(n), &out) == 0, let o = out else { return nil }
        return Unmanaged<AnyObject>.fromOpaque(o).takeRetainedValue()
    }
    private func rect(_ v: AnyObject?) -> CGRect? {
        guard let v = v else { return nil }
        if let nv = v as? NSValue, String(cString: nv.objCType).contains("CGRect") { return nv.cgRectValue }
        if let s = v as? String { let r = NSCoder.cgRect(for: s); return r == .zero ? nil : r }
        if let tid = ax.valTypeID, let t = ax.valType, let g = ax.valGet {
            let p = Unmanaged.passUnretained(v).toOpaque()
            guard CFGetTypeID(v as CFTypeRef) == tid() else { return nil }
            let ty = t(UnsafeRawPointer(p))
            if ty == 3 {   // kAXValueCGRectType
                var r = CGRect.zero
                if withUnsafeMutablePointer(to: &r, { g(UnsafeRawPointer(p), 3, UnsafeMutableRawPointer($0)) }) != 0 { return r }
            }
        }
        return nil
    }
    private func str(_ v: AnyObject?) -> String {
        if let s = v as? String { return s }
        if let a = v as? NSAttributedString { return a.string }
        if let n = v as? NSNumber { return n.stringValue }
        return ""
    }
    private func node(_ obj: AnyObject, depth: Int) -> Node {
        let el = Unmanaged.passUnretained(obj).toOpaque()
        let traits = (copy(el, 2004) as? NSNumber)?.uint64Value ?? 0
        return Node(role: Self.role(traits), label: str(copy(el, 2001)), value: str(copy(el, 2006)),
                    frame: rect(copy(el, 2003)) ?? .zero, traits: traits, depth: depth, ref: obj)
    }
    private func elements(_ v: AnyObject?) -> [AnyObject] { (v as? [AnyObject]) ?? [] }
    static func role(_ t: UInt64) -> String {
        if t & (1 << 10) != 0 { return "searchField" }
        if t & (1 << 18) != 0 { return "textField" }   // private UIAccessibilityTraitTextEntry
        if t & (1 << 0) != 0 { return "button" }
        if t & (1 << 1) != 0 { return "link" }
        if t & (1 << 5) != 0 { return "key" }
        if t & (1 << 12) != 0 { return "adjustable" }
        if t & (1 << 15) != 0 { return "tabBar" }
        if t & (1 << 16) != 0 { return "header" }
        if t & (1 << 2) != 0 { return "image" }
        if t & (1 << 6) != 0 { return "text" }
        return "element"
    }
    static func tappable(_ n: Node) -> Bool {
        if n.traits & (1 << 8) != 0 { return false }   // notEnabled
        return n.traits & ((1 << 0) | (1 << 1) | (1 << 5) | (1 << 10) | (1 << 12) | (1 << 18)) != 0 || n.role == "element"
    }

    private func appElement() -> (AXRef?, Int32) {
        guard let sw = ax.sysWide?() else { return (nil, 0) }
        defer { Unmanaged<AnyObject>.fromOpaque(sw).release() }
        _ = ax.timeout?(sw, Self.axMsgTimeout)   // v4.0.18: was 2 s per message
        guard let at = ax.appAt else { return (nil, 0) }
        let s = screen
        for p in [CGPoint(x: s.width / 2, y: s.height / 2), CGPoint(x: s.width / 2, y: s.height / 4)] {
            var app: UnsafeMutableRawPointer?
            if at(sw, &app, Float(p.x), Float(p.y)) == 0, let a = app {
                var pid: Int32 = 0
                _ = ax.pid?(a, &pid)
                _ = ax.timeout?(a, Self.axListTimeout)   // v4.0.18: was 3 s; lowered to axMsgTimeout for the walk
                return (a, pid)
            }
        }
        return (nil, 0)
    }

    /// the frontmost app's nodes (explorerElements → visibleElements → children walk → ObjC AXElement)
    /// Runs AXRuntime / AXElement queries on the main thread inside Objective-C @try/@catch so
    /// iOS 17's `_handleNonMainThreadCallback` never throws an uncaught NSException.
    /// v4.0.18: one read has a time budget (readBudget): past it copy() answers nil, the walk stops and the nodes read
    /// so far come back (lastReadPartial). Each AX message times out after axMsgTimeout. An empty tree (an app still
    /// launching, a push animation) is read again after emptyRetryWait, at most `retries` times.
    private func readNodes(maxDepth: Int, maxNodes: Int, budget: Double = UIControl.readBudget,
                           retries: Int = UIControl.emptyRetries) throws -> ([Node], String, Int32) {
        if !automationOn { prepareNow() }
        let started = Date()
        var attempt = 0
        var got: ([Node], String, Int32) = ([], "", 0)
        var partial = false
        while true {
            let (res, ex) = safeObjC(onMainThread: true) { () -> ([Node], String, Int32, Bool) in
                self.readDeadline = Date().addingTimeInterval(budget)
                return self.readOnce(maxDepth: maxDepth, maxNodes: maxNodes)
            }
            readDeadline = nil   // also when an ObjC exception skipped the end of the block (main.sync orders this write)
            if let ex = ex {
                throw Fail(msg: "读取无障碍控件树异常（已安全兜底）：\(ex)")
            }
            if let r = res { got = (r.0, r.1, r.2); partial = r.3 } else { got = ([], "", 0); partial = false }
            // retry only a quick empty answer (mid transition); a read that already used its budget would just repeat it
            if !got.0.isEmpty || attempt >= retries || Date().timeIntervalSince(started) > budget { break }
            attempt += 1
            Thread.sleep(forTimeInterval: Self.emptyRetryWait)
        }
        lastReadPartial = partial
        let (nodes, source, pid) = got
        if nodes.isEmpty {
            if ax.copy == nil && NSClassFromString("AXElement") == nil { throw Fail(msg: "AXRuntime 私有接口不可用（这台 iOS 上符号不存在）") }
            throw Fail(msg: hasAXEntitlement ? "读不到无障碍控件树（前台 App 没有暴露无障碍信息）：用 ui_screenshot 截图兜底"
                                             : "没有 com.apple.accessibility.api 权限，读不到控件树：用 ui_screenshot 截图兜底")
        }
        return (nodes, source, pid)
    }
    /// the frontmost app's nodes (explorerElements → visibleElements → children walk → ObjC AXElement), once.
    /// Must run on the main thread inside safeObjC (iOS 17's `_handleNonMainThreadCallback` throws otherwise).
    private func readOnce(maxDepth: Int, maxNodes: Int) -> ([Node], String, Int32, Bool) {
        var nodes: [Node] = []
        var source = ""
        let curBundle = frontBundle() ?? ""
        let noWalk = Self.noRecursiveWalkApps.contains(curBundle)
        let (app, p) = appElement()
        var pid = p
        if let app = app {
            defer { Unmanaged<AnyObject>.fromOpaque(app).release() }
            for (attr, name) in [(3022, "explorerElements"), (3015, "visibleElements")] {
                let els = elements(copy(app, attr))
                if !els.isEmpty {
                    _ = ax.timeout?(app, Self.axMsgTimeout)
                    for e in els.prefix(maxNodes) {
                        if pastDeadline() { break }
                        nodes.append(node(e, depth: 0))
                    }
                    source = name
                    break
                }
            }
            if nodes.isEmpty && source.isEmpty && !noWalk && !pastDeadline() {   // walk the children (5001) depth-first
                source = "children"
                _ = ax.timeout?(app, Self.axMsgTimeout)
                walk(app, depth: 0, maxDepth: min(maxDepth, 8), maxNodes: min(maxNodes, 120), into: &nodes)
            }
        }
        if nodes.isEmpty && !pastDeadline(), let objc = objcElements(maxNodes) { nodes = objc.0; source = "AXElement"; if pid == 0 { pid = objc.1 } }
        let partial = pastDeadline()
        let sc = screen
        nodes = nodes.filter { n in
            if n.label.isEmpty && n.value.isEmpty {
                if n.frame == .zero { return false }
                // v4.0.68: drop WeChat's anonymous full-screen container shells ([0] element (0,0,390,844))
                if n.role == "element" && n.frame.width >= sc.width * 0.95 && n.frame.height >= sc.height * 0.85 { return false }
            }
            return true
        }
        return (nodes, source, pid, partial)
    }
    /// v4.0.23 unlock-fix: one given application element's nodes (SpringBoard by pid), same order as readOnce:
    /// explorerElements → visibleElements → children walk (main thread, inside safeObjC)
    private func readApp(_ app: AXRef, maxDepth: Int, maxNodes: Int) -> ([Node], String) {
        var nodes: [Node] = []
        var source = ""
        for (attr, name) in [(3022, "explorerElements"), (3015, "visibleElements")] {
            let els = elements(copy(app, attr))
            if !els.isEmpty {
                _ = ax.timeout?(app, Self.axMsgTimeout)
                for e in els.prefix(maxNodes) {
                    if pastDeadline() { break }
                    nodes.append(node(e, depth: 0))
                }
                source = name
                break
            }
        }
        if nodes.isEmpty && source.isEmpty && !pastDeadline() {   // walk the children (5001) depth-first
            source = "children"
            _ = ax.timeout?(app, Self.axMsgTimeout)
            walk(app, depth: 0, maxDepth: maxDepth, maxNodes: maxNodes, into: &nodes)
        }
        return (nodes, source)
    }
    private func render(_ nodes: [Node]) -> ([String], [[String: Any]]) {
        var lines: [String] = []
        var json: [[String: Any]] = []
        let sc = screen
        for (i, n) in nodes.enumerated() {
            let f = n.frame
            let offScreen = f.width > 0 && f.height > 0 && (f.midX < 0 || f.midY < 0 || f.midX > sc.width || f.midY > sc.height)
            let t = Self.tappable(n) && !offScreen
            var line = "[\(i)] \(String(repeating: " ", count: min(n.depth, 12)))\(n.role)"
            if !n.label.isEmpty { line += " \"\(n.label.prefix(80))\"" }
            if !n.value.isEmpty && n.value != n.label {
                // v4.0.22: an empty search / text field shows its placeholder as value: say it is empty, so the model
                // does not take 「搜索」 for text in the box (or copy it into its query)
                let entry = n.role == "searchField" || n.role == "textField"
                if entry && Self.realFieldText(n.value, label: n.label, placeholder: "").isEmpty {
                    line += " placeholder=\"\(n.value.prefix(30))\" (空)"
                } else {
                    line += " value=\"\(n.value.prefix(60))\""
                }
            } else if !n.value.isEmpty, n.role == "searchField" || n.role == "textField" {
                line += " (空)"
            }
            line += " (\(Int(f.minX)),\(Int(f.minY)),\(Int(f.width)),\(Int(f.height)))"
            if t { line += " tap" } else if offScreen { line += " (屏外)" }
            lines.append(line)
            json.append(["i": i, "role": n.role, "label": String(n.label.prefix(120)), "value": String(n.value.prefix(120)),
                         "frame": [Int(f.minX), Int(f.minY), Int(f.width), Int(f.height)], "tap": t])
        }
        return (lines, json)
    }
    private func tree(maxDepth: Int, maxNodes: Int) throws -> [String: Any] {
        let t0 = Date()
        let app = frontBundle() ?? ""
        if skipTree(app) {
            lastNodes = []
            return ["count": 0, "text": "", "bundle_id": app, "foreground": app, "empty_cached": true,
                    "screen": [Int(screen.width), Int(screen.height)], "read_ms": 0]
        }
        let read: ([Node], String, Int32)
        do { read = try readNodes(maxDepth: maxDepth, maxNodes: maxNodes) }
        catch {
            if app == frontBundle() { noteTree(app, empty: true); lastNodes = [] }
            throw error
        }
        let (nodes, source, pid) = read
        guard app == frontBundle() else { throw Fail(msg: "STALE 读取期间切换了应用") }
        noteTree(app, empty: !Self.hasContent(nodes))
        let readMs = Int(Date().timeIntervalSince(t0) * 1000)
        lastNodes = nodes
        lastLimits = (depth: maxDepth, nodes: maxNodes)
        let (lines, json) = render(nodes)
        var out: [String: Any] = ["count": nodes.count, "source": source, "pid": Int(pid),
                                  "screen": [Int(screen.width), Int(screen.height)], "text": lines.joined(separator: "\n"),
                                  "note": "坐标是屏幕点（左上角原点）；ui_tap 用 index 点元素（优先无障碍点击）"]
        if let b = frontBundle() { out["bundle_id"] = b }
        if !nodes.isEmpty { out["seq"] = Self.seqOf(nodes, fg: frontBundle() ?? "") }   // v4.0.58
        if nodes.count <= 120 { out["nodes"] = json }
        out["read_ms"] = readMs
        if lastReadPartial { out["partial"] = true; out["note"] = "控件树读取超时，只返回了已读到的部分（界面可能还在加载/动画）" }
        return out
    }
    private var automationInitializedOnce = false
    private func prepareNow() {
        typealias SetB = @convention(c) (Int32) -> Void
        if let f: SetB = Self.sym("_AXSSetAutomationEnabled", ["/usr/lib/libAccessibility.dylib"]) {
            let first = !automationInitializedOnce
            f(1); automationOn = true; automationInitializedOnce = true
            if first { Thread.sleep(forTimeInterval: 0.15) }
        }
        if let f: SetB = Self.sym("_AXSApplicationAccessibilitySetEnabled") { f(1) }
    }
    func suspendAutomationIfIdle() {
        q.async {
            guard self.automationOn else { return }
            typealias SetB = @convention(c) (Int32) -> Void
            if let f: SetB = Self.sym("_AXSSetAutomationEnabled", ["/usr/lib/libAccessibility.dylib"]) { f(0) }
            self.automationOn = false
        }
    }
    private func walk(_ el: AXRef, depth: Int, maxDepth: Int, maxNodes: Int, into nodes: inout [Node]) {
        guard depth <= maxDepth, nodes.count < maxNodes, !pastDeadline() else { return }
        for k in elements(copy(el, 5001)) {
            guard nodes.count < maxNodes, !pastDeadline() else { return }
            let n = node(k, depth: depth)
            if !n.label.isEmpty || !n.value.isEmpty || n.traits != 0 { nodes.append(n) }
            walk(Unmanaged.passUnretained(k).toOpaque(), depth: depth + 1, maxDepth: maxDepth, maxNodes: maxNodes, into: &nodes)
        }
    }
    /// fallback: AXRuntime's ObjC wrapper (AXElement.primaryApp.explorerElements), read with KVC after responds(to:)
    private func objcElements(_ maxNodes: Int, app appSel: String = "primaryApp") -> ([Node], Int32)? {
        guard let cls = NSClassFromString("AXElement") as AnyObject? else { return nil }
        let ps = NSSelectorFromString(appSel)
        guard cls.responds(to: ps), let app = cls.perform(ps)?.takeUnretainedValue() as? NSObject else { return nil }
        let pid = (kv(app, "pid") as? NSNumber)?.int32Value ?? 0
        var list: [NSObject] = []
        for k in ["explorerElements", "visibleElements"] {
            if let a = kv(app, k) as? [NSObject], !a.isEmpty { list = a; break }
        }
        var nodes: [Node] = []
        for e in list.prefix(maxNodes) {
            if pastDeadline() { break }
            let t = (kv(e, "traits") as? NSNumber)?.uint64Value ?? 0
            nodes.append(Node(role: Self.role(t), label: str(kv(e, "label")), value: str(kv(e, "value")),
                              frame: (kv(e, "frame") as? NSValue)?.cgRectValue ?? .zero, traits: t, depth: 0, ref: e))
        }
        return nodes.isEmpty ? nil : (nodes, pid)
    }
    private func kv(_ o: NSObject, _ k: String) -> AnyObject? {
        let (v, _) = safeObjC { () -> AnyObject? in
            o.responds(to: NSSelectorFromString(k)) ? o.value(forKey: k) as AnyObject? : nil
        }
        return v ?? nil
    }

    // ------------------------------------------------------------------ AX actions (v4.0.9)
    /// Wrap a C AXUIElementRef into an ObjC AXUIElement via +[AXUIElement uiElementWithAXElement:] (must run on main thread).
    private func axUIElementObj(_ ref: AnyObject) -> NSObject? {
        if let cls = NSClassFromString("AXUIElement"), let o = ref as? NSObject, o.isKind(of: cls) { return o }
        guard let cls = NSClassFromString("AXUIElement") as AnyObject? else { return nil }
        let sel = NSSelectorFromString("uiElementWithAXElement:")
        guard cls.responds(to: sel) else { return nil }
        return cls.perform(sel, with: ref)?.takeUnretainedValue() as? NSObject
    }
    /// the AXRuntime ObjC wrapper of an element: the node's own AXElement, AXElement.elementWithAXUIElement:,
    /// or AXElement.elementWithUIElement:(AXUIElement.uiElementWithAXElement:). Must run on main thread inside safeObjC.
    private func axObject(_ ref: AnyObject?) -> NSObject? {
        guard let ref = ref else { return nil }
        if let o = ref as? NSObject, let cls = NSClassFromString("AXElement"), o.isKind(of: cls) { return o }
        guard let cls = NSClassFromString("AXElement") as AnyObject? else { return nil }
        let selAX = NSSelectorFromString("elementWithAXUIElement:")
        if cls.responds(to: selAX), let o = cls.perform(selAX, with: ref)?.takeUnretainedValue() as? NSObject { return o }
        let selUI = NSSelectorFromString("elementWithUIElement:")
        if cls.responds(to: selUI), let uiEl = axUIElementObj(ref),
           let o = cls.perform(selUI, with: uiEl)?.takeUnretainedValue() as? NSObject { return o }
        return nil
    }
    /// press an element through accessibility (what XCTest / VoiceOver do): works without touch injection.
    /// Runs on main thread with Objective-C @try/@catch; tries AXElement press/activate, then AXUIElement performAXAction:2010 / AXUIElementPerformAction(2010).
    private func axPress(_ n: Node) -> String? {
        let (hit, _) = safeObjC(onMainThread: true) { () -> String? in
            if let o = self.axObject(n.ref) {
                typealias BoolNoArg = @convention(c) (AnyObject, Selector) -> Bool
                for s in ["press", "activate"] {
                    let sel = NSSelectorFromString(s)
                    if o.responds(to: sel), unsafeBitCast(o.method(for: sel), to: BoolNoArg.self)(o, sel) { return "ax_" + s }
                }
            }
            if let r = n.ref, !self.isObjC(r) {
                if let uiEl = self.axUIElementObj(r) {
                    let sel = NSSelectorFromString("performAXAction:")
                    if uiEl.responds(to: sel) {
                        typealias PerformInt = @convention(c) (AnyObject, Selector, Int32) -> Bool
                        if unsafeBitCast(uiEl.method(for: sel), to: PerformInt.self)(uiEl, sel, 2010 /* kAXPressAction */) {
                            return "ax_perform_2010"
                        }
                    }
                }
                if let perf = self.ax.performAction {
                    let el = Unmanaged.passUnretained(r).toOpaque()
                    if perf(el, 2010 /* kAXPressAction */) == 0 { return "ax_c_press" }
                }
            }
            return nil
        }
        return hit ?? nil
    }
    /// the app's focused element, for ui_type without an index (must run on main thread inside safeObjC)
    private func focusedObject() -> NSObject? {
        if let cls = NSClassFromString("AXElement") as AnyObject? {
            let ps = NSSelectorFromString("primaryApp")
            if cls.responds(to: ps), let app = cls.perform(ps)?.takeUnretainedValue() as? NSObject {
                for k in ["firstResponder", "focusedElement", "nativeFocusElement"] {
                    if let o = kv(app, k) as? NSObject { return o }
                }
            }
        }
        // v4.0.82 fallback: query C AXUIElement app focused attribute (3005 / 2093) and wrap into AXElement
        let (app, _) = appElement()
        if let app = app {
            defer { Unmanaged<AnyObject>.fromOpaque(app).release() }
            for attrId in [3005, 2093] {
                if let ref = copy(app, attrId), let obj = axObject(ref) { return obj }
            }
        }
        return nil
    }
    /// true for an ObjC AXElement (objc fallback), false for a C AXUIElementRef
    private func isObjC(_ r: AnyObject) -> Bool {
        guard let cls = NSClassFromString("AXElement"), let o = r as? NSObject else { return false }
        return o.isKind(of: cls)
    }
    private func axValue(_ o: NSObject?, _ ref: AnyObject?) -> String {
        let (val, _) = safeObjC(onMainThread: true) { () -> String in
            if let o = o { let v = self.str(self.kv(o, "value")); if !v.isEmpty { return v } }
            if let r = ref, !self.isObjC(r) { return self.str(self.copy(Unmanaged.passUnretained(r).toOpaque(), 2006)) }
            return ""
        }
        return val ?? ""
    }
    // ------------------------------------------------------------------ v4.0.22 placeholder-aware typing
    /// placeholders an empty text / search field reports as its AX value (UISearchBar's 「搜索」, Spotlight's 「搜索」,
    /// WeChat's 「搜索」 …): such a value is NOT text in the field.
    static let placeholderWords: Set<String> = ["搜索", "搜索框", "搜一搜", "搜索一下", "请输入", "输入", "search", "search field",
                                                "type here", "enter text"]
    /// v4.0.22 (user: searching 微信 put 「搜索微信」 in the box): the real text in a field. A value that is empty, equal
    /// to the field's placeholder (AX placeholderValue) or label, or a known placeholder word (搜索 / Search …) is
    /// the placeholder the field shows while empty, not content: it counts as "".
    static func realFieldText(_ value: String, label: String, placeholder: String) -> String {
        let v = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if v.isEmpty { return "" }
        let ph = placeholder.trimmingCharacters(in: .whitespacesAndNewlines)
        let lb = label.trimmingCharacters(in: .whitespacesAndNewlines)
        if (!ph.isEmpty && v == ph) || (!lb.isEmpty && v == lb) { return "" }
        if placeholderWords.contains(v.lowercased()) { return "" }
        return value
    }
    /// the field's AX placeholder (ObjC AXElement placeholderValue / placeholder), "" when unreadable
    private func axPlaceholder(_ o: NSObject?) -> String {
        guard let o = o else { return "" }
        let (v, _) = safeObjC(onMainThread: true) { () -> String in
            for k in ["placeholderValue", "placeholder"] {
                let s = self.str(self.kv(o, k)); if !s.isEmpty { return s }
            }
            return ""
        }
        return v ?? ""
    }
    /// the field's label (ObjC AXElement label), for placeholder detection when there is no Node
    private func axLabel(_ o: NSObject?, _ n: Node?) -> String {
        if let n = n, !n.label.isEmpty { return n.label }
        guard let o = o else { return "" }
        let (v, _) = safeObjC(onMainThread: true) { () -> String in self.str(self.kv(o, "label")) }
        return v ?? ""
    }
    /// set the field's AX value (C AXUIElementSetAttributeValue 2006, else ObjC setValue:) to exactly `text`
    private func axSetValue(_ o: NSObject?, _ n: Node?, _ text: String) -> Bool {
        if let r = n?.ref, !isObjC(r), let set = ax.set {
            let (ok, _) = safeObjC(onMainThread: true) { () -> Bool in
                set(Unmanaged.passUnretained(r).toOpaque(), Self.attr(2006), text as CFString) == 0
            }
            if ok == true { return true }
        }
        if let o = o {
            let (ok, _) = safeObjC(onMainThread: true) { () -> Bool in
                let sel = NSSelectorFromString("setValue:")
                guard o.responds(to: sel) else { return false }
                _ = o.perform(sel, with: text as NSString)
                return true
            }
            return ok == true
        }
        return false
    }
    /// insert text through accessibility; nil when it did not land (the caller pastes instead).
    /// v4.0.22: ui_type REPLACES what the field holds. The field's placeholder (「搜索」 in an empty search box, which
    /// AX reports as its value) is never treated as text: 4.0.21 wrote before + text = 「搜索微信」 through the AX
    /// set-value fallback. Existing real text is replaced (set value = text), not appended to with insertText:.
    private func axInsert(_ text: String, _ n: Node?) -> String? {
        let (targetPair, _) = safeObjC(onMainThread: true) { () -> (NSObject?, String) in
            let o = n.flatMap { self.axObject($0.ref) } ?? self.focusedObject()
            let before = self.axValue(o, n?.ref)
            return (o, before)
        }
        let o = targetPair?.0
        let rawBefore = targetPair?.1 ?? ""
        let placeholder = axPlaceholder(o)
        let label = axLabel(o, n)
        let before = Self.realFieldText(rawBefore, label: label, placeholder: placeholder)
        lastTypeTarget = o
        lastTypePlaceholder = placeholder.isEmpty ? (rawBefore != before ? rawBefore : "") : placeholder
        lastTypeLabel = label
        /// what the field holds now, with its placeholder counted as empty
        func now() -> String { Self.realFieldText(axValue(o, n?.ref), label: label, placeholder: lastTypePlaceholder) }
        /// the field holds exactly the text (a placeholder / old text glued in front of it does not count)
        func landed() -> Bool {
            let v = now().trimmingCharacters(in: .whitespacesAndNewlines)
            let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
            return v == t || (t.count > 60 && v.hasPrefix(String(t.prefix(60))))
        }
        // 1) the field already holds real text: replace it with a set value first (insertText: would append)
        if !before.isEmpty, axSetValue(o, n, text) {
            Thread.sleep(forTimeInterval: 0.25)
            if landed() { return "ax_set_value" }
        }
        // 2) an empty field (placeholder only): insertText: like the keyboard does
        if let o = o, before.isEmpty {
            let (sent, _) = safeObjC(onMainThread: true) { () -> Bool in
                let sel = NSSelectorFromString("insertText:")
                guard o.responds(to: sel) else { return false }
                typealias Ins = @convention(c) (AnyObject, Selector, NSString) -> Void
                unsafeBitCast(o.method(for: sel), to: Ins.self)(o, sel, text as NSString)
                return true
            }
            if sent == true {
                Thread.sleep(forTimeInterval: 0.25)
                if landed() { return "ax_insert" }
                // something landed but not exactly the text (e.g. 「搜索微信」): overwrite it with the text alone
                if now().contains(String(text.prefix(8))), axSetValue(o, n, text) {
                    Thread.sleep(forTimeInterval: 0.25)
                    if landed() { return "ax_insert+set_value" }
                }
            }
        }
        // 3) set value = the text alone (never before + text: before may be the 「搜索」 placeholder)
        if axSetValue(o, n, text) {
            Thread.sleep(forTimeInterval: 0.25)
            if landed() { return "ax_set_value" }
        }
        return nil
    }

    // ------------------------------------------------------------------ HID (touch + keys)
    struct HID {
        typealias Create = @convention(c) (CFAllocator?) -> UnsafeMutableRawPointer?
        typealias Digitizer = @convention(c) (CFAllocator?, UInt64, UInt32, UInt32, UInt32, UInt32, UInt32,
                                              Double, Double, Double, Double, Double, UInt8, UInt8, UInt32) -> UnsafeMutableRawPointer?
        typealias Finger = @convention(c) (CFAllocator?, UInt64, UInt32, UInt32, UInt32,
                                           Double, Double, Double, Double, Double, UInt8, UInt8, UInt32) -> UnsafeMutableRawPointer?
        typealias Keyboard = @convention(c) (CFAllocator?, UInt64, UInt32, UInt32, UInt8, UInt32) -> UnsafeMutableRawPointer?
        typealias Append = @convention(c) (UnsafeMutableRawPointer, UnsafeMutableRawPointer, UInt32) -> Void
        typealias SetInt = @convention(c) (UnsafeMutableRawPointer, UInt32, Int) -> Void
        typealias SetFloat = @convention(c) (UnsafeMutableRawPointer, UInt32, Double) -> Void
        typealias SetSender = @convention(c) (UnsafeMutableRawPointer, UInt64) -> Void
        typealias Dispatch = @convention(c) (UnsafeMutableRawPointer, UnsafeMutableRawPointer) -> Void
        var client: UnsafeMutableRawPointer?
        var digitizer: Digitizer?, finger: Finger?, keyboard: Keyboard?, append: Append?
        var setInt: SetInt?, setFloat: SetFloat?, setSender: SetSender?, dispatch: Dispatch?
        var ok: Bool { client != nil && digitizer != nil && finger != nil && append != nil && dispatch != nil && setInt != nil }
    }
    private static let iokit = ["/System/Library/Frameworks/IOKit.framework/IOKit"]
    lazy var hid: HID = {
        var h = HID()
        let create: HID.Create? = Self.sym("IOHIDEventSystemClientCreate", Self.iokit)
        h.client = create?(kCFAllocatorDefault)
        h.digitizer = Self.sym("IOHIDEventCreateDigitizerEvent"); h.finger = Self.sym("IOHIDEventCreateDigitizerFingerEvent")
        h.keyboard = Self.sym("IOHIDEventCreateKeyboardEvent"); h.append = Self.sym("IOHIDEventAppendEvent")
        h.setInt = Self.sym("IOHIDEventSetIntegerValue"); h.setFloat = Self.sym("IOHIDEventSetFloatValue")
        h.setSender = Self.sym("IOHIDEventSetSenderID"); h.dispatch = Self.sym("IOHIDEventSystemClientDispatchEvent")
        return h
    }()
    func needHID() throws {
        guard hid.ok else { throw Fail(msg: "IOHIDEventSystemClient 不可用（缺少私有符号或 com.apple.private.hid.client.event-dispatch 权限）") }
    }

    // v4.0.9 sender id: backboardd only routes a digitizer event to the screen when it looks like it came from the
    // built-in touch screen. Order: what the 自检 calibrated > the sender of a real touch seen by the monitor >
    // the touch-screen service's registry id > 0x8000000817319372 (ZXTouch / IOS13-SimulateTouch / TrollVNC).
    static let knownSenders: [UInt64] = [0x8000000817319372, 0x8000000817319371, 0x000000010000027F]
    private var observedSenders: [UInt64] = []
    private var observedSender: UInt64 {
        senderLock.lock(); defer { senderLock.unlock() }
        return observedSenders.first ?? 0
    }
    private func snapshotObservedSenders() -> [UInt64] {
        senderLock.lock(); defer { senderLock.unlock() }
        return observedSenders
    }
    private func loadBootSenders() {
        guard let raw = UserDefaults.standard.string(forKey: Self.bootSendersKey) else { return }
        let parts = raw.split(separator: "|", maxSplits: 1)
        guard parts.count == 2, String(parts[0]) == Self.bootTag else {
            UserDefaults.standard.removeObject(forKey: Self.bootSendersKey)
            return
        }
        var list: [UInt64] = []
        for h in parts[1].split(separator: ",") {
            if let v = UInt64(h.replacingOccurrences(of: "0x", with: ""), radix: 16),
               v != 0, !Self.knownSenders.contains(v), !list.contains(v) {
                list.append(v)
            }
        }
        guard !list.isEmpty else { return }
        senderLock.lock()
        observedSenders = Array(list.prefix(4))
        lastWorkingPref = (Self.helperPath != nil ? "helper" : "app", list[0])
        senderLock.unlock()
    }
    private func saveBootSenders(_ list: [UInt64]) {
        guard !list.isEmpty else { return }
        let hexes = list.prefix(4).map { String($0, radix: 16) }.joined(separator: ",")
        UserDefaults.standard.set("\(Self.bootTag)|\(hexes)", forKey: Self.bootSendersKey)
    }
    private static func isPrimaryMultitouchSender(_ s: UInt64) -> Bool {
        // 48-bit BkHID hardware multitouch sender IDs (e.g. 0x00065BCCAEA00000 / 0x00065FAFE7400001) have high32 > 1,
        // whereas secondary IORegistry service IDs (0x0000000100000918) have high32 == 1.
        let hi = s >> 32
        return hi > 1 && (s >> 48) == 0 && !knownSenders.contains(s)
    }
    private func recordObservedSender(_ s: UInt64) {
        guard s != 0, !Self.knownSenders.contains(s) else { return }
        senderLock.lock()
        let prevFirst = observedSenders.first
        observedSenders.removeAll { $0 == s }
        if Self.isPrimaryMultitouchSender(s) {
            observedSenders.insert(s, at: 0)
            // Also include page-aligned base sender (e.g. 0x00065FAFE7400000 alongside ...0001) right behind it
            let base = s & ~UInt64(0xFFF)
            if base != 0 && base != s {
                observedSenders.removeAll { $0 == base }
                let pos = min(1, observedSenders.count)
                observedSenders.insert(base, at: pos)
            }
        } else {
            // Never let a trailing 0x100000918 callback push a real 48-bit multitouch sender out of slot 0
            let firstNonPrimary = observedSenders.firstIndex(where: { !Self.isPrimaryMultitouchSender($0) }) ?? observedSenders.count
            observedSenders.insert(s, at: firstNonPrimary)
        }
        if observedSenders.count > 5 { observedSenders = Array(observedSenders.prefix(5)) }
        if lastWorkingPref == nil || Self.knownSenders.contains(lastWorkingPref?.1 ?? 0) {
            lastWorkingPref = (touchRoute, observedSenders[0])
        }
        let changedOrder = (observedSenders.first != prevFirst)
        let snap = observedSenders
        senderLock.unlock()
        if changedOrder {
            saveBootSenders(snap)
        }
    }
    private var lastInjectEndAt: TimeInterval = 0
    var injecting = false {
        didSet { if oldValue && !injecting { lastInjectEndAt = ProcessInfo.processInfo.systemUptime } }
    }
    var touchCalibrated: Bool { UserDefaults.standard.string(forKey: "uictl_sender") != nil }
    var touchCoords: String { UserDefaults.standard.string(forKey: "uictl_coords") ?? "norm" }
    var touchSender: UInt64 {
        let obs = observedSender
        if obs != 0 { return obs }
        if let w = lastWorkingPref?.1, w != 0, !Self.knownSenders.contains(w) { return w }
        if let s = UserDefaults.standard.string(forKey: "uictl_sender"),
           let v = UInt64(s.replacingOccurrences(of: "0x", with: ""), radix: 16), v != 0 { return v }
        if let w = lastWorkingPref?.1, w != 0 { return w }
        return serviceSenders().first ?? Self.knownSenders[0]
    }
    private lazy var services: [UInt64] = discoverServices()
    func serviceSenders() -> [UInt64] { services }
    /// registry ids of actual Digitizer HID services (PrimaryUsagePage 0x0D Digitizer, prioritizing 0x04 TouchScreen).
    /// v4.0.81: excludes non-digitizer DisplayIntegrated sensors (such as ALS / Backlight 0x100000918) that cannot dispatch touches.
    private func discoverServices() -> [UInt64] {
        typealias CopyServices = @convention(c) (UnsafeMutableRawPointer) -> Unmanaged<CFArray>?
        typealias CopyProp = @convention(c) (UnsafeRawPointer, CFString) -> Unmanaged<CFTypeRef>?
        typealias GetReg = @convention(c) (UnsafeRawPointer) -> Unmanaged<CFTypeRef>?
        guard let c = hid.client, let cs: CopyServices = Self.sym("IOHIDEventSystemClientCopyServices", Self.iokit),
              let cp: CopyProp = Self.sym("IOHIDServiceClientCopyProperty"), let gr: GetReg = Self.sym("IOHIDServiceClientGetRegistryID"),
              let arr = cs(c)?.takeRetainedValue() else { return [] }
        var primaryTouch: [UInt64] = []
        var secondaryIntegrated: [UInt64] = []
        for i in 0..<CFArrayGetCount(arr) {
            guard let sp = CFArrayGetValueAtIndex(arr, i) else { continue }
            func num(_ k: String) -> Int { (cp(sp, k as CFString)?.takeRetainedValue() as? NSNumber)?.intValue ?? -1 }
            let page = num("PrimaryUsagePage")
            let usage = num("PrimaryUsage")
            var isDigitizer = (page == 0x0D)
            if !isDigitizer, let pairs = cp(sp, "DeviceUsagePairs" as CFString)?.takeRetainedValue() as? [[String: Any]] {
                for pair in pairs {
                    if (pair["DeviceUsagePage"] as? NSNumber)?.intValue == 0x0D { isDigitizer = true; break }
                }
            }
            guard isDigitizer else { continue }
            let isTouchScreen = (page == 0x0D && usage == 0x04)
            let integrated = (cp(sp, "DisplayIntegrated" as CFString)?.takeRetainedValue() as? NSNumber)?.boolValue ?? true
            guard isTouchScreen || integrated,
                  let id = (gr(sp)?.takeRetainedValue() as? NSNumber)?.uint64Value, id != 0 else { continue }
            if isTouchScreen {
                if !primaryTouch.contains(id) { primaryTouch.append(id) }
            } else if !primaryTouch.contains(id) && !secondaryIntegrated.contains(id) {
                secondaryIntegrated.append(id)
            }
        }
        return primaryTouch + secondaryIntegrated
    }
    /// watch real touches (a type=1 Monitor client) and remember their sender id; needs …hid.client.event-monitor
    private var monitorClient: UnsafeMutableRawPointer?
    static var monitorSink: ((UInt64) -> Void)?
    private func startTouchMonitor() {
        guard monitorClient == nil else { return }
        typealias CreateWithType = @convention(c) (CFAllocator?, Int32, CFDictionary?) -> UnsafeMutableRawPointer?
        typealias Create = @convention(c) (CFAllocator?) -> UnsafeMutableRawPointer?
        typealias Callback = @convention(c) (UnsafeMutableRawPointer?, UnsafeMutableRawPointer?, UnsafeMutableRawPointer?, UnsafeMutableRawPointer?) -> Void
        typealias Register = @convention(c) (UnsafeMutableRawPointer, Callback, UnsafeMutableRawPointer?, UnsafeMutableRawPointer?) -> Void
        typealias Schedule = @convention(c) (UnsafeMutableRawPointer, CFRunLoop, CFString) -> Void
        let cwt: CreateWithType? = Self.sym("IOHIDEventSystemClientCreateWithType", Self.iokit)
        let create: Create? = Self.sym("IOHIDEventSystemClientCreate", Self.iokit)
        guard let reg: Register = Self.sym("IOHIDEventSystemClientRegisterEventCallback", Self.iokit),
              let sched: Schedule = Self.sym("IOHIDEventSystemClientScheduleWithRunLoop", Self.iokit),
              let c = cwt?(kCFAllocatorDefault, 1 /* kIOHIDEventSystemClientTypeMonitor */, nil) ?? create?(kCFAllocatorDefault) else { return }
        monitorClient = c
        Self.monitorSink = { [weak self] s in
            guard let self = self, !self.injecting, s != 0, !Self.knownSenders.contains(s) else { return }
            guard ProcessInfo.processInfo.systemUptime - self.lastInjectEndAt > 0.25 else { return }
            self.recordObservedSender(s)
        }
        let cb: Callback = { _, _, _, ev in
            typealias GetType = @convention(c) (UnsafeMutableRawPointer) -> UInt32
            typealias GetSender = @convention(c) (UnsafeMutableRawPointer) -> UInt64
            typealias GetInt = @convention(c) (UnsafeMutableRawPointer, UInt32) -> Int
            typealias GetChildren = @convention(c) (UnsafeMutableRawPointer) -> Unmanaged<CFArray>?
            guard let ev = ev, let gt: GetType = UIControl.sym("IOHIDEventGetType"), gt(ev) == 11,   // digitizer
                  let gs: GetSender = UIControl.sym("IOHIDEventGetSenderID") else { return }
            if let gi: GetInt = UIControl.sym("IOHIDEventGetIntegerValue") {
                var touched = gi(ev, 0xB0009 /* kIOHIDEventFieldDigitizerTouch */) != 0
                if !touched, let gc: GetChildren = UIControl.sym("IOHIDEventGetChildren"), let kids = gc(ev)?.takeUnretainedValue() {
                    for i in 0..<CFArrayGetCount(kids) {
                        if let ch = CFArrayGetValueAtIndex(kids, i) {
                            let mp = UnsafeMutableRawPointer(mutating: ch)
                            if gi(mp, 0xB0009) != 0 { touched = true; break }
                        }
                    }
                }
                guard touched else { return }
            }
            UIControl.monitorSink?(gs(ev))
        }
        reg(c, cb, nil, nil)
        let attach = { sched(c, CFRunLoopGetMain(), CFRunLoopMode.commonModes.rawValue) }
        if Thread.isMainThread { attach() } else { DispatchQueue.main.async(execute: attach) }
    }

    func send(_ ev: UnsafeMutableRawPointer, sender: UInt64? = nil) {
        hid.setSender?(ev, sender ?? touchSender)
        if let c = hid.client { hid.dispatch?(c, ev) }
        Unmanaged<AnyObject>.fromOpaque(ev).release()
    }
    enum Phase { case down, move, up }
    /// one hand (parent) event with one finger (child). v4.0.9 fixes, after WebKit HIDEventGenerator / TrollVNC
    /// STHIDEventGenerator / ZXTouch: IsDisplayIntegrated is field 0xB0019 (4.0.8 wrote 0xB0018 = ChildEventMask,
    /// so the event never belonged to the screen); range = touch on the parent; Range|Touch|Identity on down/up,
    /// Position on move, the same mask on parent and finger; x / y normalised 0…1 (or pixels, by calibration).
    func touch(_ phase: Phase, _ p: CGPoint, sender: UInt64? = nil, coords: String? = nil) {
        let s = screen
        var x = Double(min(max(p.x / s.width, 0), 1)), y = Double(min(max(p.y / s.height, 0), 1))
        if (coords ?? touchCoords) == "pixel" {
            let sc = nativeScale
            x = Double(p.x) * sc; y = Double(p.y) * sc
        }
        let t = mach_absolute_time()
        let touching: UInt8 = phase == .up ? 0 : 1
        let mask: UInt32
        switch phase {
        case .down: mask = (0x1 | 0x2 | 0x20) | 0x4  // Range | Touch | Identity | Position
        case .move: mask = 0x4                       // Position
        case .up:   mask = (0x1 | 0x2) | 0x4         // Range | Touch | Position
        }
        // v4.0.79: pass (x, y) on parent hand event too for multi-window hit-testing (WeChat)
        guard let hand = hid.digitizer?(kCFAllocatorDefault, t, 3 /* hand */, 0, 0, mask, 0, x, y, 0, 0, 0, touching, touching, 0)
        else { return }
        let sid = sender ?? touchSender
        hid.setInt?(hand, 4, 1)          // kIOHIDEventFieldIsBuiltIn
        hid.setInt?(hand, 0xB0019, 1)    // kIOHIDEventFieldDigitizerIsDisplayIntegrated
        if let f = hid.finger?(kCFAllocatorDefault, t, 2, 2, mask, x, y, 0, touching == 1 ? 0.5 : 0, 0, touching, touching, 0) {
            hid.setInt?(f, 4, 1)
            hid.setInt?(f, 0xB0019, 1)
            hid.setFloat?(f, 0xB0014, touching == 1 ? 5 : 0)   // major radius
            hid.setFloat?(f, 0xB0015, touching == 1 ? 5 : 0)   // minor radius
            hid.setSender?(f, sid)
            hid.append?(hand, f, 0)
            Unmanaged<AnyObject>.fromOpaque(f).release()
        }
        injecting = true
        send(hand, sender: sid)
        injecting = false
    }
    // ------------------------------------------------------------------ v4.0.61 touch routes
    /// "app" = this process's IOHIDEventSystemClient (what 4.0.9-4.0.60 used; the 自检 only ever proved it on aiw's own
    /// window), "helper" = the root aiwhelper injects the whole gesture (TrollVNC's way). The 自检 tries both on a row
    /// in 设置 and saves the one that opened it; until then the helper goes first. A tap in another app that changes
    /// nothing is tried once more on the other route, and the route that worked is saved.
    static let helperPath: String? = {
        let p = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
        return FileManager.default.fileExists(atPath: p) ? p : nil
    }()
    var touchRoute: String {
        if let r = UserDefaults.standard.string(forKey: "uictl_route"), r == "app" || r == "helper" { return r }
        return Self.helperPath != nil ? "helper" : "app"
    }
    private(set) var lastRoute = ""
    private(set) var lastSender: UInt64 = 0
    var activePref: (String, UInt64)?
    private var sessionAppPrefs: [String: (String, UInt64)] = [:]
    private var lastWorkingPref: (String, UInt64)?
    func prefFor(_ bundle: String) -> (String, UInt64)? {
        if !bundle.isEmpty {
            UserDefaults.standard.removeObject(forKey: "uictl_app_\(bundle)")
        }
        senderLock.lock(); defer { senderLock.unlock() }
        let obs = observedSenders.first ?? 0
        if !bundle.isEmpty, let p = sessionAppPrefs[bundle], p.1 != 0 {
            if obs != 0 && Self.knownSenders.contains(p.1) {
                return (p.0, obs)
            }
            return p
        }
        if let w = lastWorkingPref, w.1 != 0, !Self.knownSenders.contains(w.1) {
            return w
        }
        if obs != 0 {
            return (lastWorkingPref?.0 ?? touchRoute, obs)
        }
        return lastWorkingPref
    }
    private func rememberWorkingPref(app: String, route: String, sender: UInt64) {
        guard sender != 0, !route.isEmpty else { return }
        senderLock.lock()
        let obs = observedSenders.first ?? 0
        if obs == 0 || !Self.knownSenders.contains(sender) {
            lastWorkingPref = (route, sender)
            if !app.isEmpty { sessionAppPrefs[app] = (route, sender) }
        }
        senderLock.unlock()
    }
    private func invalidatePref(app: String) {
        senderLock.lock()
        if !app.isEmpty { sessionAppPrefs.removeValue(forKey: app) }
        senderLock.unlock()
        if !app.isEmpty {
            UserDefaults.standard.removeObject(forKey: "uictl_app_\(app)")
        }
    }
    func retryCandidates(excluding: (String, UInt64)) -> [(String, UInt64)] {
        var senders: [UInt64] = []
        var candidates: [UInt64] = []
        senderLock.lock()
        let w = lastWorkingPref?.1
        let obsList = self.observedSenders
        senderLock.unlock()
        candidates.append(contentsOf: obsList)
        for s in obsList where Self.isPrimaryMultitouchSender(s) && (s & 0xFFF) != 0 {
            candidates.append(s & ~UInt64(0xFFF))
        }
        if let w = w { candidates.append(w) }
        candidates.append(contentsOf: services)
        candidates.append(touchSender)
        candidates.append(contentsOf: Self.knownSenders)
        for v in candidates where v != 0 && !senders.contains(v) { senders.append(v) }
        // v4.0.82: interleave helper and app routes on top senders so neither route can starve the other out of retries
        var out: [(String, UInt64)] = []
        let routes: [String] = Self.helperPath != nil ? ["helper", "app"] : ["app"]
        for v in senders.prefix(4) {
            for rt in routes where !(rt == excluding.0 && v == excluding.1) {
                out.append((rt, v))
            }
        }
        if Self.helperPath != nil {
            for v in senders.dropFirst(4) where !("helper" == excluding.0 && v == excluding.1) {
                out.append(("helper", v))
            }
        }
        return Array(out.prefix(8))
    }
    enum Step { case down(CGPoint), move(CGPoint), up(CGPoint), wait(Double) }
    /// v4.0.69: top safe-area inset (47-59 pt on notched / Dynamic Island iPhones). Taps inside the status bar are
    /// intercepted by iOS (scroll-to-top) and never reach an app's navigation bar.
    private var topSafeInset: CGFloat {
        onMain {
            let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
            let top = scenes.flatMap { $0.windows }.map { $0.safeAreaInsets.top }.max() ?? 0
            return top > 0 ? top : (screen.height >= 800 ? 47 : 20)
        }
    }
    /// Persistent touch daemon over /tmp/aiw-touch.sock (<5 ms overhead); lazily starts on first use.
    private static let touchSockPath = "/tmp/aiw-touch.sock"
    private var touchDaemonRefreshed = false
    private func connectTouchSock() -> Int32 {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return -1 }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(Self.touchSockPath.utf8)
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            for (i, b) in bytes.prefix(raw.count - 1).enumerated() { raw[i] = b }
        }
        let ok = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) == 0
            }
        }
        if !ok { close(fd); return -1 }
        var tv = timeval(tv_sec: 15, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        var nosig: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, socklen_t(MemoryLayout<Int32>.size))
        return fd
    }
    private func helperSocketGesture(_ payload: String, path: String) -> Bool {
        if !touchDaemonRefreshed {
            touchDaemonRefreshed = true
            // v4.0.79 / v4.0.82: replace any older touch-daemon cleanly and wait for the new socket bind
            _ = AIWSpawnHelperDetached(path, ["touch-daemon"])
            Thread.sleep(forTimeInterval: 0.14)
        }
        var fd = connectTouchSock()
        if fd < 0 {
            let pid = AIWSpawnHelperDetached(path, ["touch-daemon"])
            guard pid > 0 else { return false }
            let end = Date().addingTimeInterval(0.35)
            while Date() < end {
                Thread.sleep(forTimeInterval: 0.025)
                fd = connectTouchSock()
                if fd >= 0 { break }
            }
        }
        guard fd >= 0 else { return false }
        defer { close(fd) }
        let line = payload + "\n"
        let sent = line.withCString { cstr -> Bool in
            var off = 0
            let total = strlen(cstr)
            while off < total {
                let n = Darwin.write(fd, cstr.advanced(by: off), total - off)
                if n <= 0 { return false }
                off += n
            }
            return true
        }
        guard sent else { return false }
        var buf = [UInt8](repeating: 0, count: 256)
        let n = Darwin.read(fd, &buf, buf.count - 1)
        guard n > 0 else { return false }
        let reply = String(decoding: buf.prefix(n), as: UTF8.self)
        return reply.contains("\"ok\":true")
    }
    /// one gesture through the root helper (warm Unix-socket daemon first, one-shot posix_spawn fallback)
    private func helperGesture(_ steps: [Step], sender: UInt64? = nil, coords: String? = nil) -> Bool {
        guard let path = Self.helperPath else { return false }
        let s = screen
        func pt(_ p: CGPoint) -> String { String(format: "%.1f,%.1f", p.x, p.y) }
        var args = ["touch", Self.hex(sender ?? touchSender).replacingOccurrences(of: "0x", with: ""), coords ?? touchCoords,
                    String(format: "%.1f", s.width), String(format: "%.1f", s.height), String(format: "%.3f", nativeScale)]
        for st in steps {
            switch st {
            case .down(let p): args.append("d," + pt(p))
            case .move(let p): args.append("m," + pt(p))
            case .up(let p): args.append("u," + pt(p))
            case .wait(let sec): args.append(String(format: "w,%.0f", sec * 1000))
            }
        }
        injecting = true
        if helperSocketGesture(args.dropFirst().joined(separator: " "), path: path) {
            injecting = false
            return true
        }
        var out: NSString?, err: NSString?
        let rc = AIWSpawnHelper(path, args, 15, &out, &err)
        injecting = false
        return rc == 0 && ((out as String?) ?? "").contains("\"ok\":true")
    }
    /// play steps on the given route (nil = touchRoute); the route that actually ran is in lastRoute
    func play(_ steps: [Step], sender: UInt64? = nil, coords: String? = nil, route: String? = nil) {
        let sender = sender ?? activePref?.1, route = route ?? activePref?.0
        lastSender = sender ?? touchSender
        if (route ?? touchRoute) == "helper", helperGesture(steps, sender: sender, coords: coords) { lastRoute = "helper"; return }
        for st in steps {
            switch st {
            case .down(let p): touch(.down, p, sender: sender, coords: coords)
            case .move(let p): touch(.move, p, sender: sender, coords: coords)
            case .up(let p): touch(.up, p, sender: sender, coords: coords)
            case .wait(let sec): Thread.sleep(forTimeInterval: sec)
            }
        }
        lastRoute = "app"
    }
    private func touchTap(_ p: CGPoint, hold: Double = 0.08, sender: UInt64? = nil, coords: String? = nil, route: String? = nil) {
        play([.down(p), .wait(hold), .up(p)], sender: sender, coords: coords, route: route)
    }
    /// keyboard / consumer keys keep 4.0.8's sender id: home worked with it on the real phone
    static let keySender: UInt64 = 0x8000000817319371
    private func keyPress(_ page: UInt32, _ usage: UInt32, hold: Double = 0.06) {
        for down in [UInt8(1), UInt8(0)] {
            if let ev = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), page, usage, down, 0) { send(ev, sender: Self.keySender) }
            if down == 1 { Thread.sleep(forTimeInterval: hold) }
        }
    }

    /// ui_tap: with an index, first an accessibility press on that element (works even when touch injection does not),
    /// then — if the screen did not change — a synthetic touch at its center. x / y = touch only.
    private func tapVerified(_ a: [String: Any], verify: Bool) throws -> [String: Any] {
        var p: CGPoint
        var what: [String: Any] = [:]
        var target: Node?
        if let i = Self.int(a["index"]) {
            try checkSeq(a)   // v4.0.58
            guard i >= 0, i < lastNodes.count else { throw Fail(msg: "没有序号 \(i) 的元素：先调用 ui_tree（共 \(lastNodes.count) 个）") }
            let n = lastNodes[i]
            target = n
            let top = topSafeInset
            // v4.0.69: if an element straddles the status bar, aim at its visible lower portion so iOS doesn't swallow the tap
            let y = (top >= 44 && n.frame.minY < top && n.frame.maxY > top + 6) ? (top + n.frame.maxY) / 2 : n.frame.midY
            p = CGPoint(x: n.frame.midX, y: y)
            what = ["index": i, "label": n.label]
        } else {
            guard let x = DeviceBridge.number(a["x"]), let y = DeviceBridge.number(a["y"]) else { throw Fail(msg: "缺少 x / y") }
            let top = topSafeInset
            let fgNow = frontBundle() ?? ""
            let safeY = (top >= 44 && fgNow != "com.apple.springboard" && y >= Double(top) - 14 && y < Double(top) + 2)
                ? Double(top) + 4 : y
            p = CGPoint(x: x, y: safeY)
        }
        let s = screen
        let longMs = Self.int(a["long_ms"])
        let hold = Double(longMs ?? 80) / 1000
        let mode = (a["mode"] as? String) ?? "auto"   // auto | ax | touch
        var methods: [String] = []
        let pre = verify ? snapshot(store: false) : nil
        var post: [String: Any] = [:]
        try checkScreenAction()
        if let n = target, longMs == nil, mode != "touch" {
            if let m = axPress(n) {
                methods.append(m)
                if let pre = pre { post = verifyAfter(pre, wait: 0.3) }
                if pre == nil || post["changed"] as? Bool == true || mode == "ax" {
                    return what.merging(["tapped": true, "method": m, "x": Int(p.x), "y": Int(p.y)]) { a, _ in a }
                        .merging(post) { a, _ in a }
                }
                // v4.0.78: live calls also check stop/foreground/size before falling back to touch
                try checkScreenAction()
            } else if mode == "ax" {
                throw Fail(msg: "这个元素不支持无障碍点击（AXElement press/activate 不可用或返回 NO）")
            }
        }
        if mode == "ax" { throw Fail(msg: "mode=ax 需要 index（ui_tree 的序号）") }
        try needHID()
        if target != nil { guard target!.frame.width > 0, target!.frame.height > 0 else { throw Fail(msg: "元素没有位置信息，改用 x/y 或截图定位") } }
        guard p.x >= 0, p.y >= 0, p.x <= s.width, p.y <= s.height else { throw Fail(msg: "坐标 (\(Int(p.x)),\(Int(p.y))) 不在屏幕内（\(Int(s.width))x\(Int(s.height))）") }
        let pref = pre.flatMap { prefFor($0.fg) }   // v4.0.67: what worked in this app before
        try checkScreenAction()
        touchTap(p, hold: hold, sender: pref?.1, route: pref?.0)
        methods.append("touch")
        var out = what.merging(["tapped": true, "x": Int(p.x), "y": Int(p.y), "long": hold > 0.2,
                                "method": methods.joined(separator: "+"), "sender": Self.hex(lastSender), "route": lastRoute]) { a, _ in a }
        if let pre = pre { out.merge(verifyAfter(pre, wait: 0.22)) { a, _ in a } } else { Thread.sleep(forTimeInterval: 0.22) }
        // v4.0.67 / v4.0.79: share working sender across apps in-memory (and purge legacy uictl_app_* keys); on failure
        // try all distinct candidate senders on root helper first, guarded by checkScreenAction() per retry.
        let own = Bundle.main.bundleIdentifier ?? ""
        if let pre = pre, pre.fg != own {
            UserDefaults.standard.removeObject(forKey: "uictl_app_\(pre.fg)")
            if out["changed"] as? Bool == true {
                rememberWorkingPref(app: pre.fg, route: lastRoute, sender: lastSender)
            } else if out["changed"] as? Bool == false {
                invalidatePref(app: pre.fg)
                var tried = ["\(lastRoute)/\(Self.hex(lastSender))"]
                for (r, sid) in retryCandidates(excluding: (lastRoute, lastSender)) {
                    try checkScreenAction()
                    touchTap(p, hold: hold, sender: sid, route: r)
                    let pxOnly = Self.noRecursiveWalkApps.contains(pre.fg)
                    let again = verifyAfter(pre, wait: 0.16, settleLimit: 0.25, pixelsOnly: pxOnly)
                    tried.append("\(lastRoute)/\(Self.hex(sid))")
                    if again["changed"] as? Bool == true {
                        out.removeValue(forKey: "note")
                        out.removeValue(forKey: "warning")
                    }
                    out.merge(again) { _, b in b }
                    out["route"] = lastRoute
                    out["sender"] = Self.hex(sid)
                    if again["changed"] as? Bool == true {
                        rememberWorkingPref(app: pre.fg, route: lastRoute, sender: sid)
                        AiwDiag.log("界面", "\(pre.fg) 里点击改用 \(lastRoute) / sender \(Self.hex(sid)) 后生效，已记住")
                        break
                    }
                }
                out["method"] = (methods + ["tried " + tried.joined(separator: ",")]).joined(separator: "+")
            }
        }
        return out
    }

    private func drag(_ from: CGPoint, _ to: CGPoint, _ seconds: Double, sender: UInt64? = nil, coords: String? = nil, route: String? = nil) {
        let n = max(5, Int(seconds / 0.014))
        var st: [Step] = [.down(from), .wait(0.025)]
        for i in 1...n {
            let t = Double(i) / Double(n)
            let eased = 0.35 * t + 0.65 * t * t
            st.append(.wait(seconds / Double(n)))
            st.append(.move(CGPoint(x: from.x + (to.x - from.x) * eased, y: from.y + (to.y - from.y) * eased)))
        }
        st.append(.wait(0.012))
        st.append(.up(to))
        play(st, sender: sender, coords: coords, route: route)
    }
    private func swipe(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        let s = screen
        let dur = Double(Self.int(a["duration_ms"]) ?? 220) / 1000
        var from: CGPoint, to: CGPoint
        if let d = a["direction"] as? String {
            let cx = s.width * 0.5, cy = s.height * 0.52, dx = s.width * 0.36
            switch d {
            case "up": from = CGPoint(x: cx, y: s.height * 0.74); to = CGPoint(x: cx, y: s.height * 0.24)
            case "down": from = CGPoint(x: cx, y: s.height * 0.28); to = CGPoint(x: cx, y: s.height * 0.74)
            case "left": from = CGPoint(x: cx + dx, y: cy); to = CGPoint(x: cx - dx, y: cy)
            default: from = CGPoint(x: cx - dx, y: cy); to = CGPoint(x: cx + dx, y: cy)
            }
        } else {
            guard let x1 = DeviceBridge.number(a["x1"]), let y1 = DeviceBridge.number(a["y1"]),
                  let x2 = DeviceBridge.number(a["x2"]), let y2 = DeviceBridge.number(a["y2"]) else { throw Fail(msg: "缺少 x1 y1 x2 y2") }
            from = CGPoint(x: x1, y: y1); to = CGPoint(x: x2, y: y2)
        }
        drag(from, to, dur)
        return ["swiped": true, "from": [Int(from.x), Int(from.y)], "to": [Int(to.x), Int(to.y)],
                "route": lastRoute, "sender": Self.hex(lastSender)]
    }

    private func key(_ k: String) throws -> [String: Any] {
        try needHID()
        let s = screen
        switch k {
        case "home": keyPress(0x0C, 0x40)                                   // Consumer Menu
        case "app_switcher": keyPress(0x0C, 0x40); Thread.sleep(forTimeInterval: 0.12); keyPress(0x0C, 0x40)
        case "lock": keyPress(0x0C, 0x30)                                   // Consumer Power
        case "volume_up": keyPress(0x0C, 0xE9)
        case "volume_down": keyPress(0x0C, 0xEA)
        case "enter": keyPress(0x07, 0x28)
        case "delete": keyPress(0x07, 0x2A)
        case "back": drag(CGPoint(x: 1, y: s.height * 0.45), CGPoint(x: s.width * 0.7, y: s.height * 0.45), 0.25)   // edge swipe
        default: throw Fail(msg: "不支持的按键 \(k)")
        }
        return ["pressed": k]
    }

    /// v4.0.9: accessibility insert into the target / focused field first, then pasteboard + ⌘V (HID keyboard chord)
    private func type(_ a: [String: Any]) throws -> [String: Any] {
        let text = a["text"] as? String ?? ""
        let enter = a["enter"] as? Bool ?? false
        guard !text.isEmpty else { throw Fail(msg: "text 为空") }
        var n: Node?
        if let i = Self.int(a["index"]) {
            try checkSeq(a)   // v4.0.58
            guard i >= 0, i < lastNodes.count else { throw Fail(msg: "没有序号 \(i) 的元素：先调用 ui_tree") }
            n = lastNodes[i]
        } else if let x = DeviceBridge.number(a["x"]), let y = DeviceBridge.number(a["y"]) {
            // v4.0.68: focus an input box by visual coordinate (WeChat / no-AX-tree apps) before typing
            let s = screen
            guard x >= 0, y >= 0, x <= s.width, y <= s.height else {
                throw Fail(msg: "坐标 (\(Int(x)),\(Int(y))) 不在屏幕内（\(Int(s.width))x\(Int(s.height))）")
            }
            try needHID()
            touchTap(CGPoint(x: x, y: y), hold: 0.08, sender: activePref?.1, route: activePref?.0)
            Thread.sleep(forTimeInterval: 0.4)
        }
        try checkScreenAction()
        // v4.0.82: re-enable AX automation if idle-suspended so focusedObject() / axInsert() works in WeChat without touching pasteboard
        if !automationOn { prepareNow() }
        lastTypeTarget = nil
        if let m = axInsert(text, n) {
            var out: [String: Any] = ["typed": text.count, "enter": enter, "method": m]
            if enter { try checkScreenAction(); out.merge(submit(text, field: n)) { a, _ in a } }
            return out
        }
        try needHID()
        let old: String? = DispatchQueue.main.sync { UIPasteboard.general.string }
        let wroteClip: Bool = DispatchQueue.main.sync {
            UIPasteboard.general.string = text
            return UIPasteboard.general.string == text
        }
        guard wroteClip else {
            throw Fail(msg: "当前输入框不支持无障碍写入且后台剪贴板写入受限（已阻止粘贴旧剪贴板内容）")
        }
        defer {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                if UIPasteboard.general.string == text { UIPasteboard.general.string = old }
            }
        }
        Thread.sleep(forTimeInterval: 0.15)
        try checkScreenAction()
        if let d = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), 0x07, 0xE3, 1, 0) { send(d, sender: Self.keySender) }   // ⌘ down
        Thread.sleep(forTimeInterval: 0.03)
        keyPress(0x07, 0x04)   // v4.0.22 ⌘A first: the paste replaces what the field holds instead of appending to it
        Thread.sleep(forTimeInterval: 0.05)
        keyPress(0x07, 0x19)                                                                                 // V
        if let u = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), 0x07, 0xE3, 0, 0) { send(u, sender: Self.keySender) }   // ⌘ up
        Thread.sleep(forTimeInterval: 0.3)
        var out: [String: Any] = ["typed": text.count, "enter": enter, "method": "paste"]
        if enter { try checkScreenAction(); out.merge(submit(text, field: n)) { a, _ in a } }
        return out
    }

    // ------------------------------------------------------------------ ui_type enter=true (v4.0.18)
    /// the element ui_type wrote into (axInsert's target), read back by submit()
    private var lastTypeTarget: NSObject?
    /// v4.0.22 the placeholder / label of that field, so a placeholder read back is not taken for text
    private var lastTypePlaceholder = ""
    private var lastTypeLabel = ""
    /// the text now in the field ui_type wrote into; nil = unreadable
    private func fieldText(_ n: Node?) -> String? {
        let (v, _) = safeObjC(onMainThread: true) { () -> String? in
            if let o = self.lastTypeTarget {
                let s = self.str(self.kv(o, "value"))
                if !s.isEmpty { return s }
            }
            if let r = n?.ref, !self.isObjC(r) { return self.str(self.copy(Unmanaged.passUnretained(r).toOpaque(), 2006)) }
            if let r = n?.ref as? NSObject { return self.str(self.kv(r, "value")) }
            if let o = self.focusedObject() { return self.str(self.kv(o, "value")) }
            return self.lastTypeTarget == nil ? nil : ""
        }
        guard let raw = v ?? nil else { return nil }
        // v4.0.22: an emptied field reads back its placeholder (「搜索」); that is "", not text
        return Self.realFieldText(raw, label: n?.label ?? lastTypeLabel, placeholder: lastTypePlaceholder)
    }
    /// a 发送 / Send button in the current tree (the chat input bar's or the keyboard's return key), enabled
    private func findSendButton() -> Node? {
        guard let r = try? readNodes(maxDepth: 25, maxNodes: 300, budget: Self.preReadBudget, retries: 0) else { return nil }
        let hits = r.0.filter { n in
            Self.sendLabels.contains(n.label.trimmingCharacters(in: .whitespacesAndNewlines)) && n.traits & (1 << 8) == 0
        }
        // the lowest one on screen: the keyboard's return key / the input bar, not a 发送 menu entry higher up
        return hits.max { $0.frame.maxY < $1.frame.maxY }
    }
    private func pressNode(_ n: Node) -> String? {
        if let m = axPress(n) { return m }
        guard hid.ok, n.frame.width > 0, n.frame.height > 0 else { return nil }
        touchTap(CGPoint(x: n.frame.midX, y: n.frame.midY))
        return "touch"
    }
    /// v4.0.18 (task-b24: WeChat kept 你好 in the field after an AX set-value + return key, the model spent 3 more steps
    /// finding 发送): after typing with enter=true, send for real and say whether it went out.
    ///   1) a 发送/Send button in the tree is pressed; 2) none (an AX set value does not raise the keyboard): the field
    ///   is pressed to focus it and the tree is searched again; 3) the return key. After each try the field is read:
    ///   cleared = sent. Returns send_method, sent (true / false; absent when the field cannot be read), field_value.
    private func submit(_ text: String, field n: Node?) -> [String: Any] {
        let probe = String(text.trimmingCharacters(in: .whitespacesAndNewlines).prefix(8))
        // "cleared" only proves something when the field held the text before: otherwise sent stays unknown
        let verifiable = !probe.isEmpty && (fieldText(n)?.contains(probe) ?? false)
        func cleared() -> Bool? {
            guard verifiable, let v = fieldText(n) else { return nil }
            return !v.contains(probe)
        }
        func result(_ how: String, _ sent: Bool?) -> [String: Any] {
            var out: [String: Any] = ["send_method": how]
            if let sent = sent { out["sent"] = sent }
            if let v = fieldText(n) { out["field_value"] = String(v.prefix(60)) }
            return out
        }
        // a search / address box submits with the return key; no 发送 button hunt there (also any field in top 22% of screen)
        let search = n.map { $0.role == "searchField" || $0.label.contains("搜索") || $0.label.lowercased().contains("search")
                             || ($0.frame.height > 0 && $0.frame.midY < screen.height * 0.22) } ?? false
        var tried: [String] = []
        if !search {
            if let b = findSendButton(), ticket?.stopped != true, let m = pressNode(b) {
                Thread.sleep(forTimeInterval: 0.35)
                let c = cleared()
                if liveAction || c != false { return result("send_button(\(m))", c) }
                tried.append("send_button")
            }
            if ticket?.stopped != true, let f = n, f.ref != nil, pressNode(f) != nil {   // focus the field: the keyboard (and its 发送 key) comes up
                Thread.sleep(forTimeInterval: 0.5)
                if let b = findSendButton(), ticket?.stopped != true, let m = pressNode(b) {
                    Thread.sleep(forTimeInterval: 0.35)
                    let c = cleared()
                    if liveAction || c != false { return result("focus+send_button(\(m))", c) }
                    tried.append("focus+send_button")
                }
            }
        }
        guard hid.ok else {
            var out = result(tried.isEmpty ? "none" : tried.joined(separator: "→"), tried.isEmpty ? nil : false)
            out["send_note"] = "没能按回车（没有按键注入权限）：如果是发消息，看 tree 找「发送」按钮再点"
            return out
        }
        guard ticket?.stopped != true else { return result("cancelled", false) }
        keyPress(0x07, 0x28)
        Thread.sleep(forTimeInterval: 0.35)
        let c = cleared()
        var out = result((tried + ["enter_key"]).joined(separator: "→"), c)
        if c == false && !search {
            out["send_note"] = "按了回车，输入框里仍有文字：如果是发消息，可能没发出，看 tree 找「发送」按钮再点"
        }
        return out
    }

    // ------------------------------------------------------------------ screenshot
    typealias Render = @convention(c) (UInt32, CFString?, UnsafeMutableRawPointer, Int32, Int32) -> Void
    lazy var renderFn: Render? = Self.sym("CARenderServerRenderDisplay", ["/System/Library/Frameworks/QuartzCore.framework/QuartzCore"])
    func makeSurface() -> (IOSurfaceRef, Int, Int, Int)? {
        let nb = nativeBoundsSize
        let w = Int(min(nb.width, nb.height)), h = Int(max(nb.width, nb.height))
        let bpr = IOSurfaceAlignProperty(kIOSurfaceBytesPerRow, w * 4)
        let props: [CFString: Any] = [kIOSurfaceWidth: w, kIOSurfaceHeight: h, kIOSurfaceBytesPerElement: 4,
                                      kIOSurfaceBytesPerRow: bpr, kIOSurfacePixelFormat: 0x42475241 /* 'BGRA' */,
                                      kIOSurfaceAllocSize: bpr * h]
        guard let surf = IOSurfaceCreate(props as CFDictionary) else { return nil }
        return (surf, w, h, bpr)
    }
    private var sigSurface: (IOSurfaceRef, Int, Int, Int)?
    private var shotSurface: (IOSurfaceRef, Int, Int, Int)?
    private func reusableSurface(_ slot: inout (IOSurfaceRef, Int, Int, Int)?) -> (IOSurfaceRef, Int, Int, Int)? {
        let nb = nativeBoundsSize
        let wantW = Int(min(nb.width, nb.height)), wantH = Int(max(nb.width, nb.height))
        if let cur = slot, cur.1 == wantW && cur.2 == wantH { return cur }
        slot = makeSurface()
        return slot
    }
    /// 32x64 luminance grid of the whole screen below the status bar (empty without capture)
    private func pixelSig() -> [UInt8] {
        guard hasCaptureEntitlement, let render = renderFn else { return [] }
        guard let sv = reusableSurface(&sigSurface) else { return [] }
        let (surf, w, h, bpr) = sv
        render(0, "LCD" as CFString, Unmanaged.passUnretained(surf).toOpaque(), 0, 0)
        IOSurfaceLock(surf, .readOnly, nil)
        defer { IOSurfaceUnlock(surf, .readOnly, nil) }
        let px = IOSurfaceGetBaseAddress(surf).assumingMemoryBound(to: UInt8.self)
        var out: [UInt8] = []
        out.reserveCapacity(32 * 64)
        let top = Int(Double(h) * 0.07)
        for gy in 0..<64 {
            let y = top + (h - top - 1) * gy / 63
            for gx in 0..<32 {
                let x = (w - 1) * gx / 31
                let o = y * bpr + x * 4
                out.append(UInt8((Int(px[o]) + 2 * Int(px[o + 1]) + Int(px[o + 2])) / 4))
            }
        }
        return out
    }
    private func screenshot(maxSide: Int, quality: Double) throws -> [String: Any] {
        guard let render = renderFn else { throw Fail(msg: "CARenderServerRenderDisplay 不可用") }
        guard let sv = reusableSurface(&shotSurface) else { throw Fail(msg: "IOSurfaceCreate 失败") }
        let (surf, w, h, bpr) = sv
        render(0, "LCD" as CFString, Unmanaged.passUnretained(surf).toOpaque(), 0, 0)
        IOSurfaceLock(surf, .readOnly, nil)
        defer { IOSurfaceUnlock(surf, .readOnly, nil) }
        let base = IOSurfaceGetBaseAddress(surf)
        // all-black = the render server refused (no com.apple.QuartzCore.global-capture)
        let px = base.assumingMemoryBound(to: UInt8.self)
        var lit = 0
        for i in stride(from: 0, to: bpr * h, by: max(1, (bpr * h) / 4096)) where px[i] != 0 { lit += 1 }
        guard lit > 0 else { throw Fail(msg: "截图是全黑的：缺少 com.apple.QuartzCore.global-capture 权限，或屏幕已锁/熄屏") }
        guard let ctx = CGContext(data: base, width: w, height: h, bitsPerComponent: 8, bytesPerRow: bpr,
                                  space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue),
              let cg = ctx.makeImage() else { throw Fail(msg: "截图转换失败") }
        let k = min(1, Double(maxSide) / Double(max(w, h)))
        let ow = Int(Double(w) * k), oh = Int(Double(h) * k)
        let fmt = UIGraphicsImageRendererFormat(); fmt.scale = 1
        let img = UIGraphicsImageRenderer(size: CGSize(width: ow, height: oh), format: fmt).image { _ in
            UIImage(cgImage: cg).draw(in: CGRect(x: 0, y: 0, width: ow, height: oh))
        }
        guard let jpg = img.jpegData(compressionQuality: CGFloat(min(0.95, max(0.3, quality)))) else { throw Fail(msg: "JPEG 编码失败") }
        let scale = Double(ow) / Double(screen.width)   // image px per screen point
        var out: [String: Any] = ["jpeg_b64": jpg.base64EncodedString(), "width": ow, "height": oh, "scale": (scale * 1000).rounded() / 1000,
                                  "screen": [Int(screen.width), Int(screen.height)], "bytes": jpg.count]
        if let fg = frontBundle() { out["foreground"] = fg }
        return out
    }

    // ------------------------------------------------------------------ v4.0.61 跨 App 点击自检
    private var crossAppDetail = ""
    static let crossAppRows: [String] = ["通用", "General", "辅助功能", "Accessibility", "隐私与安全性", "Privacy & Security", "屏幕使用时间", "Screen Time"]
    /// in 设置 (already in front): tap one row by touch only, route by route, and see whether the page changed
    private func crossAppTap() -> Bool {
        guard hid.ok else { crossAppDetail = "HID 不可用"; return false }
        let s = screen
        guard let read = try? readNodes(maxDepth: 25, maxNodes: 300), !read.0.isEmpty else {
            crossAppDetail = "读不到设置的控件树，没法选一行来点"; return false
        }
        let nodes = read.0
        let inScreen = nodes.filter { $0.frame.width > 40 && $0.frame.height >= 30 && $0.frame.height <= 90
            && $0.frame.minY > s.height * 0.2 && $0.frame.maxY < s.height * 0.92 }
        guard let row = inScreen.first(where: { Self.crossAppRows.contains($0.label.trimmingCharacters(in: .whitespaces)) })
                ?? inScreen.first(where: { Self.tappable($0) }) else {
            crossAppDetail = "设置页面上没找到可以点的一行"; return false
        }
        let c = CGPoint(x: row.frame.midX, y: row.frame.midY)
        var routes = Self.helperPath != nil ? ["helper", "app"] : ["app"]
        if touchRoute == "app" { routes.reverse() }
        var tried: [String] = []
        for r in routes {
            let pre = snapshot(store: false)
            touchTap(c, route: r)
            let ran = lastRoute
            let v = verifyAfter(pre, wait: 0.5)
            let name = ran == "helper" ? "root 辅助程序" : "App 内注入"
            if v["changed"] as? Bool == true {
                UserDefaults.standard.set(ran, forKey: "uictl_route")
                crossAppDetail = "点「\(row.label)」打开了下一页：\(name)（已保存，之后点其他 App 都走它）" + (tried.isEmpty ? "" : "；" + tried.joined(separator: "；"))
                return true
            }
            tried.append(ran == r ? "\(name)点了没反应" : "root 辅助程序没能运行，改用了 App 内注入，也没反应")
            if ran != r { break }
        }
        crossAppDetail = "点「\(row.label)」页面都没变：" + tried.joined(separator: "；") + "（sender \(Self.hex(touchSender))，坐标 \(touchCoords)）"
        return false
    }

    // ------------------------------------------------------------------ 界面控制自检 (v4.0.9)
    /// Run from 设置 › 设备能力 (aiw in front) or remotely (POST /api/ui_control/selftest → tool ui_selftest).
    /// Puts a test window over aiw with a button and a drag pad, then: touch tap on the button (calibrating the sender
    /// id / coordinate mode until the button sees the tap), AX press on the same button, a drag on the pad, open 设置
    /// and come back, a screenshot and a tree read. Every item: ok + the raw error / detail.
    func selfTest() async -> [String: Any] {
        guard available else { return ["ok": false, "items": [["name": "环境", "ok": false, "detail": "不是巨魔安装，没有私有权限"]], "text": "✗ 不是巨魔安装"] }
        return await withCheckedContinuation { c in q.async { c.resume(returning: self.selfTestSync(remote: false)) } }
    }

    private func selfTestSync(remote: Bool) -> [String: Any] {
        var items: [[String: Any]] = []
        func add(_ name: String, _ ok: Bool, _ detail: String, _ t0: Date) {
            items.append(["name": name, "ok": ok, "detail": detail, "ms": Int(Date().timeIntervalSince(t0) * 1000)])
        }
        let own = Bundle.main.bundleIdentifier ?? ""
        var t0 = Date()
        add("环境", hasHIDEntitlement && hasAXEntitlement,
            "iOS \(UIDevice.current.systemVersion)，巨魔 \(isTrollStore ? "是" : "否")，触控权限 \(hasHIDEntitlement ? "有" : "无")，控件树权限 \(hasAXEntitlement ? "有" : "无")，截屏权限 \(hasCaptureEntitlement ? "有" : "无")，HID 符号 \(hid.ok ? "全" : "缺")，触摸屏服务 \(services.map { Self.hex($0) }.joined(separator: ","))，真实触摸 sender \(observedSender == 0 ? "未见" : Self.hex(observedSender))", t0)
        if remote && frontBundle() != own {
            t0 = Date()
            do { _ = try openApp(own); add("切回 aiw 前台", true, "ok", t0) } catch { add("切回 aiw 前台", false, error.localizedDescription, t0) }
        }
        let probe = SelfTestProbe.shared
        DispatchQueue.main.sync { SelfTestOverlay.shared.show() }
        defer { DispatchQueue.main.async { SelfTestOverlay.shared.hide() } }
        Thread.sleep(forTimeInterval: 0.8)
        // 1. touch tap on our own button, calibrating sender id × coordinate mode
        t0 = Date()
        let btn = DispatchQueue.main.sync { probe.buttonFrame }
        if btn.width < 1 || !hid.ok {
            add("注入点击（触摸）", false, btn.width < 1 ? "测试按钮没有显示出来（aiw 不在前台？）" : "IOHIDEventSystemClient 不可用", t0)
        } else {
            var senders: [UInt64] = []
            for s in [touchCalibrated ? touchSender : 0, observedSender] + services + Self.knownSenders where s != 0 && !senders.contains(s) { senders.append(s) }
            var combos: [(UInt64, String)] = senders.map { ($0, "norm") }
            combos += senders.prefix(2).map { ($0, "pixel") }
            var hit: (UInt64, String)?
            var tried: [String] = []
            let c = CGPoint(x: btn.midX, y: btn.midY)
            for (s, m) in combos.prefix(8) {
                DispatchQueue.main.sync { probe.taps = 0 }
                touchTap(c, sender: s, coords: m, route: "app")   // calibrates the in-app route on aiw's own window
                Thread.sleep(forTimeInterval: 0.45)
                tried.append("\(Self.hex(s))/\(m)")
                if DispatchQueue.main.sync(execute: { probe.taps }) > 0 { hit = (s, m); break }
            }
            if let hit = hit {
                let (s, m) = hit
                UserDefaults.standard.set(Self.hex(s), forKey: "uictl_sender"); UserDefaults.standard.set(m, forKey: "uictl_coords")
                add("注入点击（触摸）", true, "按钮收到点击：sender \(Self.hex(s))，坐标 \(m == "norm" ? "归一化 0–1" : "像素")（已保存）", t0)
            } else {
                add("注入点击（触摸）", false, "注入了 \(tried.count) 种组合，按钮都没收到点击：" + tried.joined(separator: ", "), t0)
            }
        }
        // 2. accessibility press on the same button
        t0 = Date()
        do {
            let (nodes, _, _) = try readNodes(maxDepth: 25, maxNodes: 300)
            if let n = nodes.first(where: { $0.label.contains("aiw 自检按钮") }) {
                DispatchQueue.main.sync { probe.taps = 0 }
                let m = axPress(n)
                Thread.sleep(forTimeInterval: 0.4)
                let got = DispatchQueue.main.sync { probe.taps }
                add("无障碍点击（AX press）", got > 0, m == nil ? "AXElement press/activate 不可用或返回 NO" : (got > 0 ? "\(m!) 生效" : "\(m!) 返回成功但按钮没收到"), t0)
            } else {
                add("无障碍点击（AX press）", false, "控件树里没找到测试按钮（读到 \(nodes.count) 个元素）", t0)
            }
        } catch { add("无障碍点击（AX press）", false, error.localizedDescription, t0) }
        // 3. drag on the pad
        t0 = Date()
        let pad = DispatchQueue.main.sync { probe.padFrame }
        if pad.width < 1 || !hid.ok {
            add("注入滑动", false, "滑动区没有显示出来或 HID 不可用", t0)
        } else {
            DispatchQueue.main.sync { probe.drag = 0 }
            drag(CGPoint(x: pad.minX + pad.width * 0.15, y: pad.midY), CGPoint(x: pad.minX + pad.width * 0.85, y: pad.midY), 0.3, route: "app")
            Thread.sleep(forTimeInterval: 0.3)
            let d = DispatchQueue.main.sync { probe.drag }
            add("注入滑动", d > 40, d > 0 ? "滑动区收到 \(Int(d)) pt 拖动" : "滑动区没收到拖动（sender \(Self.hex(touchSender))）", t0)
        }
        // 4. tree while aiw is in front
        t0 = Date()
        do {
            let (nodes, src, pid) = try readNodes(maxDepth: 25, maxNodes: 300)
            add("读控件树", !nodes.isEmpty, "\(nodes.count) 个元素（\(src)，pid \(pid)，前台 \(frontBundle() ?? "未知")）", t0)
        } catch { add("读控件树", false, error.localizedDescription, t0) }
        DispatchQueue.main.sync { SelfTestOverlay.shared.hide() }
        // 5. screenshot
        t0 = Date()
        do {
            let r = try screenshot(maxSide: 400, quality: 0.5)
            add("截图", true, "\(r["width"] ?? 0)x\(r["height"] ?? 0)，\(r["bytes"] ?? 0) 字节", t0)
        } catch { add("截图", false, error.localizedDescription, t0) }
        // 6. open 设置, tap a row there (v4.0.61: the first test of a tap in ANOTHER app; 4.0.9-4.0.60 only opened it),
        //    trying the root helper and the in-app route and saving the one that opened the row, then come back
        t0 = Date()
        do {
            let r = try openApp("com.apple.Preferences")
            add("打开 App（设置）", true, "前台 \(r["foreground"] ?? "")，方式 \(r["method"] ?? "")", t0)
            Thread.sleep(forTimeInterval: 0.8)
            t0 = Date()
            add("跨 App 点击（设置里点一行）", crossAppTap(), crossAppDetail, t0)
            t0 = Date()
            do { let b = try openApp(own); add("回到 aiw", true, "方式 \(b["method"] ?? "")", t0) } catch { add("回到 aiw", false, error.localizedDescription, t0) }
        } catch { add("打开 App（设置）", false, error.localizedDescription, t0) }
        let ok = items.allSatisfy { $0["ok"] as? Bool == true }
        let text = items.map { "\(($0["ok"] as? Bool == true) ? "✓" : "✗") \($0["name"] ?? "")：\($0["detail"] ?? "")" }.joined(separator: "\n")
        let summary = "\(items.filter { $0["ok"] as? Bool == true }.count)/\(items.count) 通过"
        UserDefaults.standard.set(summary, forKey: "uictl_selftest_summary")
        return ["ok": ok, "items": items, "text": "aiw 界面控制自检（\(summary)）\n" + text, "summary": summary,
                "touch": ["sender": Self.hex(touchSender), "coords": touchCoords, "calibrated": touchCalibrated, "route": touchRoute],
                "ios": UIDevice.current.systemVersion, "remote": remote, "at": Date().timeIntervalSince1970]
    }

    // ------------------------------------------------------------------ In-process TrollStore cache scan & clean (v4.0.15)
    private static let protectedSysCaches: Set<String> = [
        "com.apple.MobileAsset", "com.apple.iconservices", "com.apple.dyld",
        "com.apple.LaunchServices", "com.apple.nsurlsessiond", "com.apple.icloud.fmfd",
        "FamilyCircle", "CloudKit", "GeoServices", "PassKit", "TelephonyUtilities"
    ]

    private static func fmtBytes(_ b: UInt64) -> String {
        if b >= 1024 * 1024 * 1024 { return String(format: "%.2f GB", Double(b) / 1073741824.0) }
        if b >= 1024 * 1024 { return String(format: "%.1f MB", Double(b) / 1048576.0) }
        if b >= 1024 { return String(format: "%.0f KB", Double(b) / 1024.0) }
        return "\(b) B"
    }

    private static func dirStats(_ dir: String) -> (bytes: UInt64, files: UInt64) {
        let fm = FileManager.default
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: dir, isDirectory: &isDir), isDir.boolValue else { return (0, 0) }
        let keys: [URLResourceKey] = [.isRegularFileKey, .isSymbolicLinkKey, .fileAllocatedSizeKey, .fileSizeKey]
        guard let en = fm.enumerator(at: URL(fileURLWithPath: dir, isDirectory: true),
                                     includingPropertiesForKeys: keys,
                                     options: [],
                                     errorHandler: { _, _ in true }) else { return (0, 0) }
        var total: UInt64 = 0, count: UInt64 = 0
        for case let u as URL in en {
            guard let rv = try? u.resourceValues(forKeys: Set(keys)) else { continue }
            if rv.isSymbolicLink == true || rv.isRegularFile != true { continue }
            total += UInt64(rv.fileAllocatedSize ?? rv.fileSize ?? 0)
            count += 1
        }
        return (total, count)
    }

    private static func cleanDir(_ dir: String, skip: Set<String> = [], errors: inout [String]) -> (freed: UInt64, files: UInt64) {
        let fm = FileManager.default
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: dir, isDirectory: &isDir), isDir.boolValue else { return (0, 0) }
        guard let entries = try? fm.contentsOfDirectory(atPath: dir) else { return (0, 0) }
        var freed: UInt64 = 0, files: UInt64 = 0
        for name in entries {
            if name.hasPrefix(".") || skip.contains(name) { continue }
            let full = (dir as NSString).appendingPathComponent(name)
            var subDir: ObjCBool = false
            var b: UInt64 = 0, f: UInt64 = 0
            if fm.fileExists(atPath: full, isDirectory: &subDir) {
                if subDir.boolValue {
                    let st = dirStats(full); b = st.bytes; f = st.files
                } else {
                    b = (try? fm.attributesOfItem(atPath: full)[.size] as? UInt64) ?? 0
                    f = 1
                }
            }
            do {
                try fm.removeItem(atPath: full)
                freed += b; files += f
            } catch {
                if errors.count < 20 { errors.append("\(name): \(error.localizedDescription)") }
            }
        }
        return (freed, files)
    }

    private static func loadBundleDisplayNames() -> [String: String] {
        var names: [String: String] = [:]
        let fm = FileManager.default
        for root in ["/var/containers/Bundle/Application", "/Applications"] {
            guard let items = try? fm.contentsOfDirectory(atPath: root) else { continue }
            for item in items {
                let base = (root as NSString).appendingPathComponent(item)
                var appDir: String?
                if item.hasSuffix(".app") {
                    appDir = base
                } else if let subs = try? fm.contentsOfDirectory(atPath: base) {
                    if let hit = subs.first(where: { $0.hasSuffix(".app") }) {
                        appDir = (base as NSString).appendingPathComponent(hit)
                    }
                }
                guard let dir = appDir,
                      let info = NSDictionary(contentsOfFile: (dir as NSString).appendingPathComponent("Info.plist")),
                      let bid = info["CFBundleIdentifier"] as? String, !bid.isEmpty else { continue }
                let disp = (info["CFBundleDisplayName"] as? String) ?? (info["CFBundleName"] as? String) ?? bid
                if !disp.isEmpty { names[bid] = disp }
            }
        }
        if let myId = Bundle.main.bundleIdentifier {
            names[myId] = (Bundle.main.infoDictionary?["CFBundleDisplayName"] as? String) ?? "Aiw"
        }
        return names
    }

    private static func appContainerMap() -> [String: String] {
        var map: [String: String] = [:]
        let fm = FileManager.default
        let root = "/var/mobile/Containers/Data/Application"
        if let uuids = try? fm.contentsOfDirectory(atPath: root) {
            for u in uuids {
                let dir = (root as NSString).appendingPathComponent(u)
                let metaPath = (dir as NSString).appendingPathComponent(".com.apple.mobile_container_manager.metadata.plist")
                if let meta = NSDictionary(contentsOfFile: metaPath),
                   let bid = meta["MCMMetadataIdentifier"] as? String, !bid.isEmpty {
                    map[bid] = dir
                }
            }
        }
        if let myId = Bundle.main.bundleIdentifier, map[myId] == nil {
            map[myId] = NSHomeDirectory()
        }
        return map
    }

    func cacheScan() async -> [String: Any] {
        guard available else { return ["ok": false, "error": "不是巨魔安装，无法扫描系统缓存"] }
        return await withCheckedContinuation { c in
            q.async {
                do { c.resume(returning: try self.cacheScanSync()) }
                catch { c.resume(returning: ["ok": false, "error": error.localizedDescription]) }
            }
        }
    }

    func cacheClean(ids: [String], all: Bool = false) async -> [String: Any] {
        guard available else { return ["ok": false, "error": "不是巨魔安装，无法清理系统缓存"] }
        return await withCheckedContinuation { c in
            q.async {
                do {
                    var req: [String: Any] = ["all": all]
                    if !ids.isEmpty { req["ids"] = ids }
                    c.resume(returning: try self.cacheCleanSync(req))
                } catch { c.resume(returning: ["ok": false, "error": error.localizedDescription]) }
            }
        }
    }

    private func runRootHelper(_ args: [String], timeout: Int32) -> [String: Any]? {
        let path = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
        guard FileManager.default.fileExists(atPath: path) else { return nil }
        var outStr: NSString?
        var errStr: NSString?
        let rc = AIWSpawnHelper(path, args, timeout, &outStr, &errStr)
        guard rc == 0,
              let raw = (outStr as String?)?.trimmingCharacters(in: .whitespacesAndNewlines),
              let data = raw.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              json["ok"] as? Bool == true else { return nil }
        return json
    }

    private func cacheScanSync() throws -> [String: Any] {
        let displayNames = Self.loadBundleDisplayNames()
        let containers = Self.appContainerMap()
        // If direct in-process scan can only see our own container (<=1 app), escalate via root aiwhelper
        if containers.count <= 1, var hr = runRootHelper(["scan"], timeout: 45) {
            let total = (hr["total_bytes"] as? NSNumber)?.uint64Value ?? 0
            let rawItems = (hr["items"] as? [[String: Any]]) ?? []
            var lines: [String] = ["可清理缓存总计：\(Self.fmtBytes(total))（共 \(rawItems.count) 项，通过巨魔辅助程序扫描所有 App 缓存与系统日志）"]
            var enriched: [[String: Any]] = []
            for it in rawItems {
                let b = (it["bytes"] as? NSNumber)?.uint64Value ?? 0
                let files = (it["files"] as? NSNumber)?.uint64Value ?? 0
                let name = (it["name"] as? String) ?? (it["id"] as? String) ?? ""
                let id = (it["id"] as? String) ?? ""
                var row = it
                row["size_text"] = Self.fmtBytes(b)
                enriched.append(row)
                if lines.count <= 26 { lines.append("- \(name) [\(id)]：\(Self.fmtBytes(b))（\(files) 个文件）") }
            }
            hr["items"] = enriched; hr["total_text"] = Self.fmtBytes(total)
            hr["total_mb"] = (Double(total) / 1048576.0 * 10).rounded() / 10
            hr["text"] = lines.joined(separator: "\n")
            return hr
        }
        var items: [[String: Any]] = []
        var totalBytes: UInt64 = 0

        for (bid, base) in containers {
            let c1 = Self.dirStats((base as NSString).appendingPathComponent("Library/Caches"))
            let c2 = Self.dirStats((base as NSString).appendingPathComponent("tmp"))
            let b = c1.bytes + c2.bytes, f = c1.files + c2.files
            totalBytes += b
            if b >= 64 * 1024 {
                items.append(["id": "app:\(bid)", "kind": "app", "bundle_id": bid,
                              "name": displayNames[bid] ?? bid, "bytes": b, "files": f])
            }
        }
        let cr = Self.dirStats("/var/mobile/Library/Logs/CrashReporter")
        totalBytes += cr.bytes
        if cr.bytes > 0 {
            items.append(["id": "sys:crash_logs", "kind": "system", "name": "系统崩溃与诊断日志",
                          "bytes": cr.bytes, "files": cr.files])
        }
        let fm = FileManager.default
        if let entries = try? fm.contentsOfDirectory(atPath: "/var/mobile/Library/Caches") {
            var b: UInt64 = 0, f: UInt64 = 0
            for name in entries {
                if name.hasPrefix(".") || Self.protectedSysCaches.contains(name) { continue }
                let full = ("/var/mobile/Library/Caches" as NSString).appendingPathComponent(name)
                var isDir: ObjCBool = false
                if fm.fileExists(atPath: full, isDirectory: &isDir) {
                    if isDir.boolValue { let st = Self.dirStats(full); b += st.bytes; f += st.files }
                    else { b += (try? fm.attributesOfItem(atPath: full)[.size] as? UInt64) ?? 0; f += 1 }
                }
            }
            totalBytes += b
            if b > 0 {
                items.append(["id": "sys:mobile_caches", "kind": "system", "name": "系统通用缓存", "bytes": b, "files": f])
            }
        }
        let tm = Self.dirStats("/var/mobile/tmp")
        totalBytes += tm.bytes
        if tm.bytes > 0 {
            items.append(["id": "sys:mobile_tmp", "kind": "system", "name": "系统临时文件", "bytes": tm.bytes, "files": tm.files])
        }

        items.sort { (($0["bytes"] as? UInt64) ?? 0) > (($1["bytes"] as? UInt64) ?? 0) }
        if items.count > 60 { items = Array(items.prefix(60)) }

        var lines: [String] = ["可清理缓存总计：\(Self.fmtBytes(totalBytes))（已扫描 \(containers.count) 个 App，共 \(items.count) 项，只含 Library/Caches、tmp 与系统日志/临时缓存，不碰聊天记录与登录数据）"]
        var enriched: [[String: Any]] = []
        for it in items {
            let b = (it["bytes"] as? UInt64) ?? 0
            let files = (it["files"] as? UInt64) ?? 0
            let name = (it["name"] as? String) ?? (it["id"] as? String) ?? ""
            let id = (it["id"] as? String) ?? ""
            var row = it
            row["size_text"] = Self.fmtBytes(b)
            enriched.append(row)
            if lines.count <= 26 {
                lines.append("- \(name) [\(id)]：\(Self.fmtBytes(b))（\(files) 个文件）")
            }
        }
        return [
            "ok": true,
            "total_bytes": totalBytes,
            "total_text": Self.fmtBytes(totalBytes),
            "total_mb": (Double(totalBytes) / 1048576.0 * 10).rounded() / 10,
            "app_count": containers.count,
            "items": enriched,
            "text": lines.joined(separator: "\n"),
        ]
    }

    private func cacheCleanSync(_ a: [String: Any]) throws -> [String: Any] {
        let cleanAll = (a["all"] as? Bool) ?? false
        let ids = (a["ids"] as? [String])?.filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty } ?? []
        guard cleanAll || !ids.isEmpty else {
            throw Fail(msg: "请指定要清理的缓存项 ids（从 ui_cache_scan 获取），或设 all=true 清理全部")
        }
        let displayNames = Self.loadBundleDisplayNames()
        let containers = Self.appContainerMap()
        if containers.count <= 1 {
            let hArgs = ["clean"] + (cleanAll ? ["--all"] : ids)
            if var hr = runRootHelper(hArgs, timeout: 90) {
                let freed = (hr["freed_bytes"] as? NSNumber)?.uint64Value ?? 0
                let removed = (hr["removed_files"] as? NSNumber)?.uint64Value ?? 0
                hr["freed_text"] = Self.fmtBytes(freed)
                hr["freed_mb"] = (Double(freed) / 1048576.0 * 10).rounded() / 10
                hr["text"] = "已清理缓存：释放 \(Self.fmtBytes(freed))（删除 \(removed) 个文件）"
                return hr
            }
        }
        let targets: [String] = cleanAll
            ? (containers.keys.map { "app:\($0)" } + ["sys:crash_logs", "sys:mobile_caches", "sys:mobile_tmp"])
            : ids

        var totalFreed: UInt64 = 0, totalFiles: UInt64 = 0
        var cleaned: [[String: Any]] = []
        var errors: [String] = []

        for tid in targets {
            var b: UInt64 = 0, f: UInt64 = 0
            var name = tid
            if tid.hasPrefix("app:") {
                let bid = String(tid.dropFirst(4))
                guard let base = containers[bid] else {
                    if !cleanAll { errors.append("未找到 App 容器：\(bid)") }
                    continue
                }
                name = displayNames[bid] ?? bid
                let r1 = Self.cleanDir((base as NSString).appendingPathComponent("Library/Caches"), errors: &errors)
                let r2 = Self.cleanDir((base as NSString).appendingPathComponent("tmp"), errors: &errors)
                b = r1.freed + r2.freed; f = r1.files + r2.files
            } else if tid == "sys:crash_logs" {
                name = "系统崩溃与诊断日志"
                let r = Self.cleanDir("/var/mobile/Library/Logs/CrashReporter", errors: &errors)
                b = r.freed; f = r.files
            } else if tid == "sys:mobile_caches" {
                name = "系统通用缓存"
                let r = Self.cleanDir("/var/mobile/Library/Caches", skip: Self.protectedSysCaches, errors: &errors)
                b = r.freed; f = r.files
            } else if tid == "sys:mobile_tmp" {
                name = "系统临时文件"
                let r = Self.cleanDir("/var/mobile/tmp", errors: &errors)
                b = r.freed; f = r.files
            } else {
                errors.append("不支持的清理项：\(tid)")
                continue
            }
            totalFreed += b; totalFiles += f
            if b > 0 || f > 0 || !cleanAll {
                cleaned.append(["id": tid, "name": name, "freed_bytes": b, "files": f])
            }
        }
        cleaned.sort { (($0["freed_bytes"] as? UInt64) ?? 0) > (($1["freed_bytes"] as? UInt64) ?? 0) }
        if cleaned.count > 40 { cleaned = Array(cleaned.prefix(40)) }

        var lines: [String] = ["已清理缓存：释放 \(Self.fmtBytes(totalFreed))（删除 \(totalFiles) 个文件）"]
        for it in cleaned.prefix(20) {
            let b = (it["freed_bytes"] as? UInt64) ?? 0
            let name = (it["name"] as? String) ?? (it["id"] as? String) ?? ""
            if b > 0 { lines.append("- \(name)：释放 \(Self.fmtBytes(b))") }
        }
        return [
            "ok": true,
            "freed_bytes": totalFreed,
            "freed_text": Self.fmtBytes(totalFreed),
            "freed_mb": (Double(totalFreed) / 1048576.0 * 10).rounded() / 10,
            "removed_files": totalFiles,
            "cleaned": cleaned,
            "errors": errors,
            "text": lines.joined(separator: "\n"),
        ]
    }
}

/// v4.0.9 自检 targets: a test button and a drag pad in their own window above aiw, so the self-test can tell
/// whether an injected touch / drag really reached UIKit.
final class SelfTestProbe: ObservableObject {
    static let shared = SelfTestProbe()
    @Published var taps = 0
    @Published var drag: CGFloat = 0
    var buttonFrame: CGRect = .zero
    var padFrame: CGRect = .zero
}

struct SelfTestTargetsView: View {
    @ObservedObject var probe = SelfTestProbe.shared
    var body: some View {
        VStack(spacing: 28) {
            Spacer()
            Text("界面控制自检中…请不要触摸屏幕").font(.headline)
            Button(action: { probe.taps += 1 }) {
                Text("自检按钮（\(probe.taps)）").font(.title3).frame(width: 220, height: 64)
                    .background(Color.accentColor.opacity(0.85)).foregroundColor(.white).cornerRadius(14)
            }
            .accessibilityLabel("aiw 自检按钮")
            .background(GeometryReader { g in
                Color.clear
                    .onAppear { probe.buttonFrame = g.frame(in: .global) }
                    .onChange(of: g.frame(in: .global)) { probe.buttonFrame = $0 }
            })
            ZStack {
                RoundedRectangle(cornerRadius: 14).fill(Color.gray.opacity(0.25))
                Text("滑动区（\(Int(probe.drag)) pt）").foregroundColor(.secondary)
            }
            .frame(height: 140).padding(.horizontal, 24)
            .background(GeometryReader { g in
                Color.clear
                    .onAppear { probe.padFrame = g.frame(in: .global).insetBy(dx: 24, dy: 0) }
                    .onChange(of: g.frame(in: .global)) { probe.padFrame = $0.insetBy(dx: 24, dy: 0) }
            })
            .gesture(DragGesture(minimumDistance: 5).onChanged { v in probe.drag = max(probe.drag, abs(v.translation.width)) })
            Spacer()
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(UIColor.systemBackground))
    }
}

final class SelfTestOverlay {
    static let shared = SelfTestOverlay()
    private var window: UIWindow?
    func show() {   // main thread
        guard window == nil else { return }
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        let w = scene.map { UIWindow(windowScene: $0) } ?? UIWindow(frame: UIScreen.main.bounds)
        w.windowLevel = .alert + 1
        w.rootViewController = UIHostingController(rootView: SelfTestTargetsView())
        w.makeKeyAndVisible()
        window = w
    }
    func hide() { window?.isHidden = true; window = nil }
}

/// v4.0.7 background keep-alive for ui.control: while the agent drives another app, aiw is in the background and iOS
/// would suspend it (the socket drops, calls stall). A silent, mixable audio loop (UIBackgroundModes audio) keeps the
/// process and its /ws/device socket running. Only on while 设备能力 › 控制 iPhone 界面 is on. The alternative, a
/// TrollStore root helper spawned with posix_spawn + persona (TrollSpeed's HUD), survives even a force-quit but needs a
/// second signed binary; see docs/ios-ui-control-research.md for the trade-offs.
final class KeepAlive {
    static let shared = KeepAlive()
    private var player: AVAudioPlayer?
    private var bgTask: UIBackgroundTaskIdentifier = .invalid
    private var awakeTimer: Timer?
    private var awakeUntil: Date = .distantPast
    private var pmAssertion: UInt32 = 0
    /// v4.0.11: true while CallEngine holds AVAudioSession (.playAndRecord); KeepAlive must not overwrite it with .playback
    var inCall = false
    /// v4.0.25: true while KeepAlive completely exited audio for an external voice/video call and awaits .ended to restore
    private var suspendedByExternal = false
    /// v4.0.31: true while TrollStore native BKSProcessAssertion/RBSAssertion keeps Aiw alive with zero audio & zero GPS
    private(set) var nativeAssertionActive = false
    private(set) var nativeMode = ""
    private var hbTimer: Timer?
    var running: Bool { nativeAssertionActive || player?.isPlaying == true || inCall }
    /// v4.0.28: the silent keep-alive is on (playing, or yielded to an external call and waiting to come back).
    /// ExternalAudioGuard polls only while this is true or a 球球 call is live.
    var active: Bool { player != nil || suspendedByExternal }
    var modeSummary: String {
        if nativeAssertionActive { return "原生省电断言（零音频 · \(nativeMode.isEmpty ? "BKS" : nativeMode)）" }
        if player?.isPlaying == true { return "静音音频降级（60 秒循环）" }
        if suspendedByExternal { return "外部通话让路中" }
        if inCall { return "通话保活中" }
        if !wanted { return "未启用（开启「控制 iPhone 界面」或「全面控制电话」后生效）" }
        return UIControl.shared.available ? "待命（退到后台自动启用巨魔原生省电断言，零音频）" : "待命（退到后台启用 60 秒静音保活）"
    }

    /// v4.0.58 守护心跳: the last lines of the watcher's own log (aiwhelper writes one every 5 min, plus starts, relaunches
    /// and "守护停了 N 分钟"), oldest first, with a ⚠️ line wherever two lines are more than 12 minutes apart, so a night
    /// the watcher was frozen or killed shows up as a gap. Lines are "<epoch> <MM-dd HH:mm:ss> <text>"; the epoch is
    /// dropped for display.
    /// v4.0.60: the last 14 lines covered about an hour, so a night's sleep, kills and relaunches never showed. This
    /// sums up the last 24 h of the watcher's log first: how long the phone slept, every relaunch, every watcher start
    /// (= the previous watcher was gone) and every gap with no line at all, each with its time.
    static func guardSummary24h(_ raw: String, now: TimeInterval = Date().timeIntervalSince1970) -> [String] {
        var sleepMin = 0, sleeps = 0, events: [String] = [], prev: TimeInterval = 0
        for l in raw.split(separator: "\n") {
            let parts = l.split(separator: " ", maxSplits: 1)
            guard parts.count == 2, let t = TimeInterval(parts[0]), now - t <= 86_400 else { continue }
            let body = String(parts[1])
            let when = String(body.prefix(14))
            let sleepLine = body.contains("手机睡了") || body.contains("守护停了")
            if prev > 0 && t - prev > 12 * 60 && !sleepLine { events.append("\(when) 前 \(Int((t - prev) / 60)) 分钟没有守护记录（守护或手机被结束/冻住）") }
            prev = t
            if sleepLine {
                sleeps += 1
                if let r = body.range(of: #"了 \d+ 分钟"#, options: .regularExpression),
                   let n = Int(body[r].filter(\.isNumber)) {
                    sleepMin += n
                    if n >= 60 { events.append("\(when) 手机睡了 \(n) 分钟") }   // only long sleeps get a line
                }
            } else if body.contains("已拉起 aiw") || body.contains("拉起 aiw 失败") || body.contains("守护启动") || body.contains("守护退出")
                        || body.contains("反复退出") {
                events.append(body.replacingOccurrences(of: #"（v4\.0\.\d+：[^）]*）"#, with: "", options: .regularExpression))
            }
        }
        guard prev > 0 else { return [] }
        var out = ["最近 24 小时：手机睡眠 \(sleeps) 次，共约 \(sleepMin / 60) 小时 \(sleepMin % 60) 分钟"]
        out += events.suffix(20).map { "· " + $0 }
        return out
    }

    static func guardHeartbeats(last: Int = 8) -> [String] {
        guard let raw = try? String(contentsOfFile: "/tmp/aiw-guard-log", encoding: .utf8) else {
            return ["（还没有守护心跳：开启后台保活、装 v4.0.58 后由 aiwhelper 写入）"]
        }
        let summary = guardSummary24h(raw)
        let lines = raw.split(separator: "\n").suffix(last)
        var out: [String] = []
        var prev: TimeInterval = 0
        for l in lines {
            let parts = l.split(separator: " ", maxSplits: 1)
            guard parts.count == 2, let t = TimeInterval(parts[0]) else { out.append(String(l)); continue }
            if prev > 0 && t - prev > 12 * 60 { out.append("⚠️ 这里断了 \(Int((t - prev) / 60)) 分钟没有守护记录") }
            prev = t
            out.append(String(parts[1]))
        }
        if prev > 0 && Date().timeIntervalSince1970 - prev > 12 * 60 {
            out.append("⚠️ 最后一条守护记录在 \(Int((Date().timeIntervalSince1970 - prev) / 60)) 分钟前（守护可能已停）")
        }
        return summary.isEmpty ? out : summary + ["最近几条："] + out
    }

    /// v4.0.29: detached TrollStore root helper watchdog so if iOS suspends or Jetsam-kills Aiw during a WeChat/phone
    /// call (after audio yielded), aiwhelper silently revives Aiw in the background once the call ends.
    private static let watchWantPath = "/tmp/aiw-keepalive-want"
    private static let watchHbPath = "/tmp/aiw-keepalive-hb"
    private var lastHbAt: TimeInterval = 0
    private var helperArmed = false

    func touchHeartbeatIfNeeded(force: Bool = false) {
        guard wanted else { return }
        let now = ProcessInfo.processInfo.systemUptime
        guard force || now - lastHbAt >= 55 else { return }
        lastHbAt = now
        _ = AIWTouchFileMtime(Self.watchHbPath)
    }

    /// v4.0.60: the heartbeat runs on the wall clock (DispatchSource + wallDeadline). A Timer counts only awake time, so
    /// after the phone slept its next tick came up to a minute late while aiwhelper (wall clock) already saw a heartbeat
    /// minutes old and "relaunched" an aiw that was only asleep with the phone (12-22 20:17-21:20, 12-23 12:42). A tick
    /// that comes long after the last one means the phone just woke: write the heartbeat and check the device socket at
    /// once instead of waiting for its ping timeout. Nothing extra wakes the phone (battery first, 2026-12-23).
    private var lastHbWall: TimeInterval = 0
    private func heartbeatTick() {
        guard wanted else { stopHeartbeatTimer(); return }
        let now = Date().timeIntervalSince1970
        let slept = lastHbWall > 0 ? now - lastHbWall : 0
        lastHbWall = now
        if slept > 150 {
            touchHeartbeatIfNeeded(force: true)
            AiwDiag.log("保活", "手机睡了约 \(Int(slept / 60)) 分钟后醒来，立即补心跳并检查设备桥")
            DeviceBridge.shared.pingOrReconnect()
        }
        if self.nativeAssertionActive && !AIWNativeBackgroundAssertionValid() {
            self.nativeAssertionActive = false
            self.nativeMode = ""
            if !self.inCall && UIApplication.shared.applicationState != .active {
                AiwDiag.log("保活", "巡检发现原生断言已失效，正在重新申请")
                self.start()
                return
            }
        }
        self.touchHeartbeatIfNeeded()
        self.ensureHelperAlive()
        ExitDiagnosis.snapshot()   // v4.0.40: the last alive moment, for the next launch's 退出原因
        // v4.0.94 微信备份: piggybacks on this existing 60 s heartbeat (adds no wake, no timer); returns at once unless
        // it is on, charging + Wi‑Fi (+ locked when 仅锁屏时) and a run is due
        WxBackup.shared.opportunity("保活心跳")
    }

    private func startHeartbeatTimer() {
        hbTimer?.invalidate()
        hbTimer = nil
        hbSource?.cancel()
        lastHbWall = Date().timeIntervalSince1970
        let src = DispatchSource.makeTimerSource(queue: .main)
        src.schedule(wallDeadline: .now() + 60, repeating: 60, leeway: .seconds(15))
        src.setEventHandler { [weak self] in self?.heartbeatTick() }
        src.resume()
        hbSource = src
    }
    private var hbSource: DispatchSourceTimer?

    /// v4.0.45: after a background relaunch aiw died within a minute with no crash or memory report. Log every 10 s
    /// for 90 s (state, whether the native assertion still holds, background time left, memory) and snapshot each
    /// tick, so the last line and 退出原因 show the exact moment it froze or was ended.
    private var probeTimer: DispatchSourceTimer?
    func startLaunchProbe() {
        guard probeTimer == nil else { return }
        var n = 0
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now() + 10, repeating: 10, leeway: .seconds(1))
        timer.setEventHandler { [weak self] in
            guard let self = self else { return }
            n += 1
            let app = UIApplication.shared
            let st = app.applicationState == .active ? "前台" : (app.applicationState == .inactive ? "切换中" : "后台")
            let remain = app.backgroundTimeRemaining
            let rs = remain > 100_000 ? "不限" : String(format: "%.0f 秒", remain)
            let valid = AIWNativeBackgroundAssertionValid()
            // v4.0.48: which scene state UIKit holds, and whether a Core Animation flush frees the growth (a backlog of
            // uncommitted UI updates while no scene is foreground) or not (objects really kept alive)
            let scenes = app.connectedScenes.map { sc -> String in
                switch sc.activationState {
                case .foregroundActive: return "前台活跃"
                case .foregroundInactive: return "前台未激活"
                case .background: return "后台"
                default: return "未连接"
                }
            }.joined(separator: "/")
            let m0 = ExitDiagnosis.footprintMB()
            CATransaction.flush()
            let m1 = ExitDiagnosis.footprintMB()
            AiwDiag.log("保活", "拉起后 \(n * 10) 秒：\(st)，场景 \(scenes.isEmpty ? "无" : scenes)，原生断言\(valid ? "有效" : "已失效")，后台剩余 \(rs)，内存 \(m0) MB（\(ExitDiagnosis.memoryBreakdown())），刷新动画后 \(m1) MB，录音模块：\(CallRecorder.phaseDetail)")
            // v4.0.49: every 30 s, which malloc zone / block size holds the growth, and what the biggest blocks start with
            if n % 3 == 0 { AiwDiag.log("保活", "拉起后 \(n * 10) 秒 堆明细：\(AIWHeapReport())") }
            ExitDiagnosis.snapshot("拉起后 \(n * 10) 秒")
            if n >= 12 || st == "前台" { timer.cancel(); self.probeTimer = nil }
        }
        probeTimer = timer
        timer.resume()
    }

    private func stopHeartbeatTimer() {
        hbTimer?.invalidate()
        hbTimer = nil
        hbSource?.cancel()
        hbSource = nil
    }

    func armHelperWatchdog() {
        guard wanted, UIControl.shared.available else { return }
        try? "\(getpid())\n".write(toFile: Self.watchWantPath, atomically: true, encoding: .utf8)
        lastHbAt = 0
        touchHeartbeatIfNeeded()
        guard !helperArmed else { return }
        // v4.0.45: keep a watcher that is already running (its crash-loop counters and backoff live in it)
        let cur = (try? String(contentsOfFile: "/tmp/aiw-keepalive-watch.pid", encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let path = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
        // v4.0.62: a watcher started by an older aiw keeps running the OLD helper binary after an update (12-23: pid
        // 48979 from 10:20 was kept by 4.0.61, so 4.0.60's watcher fixes never ran). Keep it only when it was
        // started by this build; otherwise stop it and start this build's.
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "?"
        let verPath = "/tmp/aiw-keepalive-watch.ver"
        let oldVer = (try? String(contentsOfFile: verPath, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if let old = pid_t(cur), old > 1, kill(old, 0) == 0 || errno == EPERM {
            if oldVer == build {
                helperArmed = true
                AiwDiag.log("保活", "沿用已在运行的后台守护（aiwhelper pid=\(old)，build \(build)）")
                return
            }
            var out: NSString?, err: NSString?
            if FileManager.default.fileExists(atPath: path) { _ = AIWSpawnHelper(path, ["keepalive-stop"], 5, &out, &err) }
            if kill(old, 0) == 0 { kill(old, SIGTERM) }
            try? "\(getpid())\n".write(toFile: Self.watchWantPath, atomically: true, encoding: .utf8)
            AiwDiag.log("保活", "后台守护是旧版本（pid=\(old)，build \(oldVer.isEmpty ? "未知" : oldVer)），已停掉，换成本版 \(build)")
        }
        guard FileManager.default.fileExists(atPath: path) else { return }
        let bid = Bundle.main.bundleIdentifier ?? "com.hackjown.aiworkstation"
        let pid = AIWSpawnHelperDetached(path, ["keepalive-watch", "\(getpid())", bid])
        if pid > 0 {
            helperArmed = true
            try? "\(build)\n".write(toFile: verPath, atomically: true, encoding: .utf8)
            AiwDiag.log("保活", "已启用后台自拉起守护（aiwhelper pid=\(pid)，build \(build)）")
        }
    }

    /// v4.0.40: helperArmed stayed true after iOS killed the detached aiwhelper, so nothing ever started it again
    /// (03:27–09:12 had no relaunch at all). Each heartbeat checks the watcher's pid and starts a new one when it is gone.
    private var lastHelperCheck: TimeInterval = 0
    func ensureHelperAlive() {
        guard wanted, UIControl.shared.available else { return }
        let now = ProcessInfo.processInfo.systemUptime
        guard now - lastHelperCheck >= 50 else { return }
        lastHelperCheck = now
        let s = (try? String(contentsOfFile: "/tmp/aiw-keepalive-watch.pid", encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let pid = pid_t(s) ?? 0
        let alive = pid > 1 && (kill(pid, 0) == 0 || errno == EPERM)
        if !alive {
            if helperArmed { AiwDiag.log("保活", "后台守护 aiwhelper 已不在（被系统结束），重新启动") }
            helperArmed = false
            armHelperWatchdog()
        }
        if let note = try? String(contentsOfFile: "/tmp/aiw-keepalive-note", encoding: .utf8),
           !note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            // v4.0.46: the note belongs to root (aiwhelper), so the app cannot delete it from /tmp and the same lines
            // were imported again at every check (12-15 log). It is 0666: empty it instead.
            if (try? FileManager.default.removeItem(atPath: "/tmp/aiw-keepalive-note")) == nil {
                try? "".write(toFile: "/tmp/aiw-keepalive-note", atomically: false, encoding: .utf8)
            }
            for l in note.split(separator: "\n").suffix(5) { AiwDiag.log("保活", "守护：\(l)") }
        }
    }

    func disarmHelperWatchdog() {
        helperArmed = false
        try? FileManager.default.removeItem(atPath: Self.watchWantPath)
        let path = Bundle.main.bundleURL.appendingPathComponent("aiwhelper").path
        guard FileManager.default.fileExists(atPath: path) else { return }
        DispatchQueue.global(qos: .utility).async {
            var out: NSString?, err: NSString?
            _ = AIWSpawnHelper(path, ["keepalive-stop"], 5, &out, &err)
        }
    }

    /// v4.0.25: immediately exit audio when an external phone / WeChat voice/video call starts so we never block it
    func yieldForExternalCall() {
        DispatchQueue.main.async {
            // v4.0.31: native zero-audio assertion never touches AVAudioSession, so no audio yield or location fallback needed
            if self.nativeAssertionActive && self.player == nil {
                ExternalAudioGuard.shared.updatePolling()
                return
            }
            self.holdBackground(30)
            self.player?.stop()
            self.player = nil
            self.suspendedByExternal = true
            if !self.inCall {
                ExternalAudioGuard.shared.deactivateSession()
            }
            if self.wanted {
                self.armHelperWatchdog()
            }
            if self.wanted && UIApplication.shared.applicationState != .active {
                LocationKeepAlive.shared.begin("外部语音/通话让路（音频保活已退出）")
            }
            ExternalAudioGuard.shared.updatePolling()
        }
    }

    /// v4.0.25: restore background keep-alive once external voice/call has genuinely ended
    func resumeAfterExternalAudio(_ why: String) {
        DispatchQueue.main.async {
            self.suspendedByExternal = false
            if self.inCall { return }
            guard !ExternalAudioGuard.shared.shouldYield() else { return }
            if self.wanted && UIApplication.shared.applicationState != .active {
                AiwDiag.log("保活", "外部语音已结束（\(why)），重新启动后台保活")
                self.start()
            } else {
                LocationKeepAlive.shared.end("外部语音结束（\(why)）")
            }
            ExternalAudioGuard.shared.updatePolling()
        }
    }

    /// v4.0.28: called every second by ExternalAudioGuard. The silent loop is .playback + .mixWithOthers and never
    /// records, so it only leaves for a real call / exclusive audio (VoiceAudioPolicy.silentLoopMustYield), and it comes
    /// back by itself once the signs are gone for keepAliveSettle seconds - no longer only on an .ended that may never come.
    func arbiterTick(_ s: AudioSignals, mustYield: Bool, clearSince: TimeInterval?) {
        guard !inCall else { return }
        if player != nil {
            if mustYield {
                AiwDiag.log("保活", "外部通话/独占音频（\(VoiceAudioPolicy.yieldReason(s))）→ 静音保活让路")
                yieldForExternalCall()
            }
            return
        }
        guard suspendedByExternal, !s.foreground else { return }
        if VoiceAudioPolicy.mayResume(clearSince: clearSince, now: s.now, settle: VoiceAudioPolicy.keepAliveSettle) {
            resumeAfterExternalAudio("外部语音迹象已消失")
        }
    }

    func enterCall() {
        let go = {
            self.inCall = true
            // Stop the silent .playback loop so AVAudioEngine (.playAndRecord + voiceChat AEC) owns the audio session cleanly
            self.player?.stop()
            self.player = nil
            ExternalAudioGuard.shared.updatePolling()   // v4.0.28: poll while the 球球 call is live
        }
        if Thread.isMainThread { go() } else { DispatchQueue.main.async(execute: go) }
    }

    func leaveCall() {
        DispatchQueue.main.async {
            self.inCall = false
            // v4.0.17: 全面控制电话 needs the keep-alive as much as 控制 iPhone 界面 (it used to stay off after a call)
            if self.wanted, UIApplication.shared.applicationState == .background {
                self.start()
            }
            ExternalAudioGuard.shared.updatePolling()   // v4.0.28: no call, no keep-alive → the poll stops
        }
    }

    /// v4.0.17: someone needs aiw alive in the background (控制 iPhone 界面 or 全面控制电话)
    var wanted: Bool { DeviceBridge.shared.uiControlOn || DeviceBridge.shared.phoneControlOn }

    /// v4.0.17: an incoming call interrupts even a mixable session, and the silent loop stops with it - without this
    /// the app could be suspended while the phone rings, before the blacklist check ran. A background task gives the
    /// check (and the hang-up) its few seconds; the loop resumes when the interruption ends (observe()).
    private var holdTask: UIBackgroundTaskIdentifier = .invalid
    private var holdWork: DispatchWorkItem?
    func holdBackground(_ seconds: TimeInterval = 8) {
        let go = {
            if self.holdTask == .invalid {
                self.holdTask = UIApplication.shared.beginBackgroundTask(withName: "aiw.phone.screen") { [weak self] in
                    guard let self = self else { return }
                    self.holdWork?.cancel(); self.holdWork = nil
                    if self.holdTask != .invalid { UIApplication.shared.endBackgroundTask(self.holdTask); self.holdTask = .invalid }
                }
            }
            self.holdWork?.cancel()
            let w = DispatchWorkItem { [weak self] in
                guard let self = self else { return }
                self.holdWork = nil
                if self.holdTask != .invalid { UIApplication.shared.endBackgroundTask(self.holdTask); self.holdTask = .invalid }
            }
            self.holdWork = w
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: w)
        }
        if Thread.isMainThread { go() } else { DispatchQueue.main.async(execute: go) }
    }

    private var observing = false
    /// v4.0.17: resume the silent loop after an interruption (a phone call, Siri, another app) ends
    private func observe() {
        guard !observing else { return }
        observing = true
        NotificationCenter.default.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, !self.inCall, (self.player != nil || self.suspendedByExternal || (self.wanted && !self.nativeAssertionActive)),
                  let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
            if type == .began {
                // v4.0.25/v4.0.29: completely exit audio/mic ownership on ANY external voice/call; set suspendedByExternal
                // BEFORE noteInterruptionBegan/updatePolling so the poll timer never stops, and arm root watchdog!
                self.holdBackground(30)
                self.player?.stop()
                self.player = nil
                self.suspendedByExternal = true
                ExternalAudioGuard.shared.noteInterruptionBegan("KeepAlive")
                ExternalAudioGuard.shared.deactivateSession()
                if self.wanted { self.armHelperWatchdog() }
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("用户使用语音/通话，音频保活已退出")
                    DeviceBridge.shared.pingOrReconnect()
                }
                ExternalAudioGuard.shared.updatePolling()
                return
            }
            // Interruption ended: wait 2.5s to ensure the external voice/video call truly ended (not a mid-call route switch)
            let seq = ExternalAudioGuard.shared.interruptionSeq
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
                guard let self = self, ExternalAudioGuard.shared.canResumeAfterSettle(expectedSeq: seq) else { return }
                ExternalAudioGuard.shared.noteInterruptionEnded()
                self.resumeAfterExternalAudio("打断结束")
            }
        }
        NotificationCenter.default.addObserver(forName: AVAudioSession.silenceSecondaryAudioHintNotification, object: nil, queue: .main) { [weak self] n in
            guard let self = self, !self.inCall, (self.player != nil || self.suspendedByExternal || (self.wanted && !self.nativeAssertionActive)),
                  let raw = n.userInfo?[AVAudioSessionSilenceSecondaryAudioHintTypeKey] as? UInt,
                  let type = AVAudioSession.SilenceSecondaryAudioHintType(rawValue: raw) else { return }
            if type == .begin {
                self.holdBackground(30)
                self.player?.stop()
                self.player = nil
                self.suspendedByExternal = true
                ExternalAudioGuard.shared.noteInterruptionBegan("KeepAlive(silenceHint)")
                ExternalAudioGuard.shared.deactivateSession()
                if self.wanted { self.armHelperWatchdog() }
                if UIApplication.shared.applicationState != .active {
                    LocationKeepAlive.shared.begin("外部语音占用，音频保活已退出")
                }
                ExternalAudioGuard.shared.updatePolling()
            } else {
                let seq = ExternalAudioGuard.shared.interruptionSeq
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) { [weak self] in
                    guard let self = self, ExternalAudioGuard.shared.canResumeAfterSettle(expectedSeq: seq) else { return }
                    ExternalAudioGuard.shared.noteInterruptionEnded()
                    self.resumeAfterExternalAudio("外部音频占用结束")
                }
            }
        }
        NotificationCenter.default.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, !self.inCall, self.player != nil else { return }
            self.player = nil
            if !ExternalAudioGuard.shared.shouldYield() { self.start() }
        }
    }

    /// v4.0.22: (re)start the silent loop after an interruption; once it plays, the location fallback stops
    func tryResumeAudio(_ why: String) {
        DispatchQueue.main.async {
            if self.inCall {
                if CallEngine.current?.isAudioRunning == true {
                    LocationKeepAlive.shared.end("通话音频接管保活")
                }
                return
            }
            // v4.0.25: NEVER call AVAudioSession.setActive(true) while a phone / WeChat voice/video call is active!
            if ExternalAudioGuard.shared.shouldYield() { return }
            guard self.player != nil || self.suspendedByExternal else { LocationKeepAlive.shared.end("保活已停止"); return }
            if self.player == nil {
                self.suspendedByExternal = false
                self.start()
                return
            }
            try? AVAudioSession.sharedInstance().setCategory(.playback, options: [.mixWithOthers])
            try? AVAudioSession.sharedInstance().setActive(true)
            if self.player?.isPlaying != true { self.player?.play() }
            if self.player?.isPlaying == true { LocationKeepAlive.shared.end("音频保活已恢复（\(why)）") }
        }
    }

    /// v4.0.11: keep the iPhone screen awake while AIW is actively controlling the phone
    /// (prevents auto-dim / black screen even when another app like WeChat is in foreground;
    /// automatically releases 90s after the last UI control call).
    func touchScreenAwake(seconds: TimeInterval = 90) {
        DispatchQueue.main.async {
            self.awakeUntil = Date().addingTimeInterval(seconds)
            UIApplication.shared.isIdleTimerDisabled = true
            self.pingDisplayAwake()
            if self.awakeTimer == nil {
                self.awakeTimer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
                    guard let self = self else { return }
                    if Date() >= self.awakeUntil {
                        self.releaseScreenAwake()
                    } else {
                        self.pingDisplayAwake()
                    }
                }
            }
        }
    }

    private func pingDisplayAwake() {
        let iokit = ["/System/Library/Frameworks/IOKit.framework/IOKit"]
        if pmAssertion == 0 {
            typealias CreateAssertion = @convention(c) (CFString, UInt32, CFString, UnsafeMutablePointer<UInt32>) -> Int32
            if let f: CreateAssertion = UIControl.sym("IOPMAssertionCreateWithName", iokit) {
                var aid: UInt32 = 0
                if f("PreventUserIdleDisplaySleep" as CFString, 255 /* kIOPMAssertionLevelOn */, "aiw.ui.control" as CFString, &aid) == 0 {
                    pmAssertion = aid
                }
            }
        }
        typealias UserAct = @convention(c) (CFString, UInt32, UnsafeMutablePointer<UInt32>) -> Int32
        if let f: UserAct = UIControl.sym("IOPMAssertionDeclareUserActivity", iokit) {
            var aid: UInt32 = 0
            _ = f("aiw.ui.control" as CFString, 0 /* kIOPMUserActiveLocal */, &aid)
        }
        typealias Undim = @convention(c) () -> Void
        if let f: Undim = UIControl.sym("SBSUndimScreen", ["/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices"]) {
            f()
        }
    }

    func releaseScreenAwake() {
        DispatchQueue.main.async {
            self.awakeTimer?.invalidate()
            self.awakeTimer = nil
            self.awakeUntil = .distantPast
            if !self.inCall {
                UIApplication.shared.isIdleTimerDisabled = false
            }
            if self.pmAssertion != 0 {
                typealias ReleaseAssertion = @convention(c) (UInt32) -> Int32
                if let f: ReleaseAssertion = UIControl.sym("IOPMAssertionRelease", ["/System/Library/Frameworks/IOKit.framework/IOKit"]) {
                    _ = f(self.pmAssertion)
                }
                self.pmAssertion = 0
            }
            UIControl.shared.suspendAutomationIfIdle()
        }
    }

    func start() {
        DispatchQueue.main.async {
            if self.bgTask == .invalid {
                self.bgTask = UIApplication.shared.beginBackgroundTask(withName: "aiw.ui.control") { [weak self] in self?.endTask() }
            }
            self.observe()
            if self.wanted { self.armHelperWatchdog() }
            guard !self.inCall else { return }
            // v4.0.31: Prefer TrollStore native background assertion (zero audio, zero GPS, zero ExternalAudioGuard polling)
            if UIControl.shared.available {
                AIWSetNativeAssertionInvalidationHandler { [weak self] mode in
                    guard let self = self else { return }
                    self.nativeAssertionActive = false
                    self.nativeMode = ""
                    self.stopHeartbeatTimer()
                    if self.wanted && !self.inCall && UIApplication.shared.applicationState != .active {
                        AiwDiag.log("保活", "系统回收了原生断言（\(mode)），自动重新申请或切换静音降级")
                        self.start()
                    }
                }
                var mode: NSString?
                var err: NSString?
                if AIWAcquireNativeBackgroundAssertion(&mode, &err) {
                    let wasActive = self.nativeAssertionActive
                    self.nativeAssertionActive = true
                    self.nativeMode = (mode as String?) ?? "BKSProcessAssertion"
                    self.suspendedByExternal = false
                    if self.player != nil {
                        self.player?.stop()
                        self.player = nil
                        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                    }
                    LocationKeepAlive.shared.end("已切换原生省电断言保活")
                    self.startHeartbeatTimer()
                    self.touchHeartbeatIfNeeded(force: true)
                    ExternalAudioGuard.shared.updatePolling()
                    if !wasActive {
                        AiwDiag.log("保活", "已启用巨魔原生省电保活（零音频）：\(self.nativeMode)")
                    }
                    return
                } else {
                    self.nativeAssertionActive = false
                    self.nativeMode = ""
                    AiwDiag.log("保活", "原生断言不可用（\((err as String?) ?? "未知")），降级使用 60 秒静音保活")
                }
            }
            if ExternalAudioGuard.shared.shouldYield() {
                // waits as a yielded keep-alive: the poll brings the silent loop back once the external call is over
                self.suspendedByExternal = true
                ExternalAudioGuard.shared.updatePolling()
                if UIApplication.shared.applicationState != .active { LocationKeepAlive.shared.begin("外部通话进行中，暂不启用音频保活") }
                return
            }
            defer { ExternalAudioGuard.shared.updatePolling() }
            guard self.player?.isPlaying != true else { return }
            do {
                try AVAudioSession.sharedInstance().setCategory(.playback, options: [.mixWithOthers])
                try AVAudioSession.sharedInstance().setActive(true)
                let p = try AVAudioPlayer(data: Self.cachedSilentWav)
                p.numberOfLoops = -1; p.volume = 0
                p.play()
                self.player = p
                self.suspendedByExternal = false
                self.startHeartbeatTimer()
                if p.isPlaying { LocationKeepAlive.shared.end("音频保活已启动") }
                else if UIApplication.shared.applicationState != .active { LocationKeepAlive.shared.begin("静音音频没有播放") }
            } catch {
                NSLog("aiw keepalive: \(error)")
                // v4.0.22: the loop could not start (another app holds the audio): location keeps aiw alive meanwhile
                if UIApplication.shared.applicationState != .active { LocationKeepAlive.shared.begin("静音音频启动失败") }
            }
        }
    }
    func stop() {
        releaseScreenAwake()
        LocationKeepAlive.shared.end("后台保活关闭")
        DispatchQueue.main.async {
            self.stopHeartbeatTimer()
            if self.nativeAssertionActive {
                AIWReleaseNativeBackgroundAssertion()
                self.nativeAssertionActive = false
                self.nativeMode = ""
            }
            if !self.wanted { self.disarmHelperWatchdog() }
            self.suspendedByExternal = false
            defer { ExternalAudioGuard.shared.updatePolling() }   // v4.0.28: keep-alive off → poll stops (unless a call is live)
            guard self.player != nil else { self.endTask(); return }
            self.player?.stop(); self.player = nil
            if !self.inCall {
                try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            }
            self.endTask()
        }
    }
    private func endTask() {
        if bgTask != .invalid { UIApplication.shared.endBackgroundTask(bgTask); bgTask = .invalid }
    }
    /// v4.0.31: 60 s of 8 kHz mono 16-bit silence (cached once; 60x fewer AVAudioPlayer loop wakeups than 1 s)
    private static let cachedSilentWav: Data = silentWav()
    static func silentWav() -> Data {
        let rate: UInt32 = 8000, n = rate * 60
        var d = Data(capacity: 44 + Int(n * 2))
        func u32(_ v: UInt32) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 4)) }
        func u16(_ v: UInt16) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 2)) }
        d.append("RIFF".data(using: .ascii)!); u32(36 + n * 2); d.append("WAVEfmt ".data(using: .ascii)!)
        u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        d.append("data".data(using: .ascii)!); u32(n * 2); d.append(Data(count: Int(n * 2)))
        return d
    }
}
