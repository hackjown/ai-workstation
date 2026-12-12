"""v4.0.8 「我的 iPhone」 task target: the picker entry (GET /api/task_targets) only while iPhone 界面控制 is on and a
phone announced ui.control (offline listed, marked); machine_id iphone:<device_id> checked on task creation; an iPhone
task gets no computer (NoComputer, no VM tools, no cloud wake), only device_ui_* bound to that phone + the iPhone
system prompt; the phone screenshot reaches the model as an image; web / iOS wiring."""
import asyncio
import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path

os.environ["AIW_NO_AUTOAPP"] = "1"

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ["ui_open_app", "ui_tree", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_screenshot", "ui_cache_scan", "ui_cache_clean",
      "ui_draw", "ui_drag", "ui_pinch", "ui_slider"]   # v4.0.23 画面模式
VM_TOOLS = {"screenshot", "click", "double_click", "type", "keypress", "scroll", "open_app", "shell", "browser_open",
            "browser_navigate", "files_write", "files_read", "send_file", "bos_act", "bos_navigate", "request_takeover",
            "dispatch", "delegate", "cad_command", "image_edit", "read_file", "grep"}


def _jpeg_b64():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (59, 128), (200, 200, 200)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


async def _noop(m):
    pass


# ------------------------------------------------------------------ the picker entry
async def test_targets_only_with_switch_and_ui_control_phone(tmp_path):
    from aiw_api import phone_target as pt
    from aiw_api.device_bridge import DeviceHub
    from aiw_api.store import Store
    store = Store(str(tmp_path / "d.db"))
    hub = DeviceHub(store, ttl=5)
    assert pt.targets(store, hub) == []
    await hub.register("cal", "ios", ["calendar.read"], _noop, "普通 iPhone")
    assert pt.targets(store, hub) == []                                    # no ui.control: no entry
    await hub.register("ts", "ios", ["ui.control"], _noop, "巨魔 iPhone")
    t = pt.targets(store, hub)
    assert [x["id"] for x in t] == ["iphone:ts"] and t[0]["name"] == "我的 iPhone" and t[0]["online"] is True
    assert t[0]["label"] == "我的 iPhone"
    hub.unregister("ts")                                                   # offline: still listed, marked
    t = pt.targets(store, hub)
    assert t[0]["online"] is False and "离线" in t[0]["label"]
    store.kv_set("models", {"ui_control": "off"})                          # switch off: gone
    assert pt.targets(store, hub) == []
    store.kv_set("models", {})
    assert pt.targets(store, None)[0]["online"] is False                   # no live hub: known devices, offline


def test_check_machine_id(tmp_path):
    from aiw_api import phone_target as pt
    from aiw_api.store import Store
    store = Store(str(tmp_path / "d.db"))
    store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"]}, {"id": "plain", "caps": ["calendar.read"]}])
    assert pt.is_phone("iphone:ts") and not pt.is_phone("iphone:") and not pt.is_phone("ai-linux-001") and not pt.is_phone(None)
    assert pt.device_of("iphone:ts") == "ts"
    assert pt.check(store, "iphone:ts") is None
    assert "巨魔" in pt.check(store, "iphone:plain")
    assert "没有这台 iPhone" in pt.check(store, "iphone:nope")
    store.kv_set("models", {"ui_control": "off"})
    assert "关闭" in pt.check(store, "iphone:ts")


def test_api_targets_and_task_creation_checks(tmp_path):
    from fastapi.testclient import TestClient
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="tok", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = []
    app = build_app(s)
    h = {"Authorization": "Bearer tok"}
    with TestClient(app) as c:
        assert c.get("/api/task_targets", headers=h).json() == {"targets": []}
        assert c.post("/api/tasks", json={"prompt": "x", "machine_id": "iphone:ts"}, headers=h).status_code == 400
        app.state.store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"], "name": "巨魔 iPhone"},
                                           {"id": "plain", "caps": ["calendar.read"]}])
        t = c.get("/api/task_targets", headers=h).json()["targets"]
        assert [x["id"] for x in t] == ["iphone:ts"] and t[0]["online"] is False
        r = c.post("/api/tasks", json={"prompt": "x", "machine_id": "iphone:plain"}, headers=h)
        assert r.status_code == 400 and "巨魔" in r.json()["detail"]
        r = c.post("/api/chat/send", json={"text": "x", "machine_id": "iphone:nope"}, headers=h)
        assert r.status_code == 400
        app.state.store.kv_set("models", {"ui_control": "off"})
        r = c.post("/api/tasks", json={"prompt": "x", "machine_id": "iphone:ts"}, headers=h)
        assert r.status_code == 400 and "关闭" in r.json()["detail"]
        assert c.get("/api/task_targets", headers=h).json() == {"targets": []}
        assert c.post("/api/tasks", json={"prompt": "x", "machine_id": "no-such"}, headers=h).status_code == 503   # v4.0.21: no computer at all -> 没有在线的电脑 (was 404)


# ------------------------------------------------------------------ the loop: tools + prompt
def _loop(machine_id, extra):
    from agent_runtime import AgentLoop
    from aiw_protocols import Task
    from llm_router import LLMRouter, ScriptedProvider
    from tool_router import ToolExecutor
    from aiw_api import phone_target as pt
    comp = pt.computer(machine_id)
    task = Task(prompt="在我的 iPhone 上打开设置 App，截个图告诉我屏幕上有什么", machine_id=machine_id)
    return AgentLoop(task, "s1", comp, LLMRouter([ScriptedProvider([])]), ToolExecutor(comp), extra_tools=extra)


def test_loop_toolset_and_prompt_for_iphone_task():
    from tool_router.registry import tool_schemas
    fn = lambda a: None  # noqa: E731
    extra = {n: ({"name": n, "parameters": {}}, fn) for n in
             ["device_ui_tap", "device_ui_screenshot", "device_calendar_list", "web_search", "session_search",
              "ssh_exec", "remote_exec", "deploy_server", "mcp_x_y", "price_watch"]}
    lp = _loop("iphone:ts", extra)
    assert lp._phone and lp._desktop_free and not lp._web_lite and not lp._cad_task and not lp._image_task
    assert set(lp.extra_tools) == {"device_ui_tap", "device_ui_screenshot", "web_search", "session_search"}
    names = {t["name"] for t in tool_schemas([t[0] for t in lp.extra_tools.values()], hide=lp._hidden_tools())}
    assert names >= {"device_ui_tap", "device_ui_screenshot", "done", "fail", "ask_user"}
    assert not (names & VM_TOOLS), names & VM_TOOLS
    assert "本任务的目标是用户的 iPhone（iOS）" in lp.system and "com.apple.Preferences" in lp.system
    assert "com.tencent.xin" in lp.system and "点" in lp.system and "device_ui_open_app" in lp.system
    # an ordinary task is untouched
    lc = _loop("ai-linux-001", extra)
    assert not lc._phone and "ssh_exec" in lc.extra_tools and "iPhone（iOS）" not in lc.system
    assert "shell" in {t["name"] for t in tool_schemas([], hide=lc._hidden_tools())}


async def test_no_computer_refuses_everything():
    from aiw_api import phone_target as pt
    c = pt.computer("iphone:ts")
    r = await c.execute("computer.screenshot")
    assert not r.success and "iPhone" in r.error and c.provider.calls == ["computer.screenshot"]
    assert await c.observe() is None


# ------------------------------------------------------------------ end to end through the session manager
class SpyCloud:
    def __init__(self):
        self.woke = []

    def is_cloud(self, mid):
        return True

    async def wake(self, mid):
        self.woke.append(mid)

    @contextlib.asynccontextmanager
    async def hold(self, mid):
        yield


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    from aiw_api.config import MachineConfig, Settings
    from aiw_api.main import build_app
    from llm_router import LLMRouter, ScriptedProvider
    monkeypatch.setenv("VM_AGENT_FILES_ROOT", str(tmp_path / "vmfiles"))
    s = Settings(api_token="api-secret", agent_token="agent-secret", db_path=str(tmp_path / "db.sqlite"),
                 artifacts_dir=str(tmp_path / "artifacts"))
    s.ask_timeout_s = 20
    # the computer's agent endpoint is dead on purpose: an iPhone task must never reach it
    s.machines = [MachineConfig(id="ai-linux-001", provider="proxmox", provider_vm_id="100",
                                agent_endpoint="ws://127.0.0.1:1", desktop_http="http://127.0.0.1:1")]
    provs = []

    def factory():
        p = ScriptedProvider(provs[0] if provs else [])
        provs.append(p)
        return LLMRouter([p])
    app = build_app(s, llm_factory=factory)
    sessions = app.state.chat.sessions
    cloud = SpyCloud()
    sessions.cloud = cloud
    hub = app.state.devices
    calls, shot = [], _jpeg_b64()

    async def send(m):   # the phone answers at once
        calls.append(m)
        res = {"ui_open_app": {"opened": m["args"].get("bundle_id")},
               "ui_screenshot": {"jpeg_b64": shot, "width": 59, "height": 128, "scale": 1.0}}.get(m["tool"], {"ok": 1})
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(hub.on_result("ts", {"id": m["id"], "ok": True, "result": res})))
    await hub.register("ts", "ios", ["ui.control"], send, "巨魔 iPhone")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                               headers={"Authorization": "Bearer api-secret"})
    yield {"client": client, "app": app, "sessions": sessions, "cloud": cloud, "hub": hub, "calls": calls,
           "provs": provs, "shot": shot}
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


async def test_iphone_task_end_to_end(stack):
    store, sessions = stack["sessions"].store, stack["sessions"]
    stack["provs"].append([("screenshot", {}), ("shell", {"command": "ls"}),
                           ("device_ui_open_app", {"bundle_id": "com.apple.Preferences"}),
                           ("device_ui_screenshot", {}), ("done", {"summary": "设置首页：Apple ID、无线局域网、蓝牙"})])
    r = await stack["client"].post("/api/tasks", json={"prompt": "在我的 iPhone 上打开设置 App，截个图告诉我屏幕上有什么",
                                                       "machine_id": "iphone:ts"})
    assert r.status_code == 200, r.text
    tid = r.json()["task"]["id"]
    assert r.json()["task"]["machine_id"] == "iphone:ts"
    t = await _until(lambda: (store.task(tid) or {}).get("status") in ("waiting_confirm", "succeeded", "failed") and store.task(tid))
    assert t["status"] == "waiting_confirm", t
    assert (await stack["client"].post("/api/agent/confirm", json={"session_id": t["session_id"], "approve": True})).status_code == 200
    t = await _until(lambda: (store.task(tid) or {}).get("status") in ("succeeded", "failed") and store.task(tid))
    assert t["status"] == "succeeded", t
    assert [c["tool"] for c in stack["calls"]] == ["ui_open_app", "ui_screenshot"]
    assert stack["calls"][0]["args"] == {"bundle_id": "com.apple.Preferences"}
    assert stack["cloud"].woke == [] and "ai-linux-001" not in sessions._computers   # no computer touched
    prov = next(p for p in stack["provs"][1:] if p.requests)
    for req in prov.requests:
        names = {x["name"] for x in req.tools}
        assert {"device_ui_open_app", "device_ui_screenshot", "device_ui_tap"} <= names
        assert not (names & VM_TOOLS), names & VM_TOOLS
        assert "本任务的目标是用户的 iPhone（iOS）" in req.system
    assert prov.requests[0].screenshot_b64 is None                    # no VM screen, ever
    shots = [q.screenshot_b64 for q in prov.requests if q.screenshot_b64]
    assert shots == [stack["shot"]]                                   # the phone screenshot reaches the model
    after = next(q for q in prov.requests if q.screenshot_b64)
    assert "iPhone screen" in (after.note or "")
    assert any("REFUSED" in h and "shell" in h for h in prov.requests[-1].history)
    rows = (await stack["client"].get("/api/tasks")).json()
    row = next(x for x in rows if x["id"] == tid)
    assert row["target"] == "iphone" and row["machine_name"] == "我的 iPhone"


async def test_chat_with_iphone_target_makes_iphone_task_card(stack):
    chat = stack["app"].state.chat
    stack["provs"].append([("done", {"summary": "ok"})])
    out = await chat.send("打开设置截个图", machine_id="iphone:ts")
    assert out["route"] == "task"
    card = out["messages"][-1]
    assert card["data"]["machine_id"] == "iphone:ts" and card["data"]["machine_name"] == "我的 iPhone"
    assert card["data"].get("fast_path") is None
    tid = card["data"]["task_id"]
    store = stack["sessions"].store
    # done before any action is refused, then the script runs out: the task pauses and asks - without 接管桌面
    q = await _until(lambda: (store.task(tid) or {}).get("status") == "waiting_input" and store.task(tid))
    ev = [e for e in store.events(q["session_id"]) if e.get("type") == "agent.input_required"]
    assert ev and "我来接管桌面" not in ev[-1]["data"]["options"] and "接管桌面" not in ev[-1]["data"]["question"]
    assert stack["cloud"].woke == []


async def test_iphone_task_fails_clearly_without_ui_tools(stack):
    from aiw_api import phone_target as pt
    store = stack["sessions"].store
    tools, err = pt.task_tools(store, "iphone:ts", {"web_search": (None, None), "ssh_exec": (None, None),
                                                    "device_calendar_list": (None, None)}, stack["hub"])
    assert err is None and set(tools) == {"web_search"} | {"device_" + t for t in UI}
    store.kv_set("models", {"ui_control": "off"})   # the switch went off: no task, a clear reason, no computer
    with pytest.raises(pt.PhoneTargetError):
        await stack["sessions"].submit("打开设置", "iphone:ts", None)
    tools, err = pt.task_tools(store, "iphone:ts", {"web_search": (None, None), "ssh_exec": (None, None)}, stack["hub"])
    assert err and "关闭" in err and set(tools) == {"web_search"}
    assert stack["cloud"].woke == []


# ------------------------------------------------------------------ web + iOS wiring
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("f", ["app.js", "home.js"])
def test_web_js_syntax(f):
    r = subprocess.run(["node", "--check", str(ROOT / "apps/web" / f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_web_wiring():
    app = (ROOT / "apps/web/app.js").read_text()
    home = (ROOT / "apps/web/home.js").read_text()
    for s in ("/api/task_targets", "function taskMachine", "function pickTarget", "function renderTargetSel",
              "async function resolveWebTarget", "function chooseTargetModal", "我的 iPhone", "离线", "loadTargets();"):
        assert s in app, s
    assert 'lab.append("在哪做 ")' not in app
    assert home.count("resolveWebTarget") >= 2 and home.count("taskMachine()") >= 2 and "/^iphone:./.test(d.machine_id" in home
    css = (ROOT / "apps/web/ui.css").read_text()
    assert ".targetsel" in css and ".tmodal-card" in css


def test_ios_wiring():
    api = (ROOT / "apps/ios/Sources/API.swift").read_text()
    st = (ROOT / "apps/ios/Sources/SettingsView.swift").read_text()
    assert "var taskMachine" in api and "func setTarget" in api and '"task_target"' in api
    assert '"/api/task_targets"' in st and "api.setTarget(t.s(\"id\"))" in st and '"离线"' in st and "我的 iPhone" in st
    for f in ("AppIntents.swift", "ChatView.swift", "HomeChat.swift"):
        src = (ROOT / "apps/ios/Sources" / f).read_text()
        assert "API.shared.taskMachine" in src, f
        assert '"/api/tasks", ["prompt": text, "machine_id": API.shared.machine' not in src
    assert "API.isPhoneTarget(d.s(\"machine_id\"))" in (ROOT / "apps/ios/Sources/TaskCardV2.swift").read_text()


def test_auto_keyword_routing_rules(tmp_path):
    from aiw_api import phone_target as pt
    from aiw_api.store import Store

    # Phone operations
    assert pt.wants_phone("打开微信，读一下控件树") is True
    assert pt.wants_phone("在我的 iPhone 上打开设置截个图") is True
    assert pt.wants_phone("用手机查一下美团订单") is True
    assert pt.wants_phone("打开淘宝搜一下蓝牙耳机") is True
    assert pt.wants_phone("刷一下小红书") is True

    # VM / explicit computer / pure chat copywriting
    assert pt.wants_phone("在电脑上打开淘宝搜一下耳机") is False
    assert pt.wants_phone("在虚拟机里跑一下 docker ps") is False
    assert pt.wants_phone("用 VM 打开浏览器查机票") is False
    assert pt.wants_phone("帮我写一条微信朋友圈文案") is False
    assert pt.wants_phone("今天天气怎么样") is False

    store = Store(str(tmp_path / "auto.db"))
    store.kv_set("devices", [{"id": "ts", "caps": ["ui.control"], "name": "巨魔 iPhone"}])
    assert pt.resolve_target(store, "打开微信，读一下控件树", "auto:ai-linux-001") == ("iphone:ts", True)
    assert pt.resolve_target(store, "在电脑上跑个脚本", "auto:ai-linux-001") == ("ai-linux-001", False)
    assert pt.resolve_target(store, "打开微信", "ai-linux-001") == ("ai-linux-001", False)   # locked to VM
    # Explicit VM keywords with desktop UI tree (AT-SPI2) must NOT be hijacked to iPhone
    vm_tree_prompt = (
        "在办公开发的vm上面，请在桌面上打开文件管理器（不要用 shell），"
        "通过桌面控件树（desktop_ui_tree）查看当前窗口里的按钮和菜单，新建 atspi_test 文件夹"
    )
    assert pt.wants_phone(vm_tree_prompt) is False
    assert pt.wants_phone("通过桌面控件树查看文件管理器里的按钮") is False
    assert pt.resolve_target(store, vm_tree_prompt, "auto:ai-linux-001") == ("ai-linux-001", False)
    # Even if the UI picker was left sticky on iPhone, explicitly naming a VM/desktop escapes back to the VM
    store.upsert_machine({"id": "cloud-office", "name": "办公开发", "provider": "instabox", "provider_vm_id": "m_off",
                          "agent_endpoint": "ws://x", "desktop_endpoint": "instabox:"})
    assert pt.resolve_target(store, vm_tree_prompt, "auto:ai-linux-001") == ("cloud-office", False)
    assert pt.resolve_target(store, vm_tree_prompt, "iphone:ts", fallback_machine="ai-linux-001") == ("cloud-office", False)
    assert pt.resolve_target(store, "在电脑上打开文件管理器", "iphone:ts", fallback_machine="ai-linux-001") == ("ai-linux-001", False)
    # Normal phone prompt while locked on iPhone still stays on iPhone
    assert pt.resolve_target(store, "帮我看看设置里有什么", "iphone:ts", fallback_machine="ai-linux-001") == ("iphone:ts", True)

    # Computer skills (picked with 【技能：...】 or auto computer-only) and computer files escape sticky iPhone target
    assert pt.resolve_target(store, "【技能：video-remake】\n复刻这个视频", "iphone:ts", fallback_machine="ai-linux-001") == ("ai-linux-001", False)
    assert pt.resolve_target(store, "复刻这个视频", "iphone:ts", fallback_machine="ai-linux-001") == ("ai-linux-001", False)
    assert pt.resolve_target(store, "帮我处理一下这个文件", "iphone:ts", fallback_machine="ai-linux-001",
                             attachments=[{"name": "demo.mp4"}]) == ("ai-linux-001", False)
    # Explicitly naming iPhone still wins over casual words
    assert pt.resolve_target(store, "在我的 iPhone 上打开设置", "iphone:ts", fallback_machine="ai-linux-001") == ("iphone:ts", True)

    store.kv_set("models", {"ui_control": "off"})
    assert pt.resolve_target(store, "打开微信", "auto:ai-linux-001") == ("ai-linux-001", False)


async def test_auto_target_chat_and_tasks_end_to_end(stack):
    chat = stack["app"].state.chat
    stack["provs"].append([("done", {"summary": "ok"})])
    out = await chat.send("打开微信，读一下控件树", machine_id="auto:ai-linux-001")
    assert out["route"] == "task"
    card = out["messages"][-1]
    assert card["data"]["machine_id"] == "iphone:ts" and card["data"]["machine_name"] == "我的 iPhone"

    # Explicit VM keywords with auto target stay on VM (not iphone)
    r = await stack["client"].post("/api/tasks", json={"prompt": "在我的 iPhone 上打开设置截个图", "machine_id": "auto:ai-linux-001"})
    assert r.status_code == 200 and r.json()["task"]["machine_id"] == "iphone:ts"

    # Computer skill picked while client picker is stuck on iPhone must route to a computer (not iphone:ts)
    stack["provs"].append([("done", {"summary": "remade"})])
    out2 = await chat.send("【技能：video-remake】\n复刻这个视频", machine_id="iphone:ts")
    assert out2["route"] == "task"
    card2 = out2["messages"][-1]
    assert not str(card2["data"]["machine_id"]).startswith("iphone:"), card2["data"]
