"""v4.0.23 unlock-fix: 自动解锁在真机上「没找到密码键盘：没有看到「输入密码」标题」.

Static checks of the Swift sources (no compiler here; CI builds the IPA):
- Home-button (Touch ID) iPhones bring the keypad up with the Home key, Face ID iPhones with a swipe up; the model is
  judged by utsname / LAContext / safe area; Control Center (or Wallet) over the lock screen is recognised and closed
  with Home, never tapped; Home presses are spaced (no double-click → Wallet).
- the lock screen is read from SpringBoard (pid via proc_listallpids + proc_name, AXUIElementCreateApplication), then
  AXElement.systemApplication, then the old front-app path; bigger node limits for the lock screen.
- the title only has to contain 密码 / Passcode, or 紧急 / 取消 must be next to a proper 3x4 grid; the grid check always
  runs; duplicate keys / a 删除 key still stop before any digit.
- longer wait after waking, empty reads are retried.
- diagnostics (model, how, process, nodes, Control Center?, first 15 labels ≤ 20 chars, digit key count) in the failure
  text, AiwDiag and the 测试唤出密码键盘 result, never the passcode or coordinates.
- PhoneLock.state no longer swipes up (→ Control Center on Home-button phones) when 自动解锁 is on.
Server: the phone's diag summary is passed through and logged; still one ui_unlock, no secret anywhere."""
import logging
import os
import re
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_PHONE_WAIT_SCALE"] = "0"
os.environ["AIW_PHONE_STEP_PAUSE"] = "0"

from aiw_api import device_bridge as DB
from aiw_api import phone_schedule as PSCH
from aiw_api import phone_steps as PS

from test_v4022_phone_schedule import EXAMPLE, _env, _noop, PHONE
from test_v4022_unlock_keepalive import LockedPhone, _no_secret, SECRET

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "apps/ios/Sources"


def _swift(name):
    return (SRC / name).read_text()


def _func(src, sig):
    """body of a Swift func, from its signature to the next line that closes at that indentation"""
    i = src.index(sig)
    indent = src[src.rindex("\n", 0, i) + 1:i]
    j = src.index("\n" + indent + "}", i)
    return src[i:j]


# ------------------------------------------------------------------ 1. Home button vs Face ID
def test_home_button_models_and_detection():
    s = _swift("AutoUnlock.swift")
    assert "enum UnlockDevice" in s and "uname(&u)" in s
    for m in ("iPhone12,8", "iPhone14,6", "iPhone10,4"):          # SE 2 / SE 3 (iOS 17) / 8
        assert f'"{m}"' in s
    assert "LAContext()" in s and ".touchID" in s and ".faceID" in s and "import LocalAuthentication" in s
    assert "safeAreaInsets.bottom" in s


def test_reveal_uses_home_key_on_touch_id_and_swipe_on_face_id():
    s = _swift("AutoUnlock.swift")
    r = _func(s, "private func revealKeypad()")
    assert "UIControl.shared.homeKey()" in r and '"ui_swipe"' in r and "useHome" in r
    assert "await pressHome(\"按 Home 键\")" in r
    # a swipe that opened Control Center switches to Home
    assert "if lastWasSwipe { useHome = true }" in r
    # Control Center / Wallet: closed with Home only, never tapped (no ui_tap / rawTaps / touch in the reveal)
    assert "s.overlay" in r and "按 Home 键关闭控制中心/钱包" in r
    assert "ui_tap" not in r and "rawTaps" not in r and "AutoUnlockKeychain" not in r
    assert "overlayExits >= 2" in r
    # Home presses ≥ 1.3 s apart (two quick presses = Wallet / Apple Pay on the lock screen)
    assert "if gap < 1.3" in r
    # Home is not pressed while keys are on screen (Home on the keypad would close it)
    assert "if s.keys.isEmpty && reveals < 3" in r
    ui = _swift("UIControl.swift")
    h = _func(ui, "func homeKey() async -> Bool")
    assert "keyPress(0x0C, 0x40" in h


def test_control_center_recognised():
    s = _swift("AutoUnlock.swift")
    for w in ("飞行模式", "airplane mode", "蓝牙", "屏幕镜像", "手电筒", "控制中心"):
        assert f'"{w}"' in s
    assert "var overlay: Bool { (ccHits >= 3 || wallet) && keys.isEmpty }" in s


def test_lock_state_does_not_swipe_when_auto_unlock_on_and_uses_home_on_touch_id():
    ps = _swift("PhoneSchedule.swift")
    st = _func(ps, "static func state(")
    assert 'AutoUnlock.shared.status.code == "on"' in st and "left_to_ui_unlock" in st
    assert "UnlockDevice.kind()" in st and "UIControl.shared.homeKey()" in st
    # the swipe is only the Face ID / no-passcode branch, after the Home-button branch
    assert st.index("UIControl.shared.homeKey()") < st.index('"ui_swipe"')


# ------------------------------------------------------------------ 2. read SpringBoard
def test_lock_screen_read_targets_springboard():
    ui = _swift("UIControl.swift")
    body = _func(ui, "private func lockReadSync() -> LockRead")
    assert "springBoardPid()" in body and "self.ax.createApp" in body
    assert body.index("springBoardPid()") < body.index('app: "systemApplication"') < body.index("self.readOnce(")
    assert '"springboard:"' in body and '"front:"' in body
    assert 'r.createApp = Self.sym("AXUIElementCreateApplication")' in ui
    assert 'Self.sym("proc_listallpids")' in ui and 'sym("proc_name")' in ui and '== "SpringBoard"' in ui
    assert "static let lockMaxNodes = 500, lockMaxDepth = 30" in ui
    assert "private func readApp(_ app: AXRef, maxDepth: Int, maxNodes: Int)" in ui
    ra = _func(ui, "private func readApp(")
    assert ra.index("explorerElements") < ra.index("visibleElements") < ra.index('"children"')
    # lock-screen nodes are never kept as lastNodes
    assert "lastNodes" not in body


# ------------------------------------------------------------------ 3. title / geometry
def test_title_relaxed_and_grid_check():
    s = _swift("AutoUnlock.swift")
    assert 'static let titleWords = ["密码", "密碼", "passcode"]' in s
    for t in ("触控 ID 或输入密码", "面容 ID 或输入密码", "Touch ID or Enter Passcode", "Face ID or Enter Passcode"):
        assert t in s
    assert 'static let emergencyWords = ["紧急", "緊急", "emergency", "sos"]' in s
    assert '"取消", "cancel"' in s
    g = _func(s, "static func gridProblem(")
    assert '["1", "4", "7"], ["2", "5", "8", "0"], ["3", "6", "9"]' in g
    assert "0 不在 8 的正下方" in g and "行没有对齐" in g and "列没有对齐" in g
    k = _func(s, "private func keypad(_ s: PadScan) -> Pad")
    # order: duplicate → count → delete → grid → (title or 紧急 / 取消)
    i_dup, i_cnt, i_del = k.index("s.duplicate"), k.index("keys.count != 10"), k.index("s.deleteKey")
    i_grid, i_ready = k.index("Self.gridProblem(keys)"), k.index("s.title || s.emergency || s.cancel")
    assert i_dup < i_cnt < i_del < i_grid < i_ready
    assert ".unsafe(\"数字键「" in k and ".unsafe(\"密码已经开始输入" in k


def test_key_label_parsing_is_strict():
    s = _swift("AutoUnlock.swift")
    kd = _func(s, "static func keyDigit(")
    assert "letters.count <= 5" in kd and '"，"' in kd
    sc = _func(s, "static func scan(")
    assert "n.frame.width > 20" in sc and "< 1.8" in sc


# ------------------------------------------------------------------ 4. waiting
def test_longer_wait_and_empty_retry():
    s = _swift("AutoUnlock.swift")
    r = _func(s, "private func revealKeypad()")
    assert "1_300_000_000" in r and "800_000_000)   // was" not in r
    assert "r.nodes.isEmpty" in r and "diag.emptyReads += 1" in r
    assert "for _ in 0..<6" in r


# ------------------------------------------------------------------ safety rules still there
def test_safety_rules_kept():
    s = _swift("AutoUnlock.swift")
    a = _func(s, "func attempt() async -> [String: Any]")
    assert s.count("AutoUnlockKeychain.load()") == 1 and "AutoUnlockKeychain.load()" in a
    # the passcode is read only after the keypad is .ok
    assert a.index("case .ok(let k): keys = k") < a.index("AutoUnlockKeychain.load()")
    assert a.count("UIControl.shared.rawTaps(") == 1 and s.count("UIControl.shared.rawTaps(") == 1
    assert "too_soon" in a and "< 120" in a and "still_locked" in a and "不会再试" in a
    assert "code.count != 4 && code.count != 6" in s
    assert "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly" in s and "kSecAttrSynchronizable as String: kCFBooleanFalse" in s
    assert "ui_unlock" not in DB.TOOLS and "ui_unlock" not in DB.UI_TOOLS
    # the keypad test types nothing and reads no passcode, and sets no attempt stamp / pause
    p = _func(s, "func probeKeypad() async -> String")
    for bad in ("AutoUnlockKeychain", "rawTaps", "lastKey", "paused =", "ui_tap"):
        assert bad not in p, bad
    assert "revealKeypad()" in p


# ------------------------------------------------------------------ diagnostics
def test_diagnostics_fields_and_no_secret():
    s = _swift("AutoUnlock.swift")
    d = s[s.index("struct UnlockDiag {"):]
    d = d[:d.index("\n}\n")]
    for f in ("机型判定", "唤出方式", "读取进程", "节点", "像控制中心/钱包", "数字键", "非数字标签"):
        assert f in d, f
    assert ".prefix(20)" in d and "out.count >= 15" in d
    for bad in ("pass", "frame", "CGPoint", "CGRect", "midX", "midY", "Keychain"):
        assert bad not in d, bad
    f = _func(s, "private func fail(")
    assert "诊断：" in f and 'out["diag"] = d.summary' in f
    a = _func(s, "func attempt() async -> [String: Any]")
    assert 'fail("keypad_not_found"' in a and "diag: diag)" in a
    # no log line interpolates the passcode, the key positions or the tap points
    for line in s.splitlines():
        if re.search(r"AiwDiag\.log|NSLog|print\(|os_log|Logger", line):
            assert not re.search(r"\\\((pass|code|pts|keys|k)\b", line), line
    # LockRead carries no coordinate out of UIControl except the nodes the caller keeps
    ui = _swift("UIControl.swift")
    lr = ui[ui.index("struct LockRead {"):]
    lr = lr[:lr.index("\n    }\n")]
    assert "nodes" in lr and "process" in lr and "pid" in lr


def test_settings_has_delayed_probe_button():
    s = _swift("AutoUnlock.swift")
    assert "测试唤出密码键盘" in s and "锁屏后 10 秒测试（不输入数字）" in s
    sp = _func(s, "private func startProbe()")
    assert "10_000_000_000" in sp and "AutoUnlock.shared.probeKeypad()" in sp and "beginBackgroundTask" not in sp
    assert "final class ProbeBackgroundTask" in s
    assert "不读取密码、不输入任何数字" in s


# ------------------------------------------------------------------ server pass-through
class DiagPhone(LockedPhone):
    DIAG = ("机型判定：Home 键机型（iPhone12,8，按机型号）；唤出方式：按 Home 键；读取进程：SpringBoard (com.apple.springboard)"
            "［springboard:explorerElements］；节点 31；像控制中心/钱包：否；数字键 0/10；非数字标签（前 2 个）：「通知中心」「相机」")

    async def _call(self, tool, args, ttl, device_id, fast, cap=None):
        if tool == "ui_unlock":
            self.calls.append((tool, dict(args or {})))
            return {"ok": True, "result": {"ok": False, "unlocked": False, "reason": "keypad_not_found", "typed": False,
                                           "error": "没找到密码键盘：没有看到密码标题，数字键 0/10，没有输入任何数字。诊断：" + self.DIAG,
                                           "diag": self.DIAG}}
        return await super()._call(tool, args, ttl, device_id, fast, cap)


async def test_server_passes_diag_through_once(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    store, sessions, notifier, sch, auto, submitted = _env(tmp_path)
    hub = DiagPhone(store, au_status="on")
    await hub.register("ts", "ios", ["ui.control"], _noop, "巨魔 iPhone", {})
    DB._HUBS[id(store)] = hub
    chk = await PSCH.check_phone(store, PHONE)
    assert not chk["ok"] and chk["error"].startswith(PS.LOCKED_TEXT)
    assert "读取进程：SpringBoard" in chk["error"] and chk["unlock"]["diag"] == DiagPhone.DIAG
    assert chk["unlock"]["reason"] == "keypad_not_found" and chk["unlock"]["typed"] is False
    assert [c[0] for c in hub.calls] == ["ui_lock_state", "ui_unlock"]
    assert "diag=机型判定" in caplog.text
    out = PSCH.create_automation(auto, "什么值得买签到", EXAMPLE, "daily 03:00", PHONE)
    res = await sch.fire_routine(out["routine"])
    assert res["locked"] and "数字键 0/10" in res["phone_error"]
    assert [c[0] for c in hub.calls].count("ui_unlock") == 2
    _no_secret(hub.calls, caplog.text, chk["unlock"], res["phone_error"])
    assert SECRET not in DiagPhone.DIAG
