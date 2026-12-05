"""v4.0.22 可选自动解锁 + 后台保活兜底.

Server: a scheduled phone run on a locked phone asks the phone to unlock itself (ui_unlock, no arguments) only when the
phone reports 自动解锁 on; a failed unlock still fails fast with 「手机已锁屏，无法执行」 and the reason; nothing the server
sends, stores or logs ever carries a passcode. iOS (static): the passcode is a Keychain item that is
AfterFirstUnlockThisDeviceOnly and not synchronizable, never logged / in UserDefaults / in 排查信息; the unlock checks the
title, all ten digit keys and that entry has not started, and never retries; the keep-alive falls back to location while
the silent audio loop is interrupted; Info.plist carries the location background mode and usage strings; the
call-block entitlements are untouched."""
import json
import logging
import os
import plistlib
import re
import time
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_PHONE_WAIT_SCALE"] = "0"
os.environ["AIW_PHONE_STEP_PAUSE"] = "0"

from aiw_api import device_bridge as DB
from aiw_api import phone_schedule as PSCH
from aiw_api import phone_steps as PS

from test_v4022_phone_schedule import EXAMPLE, FakePhone, _env, _noop, PHONE

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios"
SECRET = "246810"


class LockedPhone(FakePhone):
    """Locked; 自动解锁 on/off/needs_first_unlock as the phone reports it; ui_unlock succeeds or not."""

    def __init__(self, store, au_status="on", unlock_ok=True, reason="still_locked", typed=True, in_lock=True):
        super().__init__(store, locked=True)
        self.au_status, self.unlock_ok, self.reason, self.typed, self.in_lock = au_status, unlock_ok, reason, typed, in_lock

    def au(self):
        return {"enabled": self.au_status == "on", "status": self.au_status, "text": "自动解锁：" + self.au_status}

    async def _call(self, tool, args, ttl, device_id, fast, cap=None):
        if tool == "ui_lock_state":
            self.calls.append((tool, dict(args or {})))
            res = {"locked": self.locked, "screen_on": True}
            if self.in_lock:
                res["auto_unlock"] = self.au()
            return {"ok": True, "result": res}
        if tool == "ui_unlock":
            self.calls.append((tool, dict(args or {})))
            assert cap == "ui.control"
            if self.unlock_ok:
                self.locked = False
                return {"ok": True, "result": {"ok": True, "unlocked": True, "typed": True}}
            return {"ok": True, "result": {"ok": False, "unlocked": False, "reason": self.reason, "typed": self.typed,
                                           "error": "输入密码后手机仍是锁屏：自动解锁已暂停（不会再试）"}}
        return await super()._call(tool, args, ttl, device_id, fast, cap)


async def _locked(store, features=None, **kw):
    hub = LockedPhone(store, **kw)
    await hub.register("ts", "ios", ["ui.control"], _noop, "巨魔 iPhone", features or {})
    DB._HUBS[id(store)] = hub
    return hub


def _no_secret(*blobs):
    for b in blobs:
        s = b if isinstance(b, str) else json.dumps(b, ensure_ascii=False, default=str)
        assert SECRET not in s
        assert '"passcode"' not in s.lower()   # no passcode field anywhere


# ------------------------------------------------------------------ server
async def test_locked_with_auto_unlock_on_unlocks_then_runs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = await _locked(store, au_status="on", unlock_ok=True)
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    tools = [c[0] for c in hub.calls]
    assert tools[:3] == ["ui_lock_state", "ui_unlock", "ui_lock_state"], tools
    assert tools.count("ui_unlock") == 1
    unlock_args = [a for t, a in hub.calls if t == "ui_unlock"][0]
    assert unlock_args == {}                                   # the request carries nothing
    assert [a for t, a in hub.calls if t == "ui_lock_state"][1] == {"wake": False}
    assert "ui_open_app" in tools                               # the replay went on after the unlock
    row = store.get("routines", out["routine"]["id"])
    t = store.task(row["last_task_id"])
    assert t["status"] == "succeeded"
    _no_secret(hub.calls, caplog.text, store.kv_get("devices", []), t)


async def test_locked_unlock_fails_fast_with_reason_and_no_retry(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = await _locked(store, au_status="on", unlock_ok=False)
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    tools = [c[0] for c in hub.calls]
    assert tools == ["ui_lock_state", "ui_unlock"], tools        # exactly one attempt, nothing else on the phone
    assert res["locked"] and res["phone_error"].startswith(PS.LOCKED_TEXT) and "自动解锁没有成功" in res["phone_error"]
    t = store.task(res["task"]["id"])
    assert t["status"] == "failed" and PS.LOCKED_TEXT in t["result"] and "不会再试" in t["result"]
    assert notifier.sent[-1][0] == "failed"
    # a plain routine (agent task) on the same phone: one more single attempt, no agent task queued
    rid = store.insert("routines", {"name": "签到", "prompt": "打开什么值得买签到", "schedule": "daily 03:00",
                                    "machine_id": PHONE, "enabled": 1, "next_run": time.time() - 1})["id"]
    res2 = await sch.fire_routine(store.get("routines", rid))
    assert res2["locked"] and not submitted
    assert [c[0] for c in hub.calls].count("ui_unlock") == 2
    _no_secret(hub.calls, caplog.text, t, notifier.sent)


async def test_locked_auto_unlock_off_keeps_old_behaviour(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = await _locked(store, au_status="off")
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    assert [c[0] for c in hub.calls] == ["ui_lock_state"]
    assert res["locked"] and res["phone_error"] == "手机已锁屏，无法执行"
    t = store.task(res["task"]["id"])
    assert "自动解锁" in t["result"]                              # LOCK_HELP names the new option


async def test_needs_first_unlock_is_reported_not_attempted(tmp_path):
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = await _locked(store, au_status="needs_first_unlock")
    chk = await PSCH.check_phone(store, PHONE)
    assert not chk["ok"] and "重启后还没有手动解锁" in chk["error"]
    assert [c[0] for c in hub.calls] == ["ui_lock_state"]


async def test_auto_unlock_state_from_hello_features(tmp_path):
    """an app whose lock answer has no auto_unlock field: the hello features decide"""
    store, *_ = _env(tmp_path)
    hub = await _locked(store, features={"auto_unlock": {"enabled": True, "status": "on", "text": "自动解锁：已开启"}},
                        in_lock=False, unlock_ok=True)
    chk = await PSCH.check_phone(store, PHONE)
    assert chk["ok"] and chk.get("unlocked") is True
    assert [c[0] for c in hub.calls] == ["ui_lock_state", "ui_unlock", "ui_lock_state"]
    st = hub.ui_status()
    assert st["devices"][0]["auto_unlock"]["status"] == "on"


async def test_manual_check_endpoint_does_not_unlock_by_default(tmp_path):
    store, *_ = _env(tmp_path)
    hub = await _locked(store, au_status="on")
    chk = await PSCH.check_phone(store, PHONE, unlock=False)
    assert not chk["ok"] and chk["locked"] and [c[0] for c in hub.calls] == ["ui_lock_state"]
    src = (ROOT / "services/api/aiw_api/phone_schedule.py").read_text()
    assert 'unlock=bool((body or {}).get("unlock", False))' in src


async def test_old_app_without_ui_unlock(tmp_path):
    store, *_ = _env(tmp_path)

    class Old(LockedPhone):
        async def _call(self, tool, args, ttl, device_id, fast, cap=None):
            if tool == "ui_unlock":
                self.calls.append((tool, {}))
                return {"ok": False, "error": "这台手机不支持 ui_unlock"}
            return await super()._call(tool, args, ttl, device_id, fast, cap)
    hub = Old(store, au_status="on")
    await hub.register("ts", "ios", ["ui.control"], _noop, "巨魔 iPhone")
    DB._HUBS[id(store)] = hub
    chk = await PSCH.check_phone(store, PHONE)
    assert not chk["ok"] and chk["error"].startswith(PS.LOCKED_TEXT) and chk["unlock"]["reason"] == "unsupported"


def test_ui_unlock_is_not_an_agent_tool():
    assert "ui_unlock" not in DB.TOOLS and "ui_unlock" not in DB.UI_TOOLS


# ------------------------------------------------------------------ iOS static checks
def _swift(name):
    return (IOS / "Sources" / name).read_text()


def test_keychain_item_is_this_device_only_and_not_synced():
    s = _swift("AutoUnlock.swift")
    assert "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly" in s
    assert "kSecAttrSynchronizable as String: kCFBooleanFalse" in s
    assert "kSecAttrAccessibleAlways" not in s and "kSecAttrAccessibleAfterFirstUnlock\n" not in s
    assert "errSecInteractionNotAllowed" in s and "需要首次解锁" in s
    # stored nowhere else
    assert not re.search(r"UserDefaults[^\n]*(code|pass)\b", s)
    ent = plistlib.loads((IOS / "entitlements.plist").read_bytes())
    assert ent.get("keychain-access-groups") == ["com.hackjown.aiworkstation"]


def test_passcode_never_logged_or_sent():
    s = _swift("AutoUnlock.swift")
    for line in s.splitlines():
        if re.search(r"AiwDiag\.log|NSLog|print\(|os_log|Logger", line):
            assert not re.search(r"\\\((pass|code|pts|keys)\b", line), line
            assert "pass.count" not in line, line
    # what the server sees is the status only
    rep = re.search(r"var report: \[String: Any\] \{(.*?)\n    \}", s, re.S).group(1)
    assert "AutoUnlockKeychain.load" not in rep and '"enabled"' in rep and '"status"' in rep
    # the 自检 text reads no secret
    sc = re.search(r"static func selfCheck\(\) -> String \{(.*?)\n    \}", s, re.S).group(1)
    assert "AutoUnlockKeychain.load" not in sc
    # the secret is read in exactly one place
    assert s.count("AutoUnlockKeychain.load()") == 1
    db = _swift("DeviceBridge.swift")
    assert '"ui_unlock"' in db and "AutoUnlock.shared.attempt()" in db and "AutoUnlock.shared.report" in db
    # rawTaps returns nothing (no tap points travel back in a result)
    ui = _swift("UIControl.swift")
    assert "func rawTaps(_ pts: [CGPoint], gap: Double = 0.22) async throws {" in ui


def test_unlock_flow_checks_before_typing_and_never_retries():
    s = _swift("AutoUnlock.swift")
    for t in ("输入密码", "Enter Passcode", "删除", "Delete", "keys.count != 10"):
        assert t in s
    assert "PhoneLock.locked" in s and "wakeKey" in s and "ui_swipe" in s and "rawTaps" in s
    assert "still_locked" in s and "paused" in s and "不会再试" in s
    assert "too_soon" in s                      # at most one attempt in 2 minutes on the phone too
    # only 4 / 6 digit numeric passcodes
    assert "code.count != 4 && code.count != 6" in s and "字母数字密码不支持" in s
    # typing happens once: one rawTaps call
    assert s.count("UIControl.shared.rawTaps(") == 1
    ps = _swift("PhoneSchedule.swift")
    assert "AutoUnlockSettingsView()" in ps and "自动解锁与后台保活" in ps and '"auto_unlock"' in ps
    for st in ("自动解锁：已开启", "自动解锁：未开启", "需要首次解锁"):
        assert st in s


def test_keepalive_location_fallback():
    k = _swift("KeepAliveFallback.swift")
    assert "allowsBackgroundLocationUpdates = true" in k and "pausesLocationUpdatesAutomatically = false" in k
    assert "kCLLocationAccuracyThreeKilometers" in k and "stopUpdatingLocation" in k
    assert "requestWhenInUseAuthorization" in k and "requestAlwaysAuthorization" in k
    assert "authorizedAlways || st == .authorizedWhenInUse" in k            # not authorized -> skip
    assert "AiwDiag.log(\"保活\"" in k
    ui = _swift("UIControl.swift")
    assert "LocationKeepAlive.shared.begin(" in ui and "LocationKeepAlive.shared.end(" in ui
    assert "func tryResumeAudio" in ui and "type == .began" in ui
    pc = _swift("PhoneControl.swift")
    assert "LocationKeepAlive.shared.statusText" in pc                       # in 全面控制电话 › 自检 / 排查信息


def test_info_plist_location_mode_and_strings():
    info = plistlib.loads((IOS / "Info.plist").read_bytes())
    modes = info["UIBackgroundModes"]
    assert "audio" in modes and "location" in modes
    for k in ("NSLocationWhenInUseUsageDescription", "NSLocationAlwaysAndWhenInUseUsageDescription",
              "NSLocationAlwaysUsageDescription"):
        assert info.get(k)


def test_call_block_entitlements_untouched():
    ent = plistlib.loads((IOS / "entitlements.plist").read_bytes())
    v = ent["com.apple.telephonyutilities.callservicesd"]
    assert isinstance(v, list) and "access-calls" in v and "modify-calls" in v
    for k in ("com.apple.private.hid.client.event-dispatch", "com.apple.accessibility.api", "platform-application"):
        assert ent.get(k) is True
    sh = (IOS / "build-ipa.sh").read_text()
    assert "callservicesd entitlement wrong after ldid" in sh
