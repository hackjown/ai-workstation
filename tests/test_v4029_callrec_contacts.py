"""v4.0.29 (branch callrec-contacts) 通话记录按巨魔录音机显示联系人 + 我/对方聊天排版 + 对方要我做的待办.

1. Contact: the phone sends name / number apart with their source (trollrecorder > call_history / contacts > phone >
   filename > the summary model's guess, which never replaces the others). Display: name, else the number (formatted),
   else the guess, else 「未知号码」(never 「未知对方」). POST /api/callrec/meta upgrades records already uploaded (by id,
   md5 or recorded_at); old rows migrate (a number in counterpart -> number).
2. Transcript as a chat of 我 and the contact, mapped at render time: split channels (我/对方) are known; mono cam++
   (说话人A/B) uses the model's me_label, else the call direction; a per-record 交换我/对方 (POST …/swap). The stored
   transcript is never rewritten. The summary prompt carries the contact and forbids A/B / 说话人 / 来电者.
3. To-dos {text, owner, due, from_contact} (old plain strings still read); 重新生成摘要 keeps the old summary on failure.
4. iOS / web wiring (static): TrollRecorder read-only lookup + 巨魔元数据诊断, EventKit reminders only on a tap, the
   通话待办 notification + aiw://callrec deep link, chat colours.
"""
import json
import plistlib
import re

import pytest

from aiw_api import callrec as CR

from test_v4024_call_recording import AUDIO, IOS, ROOT, env, md5, upload, wait  # noqa: F401 - env is a fixture

WEB = ROOT / "apps/web/callrec.js"


def _llm(env, **j):
    base = {"summary": "黄艳让我明天把合同发给她，我答应了。", "todos": [], "counterpart": "", "topic": "合同", "me_label": ""}
    base.update(j)
    env["llm"].text = json.dumps(base, ensure_ascii=False)


# ------------------------------------------------------------------------------------------- 1. contact name / number
def test_identity_and_display_rules():
    i = CR.contact_identity("audio.mixed.m4a", {"name": "黄艳", "name_source": "trollrecorder",
                                                "number": "+86 138-0013-8000", "number_source": "trollrecorder"})
    assert i["name"] == "黄艳" and i["name_source"] == "trollrecorder"
    assert i["number"] == "+8613800138000" and i["number_source"] == "trollrecorder"
    # an older phone build put the number into "name"
    old = CR.contact_identity("audio.mixed.m4a", {"name": "13800138000"})
    assert old["name"] == "" and old["number"] == "13800138000" and old["number_source"] == "phone"
    assert CR.contact_identity("13900139000_2026.m4a", {})["number_source"] == "filename"
    assert CR.format_number("13800138000") == "138 0013 8000"
    assert CR.format_number("+8613800138000") == "+86 138 0013 8000"
    assert CR.format_number("021-5555") == "0215555"
    rec = {"counterpart": "", "counterpart_source": "", "number": ""}
    assert CR.display_name(rec) == "未知号码" and CR.contact_label(rec) == "对方"
    assert CR.display_name({**rec, "number": "13800138000"}) == "138 0013 8000"
    assert CR.display_name({**rec, "counterpart": "张总", "counterpart_source": "llm"}) == "张总"
    # the number beats the model's guess; a TrollRecorder name beats the number
    assert CR.display_name({"counterpart": "张总", "counterpart_source": "llm", "number": "13800138000"}) == "138 0013 8000"
    assert CR.display_name({"counterpart": "大姐", "counterpart_source": "trollrecorder", "number": "13800138000"}) == "大姐"
    # legacy rows: a number in counterpart counts as the number
    assert CR.display_name({"counterpart": "13800138000"}) == "138 0013 8000"


def test_meta_fix_priority():
    rec = {"counterpart": "张总", "counterpart_source": "llm", "number": "", "number_source": "", "direction": "", "app": ""}
    fix = CR.meta_fix(rec, CR.contact_identity("", {"name": "黄艳", "name_source": "call_history"}))
    assert fix["counterpart"] == "黄艳" and fix["counterpart_source"] == "call_history"
    rec = {**rec, **fix}
    # TrollRecorder beats the call history
    fix = CR.meta_fix(rec, CR.contact_identity("", {"name": "黄艳（备注）", "name_source": "trollrecorder"}))
    assert fix["counterpart"] == "黄艳（备注）"
    rec = {**rec, **fix}
    # nothing weaker replaces it (call history, an old phone, the model)
    for src in ("call_history", "phone", "llm", "filename"):
        assert "counterpart" not in CR.meta_fix(rec, CR.contact_identity("", {"name": "别人", "name_source": src}))
    # numbers: TrollRecorder's replaces a file-name one, not the other way round
    rec = {**rec, "number": "13900139000", "number_source": "filename"}
    f2 = CR.meta_fix(rec, CR.contact_identity("", {"number": "13800138000", "number_source": "trollrecorder"}))
    assert f2["number"] == "13800138000"
    rec = {**rec, **f2}
    assert "number" not in CR.meta_fix(rec, CR.contact_identity("13900139000.m4a", {}))


def test_upload_with_trollrecorder_name_and_llm_never_overwrites(env):
    c = env["c"]
    _llm(env, counterpart="王经理")
    meta = {"name": "黄艳", "name_source": "trollrecorder", "number": "13800138000", "number_source": "trollrecorder",
            "direction": "incoming", "app": "phone"}
    rid = upload(c, AUDIO, "audio.mixed.m4a", meta=json.dumps(meta, ensure_ascii=False)).json()["id"]
    wait(env)
    it = c.get("/api/callrec/items").json()["items"][0]
    assert it["display_name"] == "黄艳" and it["counterpart"] == "黄艳" and it["name"] == "黄艳"
    assert it["number"] == "13800138000" and it["number_display"] == "138 0013 8000"
    assert it["counterpart_source"] == "trollrecorder" and it["direction"] == "呼入" and it["app"] == "电话"
    row = env["svc"].get(rid)
    assert row["counterpart"] == "黄艳" and row["number"] == "13800138000"   # the model's 王经理 was not taken
    assert c.get("/api/callrec/items", params={"q": "13800138000"}).json()["total"] == 1


def test_llm_guess_only_fills_empty_and_number_wins_display(env):
    c = env["c"]
    _llm(env, counterpart="李姐")
    rid = upload(c, AUDIO, "audio.mixed.m4a").json()["id"]
    wait(env)
    it = c.get(f"/api/callrec/items/{rid}").json()
    assert it["display_name"] == "李姐" and it["name"] == "" and it["name_guess"] == "李姐" and it["counterpart_source"] == "llm"
    # later the phone finds the number -> the number shows; then TrollRecorder's name -> the name
    r = c.post("/api/callrec/meta", json={"md5": md5(AUDIO), "number": "13800138000", "number_source": "call_history"}).json()
    assert r["updated"] == 1 and r["results"][0]["updated"] == ["number", "number_source"]
    assert c.get(f"/api/callrec/items/{rid}").json()["display_name"] == "138 0013 8000"
    r = c.post("/api/callrec/meta", json={"items": [{"id": rid, "name": "大姐", "name_source": "trollrecorder"}]}).json()
    assert r["updated"] == 1
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert d["display_name"] == "大姐" and d["counterpart_source"] == "trollrecorder" and d["contact_label"] == "大姐"
    # a weaker report changes nothing
    r = c.post("/api/callrec/meta", json={"id": rid, "name": "李姐", "name_source": "llm"}).json()
    assert r["updated"] == 0
    assert c.get("/api/callrec/missing_names").json()["items"] == []


def test_meta_by_recorded_at_and_missing_names(env):
    c = env["c"]
    upload(c, AUDIO, "audio.mixed.m4a", recorded_at=1796536500.0)
    wait(env)
    miss = c.get("/api/callrec/missing_names").json()["items"]
    assert len(miss) == 1 and miss[0]["recorded_at"] == 1796536500.0 and not miss[0]["has_number"]
    r = c.post("/api/callrec/meta", json={"recorded_at": 1796536560.0, "name": "黄艳",
                                          "name_source": "trollrecorder"}).json()   # 60 s off: same call
    assert r["results"][0]["matched"] and r["updated"] == 1
    assert c.post("/api/callrec/meta", json={"recorded_at": 1796536800.0, "name": "x"}).json()["results"][0]["matched"] is False
    assert c.get("/api/callrec/missing_names").json()["items"] == []


def test_legacy_rows_migrate(env):
    svc, store = env["svc"], env["store"]
    for rid, cp, meta in (("cr-old1", "13800138000", "{}"), ("cr-old2", "张总", "{}"),
                          ("cr-old3", "黄艳", json.dumps({"name": "黄艳"}, ensure_ascii=False))):
        store.insert("call_records", {"id": rid, "md5": md5(rid.encode()), "size": 1, "file_name": "a.m4a",
                                      "recorded_at": 1.0, "counterpart": cp, "meta": meta, "transcript": "",
                                      "summary": "", "todos": "[]", "status": "done"})
        store.update("call_records", rid, counterpart_source="")
    assert svc.migrate_contacts() == 3
    a, b, c = svc.get("cr-old1"), svc.get("cr-old2"), svc.get("cr-old3")
    assert a["counterpart"] == "" and a["number"] == "13800138000" and CR.display_name(a) == "138 0013 8000"
    assert b["counterpart_source"] == "llm" and c["counterpart_source"] == "phone"
    assert svc.migrate_contacts() == 0


# ------------------------------------------------------------------------------------------- 2. 我 / 对方 chat
def test_dialog_channels_and_swap(env):
    c = env["c"]
    env["asr"].text = "我：喂，大姐。\n对方：明天把合同发我。\n我：好的。"
    meta = {"name": "大姐", "name_source": "trollrecorder"}
    rid = upload(c, AUDIO, "audio.mixed.m4a", meta=json.dumps(meta, ensure_ascii=False)).json()["id"]
    wait(env)
    d = c.get(f"/api/callrec/items/{rid}").json()
    lines = d["dialog"]["lines"]
    assert [(ln["who"], ln["name"]) for ln in lines] == [("me", "我"), ("other", "大姐"), ("me", "我")]
    assert d["dialog"]["how"] == "channels"
    s = c.post(f"/api/callrec/items/{rid}/swap", json={"swap": True}).json()
    assert [ln["who"] for ln in s["dialog"]["lines"]] == ["other", "me", "other"] and s["swap_sides"] is True
    assert env["svc"].get(rid)["transcript"] == "我：喂，大姐。\n对方：明天把合同发我。\n我：好的。"   # unchanged
    assert c.post(f"/api/callrec/items/{rid}/swap", json={}).json()["swap_sides"] is False   # toggles back


def test_dialog_mono_uses_me_label_then_direction():
    t = "说话人A：喂，黄姐。\n说话人B：你明天来一趟。\n说话人A：好。\n续一句没有标注"
    rec = {"transcript": t, "me_label": "说话人A", "counterpart": "黄艳", "counterpart_source": "trollrecorder"}
    d = CR.dialog(rec)
    assert [ln["who"] for ln in d["lines"]] == ["me", "other", "me"] and d["lines"][2]["text"].endswith("续一句没有标注")
    assert d["lines"][1]["name"] == "黄艳" and d["how"] == "llm"
    # no me_label: incoming = I answer first, outgoing = the callee answers first
    assert CR.dialog({**rec, "me_label": "", "direction": "呼入"})["me_label"] == "说话人A"
    assert CR.dialog({**rec, "me_label": "", "direction": "呼出"})["me_label"] == "说话人B"
    sw = CR.dialog({**rec, "swap_sides": 1})
    assert sw["me_label"] == "说话人B" and sw["how"] == "llm+swap"
    # no labels at all (omni plain text): one neutral block
    assert CR.dialog({"transcript": "一整段没有说话人"})["lines"] == [{"who": "unknown", "name": "", "text": "一整段没有说话人"}]
    # three cam++ speakers: everyone but me is the contact
    three = CR.dialog({"transcript": "说话人A：甲\n说话人B：乙\n说话人C：丙", "me_label": "说话人B"})
    assert [ln["who"] for ln in three["lines"]] == ["other", "me", "other"]
    # a summary that still says 说话人X is relabelled at render time
    assert CR.relabel_summary("说话人B让说话人A明天去一趟", rec) == "黄艳让我明天去一趟"


def test_summary_prompt_names_and_me_label(env):
    c = env["c"]
    seen = {}
    orig = env["llm"].complete

    async def spy(system, user, max_tokens=800):
        seen["system"], seen["user"] = system, json.loads(user)
        return await orig(system, user, max_tokens)
    env["llm"].complete = spy
    env["asr"].text = "说话人A：喂，大姐。\n说话人B：明天把合同发我。"
    _llm(env, me_label="说话人A", todos=[{"text": "明天把合同发给大姐", "owner": "me", "due": "2026-12-08", "from_contact": True},
                                       {"text": "大姐周五回电", "owner": "other", "due": "周五", "from_contact": False},
                                       "旧格式的一条"])
    meta = {"name": "大姐", "name_source": "trollrecorder", "number": "13800138000", "number_source": "trollrecorder",
            "direction": "incoming"}
    rid = upload(c, AUDIO, "audio.mixed.m4a", meta=json.dumps(meta, ensure_ascii=False)).json()["id"]
    wait(env)
    for bad in ("说话人A", "说话人B", "来电者", "接听者"):
        assert bad in seen["system"]   # named as forbidden
    assert "不要出现" in seen["system"] and '"me_label"' in seen["system"] and '"owner"' in seen["system"]
    assert seen["user"]["联系人"] == "大姐" and seen["user"]["号码"] == "138 0013 8000" and seen["user"]["方向"] == "呼入"
    assert "说话人A/B" in seen["user"]["转写标注"]
    row = env["svc"].get(rid)
    assert row["me_label"] == "说话人A"
    d = c.get(f"/api/callrec/items/{rid}").json()
    assert [ln["who"] for ln in d["dialog"]["lines"]] == ["me", "other"]
    items = d["todo_items"]
    assert items[0] == {"text": "明天把合同发给大姐", "owner": "me", "due": "2026-12-08", "from_contact": True,
                        "hash": items[0]["hash"]} and len(items[0]["hash"]) == 12
    assert items[1]["owner"] == "other" and items[1]["due"] == ""          # 「周五」 is no ISO date
    assert items[2]["text"] == "旧格式的一条" and items[2]["owner"] == "me" and items[2]["legacy"]
    assert d["todos"] == ["明天把合同发给大姐", "大姐周五回电", "旧格式的一条"]   # plain texts for older apps
    assert d["todos_for_me"] == 2


def test_me_label_ignored_for_channel_transcripts():
    import asyncio

    class L:
        async def complete(self, s, u, m):
            return json.dumps({"summary": "x", "todos": [], "me_label": "说话人A"})
    r = asyncio.run(CR.summarize(L(), "我：喂\n对方：你好", {}))
    assert r["me_label"] == "" and r["todos"] == []


def test_resummarize_keeps_old_on_failure(env):
    c = env["c"]
    rid = upload(c).json()["id"]
    wait(env)
    old = env["svc"].get(rid)["summary"]
    env["llm"].fail = True
    assert c.post(f"/api/callrec/items/{rid}/resummarize").json()["started"]
    wait(env)
    row = env["svc"].get(rid)
    assert row["summary"] == old and row["summary_ok"] == 1 and "摘要失败" in row["error"]
    env["llm"].fail = False
    _llm(env, summary="新摘要：我答应明天发合同。")
    assert c.post(f"/api/callrec/items/{rid}/resummarize").json()["started"]
    wait(env)
    row = env["svc"].get(rid)
    assert row["summary"].startswith("新摘要") and row["error"] == "" and row["summary_ok"] == 1
    st = c.get(f"/api/callrec/items/{rid}/status").json()
    assert st["delete_ok"]   # the delete gate is not disturbed by a re-summary
    assert c.post("/api/callrec/items/nope/resummarize").status_code == 404


def test_clean_todos_edge_cases():
    assert CR.clean_todos(None) == [] and CR.clean_todos("x") == []
    t = CR.clean_todos([{"text": " a ", "owner": "boss"}, {"text": ""}, {"todo": "b", "due": "2026-12-08 15:00"}, " c "])
    assert t == [{"text": "a", "owner": "me", "due": "", "from_contact": False},
                 {"text": "b", "owner": "me", "due": "2026-12-08 15:00", "from_contact": False}, "c"]


# ------------------------------------------------------------------------------------------- 4. wiring (static)
def _src(name):
    return (IOS / name).read_text(encoding="utf-8")


def test_no_unknown_counterpart_text_anywhere():
    for p in list(IOS.glob("*.swift")) + [WEB]:
        assert "未知对方" not in p.read_text(encoding="utf-8"), p.name
    assert "未知号码" in _src("CallRecorderView.swift") and "未知号码" in WEB.read_text()


def test_ios_trollrecorder_lookup_is_read_only():
    meta = _src("CallRecMeta.swift")
    for k in ("/var/mobile/Library/Preferences/wiki.qaq.trapp", "sqlite3_open_v2", "SQLITE_OPEN_READONLY", "sqlite_master",
              "PRAGMA table_info", "$objects", "NS.keys", "timeWindow: Double = 90", "contactName", "remark", "nickname",
              "phonenumber", "callerid", "isoutgoing", "bundleid", "CNContactStore.authorizationStatus", "-wal"):
        assert k in meta, k
    code = "\n".join(ln for ln in meta.splitlines() if not ln.strip().startswith("///"))
    # nothing is written / removed except aiw's own tmp copy of a database
    assert "createFile" not in code and ".write(" not in code and not re.search(r"\bmoveItem\(", code)
    assert code.count("removeItem(") == 1 and "try? fm.removeItem(atPath: tmpDir)" in code
    assert "SQLITE_OPEN_READWRITE" not in code and "UPDATE " not in code and "INSERT " not in code and "DELETE " not in code
    cr = _src("CallRecorder.swift")
    # priority + both fields + sources, and the call history fallback kept
    for k in ('m["name_source"] = "trollrecorder"', 'm["number_source"] = "trollrecorder"', '"call_history"',
              'callHistory(limit: 30', "/api/callrec/meta", "/api/callrec/missing_names", "func runMetaDiag",
              "func backfillNames", "sendMetaUpdate", "CallTodos.shared.notifyIfNeeded"):
        assert k in cr, k
    assert cr.index('m["name_source"] = "trollrecorder"') < cr.index('m["name_source"] = "call_history"')
    # no new privileged helper command
    helper = (ROOT / "apps/ios/Helper/aiwhelper.m").read_text()
    assert "callrec-meta" not in helper and "callrec-db" not in helper


def test_ios_settings_diag_and_detail_view():
    v = _src("CallRecorderView.swift")
    for k in ("巨魔元数据诊断", "MetaDiagView", "通话待办提醒", "补全旧通话记录的联系人", "对方要你做的事", "加入提醒事项", "全部加入",
              "已加入", "交换我/对方", "重新生成摘要", "/swap", "/resummarize", "CallChatBubble", "Color.blue", "Color.orange",
              'r.o("dialog").a("lines")', "listRowSeparator(.hidden)", "todo_items"):
        assert k in v, k
    # the chat: me right, contact left, the name above the contact's bubble
    bub = v[v.index("struct CallChatBubble"):]
    assert "me ? .trailing : .leading" in bub and 'Text(me ? "我" : line.s("name"))' in bub


def test_ios_reminders_only_on_tap_and_notification():
    t = _src("CallTodos.swift")
    for k in ("requestFullAccessToReminders", "requestAccess(to: .reminder)", "EKReminder(eventStore: store)",
              "defaultCalendarForNewReminders", "dueDateComponents", "来自与", "callrec.todoNotify", "?? true",
              "callrec/\\(rid)", "让你：", "点开加入提醒事项", "notificationSettings()", '"me", "both"'):
        assert k in t, k
    # a reminder is saved only inside add(), which only the detail page's buttons call
    assert t.count("store.save(") == 1
    add_fn = t[t.index("@MainActor func add("):t.index("@MainActor func addAll(")]
    assert "store.save(" in add_fn
    notify = t[t.index("func notifyIfNeeded"):]
    assert "store.save" not in notify and "add(" not in notify.replace("center().add(", "").replace(".add(UNNotificationRequest", "")
    views = _src("CallRecorderView.swift")
    assert "todoStore.add(" in views and "todoStore.addAll(" in views
    for p in IOS.glob("*.swift"):
        if p.name not in ("CallTodos.swift", "CallRecorderView.swift"):
            assert "CallTodos.shared.add" not in p.read_text(encoding="utf-8"), p.name
    info = plistlib.loads((ROOT / "apps/ios/Info.plist").read_bytes())
    for k in ("NSRemindersUsageDescription", "NSRemindersFullAccessUsageDescription"):
        assert "提醒事项" in info[k] and "加入提醒事项" in info[k]
    assert info["CFBundleShortVersionString"] == "4.0.28" and info["CFBundleVersion"] == "102"   # not bumped here
    dl = _src("DeepLink.swift")
    assert 'case "callrec":' in dl and "case callrec(String)" in dl
    assert "case .callrec(let id):" in _src("ThreadsView.swift") and "CallRecordDetail(id: t.id)" in _src("ThreadsView.swift")


def test_web_chat_colours_and_todos():
    js = WEB.read_text(encoding="utf-8")
    for k in ("ME_COLOR", "OTHER_COLOR", "display_name", "dialogHtml", "对方要你做的事", "交换我/对方", "重新生成摘要",
              "/resummarize", "/swap", "todo_items"):
        assert k in js, k


def test_privacy_log_lines_still_clean():
    src = (ROOT / "services/api/aiw_api/callrec.py").read_text()
    logs = [ln for ln in src.splitlines() if re.search(r"\blog\.(info|warning|error|debug|exception)\(", ln)]
    assert logs
    for ln in logs:
        for bad in ("counterpart", "number", "todos", "dialog", "me_label", "display_name"):
            assert bad not in ln, ln
    for name in ("CallRecMeta.swift", "CallTodos.swift"):
        assert "NSLog" not in _src(name) and "print(" not in _src(name)
