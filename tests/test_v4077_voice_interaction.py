"""Voice controls across DeviceHub, realtime execution, and user-only controls."""
import asyncio
from dataclasses import replace

import pytest

import test_v4048_realtime_control as rc
import test_v4058_bg_seq_guard as seq
from test_v4071_screen_sessions import Eyes
from aiw_api import screen_control as sc
from aiw_api import omni_call as oc


async def test_confirmation_is_bound_to_action_turn_and_device(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    try:
        await c.start("mac")
        a = {"text": "晚上见", "enter": True, "confirmed": True}
        assert "先问" in await c.run_tool("screen_type", a)
        c.note_user("确认", final=False)
        assert "先问" in await c.run_tool("screen_type", a)
        c.note_user("确定")
        assert "先问" in await c.run_tool("screen_type", dict(a, text="明天见"))
        c.note_user("好")
        c.pending_confirm.expires = 0
        assert "先问" in await c.run_tool("screen_type", a)
        c.note_user("好的。")
        assert "已完成" in await c.run_tool("screen_type", a)
        assert "先问" in await c.run_tool("screen_type", a)
        assert len([1 for t, _ in sims["mac"].sent if t == "mac_type"]) == 1
        c.note_user("同意")
        await c.start("iphone")
        assert c.pending_confirm is None
    finally:
        await c.close()


async def test_false_done_and_missing_evidence(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    try:
        await c.start("mac")
        done = {"action": "done", "args": {"summary": "已完成"}}
        async def failed(*a, **kw):
            return {"ok": True, "result": {"changed": False}}
        hub.call = failed
        eyes = Eyes({"action": "tap", "args": {"index": 3}}, done, done)
        c.vision_factory = lambda: eyes
        result = await c.run_tool("screen_do", {"goal": "选择新闻", "max_steps": 3})
        assert result.startswith("【未完成】")
        eyes = Eyes(done, {"verified": True, "summary": "仅猜测"})
        result = await c.run_tool("screen_do", {"goal": "找到新闻"})
        assert "没有足够" in result
        assert sc.Receipt.action("ui_tap", {}, {"ok": True, "result": {}}).state == "unverified"
    finally:
        await c.close()


async def test_frame_sharing_and_action_boundary(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    c.video_ok = lambda: False
    try:
        await c.start("iphone")
        phone = sims["phone"]
        phone.sent.clear()
        await asyncio.gather(c.capture("screenshot"), c.capture("screenshot", reuse=True))
        await c.capture("screenshot", reuse=True)
        assert [t for t, _ in phone.sent].count("ui_screenshot") == 1
        await c.run_tool("screen_do", {"goal": "打开微信"})
        assert c.stats["direct"] == 1
        await c.capture("screenshot", reuse=True)
        await c.capture("tree", reuse=True)
        assert [t for t, _ in phone.sent] == ["ui_screenshot", "ui_open_app", "ui_screenshot"]
        assert not sc.quick_goal("打开微信后搜索新闻", "iphone")
    finally:
        await c.close()


async def test_teaching_does_not_operate_and_guide_is_visible(tmp_path):
    _, hub, sims, call, sent = await rc._call(tmp_path)
    call._prepare_screen()
    call.backend = rc._Backend()
    c = call.screen
    try:
        await c.client_event({"action": "teaching", "enabled": True})
        out = await call.bridge.run("screen_guide", {"nx": 500, "ny": 260, "hint": "点这里", "device": "mac"})
        assert "已圈出" in out
        assert any(e.get("state") == "guide" and e.get("jpeg") and e["nx"] == 500 for e in sent)
        assert "只读" in await call.bridge.run("screen_tap", {"index": 3})
        assert "只读" in await call.bridge.run("screen_plan", {"steps": [{"key": "cmd+t"}]})
        assert "只读" in await call.bridge.run("create_aiw_task", {"goal": "切到后台操作"})
        await c.client_event({"action": "teaching", "enabled": False})
        assert "已完成" in await c.run_tool("screen_tap", {"index": 3})
    finally:
        await call.finish("hangup")


@pytest.mark.parametrize("scenario", ["ok", "expired", "changed", "cancelled", "reconnected"])
async def test_cross_device_fill_needs_client_and_same_screen(tmp_path, scenario):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    events = []
    async def notify(ev):
        events.append(ev)
    c.notify = notify
    mac = seq.SeqMac(hub)
    hub.online["mac1"]["send"] = mac.send
    try:
        await c.start("iphone")
        opts = {"device": "mac", "text": "周末天气", "field": "地址和搜索栏"}
        assert "单行" in await c.run_tool("screen_transfer", dict(opts, text="一行\n二行"))
        assert "预览" in await c.run_tool("screen_transfer", opts)
        ev = events[-1]
        assert ev["state"] == "transfer" and ev["target"] == "mac"
        await c.client_event({"action": "fill", "token": "bad"})
        assert c.draft and not any(t == "mac_type" for t, _ in mac.sent)
        if scenario == "expired":
            c.draft = replace(c.draft, expires=0)
        if scenario == "changed":
            mac.tree = mac.tree.replace("地址和搜索栏", "其他输入框")
        if scenario == "reconnected":
            hub.unregister("mac1")
            await hub.register("mac1", "mac", ["mac.control"], mac.send)
        if scenario == "cancelled":
            await c.client_event({"action": "stop"})
        await c.client_event({"action": "fill", "token": ev["token"]})
        await c.client_event({"action": "fill", "token": ev["token"]})
        writes = [a for t, a in mac.sent if t == "mac_type"]
        assert len(writes) == int(scenario == "ok")
        if writes:
            assert writes[0]["text"] == opts["text"] and writes[0]["enter"] is False
            assert events[-1]["state"] == "filled"
    finally:
        await c.close()


async def test_visual_confirmation_resumes_only_one_step(tmp_path):
    _, _, sims, c, *_ = await rc._screen(tmp_path)
    try:
        await c.start("mac")
        tap = {"action": "tap", "args": {"index": 2}}
        eyes = Eyes({"action": "need_confirm", "args": {"what": "确认发送", "next": tap}}, tap)
        c.vision_factory = lambda: eyes
        goal = {"goal": "发送当前消息"}
        assert "需要用户确认" in await c.run_tool("screen_do", goal)
        assert not any(t == "mac_press" for t, _ in sims["mac"].sent)
        c.note_user("确认")
        assert "需要用户确认" in await c.run_tool("screen_do", dict(goal, confirmed=True))
        assert [t for t, _ in sims["mac"].sent].count("mac_press") == 1
    finally:
        await c.close()


async def test_busy_device_and_switch_while_vision_pending(tmp_path):
    store, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    async def noop(*args):
        return True
    other = sc.ScreenControl(store, hub, noop, noop, video_ok=lambda: False)
    eyes = Eyes({"action": "tap", "args": {"index": 3}})
    eyes.resume.clear()
    c.vision_factory = lambda: eyes
    try:
        await c.start("mac")
        job = asyncio.create_task(c.run_tool("screen_do", {"goal": "查看新闻"}))
        await asyncio.wait_for(eyes.started.wait(), 2)
        assert "另一个通话" in await other.run_tool("screen_key", {"device": "mac", "key": "cmd+t"})
        await asyncio.wait_for(c.run_tool("screen_control", {"action": "start", "device": "iphone"}), 2)
        assert c.device == "iphone" and "停" in await job
        assert not any(t in ("mac_press", "mac_key") for t, _ in sims["mac"].sent)
        assert not hub.live_writers
        assert "已完成" in await other.run_tool("screen_key", {"device": "mac", "key": "cmd+t"})
    finally:
        eyes.resume.set()
        await c.close()
        await other.close()


async def test_mac_guide_marker_removed_on_dismiss(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    messages = []
    async def notify(m):
        messages.append(m)
    async def peer(m):
        if m["type"].startswith("guide"):
            messages.append(m)
        else:
            await sims["mac"].send(m)
    c.notify = notify
    hub.online["mac1"].update(send=peer, features={"screen_guide": True})
    try:
        await c.client_event({"action": "teaching", "enabled": True})
        await c.run_tool("screen_guide", {"device": "mac", "hint": "点击新闻", "nx": 75, "ny": 250})
        await c.client_event({"action": "dismiss"})
        guide, clear = [m for m in messages if m["type"].startswith("guide")]
        assert guide["foreground"] == "com.apple.Safari"
        assert clear == {"type": "guide_clear", "id": guide["id"]}
        assert c.teaching and c.marker is None
    finally:
        await c.close()


async def test_gemini_finished_user_input_is_final_before_tool():
    backend = object.__new__(oc.GeminiBackend)
    events = []
    async def emit(ev):
        events.append(ev)
    backend.heard, backend.emit = "", emit
    await backend._on({"serverContent": {"inputTranscription": {"text": "确认"}}})
    assert not events[-1]["final"]
    await backend._on({"serverContent": {"inputTranscription": {"finished": True}}})
    assert events[-1]["final"] and events[-1]["text"] == "确认"
    assert not backend.heard


async def test_screen_reads_do_not_rewrite_offline_queue(tmp_path, monkeypatch):
    store, hub, sims = await rc._hub(tmp_path)
    calls = []
    original = store.kv_set
    def track(key, value):
        if key == "device_pending":
            calls.append(value)
        return original(key, value)
    monkeypatch.setattr(store, "kv_set", track)
    for tool in ("mac_tree", "mac_screenshot"):
        assert (await hub.capture(tool, {}, "mac1"))["ok"]
    assert not calls
    await hub.call("mac_tree", {}, device_id="mac1")
    assert calls[0][0]["tool"] == "mac_tree" and calls[-1] == []
