import AppKit
import AVFoundation
import Combine
import SwiftUI

/// v4.0.48 aiw for Mac: a menu-bar app that lets the aiw server (agent tasks targeting 「我的 Mac」 and voice calls with
/// 「通话中控制屏幕」) see and operate this Mac. Pair with the same server address + API token as the iPhone app.
///
/// v4.0.59: the menu-bar icon is an AppKit NSStatusItem (it was a SwiftUI MenuBarExtra, which gives no handle on its
/// status item), so aiw can tell whether the icon is really on screen. Field report 2026-12-22 (MacBook Air with a notch,
/// v4.0.58, signature / Gatekeeper / quarantine all fine, process alive, no crash): no icon in the menu bar. Whatever hides
/// it (the notch or an overfull menu bar, macOS 26's per-app 「允许在菜单栏中显示」, a stale saved position, a second
/// copy), the settings stay reachable: opening aiw again (Finder double-click, a second launch) shows the same panel in
/// a normal window; the first launch, or an icon that is not visible, also shows it with a short hint; a second instance
/// hands over to the first and exits; ~/Library/Logs/aiw/mac.log records what happened.
@main
enum AiwMacMain {
    static let delegate = AppDelegate()

    static func main() {
        let app = NSApplication.shared
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    static let showNote = Notification.Name("com.hackjown.aiworkstation.mac.show-panel")
    let status = StatusController()

    func applicationWillFinishLaunching(_ notification: Notification) {
        AppLog.startup()
        // (3) single instance: an older copy of aiw is running -> ask it to show its panel, bring it forward, exit
        if let other = SingleInstance.olderInstance() {
            AppLog.write("another aiw is running (pid \(other.processIdentifier), \(other.bundleURL?.path ?? "?")): "
                         + "asking it to show its panel; this copy (pid \(getpid())) exits")
            DistributedNotificationCenter.default().postNotificationName(Self.showNote, object: nil, userInfo: nil,
                                                                         deliverImmediately: true)
            other.activate(options: [])
            exit(0)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        DistributedNotificationCenter.default().addObserver(forName: Self.showNote, object: nil, queue: .main) { [weak self] _ in
            AppLog.write("a second launch asked to show the panel")
            self?.status.showPanelWindow(reason: "second launch")
        }
        status.install()
        Bridge.shared.start()
        Cdp.shared.startIdleTimer()
        CdpState.shared.refresh()
        // permissions can change while we run: re-announce them now and then (the server's settings page shows them)
        Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { _ in Bridge.shared.sendStatus() }
        // (2) the first launch, or an icon that is not on screen: show the panel as a window with a hint
        let first = !UserDefaults.standard.bool(forKey: "launched_once")
        UserDefaults.standard.set(true, forKey: "launched_once")
        status.checkVisibility(after: 1.5, firstLaunch: first)
        status.checkVisibility(after: 8, firstLaunch: false)
    }

    // (1) Finder double-click / `open -a aiw` while aiw runs: the panel as a normal window
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        AppLog.write("reopen (Finder / open): showing the panel window")
        status.showPanelWindow(reason: "reopen")
        return false
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for u in urls where Config.shared.pair(u) {
            Bridge.shared.restart()
        }
    }
}

// MARK: - single instance

enum SingleInstance {
    /// another running aiw (same bundle id) that started before this one; the newer copy is the one that leaves
    static func olderInstance() -> NSRunningApplication? {
        guard let bid = Bundle.main.bundleIdentifier else { return nil }
        let me = NSRunningApplication.current
        let mine = me.launchDate ?? Date()
        return NSRunningApplication.runningApplications(withBundleIdentifier: bid)
            .filter { $0.processIdentifier != me.processIdentifier && !$0.isTerminated }
            .filter { ($0.launchDate ?? .distantPast) <= mine }
            .sorted { ($0.launchDate ?? .distantPast) < ($1.launchDate ?? .distantPast) }
            .first
    }
}

// MARK: - startup log (~/Library/Logs/aiw/mac.log, at most ~256 KB + one rotated file)

enum AppLog {
    static let dir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/aiw")
    static let file = dir.appendingPathComponent("mac.log")
    static let maxBytes = 256 * 1024
    private static let queue = DispatchQueue(label: "aiw.applog")
    private static let stamp: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd HH:mm:ss.SSS ZZZZZ"
        return f
    }()

    static func write(_ line: String) {
        let text = "\(stamp.string(from: Date())) [\(getpid())] \(line)\n"
        queue.async {
            let fm = FileManager.default
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
            if let size = (try? fm.attributesOfItem(atPath: file.path))?[.size] as? NSNumber, size.intValue > maxBytes {
                let old = dir.appendingPathComponent("mac.log.1")
                try? fm.removeItem(at: old)
                try? fm.moveItem(at: file, to: old)
            }
            guard let data = text.data(using: .utf8) else { return }
            if let h = try? FileHandle(forWritingTo: file) {
                h.seekToEndOfFile()
                h.write(data)
                try? h.close()
            } else {
                try? data.write(to: file)
            }
        }
    }

    static func startup() {
        let v = ProcessInfo.processInfo.operatingSystemVersion
        let build = (Bundle.main.infoDictionary?["CFBundleVersion"] as? String) ?? "?"
        write("=== aiw \(Config.version) (\(build)) start: pid \(getpid()), macOS \(v.majorVersion).\(v.minorVersion).\(v.patchVersion), "
              + "\(Bridge.arch), \(Bundle.main.bundlePath)")
        for (i, s) in NSScreen.screens.enumerated() {
            var notch = "no notch"
            if #available(macOS 12.0, *), s.safeAreaInsets.top > 0 {
                notch = "notch: safe top \(Int(s.safeAreaInsets.top)), "
                    + "left area \(Int(s.auxiliaryTopLeftArea?.width ?? 0)), right area \(Int(s.auxiliaryTopRightArea?.width ?? 0))"
            }
            write("screen \(i): frame \(rect(s.frame)), visible \(rect(s.visibleFrame)), \(notch)")
        }
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .filter { $0.processIdentifier != getpid() }.map { "\($0.processIdentifier)" }
        if !others.isEmpty { write("other aiw processes: \(others.joined(separator: ", "))") }
    }

    static func rect(_ r: CGRect) -> String { "(\(Int(r.minX)),\(Int(r.minY)) \(Int(r.width))x\(Int(r.height)))" }
}

// MARK: - status item, popover, panel window

/// the hint shown at the top of the panel window
final class PanelHint: ObservableObject {
    static let shared = PanelHint()
    @Published var show = false
    @Published var reason = ""
}

final class StatusController: NSObject {
    private var item: NSStatusItem?
    private let popover = NSPopover()
    private var panel: NSWindow?
    private var settings: NSWindow?
    private var bag = Set<AnyCancellable>()
    private var recreated = false
    private(set) var lastVisible = true
    static let autosave = "aiw-status"

    private func panelView() -> AnyView {
        AnyView(MenuPanel().environmentObject(Bridge.shared).environmentObject(MacControl.shared)
            .environmentObject(Config.shared).environmentObject(CdpState.shared))
    }

    func install() {
        repairDefaults()
        makeItem()
        popover.behavior = .transient
        popover.animates = false
        let hc = NSHostingController(rootView: panelView())
        hc.sizingOptions = [.preferredContentSize]
        popover.contentViewController = hc
        Publishers.CombineLatest(Bridge.shared.$online, MacControl.shared.$stopped)
            .receive(on: RunLoop.main)
            .sink { [weak self] online, stopped in self?.updateIcon(online: online, stopped: stopped) }
            .store(in: &bag)
    }

    private func makeItem() {
        let it = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        it.autosaveName = Self.autosave
        it.behavior = []          // cmd-drag cannot remove it
        it.isVisible = true
        if let b = it.button {
            b.target = self
            b.action = #selector(toggle(_:))
            b.sendAction(on: [.leftMouseUp, .rightMouseUp])
            b.toolTip = "aiw"
        }
        item = it
        updateIcon(online: Bridge.shared.online, stopped: MacControl.shared.stopped)
        AppLog.write("status item created (autosave \(Self.autosave), button \(it.button == nil ? "missing" : "ok"))")
    }

    /// macOS remembers a status item's visibility and position in the app's defaults ("NSStatusItem Visible …",
    /// "NSStatusItem Preferred Position …"). A remembered "not visible" (left by an old build or a cmd-drag) is cleared.
    private func repairDefaults() {
        let d = UserDefaults.standard
        for (k, v) in d.dictionaryRepresentation() where k.hasPrefix("NSStatusItem") {
            AppLog.write("defaults \(k) = \(v)")
            if k.hasPrefix("NSStatusItem Visible"), (v as? Bool) == false || (v as? NSNumber)?.boolValue == false {
                d.removeObject(forKey: k)
                AppLog.write("cleared \(k) (it hid the icon)")
            }
        }
    }

    private func updateIcon(online: Bool, stopped: Bool) {
        guard let b = item?.button else { return }
        let name = stopped ? "hand.raised.fill" : (online ? "cursorarrow.rays" : "cursorarrow.slash")
        if let img = NSImage(systemSymbolName: name, accessibilityDescription: "aiw") {
            img.isTemplate = true
            b.image = img
            b.title = ""
        } else {
            b.image = nil
            b.title = "aiw"
        }
    }

    @objc private func toggle(_ sender: Any?) {
        guard let b = item?.button else { showPanelWindow(reason: "no status button"); return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            NSApp.activate(ignoringOtherApps: true)
            popover.show(relativeTo: b.bounds, of: b, preferredEdge: .minY)
            popover.contentViewController?.view.window?.makeKey()
        }
    }

    /// whether the icon is really on screen: item visible, its window on a screen, not under the notch, not occluded
    func visibility() -> (visible: Bool, why: String, frame: CGRect) {
        guard let it = item else { return (false, "no status item", .zero) }
        guard it.isVisible else { return (false, "isVisible = false", .zero) }
        guard let w = it.button?.window else { return (false, "the button has no window", .zero) }
        let f = w.frame
        guard w.isVisible else { return (false, "its window is not on screen", f) }
        guard f.width > 0, let s = w.screen ?? NSScreen.screens.first(where: { $0.frame.intersects(f) }) else {
            return (false, "not on any screen", f)
        }
        let mid = CGPoint(x: f.midX, y: f.midY)
        if !s.frame.contains(mid) { return (false, "outside its screen \(AppLog.rect(s.frame))", f) }
        if #available(macOS 12.0, *), s.safeAreaInsets.top > 0, let l = s.auxiliaryTopLeftArea, let r = s.auxiliaryTopRightArea {
            let notchMin = s.frame.minX + l.width, notchMax = s.frame.maxX - r.width
            if notchMax > notchMin && f.maxX > notchMin && f.minX < notchMax {
                return (false, "under the notch (\(Int(notchMin))-\(Int(notchMax)))", f)
            }
        }
        if !w.occlusionState.contains(.visible) { return (false, "occluded (hidden by the system or an overfull menu bar)", f) }
        return (true, "ok", f)
    }

    func checkVisibility(after delay: Double, firstLaunch: Bool) {
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self = self else { return }
            var v = self.visibility()
            AppLog.write("status item check (+\(delay)s): frame \(AppLog.rect(v.frame)), visible \(v.visible ? "yes" : "no") (\(v.why))")
            // a remembered position can park it under the notch: forget it and put the item back once
            if !v.visible && !self.recreated, let it = self.item {
                self.recreated = true
                let key = "NSStatusItem Preferred Position \(Self.autosave)"
                if UserDefaults.standard.object(forKey: key) != nil {
                    UserDefaults.standard.removeObject(forKey: key)
                    AppLog.write("cleared \(key); recreating the status item")
                    NSStatusBar.system.removeStatusItem(it)
                    self.makeItem()
                    v = self.visibility()
                    AppLog.write("after recreate: frame \(AppLog.rect(v.frame)), visible \(v.visible ? "yes" : "no") (\(v.why))")
                }
            }
            self.lastVisible = v.visible
            let hintOff = UserDefaults.standard.bool(forKey: "status_hint_off")
            if firstLaunch || (!v.visible && !hintOff) {
                self.showPanelWindow(reason: firstLaunch ? "first launch" : "icon not visible: \(v.why)", hint: true)
            }
        }
    }

    /// the menu panel as a normal floating window (always reachable, whatever happened to the icon)
    func showPanelWindow(reason: String, hint: Bool? = nil) {
        PanelHint.shared.show = hint ?? !lastVisible
        PanelHint.shared.reason = reason
        if panel == nil {
            let root = VStack(alignment: .leading, spacing: 0) {
                PanelHintView()
                MenuPanel()
            }
            .environmentObject(Bridge.shared).environmentObject(MacControl.shared)
            .environmentObject(Config.shared).environmentObject(CdpState.shared).environmentObject(PanelHint.shared)
            let hc = NSHostingController(rootView: root)
            hc.sizingOptions = [.preferredContentSize]
            let w = NSWindow(contentViewController: hc)
            w.title = "aiw"
            w.styleMask = [.titled, .closable, .miniaturizable]
            w.level = .floating
            w.isReleasedWhenClosed = false
            w.center()
            panel = w
        }
        if popover.isShown { popover.performClose(nil) }
        NSApp.activate(ignoringOtherApps: true)
        panel?.makeKeyAndOrderFront(nil)
        panel?.orderFrontRegardless()
        AppLog.write("panel window shown (\(reason))")
    }

    func showSettings() {
        if settings == nil {
            let hc = NSHostingController(rootView: SettingsView().environmentObject(Config.shared))
            hc.sizingOptions = [.preferredContentSize]
            let w = NSWindow(contentViewController: hc)
            w.title = "aiw 设置"
            w.styleMask = [.titled, .closable]
            w.isReleasedWhenClosed = false
            w.center()
            settings = w
        }
        if popover.isShown { popover.performClose(nil) }
        NSApp.activate(ignoringOtherApps: true)
        settings?.makeKeyAndOrderFront(nil)
        settings?.orderFrontRegardless()
    }
}

struct PanelHintView: View {
    @EnvironmentObject var hint: PanelHint
    @State private var off = UserDefaults.standard.bool(forKey: "status_hint_off")

    var body: some View {
        if hint.show {
            VStack(alignment: .leading, spacing: 6) {
                Text("aiw 正在运行").font(.headline)
                Text("右上角菜单栏应有一个光标图标（↖）。如果看不到：可能被刘海（屏幕顶部摄像头区域）或太多菜单栏图标挡住了——"
                     + "按住 ⌘ 拖动右边的图标腾出位置，或少开几个菜单栏 App；macOS 26 请到「系统设置 › 菜单栏」，"
                     + "在「允许在菜单栏中显示」里打开 aiw。")
                    .font(.caption).fixedSize(horizontal: false, vertical: true)
                Text("随时在「应用程序」里再双击 aiw，就会打开这个窗口。").font(.caption).foregroundColor(.secondary)
                HStack {
                    Button("打开系统设置 › 菜单栏") {
                        let panes = ["x-apple.systempreferences:com.apple.ControlCenter-Settings.extension",
                                     "x-apple.systempreferences:com.apple.preference.dock"]
                        for p in panes { if let u = URL(string: p), NSWorkspace.shared.open(u) { break } }
                    }
                    .controlSize(.small)
                    Toggle("不再自动弹出", isOn: Binding(get: { off }, set: { off = $0; UserDefaults.standard.set($0, forKey: "status_hint_off") }))
                        .font(.caption).controlSize(.small)
                }
            }
            .padding(12)
            .frame(width: 320, alignment: .leading)
            .background(Color.yellow.opacity(0.15))
        }
    }
}

struct MenuPanel: View {
    @EnvironmentObject var bridge: Bridge
    @EnvironmentObject var control: MacControl
    @EnvironmentObject var config: Config
    @EnvironmentObject var cdp: CdpState
    @State private var tick = 0
    @State private var cdpOpen = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Circle().fill(bridge.online ? Color.green : Color.gray).frame(width: 9, height: 9)
                Text(bridge.online ? "已连接 aiw" : (config.configured ? "未连接" : "还没配对")).font(.headline)
                Spacer()
                Text("v\(Config.version)").font(.caption).foregroundColor(.secondary)
            }
            if !config.server.isEmpty {
                Text(config.server).font(.caption).foregroundColor(.secondary).lineLimit(1)
            }
            if !bridge.lastError.isEmpty && !bridge.online {
                Text(bridge.lastError).font(.caption).foregroundColor(.red).lineLimit(2)
            }

            Button(action: toggleStop) {
                HStack {
                    Image(systemName: control.stopped ? "play.fill" : "stop.fill")
                    Text(control.stopped ? "继续（允许 aiw 操作）" : "停止 aiw 操作").fontWeight(.bold)
                }
                .frame(maxWidth: .infinity, minHeight: 44)
            }
            .buttonStyle(.borderedProminent)
            .tint(control.stopped ? .green : .red)
            .controlSize(.large)

            Toggle("后台点击（不动鼠标）", isOn: Binding(get: { control.bgClicks }, set: { control.setBgClicks($0) }))
                .font(.callout)
            Text("aiw 点按钮、滚动时不移动你的鼠标；画画、拖动仍用真实鼠标。没反应时自动改用真实鼠标。").font(.caption2).foregroundColor(.secondary)
            // v4.0.58: three states; 自动 is the default (MacControl.skylightMode says why)
            Picker("SkyLight 后台路线", selection: Binding(get: { control.skylightMode }, set: { control.setSkylightMode($0) })) {
                Text("自动（Chrome / Electron）").tag("auto")
                Text("所有 App（实验）").tag("all")
                Text("关").tag("off")
            }
            .font(.callout)
            .disabled(!SkyLight.available)
            Text(SkyLight.available
                 ? "自动：Chrome 和 Electron 类 App（VS Code、Cursor、Slack、Obsidian、Discord…）用 SkyLight 后台点击、滚动，并可不切前台往里输字（默认）。所有 App：其他 App 也走这条路。用了系统私有接口，可随时关掉。密码管理器、终端和银行/支付类 App 不接受后台输入。"
                 : "这台 Mac 不支持 SkyLight（\(SkyLight.status)），后台点击走普通路线。")
                .font(.caption2).foregroundColor(.secondary)

            // v4.0.59 Chrome 直连（CDP，借鉴 OpenSkydive v0.1.39，MIT）
            DisclosureGroup(isExpanded: $cdpOpen) {
                VStack(alignment: .leading, spacing: 6) {
                    Toggle("使用 Chrome 直连（浏览器开了远程调试时）", isOn: Binding(get: { cdp.enabled }, set: { cdp.setEnabled($0) }))
                        .font(.callout)
                    Text("直连后，aiw 在 Chrome 网页里直接点到按钮、往输入框里输字、滚动，不动鼠标、不切前台，后台窗口和后台标签页也行，比坐标点击更准更快。"
                         + "没开或连不上时自动用上面的路线。银行/支付/证券网站、支付页面、密码管理器和浏览器的密码/支付设置页一律不操作，也不会往密码框、银行卡号框里输入。")
                        .font(.caption2).foregroundColor(.secondary).fixedSize(horizontal: false, vertical: true)
                    Text("开启方法（Chrome 144 及以上，只需一次）：① 在 Chrome 地址栏打开 chrome://inspect/#remote-debugging，"
                         + "打开「允许远程调试」(Allow remote debugging) 开关；② aiw 第一次连接时 Chrome 会弹窗问「允许远程调试吗？」，点「允许」。"
                         + "连接期间 Chrome 顶部可能提示“正受到自动测试软件的控制”，这是正常的；30 分钟不用会自动断开，下次再连时 Chrome 会再问一次。"
                         + "Edge、Brave 同理，把 chrome:// 换成 edge:// 或 brave://。")
                        .font(.caption2).fixedSize(horizontal: false, vertical: true)
                    ForEach(cdp.lines, id: \.self) { l in Text(l).font(.caption) }
                    if !cdp.note.isEmpty { Text(cdp.note).font(.caption2).foregroundColor(.secondary).fixedSize(horizontal: false, vertical: true) }
                    HStack {
                        Button("打开 Chrome 设置页") { cdp.openSetup("chrome") }.controlSize(.small)
                        Button("连接") {
                            cdp.note = "正在连接，请在浏览器弹窗里点「允许」…"
                            Task {
                                let r = await Cdp.shared.connectAll()
                                await MainActor.run { cdp.note = r.isEmpty ? "没有找到开了远程调试的浏览器（先按上面第 ① 步打开）" : r.joined(separator: "；") }
                            }
                        }
                        .controlSize(.small)
                        Button("断开") { Cdp.shared.disconnectAll(); cdp.note = "已断开" }.controlSize(.small)
                    }
                }
                .padding(.top, 4)
            } label: {
                Text("Chrome 直连（CDP）").font(.callout)
            }

            if bridge.running > 0 {
                Text("正在执行：\(bridge.lastCall)").font(.caption)
            } else if !bridge.lastCall.isEmpty {
                Text("最近：\(bridge.lastCall)").font(.caption).foregroundColor(.secondary)
            }

            Divider()
            Text("权限").font(.subheadline).bold()
            permRow("辅助功能（点击/输入/读控件）", MacControl.accessibilityOK) { MacControl.askAccessibility(); openPrivacy("Privacy_Accessibility") }
            permRow("屏幕录制（截屏/通话里看屏幕）", MacControl.screenOK) { MacControl.askScreen(); openPrivacy("Privacy_ScreenCapture") }
            permRow("麦克风（可选）", AVCaptureDevice.authorizationStatus(for: .audio) == .authorized) {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
            }
            Text("授权后如果仍显示 ✗，退出 aiw 再打开一次。").font(.caption2).foregroundColor(.secondary)

            Divider()
            HStack {
                Button("设置 / 配对…") { AiwMacMain.delegate.status.showSettings() }
                Button("重新连接") { bridge.restart() }
                Spacer()
                Button("退出") { NSApp.terminate(nil) }
            }
        }
        .padding(14)
        .frame(width: 320)
        .id(tick)
        .onAppear { tick += 1; cdp.refresh() }
    }

    private func toggleStop() {
        let on = !control.stopped
        control.setStopped(on)
        if on { bridge.cancelAll() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { bridge.sendStatus() }
    }

    private func permRow(_ title: String, _ ok: Bool, ask: @escaping () -> Void) -> some View {
        HStack {
            Image(systemName: ok ? "checkmark.circle.fill" : "xmark.circle").foregroundColor(ok ? .green : .orange)
            Text(title).font(.callout)
            Spacer()
            if !ok { Button("授权", action: ask).controlSize(.small) }
        }
    }

    private func openPrivacy(_ pane: String) {
        if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") { NSWorkspace.shared.open(u) }
    }
}

struct SettingsView: View {
    @EnvironmentObject var config: Config
    @ObservedObject private var bridge = Bridge.shared
    @State private var server = Config.shared.server
    @State private var token = Config.shared.token
    @State private var note = ""

    var body: some View {
        Form {
            Section {
                TextField("服务器地址（如 https://aiw.example.com）", text: $server)
                SecureField("API Token（和 iPhone App 用的同一个）", text: $token)
            } header: {
                Text("连接 aiw 服务器")
            } footer: {
                Text("也可以打开配对链接：aiw-mac://pair?server=…&token=…").font(.caption)
            }
            HStack {
                Button("保存并连接") {
                    config.save(server: server, token: token)
                    Bridge.shared.restart()
                    note = "已保存，正在连接…"
                }
                .keyboardShortcut(.defaultAction)
                // v4.0.63: the real state of the connection, not just "saving" (12-23 it said 正在连接 forever)
                Text(bridge.online ? "已连接" : (bridge.lastError.isEmpty ? note : "连不上：\(bridge.lastError)"))
                    .font(.caption).foregroundColor(bridge.online ? .green : (bridge.lastError.isEmpty ? .secondary : .red))
                    .lineLimit(3)
            }
            if !bridge.online && !bridge.lastError.isEmpty && Bridge.isLAN(config.server) {
                Text("连局域网地址时，macOS 要允许 aiw 访问本地网络：系统设置 › 隐私与安全性 › 本地网络 › 打开 aiw，然后再点「保存并连接」。")
                    .font(.caption).foregroundColor(.orange)
            }
            Text("设备 id：\(config.deviceId)").font(.caption).foregroundColor(.secondary)
        }
        .padding(20)
        .frame(width: 460)
    }
}
