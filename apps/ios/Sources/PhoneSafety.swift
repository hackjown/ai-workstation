import Foundation
import UIKit

/// v4.0.23 安全限制（硬性，不可关闭）: aiw never operates banking / payment / securities / crypto / wallet apps, in any
/// mode (each-step confirm, 全部放行, scheduled routines, phone_steps replay + repair, 画面模式 gestures, Shortcuts).
/// The server checks the same list before it sends a call (services/api/aiw_api/phone_safety.py); this is the phone's own
/// copy, checked against the REAL frontmost app and its localized name:
///   - UIControl.run → precheck(): open_app / URL to a denied bundle or scheme, and any tap / type / swipe / draw / drag /
///     pinch / key / screenshot / AX read while the frontmost app is denied, are refused before anything happens.
///   - DeviceBridge → refusal(tool:result:): a result whose foreground is denied, or whose tree shows a payment screen
///     (支付密码 / 确认付款 / 输入密码 / 转账 / 提现 / 塞钱进红包 / 指纹·面容支付 …), is dropped: its tree / screenshot never
///     leave the phone.
///   - shortcut_run whose name names a denied app is refused; 录制操作 drops frames taken while a denied app was in front.
/// The built-in list is code. The user can only ADD entries (网页 例程 › 📱 手机自动化 › 安全限制); the server sends them
/// with each ui call as `_deny_extra` and the last copy is kept here. WeChat / QQ / Taobao / JD / Meituan stay usable;
/// their payment screens are caught by the payment-screen check.
enum PhoneSafety {
    static let refusedText = "安全限制：aiw 不会操作银行/支付/证券类 App"
    static let paymentText = "安全限制：检测到支付/转账界面，aiw 不会在支付界面操作，任务已停止，请你自己完成"
    static let stopHint = "这是不可关闭的安全限制：不要重试、不要换方法绕过，立即结束任务并把原因告诉用户。"

    static let builtinBundles: Set<String> = [
        "com.alipay.iphoneclient", "com.unionpay.chsp", "com.jd.jrapp", "com.yourcompany.PPClient", "net.kortina.labs.Venmo",
        "com.squareup.cash", "com.zellepay.zelle", "com.apple.Passbook", "com.apple.PassbookUIService",
        "com.apple.PassbookSecureUIService", "com.apple.PassKit.PaymentAuthorizationUIExtension",
        "com.icbc.iphoneclient", "cmb.pb", "com.cmbchina.cmblife", "com.bankcomm.Bankcomm",
        "com.chase", "com.bankofamerica.BofA", "com.wf.wellsfargomobile", "com.capitalone.enterprisemobilebanking",
        "com.americanexpress.amexservice", "com.robinhood.release.Robinhood", "com.schwab.mobile", "com.fidelity.iphone",
        "com.czzhao.binance", "com.vilcsak.bitcoin2", "io.metamask.MetaMask", "im.token.app", "com.sixdays.trust",
    ]
    static let builtinPrefixes: [String] = [
        "com.alipay.", "com.antgroup.", "com.unionpay.", "com.jd.jrapp", "com.jdpay.", "com.chinatelecom.bestpay",
        "com.bestpay.", "com.duxiaoman.", "com.baidu.wallet", "com.meituan.pay", "com.paypal.", "com.yourcompany.ppclient",
        "net.kortina.labs.venmo", "com.squareup.cash", "com.zellepay.", "com.apple.passbook", "com.apple.passkit",
        "com.icbc.", "com.ccb.", "com.abchina.", "com.boc.", "com.bankofchina.", "com.bankcomm.", "cmb.pb", "com.cmbchina.",
        "com.psbc.", "com.ecitic.", "com.citicbank.", "com.cebbank.", "com.cmbc.", "com.spdb.", "com.cib.", "com.cibbank.",
        "com.pingan.pab", "com.pingan.paces", "com.hxb.", "com.cgbchina.", "com.bankofbeijing.", "com.bob.", "com.bosc.",
        "com.nbcb.", "com.jsbchina.", "com.webank.", "com.mybank.",
        "com.hexin.", "com.10jqka.", "com.eastmoney.", "cn.futu.", "com.futu.", "com.futunn.", "com.itiger.",
        "com.tigerbrokers.", "com.htsc.", "com.gtja.", "com.citics.", "com.cmschina.", "com.xueqiu.",
        "com.robinhood.", "com.schwab.", "com.fidelity.", "com.interactivebrokers.", "com.ib.",
        "com.czzhao.binance", "com.binance.", "com.okex.", "com.okx.", "com.coinbase.", "com.vilcsak.bitcoin",
        "io.metamask.", "im.token.", "com.sixdays.trust", "com.trustwallet.",
        "com.chase", "com.bankofamerica.", "com.wf.", "com.wellsfargo.", "com.citigroup.", "com.citi.",
        "com.capitalone.", "com.americanexpress.",
    ]
    static let builtinNames: [String] = [
        "支付宝", "Alipay", "云闪付", "UnionPay", "京东金融", "翼支付", "度小满", "美团钱包", "PayPal", "Venmo", "Cash App",
        "Zelle", "Apple Pay", "Apple Wallet", "Wallet",
        "工商银行", "建设银行", "农业银行", "中国银行", "交通银行", "招商银行", "掌上生活", "邮储银行", "邮政储蓄", "中信银行",
        "光大银行", "民生银行", "浦发银行", "兴业银行", "平安口袋银行", "平安银行", "华夏银行", "广发银行", "发现精彩",
        "北京银行", "上海银行", "宁波银行", "江苏银行", "微众银行", "网商银行",
        "同花顺", "东方财富", "富途牛牛", "Futu", "moomoo", "老虎证券", "老虎国际", "Tiger Trade", "涨乐财富通", "华泰证券",
        "国泰君安", "君弘", "中信证券", "招商证券", "雪球", "Robinhood", "Schwab", "Fidelity", "IBKR", "Interactive Brokers",
        "Binance", "币安", "OKX", "欧易", "Coinbase", "MetaMask", "imToken", "Trust Wallet",
        "Chase", "Bank of America", "BofA", "Wells Fargo", "Citi", "Capital One", "Amex", "American Express",
    ]
    static let deniedSchemes: [String] = [
        "alipay", "alipays", "alipayqr", "upwallet", "uppaywallet", "unionpay", "jdmobilefinance", "openjdjrapp", "bestpay",
        "dxmpay", "paypal", "venmo", "cashme", "squarecash", "zelle", "shoebox", "wallet", "applepay", "payment",
        "cmbmobilebank", "cmblife", "icbc", "icbcpay", "ccbmobilebank", "bankabc", "bocmbci", "bankcomm", "psbcmbank",
        "citicbank", "cebbank", "cmbcmobile", "spdbbank", "cib", "pab", "hxbank", "cgb", "webank", "mybank",
        "hexin", "eastmoney", "futunn", "futu", "tigertrade", "xueqiu", "robinhood", "schwab", "fidelity", "ibkr",
        "binance", "okx", "okex", "coinbase", "metamask", "imtokenv2", "trust", "chase", "bofa", "wellsfargo", "citi",
        "capitalone", "amex",
    ]
    /// never denied by the name-keyword rule (their payment screens are caught by the payment-screen check)
    static let exempt: Set<String> = [
        "com.tencent.xin", "com.tencent.mqq", "com.tencent.qq", "com.taobao.taobao4iphone", "com.taobao.fleamarket",
        "com.tmall.wireless", "com.360buy.jdmobile", "com.jd.jdmobilelite", "com.meituan.imeituan", "com.sankuai.meituan",
        "com.meituan.itakeaway", "com.dianping.dpscope", "com.apple.springboard", "com.hackjown.aiworkstation",
        "com.apple.Preferences",
    ]
    static let keywordRe = try! NSRegularExpression(
        pattern: "银行|支付|钱包|证券|股票|基金|金融|理财|信用卡|交易所|(?<![A-Za-z])(?:bank|banking|pay|payment|payments|wallet|securities|broker|brokerage|crypto)(?![a-z])|^(?-i:(?:Pay|Bank|Crypto)(?=[A-Z]))",
        options: [.caseInsensitive])
    static let paymentRe = try! NSRegularExpression(
        pattern: "支付密码|输入密码|请输入.{0,6}密码|确认付款|确认支付|立即支付|立即付款|去支付|确认转账|转账金额|转账给|向.{1,20}转账|提现金额|确认提现|提现到|全部提现|塞钱进红包|指纹支付|面容支付|Face ?ID ?支付|使用面容|验证指纹|零钱支付|付款方式|双击.{0,4}支付|双击侧边按钮|Double[- ]?Click to Pay|Confirm with Side Button|Pay with Passcode|Enter Passcode to Pay|确认交易|交易密码|资金密码|买入确认|卖出确认",
        options: [.caseInsensitive])

    /// tools that are not screen control (lock state / 自动解锁 run on the lock screen; cache tools never look at apps)
    static let notChecked: Set<String> = ["ui_lock_state", "ui_unlock", "ui_selftest", "ui_cache_scan", "ui_cache_clean"]

    // ------------------------------------------------------------------ user additions (add-only)
    private static let extraKey = "aiw.safety.extra"
    static var extraBundles: [String] { (UserDefaults.standard.dictionary(forKey: extraKey)?["bundles"] as? [String]) ?? [] }
    static var extraNames: [String] { (UserDefaults.standard.dictionary(forKey: extraKey)?["names"] as? [String]) ?? [] }
    /// the server's copy of the user's additions rides on every ui call; keep the latest (only ever adds to built-ins)
    static func remember(_ a: [String: Any]) {
        guard let ex = a["_deny_extra"] as? [String: Any] else { return }
        let b = (ex["bundles"] as? [String]) ?? [], n = (ex["names"] as? [String]) ?? []
        UserDefaults.standard.set(["bundles": Array(b.prefix(200)), "names": Array(n.prefix(200))], forKey: extraKey)
    }

    // ------------------------------------------------------------------ matching
    static func bundleDenied(_ bid: String?) -> Bool {
        guard let b = bid?.trimmingCharacters(in: .whitespaces), !b.isEmpty else { return false }
        let low = b.lowercased()
        if builtinBundles.contains(b) || builtinBundles.contains(where: { $0.lowercased() == low }) { return true }
        for p in builtinPrefixes {
            let pl = p.lowercased()
            if low == (pl.hasSuffix(".") ? String(pl.dropLast()) : pl) || low.hasPrefix(pl) { return true }
        }
        return extraBundles.contains { e in low == e.lowercased() || (e.hasSuffix(".") && low.hasPrefix(e.lowercased())) }
    }
    static func nameDenied(_ name: String?, keywords: Bool = true) -> Bool {
        guard let n = name?.trimmingCharacters(in: .whitespaces), !n.isEmpty else { return false }
        let low = n.lowercased()
        for x in builtinNames + extraNames {
            let xl = x.lowercased()
            if x.unicodeScalars.allSatisfy({ $0.isASCII }) {   // latin names: whole word only (Chase ≠ purchase)
                if low.range(of: "(?<![a-z])" + NSRegularExpression.escapedPattern(for: xl) + "(?![a-z])", options: .regularExpression) != nil { return true }
            } else if low.contains(xl) { return true }
        }
        if keywords, keywordRe.firstMatch(in: n, range: NSRange(n.startIndex..., in: n)) != nil { return true }
        return false
    }
    static func appDenied(bundle: String?, name: String? = nil) -> Bool {
        if bundleDenied(bundle) { return true }
        let ex = bundle.map { exempt.contains($0) } ?? false
        return nameDenied(name, keywords: !ex)
    }
    static func schemeDenied(_ url: String?) -> Bool {
        guard let u = url?.trimmingCharacters(in: .whitespaces).lowercased(), let c = u.firstIndex(of: ":") else { return false }
        let scheme = String(u[..<c])
        if u.hasPrefix("weixin://wxpay") || u.hasPrefix("weixin://app/wxpay") { return true }
        return deniedSchemes.contains(scheme)
    }
    static func paymentUI(_ text: String?) -> Bool {
        guard let t = text, !t.isEmpty else { return false }
        return paymentRe.firstMatch(in: t, range: NSRange(t.startIndex..., in: t)) != nil
    }

    /// the localized display name of an installed app (LSApplicationProxy), nil when unknown
    static func localizedName(_ bid: String) -> String? {
        var out: String?
        var err: NSString?
        _ = AIWObjCTry({
            guard let cls = NSClassFromString("LSApplicationProxy") as AnyObject? else { return }
            let sel = NSSelectorFromString("applicationProxyForIdentifier:")
            guard cls.responds(to: sel), let p = cls.perform(sel, with: bid)?.takeUnretainedValue() as? NSObject else { return }
            if p.responds(to: NSSelectorFromString("localizedName")) { out = p.value(forKey: "localizedName") as? String }
        }, &err)
        return out
    }
    private static var nameCache: [String: String] = [:]
    private static let lock = NSLock()
    static func displayName(_ bid: String) -> String {
        lock.lock(); defer { lock.unlock() }
        if let n = nameCache[bid] { return n }
        let n = localizedName(bid) ?? ""
        nameCache[bid] = n
        return n
    }
    /// the frontmost app is a denied one (bundle, or its localized name: 银行 / Pay / 证券 …)
    static func frontDenied(_ fg: String?) -> Bool {
        guard let fg = fg, !fg.isEmpty else { return false }
        return appDenied(bundle: fg, name: displayName(fg))
    }

    // ------------------------------------------------------------------ refusals + log
    static func refusal(_ why: String, payment: Bool = false) -> String {
        "REFUSED \(payment ? paymentText : refusedText)（\(why)）。\(stopHint)"
    }
    static func log(_ tool: String, _ why: String) {
        var h = (UserDefaults.standard.array(forKey: "aiw.safety.log") as? [[String: Any]]) ?? []
        h.append(["at": Date().timeIntervalSince1970, "tool": tool, "why": why])
        UserDefaults.standard.set(Array(h.suffix(50)), forKey: "aiw.safety.log")
        NSLog("[aiw] phone safety REFUSED %@: %@", tool, why)
    }
    private static func strings(_ a: [String: Any]) -> [String] {
        a.compactMap { k, v in k == "_deny_extra" ? nil : v as? String }
    }

    /// UIControl.run entry: nil = go ahead, else the refusal (already logged). `front` is the frontmost bundle now.
    static func precheck(_ tool: String, _ a: [String: Any], front: () -> String?) -> String? {
        remember(a)
        if notChecked.contains(tool) { return nil }
        if let s = strings(a).first(where: { schemeDenied($0) }) {
            let w = "链接 \(s.prefix(60)) 指向银行/支付类 App"; log(tool, w); return refusal(w)
        }
        if tool == "ui_open_app" {
            let bid = a["bundle_id"] as? String ?? ""
            if appDenied(bundle: bid, name: displayName(bid)) || nameDenied(a["app"] as? String) {
                let w = "不能打开 \(bid)"; log(tool, w); return refusal(w)
            }
            return nil
        }
        if tool == "ui_key", (a["key"] as? String) == "home" { return nil }   // leaving the app is always allowed
        if let fg = front(), frontDenied(fg) {
            let w = "前台是 \(displayName(fg).isEmpty ? fg : displayName(fg))"; log(tool, w); return refusal(w)
        }
        return nil
    }

    /// non-ui tools from the server (DeviceBridge): a Shortcut that names a denied app, a URL to one
    static func precheckCall(_ tool: String, _ a: [String: Any]) -> String? {
        if tool == "shortcut_run" {
            let text = [a["name"] as? String, a["input"] as? String].compactMap { $0 }.joined(separator: " ")
            if nameDenied(text, keywords: false) || strings(a).contains(where: { schemeDenied($0) }) {
                let w = "快捷指令涉及银行/支付类 App"; log(tool, w); return refusal(w)
            }
        }
        return nil
    }

    /// DeviceBridge, before a ui result leaves the phone: nil = send it; else the refusal to send instead (the tree /
    /// screenshot are dropped)
    static func refusal(tool: String, result r: [String: Any]) -> String? {
        guard tool.hasPrefix("ui_"), !notChecked.contains(tool) else { return nil }
        let fg = (r["foreground"] as? String) ?? (r["bundle_id"] as? String) ?? ""
        if frontDenied(fg) {
            let w = "前台是 \(displayName(fg).isEmpty ? fg : displayName(fg))（结果已丢弃）"; log(tool, w); return refusal(w)
        }
        let body = [r["text"] as? String, r["tree"] as? String].compactMap { $0 }.joined(separator: "\n")
        if paymentUI(body) { let w = "当前界面是支付/转账界面（结果已丢弃）"; log(tool, w); return refusal(w, payment: true) }
        return nil
    }
}
