"""iOS fills an ask_user form (agent_runtime `_ask_form`, e.g. 中国电信签到 · 服务密码确认) natively instead of sending the
user to the web: same endpoint and payload as the web's submitForm (POST /api/agent/answer, text = JSON {key: value})."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "apps" / "ios" / "Sources"


def _src(name):
    return (SRC / name).read_text(encoding="utf-8")


def test_web_payload_is_what_ios_copies():
    js = (ROOT / "apps" / "web" / "app.js").read_text(encoding="utf-8")
    assert 'answerQ(sid, JSON.stringify(vals))' in js
    assert '"/api/agent/answer", { session_id: sid, text }' in js


def test_form_card_exists_with_native_controls():
    fc = _src("FormCard.swift")
    assert "struct FormCard: View" in fc
    assert "SecureField(" in fc and "TextField(" in fc
    for kb in (".emailAddress", ".phonePad", ".decimalPad"):
        assert kb in fc
    assert "DatePicker(" in fc and '"yyyy-MM-dd"' in fc
    assert "Picker(" in fc and ".pickerStyle(.menu)" in fc
    assert 'type == "textarea"' in fc
    assert 'f.s("hint")' in fc and 'form.s("description")' in fc and 'f.s("placeholder")' in fc


def test_form_card_posts_answer_endpoint_with_json_text():
    fc = _src("FormCard.swift")
    assert 'API.shared.call("POST", "/api/agent/answer", ["session_id": sid, "text": text])' in fc
    assert "JSONSerialization.data(withJSONObject: vals)" in fc
    # required validation before anything is sent
    assert "func isRequired" in fc and "missing = miss" in fc and "guard miss.isEmpty" in fc


def test_secrets_not_logged_or_kept():
    fc = _src("FormCard.swift")
    assert "print(" not in fc and "NSLog" not in fc and "os_log" not in fc and "Logger(" not in fc
    assert "func clearSecrets" in fc
    sub = fc[fc.index("func submit()"):]
    assert sub.index("clearSecrets()") < sub.index('"/api/agent/answer"')   # cleared before the request
    assert ".onDisappear { clearSecrets() }" in fc
    assert "@AppStorage" not in fc and "UserDefaults" not in fc


def test_chat_view_uses_native_form_not_web_fallback():
    for name in [p.name for p in SRC.glob("*.swift")]:
        assert "请在网页里完成" not in _src(name), name
    cv = _src("ChatView.swift")
    assert re.search(r'q\.o\("form"\)\.s\("kind"\) == "form".*?FormCard\(form: q\.o\("form"\), session: t\.s\("session_id"\)\)', cv, re.S)
    # takeover keeps its own card
    assert 'TakeoverCard(form: q.o("form"), session: t.s("session_id"))' in cv
