import SwiftUI
import UIKit
import UserNotifications

// v4.0.28 Siri 唤醒球球（只保留这一种唤醒）：锁屏/任意界面喊「嘿 Siri，叫球球」→ 快捷指令「获取 URL 内容」打
// /api/devices/wake_call → 服务端经设备桥下发 ui_wake_call → 本机（可选）巨魔亮屏 + AutoUnlock 自动解锁 → 拉起 Aiw →
// 直接进入球球语音/视频通话。App Intent（StartVoiceCallIntent，AppIntents.swift）也能拉起语音通话。
// 不常驻麦克风、不做本地唤醒词/VAD/声纹：识别和本人校验全交给 Siri。
//
// 旧版的离线语音唤醒引擎（本地唤醒词、VAD、vDSP MFCC 声纹、3 遍录制）已整体删除；启动时
// purgeLegacyWakeSettings() 清掉它留下的 UserDefaults 键与 [唤醒] 排查日志，只把 Siri 的两项设置迁到新键。

final class SiriWake: ObservableObject {
    static let shared = SiriWake()

    private enum Keys {
        static let autoUnlock = "aiw.siri.auto_unlock"
        static let video = "aiw.siri.video"
    }

    /// 旧版离线语音唤醒的全部键（启动时删除）
    static let legacyWakeKeys = [
        "aiw.wake.enabled", "aiw.wake.phrases", "aiw.wake.only_charging", "aiw.wake.sensitivity", "aiw.wake.chime",
        "aiw.wake.video", "aiw.wake.auto_unlock", "aiw.wake.siri_auto_unlock", "aiw.wake.voiceprint_only",
        "aiw.wake.voiceprint_strict", "aiw.wake.voiceprint_v1",
    ]

    /// 锁屏时 Siri 唤醒是否自动解锁（需要「自动解锁」已保存本机密码）
    @Published var autoUnlock: Bool {
        didSet { UserDefaults.standard.set(autoUnlock, forKey: Keys.autoUnlock) }
    }
    /// 唤醒后进入视频通话（默认语音）
    @Published var openVideo: Bool {
        didSet { UserDefaults.standard.set(openVideo, forKey: Keys.video) }
    }

    private init() {
        Self.purgeLegacyWakeSettings()
        let d = UserDefaults.standard
        autoUnlock = d.object(forKey: Keys.autoUnlock) as? Bool ?? true
        openVideo = d.bool(forKey: Keys.video)
    }

    /// 删除旧离线语音唤醒的设置、声纹模板和 [唤醒] 排查日志；Siri 两项设置先迁到新键
    static func purgeLegacyWakeSettings() {
        let d = UserDefaults.standard
        if d.object(forKey: Keys.autoUnlock) == nil, let v = d.object(forKey: "aiw.wake.siri_auto_unlock") as? Bool {
            d.set(v, forKey: Keys.autoUnlock)
        }
        if d.object(forKey: Keys.video) == nil, let v = d.object(forKey: "aiw.wake.video") as? Bool {
            d.set(v, forKey: Keys.video)
        }
        for k in legacyWakeKeys { d.removeObject(forKey: k) }
        AiwDiag.removeArea("唤醒")
    }

    /// ready-to-paste URL for iOS Shortcuts 「获取 URL 内容」(runs on a locked iPhone via "嘿 Siri，叫球球" without an unlock prompt)
    func shortcutURL(video: Bool = false) -> String {
        let base = API.shared.server.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard !base.isEmpty, var comp = URLComponents(string: base + "/api/devices/wake_call") else { return "" }
        var q: [URLQueryItem] = []
        if !API.shared.token.isEmpty { q.append(URLQueryItem(name: "token", value: API.shared.token)) }
        let did = DeviceBridge.shared.deviceId
        if !did.isEmpty { q.append(URLQueryItem(name: "device_id", value: did)) }
        if video { q.append(URLQueryItem(name: "video", value: "1")) }
        comp.queryItems = q
        return comp.url?.absoluteString ?? ""
    }

    /// invoked by DeviceBridge ("ui_wake_call") when the user says "嘿 Siri，叫球球" via Shortcuts.
    /// Waits briefly for Siri's overlay & audio session to dismiss, optionally runs AutoUnlock on a locked phone,
    /// brings Aiw to the foreground via TrollStore, and jumps straight into 球球 voice/video call.
    func handleRemoteWakeCall(_ args: [String: Any]) async -> [String: Any] {
        let wantVideo = (args["video"] as? Bool) ?? openVideo
        let reqUnlock = (args["unlock"] as? Bool) ?? true
        let rawDelay = (args["delay"] as? Double) ?? 1.8
        let delay = max(0.0, min(6.0, rawDelay))
        let allowUnlock = await MainActor.run { self.autoUnlock }

        KeepAlive.shared.holdBackground(35)
        KeepAlive.shared.touchScreenAwake(seconds: 120)
        AiwDiag.log("Siri", "收到 Siri 唤醒请求（视频：\(wantVideo ? "是" : "否")，锁屏自动解锁：\(allowUnlock && reqUnlock ? "开" : "关")）")

        let wasLocked = (PhoneLock.locked == true)
        // Wait for Siri's banner / audio session to clear before reading SpringBoard or opening the mic
        let waitSec = wasLocked ? delay : min(delay, 0.8)
        if waitSec > 0.05 {
            try? await Task.sleep(nanoseconds: UInt64(waitSec * 1_000_000_000))
        }

        // 1. If locked and Siri auto-unlock is enabled + AutoUnlock ready, wake & unlock safely via the local Keychain
        var unlockNote = "already_unlocked"
        if UIControl.shared.available && PhoneLock.locked == true {
            if PhoneLock.screenOn == false {
                await UIControl.shared.wakeKey()
                try? await Task.sleep(nanoseconds: 450_000_000)
            }
            if reqUnlock && allowUnlock && AutoUnlock.shared.enabled && AutoUnlock.shared.status.code == "on" {
                let res = await AutoUnlock.shared.attempt()
                let ok = (res["unlocked"] as? Bool) == true
                unlockNote = ok ? "unlocked" : ((res["reason"] as? String) ?? "failed")
                AiwDiag.log("Siri", "Siri 唤醒自动解锁结果：\(ok ? "成功" : (res["error"] as? String ?? unlockNote))")
                if ok {
                    try? await Task.sleep(nanoseconds: 350_000_000)
                }
            } else {
                unlockNote = allowUnlock ? "autounlock_not_ready" : "disabled"
                AiwDiag.log("Siri", "手机处于锁屏，跳过自动解锁（\(unlockNote)）")
            }
        }

        // 2. Bring Aiw to the foreground from Lock/Home/any other app via the TrollStore launcher
        let inBg = await MainActor.run { UIApplication.shared.applicationState != .active }
        if inBg && UIControl.shared.available && PhoneLock.locked != true {
            let bid = Bundle.main.bundleIdentifier ?? "com.hackjown.aiworkstation"
            _ = try? await UIControl.shared.run("ui_open_app", ["bundle_id": bid, "verify": false])
            try? await Task.sleep(nanoseconds: 350_000_000)
        }

        // 3. Present CallView (or bring the existing call back on screen)
        let activeCall = await MainActor.run { CallEngine.current != nil && CallEngine.current?.ended == false }
        await MainActor.run {
            ExternalAudioGuard.shared.noteInterruptionEnded()
            if !activeCall {
                DeepLinks.shared.pending = .call(video: wantVideo)
                if UIApplication.shared.applicationState == .active {
                    NotificationCenter.default.post(name: .aiwOpenCall, object: nil, userInfo: ["video": wantVideo])
                } else {
                    let c = UNMutableNotificationContent()
                    c.title = "球球已唤醒"
                    c.body = "点此立即进入\(wantVideo ? "视频" : "语音")通话"
                    c.sound = .default
                    c.userInfo = ["deep": wantVideo ? "video" : "call"]
                    UNUserNotificationCenter.current().add(
                        UNNotificationRequest(identifier: "aiw.siri.wake.\(Int(Date().timeIntervalSince1970))", content: c, trigger: nil)
                    )
                }
            }
        }
        return ["ok": true, "unlocked": PhoneLock.locked == false, "unlock": unlockNote, "video": wantVideo]
    }
}

// MARK: - Settings UI

struct SiriWakeSettingsView: View {
    @ObservedObject private var siri = SiriWake.shared
    @ObservedObject private var unlock = AutoUnlock.shared
    @State private var copiedHint = ""

    var body: some View {
        Form {
            Section(header: Text("Siri 锁屏唤醒球球"),
                    footer: Text("利用苹果原生「嘿 Siri」识别与本人声音校验，Aiw 不常驻麦克风（不额外耗电、不显示橙点、不与微信冲突）。\n配置步骤：\n1. 确认已开启「控制 iPhone 界面」与「自动解锁」并保存本机密码。\n2. 点下方复制地址，打开系统「快捷指令」新建名为「叫球球」的快捷指令，只添加 1 个操作「获取 URL 内容」并粘贴该地址。\n3. 锁屏时直接喊「嘿 Siri，叫球球」，iOS 不会提示先解锁，Aiw 收到后自动亮屏解锁并进入语音通话。\n也可以在快捷指令里直接用 Aiw 的「和 Aiw 语音通话」动作（需手机已解锁）。")) {
                Toggle(isOn: $siri.autoUnlock) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Siri 唤醒时自动解锁手机")
                        Text(unlock.enabled && unlock.status.code == "on"
                             ? "自动解锁已就绪 · 可锁屏直接进通话"
                             : "需先在「手机自动化 › 自动解锁」保存密码").font(.caption).foregroundColor(.secondary)
                    }
                }
                .tint(amber)
                Picker("唤醒后进入", selection: $siri.openVideo) {
                    Text("语音通话").tag(false)
                    Text("视频通话").tag(true)
                }
                Button {
                    let u = siri.shortcutURL(video: siri.openVideo)
                    if !u.isEmpty {
                        UIPasteboard.general.string = u
                        copiedHint = "已复制（含本机 Token，请仅粘贴到本机快捷指令）"
                    } else {
                        copiedHint = "请先连接 Aiw 服务器"
                    }
                } label: {
                    Label("复制 Siri 快捷指令地址（\(siri.openVideo ? "视频" : "语音")）", systemImage: "doc.on.doc")
                }
                if !copiedHint.isEmpty {
                    Text(copiedHint).font(.caption).foregroundColor(.secondary)
                }
            }
        }
        .navigationTitle("Siri 唤醒球球")
        .navigationBarTitleDisplayMode(.inline)
    }
}
