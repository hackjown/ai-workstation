"""v4.0.12 tests: single persistent iPhone thread, per-task delete & memory purge,
and TrollStore local phone control (call screening, blacklist/whitelist, DTMF, call history)."""
from __future__ import annotations

import asyncio
import pathlib
import plistlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "agent-runtime"))

from aiw_api import device_bridge as db, lessons as les, memory as mem, phone_target as pt
from aiw_api.store import Store
from agent_runtime import phone as rt_phone


def _store():
    d = tempfile.mkdtemp(prefix="aiw_v4012_")
    return Store(str(pathlib.Path(d) / "aiw.db"))


def test_single_persistent_iphone_thread_and_purge_memory():
    st = _store()
    m = mem.Memory(st)
    les.ensure_table(st)

    # 1) All iPhone tasks share one single dedicated thread
    tid1 = pt.ensure_phone_thread(st, "iphone:dev-1")
    tid2 = pt.ensure_phone_thread(st, "iphone:dev-1")
    assert tid1 == tid2
    assert pt.is_phone_thread(st, tid1) is True
    assert st.thread(tid1)["title"] == pt.PHONE_THREAD_TITLE

    # Unarchives automatically if user archived it
    st.update_thread(tid1, archived=True)
    tid3 = pt.ensure_phone_thread(st, "iphone:dev-1")
    assert tid3 == tid1 and st.thread(tid1)["archived"] == 0

    # 2) Create two tasks inside the shared iPhone thread
    st.create_task({
        "id": "task-ph-1", "user_id": "u", "prompt": "打开飞猪查询明天北京飞上海的机票价格",
        "machine_id": "iphone:dev-1", "status": "queued", "thread_id": tid1, "source": "chat",
    })
    st.update_task("task-ph-1", "succeeded", "明天北京飞上海最低价610元")
    st.create_task({
        "id": "task-ph-2", "user_id": "u", "prompt": "打开微信看看张三有没有发消息",
        "machine_id": "iphone:dev-1", "status": "queued", "thread_id": tid1, "source": "chat",
    })
    st.update_task("task-ph-2", "succeeded", "张三没有新消息")

    # Seed memories (profile + task-1 derived + task-2 derived) and lessons
    prof = m.add("用户住在杭州", kind="profile", source="user")
    m1_src = m.add("飞猪查过明天北京飞上海机票", kind="fact", source="task:task-ph-1")
    m1_txt = m.add("明天北京飞上海最低价610元", kind="fact", source="chat")
    m2_keep = m.add("张三平时用微信联系", kind="fact", source="task:task-ph-2")
    st._x("INSERT INTO lessons (id, scope, key, problem, fix, source, weight, hits, last_used, task_id, created_at) "
          "VALUES ('les-1','general','','飞猪弹窗','关掉弹窗','auto',1.0,1,NULL,'task-ph-1',1.0)")
    st._x("INSERT INTO lessons (id, scope, key, problem, fix, source, weight, hits, last_used, task_id, created_at) "
          "VALUES ('les-2','general','','微信搜索','点顶部放大镜','auto',1.0,1,NULL,'task-ph-2',1.0)")

    # 3) Purge task-ph-1: task, its lesson, and its memories must disappear; profile & task-ph-2 stay!
    res = st.delete_task("task-ph-1", purge_memory=True)
    assert res["deleted"] is True
    assert res["purged_lessons"] == 1
    assert res["purged_memories"] >= 2
    assert st.task("task-ph-1") is None
    assert st.task("task-ph-2") is not None
    assert [t["id"] for t in st.thread_tasks(tid1)] == ["task-ph-2"]

    rem_mems = {r["id"] for r in m.items()}
    assert prof["id"] in rem_mems
    assert m2_keep["id"] in rem_mems
    assert m1_src["id"] not in rem_mems
    assert m1_txt["id"] not in rem_mems

    rem_les = [r["id"] for r in st._x("SELECT id FROM lessons")]
    assert rem_les == ["les-2"]


def test_phone_control_validation_routing_and_events():
    # Auto routing recognizes phone control / blocking / call history keywords
    for q in ("开启陌生电话拦截", "把 4008123456 加入黑名单", "查看最近的通话记录", "帮我挂断电话", "切到免提并按1转人工"):
        assert pt.wants_phone(q) is True, q

    # Agent runtime keeps device_phone_* tools on iPhone tasks
    for tool in ("device_phone_status", "device_phone_control", "device_phone_rules", "device_phone_history"):
        assert rt_phone.keep_extra(tool) is True

    # Validation checks
    err, clean = db.validate_phone("phone_control", {"action": "dial", "number": "+86 138-0013-8000"})
    assert err is None and clean == {"action": "dial", "number": "+8613800138000"}

    err, _ = db.validate_phone("phone_control", {"action": "dial", "number": "abc"})
    assert err is not None

    err, clean = db.validate_phone("phone_control", {"action": "dtmf", "digits": "1,,2#"})
    assert err is None and clean == {"action": "dtmf", "digits": "1,,2#"}

    err, _ = db.validate_phone("phone_control", {"action": "dtmf", "digits": "1abc"})
    assert err is not None

    err, clean = db.validate_phone("phone_rules", {"op": "set_mode", "mode": "block_stranger"})
    assert err is None and clean == {"op": "set_mode", "mode": "block_stranger"}

    err, _ = db.validate_phone("phone_rules", {"op": "set_mode", "mode": "invalid"})
    assert err is not None

    err, clean = db.validate_phone("phone_history", {"limit": 500, "filter": "missed"})
    assert err is None and clean == {"limit": 100, "filter": "missed"}

    # Phone event notification & persistence
    st = _store()
    notes = []

    class FakeNotifier:
        async def notify(self, kind, title, body, **_kw):
            notes.append((kind, title, body))

    hub = db.DeviceHub(st, notifier=FakeNotifier())
    asyncio.run(hub.on_phone_event("dev-1", {"action": "blocked", "number": "4001234567", "reason": "陌生来电自动拦截"}))
    assert len(st.kv_get("phone_events", [])) == 1
    assert len(notes) == 1 and "4001234567" in notes[0][2] and "拦截" in notes[0][1]


def test_v4012_ios_web_helper_wiring():
    ios = ROOT / "apps" / "ios"
    web = ROOT / "apps" / "web"

    pc_sw = (ios / "Sources" / "PhoneControl.swift").read_text(encoding="utf-8")
    for s in ("class PhoneControl", "CXCallObserverDelegate", "TUCallCenter", "block_stranger",
              "auto_answer_play", "sendDTMF", "startRecordingGreeting", "callHistory", "PhoneControlSettingsView"):
        assert s in pc_sw, s

    db_sw = (ios / "Sources" / "DeviceBridge.swift").read_text(encoding="utf-8")
    for s in ('"phone.control"', "PhoneControl.shared.run", "PhoneControlSection()", "sendPhoneEvent"):
        assert s in db_sw, s

    chat_sw = (ios / "Sources" / "ChatView.swift").read_text(encoding="utf-8")
    assert "/purge_tasks" in chat_sw and "/purge" in chat_sw and "删除并清除记忆" in chat_sw

    helper = (ios / "Helper" / "aiwhelper.m").read_text(encoding="utf-8")
    assert "cmdCallHistory" in helper and "CallHistory.storedata" in helper and "sqlite3.h" in helper

    build_sh = (ios / "build-ipa.sh").read_text(encoding="utf-8")
    assert "-lsqlite3" in build_sh

    ent = plistlib.loads((ios / "entitlements.plist").read_bytes())
    # v4.0.22: callservicesd reads it as an array of access strings (<true/> granted nothing)
    assert "access-calls" in ent.get("com.apple.telephonyutilities.callservicesd", [])
    assert "com.apple.telephonyutilities.callservicesdaemon.callstatecontroller" in ent.get("com.apple.security.exception.mach-lookup.global-name", [])

    app_js = (web / "app.js").read_text(encoding="utf-8")
    assert "function purgeTask(" in app_js and "function purgeThreadTasks(" in app_js
