"""v4.0.18 iPhone 界面控制提速 (task-b24: 「打开微信找到文件传输助手并发送消息：你好」 took 120 s / 15 steps).

- startup: an iPhone task no longer runs integrations.load_tools (MCP servers, connectors, OAuth refresh) - its
  extras are narrowed to web/session tools anyway - and every task logs its startup phases (startup_ms), shown on
  the iPhone task's 「目标：我的 iPhone」 event;
- iOS UIControl: AX messages time out after 0.5 s, a tree read has a 2.5 s budget (partial tree past it), an empty
  tree is re-read after 0.3 s, the verification read waits for the screen to settle (pixel diff < 1 %, ≤1.2 s),
  ui_open_app waits (≤2 s) for content below the status bar, ui_type enter=true presses 发送/Send (focusing the field
  when needed) before the return key and says whether it went out (sent / send_method);
- the server passes sent through (note / warning), the iPhone prompt says done directly (no note_finding /
  update_plan), done ticks the whole plan, and an empty-args call of a tool without required args is no error."""
import asyncio
import contextlib
import os
import re
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
SWIFT = ROOT / "apps/ios/Sources/UIControl.swift"


def _src() -> str:
    return SWIFT.read_text(encoding="utf-8")


def _func(src: str, sig: str) -> str:
    """the body of one Swift func (from its signature to the matching closing brace)"""
    i = src.index(sig)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("unbalanced " + sig)


# ------------------------------------------------------------------ iOS: AX timeouts and the read budget
def test_ax_message_timeout_lowered():
    src = _src()
    assert "static let axMsgTimeout: Float = 0.5" in src
    assert "_ = ax.timeout?(sw, Self.axMsgTimeout)" in src
    assert "ax.timeout?(sw, 2)" not in src and "ax.timeout?(a, 3)" not in src
    once = _func(src, "private func readOnce(")
    assert once.count("ax.timeout?(app, Self.axMsgTimeout)") == 2   # before the per-node reads and before the walk


def test_tree_read_has_a_time_budget_and_returns_partial():
    src = _src()
    assert "static let readBudget: Double = 2.5" in src
    copy = _func(src, "private func copy(_ el: AXRef, _ n: Int)")
    assert "!pastDeadline()" in copy                                       # every attribute read stops past the budget
    walk = _func(src, "private func walk(")
    assert walk.count("!pastDeadline()") == 2
    once = _func(src, "private func readOnce(")
    assert "if pastDeadline() { break }" in once and "let partial = pastDeadline()" in once
    objc = _func(src, "private func objcElements(")
    assert "if pastDeadline() { break }" in objc
    read = _func(src, "private func readNodes(")
    assert "self.readDeadline = Date().addingTimeInterval(budget)" in read
    assert "readDeadline = nil" in read                                    # cleared even after an ObjC exception
    tree = _func(src, "private func tree(")
    assert 'out["partial"] = true' in tree and 'out["read_ms"]' in tree


def test_ax_reads_stay_on_main_thread_inside_objc_try():
    """4.0.9 crashed on AX calls off the main thread: every new AX path goes through safeObjC(onMainThread: true)"""
    src = _src()
    assert "AIWObjCTry" in _func(src, "private func safeObjC<T>(")
    read = _func(src, "private func readNodes(")
    assert "safeObjC(onMainThread: true)" in read and "self.readOnce(" in read
    assert "safeObjC(onMainThread: true)" in _func(src, "private func fieldText(")
    # readOnce / walk / objcElements only ever run from inside that block
    # the definition + the call in readNodes + (v4.0.23 unlock-fix) the front-app fallback in lockReadSync, also inside
    # safeObjC(onMainThread: true)
    assert src.count("readOnce(maxDepth:") == 3
    lock = _func(src, "private func lockReadSync(")
    assert "safeObjC(onMainThread: true)" in lock and lock.index("safeObjC(onMainThread: true)") < lock.index("self.readOnce(")
    assert re.findall(r"\bwalk\(app,", src) and "safeObjC(onMainThread: true)" in _func(src, "private func axPress(")


def test_empty_tree_is_retried_briefly():
    src = _src()
    assert "static let emptyRetries = 2" in src and "static let emptyRetryWait: Double = 0.3" in src
    read = _func(src, "private func readNodes(")
    assert "Thread.sleep(forTimeInterval: Self.emptyRetryWait)" in read
    assert "attempt >= retries" in read and "Date().timeIntervalSince(started) > budget" in read
    snap = _func(src, "private func snapshot(store: Bool)")
    assert "retries: store ? Self.emptyRetries : 0" in snap                # the "before" look is not retried
    assert "budget: store ? Self.readBudget : Self.preReadBudget" in snap


def test_verify_waits_for_the_screen_to_settle_before_reading():
    src = _src()
    assert "static let stableDiff: Double = 0.01" in src and "static let settleMax: Double = 1.2" in src
    ws = _func(src, "private func waitStable(")
    assert "Self.pixDiff(prev, cur) < Self.stableDiff" in ws and "guard !prev.isEmpty" in ws
    va = _func(src, "private func verifyAfter(")
    assert va.index("waitStable(maxWait: Self.settleMax)") < va.index("snapshot(store: true)")
    assert 'out["settle_ms"]' in va and 'out["verify_ms"]' in va


def test_open_app_waits_for_content_below_the_status_bar():
    src = _src()
    assert "static let openContentWait: Double = 2.0" in src
    va = _func(src, "private func verifyAfter(")
    assert "while !Self.hasContent(post.nodes) && !skipTree(post.fg) && Date() < end" in va   # v4.0.61: + skip apps without a tree
    run = _func(src, "private func runSync(")
    assert 'contentWait: tool == "ui_open_app" ? Self.openContentWait : 0' in run


def _has_content(tree: str) -> bool:
    """Python twin of UIControl.hasContent: some node ends below y = 60 pt"""
    for m in re.finditer(r"\((-?\d+),(-?\d+),(\d+),(\d+)\)", tree):
        x, y, w, h = map(int, m.groups())
        if y + h > 60 and h > 0:
            return True
    return False


def test_has_content_rule_on_the_task_b24_trees():
    status_only = ('[0] text "13:43" (41,7,45,20)\n[1] element "中国电信" value="信号强度：4（共4格）" (285,19,19,8) tap\n'
                   '[2] element "中国联通" value="信号强度：4（共4格）" (285,29,19,3) tap\n'
                   '[3] element value="SSID, 3（共3格无线局域网信号）" (312,19,17,12) tap\n'
                   '[4] element "电池电量：53%" value="不在充电" (336,19,27,13) tap\n[5] button "返回Aiw" (12,30,31,13) tap')
    search = '[0] button "返回" (7,57,30,48) tap\n[1] textField (72,71,282,21) tap\n[2] text "搜索本地或网络结果" (77,71,156,20)'
    assert not _has_content(status_only) and _has_content(search)
    assert "nodes.contains { $0.frame.maxY > 60 && $0.frame.height > 0 }" in _src()


# ------------------------------------------------------------------ iOS: ui_type enter=true really sends
def test_type_enter_presses_send_before_the_return_key():
    src = _src()
    assert 'static let sendLabels: Set<String> = ["发送", "發送", "Send", "send", "SEND"]' in src
    ty = _func(src, "private func type(_ a: [String: Any])")
    assert ty.count("out.merge(submit(text, field: n))") == 2              # AX insert path and paste path
    assert "keyPress(0x07, 0x28)" not in ty                                # the bare return key is gone from type()
    sub = _func(src, "private func submit(")
    first_send = sub.index("findSendButton()")
    focus = sub.index("pressNode(f)")
    enter = sub.index("keyPress(0x07, 0x28)")
    assert first_send < focus < enter                                      # 发送 button → focus field + 发送 → return key
    for k in ('"send_button(', '"focus+send_button(', '"enter_key"', '"send_method"', '"sent"', '"field_value"', '"send_note"'):
        assert k in sub, k
    assert "let verifiable" in sub                                         # cleared only counts when the text was there
    fb = _func(src, "private func findSendButton()")
    assert "n.traits & (1 << 8) == 0" in fb and "hits.max { $0.frame.maxY < $1.frame.maxY }" in fb
    assert "budget: Self.preReadBudget, retries: 0" in fb


def test_swift_braces_balanced_and_no_crash_paths():
    src = _src()
    code = re.sub(r'"(?:\\.|[^"\\])*"', '""', src)                         # string literals out (labels with braces)
    code = re.sub(r"//[^\n]*", "", code)
    assert code.count("{") == code.count("}")
    assert code.count("(") == code.count(")")
    assert "fatalError" not in src and "try!" not in src


# ------------------------------------------------------------------ server: sent passthrough
def test_ui_type_sent_passthrough():
    from aiw_api.device_bridge import TOOLS, ui_action_result
    ok = ui_action_result("ui_type", {"typed": 2, "enter": True, "method": "ax_set_value", "send_method": "focus+send_button(ax_press)",
                                      "sent": True, "changed": False, "tree": "[0] textField (1,2,3,4)"})
    assert ok["changed"] is True and "已发出" in ok["note"] and "warning" not in ok
    bad = ui_action_result("ui_type", {"typed": 2, "enter": True, "send_method": "send_button→enter_key", "sent": False,
                                       "send_note": "按了回车，输入框里仍有文字", "changed": True})
    assert "仍有文字" in bad["warning"]
    plain = ui_action_result("ui_type", {"typed": 2, "enter": False, "changed": True})
    assert "warning" not in plain and "note" not in plain
    assert "自动点「发送」" in TOOLS["ui_type"][3]["enter"]["description"]


# ------------------------------------------------------------------ prompt / loop
def test_phone_prompt_says_done_directly():
    from agent_runtime import phone as ph
    assert "不要调用 note_finding" in ph.PROMPT and "不必调用 update_plan" in ph.PROMPT
    assert "done 会自动把清单全部勾上" in ph.PROMPT and "sent=true" in ph.PROMPT


def _phone_loop(script, extra, emit):
    from agent_runtime import AgentLoop
    from aiw_protocols import Task
    from llm_router import LLMRouter, ScriptedProvider
    from tool_router import ToolExecutor
    from aiw_api import phone_target as pt
    comp = pt.computer("iphone:ts")
    task = Task(prompt="打开微信找到文件传输助手并发送消息：你好", machine_id="iphone:ts")
    prov = ScriptedProvider(script)
    lp = AgentLoop(task, "s1", comp, LLMRouter([prov]), ToolExecutor(comp), extra_tools=extra, emit=emit)
    lp.cfg.make_plan = False
    return lp, prov


def _extra(calls):
    async def shot(a):
        calls.append(("device_ui_screenshot", a))
        return {"text": "iPhone 截图"}

    async def typ(a):
        calls.append(("device_ui_type", a))
        return {"typed": 2, "enter": True, "sent": True, "changed": True, "tree": "[0] element \"我,你好\" (0,394,390,58)"}
    return {"device_ui_screenshot": ({"name": "device_ui_screenshot", "parameters": {"type": "object", "properties": {"max_side": {"type": "integer"}}, "required": []}}, shot),
            "device_ui_type": ({"name": "device_ui_type", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}, typ)}


async def test_empty_args_screenshot_is_no_error_and_done_ticks_the_plan():
    events, calls = [], []

    async def emit(ev):
        events.append(ev)
    lp, prov = _phone_loop([("device_ui_screenshot", {}), ("device_ui_type", {"text": "你好", "enter": True}),
                            ("done", {"outcome": "done", "summary": "已发送「你好」"})], _extra(calls), emit)
    lp.plan_steps = ["打开微信", "进入文件传输助手", "发送你好"]
    t = await lp.run()
    assert t.status.value == "succeeded", t.result
    types = [str(getattr(e.type, "value", e.type)) for e in events]
    errors = [e.data.get("error") for e in events if "error" in str(getattr(e.type, "value", e.type))]
    assert not any("参数为空" in str(x) for x in errors), errors
    # no 「拒绝 done：清单还有未勾选的步骤」 and no extra update_plan round: done went through at once and ticked all
    assert not any("清单还有未勾选" in str(e.data.get("message") or "") for e in events)
    ticks = [e.data.get("done") for e in events if str(getattr(e.type, "value", e.type)).endswith("plan_update")]
    assert ticks and ticks[-1] == [0, 1, 2], (types, ticks)
    assert len(prov.requests) == 3 and [c[0] for c in calls] == ["device_ui_screenshot", "device_ui_type"]


async def test_empty_args_still_flagged_for_a_tool_with_required_args():
    events, calls = [], []

    async def emit(ev):
        events.append(ev)
    lp, _ = _phone_loop([("device_ui_type", {}), ("done", {"outcome": "done", "summary": "x"})], _extra(calls), emit)
    assert lp._args_optional("device_ui_screenshot") and not lp._args_optional("device_ui_type")
    assert not lp._args_optional("unknown_tool")
    await lp.run()
    errors = [str(e.data.get("error")) for e in events if "error" in str(getattr(e.type, "value", e.type))]
    assert any("device_ui_type 时参数为空" in x for x in errors), errors


def test_computer_task_keeps_the_plan_gate():
    src = (ROOT / "services/agent-runtime/agent_runtime/loop.py").read_text(encoding="utf-8")
    assert 'and not getattr(self, "_plan_fallback", False) and not getattr(self, "_phone", False)' in src
    assert 'os.environ.get("AIW_PLAN_AUTOTICK", "0") == "1"' in src


# ------------------------------------------------------------------ startup: no integrations for an iPhone task
def test_startup_marks():
    from aiw_api import sessions as sm
    sm._STARTUP.pop("t-x", None)
    sm._mark("t-x", "row")
    sm._mark("t-x", "integrations")
    got = sm.startup_ms("t-x")
    assert set(got) == {"row", "integrations"} and all(isinstance(v, int) and v >= 0 for v in got.values())
    assert sm.startup_ms("t-x", pop=True) == got and sm.startup_ms("t-x") == {}


def test_phone_startup_extras_skip_integrations():
    from aiw_api import phone_target as pt
    from agent_runtime import phone as ph
    assert pt.startup_extras(None, object()) == {}
    # what load_tools can yield never survives the iPhone narrowing (so skipping it changes no tool set)
    names = ["ext_weather", "mcp_srv_tool", "google_calendar_list", "connector_status", "device_ui_tap", "device_phone_status"]
    assert {k for k in ph.narrow({n: (None, None) for n in names}) if not k.startswith("device_")} == set()
    src = (ROOT / "services/api/aiw_api/sessions.py").read_text(encoding="utf-8")
    i = src.index("extra = _pt.startup_extras(self.store, self.secrets)")
    j = src.index("extra = await load_tools(self.store, self.secrets) if self.secrets else {}")
    assert i < j and "if phone:" in src[i - 300:i]                        # computer tasks still load them


class SpyCloud:
    def is_cloud(self, mid):
        return False


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    from aiw_api.config import MachineConfig, Settings
    from aiw_api.main import build_app
    from aiw_api import integrations
    from llm_router import LLMRouter, ScriptedProvider
    monkeypatch.setenv("VM_AGENT_FILES_ROOT", str(tmp_path / "vmfiles"))
    loaded = []

    async def spy_load_tools(store, secrets):
        loaded.append(1)
        await asyncio.sleep(0.5)   # a slow MCP server
        return {}
    monkeypatch.setattr(integrations, "load_tools", spy_load_tools)
    s = Settings(api_token="api-secret", agent_token="agent-secret", db_path=str(tmp_path / "db.sqlite"),
                 artifacts_dir=str(tmp_path / "artifacts"))
    s.ask_timeout_s = 20
    s.machines = [MachineConfig(id="ai-linux-001", provider="proxmox", provider_vm_id="100",
                                agent_endpoint="ws://127.0.0.1:1", desktop_http="http://127.0.0.1:1")]
    provs = []

    def factory():
        p = ScriptedProvider(provs[0] if provs else [])
        provs.append(p)
        return LLMRouter([p])
    app = build_app(s, llm_factory=factory)
    sessions = app.state.chat.sessions
    sessions.cloud = SpyCloud()
    hub = app.state.devices
    calls = []

    async def send(m):
        calls.append(m)
        res = {"ui_open_app": {"opened": True, "bundle_id": m["args"].get("bundle_id"), "foreground": m["args"].get("bundle_id"),
                               "changed": True, "tree": "[0] button \"搜索\" (329,57,30,40) tap"}}.get(m["tool"], {"ok": 1})
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(hub.on_result("ts", {"id": m["id"], "ok": True, "result": res})))
    await hub.register("ts", "ios", ["ui.control"], send, "巨魔 iPhone")
    sessions.store.kv_set("models", {**(sessions.store.kv_get("models", {}) or {}), "iphone_auto_approve": "all"})
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                               headers={"Authorization": "Bearer api-secret"})
    yield {"client": client, "app": app, "sessions": sessions, "calls": calls, "provs": provs, "loaded": loaded}
    for j in list(app.state.chat.jobs):
        j.cancel()
    await client.aclose()


async def _until(fn, timeout=15):
    for _ in range(int(timeout / 0.05)):
        r = fn()
        if r:
            return r
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


async def test_iphone_task_skips_load_tools_and_reports_startup(stack):
    store = stack["sessions"].store
    stack["provs"].append([("device_ui_open_app", {"bundle_id": "com.tencent.xin"}),
                           ("done", {"outcome": "done", "summary": "微信已打开"})])
    r = await stack["client"].post("/api/tasks", json={"prompt": "在我的 iPhone 上打开微信", "machine_id": "iphone:ts"})
    assert r.status_code == 200, r.text
    tid = r.json()["task"]["id"]
    t = await _until(lambda: (store.task(tid) or {}).get("status") in ("succeeded", "failed", "waiting_input") and store.task(tid))
    assert t["status"] == "succeeded", t
    assert stack["loaded"] == []                                           # no MCP / connector loading for the phone
    assert [c["tool"] for c in stack["calls"]] == ["ui_open_app"]
    ev = [e for e in store.events(t["session_id"]) if e.get("type") == "agent.message" and (e.get("data") or {}).get("target") == "iphone"]
    assert ev, "no 目标 event"
    sm = ev[0]["data"].get("startup_ms") or {}
    assert {"runner", "integrations", "tools", "ready"} <= set(sm), sm
    assert sm["integrations"] - sm["runner"] < 400                         # the 0.5 s spy never ran
    prov = next(p for p in stack["provs"][1:] if p.requests)
    names = {x["name"] for x in prov.requests[0].tools}
    assert {"device_ui_open_app", "device_ui_tap", "device_ui_type"} <= names
