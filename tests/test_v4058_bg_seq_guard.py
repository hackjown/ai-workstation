"""v4.0.58 (second half): SkyLight background scroll and the Electron default (OpenSkydive v0.1.22), per-target safety
for background input (OpenSkydive #65), frame seq with stale-index refusal and a polling after(), and the iOS
keep-alive watcher's heartbeat log and scheduled wake."""
import asyncio
import hashlib
import re
from pathlib import Path

from aiw_api import device_bridge as DB
from aiw_api import mac_safety as MS
from aiw_api import screen_control as SC

import test_v4048_realtime_control as RC

ROOT = Path(__file__).resolve().parent.parent
MAC = ROOT / "apps/mac/Sources"
IOS = ROOT / "apps/ios"


def _src(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ------------------------------------------------------------------------------------------- 1. background scroll
def test_skylight_scroll_port():
    sl = _src(MAC / "SkyLight.swift")
    assert "enum SkyLightScroll" in sl and "enum ScrollPlan" in sl
    assert "scrollWheelEvent2Source: source, units: .pixel" in sl
    assert "(40, Int64(pid)), (51, Int64(windowID)), (91, Int64(windowID)), (92, Int64(windowID))" in sl
    assert "postActivation(pid: pid, windowID: windowID, active: true)" in sl
    assert "OpenSkydive v0.1.22" in sl and "MIT License" in sl


def _ticks(direction: str, pixels: int):
    """Python mirror of ScrollPlan.ticks (kept in step with SkyLight.swift)."""
    total = max(1, min(4000, pixels))
    steps = max(1, (total + 59) // 60)
    sign = 1 if direction in ("up", "left") else -1
    out, left = [], total
    for i in range(steps):
        mag = (left + (steps - i) - 1) // (steps - i)
        left -= mag
        out.append((sign * mag, 0) if direction in ("left", "right") else (0, sign * mag))
    return out


def test_scroll_plan_ticks():
    t = _ticks("down", 200)
    assert len(t) == 4 and sum(dy for _, dy in t) == -200 and all(abs(dy) <= 60 for _, dy in t)
    assert sum(dx for dx, _ in _ticks("right", 130)) == -130
    assert _ticks("up", 10) == [(0, 10)]
    assert "let steps = max(1, (total + maxTick - 1) / maxTick)" in _src(MAC / "SkyLight.swift")


def test_mac_scroll_routes_and_validation():
    mc = _src(MAC / "MacControl.swift")
    assert 'SkyLightScroll.scroll(pid: t.pid' in mc and 'useSkyLight(pid: t.pid)' in mc
    for m in ('"method": "sl"', '"method": "sl+real"', '"method": "real"'):
        assert m in mc
    e, a = DB.validate_mac("mac_scroll", {"direction": "down", "x": 10, "y": 20, "pointer": "real"})
    assert e is None and a["pointer"] == "real"
    assert "pointer" not in DB.validate_mac("mac_scroll", {"direction": "down", "pointer": "real"})[1]
    assert "pointer" in DB.TOOLS["mac_scroll"][3]


# ------------------------------------------------------------------------------------------- 2. Electron default
def test_skylight_mode_default_auto_with_off_switch():
    mc = _src(MAC / "MacControl.swift")
    assert 'static let skylightModes = ["auto", "all", "off"]' in mc
    assert 'return "auto"' in mc and '"skylight_mode"' in mc
    assert 'old ? "all" : "off"' in mc                       # the earlier on/off switch is migrated
    assert "Obsidian" in mc and "Discord" in mc              # the reason is written down
    assert 'case "auto": return SkyLight.isChromium(pid: pid)' in mc
    app = _src(MAC / "App.swift")
    assert 'Picker("SkyLight 后台路线"' in app and '.tag("auto")' in app and '.tag("off")' in app
    assert "自动（Chrome / Electron）" in app
    sl = _src(MAC / "SkyLight.swift")
    assert "electron.icns" in sl and "Helper (Renderer).app" in sl and "executableURL" in sl
    assert '"skylight": SkyLight.available ? MacControl.shared.skylightMode' in _src(MAC / "Bridge.swift")


# ------------------------------------------------------------------------------------------- 3. per-target safety
def test_bg_target_list_server_and_mac_agree():
    sw = _src(MAC / "Safety.swift")
    m = re.search(r"bgOnlyBundles: Set<String> = \[(.*?)\]", sw, re.S)
    mac = set(re.findall(r'"([^"]+)"', m.group(1)))
    assert mac == set(MS.BG_ONLY_BUNDLES)
    for s in ("func targetRefusal(_ app: NSRunningApplication)", "appDenied(bundle: b, name: n)", "密码管理器或终端"):
        assert s in sw
    mc = _src(MAC / "MacControl.swift")
    assert "Safety.shared.targetRefusal(t.app)" in mc          # mac_type / mac_key with app
    assert "try refuseTarget(at: p)" in mc                     # clicks and scrolls at a point


def test_bg_target_denied_names():
    for n in ("1Password", "Terminal", "终端", "com.apple.Terminal", "iTerm2", "钥匙串访问", "Bitwarden.app"):
        assert MS.bg_target_denied(n), n
    for n in ("Cursor", "Slack", "Google Chrome", "", "微信"):
        assert not MS.bg_target_denied(n), n


async def test_server_refuses_background_input_to_denied_targets(tmp_path):
    store, hub, sims = await RC._hub(tmp_path)
    for tool, args in (("mac_type", {"text": "x", "app": "1Password"}), ("mac_key", {"keys": "cmd+v", "app": "Terminal"}),
                       ("mac_type", {"text": "x", "app": "支付宝"}), ("mac_key", {"keys": "return", "app": "招商银行"})):
        r = await hub.call(tool, args, device_id="mac1")
        assert r["ok"] is False and r["refused"] and r["error"].startswith("REFUSED"), (tool, args, r)
    assert sims["mac"].sent == []
    ok = await hub.call("mac_type", {"text": "hi", "app": "Cursor"}, device_id="mac1")
    assert ok["ok"] and sims["mac"].sent[-1][1]["app"] == "Cursor"


# ------------------------------------------------------------------------------------------- 4. frame seq
def _seq(tree: str) -> str:
    return hashlib.sha1(tree.encode()).hexdigest()[:8]


class SeqMac(RC.SimMac):
    """A Mac app that puts `seq` on every tree and refuses an index action whose seq is not the current one."""

    async def send(self, m):
        if m.get("type") == "cancel":
            return await super().send(m)
        a = m.get("args") or {}
        if a.get("seq") and a.get("index") is not None and a["seq"] != _seq(self.tree):
            self.sent.append((m["tool"], dict(a)))
            res = {"id": m["id"], "ok": False, "error": "STALE 画面已经变了（序号 x → y），这一步没有执行"}
        else:
            self.sent.append((m["tool"], dict(a)))
            body = {"changed": True, "foreground": self.fg, "foreground_name": self.name, "tree": self.tree,
                    "seq": _seq(self.tree)}
            if m["tool"] == "mac_tree":
                body["screen"] = [1440, 900]
            res = {"id": m["id"], "ok": True, "result": body}
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.hub.on_result(self.did, res)))


async def _seq_hub(tmp_path):
    RC._clear_safety()
    from aiw_api.store import Store
    store = Store(str(tmp_path / "seq.db"))
    hub = DB.DeviceHub(store, ttl=3)
    mac = SeqMac(hub)
    await hub.register("mac1", "mac", ["mac.control"], mac.send, "MacBook Air", {"macos": "15.1"})
    return store, hub, mac


def test_seq_validation():
    e, a = DB.validate_mac("mac_press", {"index": 3, "seq": "ABCD1234"})
    assert e is None and a["seq"] == "abcd1234"
    assert DB.validate_mac("mac_press", {"index": 3, "seq": "xyz!"})[0]
    assert "seq" not in DB.validate_mac("mac_type", {"text": "a", "seq": "abcd1234"})[1]     # no index, no seq
    assert DB.validate_mac("mac_type", {"text": "a", "index": 1, "seq": "abcd1234"})[1]["seq"] == "abcd1234"
    assert DB.validate_ui("ui_tap", {"index": 2, "seq": "0badf00d"})[1]["seq"] == "0badf00d"
    assert "seq" not in DB.validate_ui("ui_tap", {"x": 1, "y": 2, "seq": "0badf00d"})[1]
    assert DB.validate_ui("ui_type", {"text": "a", "index": 0, "seq": "0badf00d"})[1]["seq"] == "0badf00d"


async def test_hub_fills_seq_and_returns_new_tree_when_stale(tmp_path):
    store, hub, mac = await _seq_hub(tmp_path)
    r = await hub.call("mac_tree", {}, device_id="mac1")
    assert r["ok"] and hub.last_seq("mac1") == _seq(RC.MAC_TREE)
    r = await hub.call("mac_press", {"index": 3}, device_id="mac1")
    assert r["ok"] and mac.sent[-1] == ("mac_press", {"index": 3, "seq": _seq(RC.MAC_TREE)})
    new = '[0] window "结果" (0,0,1440,900)\n[1]  link "第一条" (10,10,50,20) tap'
    mac.tree = new                                   # the page changed behind the model's back
    r = await hub.call("mac_press", {"index": 1}, device_id="mac1")
    assert r["ok"] is False and r["stale"] and "画面已经变了" in r["error"]
    assert r["tree"] == new and r["seq"] == _seq(new) and r["result"]["tree"] == new
    assert hub.last_seq("mac1") == _seq(new)
    r = await hub.call("mac_press", {"index": 1}, device_id="mac1")   # retried on the new tree: runs
    assert r["ok"] and mac.sent[-1][1]["seq"] == _seq(new)


async def test_no_seq_from_device_means_no_check(tmp_path):
    store, hub, sims = await RC._hub(tmp_path)          # the older Mac app: trees without seq
    await hub.call("mac_tree", {}, device_id="mac1")
    assert hub.last_seq("mac1") == ""
    r = await hub.call("mac_press", {"index": 3}, device_id="mac1")
    assert r["ok"] and sims["mac"].sent[-1] == ("mac_press", {"index": 3})


async def test_screen_tool_hears_the_new_tree_on_stale(tmp_path):
    store, hub, mac = await _seq_hub(tmp_path)
    DB._HUBS[id(store)] = hub
    store.kv_set("models", {"omni_screen_control": "on", "omni_screen_fps": "2", "omni_screen_mac_fps": "2"})

    async def send_frame(b64):
        return True

    async def send_ctx(text):
        return True
    sc = SC.ScreenControl(store, hub, send_frame, send_ctx)
    await sc.start("mac")
    await hub.call("mac_tree", {}, device_id="mac1")
    mac.tree = '[0] window "结果" (0,0,1440,900)\n[1]  link "第一条" (10,10,50,20) tap'
    out = await sc.run_tool("screen_tap", {"index": 1, "confirmed": True})
    assert "画面已经变了" in out and "【屏幕控件】" in out and "第一条" in out
    await sc.close()


def test_mac_and_ios_device_side_seq():
    mc = _src(MAC / "MacControl.swift")
    assert '"seq": seq]' in mc and "static func seqOf(" in mc and 'throw MacError("STALE ' in mc
    assert "try checkSeq(seq)" in mc and 'try checkSeq(a.s("seq"))' in mc
    ui = _src(IOS / "Sources/UIControl.swift")
    assert "static func seqOf(_ nodes: [Node], fg: String)" in ui and 'Fail(msg: "STALE ' in ui
    assert ui.count("try checkSeq(a)") == 2 and 'out["seq"] = Self.seqOf(' in ui
    assert DB.STALE_MARK == "STALE"


def test_after_polls_instead_of_fixed_sleep():
    mc = _src(MAC / "MacControl.swift")
    body = mc[mc.index("private func after("):mc.index("private static func key(")]
    assert "150_000_000" in body and "80_000_000" in body and "ceiling" in body
    assert "Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))" not in body
    assert '"settle_ms"' in body


# ------------------------------------------------------------------------------------------- 5. watcher heartbeat
def test_guardian_heartbeat_and_scheduled_wake():
    m = _src(IOS / "Helper/aiwhelper.m")
    for s in ("/tmp/aiw-guard-log", "AIW_GUARD_LOG_MAX", "IOPMSchedulePowerEvent", "IOPMCancelScheduledPowerEvent",
              "dispatch_walltime", "PreventUserIdleSystemSleep", "IOPSCopyPowerSourcesInfo", "守护停了", "心跳 aiw="):
        assert s in m, s
    loop = m[m.index("static int cmdKeepaliveWatch"):m.index("static int cmdCallrecProcs")]
    assert "sleep(30);" not in loop.replace("guardSleep(30);", "")
    assert "guardCancelWake();" in loop and "guardAwakeBegin(" in loop
    assert "com.apple.iokit.wakerequest" in _src(IOS / "Helper/entitlements.plist")
    assert "KeepAlive.guardHeartbeats()" in _src(IOS / "Sources/AutoUnlock.swift")
    assert "static func guardHeartbeats(" in _src(IOS / "Sources/UIControl.swift")
