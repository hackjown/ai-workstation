import Foundation
import Security
import SwiftUI
import UIKit

/// v4.0.22 可选自动解锁 for scheduled phone runs. Off by default. Ideas only, no code copied: Poki's Automatic Unlock
/// (https://github.com/JosssphZhou/poki, AGPL-3.0) and the never-retry rule of pinky's Unlocker / wda_power.go
/// (https://github.com/DIYgod/pinky, Apache-2.0, © its authors).
///
/// - The user turns it on in 设置 › 📱 手机自动化 / 例程 › 自动解锁与后台保活（也在 设置 › 设备能力、全面控制电话 页，和对话页右上角「＋」› 例程 › 📱 手机自动化） and types the lock-screen passcode there.
///   The passcode lives ONLY in this iPhone's Keychain (kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, not
///   synchronizable): never in UserDefaults, never sent to the server, never logged, never in 排查信息.
/// - The server only asks "unlock now" (device tool ui_unlock, no arguments carry a secret); the phone does the rest:
///   lock state (com.apple.springboard.lockstate) → wake → swipe up → read the lock screen's AX tree → go on only when the
///   passcode title (输入密码 / Enter Passcode) is there, all ten digit keys are there exactly once and entry has not
///   started (no 删除 / Delete key) → tap the digits at the keys' AX positions (IOHID injection) → check unlocked.
/// - Any doubt stops before a digit is typed. Digits typed and still locked = one wrong entry: auto-unlock pauses itself
///   until the user saves the passcode again (never a blind retry, so the phone is never pushed toward a lockout).
///   One attempt per request, and at most one per 2 minutes.
/// - After a reboot, before the first manual unlock, iOS does not release the Keychain item: reported as 需要首次解锁.
/// - Only 4- or 6-digit numeric passcodes (the keypad submits by itself); custom numeric / alphanumeric are refused.
enum AutoUnlockKeychain {
    static let service = "com.hackjown.aiworkstation.autounlock"
    static let account = "lockscreen-passcode"

    private static var base: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service, kSecAttrAccount as String: account,
         kSecAttrSynchronizable as String: kCFBooleanFalse as Any]
    }
    @discardableResult
    static func save(_ code: String) -> OSStatus {
        SecItemDelete(base as CFDictionary)
        var q = base
        q[kSecValueData as String] = Data(code.utf8)
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(q as CFDictionary, nil)
    }
    /// (passcode, status). errSecInteractionNotAllowed = the phone was not unlocked since it booted.
    static func load() -> (String?, OSStatus) {
        var q = base
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: AnyObject?
        let st = SecItemCopyMatching(q as CFDictionary, &out)
        guard st == errSecSuccess, let d = out as? Data else { return (nil, st) }
        return (String(data: d, encoding: .utf8), st)
    }
    /// is an item there (without reading the secret)?
    static func probe() -> OSStatus {
        var q = base
        q[kSecReturnAttributes as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: AnyObject?
        return SecItemCopyMatching(q as CFDictionary, &out)
    }
    static func remove() { SecItemDelete(base as CFDictionary) }
}

final class AutoUnlock: ObservableObject {
    static let shared = AutoUnlock()
    private let onKey = "aiw.autounlock.on"
    private let pausedKey = "aiw.autounlock.paused"
    private let lastKey = "aiw.autounlock.last_attempt"
    private var busy = false

    @Published var enabled: Bool { didSet { UserDefaults.standard.set(enabled, forKey: onKey); DeviceBridge.shared.refreshHello() } }
    /// set after a typed entry did not unlock: auto-unlock stays off until the passcode is saved again
    @Published var paused: String { didSet { UserDefaults.standard.set(paused, forKey: pausedKey) } }

    private init() {
        enabled = UserDefaults.standard.bool(forKey: onKey)
        paused = UserDefaults.standard.string(forKey: pausedKey) ?? ""
    }

    /// only 4 or 6 digits (the keypad submits those by itself)
    static func validate(_ code: String) -> String? {
        if code.isEmpty { return "请输入锁屏密码" }
        if !code.allSatisfy({ $0.isASCII && $0.isNumber }) { return "只支持数字密码：字母数字密码不支持自动解锁" }
        if code.count != 4 && code.count != 6 { return "只支持 4 位或 6 位数字密码（自定数字位数需要点「好」，不支持）" }
        return nil
    }

    /// save + turn on. Returns an error text, nil on success. The passcode is not kept anywhere else.
    func savePasscode(_ code: String) -> String? {
        if let e = Self.validate(code) { return e }
        let st = AutoUnlockKeychain.save(code)
        guard st == errSecSuccess else { return "保存到钥匙串失败（\(st)）" }
        paused = ""
        enabled = true
        AiwDiag.log("解锁", "已保存锁屏密码到本机钥匙串并开启自动解锁")
        return nil
    }
    func removePasscode() {
        AutoUnlockKeychain.remove()
        enabled = false; paused = ""
        AiwDiag.log("解锁", "已删除钥匙串里的密码，自动解锁关闭")
    }

    /// status code + text, no secret: off | no_passcode | needs_first_unlock | paused | unsupported | on
    var status: (code: String, text: String) {
        if !UIControl.shared.available { return ("unsupported", "自动解锁：不支持（需要巨魔安装）") }
        if !enabled { return ("off", "自动解锁：未开启") }
        let st = AutoUnlockKeychain.probe()
        if st == errSecInteractionNotAllowed { return ("needs_first_unlock", "自动解锁：需要首次解锁（重启后请先手动解锁一次）") }
        if st != errSecSuccess { return ("no_passcode", "自动解锁：未开启（没有保存密码）") }
        if !paused.isEmpty { return ("paused", "自动解锁：已暂停（\(paused)）") }
        return ("on", "自动解锁：已开启")
    }
    /// what the server sees (hello features / ui_lock_state): never the passcode
    var report: [String: Any] {
        let s = status
        return ["enabled": s.code == "on", "status": s.code, "text": s.text]
    }

    // MARK: the unlock itself
    private func fail(_ reason: String, _ text: String, typed: Bool = false) -> [String: Any] {
        AiwDiag.log("解锁", "失败：\(text)")
        return ["ok": false, "unlocked": false, "reason": reason, "error": text, "typed": typed]
    }

    private static let titles: Set<String> = ["输入密码", "輸入密碼", "Enter Passcode", "enter passcode"]
    private static let deleteLabels: Set<String> = ["删除", "刪除", "Delete", "delete"]

    /// the keypad's ten digit keys → centers, only when the screen is exactly what we expect
    private enum Pad { case ok([Character: CGPoint]); case notReady(String); case unsafe(String) }
    private func keypad(_ nodes: [(label: String, frame: CGRect)]) -> Pad {
        var title = false, deleteKey = false
        var keys: [Character: CGPoint] = [:]
        for n in nodes {
            let l = n.label.trimmingCharacters(in: .whitespaces)
            if Self.titles.contains(l) { title = true }
            if Self.deleteLabels.contains(l) { deleteKey = true }
            guard let c = l.first, c.isASCII, c.isNumber, n.frame.width > 10, n.frame.height > 10 else { continue }
            // "1", "2 ABC", "2, ABC" (the letters may follow); anything longer that is not a key is ignored
            let rest = l.dropFirst()
            guard rest.isEmpty || rest.first == " " || rest.first == "," else { continue }
            if keys[c] != nil { return .unsafe("数字键「\(c)」出现了不止一次") }
            keys[c] = CGPoint(x: n.frame.midX, y: n.frame.midY)
        }
        if !title { return .notReady("没有看到「输入密码」标题") }
        if keys.count != 10 { return .notReady("数字键不全（\(keys.count)/10）") }
        if deleteKey { return .unsafe("密码已经开始输入（有「删除」键），不再输入") }
        return .ok(keys)
    }

    /// One attempt. Called by the device bridge (tool ui_unlock) for a scheduled phone run.
    func attempt() async -> [String: Any] {
        guard !busy else { return fail("busy", "正在解锁中") }
        busy = true; defer { busy = false }
        guard UIControl.shared.available else { return fail("unsupported", "没有巨魔权限，不能自动解锁") }
        if PhoneLock.locked == false { return ["ok": true, "unlocked": true, "already": true] }
        let st = status
        switch st.code {
        case "on": break
        case "needs_first_unlock": return fail("needs_first_unlock", "手机重启后还没有手动解锁过，系统不允许读取密码：请先手动解锁一次")
        case "paused": return fail("paused", st.text)
        default: return fail(st.code, st.text)
        }
        let last = UserDefaults.standard.double(forKey: lastKey)
        if last > 0, Date().timeIntervalSince1970 - last < 120 { return fail("too_soon", "2 分钟内已经尝试过一次，不再重试") }
        guard PhoneLock.locked == true else { return fail("unknown_lock_state", "读不到锁屏状态，不尝试解锁") }

        // wake + swipe up to the keypad
        if PhoneLock.screenOn == false { await UIControl.shared.wakeKey() }
        KeepAlive.shared.touchScreenAwake(seconds: 120)
        try? await Task.sleep(nanoseconds: 800_000_000)
        var pad: Pad = .notReady("还没读屏")
        for i in 0..<5 {
            if PhoneLock.locked == false { AiwDiag.log("解锁", "已解锁（面容 / 无密码）"); return ["ok": true, "unlocked": true, "typed": false] }
            if let nodes = try? await UIControl.shared.lockScreenNodes() { pad = keypad(nodes) }
            if case .ok = pad { break }
            if case .unsafe = pad { break }
            if i == 0 || i == 2 {
                let s = await MainActor.run { UIScreen.main.bounds.size }
                let w = Double(s.width), h = Double(s.height)
                _ = try? await UIControl.shared.run("ui_swipe", ["x1": w / 2, "y1": h - 4, "x2": w / 2, "y2": h * 0.3,
                                                                 "duration_ms": 250, "verify": false])
            }
            try? await Task.sleep(nanoseconds: 900_000_000)
        }
        let keys: [Character: CGPoint]
        switch pad {
        case .ok(let k): keys = k
        case .notReady(let why): return fail("keypad_not_found", "没找到密码键盘：\(why)，没有输入任何数字")
        case .unsafe(let why): return fail("unsafe", "界面和预期不一致：\(why)，没有输入任何数字")
        }
        guard PhoneLock.locked == true else { return ["ok": true, "unlocked": PhoneLock.locked == false, "typed": false] }

        // the secret is read only now, used once, and never leaves this function
        let (code, kst) = AutoUnlockKeychain.load()
        if kst == errSecInteractionNotAllowed { return fail("needs_first_unlock", "手机重启后还没有手动解锁过，系统不允许读取密码：请先手动解锁一次") }
        guard let pass = code, Self.validate(pass) == nil else { return fail("no_passcode", "钥匙串里没有可用的密码，请在 App 里重新保存") }
        let pts = pass.compactMap { keys[$0] }
        guard pts.count == pass.count else { return fail("unsafe", "数字键位置不全，没有输入任何数字") }
        UserDefaults.standard.set(Date().timeIntervalSince1970, forKey: lastKey)
        AiwDiag.log("解锁", "密码键盘就绪，开始输入")
        do { try await UIControl.shared.rawTaps(pts) }
        catch { await MainActor.run { self.paused = "输入过程中出错，为防止锁定已暂停" }; return fail("tap_error", "输入时出错：\(error.localizedDescription)；已暂停自动解锁", typed: true) }

        for _ in 0..<12 {   // ≤ 3.6 s
            try? await Task.sleep(nanoseconds: 300_000_000)
            if PhoneLock.locked == false {
                AiwDiag.log("解锁", "已解锁")
                return ["ok": true, "unlocked": true, "typed": true]
            }
        }
        // still locked after one full entry: wrong passcode or a missed key. Never type again by ourselves.
        await MainActor.run { self.paused = "上次输入后仍是锁屏（密码可能已修改），为防止手机被锁定已暂停，请重新保存密码" }
        return fail("still_locked", "输入密码后手机仍是锁屏：自动解锁已暂停（不会再试），请在 App 里重新保存密码", typed: true)
    }
}

// MARK: - 设置 UI

struct AutoUnlockSettingsView: View {
    @ObservedObject var au = AutoUnlock.shared
    @State private var code = ""
    @State private var msg = ""
    @State private var tick = 0
    @State private var locFallback = LocationKeepAlive.shared.enabled
    @State private var diag: PhoneDiagSheet.Content?

    var body: some View {
        Form {
            Section(header: Text("自动解锁（定时手机任务）").textCase(nil),
                    footer: Text("到点执行手机自动化时，如果手机锁着，aiw 会在这台手机上自动输入锁屏密码。密码只保存在本机钥匙串（仅此设备、首次解锁后可用），不会同步到 iCloud，不会发给服务器，也不会写进排查信息。只支持 4 位或 6 位数字密码。界面不确定时不输入；输入一次仍未解锁会自动暂停，绝不反复尝试。手机重启后要先手动解锁一次。")) {
                HStack { Text(au.status.text).id(tick); Spacer() }
                Toggle("开启自动解锁", isOn: Binding(get: { au.enabled }, set: { on in
                    if on && AutoUnlockKeychain.probe() != errSecSuccess && AutoUnlockKeychain.probe() != errSecInteractionNotAllowed {
                        msg = "先在下面输入并保存锁屏密码"
                    } else { au.enabled = on; msg = "" }
                    tick += 1
                }))
                SecureField("锁屏密码（4 或 6 位数字）", text: $code)
                    .keyboardType(.numberPad).textContentType(.oneTimeCode)
                Button("保存密码并开启") {
                    msg = au.savePasscode(code) ?? "已保存到本机钥匙串，自动解锁已开启"
                    code = ""; tick += 1
                }
                .disabled(code.isEmpty)
                if !msg.isEmpty { Text(msg).font(.caption).foregroundStyle(.secondary) }
                if AutoUnlockKeychain.probe() == errSecSuccess {
                    Button("删除已保存的密码", role: .destructive) { au.removePasscode(); msg = "已删除"; tick += 1 }
                }
            }
            Section(header: Text("后台保活").textCase(nil),
                    footer: Text("静音音频保活被来电等打断时，临时用低精度定位让 aiw 留在后台，音频恢复后立即关闭定位。需要定位权限（建议「始终」）；没有权限就跳过，不影响其他功能。")) {
                Toggle("音频被打断时用定位保活", isOn: $locFallback)
                    .onChange(of: locFallback) { v in LocationKeepAlive.shared.enabled = v; tick += 1 }
                Text(LocationKeepAlive.shared.statusText).font(.caption).foregroundStyle(.secondary).id(tick)
                if LocationKeepAlive.shared.authorization != .authorizedAlways {
                    Button("允许定位（保活兜底）") { LocationKeepAlive.shared.requestPermission(); DispatchQueue.main.asyncAfter(deadline: .now() + 1) { tick += 1 } }
                }
            }
            Section(header: Text("自检 / 排查信息").textCase(nil)) {
                Button("自检") { diag = PhoneDiagSheet.Content(title: "自动解锁与保活 自检", text: Self.selfCheck()) }
            }
        }
        .navigationTitle("自动解锁与后台保活")
        .onAppear { tick += 1 }
        .sheet(item: $diag) { PhoneDiagSheet(content: $0) }
    }

    /// no secret in here: status codes, permission states and the AiwDiag lines only
    static func selfCheck() -> String {
        var out = ["【自动解锁与后台保活 自检】"]
        let info = Bundle.main.infoDictionary ?? [:]
        out.append("App \(info["CFBundleShortVersionString"] ?? "?") (\(info["CFBundleVersion"] ?? "?")) · iOS \(UIDevice.current.systemVersion)")
        out.append(AutoUnlock.shared.status.text)
        let p = AutoUnlockKeychain.probe()
        out.append("钥匙串：\(p == errSecSuccess ? "已保存" : p == errSecItemNotFound ? "未保存" : p == errSecInteractionNotAllowed ? "重启后未解锁，暂不可读" : "状态 \(p)")")
        out.append("巨魔权限：\(UIControl.shared.available ? "有" : "无") · 锁屏状态：\(PhoneLock.locked.map { $0 ? "锁定" : "未锁定" } ?? "未知")")
        out.append("音频保活：\(KeepAlive.shared.running ? "运行中" : "未运行") · \(LocationKeepAlive.shared.statusText)")
        let modes = (info["UIBackgroundModes"] as? [String]) ?? []
        out.append("后台模式：\(modes.joined(separator: ", "))")
        out.append("")
        out.append("—— 最近记录 ——")
        out += AiwDiag.lines(last: 60)
        return out.joined(separator: "\n")
    }
}
