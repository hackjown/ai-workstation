"""v4.0.23 手机安全限制: AIW never operates banking / payment / securities / crypto / wallet apps, in any mode.

Server: DeviceHub._call refuses before dispatch (open_app / URL / Shortcut / any action while a denied app is in front /
payment screen / home-screen icon tap / Spotlight search), DeviceHub.on_result scrubs a denied app's tree or screenshot;
routines and phone recipes aimed at a denied app end before the phone is checked (so 自动解锁 never runs); a refused
replay step is not repaired and does not fall back to an agent task; the agent's iPhone Guard stops the task.
Phone: static checks that PhoneSafety.swift is wired into UIControl.run, DeviceBridge and 录制操作.
Web / iOS: 例程 card layout on a narrow screen, read-only 自动解锁 status, settings entries."""
import asyncio
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_PHONE_WAIT_SCALE"] = "0"
os.environ["AIW_PHONE_STEP_PAUSE"] = "0"

import pytest

from aiw_api import automation as AU
from aiw_api import automation_steps as ST
from aiw_api import device_bridge as DB
from aiw_api import phone_safety as SF
from aiw_api import phone_schedule as PSCH
from aiw_api import phone_steps as PS
from aiw_api.scheduler import Scheduler
from aiw_api.store import Store

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps" / "ios" / "Sources"
WEB = ROOT / "apps" / "web"
ALIPAY = "com.alipay.iphoneclient"
WECHAT = "com.tencent.xin"
SMZDM = "com.smzdm.client.ios"
PHONE = "iphone:sim"

WECHAT_CHAT = '[0] application "微信" (0,0,390,844)\n[1]   staticText "妈妈" (150,50,90,20)\n[2]   textField "" (20,780,300,40) tap'
WECHAT_PAY = ('[0] application "微信" (0,0,390,844)\n[1]   staticText "转账给 妈妈" (100,80,190,30)\n'
              '[2]   staticText "请输入支付密码" (100,300,190,30)\n[3]   button "1" (20,600,110,50) tap')


class SimPhone:
    """The phone on the far side of the real DeviceHub: answers each call through hub.on_result (the whole server path
    _call → precheck → _send → on_result → scrub runs). Keeps what it was sent."""

    def __init__(self, hub, fg="com.apple.springboard"):
        self.hub, self.fg, self.sent, self.wechat_tree = hub, fg, [], WECHAT_CHAT
        self.home = '[0] application "SpringBoard" (0,0,390,844)\n[1]   icon "支付宝" (20,100,60,60) tap\n' \
                    '[2]   icon "什么值得买" (100,100,60,60) tap\n[3]   searchField "搜索" (20,40,350,36) tap'

    def tree(self):
        if self.fg == "com.apple.springboard":
            return self.home
        if self.fg == WECHAT:
            return self.wechat_tree
        if self.fg == ALIPAY:
            return '[0] application "支付宝" (0,0,390,844)\n[1]   staticText "余额 12,345.67" (20,200,200,30)'
        return f'[0] application "{self.fg}" (0,0,390,844)\n[1]   button "签到" (330,50,50,30) tap\n[2]   staticText "签到成功"'

    async def send(self, m):
        self.sent.append((m["tool"], dict(m["args"])))
        tool, a = m["tool"], m["args"]
        if tool == "ui_lock_state":
            res = {"locked": False}
        elif tool == "ui_open_app":
            self.fg = a["bundle_id"]
            res = {"opened": True, "foreground": self.fg, "tree": self.tree(), "changed": True}
        elif tool == "ui_tree":
            res = {"text": self.tree(), "bundle_id": self.fg, "screen": [390, 844]}
        elif tool == "ui_screenshot":
            res = {"jpeg_b64": "AAAA", "width": 10, "height": 20, "scale": 1, "foreground": self.fg}
        elif tool == "ui_key" and a.get("key") == "home":
            self.fg = "com.apple.springboard"
            res = {"changed": True, "foreground": self.fg, "tree": self.tree()}
        else:
            res = {"changed": True, "foreground": self.fg, "tree": self.tree()}
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
            self.hub.on_result("sim", {"id": m["id"], "ok": True, "result": res})))


async def _hub(store, fg="com.apple.springboard"):
    SF._FG.clear(), SF._PAY.clear(), SF._AT.clear()
    hub = DB.DeviceHub(store, ttl=3)
    ph = SimPhone(hub, fg)
    await hub.register("sim", "ios", ["ui.control", "shortcuts.run"], ph.send, "iPhone")
    DB._HUBS[id(store)] = hub
    return hub, ph


def _refused(r):
    return isinstance(r, dict) and r.get("ok") is False and r.get("refused") and \
        "安全限制" in r.get("error", "") and r["error"].startswith("REFUSED")


class _Notifier:
    def __init__(self):
        self.sent = []

    async def notify(self, kind, title, body="", **kw):
        self.sent.append((kind, title, body))


class _LLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def complete(self, system, user, max_tokens):
        self.calls.append((system, user))
        a = self.answers.pop(0) if self.answers else {"steps": [], "reason": "修不了"}
        return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)


def _env(tmp_path, llm=None):
    store = Store(str(tmp_path / "p.db"))
    submitted = []

    async def submit(prompt, mid=None, **k):
        submitted.append((prompt, mid, k))
        return {"task": {"id": "t-agent", "thread_id": "thr-x"}}

    async def event_all(msg):
        return None
    sessions = SimpleNamespace(store=store, secrets=None, submit=submit, _event_all=event_all, cloud=None,
                               busy_session=lambda mid: None, computer=lambda mid: None,
                               settings=SimpleNamespace(artifacts_dir=str(tmp_path / "art")), listeners=[])
    notifier = _Notifier()
    sch = Scheduler(store, sessions, notifier)
    auto = AU.Automation(store, sessions, sch, None, notifier)
    auto.llm = llm
    sch.automation = auto
    return store, sessions, notifier, sch, auto, submitted


# ------------------------------------------------------------------ matching
def test_bundle_and_name_matching():
    for b in (ALIPAY, "com.icbc.iphoneclient", "cmb.pb", "com.cmbchina.cmblife", "com.ccb.anything", "com.unionpay.chsp",
              "com.jd.jrapp", "com.apple.Passbook", "com.apple.PassbookUIService", "com.yourcompany.PPClient",
              "net.kortina.labs.Venmo", "com.squareup.cash", "com.robinhood.release.Robinhood", "com.czzhao.binance",
              "io.metamask.MetaMask", "im.token.app", "com.chase", "com.bankofamerica.BofA", "com.wf.wellsfargomobile",
              "com.americanexpress.amexservice", "com.vilcsak.bitcoin2", "com.sixdays.trust"):
        assert SF.app_denied(b), b
    for b in (WECHAT, "com.tencent.mqq", "com.taobao.taobao4iphone", "com.360buy.jdmobile", "com.meituan.imeituan",
              SMZDM, "com.apple.Preferences", "com.apple.springboard", "com.example.purchase"):
        assert not SF.app_denied(b), b
    # name keyword match (frontmost app's localized name / open_app by name)
    for n in ("招商银行", "某某银行", "PayPal", "Apple Pay", "Google Pay", "数字钱包", "华泰证券", "股票通", "易方达基金",
              "京东金融", "XX理财", "信用卡管家", "币安交易所", "Bank of Foo", "Crypto Wallet", "SecuritiesPro Securities",
              "平安口袋银行", "发现精彩", "云闪付", "同花顺", "富途牛牛", "moomoo", "OKX", "Citi Mobile"):
        assert SF.name_denied(n), n
    for n in ("微信", "淘宝", "京东", "美团", "什么值得买", "Display", "Payload", "Purchase tracker", "股市", "设置"):
        assert not SF.name_denied(n), n
    # WeChat is exempt from the keyword rule (its payment screens are caught by the payment-screen check)
    assert not SF.app_denied(WECHAT, "微信支付") and SF.app_denied("com.unknown.app", "微信支付")
    assert SF.scheme_denied("alipays://platformapi/startapp") and SF.scheme_denied("weixin://wxpay/bizpayurl")
    assert not SF.scheme_denied("weixin://") and not SF.scheme_denied("https://alipay.com")
    assert SF.payment_ui(WECHAT_PAY) and not SF.payment_ui(WECHAT_CHAT)


# ------------------------------------------------------------------ every server tool path
async def test_open_app_and_url_refused_before_dispatch(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store)
    r = await hub.call("ui_open_app", {"bundle_id": ALIPAY}, device_id="sim")
    assert _refused(r) and "aiw 不会操作银行/支付/证券类 App" in r["error"]
    r = await hub.call("ui_open_app", {"bundle_id": "com.icbc.iphoneclient"}, device_id="sim")
    assert _refused(r)
    assert not any(t == "ui_open_app" for t, _ in ph.sent)          # nothing reached the phone
    # a deep link in any argument
    r = await hub._call("ui_tap", {"x": 1, "y": 2, "url": "alipays://platformapi/startapp?appId=20000056"}, 3, "sim",
                        False, cap="ui.control")
    assert _refused(r)
    # the log
    logs = store.kv_get("phone_safety_log")
    assert logs and any(x.get("app") == ALIPAY and "支付宝" in x["why"] for x in logs)
    # allowed app still works
    r = await hub.call("ui_open_app", {"bundle_id": SMZDM}, device_id="sim")
    assert r["ok"] and ph.fg == SMZDM


async def test_actions_and_reads_refused_while_denied_app_in_front(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store, fg=ALIPAY)          # the user left 支付宝 open
    # the first read reaches the phone, but its result (支付宝's tree with the balance) is scrubbed
    r = await hub.call("ui_tree", {}, device_id="sim")
    assert _refused(r) and "12,345" not in json.dumps(r, ensure_ascii=False)
    assert "12,345" not in hub.last_tree("sim") and "12,345" not in json.dumps(store.kv_get("ui_control_last"), ensure_ascii=False)
    n = len(ph.sent)
    # now every action / read / gesture is refused before dispatch
    for tool, a in (("ui_tap", {"x": 10, "y": 10}), ("ui_type", {"text": "100"}), ("ui_swipe", {"direction": "up"}),
                    ("ui_screenshot", {}), ("ui_tree", {}), ("ui_key", {"key": "back"})):
        assert _refused(await hub.call(tool, a, device_id="sim")), tool
    # 画面模式 gestures go through _call with cap="ui.control"
    for tool in ("ui_draw", "ui_drag", "ui_pinch"):
        assert _refused(await hub._call(tool, {"path": [[1, 1], [2, 2]]}, 3, "sim", False, cap="ui.control")), tool
    assert len(ph.sent) == n
    # home is always allowed (it leaves the app); afterwards things work again
    r = await hub.call("ui_key", {"key": "home"}, device_id="sim")
    assert r["ok"] and ph.fg == "com.apple.springboard"
    assert (await hub.call("ui_tree", {}, device_id="sim"))["ok"]


async def test_screenshot_of_denied_app_scrubbed(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store, fg=ALIPAY)
    r = await hub.call("ui_screenshot", {}, device_id="sim")
    assert _refused(r) and "jpeg_b64" not in json.dumps(r) and "AAAA" not in json.dumps(r)


async def test_home_screen_icon_and_spotlight_refused(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store)
    assert (await hub.call("ui_tree", {}, device_id="sim"))["ok"]   # SpringBoard with a 支付宝 icon
    assert _refused(await hub.call("ui_tap", {"index": 1}, device_id="sim"))
    assert (await hub.call("ui_tap", {"index": 2}, device_id="sim"))["ok"]   # 什么值得买 is fine
    ph.fg = "com.apple.springboard"
    await hub.call("ui_tree", {}, device_id="sim")
    assert _refused(await hub.call("ui_type", {"text": "支付宝"}, device_id="sim"))
    assert (await hub.call("ui_type", {"text": "什么值得买"}, device_id="sim"))["ok"]


async def test_shortcut_naming_denied_app_refused(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store)
    assert _refused(await hub.call("shortcut_run", {"name": "打开支付宝付款码"}, device_id="sim"))
    assert _refused(await hub.call("shortcut_run", {"name": "x", "input": "alipays://platformapi"}, device_id="sim"))
    assert not any(t == "shortcut_run" for t, _ in ph.sent)


async def test_all_auto_approve_mode_does_not_bypass(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.kv_set("models", {"iphone_auto_approve": "all", "ui_control_confirm": "task"})
    hub, ph = await _hub(store)
    tools = hub.tools(device_id="sim")
    r = await tools["device_ui_open_app"][1]({"bundle_id": ALIPAY})
    assert _refused(r)
    # the agent cannot smuggle its own extras / override
    r = await hub.call("ui_open_app", {"bundle_id": ALIPAY, "_deny_extra": {}, "safety": "off"}, device_id="sim")
    assert _refused(r)


async def test_wechat_ok_but_payment_screen_refused(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store)
    r = await hub.call("ui_open_app", {"bundle_id": WECHAT}, device_id="sim")
    assert r["ok"]
    assert (await hub.call("ui_tap", {"index": 2}, device_id="sim"))["ok"]
    ph.wechat_tree = WECHAT_PAY                       # the agent ended up on 转账 / 支付密码
    r = await hub.call("ui_tree", {}, device_id="sim")
    assert _refused(r) and "支付/转账界面" in r["error"] and "支付密码" not in hub.last_tree("sim")
    n = len(ph.sent)
    assert _refused(await hub.call("ui_type", {"text": "123456"}, device_id="sim"))
    assert _refused(await hub.call("ui_tap", {"index": 3}, device_id="sim"))
    assert len(ph.sent) == n


async def test_agent_guard_stops_task_on_refusal():
    from agent_runtime import phone as PH
    g = PH.Guard()
    note, stop = g.feed("device_ui_open_app", False, SF.refusal("不能打开 支付宝", "ui_open_app", ALIPAY))
    assert stop and "安全限制" in stop
    note, stop = g.feed("device_ui_tap", False, {"ok": False, "error": "REFUSED 安全限制：检测到支付/转账界面…"})
    assert stop
    assert g.feed("device_ui_tap", True, {"ok": True, "changed": True})[1] is None
    assert "安全限制" in PH.PROMPT and "com.alipay.iphoneclient" not in PH.PROMPT


# ------------------------------------------------------------------ routines / replay / repair
async def test_routine_aimed_at_denied_app_never_unlocks(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub, ph = await _hub(store)
    rid = store.insert("routines", {"name": "看余额", "prompt": "打开支付宝看看余额宝收益", "schedule": "daily 03:00",
                                    "machine_id": PHONE, "enabled": 1, "next_run": time.time() - 1})["id"]
    res = await sch.fire_routine(store.get("routines", rid))
    assert res["refused"] and not submitted
    assert ph.sent == []                                      # not even ui_lock_state / ui_unlock
    t = store.task(res["task"]["id"])
    assert t["status"] == "failed" and "安全限制" in t["result"] and "没有解锁手机" in t["result"]


async def test_phone_recipe_with_denied_app_refused_before_phone(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, _LLM())
    hub, ph = await _hub(store)
    out = PSCH.create_automation(auto, "领积分", [{"op": "open_app", "app": "招商银行"}, {"op": "tap", "label": "签到"}],
                                 "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    assert res["refused"] and ph.sent == [] and not submitted
    out2 = PSCH.create_automation(auto, "领积分2", [{"op": "open_app", "bundle_id": "com.cmbchina.cmblife"}], "none", PHONE)
    a = auto.get(out2["automation"]["id"])
    res = await PSCH.fire_recipe(auto, a, out2["routine"] or {"name": "领积分2", "machine_id": PHONE})
    assert res["refused"] and ph.sent == []


async def test_replay_refused_mid_run_no_repair_no_agent_fallback(tmp_path):
    llm = _LLM({"steps": [{"kind": "phone", "op": "open_app", "bundle_id": ALIPAY}], "reason": "换个 App"})
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path, llm)
    hub, ph = await _hub(store)
    # step 2 taps something that lands in a denied app; the next step is refused
    out = PSCH.create_automation(auto, "签到", [{"op": "open_app", "bundle_id": SMZDM}, {"op": "tap", "label": "签到"},
                                                {"op": "tap", "label": "签到"}], "none", PHONE)
    a = auto.get(out["automation"]["id"])
    orig = ph.send

    async def to_alipay(m):
        if m["tool"] == "ui_tap":
            ph.fg = ALIPAY
        await orig(m)
    hub.online["sim"]["send"] = to_alipay
    res = await PSCH.fire_recipe(auto, a, {"name": "签到", "machine_id": PHONE})
    assert res.get("refused") and not submitted and llm.calls == []
    t = store.task(res["task"]["id"])
    assert "安全限制" in t["result"]


async def test_repair_step_into_denied_app_ends_run(tmp_path):
    llm = _LLM({"steps": [{"kind": "phone", "op": "open_app", "bundle_id": ALIPAY}], "reason": "去支付宝"})
    store = Store(str(tmp_path / "r.db"))
    hub, ph = await _hub(store)
    drv = PS.PhoneDriver(hub, "sim", ttl=3)
    rp = PS.PhoneReplayer(drv, {}, {}, llm=llm, name="x")
    out = await rp.run([{"kind": "phone", "op": "open_app", "bundle_id": SMZDM},
                        {"kind": "phone", "op": "tap", "label": "不存在的按钮"}])
    assert not out["ok"] and out.get("refused") and SF.is_refusal(out["error"])
    assert not any(t == "ui_open_app" and a.get("bundle_id") == ALIPAY for t, a in ph.sent)


async def test_recording_drops_denied_snapshots(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    recs = PSCH.Recordings(store, sessions)
    rec = recs.create("x")
    recs.add(rec["id"], [{"t": 1, "bundle_id": ALIPAY, "tree": "余额 999"},
                         {"t": 2, "bundle_id": WECHAT, "tree": WECHAT_PAY},
                         {"t": 3, "bundle_id": SMZDM, "tree": '[1] button "签到"'}])
    snaps = recs.get(rec["id"])["snapshots"]
    assert [s["bundle_id"] for s in snaps] == [SMZDM]


# ------------------------------------------------------------------ user additions (add-only)
async def test_user_additions_and_builtins_not_removable(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    hub, ph = await _hub(store)
    assert (await hub.call("ui_open_app", {"bundle_id": "com.example.mybank"}, device_id="sim"))["ok"]
    SF.add_extra(store, bundle_id="com.example.mybank")
    SF.add_extra(store, name="某某记账")
    assert _refused(await hub.call("ui_open_app", {"bundle_id": "com.example.mybank"}, device_id="sim"))
    assert SF.name_denied("某某记账 Pro", store)
    # the phone gets the additions with each ui call (and the model can't set them)
    await hub.call("ui_key", {"key": "home"}, device_id="sim")
    assert ph.sent[-1][1].get("_deny_extra", {}).get("bundles") == ["com.example.mybank"]
    with pytest.raises(PermissionError):
        SF.remove_extra(store, bundle_id=ALIPAY)
    with pytest.raises(PermissionError):
        SF.remove_extra(store, name="招商银行")
    SF.remove_extra(store, bundle_id="com.example.mybank")
    assert not SF.bundle_denied("com.example.mybank", store)
    # wiping the kv cannot remove built-ins
    store.kv_set("phone_safety_extra", {"bundles": [], "names": []})
    store.kv_set("models", {"phone_safety": "off", "ui_control_confirm": "task", "iphone_auto_approve": "all"})
    assert SF.app_denied(ALIPAY, "", store) and _refused(await hub.call("ui_open_app", {"bundle_id": ALIPAY}, device_id="sim"))


def test_safety_endpoints(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    store = Store(str(tmp_path / "e.db"))
    app = FastAPI()
    SF.mount(app, store, lambda: None)
    c = TestClient(app)
    s = c.get("/api/phone/safety").json()
    assert ALIPAY in s["builtin"]["bundles"] and "支付宝" in s["builtin"]["names"] and s["text"] == SF.REFUSED_TEXT
    assert c.post("/api/phone/safety/extra", json={"name": "某某理财"}).json()["names"] == ["某某理财"]
    assert c.post("/api/phone/safety/extra", json={"bundle_id": "bad id!"}).status_code == 400
    assert c.delete("/api/phone/safety/extra", params={"bundle_id": ALIPAY}).status_code == 403
    assert c.delete("/api/phone/safety/extra", params={"name": "某某理财"}).json()["names"] == []


def test_phone_apps_list_hides_denied():
    assert "支付宝" in PS.APPS   # the name still resolves (so it can be refused), but is not offered


# ------------------------------------------------------------------ phone-side enforcement (static)
def test_swift_phone_side_enforcement():
    sf = (IOS / "PhoneSafety.swift").read_text()
    for b in ("com.alipay.iphoneclient", "com.icbc.iphoneclient", "cmb.pb", "com.apple.Passbook", "com.unionpay.chsp",
              "com.yourcompany.PPClient", "com.czzhao.binance", "com.chase"):
        assert f'"{b}"' in sf, b
    for name in ("工商银行", "建设银行", "农业银行", "中国银行", "交通银行", "招商银行", "掌上生活", "邮储银行", "中信银行",
                 "光大银行", "民生银行", "浦发银行", "兴业银行", "平安口袋银行", "华夏银行", "广发银行", "发现精彩", "北京银行",
                 "上海银行", "宁波银行", "江苏银行", "微众银行", "网商银行", "支付宝", "云闪付", "京东金融", "翼支付", "度小满",
                 "PayPal", "Venmo", "Cash App", "Zelle", "同花顺", "东方财富", "富途牛牛", "老虎证券", "华泰证券", "国泰君安",
                 "中信证券", "招商证券", "雪球", "Robinhood", "Schwab", "Fidelity", "IBKR", "Binance", "OKX", "Coinbase",
                 "MetaMask", "imToken", "Trust Wallet", "Chase", "Bank of America", "Wells Fargo", "Citi", "Capital One", "Amex"):
        assert f'"{name}"' in sf and f'"{name}"' in (ROOT / "services/api/aiw_api/phone_safety.py").read_text(), name
    for kw in ("银行", "支付", "钱包", "证券", "股票", "基金", "金融", "理财", "信用卡", "交易所", "securities", "broker", "crypto"):
        assert kw in sf
    for p in ("支付密码", "确认付款", "输入密码", "转账", "提现", "塞钱进红包", "指纹支付", "面容支付"):
        assert p in sf
    assert "安全限制：aiw 不会操作银行/支付/证券类 App" in sf and "REFUSED" in sf
    assert "LSApplicationProxy" in sf and "localizedName" in sf          # frontmost app's localized name
    assert "_deny_extra" in sf and "func remember" in sf                 # user additions (add-only)
    ui = (IOS / "UIControl.swift").read_text()
    run = ui[ui.index("func run(_ tool: String"):ui.index("static let actionTools")]
    assert "PhoneSafety.precheck(tool, a, front: { self.frontBundle() })" in run and "throw Fail(msg: why)" in run
    db = (IOS / "DeviceBridge.swift").read_text()
    h = db[db.index("private func handle("):db.index("static func number(")]
    assert h.index("PhoneSafety.precheckCall(tool, args)") < h.index("try await self.run(tool, args, ticket: ticket)")
    assert h.index("PhoneSafety.refusal(tool: tool, result: r)") < h.index('"ok": true, "result": r')
    rec = (IOS / "PhoneSchedule.swift").read_text()
    assert "PhoneSafety.frontDenied" in rec and "deniedAt" in rec and "PhoneSafety.paymentUI" in rec
    # the precheck covers open_app / URL schemes and the frontmost app for every other ui tool
    pre = sf[sf.index("static func precheck("):sf.index("static func precheckCall(")]
    assert "ui_open_app" in pre and "schemeDenied" in pre and "frontDenied(fg)" in pre and '"home"' in pre


def test_no_passcode_field_on_web_or_server():
    js = (WEB / "phonesched.js").read_text()
    assert "自动解锁需在 iPhone 的 aiw App 里设置：例程 › 📱 手机自动化 › 自动解锁与后台保活" in js
    assert not re.search(r'<input[^>]*(password|passcode|密码)', js) and 'type="password"' not in js
    assert "/api/ui_control" in js and "auto_unlock" in js and "keepalive" in js
    src = (ROOT / "services/api/aiw_api/phone_safety.py").read_text()
    assert not re.search(r"passcode\s*[:=]|\"passcode\"|unlock_code|lock_code", src)   # no secret is ever handled here


# ------------------------------------------------------------------ web layout + iOS entries
def test_web_routines_layout_css():
    css = (WEB / "routines.css").read_text()
    assert '<link rel="stylesheet" href="routines.css" />' in (WEB / "index.html").read_text()
    m = css[css.index("@media (max-width: 760px)"):]
    assert "#v-routines .item { flex-wrap: wrap; }" in m and "flex: 1 1 100%" in m      # buttons on their own row
    assert "#v-routines .item .grow { min-width: 0; }" in css
    assert "text-overflow: ellipsis" in css and ".ps-steps li" in css
    js = (WEB / "phonesched.js").read_text()
    assert "function stepsList(" in js and "…共 ${steps.length} 步" in js
    assert '<div class="muted">${esc((a.steps || []).join(" → "))}</div>' not in js


def test_ios_settings_entries():
    st = (IOS / "SettingsView.swift").read_text()
    assert "PhoneAutomationSettingsView()" in st and "📱 手机自动化 / 例程" in st
    pe = (IOS / "PhoneEntries.swift").read_text()
    assert "RoutineSheet(" in pe and "PhoneAutomationSection()" in pe and "AutoUnlockSettingsView()" in pe
    db = (IOS / "DeviceBridge.swift").read_text()
    caps = db[db.index("struct DeviceCapsView"):db.index("struct IPhoneAutoApproveSection")]
    assert "AutoUnlockEntrySection()" in caps and "PhoneSafetyNoteSection()" in caps
    pc = (IOS / "PhoneControl.swift").read_text()
    assert "AutoUnlockEntrySection()" in pc[pc.index("struct PhoneControlSettingsView"):]
    for f in ("AutoUnlock.swift", "KeepAliveFallback.swift"):
        t = (IOS / f).read_text()
        assert "设置 › 例程" not in t and "设置 › 📱 手机自动化 / 例程 › 自动解锁与后台保活" in t
