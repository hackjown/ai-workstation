"""v4.0.78: fixes from 4.0.77 live iPhone (WeChat) & Mac (Word) voice-control logs."""
import asyncio
import pathlib
import re

import test_v4048_realtime_control as rc
import test_v4058_bg_seq_guard as seq
from aiw_api import omni_call as oc
from aiw_api import screen_control as sc
from aiw_api import screen_exec as se


def test_ios_live_touch_retry_and_ax_fallback_enabled():
    src = pathlib.Path("apps/ios/Sources/UIControl.swift").read_text(encoding="utf-8")
    assert "!liveAction" not in src
    assert "if liveAction || pre == nil" not in src
    # Still checks ticket cancellation / foreground / size inside retries
    assert src.count("try checkScreenAction()") >= 6


async def test_screen_guide_does_not_lock_teaching_without_ui_toggle(tmp_path):
    _, hub, sims, call, sent = await rc._call(tmp_path)
    call._prepare_screen()
    call.backend = rc._Backend()
    c = call.screen
    try:
        out = await call.bridge.run("screen_guide", {"nx": 500, "ny": 260, "hint": "审阅", "device": "mac"})
        assert "已圈出" in out
        assert not c.teaching
        # Model mis-calling screen_guide must NOT trap user in read-only mode
        tap_out = await call.bridge.run("screen_tap", {"index": 3})
        assert "只读" not in tap_out and "已完成" in tap_out
    finally:
        await call.finish("hangup")


def test_screen_do_and_screen_plan_timeout_exceed_30s():
    b = object.__new__(oc.GeminiBackend)
    b.tool_timeout = 30.0
    assert b._tool_timeout_for("screen_do") >= 100.0
    assert b._tool_timeout_for("screen_plan") >= 65.0
    assert b._tool_timeout_for("screen_tap") == 30.0


async def test_failed_tap_blocks_immediate_blind_type(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    try:
        await c.start("mac")
        # Force a tap failure (missing args -> err)
        bad = await c.run_tool("screen_tap", {})
        assert "要给" in bad
        # Immediate blind screen_type queued right after failed tap must be blocked
        blocked = await c.run_tool("screen_type", {"text": "42"})
        assert "已取消" in blocked
        assert not any(t == "mac_type" for t, _ in sims["mac"].sent)
        # After a successful tap, blind screen_type is allowed again
        ok_tap = await c.run_tool("screen_tap", {"index": 3})
        assert "已完成" in ok_tap
        ok_type = await c.run_tool("screen_type", {"text": "42"})
        assert "已完成" in ok_type
        assert any(t == "mac_type" for t, _ in sims["mac"].sent)
    finally:
        await c.close()


async def test_dual_device_start_reports_switch(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path, phone=True)
    try:
        out1 = await c.start("iphone")
        assert "iPhone" in out1 and "切换" not in out1
        out2 = await c.start("mac")
        assert "已从 iPhone 切换到 Mac" in out2 and "同一时刻只能控制一台设备" in out2
    finally:
        await c.close()


async def test_stale_index_attaches_fresh_tree_and_live_safe_remap(tmp_path):
    store, hub, mac = await seq._seq_hub(tmp_path)
    async def noop(*args):
        return True
    c = sc.ScreenControl(store, hub, noop, noop, video_ok=lambda: False)
    await c.start("mac")
    try:
        old = hub.last_seq("mac1")
        mac.tree = rc.MAC_TREE.replace("新闻", "收藏")
        await hub.capture("mac_tree", {}, "mac1")
        out = await c.run_tool("screen_tap", {"index": 3, "seq": old})
        assert "变" in out and "【屏幕控件】" in out and "收藏" in out and f"seq={hub.last_seq('mac1')}" in out
    finally:
        await c.close()

    # Live device-side STALE safely remaps a unique non-send button in the same foreground app
    store2, hub2, mac2 = await seq._seq_hub(tmp_path)
    await hub2.capture("mac_tree", {}, "mac1")
    old_seq = hub2.last_seq("mac1")
    # Shift index 3 ("新闻") to index 4 by inserting a benign staticText ahead of it, same foreground
    lines = rc.MAC_TREE.splitlines()
    idx3_line = lines[3]
    shifted = "\n".join(lines[:3] + ['[3]  staticText "时间 10:01" (10,10,60,20)', idx3_line.replace("[3]", "[4]", 1)] + lines[4:])
    mac2.tree = shifted
    res = await hub2.call(
        "mac_press",
        {"index": 3, "seq": old_seq},
        device_id="mac1",
        live={"intent": "i1", "generation": 1, "foreground": "com.apple.Safari", "connection": hub2.online["mac1"]["connection"]},
    )
    assert res["ok"] and res.get("remapped", {}).get("to") == 4

    # Never remap live enter=True typing
    await hub2.capture("mac_tree", {}, "mac1")
    old_seq2 = hub2.last_seq("mac1")
    mac2.tree = rc.MAC_TREE
    res_send = await hub2.call(
        "mac_type",
        {"index": 1, "text": "hello", "enter": True, "seq": old_seq2},
        device_id="mac1",
        live={"intent": "i2", "generation": 1, "foreground": "com.apple.Safari", "connection": hub2.online["mac1"]["connection"]},
    )
    assert not res_send["ok"] and res_send.get("stale")


async def test_unchanged_tree_dedup_and_safe_screen_tool_detail(tmp_path):
    _, hub, sims, c, *_ = await rc._screen(tmp_path)
    try:
        await c.start("mac")
        # First tap sees identical tree hash as start() -> deduped instead of repeating full tree
        out = await c.run_tool("screen_tap", {"index": 3})
        assert "控件列表未变" in out and "【屏幕控件】" not in out
    finally:
        await c.close()

    # Safe diagnostic detail logs reason + non-sensitive args without leaking typed text or PINs
    detail = oc._screen_tool_detail("screen_type", {"device": "mac", "index": 1, "text": "秘密123456"},
                                     "已完成设备动作\n【屏幕控件】\n[0] button")
    assert "秘密" not in detail and "123456" not in detail and "<8字>" in detail
    assert "【屏幕控件】" not in detail and "已完成设备动作" in detail

    # Word / document editing guidance present
    assert "cmd+f" in se.SYSTEM.lower() and "严禁先滚动" in se.SYSTEM
    assert "严禁在同一轮同时并发调用 screen_tap 和 screen_type" in sc.NOTE
