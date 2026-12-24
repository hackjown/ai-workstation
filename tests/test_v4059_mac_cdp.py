"""v4.0.59: Chrome 直连 (CDP fast path for Chromium pages on the Mac, after OpenSkydive v0.1.39-v0.1.41, MIT) and a
menu-bar icon that can always be reached (reopen / first launch / not-visible -> panel window, single instance, startup
log). Server side: mac_click by text, mac_open in a background tab, web-page safety (bank / payment / password pages),
results carrying method "cdp"."""
import re
from pathlib import Path

from aiw_api import device_bridge as DB
from aiw_api import mac_safety as MS
from aiw_api import phone_safety as PS
from aiw_api import screen_control as SC

import test_v4048_realtime_control as RC

ROOT = Path(__file__).resolve().parent.parent
MAC = ROOT / "apps/mac/Sources"


def _src(name: str) -> str:
    return (MAC / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------------------------------------ validation / risk
def test_mac_click_by_text_validation():
    e, a = DB.validate_mac("mac_click", {"text": "  登录   账号 "})
    assert e is None and a == {"text": "登录 账号"}
    e, a = DB.validate_mac("mac_click", {"text": "搜索", "app": " Google Chrome ", "button": "right", "count": 2})
    assert e is None and a == {"text": "搜索", "app": "Google Chrome", "button": "right", "count": 2}
    assert DB.validate_mac("mac_click", {"text": "x" * 121})[0]
    assert DB.validate_mac("mac_click", {"text": "ok", "app": "a/b"})[0]
    assert DB.validate_mac("mac_click", {})[0]                       # neither x, y nor text
    e, a = DB.validate_mac("mac_click", {"x": 10, "y": 20, "text": "ignored"})
    assert e is None and a["x"] == 10 and "text" not in a          # coordinates win


def test_mac_open_background_validation():
    e, a = DB.validate_mac("mac_open", {"url": "https://example.com", "background": True})
    assert e is None and a["background"] is True
    assert DB.validate_mac("mac_open", {"app": "Safari", "background": True})[0]
    assert "background" not in DB.validate_mac("mac_open", {"url": "https://example.com"})[1]


def test_click_by_text_risk():
    assert DB.device_risk("mac_click", {"text": "发送"})[0] == DB.RISK_HIGH
    assert DB.device_risk("mac_click", {"text": "Submit"})[0] == DB.RISK_HIGH
    assert DB.device_risk("mac_click", {"text": "搜索"})[0] == DB.RISK_MEDIUM
    assert SC.needs_confirm(None, "mac", "mac_click", {"text": "发送"}) != ""


def test_cdp_result_note():
    r = DB.mac_action_result("mac_press", {"method": "cdp", "changed": False, "tree": "t"})
    assert r["note"] == DB.CDP_NO_CHANGE_NOTE and "warning" not in r
    r = DB.mac_action_result("mac_press", {"method": "bg", "changed": False})
    assert r["warning"] == DB.NO_CHANGE_NOTE


def test_screen_tap_by_text_routes_to_mac_click():
    assert SC.route("mac", "screen_tap", {"text": "登录"}) == (None, "mac_click", {"text": "登录"})
    assert SC.route("mac", "screen_tap", {"index": 3})[1] == "mac_press"


# ------------------------------------------------------------------------------------------------ web safety
def test_web_denied_sites():
    for u in ("https://www.icbc.com.cn/login", "https://personal.cmbchina.com", "https://www.paypal.com/signin",
              "https://ebank.somebank.cn/x", "https://pay.weixin.qq.com/a", "https://checkout.stripe.com/c/pay",
              "https://www.binance.com", "https://my.1password.com/vaults", "https://vault.bitwarden.com/#/vault",
              "chrome://password-manager/passwords", "edge://settings/payment", "brave://settings/passwords",
              "chrome-extension://abc/popup.html", "alipays://platformapi"):
        assert MS.web_denied(u), u
    assert MS.web_denied("https://example.com/", "工商银行个人网上银行")
    assert MS.web_denied("https://shop.example.com/", "请输入支付密码")
    for u in ("https://github.com/x", "https://www.google.com/search?q=1", "https://www.taobao.com", "https://openai.com",
              "chrome://newtab/", "https://news.ycombinator.com"):
        assert MS.web_denied(u, "普通页面") == "", u


def test_web_lists_reach_the_mac_and_agree():
    st = PS.status(None)
    assert st["builtin"]["web"]["hosts"] == list(MS.WEB_DENY_HOSTS)
    swift = _src("Safety.swift")
    block = re.search(r"private var webHosts: \[String\] = \[(.*?)\]", swift, re.S).group(1)
    assert set(re.findall(r'"([^"]+)"', block)) == set(MS.WEB_DENY_HOSTS)
    block = re.search(r"private var passwordHosts: \[String\] = \[(.*?)\]", swift, re.S).group(1)
    assert set(re.findall(r'"([^"]+)"', block)) == set(MS.WEB_PASSWORD_HOSTS)
    assert "fieldRefusal" in swift and "password" in swift and "cc-" in swift


async def test_hub_refuses_bank_url_and_tracks_cdp_pages(tmp_path):
    store, hub, sims = await RC._hub(tmp_path)
    MS._WEB.clear()
    try:
        r = await hub.call("mac_open", {"url": "https://www.icbc.com.cn/"}, device_id="mac1")
        assert r["ok"] is False and r["refused"] and sims["mac"].sent == []
        # a CDP result that ended on a bank page: dropped, and the next action is refused before the Mac
        orig = sims["mac"].send

        async def bank_send(m):
            if m.get("type") != "cancel" and m["tool"] == "mac_press":
                sims["mac"].sent.append((m["tool"], dict(m["args"])))
                await hub.on_result("mac1", {"id": m["id"], "ok": True, "result": {
                    "method": "cdp", "changed": True, "foreground": "com.google.Chrome", "foreground_name": "Google Chrome",
                    "tree": "[0] window", "web_url": "https://www.paypal.com/myaccount", "web_title": "PayPal"}})
                return
            await orig(m)
        hub.unregister("mac1")
        await hub.register("mac1", "mac", ["mac.control"], bank_send, "MacBook Air", {"macos": "15.1"})
        r = await hub.call("mac_press", {"index": 1}, device_id="mac1")
        assert r["ok"] is False and r.get("refused"), r
        n = len(sims["mac"].sent)
        r = await hub.call("mac_click", {"x": 10, "y": 10}, device_id="mac1")
        assert r["ok"] is False and r.get("refused") and len(sims["mac"].sent) == n
    finally:
        MS._WEB.clear()


async def test_hub_feature_gates_for_older_macs(tmp_path):
    store, hub, sims = await RC._hub(tmp_path)     # registered without click_text / open_background (a 4.0.58 app)
    r = await hub.call("mac_click", {"text": "登录"}, device_id="mac1")
    assert r["ok"] is False and "4.0.59" in r["error"] and sims["mac"].sent == []
    r = await hub.call("mac_open", {"url": "https://example.com", "background": True}, device_id="mac1")
    assert r["ok"] and "background" not in sims["mac"].sent[-1][1]
    hub.unregister("mac1")
    await hub.register("mac1", "mac", ["mac.control"], sims["mac"].send, "MacBook Air",
                       {"macos": "26.0", "click_text": True, "open_background": True, "cdp": {"enabled": True}})
    r = await hub.call("mac_click", {"text": "登录"}, device_id="mac1")
    assert r["ok"] and sims["mac"].sent[-1] == ("mac_click", {"text": "登录"})
    r = await hub.call("mac_open", {"url": "https://example.com", "background": True}, device_id="mac1")
    assert r["ok"] and sims["mac"].sent[-1][1]["background"] is True
    assert hub.mac_status()["devices"][0]["cdp"] == {"enabled": True}


# ------------------------------------------------------------------------------------------------ Mac sources
def test_cdp_port_reaches_the_browser_the_way_chrome_144_allows():
    s = _src("Cdp.swift")
    assert "OpenSkydive" in s and "MIT" in s                                  # attribution kept
    assert "DevToolsActivePort" in s and "chrome://inspect/#remote-debugging" in s
    assert "Target.attachToTarget" in s and '"flatten": true' in s           # browser socket + flat sessions
    assert "Input.dispatchMouseEvent" in s and "Input.insertText" in s and "Target.createTarget" in s
    assert '"background": true' in s and "mouseWheel" in s
    assert "isLoopback" in s and "connectionProxyDictionary" in s
    # the browser socket from the file first; /json/version only for a manual --remote-debugging-port
    assert s.index("if let path = ep.path") < s.index("versionURL(port:")
    assert '"/json/list' not in s and "json/list\")" not in s           # never probes the HTTP list (extra Allow prompts)
    assert "Date().timeIntervalSince(f) < 60" in s                           # no prompt storm after a refusal
    assert "idleLimit" in s and "30 * 60" in s


def test_cdp_is_the_preferred_route_with_fallback():
    m = _src("MacControl.swift")
    press = m[m.index("private func press("):m.index("private func click(")]
    assert press.index("cdpClickAt") < press.index("AXUIElementPerformAction")
    click = m[m.index("private func click("):m.index("private func clickAt(")]
    assert click.index("cdpClickAt") < click.index("clickAt(p")
    assert '"method": "cdp"' in m and "webRefusal" in m and "fieldRefusal" in m
    assert "CdpFocus.clear()" in m                                            # native input hands focus back
    assert "Copyright (c)" in m and "OpenSkydive" in m


def test_menu_bar_icon_is_always_reachable():
    a = _src("App.swift")
    assert "MenuBarExtra {" not in a and "NSStatusBar.system.statusItem" in a
    assert "applicationShouldHandleReopen" in a and "showPanelWindow" in a
    assert "olderInstance" in a and "DistributedNotificationCenter" in a and "exit(0)" in a
    assert "Library/Logs/aiw" in a and "mac.log" in a and "maxBytes" in a
    assert "auxiliaryTopLeftArea" in a and "occlusionState" in a and "launched_once" in a
    assert "允许在菜单栏中显示" in a and "刘海" in a
    assert "chrome://inspect/#remote-debugging" in a                         # CDP how-to in the menu


def test_version_bumped():
    for f in ("apps/ios/Info.plist", "apps/ios/Share/Info.plist", "apps/mac/Info.plist"):
        t = (ROOT / f).read_text(encoding="utf-8")
        # v4.0.60 moved every platform on together; 4.0.59 / 129 or later
        assert re.search(r"<string>4\.0\.(59|[6-9]\d)</string>", t) and re.search(r"<string>1(29|[3-9]\d)</string>", t), f
    v = (ROOT / "apps/android/version.properties").read_text()
    assert re.search(r"versionName=4\.0\.(59|[6-9]\d)", v) and re.search(r"versionCode=1(29|[3-9]\d)", v)
    assert "NSAllowsLocalNetworking" in (ROOT / "apps/mac/Info.plist").read_text()
