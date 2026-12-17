"""v4.0.57 (OpenSkydive ideas): screen_plan runs a whole intent in one call - steps written as words are resolved
against the newest tree, waits poll the device here instead of costing a model turn, risky steps stop the plan and ask
first; the Mac app clicks in the background (window-targeted events posted to the app, the real pointer stays)."""
import asyncio
from pathlib import Path

from aiw_api import device_bridge as DB
from aiw_api import screen_control as SC

import test_v4048_realtime_control as RC

ROOT = Path(__file__).resolve().parent.parent
TREE = RC.MAC_TREE


def test_find_element_prefers_exact_and_entries():
    assert SC.find_element(TREE, "新闻") == 3
    assert SC.find_element(TREE, "发送") == 2
    assert SC.find_element(TREE, "地址", entry=True) == 1
    assert SC.find_element(TREE, "没有这个") is None
    t = '[0] window "x" (0,0,100,100)\n[1]  staticText "登录 帮助" (0,0,50,10)\n[2]  button "登录" (0,20,40,20) tap'
    assert SC.find_element(t, "登录") == 2          # the exact label beats a line that only contains it


def test_plan_step_parsing():
    assert SC.plan_step({"tap": "新闻"}, TREE)[1:3] == ("screen_tap", {"index": 3})
    assert SC.plan_step({"tap": [10, 20]}, TREE)[1:3] == ("screen_tap", {"x": 10, "y": 20})
    assert SC.plan_step({"tap": 2}, TREE)[1:3] == ("screen_tap", {"index": 2})
    e, n, a, _ = SC.plan_step({"type": "天气", "into": "地址和搜索栏", "enter": True}, TREE)
    assert (e, n, a) == (None, "screen_type", {"text": "天气", "enter": True, "index": 1})
    assert SC.plan_step({"open": "https://x.com"}, TREE)[2] == {"url": "https://x.com"}
    assert SC.plan_step({"open": "备忘录"}, TREE)[2] == {"app": "备忘录"}
    assert SC.plan_step({"key": "cmd+t"}, TREE)[2] == {"key": "cmd+t"}
    assert SC.plan_step({"tap": "不存在"}, TREE)[0]
    assert SC.plan_step({"fly": 1}, TREE)[0]
    assert SC.cond_met({"text": "新闻"}, TREE, "") and not SC.cond_met({"gone": "新闻"}, TREE, "")
    assert SC.cond_met({"changed": True}, TREE, "old") and not SC.cond_met({"changed": True}, TREE, TREE)
    assert "screen_plan" in SC.SCREEN_TOOLS and "screen_plan" in SC.NOTE


async def test_plan_runs_steps_and_waits_in_one_call(tmp_path):
    store, hub, sims, sc, frames, ctx = await RC._screen(tmp_path)
    await sc.start("mac")
    mac = sims["mac"]
    n0 = len(mac.sent)
    out = await sc.run_tool("screen_plan", {"steps": [
        {"key": "cmd+t"}, {"type": "天气", "into": "地址和搜索栏", "enter": True}, {"wait": {"text": "新闻"}},
        {"tap": "新闻"}], "until": {"text": "新标签页"}})
    assert out.startswith("已完成全部 4 步"), out
    acts = [s for s in mac.sent[n0:] if s[0] not in ("mac_screenshot", "mac_tree")]
    assert acts == [("mac_key", {"keys": "cmd+t"}), ("mac_type", {"text": "天气", "enter": True, "index": 1}),
                    ("mac_press", {"index": 3})]
    assert "【屏幕控件】" in out
    await sc.close()


async def test_plan_stops_before_a_send_and_on_timeout(tmp_path):
    store, hub, sims, sc, frames, ctx = await RC._screen(tmp_path)
    await sc.start("mac")
    mac = sims["mac"]
    out = await sc.run_tool("screen_plan", {"steps": [{"key": "cmd+l"}, {"tap": "发送"}, {"key": "cmd+t"}]})
    assert "第 2 步" in out and "先问用户" in out and "confirmed=true" in out
    assert ("mac_press", {"index": 2}) not in mac.sent and ("mac_key", {"keys": "cmd+t"}) not in mac.sent
    out = await sc.run_tool("screen_plan", {"steps": [{"wait": {"text": "永远不会出现"}, "timeout_ms": 500}, {"key": "cmd+t"}]})
    assert "第 1 步没等到" in out and ("mac_key", {"keys": "cmd+t"}) not in mac.sent
    out = await sc.run_tool("screen_plan", {"steps": [{"key": "x"}] * 13})
    assert "最多" in out
    await sc.close()


async def test_plan_refuses_stale_index_and_stops_on_barge_in(tmp_path):
    store, hub, sims, sc, frames, ctx = await RC._screen(tmp_path)
    await sc.start("mac")
    mac = sims["mac"]
    mac.tree = RC.MAC_TREE
    orig = mac.send

    async def send(m):   # the page changes after the first key press
        if m.get("tool") == "mac_key":
            mac.tree = '[0] window "结果" (0,0,1440,900)\n[1]  link "第一条" (10,10,50,20) tap'
        await orig(m)
    hub.online["mac1"]["send"] = send
    out = await sc.run_tool("screen_plan", {"steps": [{"key": "return"}, {"tap": 3}]})
    assert "序号不再可靠" in out
    out = await sc.run_tool("screen_plan", {"steps": [{"tap": "第一条"}]})
    assert out.startswith("已完成") and ("mac_press", {"index": 1}) in mac.sent
    job = asyncio.ensure_future(sc.run_tool("screen_plan", {"steps": [{"wait": {"ms": 3000}}, {"key": "cmd+t"}]}))
    await asyncio.sleep(0.2)
    await sc.cancel("用户说：停")
    out = await asyncio.wait_for(job, 2)
    assert "停" in out and ("mac_key", {"keys": "cmd+t"}) not in mac.sent
    await sc.close()


def test_mac_app_background_click_sources():
    src = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "apps" / "mac" / "Sources").glob("*.swift")}
    bg = src["BgPointer.swift"]
    assert "postToPid" in bg and "NSEvent.mouseEvent" in bg and "mouseEventWindowUnderMousePointer" in bg
    assert "CGWindowListCopyWindowInfo" in bg and "OpenSkydive" in bg          # MIT attribution
    mc = src["MacControl.swift"]
    assert "BgPointer.click" in mc and "bgClicks" in mc and '"pointer"' in mc
    assert "后台点击" in src["App.swift"]
    assert "pointer" in DB.TOOLS["mac_click"][3]
