import Foundation
import LocalAuthentication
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
    private func fail(_ reason: String, _ text: String, typed: Bool = false, diag: UnlockDiag? = nil) -> [String: Any] {
        // v4.0.23: the diagnostic summary (no passcode, no coordinates) goes with the failure text and into AiwDiag
        let full = diag.map { "\(text)。诊断：\($0.summary)" } ?? text
        AiwDiag.log("解锁", "失败：\(full)")
        var out: [String: Any] = ["ok": false, "unlocked": false, "reason": reason, "error": full, "typed": typed]
        if let d = diag { out["diag"] = d.summary }
        return out
    }

    /// examples of the passcode screen's title (iOS 17 zh / en, Touch ID / Face ID). v4.0.23: a title only has to
    /// CONTAIN 密码 / 密碼 / Passcode (titleWords), e.g. 「触控 ID 或输入密码」「面容 ID 或输入密码」「Touch ID or Enter Passcode」.
    private static let titles: Set<String> = ["输入密码", "輸入密碼", "Enter Passcode", "enter passcode",
                                              "触控 ID 或输入密码", "面容 ID 或输入密码", "Touch ID or Enter Passcode",
                                              "Face ID or Enter Passcode"]
    static let titleWords = ["密码", "密碼", "passcode"]
    private static let deleteLabels: Set<String> = ["删除", "刪除", "Delete", "delete"]
    static let emergencyWords = ["紧急", "緊急", "emergency", "sos"]
    static let cancelLabels: Set<String> = ["取消", "cancel"]
    /// Control Center (opened by a bottom swipe on a Home-button phone) / Wallet over the lock screen. Never tapped:
    /// only recognised and closed with the Home button. ≥ 3 distinct hits = Control Center.
    static let controlCenterWords = ["飞行模式", "airplane mode", "蜂窝数据", "蜂窝网络", "cellular", "无线局域网", "蓝牙", "bluetooth",
                                     "屏幕镜像", "screen mirroring", "手电筒", "flashlight", "竖排方向锁定", "方向锁定",
                                     "orientation lock", "专注模式", "focus", "亮度", "brightness", "计算器", "calculator",
                                     "控制中心", "control center", "低电量模式", "low power mode", "隔空投送", "airdrop"]
    static let walletLabels: Set<String> = ["wallet", "钱包", "錢包", "apple pay"]

    /// what one look at the lock screen found. Labels are not secrets; frames stay here (never logged)
    struct PadScan {
        var keys: [Character: CGRect] = [:]
        var duplicate: Character?
        var title = false, emergency = false, cancel = false, deleteKey = false
        var ccHits = 0, wallet = false
        var others: [String] = []      // non-key labels in screen order (for the diagnostics)
        var overlay: Bool { (ccHits >= 3 || wallet) && keys.isEmpty }
    }
    /// a passcode key's label: "1", "2 ABC", "2, ABC", "2，ABC" (the letters may follow), "0", "0 +"
    static func keyDigit(_ label: String) -> Character? {
        let l = label.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let c = l.first, c.isASCII, c.isNumber else { return nil }
        let rest = l.dropFirst()
        if rest.isEmpty { return c }
        guard let f = rest.first, f == " " || f == "," || f == "，" else { return nil }
        let letters = rest.drop(while: { $0 == " " || $0 == "," || $0 == "，" })
        guard letters.count <= 5, letters.allSatisfy({ ($0.isASCII && $0.isLetter) || $0 == "+" }) else { return nil }
        return c
    }
    static func scan(_ nodes: [(label: String, frame: CGRect)]) -> PadScan {
        var s = PadScan()
        var ccSeen = Set<String>()
        for n in nodes {
            let l = n.label.trimmingCharacters(in: .whitespacesAndNewlines)
            if l.isEmpty { continue }
            let low = l.lowercased()
            if let c = keyDigit(l), n.frame.width > 20, n.frame.height > 20,
               n.frame.width / max(n.frame.height, 1) < 1.8, n.frame.height / max(n.frame.width, 1) < 1.8 {
                if s.keys[c] != nil { s.duplicate = c } else { s.keys[c] = n.frame }
                continue
            }
            if titles.contains(l) || (l.count <= 40 && titleWords.contains(where: { low.contains($0) })) { s.title = true }
            if deleteLabels.contains(l) { s.deleteKey = true }
            if l.count <= 12 && emergencyWords.contains(where: { low.contains($0) }) { s.emergency = true }
            if cancelLabels.contains(low) { s.cancel = true }
            if walletLabels.contains(low) { s.wallet = true }
            for w in controlCenterWords where low.contains(w) { ccSeen.insert(w) }
            s.others.append(l)
        }
        s.ccHits = ccSeen.count
        return s
    }
    /// v4.0.23: the ten keys must sit like the passcode keypad: 3 columns (1 4 7 / 2 5 8 0 / 3 6 9) and 4 rows
    /// (1 2 3 / 4 5 6 / 7 8 9 / 0), each row below the last, 0 straight under 8. nil = OK, else why not.
    static func gridProblem(_ k: [Character: CGRect]) -> String? {
        let need: [Character] = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"]
        guard need.allSatisfy({ k[$0] != nil }) else { return "数字键不全" }
        func c(_ d: Character) -> CGPoint { CGPoint(x: k[d]!.midX, y: k[d]!.midY) }
        let w = need.map { k[$0]!.width }.reduce(0, +) / 10, h = need.map { k[$0]!.height }.reduce(0, +) / 10
        let tx = max(8, w * 0.3), ty = max(8, h * 0.3)
        let cols: [[Character]] = [["1", "4", "7"], ["2", "5", "8", "0"], ["3", "6", "9"]]
        let rows: [[Character]] = [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"], ["0"]]
        for col in cols { for d in col.dropFirst() where abs(c(d).x - c(col[0]).x) > tx { return "列没有对齐" } }
        for row in rows { for d in row.dropFirst() where abs(c(d).y - c(row[0]).y) > ty { return "行没有对齐" } }
        for i in 1..<rows.count where c(rows[i][0]).y - c(rows[i - 1][0]).y < h * 0.6 { return "行的上下顺序不对" }
        for i in 1..<3 where c(rows[0][i]).x - c(rows[0][i - 1]).x < w * 0.6 { return "列的左右顺序不对" }
        if abs(c("0").x - c("8").x) > tx || c("0").y <= c("8").y { return "0 不在 8 的正下方" }
        return nil
    }

    /// the keypad's ten digit keys → centers, only when the screen is exactly what we expect
    private enum Pad { case ok([Character: CGPoint]); case notReady(String); case unsafe(String) }
    private func keypad(_ s: PadScan) -> Pad {
        if let d = s.duplicate { return .unsafe("数字键「\(d)」出现了不止一次") }
        let keys = s.keys
        if keys.count != 10 {
            if s.overlay { return .notReady("看到的是控制中心 / 钱包，不是密码键盘") }
            return .notReady(s.title ? "看到了密码标题，但数字键不全（\(keys.count)/10）" : "没有看到密码标题，数字键 \(keys.count)/10")
        }
        if s.deleteKey { return .unsafe("密码已经开始输入（有「删除」键），不再输入") }
        if let g = Self.gridProblem(keys) { return .unsafe("10 个数字键的位置不像密码键盘（\(g)）") }
        // ready = the title (contains 密码 / Passcode), or the keypad's own 紧急 / 取消 key next to a proper 3x4 grid
        guard s.title || s.emergency || s.cancel else { return .notReady("有 10 个数字键，但既没有密码标题也没有「紧急」/「取消」键") }
        return .ok(keys.mapValues { CGPoint(x: $0.midX, y: $0.midY) })
    }

    /// v4.0.23 unlock-fix: wake the screen, bring up the passcode keypad the way this iPhone does it, read SpringBoard.
    /// Home-button (Touch ID) iPhone: press Home - a bottom swipe there opens Control Center. Face ID iPhone: swipe up.
    /// Control Center / Wallet over the lock screen is recognised and closed with Home, never tapped. Home presses are
    /// ≥ 1.2 s apart (two quick presses = Wallet). Types nothing, reads no passcode. ≤ ~30 s (server TTL 45 s).
    private func revealKeypad() async -> (Pad, UnlockDiag) {
        var diag = UnlockDiag()
        let kind = await UnlockDevice.kind()
        diag.device = kind.text
        var useHome = kind.home
        var lastPress = Date.distantPast
        func pressHome(_ why: String) async {
            let gap = Date().timeIntervalSince(lastPress)
            if gap < 1.3 { try? await Task.sleep(nanoseconds: UInt64((1.3 - gap) * 1_000_000_000)) }
            let ok = await UIControl.shared.homeKey()
            lastPress = Date()
            diag.methods.append(ok ? why : "\(why)（HID 不可用）")
        }
        KeepAlive.shared.touchScreenAwake(seconds: 120)
        if PhoneLock.screenOn == false {
            await UIControl.shared.wakeKey(); lastPress = Date(); diag.methods.append("唤醒键")
            try? await Task.sleep(nanoseconds: 1_300_000_000)   // was 0.8 s: the wake animation was read half way
        } else {
            try? await Task.sleep(nanoseconds: 500_000_000)
        }
        var pad: Pad = .notReady("还没读屏")
        var reveals = 0, overlayExits = 0
        var lastWasSwipe = false
        for _ in 0..<6 {
            if PhoneLock.locked == false { diag.unlockedWithoutTyping = true; return (pad, diag) }
            let r = await UIControl.shared.lockScreenRead()
            diag.reads += 1
            diag.take(r)
            if r.nodes.isEmpty {   // mid animation / screen still coming on: read again
                diag.emptyReads += 1
                pad = .notReady("读到的锁屏控件树是空的\(r.error.isEmpty ? "" : "（\(r.error)）")")
                try? await Task.sleep(nanoseconds: 700_000_000)
                continue
            }
            let s = Self.scan(r.nodes)
            diag.take(s)
            pad = keypad(s)
            if case .ok = pad { break }
            if case .unsafe = pad { break }
            if s.overlay {
                diag.overlay = true
                if overlayExits >= 2 { pad = .notReady("控制中心 / 钱包关不掉（按了 2 次 Home 键），没有在里面点任何东西"); break }
                overlayExits += 1
                if lastWasSwipe { useHome = true }   // a bottom swipe opened Control Center: this is a Home-button phone
                await pressHome("按 Home 键关闭控制中心/钱包")
                lastWasSwipe = false
                try? await Task.sleep(nanoseconds: 1_300_000_000)
                continue
            }
            if s.keys.isEmpty && reveals < 3 {
                // 3rd try uses the other way, in case the model guess was wrong
                let home = reveals < 2 ? useHome : !useHome
                if home {
                    await pressHome("按 Home 键")
                    lastWasSwipe = false
                } else {
                    let sz = await MainActor.run { UIScreen.main.bounds.size }
                    let w = Double(sz.width), h = Double(sz.height)
                    _ = try? await UIControl.shared.run("ui_swipe", ["x1": w / 2, "y1": h - 4, "x2": w / 2, "y2": h * 0.3,
                                                                     "duration_ms": 250, "verify": false])
                    diag.methods.append("上滑")
                    lastWasSwipe = true
                }
                reveals += 1
                try? await Task.sleep(nanoseconds: 1_300_000_000)
                continue
            }
            try? await Task.sleep(nanoseconds: 800_000_000)   // some keys already there: the keypad is still animating in
        }
        return (pad, diag)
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

        // wake + bring up the keypad (Home button or swipe up, by model) + read SpringBoard; wakeKey / ui_swipe inside
        let (pad, diag) = await revealKeypad()
        if diag.unlockedWithoutTyping || PhoneLock.locked == false {
            AiwDiag.log("解锁", "已解锁（面容 / 无密码）"); return ["ok": true, "unlocked": true, "typed": false]
        }
        let keys: [Character: CGPoint]
        switch pad {
        case .ok(let k): keys = k
        case .notReady(let why): return fail("keypad_not_found", "没找到密码键盘：\(why)，没有输入任何数字", diag: diag)
        case .unsafe(let why): return fail("unsafe", "界面和预期不一致：\(why)，没有输入任何数字", diag: diag)
        }
        guard PhoneLock.locked == true else { return ["ok": true, "unlocked": PhoneLock.locked == false, "typed": false] }

        // the secret is read only now, used once, and never leaves this function
        let (code, kst) = AutoUnlockKeychain.load()
        if kst == errSecInteractionNotAllowed { return fail("needs_first_unlock", "手机重启后还没有手动解锁过，系统不允许读取密码：请先手动解锁一次") }
        guard let pass = code, Self.validate(pass) == nil else { return fail("no_passcode", "钥匙串里没有可用的密码，请在 App 里重新保存") }
        let pts = pass.compactMap { keys[$0] }
        guard pts.count == pass.count else { return fail("unsafe", "数字键位置不全，没有输入任何数字") }
        UserDefaults.standard.set(Date().timeIntervalSince1970, forKey: lastKey)
        AiwDiag.log("解锁", "密码键盘就绪（\(diag.readyHow)），开始输入")
        do { try await UIControl.shared.rawTaps(pts) }
        catch { await MainActor.run { self.paused = "输入过程中出错，为防止锁定已暂停" }; return fail("tap_error", "输入时出错：\(error.localizedDescription)；已暂停自动解锁", typed: true) }

        for _ in 0..<12 {   // ≤ 3.6 s
            try? await Task.sleep(nanoseconds: 300_000_000)
            if PhoneLock.locked == false {
                // Verified unlocked: clear failure cooldown so subsequent Siri wakes work smoothly
                UserDefaults.standard.removeObject(forKey: lastKey)
                AiwDiag.log("解锁", "已解锁")
                return ["ok": true, "unlocked": true, "typed": true]
            }
        }
        // still locked after one full entry: wrong passcode or a missed key. Never type again by ourselves.
        await MainActor.run { self.paused = "上次输入后仍是锁屏（密码可能已修改），为防止手机被锁定已暂停，请重新保存密码" }
        return fail("still_locked", "输入密码后手机仍是锁屏：自动解锁已暂停（不会再试），请在 App 里重新保存密码", typed: true)
    }

    /// v4.0.23「测试唤出密码键盘」: wake + bring up the keypad + read the screen and judge it, exactly like attempt()
    /// up to the point where it would type - then stops. Never reads the Keychain, never types a digit, does not
    /// count as an attempt (no 2-minute stamp, no pause). Works with 自动解锁 off too. Leaves the phone on the keypad
    /// (iOS dims and goes back to the lock screen by itself).
    func probeKeypad() async -> String {
        guard !busy else { return "正在解锁/测试中，稍后再试" }
        busy = true; defer { busy = false }
        guard UIControl.shared.available else { return "没有巨魔权限，不能测试" }
        guard PhoneLock.locked == true else {
            return PhoneLock.locked == false ? "测试时手机没有锁屏：请点按钮后在 10 秒内按电源键锁屏" : "读不到锁屏状态，无法测试"
        }
        let (pad, diag) = await revealKeypad()
        let verdict: String
        if diag.unlockedWithoutTyping || PhoneLock.locked == false { verdict = "✅ 手机已经解锁（面容 / 无密码），不需要输入" }
        else {
            switch pad {
            case .ok: verdict = "✅ 密码键盘就绪（\(diag.readyHow)）：真正解锁时会在这里输入密码。本次没有输入任何数字"
            case .notReady(let why): verdict = "❌ 没找到密码键盘：\(why)"
            case .unsafe(let why): verdict = "⚠️ 界面和预期不一致：\(why)（真正解锁时不会输入）"
            }
        }
        let text = "\(verdict)\n\(diag.summary)"
        AiwDiag.log("解锁", "测试唤出密码键盘：\(text.replacingOccurrences(of: "\n", with: " · "))")
        return text
    }
}

/// v4.0.23 unlock-fix: which iPhone this is, for how the passcode keypad comes up. No secret in here.
enum UnlockDevice {
    /// iPhones with a Home button (Touch ID). On iOS 17 only iPhone SE 2 (iPhone12,8) / SE 3 (iPhone14,6) remain;
    /// the older ones are listed for iOS 16.
    static let homeButtonModels: Set<String> = ["iPhone8,1", "iPhone8,2", "iPhone8,4", "iPhone9,1", "iPhone9,2", "iPhone9,3",
                                                 "iPhone9,4", "iPhone10,1", "iPhone10,2", "iPhone10,4", "iPhone10,5",
                                                 "iPhone12,8", "iPhone14,6"]
    static var machine: String {
        var u = utsname()
        uname(&u)
        return withUnsafeBytes(of: &u.machine) { raw in
            String(decoding: raw.prefix(while: { $0 != 0 }), as: UTF8.self)
        }
    }
    struct Kind { let home: Bool; let text: String }
    /// model id first (utsname), then LAContext.biometryType, then the key window's bottom safe area (0 = Home button)
    static func kind() async -> Kind {
        let m = machine
        if m.hasPrefix("iPhone") {
            if homeButtonModels.contains(m) { return Kind(home: true, text: "Home 键机型（\(m)，按机型号）") }
            let major = Int(m.dropFirst(6).split(separator: ",").first ?? "") ?? 0
            if major >= 10 { return Kind(home: false, text: "Face ID 机型（\(m)，按机型号）") }
        }
        let ctx = LAContext()
        _ = ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: nil)
        if ctx.biometryType == .touchID { return Kind(home: true, text: "Home 键机型（\(m)，按 Touch ID）") }
        if ctx.biometryType == .faceID { return Kind(home: false, text: "Face ID 机型（\(m)，按 Face ID）") }
        let bottom: CGFloat? = await MainActor.run {
            UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap { $0.windows }.first?.safeAreaInsets.bottom
        }
        if let b = bottom { return b == 0 ? Kind(home: true, text: "Home 键机型（\(m)，按底部安全区 0）")
                                          : Kind(home: false, text: "Face ID 机型（\(m)，按底部安全区）") }
        return Kind(home: false, text: "机型未知（\(m)），先按上滑处理")
    }
}

/// v4.0.23 unlock-fix: what the keypad search saw, without any secret: no passcode, no tap coordinates. Goes into the
/// failure text (→ server / the run's error), AiwDiag and the 测试唤出密码键盘 result. Key labels are not secrets.
struct UnlockDiag {
    var device = ""
    var methods: [String] = []
    var process = "", source = "", front = "", readError = ""
    var nodes = 0, reads = 0, emptyReads = 0
    var partial = false
    var overlay = false
    var labels: [String] = []
    var digitKeys = 0
    var title = false, emergency = false, cancel = false, deleteKey = false
    var unlockedWithoutTyping = false

    mutating func take(_ r: UIControl.LockRead) {
        process = r.process; source = r.source; front = r.front; nodes = r.nodes.count; partial = r.partial
        if !r.error.isEmpty { readError = r.error }
    }
    mutating func take(_ s: AutoUnlock.PadScan) {
        digitKeys = s.keys.count; title = s.title; emergency = s.emergency; cancel = s.cancel; deleteKey = s.deleteKey
        if s.overlay { overlay = true }
        var seen = Set<String>(), out: [String] = []
        for l in s.others {
            let t = String(l.replacingOccurrences(of: "\n", with: " ").prefix(20))
            if seen.insert(t).inserted { out.append(t) }
            if out.count >= 15 { break }
        }
        labels = out
    }
    var readyHow: String {
        [title ? "密码标题" : nil, emergency ? "紧急键" : nil, cancel ? "取消键" : nil].compactMap { $0 }.joined(separator: "+") + " + 3x4 布局"
    }
    var summary: String {
        var p = ["机型判定：\(device)",
                 "唤出方式：\(methods.isEmpty ? "无（屏幕已亮，直接读屏）" : methods.joined(separator: " → "))",
                 "读取进程：\(process.isEmpty ? "未知" : process)\(source.isEmpty ? "" : "［\(source)］")",
                 "前台 App：\(front.isEmpty ? "无" : front)",
                 "读屏 \(reads) 次（空 \(emptyReads) 次）· 节点 \(nodes)\(partial ? "（读取超时，只有部分）" : "")",
                 "像控制中心/钱包：\(overlay ? "是" : "否")",
                 "数字键 \(digitKeys)/10 · 密码标题：\(title ? "有" : "无") · 紧急键：\(emergency ? "有" : "无") · 取消键：\(cancel ? "有" : "无")\(deleteKey ? " · 有删除键" : "")",
                 "非数字标签（前 \(labels.count) 个）：\(labels.isEmpty ? "无" : labels.map { "「\($0)」" }.joined(separator: " "))"]
        if !readError.isEmpty { p.append("读取提示：\(readError)") }
        return p.joined(separator: "；")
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
    @State private var probeState = ""      // v4.0.23 测试唤出密码键盘: countdown / running / the result
    @State private var probing = false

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
            Section(header: Text("测试唤出密码键盘").textCase(nil),
                    footer: Text("点按钮后 10 秒内按电源键锁屏。10 秒后 aiw 会像真正解锁时一样：唤醒屏幕、唤出密码键盘（Home 键机型按 Home 键，Face ID 机型上滑）、读屏判断键盘是否就绪，然后停下。测试不读取密码、不输入任何数字、不算一次解锁尝试；结束后停在密码键盘，系统过一会儿自动熄屏。回到这里看结果（也会记进自检的最近记录）。需要后台保活在运行。")) {
                Button(probing ? "测试中…" : "锁屏后 10 秒测试（不输入数字）") { startProbe() }
                    .disabled(probing || !UIControl.shared.available)
                if !probeState.isEmpty {
                    Text(probeState).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }
            Section(header: Text("后台保活").textCase(nil),
                    footer: Text("巨魔安装下优先使用系统原生省电断言（零音频、零定位、不抢微信/电话音频）；仅当原生断言不可用时才降级为 60 秒静音保活，并在被来电打断时临时用 1km 低精度定位兜底。")) {
                HStack {
                    Text("保活方式")
                    Spacer()
                    Text(KeepAlive.shared.modeSummary).font(.caption).foregroundStyle(.secondary).multilineTextAlignment(.trailing)
                }.id(tick)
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

    /// v4.0.23: delayed keypad test (the user locks the phone meanwhile). No passcode is read, no digit typed.
    private func startProbe() {
        probing = true
        probeState = "请在 10 秒内按电源键锁屏…"
        let bg = ProbeBackgroundTask()
        bg.begin()
        Task {
            try? await Task.sleep(nanoseconds: 10_000_000_000)
            await MainActor.run { probeState = "正在测试：唤醒 → 唤出密码键盘 → 读屏…" }
            let text = await AutoUnlock.shared.probeKeypad()
            await MainActor.run {
                probeState = text; probing = false
                bg.end()
            }
        }
    }

    /// no secret in here: status codes, permission states and the AiwDiag lines only
    static func selfCheck() -> String {
        var out = ["【自动解锁与后台保活 自检】"]
        let info = Bundle.main.infoDictionary ?? [:]
        out.append("App \(info["CFBundleShortVersionString"] ?? "?") (\(info["CFBundleVersion"] ?? "?")) · iOS \(UIDevice.current.systemVersion)")
        out.append(AutoUnlock.shared.status.text)
        let p = AutoUnlockKeychain.probe()
        out.append("钥匙串：\(p == errSecSuccess ? "已保存" : p == errSecItemNotFound ? "未保存" : p == errSecInteractionNotAllowed ? "重启后未解锁，暂不可读" : "状态 \(p)")")
        out.append("机型：\(UnlockDevice.machine)（\(UnlockDevice.homeButtonModels.contains(UnlockDevice.machine) ? "Home 键" : "无 Home 键 / 未列出")）")
        out.append("巨魔权限：\(UIControl.shared.available ? "有" : "无") · 锁屏状态：\(PhoneLock.locked.map { $0 ? "锁定" : "未锁定" } ?? "未知")")
        out.append("后台保活：\(KeepAlive.shared.modeSummary) · \(LocationKeepAlive.shared.statusText)")
        let modes = (info["UIBackgroundModes"] as? [String]) ?? []
        out.append("后台模式：\(modes.joined(separator: ", "))")
        out.append("")
        // v4.0.40: each area keeps its own tail, so a busy keep-alive log can no longer push the unlock failures out
        let exits = ExitDiagnosis.history.suffix(10)
        out.append("—— 最近退出原因（\(exits.count)）——")
        out += exits.isEmpty ? ["（还没有记录：升级后的下一次退出才会记下）"] : Array(exits)
        out.append("")
        out.append("—— 解锁记录 ——")
        out += AiwDiag.lines("解锁", last: 30)
        out.append("")
        out.append("—— 保活记录 ——")
        out += AiwDiag.lines("保活", last: 40)
        out.append("")
        out.append("—— 守护心跳（aiwhelper，每 5 分钟一条；有 ⚠️ 的地方就是守护没在跑）——")   // v4.0.58
        out += KeepAlive.guardHeartbeats()
        out.append("")
        out.append("—— 其他记录 ——")
        out += AiwDiag.lines(last: 400).filter { !$0.contains("[解锁]") && !$0.contains("[保活]") && !$0.contains("[退出]") }.suffix(20)
        return out.joined(separator: "\n")
    }
}

/// keeps the delayed keypad test alive for its ~40 s while the phone is locked (on top of the audio keep-alive)
final class ProbeBackgroundTask {
    private var id = UIBackgroundTaskIdentifier.invalid
    func begin() {
        DispatchQueue.main.async {
            self.id = UIApplication.shared.beginBackgroundTask(withName: "aiw.unlock.probe") { [weak self] in self?.end() }
        }
    }
    func end() {
        DispatchQueue.main.async {
            if self.id != .invalid { UIApplication.shared.endBackgroundTask(self.id); self.id = .invalid }
        }
    }
}
