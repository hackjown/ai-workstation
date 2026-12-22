import AppKit
import Foundation

/// v4.0.48 Mac 安全限制 (the Mac side of services/api/aiw_api/mac_safety.py): the server's deny list (GET /api/phone/safety:
/// built-in banking / payment / securities / crypto / wallet bundle ids, prefixes, names, URL schemes, plus the user's
/// additions) is fetched at connect and checked here against the REAL frontmost app. Built-ins below are a fallback for
/// when the server cannot be reached; nothing turns them off. A refused call never runs, and a denied app's tree or
/// screenshot never leaves this Mac.
final class Safety {
    static let shared = Safety()
    static let refusedText = "REFUSED 安全限制：aiw 不会操作银行/支付/证券类 App"
    static let paymentText = "REFUSED 安全限制：检测到支付/转账界面，aiw 不会在支付界面操作，任务已停止，请你自己完成"

    private let lock = NSLock()
    private var bundles: Set<String> = ["com.alipay.iphoneclient", "com.apple.passbook", "com.unionpay.chsp"]
    private var prefixes: [String] = ["com.alipay.", "com.antgroup.", "com.unionpay.", "com.icbc.", "com.ccb.", "com.abchina.",
                                      "com.boc.", "com.bankcomm.", "cmb.pb", "com.cmbchina.", "com.paypal.", "com.binance.",
                                      "com.coinbase.", "io.metamask.", "com.robinhood.", "com.futu.", "cn.futu.", "com.eastmoney.",
                                      "com.hexin.", "com.chase", "com.bankofamerica."]
    private var names: [String] = ["支付宝", "Alipay", "云闪付", "PayPal", "招商银行", "工商银行", "建设银行", "农业银行",
                                   "中国银行", "交通银行", "同花顺", "东方财富", "富途牛牛", "Binance", "Coinbase", "MetaMask"]
    private var schemes: [String] = ["alipay", "alipays", "upwallet", "paypal", "weixin://wxpay", "binance", "coinbase", "metamask"]
    private var keyword = try? NSRegularExpression(
        pattern: "银行|支付|钱包|证券|股票|基金|金融|理财|信用卡|交易所|(?<![A-Za-z])(?:bank|banking|pay|payment|payments|wallet|securities|broker|brokerage|crypto)(?![a-z])",
        options: [.caseInsensitive])
    private let exempt: Set<String> = ["com.tencent.xinWeChat", "com.tencent.qq", "com.taobao.taobao4mac", "com.apple.finder",
                                       "com.apple.systempreferences", "com.apple.Safari", "com.google.Chrome",
                                       "com.hackjown.aiworkstation.mac", "com.apple.Spotlight"]
    private let payment = try? NSRegularExpression(
        pattern: "支付密码|输入密码|请输入.{0,6}密码|确认付款|确认支付|立即支付|立即付款|去支付|确认转账|转账金额|转账给|提现金额|确认提现|"
            + "塞钱进红包|指纹支付|面容支付|零钱支付|付款方式|使用 ?Touch ?ID ?支付|Pay with Touch ID|Confirm with Touch ID|"
            + "Double[- ]?Click to Pay|Confirm Payment|确认交易|交易密码|资金密码|买入确认|卖出确认",
        options: [.caseInsensitive])
    var loadedAt: Date?

    /// GET /api/phone/safety → {builtin:{bundles,prefixes,names,schemes,keywords}, extra:{bundles,names}}
    func refresh() async {
        guard Config.shared.configured, let j = try? await Config.shared.get("/api/phone/safety") else { return }
        apply(j["builtin"] as? JSON ?? [:], j["extra"] as? JSON ?? [:])
    }

    private func apply(_ bi: JSON, _ ex: JSON) {
        lock.lock(); defer { lock.unlock() }
        bundles.formUnion(((bi["bundles"] as? [String]) ?? []).map { $0.lowercased() })
        bundles.formUnion(((ex["bundles"] as? [String]) ?? []).map { $0.lowercased() })
        prefixes = Array(Set(prefixes + ((bi["prefixes"] as? [String]) ?? []).map { $0.lowercased() }))
        names = Array(Set(names + ((bi["names"] as? [String]) ?? []) + ((ex["names"] as? [String]) ?? [])))
        schemes = Array(Set(schemes + ((bi["schemes"] as? [String]) ?? []).map { $0.lowercased() }))
        if let k = bi["keywords"] as? String, let re = try? NSRegularExpression(pattern: k, options: [.caseInsensitive]) { keyword = re }
        loadedAt = Date()
    }

    /// the user's additions a call carried (args._deny_extra), kept for later checks
    func absorb(_ a: JSON) {
        guard let ex = a["_deny_extra"] as? JSON else { return }
        lock.lock(); defer { lock.unlock() }
        bundles.formUnion(((ex["bundles"] as? [String]) ?? []).map { $0.lowercased() })
        names = Array(Set(names + ((ex["names"] as? [String]) ?? [])))
    }

    private func matches(_ re: NSRegularExpression?, _ s: String) -> Bool {
        guard let re = re else { return false }
        return re.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil
    }

    func bundleDenied(_ bid: String) -> Bool {
        let b = bid.lowercased()
        guard !b.isEmpty else { return false }
        lock.lock(); defer { lock.unlock() }
        if bundles.contains(b) { return true }
        return prefixes.contains { p in b == p.trimmingCharacters(in: CharacterSet(charactersIn: ".")) || b.hasPrefix(p) }
    }

    func nameDenied(_ name: String, keywords: Bool = true) -> Bool {
        let n = name.trimmingCharacters(in: .whitespaces)
        guard !n.isEmpty else { return false }
        let low = n.lowercased()
        lock.lock(); let ns = names; lock.unlock()
        for x in ns {
            let xl = x.lowercased()
            if x.allSatisfy({ $0.isASCII }) {
                if let re = try? NSRegularExpression(pattern: "(?<![a-z])" + NSRegularExpression.escapedPattern(for: xl) + "(?![a-z])"),
                   matches(re, low) { return true }
            } else if low.contains(xl) { return true }
        }
        return keywords && matches(keyword, n)
    }

    func appDenied(bundle: String, name: String) -> Bool {
        if bundleDenied(bundle) { return true }
        return nameDenied(name, keywords: !exempt.contains(bundle))
    }

    func schemeDenied(_ url: String) -> Bool {
        let u = url.lowercased()
        lock.lock(); let ss = schemes; lock.unlock()
        for s in ss {
            if s.contains("://") { if u.hasPrefix(s) { return true } } else if u.hasPrefix(s + ":") { return true }
        }
        return false
    }

    func paymentUI(_ text: String) -> Bool { matches(payment, text) }

    /// nil = may run; else the refusal text
    func precheck(_ tool: String, _ a: JSON) -> String? {
        absorb(a)
        for v in a.values {
            if let s = v as? String, schemeDenied(s) { return Self.refusedText + "（链接指向银行/支付类 App）" }
        }
        if tool == "mac_open" {
            let bid = a.s("bundle_id"), app = a.s("app")
            if (!bid.isEmpty || !app.isEmpty) && appDenied(bundle: bid, name: app) { return Self.refusedText + "（不能打开 \(app.isEmpty ? bid : app)）" }
            return nil
        }
        let front = NSWorkspace.shared.frontmostApplication
        let fb = front?.bundleIdentifier ?? "", fn = front?.localizedName ?? ""
        if appDenied(bundle: fb, name: fn) { return Self.refusedText + "（前台是 \(fn.isEmpty ? fb : fn)）" }
        return nil
    }

    /// v4.0.58 per-target safety (after OpenSkydive PR #65, 2026-12-21: their native executor checked only the app in
    /// front, while background input could still reach a browser or a password manager). Background clicks, scrolls,
    /// typing and keys go to the app that owns the target window, which may not be in front, so that app is checked:
    /// the same banking / payment deny list as the front app, plus password managers and terminals, which take no
    /// background input at all (a hidden Return in a terminal runs a command; a password manager holds every login).
    /// They can still be used in front, where the user sees each step. Browsers stay allowed: driving Chrome in the
    /// background is what the SkyLight route is for, and sending / high-risk steps ask the user first on the server.
    static let bgOnlyBundles: Set<String> = ["com.1password.1password", "com.agilebits.onepassword7", "com.agilebits.onepassword-osx",
                                              "com.apple.keychainaccess", "com.apple.passwords", "com.bitwarden.desktop",
                                              "org.keepassxc.keepassxc", "com.dashlane.dashlane", "com.lastpass.lastpassmacdesktop",
                                              "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp-stable",
                                              "com.mitchellh.ghostty", "net.kovidgoyal.kitty", "io.alacritty"]
    static let bgOnlyNames = ["1Password", "Bitwarden", "KeePassXC", "Dashlane", "LastPass", "钥匙串访问", "Keychain Access",
                              "密码", "Passwords", "终端", "Terminal", "iTerm", "Warp", "Ghostty", "kitty", "Alacritty"]
    static func bgOnlyDenied(bundle: String, name: String) -> Bool {
        if bgOnlyBundles.contains(bundle.lowercased()) { return true }
        let n = name.trimmingCharacters(in: .whitespaces).lowercased()
        return !n.isEmpty && bgOnlyNames.contains { $0.lowercased() == n }
    }

    /// nil = background input may go to this app; else the refusal text
    func targetRefusal(_ app: NSRunningApplication) -> String? {
        let b = app.bundleIdentifier ?? "", n = app.localizedName ?? ""
        let shown = n.isEmpty ? b : n
        if appDenied(bundle: b, name: n) { return Self.refusedText + "（目标窗口属于 \(shown)）" }
        if Self.bgOnlyDenied(bundle: b, name: n) {
            return "REFUSED 安全限制：aiw 不会往密码管理器或终端（\(shown)）发送后台点击、滚动或按键，请把它切到前台由你确认后再操作"
        }
        return nil
    }

    /// a result about to be sent: nil = fine; else the refusal (the result is dropped)
    func refusal(tool: String, result r: JSON) -> String? {
        let fb = r.s("foreground"), fn = r.s("foreground_name")
        if appDenied(bundle: fb, name: fn) { return Self.refusedText + "（前台是 \(fn.isEmpty ? fb : fn)，结果没有发出）" }
        let body = [r.s("tree"), r.s("window_title")].joined(separator: "\n")
        if paymentUI(body) { return Self.paymentText }
        return nil
    }
}
