"""v4.0.48 Mac 安全限制（硬性，不可关闭）: the same deny list as phone_safety (banking / payment / securities / crypto /
wallet apps and their URL schemes, plus the user's additions in kv phone_safety_extra), applied to the aiw Mac app's
mac_* tools. Enforced on BOTH sides:

  server  DeviceHub._call → precheck() before any mac_* call reaches the Mac: mac_open of a denied bundle id / app name /
          scheme, any action while the last known frontmost app is denied or the window shows a payment screen, typing a
          denied app's name into Spotlight. DeviceHub.on_result → scrub() drops the tree / screenshot of a denied app or
          a payment screen before the model, logs or kv see it.
  Mac     apps/mac/Sources/Safety.swift fetches GET /api/phone/safety (built-in list + the user's additions) and refuses
          the same things against the real frontmost app (NSWorkspace.frontmostApplication), and never sends its tree /
          screenshot.

Confirmation (not a refusal): risk() says which direct actions need the user's yes first — sending (type + enter, a
「发送 / Send / 提交」 button, cmd+return) and anything device_bridge.device_risk rates high. The agent loop's confirm card
covers tasks; a voice call asks out loud (screen_control.needs_confirm).
"""
from __future__ import annotations

import contextlib
import time
import re
from typing import Any, Optional
from urllib.parse import urlsplit

from . import phone_safety as _ps

PREFIX = "mac_"
ESCAPE_TOOLS = ("mac_screenshot",)     # never acts (its image is scrubbed on the way back instead)

_FG: dict[str, str] = {}               # device -> last known frontmost bundle id
_NAME: dict[str, str] = {}             # device -> last known frontmost app name
_PAY: dict[str, bool] = {}
_AT: dict[str, float] = {}
STATE_TTL = 180.0


def _fresh(device_id: str = "") -> bool:
    return time.time() - (_AT.get(device_id or "") or _AT.get("") or 0) < STATE_TTL


def last_front(device_id: str = "") -> tuple[str, str]:
    if not _fresh(device_id):
        return "", ""
    k = device_id or ""
    return (_FG.get(k, "") or _FG.get("", ""), _NAME.get(k, "") or _NAME.get("", ""))


def forget(device_id: str = "") -> None:
    for d in (_FG, _NAME, _PAY, _AT, _WEB):
        d.pop(device_id or "", None)


def precheck(hub, tool: str, args: Optional[dict], device_id: str = "") -> Optional[dict]:
    """None = may go to the Mac; a refusal dict otherwise (already logged)."""
    if not str(tool or "").startswith(PREFIX):
        return None
    a = args if isinstance(args, dict) else {}
    store = getattr(hub, "store", None)

    def no(why: str, app: str = "", payment: bool = False) -> dict:
        _ps.record(store, tool, why, app, device_id)
        return _ps.refusal(why, tool, app, payment)

    for s in _ps._strings(a):
        if _ps.scheme_denied(s, store):
            return no(f"链接 {s[:60]} 指向银行/支付类 App")
    if tool == "mac_open":
        bid, name = str(a.get("bundle_id") or ""), str(a.get("app") or "")
        if (bid or name) and _ps.app_denied(bid, name, store):
            return no(f"不能打开 {_ps.BUILTIN_BUNDLES.get(bid, name or bid)}", bid or name)
        why = web_denied(a.get("url"), "", store) if a.get("url") else ""   # v4.0.59: bank / payment / password sites
        if why:
            return no(f"不能打开{why}", str(a.get("url"))[:60])
        return None                    # opening another app / page leaves the denied one
    if tool in ESCAPE_TOOLS:
        return None
    target = str(a.get("app") or "").strip() if tool in ("mac_type", "mac_key") else ""
    if target:   # v4.0.58 per-target safety: background input goes to this app, which is not the front one
        if _ps.app_denied(target, target, store):
            return no(f"后台输入的目标 App {target} 是银行/支付类 App", target)
        if bg_target_denied(target):
            return no(f"aiw 不会往密码管理器或终端（{target}）后台输入，请把它切到前台由你确认后再操作", target)
    fg, name = last_front(device_id)
    if (fg or name) and _ps.app_denied(fg, name, store):
        return no(f"前台是 {_ps.BUILTIN_BUNDLES.get(fg, name or fg)}", fg or name)
    wu, wt = last_web(device_id)       # v4.0.59: the page the last CDP action ended on
    why = web_denied(wu, wt, store) if (wu or wt) else ""
    if why:
        return no(why, wu[:60])
    if _fresh(device_id) and _PAY.get(device_id or "", _PAY.get("", False)):
        return no("当前界面是支付/转账界面", fg or name, payment=True)
    tree = ""
    with contextlib.suppress(Exception):
        tree = hub.last_tree(device_id) if hasattr(hub, "last_tree") else ""
    if tree and _ps.payment_ui(tree):
        return no("当前界面是支付/转账界面", fg or name, payment=True)
    if tool == "mac_type" and (fg in ("com.apple.Spotlight", "com.apple.systemuiserver") or "spotlight" in name.lower()
                               or not (fg or name)) and _ps.name_denied(a.get("text"), store, keywords=False):
        return no(f"不能搜索/打开「{str(a.get('text'))[:30]}」", str(a.get("text"))[:40])
    return None


# v4.0.58 (after OpenSkydive PR #65, 2026-12-21: their native executor checked only the app in front, so background
# input could still reach a browser or a password manager): apps that take no BACKGROUND input from aiw at all, on top of
# the banking / payment list - password managers (they hold every login) and terminals (a hidden Return runs a command).
# They can still be used in front, where the user sees each step. Browsers stay allowed: background Chrome is what the
# SkyLight route is for, and sending / high-risk steps ask first. The Mac app keeps the same list (Safety.bgOnlyBundles).
BG_ONLY_BUNDLES = frozenset({
    "com.1password.1password", "com.agilebits.onepassword7", "com.agilebits.onepassword-osx", "com.apple.keychainaccess",
    "com.apple.passwords", "com.bitwarden.desktop", "org.keepassxc.keepassxc", "com.dashlane.dashlane",
    "com.lastpass.lastpassmacdesktop", "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp-stable",
    "com.mitchellh.ghostty", "net.kovidgoyal.kitty", "io.alacritty"})
BG_ONLY_NAMES = frozenset(n.lower() for n in (
    "1Password", "Bitwarden", "KeePassXC", "Dashlane", "LastPass", "钥匙串访问", "Keychain Access", "密码", "Passwords",
    "终端", "Terminal", "iTerm", "iTerm2", "Warp", "Ghostty", "kitty", "Alacritty"))


def bg_target_denied(app: Any) -> bool:
    """A background-input target (mac_type / mac_key `app`, a bundle id or a name) that is a password manager or terminal."""
    n = str(app or "").strip().lower()
    return bool(n) and (n in BG_ONLY_BUNDLES or n in BG_ONLY_NAMES or n.removesuffix(".app") in BG_ONLY_NAMES)


# v4.0.59 Chrome 直连 (CDP, after OpenSkydive v0.1.39-v0.1.41, MIT): the Mac now drives Chromium pages directly, in
# background windows and background tabs too. Web pages get the same hard rule as apps, checked on the Mac before every
# CDP input (Safety.webRefusal, which also fetches these lists through GET /api/phone/safety builtin.web) and here on
# what the server sees (mac_open url, the page a result reports in web_url / web_title):
#   bank / payment / securities / crypto sites (host suffixes + a host keyword), payment screens (phone_safety.PAYMENT_RE
#   on the title), password managers on the web, browser password / payment / settings pages and extension pages.
WEB_DENY_HOSTS = (
    "alipay.com", "alipay.cn", "95516.com", "unionpay.com", "unionpayintl.com", "icbc.com.cn", "ccb.com", "abchina.com",
    "boc.cn", "bankofchina.com", "bankcomm.com", "cmbchina.com", "psbc.com", "spdb.com.cn", "cib.com.cn", "cmbc.com.cn",
    "citicbank.com", "cebbank.com", "hxb.com.cn", "pingan.com", "mybank.cn", "webank.com", "tenpay.com", "pay.weixin.qq.com",
    "pay.qq.com", "jdpay.com", "pay.jd.com", "yeepay.com", "lianlianpay.com", "10jqka.com.cn", "eastmoney.com", "futunn.com",
    "futuhk.com", "futuhn.com", "itiger.com", "tigerbrokers.com", "htsc.com.cn", "gtja.com", "citics.com", "paypal.com",
    "paypal.me", "stripe.com", "wise.com", "revolut.com", "chase.com", "bankofamerica.com", "wellsfargo.com", "citi.com",
    "capitalone.com", "americanexpress.com", "hsbc.com", "hsbc.com.hk", "hsbc.com.cn", "barclays.co.uk", "schwab.com",
    "fidelity.com", "vanguard.com", "robinhood.com", "etrade.com", "interactivebrokers.com", "ibkr.com", "coinbase.com",
    "binance.com", "okx.com", "kraken.com", "bybit.com", "metamask.io", "venmo.com", "cash.app", "zellepay.com",
    "klarna.com", "afterpay.com",
)
WEB_PASSWORD_HOSTS = (
    "passwords.google.com", "passwords.google", "1password.com", "1password.eu", "1password.ca", "vault.bitwarden.com",
    "vault.bitwarden.eu", "lastpass.com", "app.dashlane.com", "keepersecurity.com", "app.nordpass.com", "pass.proton.me",
)
WEB_HOST_KEYWORD_RE = re.compile(
    r"(^|[.-])(e?bank|banking|ebanking|netbank|perbank|ibank|mybank|pay|payment|payments|wallet|securities|broker|brokerage"
    r"|crypto|cashier)([.-]|$)", re.I)
WEB_TITLE_RE = re.compile(
    r"网上银行|网银|手机银行|个人银行|企业银行|银行.{0,6}登录|收银台|支付宝|云闪付|证券.{0,4}交易|Online Banking|Sign in to .{0,20}Bank"
    r"|Checkout.{0,3}Payment", re.I)
WEB_BROWSER_PAGES_RE = re.compile(r"^(chrome|edge|brave|vivaldi|opera|arc)://(password-manager|wallet|settings)", re.I)


def _host_in(host: str, hosts) -> bool:
    return any(host == h or host.endswith("." + h) for h in hosts)


def web_denied(url: Any, title: Any = "", store=None) -> str:
    """'' = aiw may drive this page; else why not (the same rules as Safety.webRefusal on the Mac)."""
    u = str(url or "").strip()
    low = u.lower()
    t = str(title or "")
    if low.startswith(("chrome-extension://", "extension://")):
        return "浏览器扩展页面（常见于密码管理器）"
    if WEB_BROWSER_PAGES_RE.match(low):
        return "浏览器的密码、支付或设置页面"
    host = ""
    with contextlib.suppress(Exception):
        host = (urlsplit(u).hostname or "").lower()
    if host and _host_in(host, WEB_PASSWORD_HOSTS):
        return f"密码管理器网页 {host}"
    if u and _ps.scheme_denied(u, store):
        return "链接指向银行/支付类 App"
    if host and (_host_in(host, WEB_DENY_HOSTS) or WEB_HOST_KEYWORD_RE.search(host)):
        return f"网页 {host} 属于银行/支付/证券类网站"
    if t and (WEB_TITLE_RE.search(t) or _ps.name_denied(t, store, keywords=False)):
        return f"网页「{t[:30]}」属于银行/支付/证券类"
    if t and _ps.payment_ui(t):
        return "当前网页是支付/转账界面"
    return ""


def web_lists() -> dict:
    """GET /api/phone/safety builtin.web: the Mac adds these to its own built-in copy."""
    return {"hosts": list(WEB_DENY_HOSTS), "password_hosts": list(WEB_PASSWORD_HOSTS),
            "host_keywords": WEB_HOST_KEYWORD_RE.pattern, "title_keywords": WEB_TITLE_RE.pattern}


_WEB: dict[str, tuple] = {}            # device -> (web_url, web_title, time) the last CDP result reported


def last_web(device_id: str = "") -> tuple[str, str]:
    v = _WEB.get(device_id or "") or _WEB.get("")
    if not v or time.time() - v[2] > STATE_TTL:
        return "", ""
    return v[0], v[1]


def with_extras(store, tool: str, args: Optional[dict]) -> Optional[dict]:
    """mac_* calls carry the user's additions so the Mac app enforces them too (it also fetches the whole list)."""
    if not str(tool or "").startswith(PREFIX) or not isinstance(args, dict):
        return args
    ex = _ps.extras(store)
    out = {k: v for k, v in args.items() if k != "_deny_extra"}
    if ex["bundles"] or ex["names"]:
        out["_deny_extra"] = ex
    return out


def scrub(store, tool: str, msg: dict, device_id: str = "") -> dict:
    """A result the Mac sent: remember its frontmost app; a denied app or a payment screen -> the data is dropped
    and the call becomes a refusal."""
    if not isinstance(msg, dict) or not str(tool or "").startswith(PREFIX) or not msg.get("ok"):
        return msg
    r = msg.get("result")
    if not isinstance(r, dict):
        return msg
    fg = str(r.get("foreground") or r.get("bundle_id") or "")
    name = str(r.get("foreground_name") or r.get("app_name") or "")
    keys = {device_id or "", ""}
    if fg or name:
        for k in keys:
            _FG[k], _NAME[k], _AT[k] = fg, name, time.time()
    elif r.get("jpeg_b64"):
        fg, name = last_front(device_id)
    why, payment = "", False
    wu, wt = str(r.get("web_url") or ""), str(r.get("web_title") or "")
    if wu or wt:   # v4.0.59: a CDP result names the page it worked on
        for k in keys:
            _WEB[k] = (wu, wt, time.time())
    elif tool in ("mac_tree", "mac_screenshot", "mac_open") or fg:
        for k in keys:
            _WEB.pop(k, None)          # a non-CDP result: the front window is what counts again
    if (fg or name) and _ps.app_denied(fg, name, store):
        why = f"前台是 {_ps.BUILTIN_BUNDLES.get(fg, name or fg)}"
    elif (wu or wt) and web_denied(wu, wt, store):
        why = web_denied(wu, wt, store)
    else:
        body = "\n".join(str(r.get(k)) for k in ("tree", "text", "window_title") if isinstance(r.get(k), str))
        if _ps.payment_ui(body):
            why, payment = "当前界面是支付/转账界面", True
    for k in keys:
        _PAY[k] = payment
        if payment:
            _AT[k] = time.time()
    if not why:
        return msg
    _ps.record(store, tool, why + "（结果已丢弃，没有发给模型）", fg or name, device_id)
    ref = _ps.refusal(why, tool, fg or name, payment)
    return {"ok": False, "error": ref["error"], "refused": True, "safety": True}


def risk(tool: str, args: Any, tree: str = "") -> tuple:
    """(level, why) of a mac_* call, the device_bridge scale (RISK_LOW / MEDIUM / HIGH)."""
    from .device_bridge import device_risk
    return device_risk(tool, args, tree)


__all__ = ["precheck", "scrub", "with_extras", "risk", "last_front", "forget", "bg_target_denied", "web_denied", "web_lists",
           "last_web"]
