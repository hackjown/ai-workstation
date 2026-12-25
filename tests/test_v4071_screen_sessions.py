"""Real DeviceHub + simulated clients, including delayed and stale operations."""
import asyncio
import json

import test_v4048_realtime_control as rc
import test_v4058_bg_seq_guard as seq
from aiw_api import screen_control as sc


class Eyes:
    model = "fake-vl"

    def __init__(self, *actions):
        self.actions = iter(actions)
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def describe(self, *args):
        self.started.set()
        await self.resume.wait()
        return json.dumps(next(self.actions))


async def test_device_isolation_and_failed_switch(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    await c.start("iphone")
    try:
        assert not hub.last_tree("mac1")
        c.available = lambda: {"iphone": "ph1"}
        out = await c.run_tool("screen_tap", {"device": "mac", "index": 1})
        assert "不可用" in out
        assert all(t != "ui_tap" for t, _ in sims["phone"].sent)
    finally:
        await c.close()


async def test_stop_while_thinking_and_queued(tmp_path, monkeypatch):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    await c.start("mac")
    e = Eyes({"action": "tap", "args": {"index": 3}})
    e.resume.clear()
    c.vision_factory = lambda: e
    monkeypatch.setattr(sc, "HALT_S", 0)
    job = asyncio.create_task(c.run_tool("screen_do", {"goal": "选择新闻栏目"}))
    try:
        await asyncio.wait_for(e.started.wait(), 2)
        other = asyncio.create_task(c.run_tool("screen_key", {"key": "cmd+t"}))
        await asyncio.sleep(0)
        await c.run_tool("screen_control", {"action": "stop"})
        e.resume.set()
        results = await asyncio.wait_for(asyncio.gather(job, other), 2)
        assert all("停" in r for r in results)
        assert not c.active and not hub.pending
        assert not any(t in ("mac_press", "mac_key") for t, _ in sims["mac"].sent)
    finally:
        await c.close()


async def test_index_is_bound_to_original_observation(tmp_path):
    store, hub, mac = await seq._seq_hub(tmp_path)
    async def noop(*args):
        return True
    c = sc.ScreenControl(store, hub, noop, noop, video_ok=lambda: False)
    await c.start("mac")
    try:
        old = hub.last_seq("mac1")
        mac.tree = rc.MAC_TREE.replace("新闻", "收藏")
        await hub.capture("mac_tree", {}, "mac1")
        assert hub.last_seq("mac1") != old
        out = await c.run_tool("screen_tap", {"index": 3, "seq": old})
        assert "变" in out or "过期" in out
        assert not any(t == "mac_press" and a.get("seq") != old for t, a in mac.sent)
    finally:
        await c.close()


async def test_live_actions_do_not_queue_for_reconnect(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    await c.start("mac")
    hub.unregister("mac1")
    try:
        out = await asyncio.wait_for(c.run_tool("screen_tap", {"index": 3}), 1)
        assert ("离线" in out or "不在线" in out) and not hub.pending
    finally:
        await c.close()


async def test_reconnect_during_decision_and_inflight_action(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    await c.start("mac")
    eyes = Eyes({"action": "tap", "args": {"index": 3}})
    eyes.resume.clear()
    c.vision_factory = lambda: eyes
    try:
        job = asyncio.create_task(c.run_tool("screen_do", {"goal": "选择新闻栏目"}))
        await asyncio.wait_for(eyes.started.wait(), 2)
        new_mac = rc.SimMac(hub)
        await hub.register("mac1", "mac", ["mac.control"], new_mac.send)
        eyes.resume.set()
        assert "未完成" in await job
        assert not any(t == "mac_press" for t, _ in new_mac.sent)
        await c.start("mac")
        pending = asyncio.Event()
        calls = []
        async def hold(m):
            if m.get("tool") == "mac_key":
                calls.append(m["id"])
                pending.set()
            else:
                await new_mac.send(m)
        hub.online["mac1"]["send"] = hold
        job = asyncio.create_task(c.run_tool("screen_key", {"key": "cmd+t"}))
        await asyncio.wait_for(pending.wait(), 2)
        hub.unregister("mac1")
        await hub.register("mac1", "mac", ["mac.control"], sims["mac"].send)
        assert "未核实" in await asyncio.wait_for(job, 1)
        assert not any(t == "mac_key" for t, _ in sims["mac"].sent)
        assert not await hub.on_result("mac1", {"id": calls[0], "ok": True})
    finally:
        eyes.resume.set()
        await c.close()


async def test_partial_read_cannot_prove_a_control_disappeared(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    try:
        await c.start("mac")
        async def partial(*args, **kwargs):
            return {"ok": True, "result": {"tree": rc.MAC_TREE.splitlines()[0], "partial": True}}
        hub.capture = partial
        met, _, _ = await c._wait({"gone": "发送"}, 300, rc.MAC_TREE)
        assert not met
        assert "过期" in await c.run_tool("screen_tap", {"index": 0})
        assert not any(t == "mac_press" for t, _ in sims["mac"].sent)
    finally:
        await c.close()
