"""v4.0.31 tests:
1. Continuing a VM thread never gets hijacked to 「我的 iPhone」 even when global target is `iphone:<id>` or `auto:...`
   (unless the user explicitly names iPhone/手机), and stays on that thread's own VM.
2. Cloud VM `screen_size()` and `X11Backend` never leave an oversized framebuffer (`1600x900` fb wrapping a `1280x720`
   Xvnc output -> 20% dead black right/bottom borders), and iOS `DesktopPane` matches the real screenshot aspect ratio.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

os.environ["AIW_NO_AUTOAPP"] = "1"

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "vm-agent"))

from aiw_api import phone_target as pt
from aiw_api.config import Settings
from aiw_api.main import build_app
from aiw_api.store import Store
from vm_agent.computer.desktop import parse_xrandr_fb_mismatch


def test_parse_xrandr_fb_mismatch():
    broken = (
        "Screen 0: minimum 320 x 200, current 1600 x 900, maximum 8192 x 8192\n"
        "VNC-0 connected primary 1280x720+0+0 0mm x 0mm\n"
        "   1280x720      60.00*+\n"
    )
    assert parse_xrandr_fb_mismatch(broken) == (1280, 720)

    clean = (
        "Screen 0: minimum 320 x 200, current 1600 x 900, maximum 8192 x 8192\n"
        "VNC-0 connected primary 1600x900+0+0 0mm x 0mm\n"
        "   1600x900      60.00*+\n"
    )
    assert parse_xrandr_fb_mismatch(clean) is None

    dual = (
        "Screen 0: minimum 320 x 200, current 2560 x 720, maximum 8192 x 8192\n"
        "HDMI-1 connected 1280x720+0+0 0mm x 0mm\n"
        "HDMI-2 connected 1280x720+1280+0 0mm x 0mm\n"
    )
    # Multi-monitor displays must NOT be shrunk
    assert parse_xrandr_fb_mismatch(dual) is None

    # Case 2: xrandr forced to 1600x900 custom mode while XFCE _NET_WORKAREA stayed at 1280x720 preferred (+) mode
    xfce_stuck = (
        "Screen 0: minimum 320 x 200, current 1600 x 900, maximum 8192 x 8192\n"
        "VNC-0 connected primary 1600x900+0+0 0mm x 0mm\n"
        "   1280x720      60.00+\n"
        "   1600x900      59.95*\n"
    )
    assert parse_xrandr_fb_mismatch(xfce_stuck, workarea=(1280, 695)) == (1280, 720)
    assert parse_xrandr_fb_mismatch(xfce_stuck, workarea=(1600, 875)) is None


def test_cloud_script_never_forces_fb_larger_than_output():
    sh = (ROOT / "deploy/cloud/aiw-cloud.sh").read_text(encoding="utf-8")
    assert '|| xrandr --fb "$SCREEN"' not in sh
    assert 'SCREEN=${AIW_SCREEN:-}' in sh
    assert 'xrandr --output "$out" --mode "$target" --fb "$target"' in sh
    cloud = (ROOT / "services/api/aiw_api/cloud.py").read_text(encoding="utf-8")
    assert "_script_synced" in cloud[cloud.index("async def desktop_url"):]


def test_callrec_wechat_and_stranger_number_fixes():
    from aiw_api import callrec as CR
    # guess_meta prefers real human name over raw wxid_... and preserves stranger phone/hotline numbers
    assert CR.guess_meta("audio.mixed.m4a", {"counterpart": "wxid_eihjf7abc", "name": "任家铭 18898226296", "app": "微信"})["counterpart"] == "任家铭 18898226296"
    assert CR.guess_meta("audio.mixed.m4a", {"number": "13016224875", "app": "电话"})["counterpart"] == "13016224875"
    assert CR.guess_meta("audio.mixed.m4a", {"number": "02568323874", "app": "电话"})["counterpart"] == "02568323874"
    assert CR.guess_meta("audio.mixed.m4a", {"number": "12345", "app": "电话"})["counterpart"] == "12345"

    cr_swift = (ROOT / "apps/ios/Sources/CallRecorder.swift").read_text(encoding="utf-8")
    for sym in ("looksLikeWeChatId", "isLocalOrSelfKey", "dictIsLocalParticipant", "isOwnerSelfName", "callrec-wechat"):
        assert sym in cr_swift, sym
    # Cellular Golden Rule: never scrape `label`/`title` as caller name, and clear scraped name when stranger phone isn't in Contacts
    assert 'k == "title" || k == "label"' not in cr_swift
    assert "if !isWeChat, let num = m[\"number\"]" in cr_swift
    assert 'm.removeValue(forKey: "name")' in cr_swift

    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text(encoding="utf-8")
    for sym in ("trLooksLikeWeChatId", "trIsLocalOrSelfKey", "trDictIsLocalParticipant",
                "wechatParseRemarkBlob", "wechatResolveContactName", "WCDB_Contact.sqlite", '"callrec-wechat"'):
        assert sym in helper, sym
    assert '[out removeObjectForKey:@"name"];' in helper
    assert '[k isEqualToString:@"label"]' not in helper


def test_ios_thread_affinity_and_dynamic_desktop_aspect():
    chat = (ROOT / "apps/ios/Sources/ChatView.swift").read_text(encoding="utf-8")
    assert "let sendMid = existingMid.isEmpty ? API.shared.taskMachine : existingMid" in chat
    desk = (ROOT / "apps/ios/Sources/DesktopView.swift").read_text(encoding="utf-8")
    assert "private var previewAspect: CGFloat" in desk
    assert ".aspectRatio(previewAspect, contentMode: .fit)" in desk
    assert ".aspectRatio(16 / 10" not in desk


def test_vm_thread_followup_not_hijacked_to_iphone(tmp_path, monkeypatch):
    """POST /api/tasks on an existing VM thread must stay on that VM even when the client sends
    a sticky `iphone:<id>` or `auto:...` machine_id (or mentions words like 相册/打开)."""
    db = str(tmp_path / "aiw.db")
    app = build_app(Settings(db_path=db, artifacts_dir=str(tmp_path / "art"), api_token="tok"))
    store: Store = app.state.store
    store.upsert_machine({"id": "cloud-office", "name": "办公开发", "provider": "instabox",
                          "provider_vm_id": "m_off", "agent_endpoint": "ws://x", "desktop_endpoint": "instabox:"})
    store.upsert_machine({"id": "ai-linux-001", "name": "本地电脑", "provider": "local",
                          "provider_vm_id": "100", "agent_endpoint": "ws://y", "desktop_endpoint": ""})
    store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"], "name": "巨魔 iPhone"}])

    th = store.create_thread("复刻圣诞树")
    store.insert("tasks", {"prompt": "启动复刻站", "machine_id": "cloud-office", "status": "succeeded",
                           "thread_id": th["id"], "source": "chat"})

    submitted = []

    async def fake_submit(prompt, mid, thread_id=None, **kw):
        submitted.append((prompt, mid, thread_id))
        return {"task": {"id": "t-new", "machine_id": mid, "thread_id": thread_id, "status": "running"},
                "thread_id": thread_id, "session_id": "s-new"}

    async def fake_resolve(sessions, mid, settings):
        return mid, None

    async def fake_continue_live(sessions, own):
        return own, None

    monkeypatch.setattr(app.state.sessions, "submit", fake_submit)
    from aiw_api import machine_fallback as _mf, roles as _roles
    monkeypatch.setattr(_mf, "resolve", fake_resolve)
    monkeypatch.setattr(_roles, "continue_live", fake_continue_live)

    client = TestClient(app)
    hdr = {"Authorization": "Bearer tok"}

    # 1) Client sends sticky iphone:ts in the existing VM thread -> must stay on cloud-office!
    r = client.post("/api/tasks", headers=hdr, json={
        "prompt": "这个圣诞树旁边点开的照片能换成自己想要的照片吗",
        "machine_id": "iphone:ts",
        "thread_id": th["id"],
    })
    assert r.status_code == 200, r.text
    assert submitted[-1][1] == "cloud-office"

    # 2) Client sends auto:ai-linux-001 with "打开相册" inside the VM thread -> still stays on cloud-office!
    r2 = client.post("/api/tasks", headers=hdr, json={
        "prompt": "打开相册换一张自己的照片",
        "machine_id": "auto:ai-linux-001",
        "thread_id": th["id"],
    })
    assert r2.status_code == 200, r2.text
    assert submitted[-1][1] == "cloud-office"

    # 3) Explicit "在手机上" inside the thread DOES allow switching to iPhone
    r3 = client.post("/api/tasks", headers=hdr, json={
        "prompt": "在手机上打开微信发给朋友",
        "machine_id": "auto:ai-linux-001",
        "thread_id": th["id"],
    })
    assert r3.status_code == 200, r3.text
    assert submitted[-1][1] == "iphone:ts"
