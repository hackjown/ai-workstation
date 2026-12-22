import AppKit
import AVFoundation
import SwiftUI

/// v4.0.48 aiw for Mac: a menu-bar app that lets the aiw server (agent tasks targeting 「我的 Mac」 and voice calls with
/// 「通话中控制屏幕」) see and operate this Mac. Pair with the same server address + API token as the iPhone app.
@main
struct AiwMacApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject private var bridge = Bridge.shared
    @StateObject private var control = MacControl.shared
    @StateObject private var config = Config.shared

    var body: some Scene {
        MenuBarExtra {
            MenuPanel().environmentObject(bridge).environmentObject(control).environmentObject(config)
        } label: {
            Image(systemName: control.stopped ? "hand.raised.fill" : (bridge.online ? "cursorarrow.rays" : "cursorarrow.slash"))
        }
        .menuBarExtraStyle(.window)

        Window("aiw 设置", id: "settings") {
            SettingsView().environmentObject(config)
        }
        .windowResizability(.contentSize)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        Bridge.shared.start()
        // permissions can change while we run: re-announce them now and then (the server's settings page shows them)
        Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { _ in Bridge.shared.sendStatus() }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for u in urls where Config.shared.pair(u) {
            Bridge.shared.restart()
        }
    }
}

struct MenuPanel: View {
    @EnvironmentObject var bridge: Bridge
    @EnvironmentObject var control: MacControl
    @EnvironmentObject var config: Config
    @Environment(\.openWindow) private var openWindow
    @State private var tick = 0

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
                Button("设置 / 配对…") { openWindow(id: "settings"); NSApp.activate(ignoringOtherApps: true) }
                Button("重新连接") { bridge.restart() }
                Spacer()
                Button("退出") { NSApp.terminate(nil) }
            }
        }
        .padding(14)
        .frame(width: 320)
        .id(tick)
        .onAppear { tick += 1 }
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
                Text(note).font(.caption).foregroundColor(.secondary)
            }
            Text("设备 id：\(config.deviceId)").font(.caption).foregroundColor(.secondary)
        }
        .padding(20)
        .frame(width: 460)
    }
}
