"""v4.0.23 手机安全限制（硬性，不可关闭）: AIW never operates banking / payment / securities / crypto / wallet apps.

Enforced in every mode (each-step confirm, 本任务内确认一次, 全部放行, scheduled routines, phone_steps replay and its
one-step repair, 画面模式 gestures, Shortcuts) on BOTH sides:

  server  DeviceHub._call → precheck() before any call reaches the phone (open_app to a denied bundle / URL scheme,
          any action or read while the last known foreground app is denied or shows a payment screen, a tap on a
          denied app's icon on the home screen, typing a denied app's name into Spotlight, a Shortcut whose name names
          one); DeviceHub.on_result → scrub() drops the tree / screenshot of a denied app or a payment screen before
          anything (model, logs, kv) sees it. Routines / phone recipes that target a denied app end before the phone is
          checked, so 自动解锁 never runs for them (routine_refusal / plan_refusal). A refused replay step is not
          repaired and does not fall back to an agent task (automation_steps.Replayer, phone_schedule.fire_recipe).
  phone   apps/ios/Sources/PhoneSafety.swift: UIControl.run and DeviceBridge refuse the same things against the real
          frontmost app and its localized name, and never send a denied app's tree / screenshot.

The built-in list is code, not settings: no tool, model, kv value or env var turns it off. The user may ADD entries
(kv phone_safety_extra, 网页 例程 › 📱 手机自动化 › 安全限制); built-ins cannot be removed. Every refusal is logged
(kv phone_safety_log, newest last) and returned as {"ok": False, "refused": True, "error": "REFUSED 安全限制：…"}.
WeChat / QQ / Taobao / JD / Meituan stay usable, but inside them (and anywhere else) a payment screen
(支付密码 / 确认付款 / 输入密码 / 转账 / 提现 / 塞钱进红包 / 指纹·面容支付 …) stops the task.
"""
from __future__ import annotations

import contextlib
import logging
import re
import time
from typing import Any, Optional

log = logging.getLogger("aiw.phone_safety")

REFUSED_TEXT = "安全限制：aiw 不会操作银行/支付/证券类 App"
REFUSED_MARK = "REFUSED"
PAYMENT_TEXT = "安全限制：检测到支付/转账界面，aiw 不会在支付界面操作，任务已停止，请你自己完成"
STOP_HINT = "这是不可关闭的安全限制：不要重试、不要换方法绕过，立即结束任务并把原因告诉用户。"

# --------------------------------------------------------------------------- built-in denylist (not editable)
# exact bundle ids we are confident about -> display name
BUILTIN_BUNDLES: dict[str, str] = {
    # payment
    "com.alipay.iphoneclient": "支付宝", "com.unionpay.chsp": "云闪付", "com.jd.jrapp": "京东金融",
    "com.yourcompany.PPClient": "PayPal", "net.kortina.labs.Venmo": "Venmo", "com.squareup.cash": "Cash App",
    "com.zellepay.zelle": "Zelle",
    # Apple Wallet / Apple Pay sheets
    "com.apple.Passbook": "钱包 (Wallet)", "com.apple.PassbookUIService": "Apple Pay",
    "com.apple.PassbookSecureUIService": "Apple Pay", "com.apple.PassKit.PaymentAuthorizationUIExtension": "Apple Pay",
    # Chinese banks
    "com.icbc.iphoneclient": "中国工商银行", "cmb.pb": "招商银行", "com.cmbchina.cmblife": "掌上生活",
    "com.bankcomm.Bankcomm": "交通银行",
    # US banks
    "com.chase": "Chase", "com.bankofamerica.BofA": "Bank of America", "com.wf.wellsfargomobile": "Wells Fargo",
    "com.capitalone.enterprisemobilebanking": "Capital One", "com.americanexpress.amexservice": "Amex",
    # brokers
    "com.robinhood.release.Robinhood": "Robinhood", "com.schwab.mobile": "Schwab", "com.fidelity.iphone": "Fidelity",
    # crypto
    "com.czzhao.binance": "Binance", "com.vilcsak.bitcoin2": "Coinbase", "io.metamask.MetaMask": "MetaMask",
    "im.token.app": "imToken", "com.sixdays.trust": "Trust Wallet",
}
# vendor bundle prefixes (a bank / broker / exchange ships several apps under its own domain)
BUILTIN_PREFIXES: tuple[str, ...] = (
    "com.alipay.", "com.antgroup.", "com.unionpay.", "com.jd.jrapp", "com.jdpay.", "com.chinatelecom.bestpay",
    "com.bestpay.", "com.duxiaoman.", "com.baidu.wallet", "com.meituan.pay", "com.paypal.", "com.yourcompany.ppclient",
    "net.kortina.labs.venmo", "com.squareup.cash", "com.zellepay.",
    "com.apple.passbook", "com.apple.passkit",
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
)
# display names (Chinese + English) for name matching and routine prompts
BUILTIN_NAMES: tuple[str, ...] = (
    "支付宝", "Alipay", "云闪付", "UnionPay", "京东金融", "翼支付", "度小满", "美团钱包", "PayPal", "Venmo", "Cash App",
    "Zelle", "Apple Pay", "Apple Wallet", "Wallet",
    "工商银行", "建设银行", "农业银行", "中国银行", "交通银行", "招商银行", "掌上生活", "邮储银行", "邮政储蓄", "中信银行",
    "光大银行", "民生银行", "浦发银行", "兴业银行", "平安口袋银行", "平安银行", "华夏银行", "广发银行", "发现精彩",
    "北京银行", "上海银行", "宁波银行", "江苏银行", "微众银行", "网商银行",
    "同花顺", "东方财富", "富途牛牛", "Futu", "moomoo", "老虎证券", "老虎国际", "Tiger Trade", "涨乐财富通", "华泰证券",
    "国泰君安", "君弘", "中信证券", "招商证券", "雪球", "Robinhood", "Schwab", "Fidelity", "IBKR", "Interactive Brokers",
    "Binance", "币安", "OKX", "欧易", "Coinbase", "MetaMask", "imToken", "Trust Wallet",
    "Chase", "Bank of America", "BofA", "Wells Fargo", "Citi", "Capital One", "Amex", "American Express",
)
# URL schemes of the apps above (an open-url / deep link must not reach them)
DENIED_SCHEMES: tuple[str, ...] = (
    "alipay", "alipays", "alipayqr", "upwallet", "uppaywallet", "unionpay", "jdmobilefinance", "openjdjrapp", "bestpay",
    "dxmpay", "paypal", "venmo", "cashme", "squarecash", "zelle", "shoebox", "wallet", "applepay", "payment",
    "cmbmobilebank", "cmblife", "icbc", "icbcpay", "ccbmobilebank", "bankabc", "bocmbci", "bankcomm", "psbcmbank",
    "citicbank", "cebbank", "cmbcmobile", "spdbbank", "cib", "pab", "hxbank", "cgb", "webank", "mybank",
    "hexin", "eastmoney", "futunn", "futu", "tigertrade", "xueqiu", "robinhood", "schwab", "fidelity", "ibkr",
    "binance", "okx", "okex", "coinbase", "metamask", "imtokenv2", "trust", "chase", "bofa", "wellsfargo", "citi",
    "capitalone", "amex", "weixin://wxpay", "weixin://app/wxpay",
)
# never denied by the keyword rule (their own payment screens are caught by PAYMENT_RE instead)
EXEMPT_BUNDLES: tuple[str, ...] = (
    "com.tencent.xin", "com.tencent.mqq", "com.tencent.qq", "com.taobao.taobao4iphone", "com.taobao.fleamarket",
    "com.tmall.wireless", "com.360buy.jdmobile", "com.jd.jdmobilelite", "com.meituan.imeituan", "com.sankuai.meituan",
    "com.meituan.itakeaway", "com.dianping.dpscope", "com.apple.springboard", "com.hackjown.aiworkstation",
    "com.apple.Preferences",
)
NAME_KEYWORD_RE = re.compile(
    r"银行|支付|钱包|证券|股票|基金|金融|理财|信用卡|交易所|"
    r"(?<![A-Za-z])(?:bank|banking|pay|payment|payments|wallet|securities|broker|brokerage|crypto)(?![a-z])",
    re.I)
NAME_KEYWORD_RE_PREFIX = re.compile(r"^(?:Pay|Bank|Crypto)[A-Z]")   # PayPal, BankMobile, CryptoCom
# a payment / transfer screen inside any app (WeChat 转账, Taobao 立即支付, Apple Pay sheet …)
PAYMENT_RE = re.compile(
    r"支付密码|输入密码|请输入.{0,6}密码|确认付款|确认支付|立即支付|立即付款|去支付|确认转账|转账金额|转账给|向.{1,20}转账|"
    r"提现金额|确认提现|提现到|全部提现|塞钱进红包|指纹支付|面容支付|Face ?ID ?支付|使用面容|验证指纹|零钱支付|付款方式|"
    r"双击.{0,4}支付|双击侧边按钮|Double[- ]?Click to Pay|Confirm with Side Button|Pay with Passcode|Enter Passcode to Pay|"
    r"确认交易|交易密码|资金密码|买入确认|卖出确认",
    re.I)

UI_PREFIX = "ui_"
ESCAPE_KEYS = ("home",)          # pressing home leaves a denied app: always allowed
NOT_CHECKED = ("ui_lock_state", "ui_unlock", "ui_wake_call", "ui_selftest", "ui_cache_scan", "ui_cache_clean")
SPRINGBOARD = "com.apple.springboard"

# device -> last known foreground bundle / payment-screen flag (from what the phone returned)
_FG: dict[str, str] = {}
_PAY: dict[str, bool] = {}
_AT: dict[str, float] = {}
STATE_TTL = 180.0                # older foreground / payment knowledge is not trusted (the user may have left the app)


# --------------------------------------------------------------------------- matching
def extras(store) -> dict:
    """User additions {bundles: [...], names: [...]} (kv phone_safety_extra). Only adds; never removes a built-in."""
    v = {}
    with contextlib.suppress(Exception):
        v = (store.kv_get("phone_safety_extra", {}) if store is not None else {}) or {}
    return {"bundles": [str(x) for x in (v.get("bundles") or []) if str(x).strip()][:200],
            "names": [str(x) for x in (v.get("names") or []) if str(x).strip()][:200]}


def bundle_denied(bid: Any, store=None) -> bool:
    b = str(bid or "").strip()
    if not b:
        return False
    low = b.lower()
    if b in BUILTIN_BUNDLES or low in {k.lower() for k in BUILTIN_BUNDLES}:
        return True
    if any(low == p.rstrip(".") or low.startswith(p if p.endswith(".") else p) for p in (x.lower() for x in BUILTIN_PREFIXES)):
        return True
    ex = extras(store)
    return any(low == e.lower() or (e.endswith(".") and low.startswith(e.lower())) for e in ex["bundles"])


def name_denied(name: Any, store=None, keywords: bool = True) -> bool:
    """An app's display name (or the name an open_app step / Spotlight search gives) is a finance app: a built-in or
    user-added name inside it, or (keywords) one of 银行|支付|钱包|证券|股票|基金|金融|理财|信用卡|交易所|Bank|Pay|Wallet|…"""
    n = str(name or "").strip()
    if not n:
        return False
    low = n.lower()
    names = list(BUILTIN_NAMES) + extras(store)["names"]
    for x in names:
        xl = x.lower()
        if x.isascii():                          # latin names (OKX, Citi, Chase): whole word only (not "purchase")
            if re.search(r"(?<![a-z])" + re.escape(xl) + r"(?![a-z])", low):
                return True
        elif xl in low:
            return True
    if keywords and (NAME_KEYWORD_RE.search(n) or NAME_KEYWORD_RE_PREFIX.search(n)):
        return True
    return False


def app_denied(bid: Any = "", name: Any = "", store=None) -> bool:
    """bundle id and/or display name. Exempt apps (WeChat, QQ, Taobao, JD, Meituan, SpringBoard, aiw, 设置) are never
    denied by the keyword rule; an explicit bundle / name entry still wins."""
    b = str(bid or "").strip()
    if bundle_denied(b, store):
        return True
    exempt = b in EXEMPT_BUNDLES
    return name_denied(name, store, keywords=not exempt) if name else False


def scheme_denied(url: Any, store=None) -> bool:
    u = str(url or "").strip().lower()
    if "://" not in u and not re.match(r"^[a-z][a-z0-9+.-]*:", u):
        return False
    for s in DENIED_SCHEMES:
        if "://" in s:
            if u.startswith(s):
                return True
        elif re.match(re.escape(s) + r":", u):
            return True
    return False


def payment_ui(text: Any) -> bool:
    return bool(text) and bool(PAYMENT_RE.search(str(text)))


def text_names_denied_app(text: Any, store=None) -> bool:
    """A routine prompt / Shortcut name names a denied app (built-in or user names only, no generic keywords)."""
    return name_denied(text, store, keywords=False)


# --------------------------------------------------------------------------- refusals + log
def refusal(why: str, tool: str = "", app: str = "", payment: bool = False) -> dict:
    head = PAYMENT_TEXT if payment else REFUSED_TEXT
    return {"ok": False, "refused": True, "safety": True, "error": f"{REFUSED_MARK} {head}（{why}）。{STOP_HINT}",
            "tool": tool, "app": app}


def is_refusal(x: Any) -> bool:
    if isinstance(x, dict):
        return bool(x.get("refused")) or is_refusal(x.get("error"))
    s = str(x or "")
    return s.startswith(REFUSED_MARK) or REFUSED_TEXT in s or PAYMENT_TEXT in s or f"{REFUSED_MARK} 安全限制" in s


def record(store, tool: str, why: str, app: str = "", device: str = "") -> None:
    log.warning("phone safety REFUSED %s app=%s device=%s: %s", tool, app, device, why)
    with contextlib.suppress(Exception):
        if store is not None:
            h = list(store.kv_get("phone_safety_log", []) or [])[-99:]
            h.append({"at": time.time(), "tool": tool, "app": app, "why": why, "device": device})
            store.kv_set("phone_safety_log", h)


def _strings(v: Any, depth: int = 0):
    if depth > 3:
        return
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x, depth + 1)
    elif isinstance(v, (list, tuple)):
        for x in v[:50]:
            yield from _strings(x, depth + 1)


def _tap_label(tree: str, a: dict) -> str:
    with contextlib.suppress(Exception):
        from .device_bridge import _tree_label
        return _tree_label(tree, a.get("index"), a.get("x"), a.get("y"))
    return ""


def _fresh(device_id: str = "") -> bool:
    k = device_id or ""
    return time.time() - (_AT.get(k) or _AT.get("") or 0) < STATE_TTL


def last_fg(device_id: str = "") -> str:
    if not _fresh(device_id):
        return ""
    return _FG.get(device_id or "", "") or _FG.get("", "")


def _pay(device_id: str = "") -> bool:
    return _fresh(device_id) and bool(_PAY.get(device_id or "") or (not device_id and _PAY.get("")))


def forget(device_id: str = "") -> None:
    _FG.pop(device_id or "", None)
    _PAY.pop(device_id or "", None)
    _AT.pop(device_id or "", None)


# --------------------------------------------------------------------------- server checks
def precheck(hub, tool: str, args: Optional[dict], device_id: str = "") -> Optional[dict]:
    """None = may go to the phone; a refusal dict otherwise (already logged)."""
    a = args if isinstance(args, dict) else {}
    store = getattr(hub, "store", None)

    def no(why: str, app: str = "", payment: bool = False) -> dict:
        record(store, tool, why, app, device_id)
        return refusal(why, tool, app, payment)

    if tool == "shortcut_run":
        if text_names_denied_app(a.get("name"), store) or text_names_denied_app(a.get("input"), store) \
                or any(scheme_denied(s, store) for s in _strings(a)):
            return no(f"快捷指令「{str(a.get('name') or '')[:40]}」涉及银行/支付类 App")
        return None
    if not tool.startswith(UI_PREFIX) or tool in NOT_CHECKED:
        return None
    for s in _strings(a):                       # a deep link / URL to a denied app, in any argument
        if scheme_denied(s, store):
            return no(f"链接 {s[:60]} 指向银行/支付类 App")
    if tool == "ui_open_app":
        bid = str(a.get("bundle_id") or "")
        if app_denied(bid, a.get("app") or a.get("name") or "", store):
            return no(f"不能打开 {BUILTIN_BUNDLES.get(bid, bid)}", bid)
        return None                             # opening another app leaves the denied one
    if tool == "ui_key" and str(a.get("key") or "") in ESCAPE_KEYS:
        return None
    fg = last_fg(device_id)
    if fg and app_denied(fg, "", store):
        return no(f"前台是 {BUILTIN_BUNDLES.get(fg, fg)}", fg)
    if _pay(device_id):
        return no("当前界面是支付/转账界面", fg, payment=True)
    tree = ""
    with contextlib.suppress(Exception):
        tree = hub.last_tree(device_id) if hasattr(hub, "last_tree") else ""
    if tree and payment_ui(tree):
        return no("当前界面是支付/转账界面", fg, payment=True)
    if fg == SPRINGBOARD or not fg:
        if tool == "ui_tap":
            lab = _tap_label(tree, a)
            if lab and name_denied(lab, store, keywords=False):
                return no(f"主屏上的「{lab[:30]}」是银行/支付类 App", lab[:40])
        if tool == "ui_type" and name_denied(a.get("text"), store, keywords=False):
            return no(f"不能搜索/打开「{str(a.get('text'))[:30]}」", str(a.get("text"))[:40])
    return None


def with_extras(store, tool: str, args: Optional[dict]) -> Optional[dict]:
    """ui.* calls carry the user's additions so the phone enforces them too (the phone keeps the last copy)."""
    if not tool.startswith(UI_PREFIX) or not isinstance(args, dict):
        return args
    ex = extras(store)
    out = {k: v for k, v in args.items() if k != "_deny_extra"}   # the caller (model) can never set this
    if ex["bundles"] or ex["names"]:
        out["_deny_extra"] = ex
    return out


SCRUB_KEYS = ("tree", "text", "nodes", "jpeg_b64", "image_b64", "frames", "elements")


def scrub(store, tool: str, msg: dict, device_id: str = "") -> dict:
    """A result the phone sent: remember its foreground; a denied app or a payment screen -> the data is dropped and
    the call becomes a refusal. Called before the result is stored anywhere (DeviceHub.on_result)."""
    if not isinstance(msg, dict) or not str(tool or "").startswith(UI_PREFIX) or tool in NOT_CHECKED:
        return msg
    if not msg.get("ok"):
        return msg
    r = msg.get("result")
    if not isinstance(r, dict):
        return msg
    fg = str(r.get("foreground") or r.get("bundle_id") or "")
    name = str(r.get("foreground_name") or r.get("app_name") or "")
    keys = {device_id or "", ""}
    if fg:
        for k in keys:
            _FG[k], _AT[k] = fg, time.time()
    elif r.get("jpeg_b64") and last_fg(device_id):
        fg = last_fg(device_id)
    why, payment = "", False
    if fg and app_denied(fg, name, store) or (name and not fg and app_denied("", name, store)):
        why = f"前台是 {BUILTIN_BUNDLES.get(fg, name or fg)}"
    else:
        body = "\n".join(str(r.get(k)) for k in ("tree", "text") if isinstance(r.get(k), str))
        if payment_ui(body):
            why, payment = "当前界面是支付/转账界面", True
    for k in keys:
        _PAY[k] = payment
        if payment or fg:
            _AT[k] = time.time()
    if not why:
        return msg
    record(store, tool, why + "（结果已丢弃，没有发给模型）", fg or name, device_id)
    ref = refusal(why, tool, fg or name, payment)
    return {"ok": False, "error": ref["error"], "refused": True, "safety": True}


# --------------------------------------------------------------------------- routines / recipes (before the phone is checked)
def routine_refusal(store, r: dict) -> Optional[str]:
    """A phone routine whose prompt names a denied app: refused before check_phone, so 自动解锁 never runs for it."""
    text = " ".join(str(r.get(k) or "") for k in ("prompt", "name"))
    if text_names_denied_app(text, store) or any(scheme_denied(w, store) for w in text.split()):
        record(store, "routine", f"例程「{str(r.get('name') or '')[:30]}」指向银行/支付类 App", "", "")
        return f"{REFUSED_MARK} {REFUSED_TEXT}（例程「{str(r.get('name') or '')[:30]}」涉及银行/支付/证券类 App，没有执行，也没有解锁手机）"
    return None


def plan_refusal(store, plan: list, name: str = "") -> Optional[str]:
    """A phone recipe with an open_app (or a deep link) to a denied app: refused before the phone is checked."""
    for i, st in enumerate(plan or []):
        if not isinstance(st, dict):
            continue
        hit = ""
        if st.get("op") == "open_app" and app_denied(st.get("bundle_id") or "", st.get("app") or "", store):
            hit = str(st.get("app") or st.get("bundle_id"))
        elif any(scheme_denied(s, store) for s in _strings(st)):
            hit = "链接"
        elif st.get("op") == "type" and text_names_denied_app(st.get("text"), store):
            hit = str(st.get("text"))[:30]
        if hit:
            record(store, "replay", f"手机自动化「{name[:30]}」第 {i + 1} 步：{hit}", hit, "")
            return f"{REFUSED_MARK} {REFUSED_TEXT}（「{name[:30]}」第 {i + 1} 步要打开 {hit}，没有执行，也没有解锁手机）"
    return None


def _web_lists() -> dict:
    """v4.0.59: the site list the Mac's Chrome 直连 (CDP) route refuses (mac_safety.WEB_*)."""
    try:
        from . import mac_safety
        return mac_safety.web_lists()
    except Exception:   # pragma: no cover
        return {}


def status(store) -> dict:
    return {"text": REFUSED_TEXT, "builtin": {"bundles": sorted(BUILTIN_BUNDLES), "prefixes": list(BUILTIN_PREFIXES),
                                              "names": list(BUILTIN_NAMES), "schemes": list(DENIED_SCHEMES),
                                              "keywords": NAME_KEYWORD_RE.pattern, "web": _web_lists()},
            "extra": extras(store), "exempt": list(EXEMPT_BUNDLES),
            "log": list((store.kv_get("phone_safety_log", []) or [])[-30:]) if store is not None else []}


def add_extra(store, bundle_id: str = "", name: str = "") -> dict:
    ex = extras(store)
    b, n = str(bundle_id or "").strip()[:155], str(name or "").strip()[:60]
    if not b and not n:
        raise ValueError("要给 bundle_id 或 App 名称")
    if b and not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-_]*$", b):
        raise ValueError("bundle id 格式不对")
    if b and b not in ex["bundles"]:
        ex["bundles"].append(b)
    if n and n not in ex["names"]:
        ex["names"].append(n)
    store.kv_set("phone_safety_extra", ex)
    return ex


def remove_extra(store, bundle_id: str = "", name: str = "") -> dict:
    """Only the user's own additions; a built-in entry raises PermissionError."""
    b, n = str(bundle_id or "").strip(), str(name or "").strip()
    if (b and (b in BUILTIN_BUNDLES or any(b.lower().startswith(p.lower()) for p in BUILTIN_PREFIXES))) or \
            (n and n in BUILTIN_NAMES):
        raise PermissionError("内置的银行/支付/证券类限制不能移除")
    ex = extras(store)
    ex["bundles"] = [x for x in ex["bundles"] if x != b]
    ex["names"] = [x for x in ex["names"] if x != n]
    store.kv_set("phone_safety_extra", ex)
    return ex


def mount(app, store, auth) -> None:
    """GET /api/phone/safety; POST /api/phone/safety/extra {bundle_id?, name?}; DELETE /api/phone/safety/extra (user
    additions only). Not agent tools: the model has no way to change the list."""
    from fastapi import Body, Depends, HTTPException

    @app.get("/api/phone/safety", dependencies=[Depends(auth)])
    async def safety_status():
        return status(store)

    @app.post("/api/phone/safety/extra", dependencies=[Depends(auth)])
    async def safety_add(body: dict = Body(...)):
        try:
            return add_extra(store, (body or {}).get("bundle_id") or "", (body or {}).get("name") or "")
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.delete("/api/phone/safety/extra", dependencies=[Depends(auth)])
    async def safety_remove(bundle_id: str = "", name: str = ""):
        try:
            return remove_extra(store, bundle_id, name)
        except PermissionError as e:
            raise HTTPException(403, str(e))


__all__ = ["REFUSED_TEXT", "precheck", "scrub", "with_extras", "app_denied", "bundle_denied", "name_denied",
           "payment_ui", "scheme_denied", "routine_refusal", "plan_refusal", "is_refusal", "add_extra", "remove_extra",
           "status", "mount"]
