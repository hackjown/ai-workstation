import SwiftUI
import Combine
import UserNotifications
import AVFoundation

@main
struct AiwApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate   // orientation: OrientationLock (DesktopView.swift)
    @StateObject private var api = API.shared
    @StateObject private var hub = Hub.shared
    @AppStorage("appearance") private var appearance = "system"
    @AppStorage(HighRefresh.key) private var force120 = false   // v4.0.20 强制 120Hz (HighRefresh.swift)
    @Environment(\.scenePhase) private var phase
    init() {
        // v4.0.80: attach touch-sender monitor on .commonModes before the first tap (e.g. tapping Call)
        if UIControl.shared.available { _ = UIControl.shared }
    }
    var body: some Scene {
        WindowGroup {
            Group {
                if api.configured { RootView() } else { ConnectView() }
            }
            .environmentObject(api).environmentObject(hub)
            .tint(amber)
            .preferredColorScheme(appearance == "light" ? .light : appearance == "dark" ? .dark : nil)
            .onAppear {
                UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
                UNUserNotificationCenter.current().delegate = NotifyDelegate.shared
                // v4.0.48: a background relaunch starts these one by one from AppDelegate (15 s apart, memory logged);
                // starting them here too made that staggered self-check meaningless
                let bgRelaunch = UIApplication.shared.applicationState == .background && KeepAlive.shared.wanted
                if !bgRelaunch {
                    if api.configured { hub.start(); DeviceBridge.shared.start() }
                    WxBackup.shared.boot()        // v4.0.94 微信备份: power / Wi‑Fi events only while it is on
                    CallRecorder.shared.boot()   // v4.0.24 通话录音转文字 (off unless turned on in 设置 › 📱 手机自动化 / 例程)
                }
                _ = SiriWake.shared            // v4.0.28: also purges the removed offline voice wake's settings
                if !bgRelaunch { _ = ExternalAudioGuard.shared }
                HighRefresh.shared.update(enabled: force120, foreground: phase != .background)
            }
            .onChange(of: force120) { v in HighRefresh.shared.update(enabled: v, foreground: phase != .background) }
            .onChange(of: api.token) { _ in
                api.configured ? hub.start() : hub.stop()
                api.configured ? DeviceBridge.shared.restart() : DeviceBridge.shared.stop()   // v3.9.27 device bridge
            }
            // 微信「用其他应用打开」/ Open In delivers a file URL; the share extension opens aiw://import (Import.swift)
            // 3.8: aiw://task|takeover|monitor|chat… are push deep links (DeepLink.swift), the rest imports
            .onOpenURL { u in if !DeepLinks.shared.handle(u) { ImportCenter.shared.handle(u) } }
            .onChange(of: phase) { p in
                if p == .active {
                    let ses = AVAudioSession.sharedInstance()
                    if !ExternalAudioGuard.shared.hasActiveSystemCall && !ses.secondaryAudioShouldBeSilencedHint && !ses.isOtherAudioPlaying {
                        ExternalAudioGuard.shared.noteInterruptionEnded()
                    }
                    ImportCenter.shared.collectShared()
                    if api.configured {
                        hub.setBackground(false)
                        hub.ensureConnected()
                        DeviceBridge.shared.enterForeground()
                    }
                }   // v3.9.28: at once
                // v3.9.27: iOS drops the socket anyway; calls queue on the server. v4.0.7: unless 控制 iPhone 界面 keeps it alive
                if p == .background {
                    hub.setBackground(true)
                    DeviceBridge.shared.enterBackground()
                }
                HighRefresh.shared.update(enabled: force120, foreground: p == .active)   // invalidated in the background
                if p != .inactive { ExitDiagnosis.snapshot(p == .active ? "回到前台" : "退到后台") }   // v4.0.40
                // v4.0.94 微信备份 rides on this existing transition (no wake of its own): runs only when charging + Wi‑Fi
                if p == .background { WxBackup.shared.opportunity("退到后台") }
            }
        }
    }
}

final class NotifyDelegate: NSObject, UNUserNotificationCenterDelegate {
    static let shared = NotifyDelegate()
    func userNotificationCenter(_ c: UNUserNotificationCenter, willPresent n: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .sound])
    }
    /// 3.8: tapping a local notification opens its item (userInfo "deep", the same path as the push's aiw:// link)
    func userNotificationCenter(_ c: UNUserNotificationCenter, didReceive r: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        if let p = r.notification.request.content.userInfo["deep"] as? String, let u = deepURL(p) { DeepLinks.shared.handle(u) }
        done()
    }
}

/// The console-wide stream (/ws/events?client=ios): task status changes + native Aiw direct push notifications
/// (supports offline catch-up via `after`, timeSensitive interruption, thread grouping, and lock-screen bundled voice sounds).
final class Hub: ObservableObject {
    static let shared = Hub()
    @Published var tick = 0
    @Published var lastEvent: JSON = [:]
    @Published var connected = false
    @Published var directSound: String = UserDefaults.standard.string(forKey: "aiw.push.sound") ?? "voice" {
        didSet { UserDefaults.standard.set(directSound, forKey: "aiw.push.sound") }
    }
    /// Every event, one by one (onChange(of: tick) can coalesce a burst; the chat must not miss a message)
    let events = PassthroughSubject<JSON, Never>()
    private var sock: Socket?
    private let tsKey = "aiw.push.lastTs"
    private let seenKey = "aiw.push.seenIds"

    private var lastNotifTs: Double {
        get {
            let v = UserDefaults.standard.double(forKey: tsKey)
            if v > 0 { return v }
            let now = Date().timeIntervalSince1970
            UserDefaults.standard.set(now, forKey: tsKey)
            return now
        }
        set {
            if newValue > UserDefaults.standard.double(forKey: tsKey) {
                UserDefaults.standard.set(newValue, forKey: tsKey)
            }
        }
    }

    private func isSeenOrMark(_ id: String) -> Bool {
        guard !id.isEmpty else { return false }
        var arr = UserDefaults.standard.stringArray(forKey: seenKey) ?? []
        if arr.contains(id) { return true }
        arr.append(id)
        if arr.count > 120 { arr = Array(arr.suffix(120)) }
        UserDefaults.standard.set(arr, forKey: seenKey)
        return false
    }

    private func eventsURL() -> URL? {
        let after = String(format: "%.3f", lastNotifTs)
        return API.shared.wsURL("/ws/events?client=ios&after=\(after)")
    }

    func start() {
        stop()
        guard API.shared.configured else { return }
        _ = lastNotifTs   // seed watermark on first run so ancient history is not replayed
        let s = Socket(urlProvider: { [weak self] in self?.eventsURL() })
        s.onStateChange = { [weak self] up in
            self?.connected = up
        }
        s.onMessage = { [weak self] m in
            guard let self = self else { return }
            self.lastEvent = m
            self.tick += 1
            self.events.send(m)
            if m.s("kind") == "notification" {
                self.deliverLocalNotification(m.o("notification"))
            }
        }
        s.start(); sock = s
    }

    func setBackground(_ bg: Bool) {
        sock?.setBackground(bg)
    }

    func ensureConnected() {
        guard API.shared.configured else { return }
        if sock == nil {
            start()
        } else {
            sock?.reconnectIfNeeded()
        }
    }

    func stop() {
        sock?.stop()
        sock = nil
        connected = false
    }

    private func deliverLocalNotification(_ n: JSON) {
        let nid = n.s("id").isEmpty ? UUID().uuidString : n.s("id")
        if isSeenOrMark(nid) { return }
        let ts = n.d("created_at")
        if ts > 0 { lastNotifTs = ts } else { lastNotifTs = Date().timeIntervalSince1970 }

        let c = UNMutableNotificationContent()
        c.title = n.s("title").isEmpty ? "Aiw" : n.s("title")
        c.body = n.s("body")
        let grp = n.s("group")
        if !grp.isEmpty { c.threadIdentifier = grp }
        let lvl = n.s("level").lowercased()
        if lvl == "timesensitive" || lvl == "critical" {
            c.interruptionLevel = .timeSensitive
        }
        let sndMode = directSound
        if sndMode == "off" {
            c.sound = nil
        } else if sndMode == "voice" {
            let snd = n.s("sound")
            if !snd.isEmpty && Bundle.main.path(forResource: snd, ofType: "caf") != nil {
                c.sound = UNNotificationSound(named: UNNotificationSoundName("\(snd).caf"))
            } else {
                c.sound = .default
            }
        } else {
            c.sound = .default
        }
        if !n.s("deep").isEmpty { c.userInfo = ["deep": n.s("deep")] }
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: nid, content: c, trigger: nil))
    }
}

struct ConnectView: View {
    @EnvironmentObject var api: API
    @State private var server = API.shared.server
    @State private var token = ""
    @State private var busy = false
    @State private var err = ""
    var body: some View {
        NavigationStack {
            Form {
                Section {
                    HStack(spacing: 14) {
                        Image(systemName: "face.smiling").font(.system(size: 30, weight: .semibold)).foregroundColor(.white)
                            .frame(width: 56, height: 56).background(amber).clipShape(RoundedRectangle(cornerRadius: 14))
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Aiw").font(.title2.bold())
                            Text("连接你的 AI 工作站").font(.subheadline).foregroundColor(.secondary)
                        }
                    }.padding(.vertical, 6)
                }
                Section(header: Text("服务器"), footer: Text("例如 http://192.168.50.188:18000")) {
                    TextField("地址", text: $server).keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField("Admin Token", text: $token)
                }
                if !err.isEmpty { Section { Text(err).foregroundColor(.red) } }
                Section {
                    Button { Task { await connect() } } label: {
                        HStack { Spacer(); if busy { ProgressView() } else { Text("连接").bold() }; Spacer() }
                    }.disabled(server.isEmpty || token.isEmpty || busy)
                }
            }.navigationTitle("登录")
        }
    }
    func connect() async {
        busy = true; err = ""
        let old = (api.server, api.token)
        api.save(server: server, token: token)
        do { _ = try await api.list("/api/threads") } catch {
            err = error.localizedDescription; api.save(server: old.0, token: old.1)
        }
        busy = false
    }
}
