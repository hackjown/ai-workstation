"""v4.0.22 (user, real iPhone): when AIW searched for an app / keyword on the phone, the search box ended up with
「搜索微信」 instead of 「微信」.

Root cause: an empty UISearchBar / Spotlight / WeChat search field reports its placeholder 「搜索」 as its AX value.
UIControl.axInsert read that as the field's text (``before``) and its AX set-value fallback wrote ``before + text``
= 「搜索微信」; the paste fallback appended to whatever the field held. Fix:
- iOS: placeholder-aware typing (realFieldText: value == placeholderValue / label / 搜索 / Search counts as empty),
  ui_type replaces existing text (set value = text, never before + text; ⌘A before ⌘V), the tree marks a
  placeholder as (空) so the model does not copy it;
- server: an ui_type into a search box (by the last tree) gets the keyword alone (clean_search_query drops a
  leading 搜索 / 搜一下 / search), the WeChat search fallback types the cleaned name, and the tool description /
  iPhone prompt say to type only the keyword."""
import os
import re
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"

from aiw_api import device_bridge as db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SWIFT = ROOT / "apps/ios/Sources/UIControl.swift"


def _swift() -> str:
    return SWIFT.read_text(encoding="utf-8")


def _ax_insert() -> str:
    s = _swift()
    a = s.index("private func axInsert(")
    return s[a:s.index("// ------------------------------------------------------------------ HID", a)]


# ---------------------------------------------------------------- Python twin of UIControl.realFieldText
PLACEHOLDERS = {"搜索", "搜索框", "搜一搜", "搜索一下", "请输入", "输入", "search", "search field", "type here", "enter text"}


def real_field_text(value: str, label: str = "", placeholder: str = "") -> str:
    v = value.strip()
    if not v:
        return ""
    if (placeholder.strip() and v == placeholder.strip()) or (label.strip() and v == label.strip()):
        return ""
    if v.lower() in PLACEHOLDERS:
        return ""
    return value


def old_set_value(before: str, text: str) -> str:   # 4.0.21: set(el, 2006, before + text)
    return before + text


def new_set_value(before: str, text: str, label: str = "", placeholder: str = "") -> str:
    return text   # 4.0.22: the field gets exactly the text


def test_bug_reproduced_by_old_logic():
    assert old_set_value("搜索", "微信") == "搜索微信"
    assert new_set_value("搜索", "微信") == "微信"


def test_placeholder_counts_as_empty():
    assert real_field_text("搜索", label="搜索") == ""
    assert real_field_text("搜索") == ""
    assert real_field_text("Search") == ""
    assert real_field_text("搜索音乐、视频", placeholder="搜索音乐、视频") == ""
    assert real_field_text("微信") == "微信"
    assert real_field_text("搜索引擎", label="搜索") == "搜索引擎"


def test_swift_placeholder_set_matches_twin():
    s = _swift()
    m = re.search(r"static let placeholderWords: Set<String> = \[(.*?)\]", s, re.S)
    assert m
    words = set(re.findall(r'"([^"]*)"', m.group(1)))
    assert words == PLACEHOLDERS
    assert "static func realFieldText(_ value: String, label: String, placeholder: String) -> String" in s
    assert "placeholderWords.contains(v.lowercased())" in s


def test_ax_insert_never_glues_before_and_text():
    body = _ax_insert()
    assert "(before + text)" not in body and "before + text) as CFString" not in body
    assert "Self.realFieldText(rawBefore" in body
    assert "axPlaceholder(o)" in body
    # existing real text is replaced, not appended to with insertText:
    assert "if !before.isEmpty, axSetValue(o, n, text)" in body
    assert "if let o = o, before.isEmpty" in body
    # success means the field holds exactly the text, not a 「搜索微信」 that merely contains it
    assert "func landed() -> Bool" in body and "v == t" in body
    assert "v != before && v.contains" not in body


def test_set_value_writes_text_alone():
    s = _swift()
    a = s.index("private func axSetValue(")
    body = s[a:s.index("private func axInsert(", a)]
    assert "Self.attr(2006), text as CFString" in body
    assert "placeholderValue" in s


def test_paste_selects_all_first():
    s = _swift()
    a = s.index("private func type(_ a: [String: Any])")
    body = s[a:s.index("// ------------------------------------------------------------------ ui_type enter=true", a)]
    i_all, i_v = body.index("keyPress(0x07, 0x04)"), body.index("keyPress(0x07, 0x19)")
    assert i_all < i_v


def test_field_text_and_tree_treat_placeholder_as_empty():
    s = _swift()
    a = s.index("private func fieldText(_ n: Node?) -> String?")
    assert "Self.realFieldText(raw" in s[a:a + 1200]
    r = s.index("private func render(_ nodes: [Node])")
    assert 'placeholder=\\"' in s[r:r + 1600] and "(空)" in s[r:r + 1600]


# ---------------------------------------------------------------- server: search query cleaning
def test_clean_search_query():
    c = db.clean_search_query
    assert c("搜索微信") == "微信"
    assert c("搜索 微信") == "微信"
    assert c("搜索：张三") == "张三"
    assert c("搜一下 湘菜") == "湘菜"
    assert c("搜 微信") == "微信"
    assert c("search WeChat") == "WeChat"
    assert c("搜索「文件传输助手」") == "文件传输助手"
    assert c("微信") == "微信"
    assert c("搜狗输入法") == "搜狗输入法"        # 搜 alone without a separator is part of the word
    assert c("searchlight") == "searchlight"
    assert c("搜索") == "搜索"                    # only the prefix: left alone


TREE = """[0] header "微信" (0,50,390,44)
[1]   searchField "搜索" placeholder="搜索" (空) (16,100,358,36) tap
[2]   button "取消" (330,100,44,36) tap
[3] textField "输入" (10,700,300,40) tap"""


def test_tree_search_target():
    assert db.search_target(TREE, 1) is True
    assert db.search_target(TREE, 2) is False
    assert db.search_target(TREE, 3) is False
    assert db.search_target(TREE, None) is False   # focused field unknown and a non-search text field exists
    only = "[0] searchField \"Search\" (0,0,10,10) tap"
    assert db.search_target(only, None) is True
    assert db.search_target("", 1) is False
    assert db.search_target('[4] element "搜索框" (0,0,1,1) tap', 4) is True


def test_validate_ui_cleans_only_search_boxes():
    err, out = db.validate_ui("ui_type", {"text": "搜索微信", "index": 1}, TREE)
    assert err is None and out["text"] == "微信"
    err, out = db.validate_ui("ui_type", {"text": "搜索微信", "index": 3}, TREE)
    assert err is None and out["text"] == "搜索微信"      # a chat message keeps its words
    err, out = db.validate_ui("ui_type", {"text": "搜索微信"})
    assert err is None and out["text"] == "搜索微信"      # no tree: unchanged
    err, out = db.validate_ui("ui_type", {"text": "搜索微信", "index": 1})
    assert out["text"] == "搜索微信"


def test_hub_call_passes_last_tree():
    src = (ROOT / "services/api/aiw_api/device_bridge.py").read_text(encoding="utf-8")
    assert 'validate_ui(tool, args or {}, self.last_tree(device_id) if tool == "ui_type" else "")' in src


def test_wechat_search_fallback_types_clean_name():
    src = (ROOT / "services/api/aiw_api/wechat_chat.py").read_text(encoding="utf-8")
    assert '"text": clean_search_query(heard)' in src


def test_prompts_say_keyword_only():
    desc = db.TOOLS["ui_type"][2]
    assert "不要写「搜索微信」" in desc and "替换" in desc
    phone = (ROOT / "services/agent-runtime/agent_runtime/phone.py").read_text(encoding="utf-8")
    assert "不要把「搜索」「搜」「Search」写进 text" in phone
