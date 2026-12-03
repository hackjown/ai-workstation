import Foundation
import UIKit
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
///   open app    LSApplicationWorkspace openApplicationWithBundleID: — com.apple.springboard.launchapplications
///   screenshot  CARenderServerRenderDisplay into an IOSurface      — com.apple.QuartzCore.global-capture
/// Every private symbol is looked up at run time (dlopen / dlsym / NSClassFromString); a missing one is a clear
/// error, never a crash. Outside TrollStore (no private entitlements) `available` is false and the capability is hidden.
/// Sources and the design (incl. the background keep-alive and the root-helper alternative): docs/ios-ui-control-research.md
final class UIControl {
    static let shared = UIControl()
    struct Fail: LocalizedError { let msg: String; var errorDescription: String? { msg } }

    private let q = DispatchQueue(label: "aiw.uicontrol", qos: .userInitiated)
    private static let RTLD_DEFAULT_ = UnsafeMutableRawPointer(bitPattern: -2)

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
    }

    var status: [String: Any] {
        ["trollstore": isTrollStore, "hid": hasHIDEntitlement, "ax": hasAXEntitlement, "capture": hasCaptureEntitlement,
         "ios": UIDevice.current.systemVersion, "keepalive": KeepAlive.shared.running]
    }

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

    /// screen in points (what the AX frames and the tools use), portrait
    var screen: CGSize {
        let b = UIScreen.main.bounds.size
        return CGSize(width: min(b.width, b.height), height: max(b.width, b.height))
    }

    // ------------------------------------------------------------------ dispatch
    func run(_ tool: String, _ a: [String: Any]) async throws -> [String: Any] {
        guard available else { throw Fail(msg: "这个安装包不是巨魔（TrollStore）安装的，没有界面控制所需的私有权限") }
        return try await withCheckedThrowingContinuation { (c: CheckedContinuation<[String: Any], Error>) in
            q.async {
                do { c.resume(returning: try self.runSync(tool, a)) } catch { c.resume(throwing: error) }
            }
        }
    }

    private func runSync(_ tool: String, _ a: [String: Any]) throws -> [String: Any] {
        switch tool {
        case "ui_open_app": return try openApp(a["bundle_id"] as? String ?? "")
        case "ui_tree": return try tree(maxDepth: Self.int(a["max_depth"]) ?? 25, maxNodes: Self.int(a["max_nodes"]) ?? 300)
        case "ui_tap": return try tap(a)
        case "ui_type": return try type(a["text"] as? String ?? "", enter: a["enter"] as? Bool ?? false)
        case "ui_swipe": return try swipe(a)
        case "ui_key": return try key(a["key"] as? String ?? "")
        case "ui_screenshot": return try screenshot(maxSide: Self.int(a["max_side"]) ?? 1280, quality: DeviceBridge.number(a["quality"]) ?? 0.7)
        default: throw Fail(msg: "不支持的界面工具 \(tool)")
        }
    }
    static func int(_ v: Any?) -> Int? { DeviceBridge.number(v).map { Int($0) } }

    // ------------------------------------------------------------------ open app
    private func openApp(_ bid: String) throws -> [String: Any] {
        guard !bid.isEmpty else { throw Fail(msg: "缺少 bundle_id") }
        guard let cls = NSClassFromString("LSApplicationWorkspace") as AnyObject? else { throw Fail(msg: "LSApplicationWorkspace 不可用") }
        let dSel = NSSelectorFromString("defaultWorkspace")
        guard cls.responds(to: dSel), let ws = cls.perform(dSel)?.takeUnretainedValue() else { throw Fail(msg: "拿不到 LSApplicationWorkspace") }
        typealias BoolObj = @convention(c) (AnyObject, Selector, NSString) -> Bool
        let inst = NSSelectorFromString("applicationIsInstalled:")
        if ws.responds(to: inst), let m = (ws as? NSObject)?.method(for: inst) {
            if !unsafeBitCast(m, to: BoolObj.self)(ws, inst, bid as NSString) { throw Fail(msg: "手机上没有安装 \(bid)") }
        }
        let open = NSSelectorFromString("openApplicationWithBundleID:")
        guard ws.responds(to: open), let m = (ws as? NSObject)?.method(for: open) else { throw Fail(msg: "openApplicationWithBundleID: 不可用") }
        let ok = unsafeBitCast(m, to: BoolObj.self)(ws, open, bid as NSString)
        if !ok { throw Fail(msg: "打不开 \(bid)（可能缺少 com.apple.springboard.launchapplications 权限或 App 不存在）") }
        Thread.sleep(forTimeInterval: 0.8)
        return ["opened": true, "bundle_id": bid]
    }

    // ------------------------------------------------------------------ accessibility tree
    private typealias AXRef = UnsafeMutableRawPointer
    private struct AX {
        typealias SysWide = @convention(c) () -> UnsafeMutableRawPointer?
        typealias CopyAttr = @convention(c) (UnsafeMutableRawPointer, UnsafeRawPointer, UnsafeMutablePointer<UnsafeMutableRawPointer?>) -> Int32
        typealias AppAt = @convention(c) (UnsafeMutableRawPointer, UnsafeMutablePointer<UnsafeMutableRawPointer?>, Float, Float) -> Int32
        typealias GetPid = @convention(c) (UnsafeMutableRawPointer, UnsafeMutablePointer<Int32>) -> Int32
        typealias Timeout = @convention(c) (UnsafeMutableRawPointer, Float) -> Int32
        typealias ValType = @convention(c) (UnsafeRawPointer) -> Int32
        typealias ValGet = @convention(c) (UnsafeRawPointer, Int32, UnsafeMutableRawPointer) -> UInt8
        typealias ValTypeID = @convention(c) () -> UInt
        var sysWide: SysWide?, copy: CopyAttr?, appAt: AppAt?, pid: GetPid?, timeout: Timeout?
        var valType: ValType?, valGet: ValGet?, valTypeID: ValTypeID?
    }
    private lazy var ax: AX = {
        let libs = ["/System/Library/PrivateFrameworks/AXRuntime.framework/AXRuntime", "/usr/lib/libAccessibility.dylib",
                    "/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities"]
        var r = AX()
        r.sysWide = Self.sym("AXUIElementCreateSystemWide", libs)
        r.copy = Self.sym("AXUIElementCopyAttributeValue")
        r.appAt = Self.sym("AXUIElementCopyApplicationAtPosition")
        r.pid = Self.sym("AXUIElementGetPid")
        r.timeout = Self.sym("AXUIElementSetMessagingTimeout")
        r.valType = Self.sym("AXValueGetType"); r.valGet = Self.sym("AXValueGetValue"); r.valTypeID = Self.sym("AXValueGetTypeID")
        return r
    }()
    private var automationOn = false
    /// UIKit only builds its accessibility tree (labels for SpringBoard, SwiftUI, most apps) in automation mode
    func prepare() {
        q.async {
            guard !self.automationOn else { return }
            typealias SetB = @convention(c) (Int32) -> Void
            let libs = ["/usr/lib/libAccessibility.dylib"]
            if let f: SetB = Self.sym("_AXSSetAutomationEnabled", libs) { f(1); self.automationOn = true }
            if let f: SetB = Self.sym("_AXSApplicationAccessibilitySetEnabled", libs) { f(1) }
        }
    }

    struct Node { let role: String; let label: String; let value: String; let frame: CGRect; let traits: UInt64; let depth: Int }
    private var lastNodes: [Node] = []

    private static func attr(_ n: Int) -> UnsafeRawPointer { UnsafeRawPointer(bitPattern: n)! }

    private func copy(_ el: AXRef, _ n: Int) -> AnyObject? {
        guard let f = ax.copy else { return nil }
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
    private func node(_ el: AXRef, depth: Int) -> Node {
        let traits = (copy(el, 2004) as? NSNumber)?.uint64Value ?? 0
        return Node(role: Self.role(traits), label: str(copy(el, 2001)), value: str(copy(el, 2006)),
                    frame: rect(copy(el, 2003)) ?? .zero, traits: traits, depth: depth)
    }
    private func elements(_ v: AnyObject?) -> [AXRef] {
        guard let arr = v as? [AnyObject] else { return [] }
        return arr.map { Unmanaged.passUnretained($0).toOpaque() }
    }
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
        _ = ax.timeout?(sw, 2)
        guard let at = ax.appAt else { return (nil, 0) }
        let s = screen
        for p in [CGPoint(x: s.width / 2, y: s.height / 2), CGPoint(x: s.width / 2, y: s.height / 4)] {
            var app: UnsafeMutableRawPointer?
            if at(sw, &app, Float(p.x), Float(p.y)) == 0, let a = app {
                var pid: Int32 = 0
                _ = ax.pid?(a, &pid)
                _ = ax.timeout?(a, 3)
                return (a, pid)
            }
        }
        return (nil, 0)
    }

    private func tree(maxDepth: Int, maxNodes: Int) throws -> [String: Any] {
        if !automationOn { prepareNow() }
        var nodes: [Node] = []
        var source = ""
        var pid: Int32 = 0
        let (app, p) = appElement()
        pid = p
        if let app = app {
            defer { Unmanaged<AnyObject>.fromOpaque(app).release() }
            for (attr, name) in [(3022, "explorerElements"), (3015, "visibleElements")] {
                let list = copy(app, attr)
                let els = elements(list)
                if !els.isEmpty {
                    nodes = els.prefix(maxNodes).map { node($0, depth: 0) }
                    source = name
                    _ = list   // keeps the elements alive while they are read
                    break
                }
            }
            if nodes.isEmpty {   // walk the children (5001) depth-first
                source = "children"
                walk(app, depth: 0, maxDepth: maxDepth, maxNodes: maxNodes, into: &nodes)
            }
        }
        if nodes.isEmpty, let objc = objcElements(maxNodes) { nodes = objc.0; source = "AXElement"; if pid == 0 { pid = objc.1 } }
        if nodes.isEmpty {
            if ax.copy == nil && NSClassFromString("AXElement") == nil { throw Fail(msg: "AXRuntime 私有接口不可用（这台 iOS 上符号不存在）") }
            throw Fail(msg: hasAXEntitlement ? "读不到无障碍控件树（前台 App 没有暴露无障碍信息）：用 ui_screenshot 截图兜底"
                                             : "没有 com.apple.accessibility.api 权限，读不到控件树：用 ui_screenshot 截图兜底")
        }
        nodes = nodes.filter { !($0.label.isEmpty && $0.value.isEmpty && $0.frame == .zero) }
        lastNodes = nodes
        var lines: [String] = []
        var json: [[String: Any]] = []
        for (i, n) in nodes.enumerated() {
            let f = n.frame
            let t = Self.tappable(n)
            var line = "[\(i)] \(String(repeating: " ", count: min(n.depth, 12)))\(n.role)"
            if !n.label.isEmpty { line += " \"\(n.label.prefix(80))\"" }
            if !n.value.isEmpty && n.value != n.label { line += " value=\"\(n.value.prefix(60))\"" }
            line += " (\(Int(f.minX)),\(Int(f.minY)),\(Int(f.width)),\(Int(f.height)))"
            if t { line += " tap" }
            lines.append(line)
            json.append(["i": i, "role": n.role, "label": String(n.label.prefix(120)), "value": String(n.value.prefix(120)),
                         "frame": [Int(f.minX), Int(f.minY), Int(f.width), Int(f.height)], "tap": t])
        }
        var out: [String: Any] = ["count": nodes.count, "source": source, "pid": Int(pid),
                                  "screen": [Int(screen.width), Int(screen.height)], "text": lines.joined(separator: "\n"),
                                  "note": "坐标是屏幕点（左上角原点）；ui_tap 用 index 点元素中心"]
        if let b = bundleFor(pid: pid) { out["bundle_id"] = b }
        if nodes.count <= 120 { out["nodes"] = json }
        return out
    }
    private func prepareNow() {
        typealias SetB = @convention(c) (Int32) -> Void
        if let f: SetB = Self.sym("_AXSSetAutomationEnabled", ["/usr/lib/libAccessibility.dylib"]) { f(1); automationOn = true; Thread.sleep(forTimeInterval: 0.3) }
        if let f: SetB = Self.sym("_AXSApplicationAccessibilitySetEnabled") { f(1) }
    }
    private func walk(_ el: AXRef, depth: Int, maxDepth: Int, maxNodes: Int, into nodes: inout [Node]) {
        guard depth <= maxDepth, nodes.count < maxNodes else { return }
        let kids = copy(el, 5001)
        for k in elements(kids) {
            guard nodes.count < maxNodes else { return }
            let n = node(k, depth: depth)
            if !n.label.isEmpty || !n.value.isEmpty || n.traits != 0 { nodes.append(n) }
            walk(k, depth: depth + 1, maxDepth: maxDepth, maxNodes: maxNodes, into: &nodes)
        }
        _ = kids
    }
    /// fallback: AXRuntime's ObjC wrapper (AXElement.primaryApp.explorerElements), read with KVC after responds(to:)
    private func objcElements(_ maxNodes: Int) -> ([Node], Int32)? {
        guard let cls = NSClassFromString("AXElement") as AnyObject? else { return nil }
        let ps = NSSelectorFromString("primaryApp")
        guard cls.responds(to: ps), let app = cls.perform(ps)?.takeUnretainedValue() as? NSObject else { return nil }
        let pid = (kv(app, "pid") as? NSNumber)?.int32Value ?? 0
        var list: [NSObject] = []
        for k in ["explorerElements", "visibleElements"] {
            if let a = kv(app, k) as? [NSObject], !a.isEmpty { list = a; break }
        }
        let nodes = list.prefix(maxNodes).map { e -> Node in
            let t = (kv(e, "traits") as? NSNumber)?.uint64Value ?? 0
            return Node(role: Self.role(t), label: str(kv(e, "label")), value: str(kv(e, "value")),
                        frame: (kv(e, "frame") as? NSValue)?.cgRectValue ?? .zero, traits: t, depth: 0)
        }
        return nodes.isEmpty ? nil : (nodes, pid)
    }
    private func kv(_ o: NSObject, _ k: String) -> AnyObject? {
        o.responds(to: NSSelectorFromString(k)) ? o.value(forKey: k) as AnyObject? : nil
    }
    private func bundleFor(pid: Int32) -> String? {
        guard pid > 0, let cls = NSClassFromString("AXElement") as AnyObject? else { return nil }
        let ps = NSSelectorFromString("primaryApp")
        guard cls.responds(to: ps), let app = cls.perform(ps)?.takeUnretainedValue() as? NSObject else { return nil }
        let b = str(kv(app, "bundleId"))
        return b.isEmpty ? nil : b
    }

    // ------------------------------------------------------------------ HID (touch + keys)
    private struct HID {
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
    private lazy var hid: HID = {
        var h = HID()
        let libs = ["/System/Library/Frameworks/IOKit.framework/IOKit"]
        let create: HID.Create? = Self.sym("IOHIDEventSystemClientCreate", libs)
        h.client = create?(kCFAllocatorDefault)
        h.digitizer = Self.sym("IOHIDEventCreateDigitizerEvent"); h.finger = Self.sym("IOHIDEventCreateDigitizerFingerEvent")
        h.keyboard = Self.sym("IOHIDEventCreateKeyboardEvent"); h.append = Self.sym("IOHIDEventAppendEvent")
        h.setInt = Self.sym("IOHIDEventSetIntegerValue"); h.setFloat = Self.sym("IOHIDEventSetFloatValue")
        h.setSender = Self.sym("IOHIDEventSetSenderID"); h.dispatch = Self.sym("IOHIDEventSystemClientDispatchEvent")
        return h
    }()
    private func needHID() throws {
        guard hid.ok else { throw Fail(msg: "IOHIDEventSystemClient 不可用（缺少私有符号或 com.apple.private.hid.client.event-dispatch 权限）") }
    }
    private func send(_ ev: UnsafeMutableRawPointer) {
        hid.setSender?(ev, 0x8000000817319371)   // the built-in digitizer's sender id (TrollVNC / WebKit HIDEventGenerator)
        if let c = hid.client { hid.dispatch?(c, ev) }
        Unmanaged<AnyObject>.fromOpaque(ev).release()
    }
    private enum Phase { case down, move, up }
    /// one hand event with one finger; x / y in screen points, normalised to 0…1 for the digitizer
    private func touch(_ phase: Phase, _ p: CGPoint) {
        let s = screen
        let nx = Double(min(max(p.x / s.width, 0), 1)), ny = Double(min(max(p.y / s.height, 0), 1))
        let t = mach_absolute_time()
        let touching: UInt8 = phase == .up ? 0 : 1
        let handMask: UInt32 = phase == .move ? 0x4 : 0x2                     // Position | Touch
        let fingerMask: UInt32 = phase == .move ? 0x4 : (0x2 | 0x1)            // Position | Touch+Range
        guard let hand = hid.digitizer?(kCFAllocatorDefault, t, 3 /* hand */, 0, 0, handMask, 0, 0, 0, 0, 0, 0, 0, touching, 0)
        else { return }
        hid.setInt?(hand, 4, 1)          // kIOHIDEventFieldIsBuiltIn
        hid.setInt?(hand, 0xB0018, 1)    // kIOHIDEventFieldDigitizerIsDisplayIntegrated
        if let f = hid.finger?(kCFAllocatorDefault, t, 2, 2, fingerMask, nx, ny, 0, 0, 0, touching, touching, 0) {
            hid.setFloat?(f, 0xB0014, 5)   // major radius
            hid.setFloat?(f, 0xB0015, 5)   // minor radius
            hid.append?(hand, f, 0)
            Unmanaged<AnyObject>.fromOpaque(f).release()
        }
        send(hand)
    }
    private func keyPress(_ page: UInt32, _ usage: UInt32, hold: Double = 0.06) {
        for down in [UInt8(1), UInt8(0)] {
            if let ev = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), page, usage, down, 0) { send(ev) }
            if down == 1 { Thread.sleep(forTimeInterval: hold) }
        }
    }

    private func tap(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        var p: CGPoint
        var what: [String: Any] = [:]
        if let i = Self.int(a["index"]) {
            guard i >= 0, i < lastNodes.count else { throw Fail(msg: "没有序号 \(i) 的元素：先调用 ui_tree（共 \(lastNodes.count) 个）") }
            let n = lastNodes[i]
            guard n.frame.width > 0, n.frame.height > 0 else { throw Fail(msg: "元素 \(i) 没有位置信息，改用 x/y 或截图定位") }
            p = CGPoint(x: n.frame.midX, y: n.frame.midY)
            what = ["index": i, "label": n.label]
        } else {
            guard let x = DeviceBridge.number(a["x"]), let y = DeviceBridge.number(a["y"]) else { throw Fail(msg: "缺少 x / y") }
            p = CGPoint(x: x, y: y)
        }
        let s = screen
        guard p.x >= 0, p.y >= 0, p.x <= s.width, p.y <= s.height else { throw Fail(msg: "坐标 (\(Int(p.x)),\(Int(p.y))) 不在屏幕内（\(Int(s.width))x\(Int(s.height))）") }
        let hold = Double(Self.int(a["long_ms"]) ?? 60) / 1000
        touch(.down, p); Thread.sleep(forTimeInterval: hold); touch(.up, p)
        Thread.sleep(forTimeInterval: 0.35)
        return what.merging(["tapped": true, "x": Int(p.x), "y": Int(p.y), "long": hold > 0.2]) { a, _ in a }
    }

    private func drag(_ from: CGPoint, _ to: CGPoint, _ seconds: Double) {
        let steps = max(3, Int(seconds / 0.016))
        touch(.down, from)
        for i in 1...steps {
            let t = Double(i) / Double(steps)
            touch(.move, CGPoint(x: from.x + (to.x - from.x) * t, y: from.y + (to.y - from.y) * t))
            Thread.sleep(forTimeInterval: seconds / Double(steps))
        }
        touch(.up, to)
    }
    private func swipe(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        let s = screen
        let dur = Double(Self.int(a["duration_ms"]) ?? 300) / 1000
        var from: CGPoint, to: CGPoint
        if let d = a["direction"] as? String {
            let c = CGPoint(x: s.width / 2, y: s.height / 2), dy = s.height * 0.3, dx = s.width * 0.35
            switch d {   // direction = where the finger moves (up scrolls the content further down)
            case "up": from = CGPoint(x: c.x, y: c.y + dy); to = CGPoint(x: c.x, y: c.y - dy)
            case "down": from = CGPoint(x: c.x, y: c.y - dy); to = CGPoint(x: c.x, y: c.y + dy)
            case "left": from = CGPoint(x: c.x + dx, y: c.y); to = CGPoint(x: c.x - dx, y: c.y)
            default: from = CGPoint(x: c.x - dx, y: c.y); to = CGPoint(x: c.x + dx, y: c.y)
            }
        } else {
            guard let x1 = DeviceBridge.number(a["x1"]), let y1 = DeviceBridge.number(a["y1"]),
                  let x2 = DeviceBridge.number(a["x2"]), let y2 = DeviceBridge.number(a["y2"]) else { throw Fail(msg: "缺少 x1 y1 x2 y2") }
            from = CGPoint(x: x1, y: y1); to = CGPoint(x: x2, y: y2)
        }
        drag(from, to, dur)
        Thread.sleep(forTimeInterval: 0.3)
        return ["swiped": true, "from": [Int(from.x), Int(from.y)], "to": [Int(to.x), Int(to.y)]]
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
        Thread.sleep(forTimeInterval: 0.4)
        return ["pressed": k]
    }

    /// text goes in through the pasteboard + ⌘V (a HID keyboard chord), so it works for Chinese and bypasses the IME
    private func type(_ text: String, enter: Bool) throws -> [String: Any] {
        try needHID()
        guard !text.isEmpty else { throw Fail(msg: "text 为空") }
        let old: String? = DispatchQueue.main.sync { UIPasteboard.general.string }
        DispatchQueue.main.sync { UIPasteboard.general.string = text }
        Thread.sleep(forTimeInterval: 0.15)
        if let d = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), 0x07, 0xE3, 1, 0) { send(d) }   // ⌘ down
        Thread.sleep(forTimeInterval: 0.03)
        keyPress(0x07, 0x19)                                                                                 // V
        if let u = hid.keyboard?(kCFAllocatorDefault, mach_absolute_time(), 0x07, 0xE3, 0, 0) { send(u) }   // ⌘ up
        Thread.sleep(forTimeInterval: 0.5)
        if enter { keyPress(0x07, 0x28); Thread.sleep(forTimeInterval: 0.3) }
        DispatchQueue.main.async { if let o = old { UIPasteboard.general.string = o } }
        return ["typed": text.count, "enter": enter, "method": "paste"]
    }

    // ------------------------------------------------------------------ screenshot
    private func screenshot(maxSide: Int, quality: Double) throws -> [String: Any] {
        typealias Render = @convention(c) (UInt32, CFString?, UnsafeMutableRawPointer, Int32, Int32) -> Void
        guard let render: Render = Self.sym("CARenderServerRenderDisplay", ["/System/Library/Frameworks/QuartzCore.framework/QuartzCore"]) else {
            throw Fail(msg: "CARenderServerRenderDisplay 不可用")
        }
        let nb = UIScreen.main.nativeBounds.size
        let w = Int(min(nb.width, nb.height)), h = Int(max(nb.width, nb.height))
        let bpr = IOSurfaceAlignProperty(kIOSurfaceBytesPerRow, w * 4)
        let props: [CFString: Any] = [kIOSurfaceWidth: w, kIOSurfaceHeight: h, kIOSurfaceBytesPerElement: 4,
                                      kIOSurfaceBytesPerRow: bpr, kIOSurfacePixelFormat: 0x42475241 /* 'BGRA' */,
                                      kIOSurfaceAllocSize: bpr * h]
        guard let surf = IOSurfaceCreate(props as CFDictionary) else { throw Fail(msg: "IOSurfaceCreate 失败") }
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
        return ["jpeg_b64": jpg.base64EncodedString(), "width": ow, "height": oh, "scale": (scale * 1000).rounded() / 1000,
                "screen": [Int(screen.width), Int(screen.height)], "bytes": jpg.count]
    }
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
    var running: Bool { player?.isPlaying == true }

    func start() {
        DispatchQueue.main.async {
            if self.bgTask == .invalid {
                self.bgTask = UIApplication.shared.beginBackgroundTask(withName: "aiw.ui.control") { [weak self] in self?.endTask() }
            }
            guard self.player?.isPlaying != true else { return }
            do {
                try AVAudioSession.sharedInstance().setCategory(.playback, options: [.mixWithOthers])
                try AVAudioSession.sharedInstance().setActive(true)
                let p = try AVAudioPlayer(data: Self.silentWav())
                p.numberOfLoops = -1; p.volume = 0
                p.play()
                self.player = p
            } catch { NSLog("aiw keepalive: \(error)") }
        }
    }
    func stop() {
        DispatchQueue.main.async {
            guard self.player != nil else { self.endTask(); return }
            self.player?.stop(); self.player = nil
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            self.endTask()
        }
    }
    private func endTask() {
        if bgTask != .invalid { UIApplication.shared.endBackgroundTask(bgTask); bgTask = .invalid }
    }
    /// 1 s of 8 kHz mono 16-bit silence
    static func silentWav() -> Data {
        let rate: UInt32 = 8000, n = rate
        var d = Data()
        func u32(_ v: UInt32) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 4)) }
        func u16(_ v: UInt16) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 2)) }
        d.append("RIFF".data(using: .ascii)!); u32(36 + n * 2); d.append("WAVEfmt ".data(using: .ascii)!)
        u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        d.append("data".data(using: .ascii)!); u32(n * 2); d.append(Data(count: Int(n * 2)))
        return d
    }
}
