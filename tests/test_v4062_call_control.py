"""v4.0.62 (19:24 call, 12-23): WeChat without a tree hands over to sight, apps open by name, a stale index is remapped
by its text, a no-change tap says what was under it, screen_type finds the field, no false "done", and an old keep-alive
watcher is replaced after an update."""
import asyncio
import re
from pathlib import Path

from aiw_api import screen_control as sc
from aiw_api.device_bridge import remap_index, validate_ui

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios"
API = ROOT / "services/api/aiw_api"

OLD = '[0] text "广告" (0,100,390,200) tap\n[1] text "机票" (20,300,60,40) tap\n[2] element (0,0,390,844) tap'
NEW = '[0] text "广告B" (0,100,390,200) tap\n[1] image (0,90,390,10)\n[2] text "机票" (20,300,60,40) tap'


def _src(p):
    return p.read_text(encoding="utf-8")


def test_version():
    info = _src(IOS / "Info.plist")
    assert re.search(r"<string>4\.0\.\d+</string>", info) and re.search(r"<key>CFBundleVersion</key><string>1[3-9]\d</string>", info)


def test_remap_index():
    assert remap_index(OLD, NEW, 1) == (2, "机票")
    assert remap_index(OLD, NEW, 2) is None          # no text: never guessed
    assert remap_index(OLD, NEW, 0) is None          # gone
    assert remap_index(OLD, NEW + '\n[3] text "机票" (20,500,60,40) tap', 1) is None   # ambiguous
    assert "res = await self._stale(tool, res, device_id, args=args, old_tree=old_tree" in _src(API / "device_bridge.py")


def test_open_by_name():
    assert validate_ui("ui_open_app", {"bundle_id": "app.byname", "app": "飞猪旅行"})[1] == {"bundle_id": "app.byname", "app": "飞猪旅行"}
    err, tool, raw = sc.route("iphone", "screen_open", {"app": "某个新App"}, None)
    assert err is None and raw["bundle_id"] == "app.byname" and raw["app"] == "某个新App"
    u = _src(IOS / "Sources/UIControl.swift")
    assert "static func resolveApp(_ query: String, also: String = \"\") -> String?" in u
    assert "PhoneSafety.appDenied(bundle: alt, name: name)" in u
    assert 'name: a["app"] as? String)' in u
    o = _src(API / "omni_call.py")
    assert 'hit = next((aliases[w] for w in raw_b.lower().split(".")[1:] if w in aliases), None)' in o
    assert '"app": {"type": "string", "description": "action=open_app 时 App 的名字' in o


def test_entry_field_and_prompt():
    t = '[0] text "出发" (0,0,10,10)\n[1] searchField "搜索城市" (10,60,300,30) tap\n[2] textField "备注" (10,600,300,30) tap'
    assert sc.entry_field(t) == 1
    assert sc.entry_field('[0] textField "a" (0,0,1,1)\n[1] textField "b" (0,9,1,1)') is None
    assert "不要说「在后台帮您查」" in sc.NOTE and "弹窗关掉了" in sc.NOTE and "screen_open(app=" in sc.NOTE
    s = _src(API / "screen_control.py")
    assert "可能没点到按钮：对照刚发来的画面重新找目标的位置" in s


def test_wechat_without_tree():
    w = _src(API / "wechat_chat.py")
    assert "这版微信读不到控件列表" in w and "await asyncio.sleep(1.2)" in w
    assert "请稍后再试\"" not in w


def test_watcher_replaced_after_update():
    u = _src(IOS / "Sources/UIControl.swift")
    assert 'let verPath = "/tmp/aiw-keepalive-watch.ver"' in u
    assert "if oldVer == build {" in u and '["keepalive-stop"]' in u
    assert 'try? "\\(build)\\n".write(toFile: verPath' in u


def test_mac_other_apps():
    m = _src(ROOT / "apps/mac/Sources/MacControl.swift")
    assert 'AXUIElementSetAttributeValue(ax, "AXManualAccessibility" as CFString, kCFBooleanTrue)' in m
    assert "private var axAsked = Set<pid_t>()" in m
    assert "先 screen_look 读当前前台 App" in sc.NOTE and "screen_type(text=XX) 不给 index" in sc.NOTE
    assert "无边记" in sc.NOTE
