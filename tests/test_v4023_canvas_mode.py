"""v4.0.23 画面模式 (canvas mode) for iPhone visual / gesture tasks: mode detection, device_ui_draw / drag / pinch /
slider normalisation (canvas-relative coordinates, shapes, SVG paths, dense interpolation), the relaxed no-change rule
(the task-716 chick replay is no longer aborted), the 撤销/清除 guard, slider retries ≤ 2, phone_steps draw replay
across screen sizes, the region crop with a grid, and the iOS wiring."""
import asyncio
import base64
import io
import json
import math
import os
import re
from pathlib import Path
from types import SimpleNamespace

os.environ["AIW_NO_AUTOAPP"] = "1"
os.environ["AIW_PHONE_WAIT_SCALE"] = "0"
os.environ["AIW_PHONE_STEP_PAUSE"] = "0"

import pytest

from agent_runtime import canvas as CV
from agent_runtime import phone as PH
from aiw_api import device_bridge as DB
from aiw_api import phone_steps as PS
from aiw_api.store import Store

ROOT = Path(__file__).resolve().parent.parent
CHICK = "在iPhone手机上的备忘录里面画一只简笔画的小鸡，每屏查找备忘录"
NOTES_TREE = "\n".join([
    '[0] button "备忘录" (0,47,82,44) tap', '[1] button "撤销" (192,56,25,25) tap', '[2] button "重做" (238,56,25,25)',
    '[3] button "更多" (283,47,47,44) tap', '[4] button "完成" (339,47,42,44) tap',
    '[5] element value="建议的标题：新备忘录" (20,43,350,30) tap', '[6] element "2026年12月5日 15:31" (20,73,350,18) tap',
    '[7] textField "备忘录" value="\ufffc" (0,0,390,844) tap', '[8] button "笔" value="颜色, 黑色 0" (20,740,34,70) tap',
    '[9] button "单线笔" (60,740,34,70) tap', '[10] button "橡皮擦" (100,740,34,70) tap'])
SETTINGS_TREE = "\n".join([f'[{i}] cell "{n}" (0,{100 + i * 44},390,44) tap' for i, n in enumerate(
    ["通用", "电池", "蓝牙", "无线局域网", "蜂窝网络", "个人热点", "通知", "声音", "专注模式", "屏幕使用时间"])])


# ------------------------------------------------------------------ 1. mode detection
def test_mode_detection_keywords_tree_and_bundles():
    assert CV.detect(CHICK)["on"] and "keyword:画" in CV.detect(CHICK)["reasons"]
    for p in ("在备忘录里签个名", "帮我完成这个滑块验证", "把第三张照片拖到最前面", "手写一句生日快乐"):
        assert CV.detect(p)["on"], p
    for p in ("打开设置看看电池健康", "给黄艳发微信说你好", "查看画面亮度设置"):
        assert not CV.detect(p, SETTINGS_TREE, "com.apple.Preferences")["on"], p
    # a drawing palette / a drawing attachment in the tree turns it on without any keyword
    d = CV.detect("打开备忘录", NOTES_TREE, "com.apple.mobilenotes")
    assert d["on"] and "palette" in d["reasons"] and "drawing_attachment" in d["reasons"]
    # known canvas / map / game bundle
    assert CV.detect("", '[0] element (0,0,390,844)', "com.apple.freeform")["on"]
    # weak word needs a canvas-like screen: a map screen with an unlabeled region and a sparse tree
    map_tree = '[0] element (0,90,390,700)\n[1] button "定位" (330,700,44,44) tap'
    assert CV.detect("把地图放大一点", map_tree, "com.example.app")["on"]
    assert not CV.detect("把字体放大一点", SETTINGS_TREE, "com.apple.Preferences")["on"]
    # a game view: one big unlabeled element
    assert "unlabeled_region" in CV.screen_signals('[0] other (0,0,390,844)\n[1] button "暂停" (10,50,40,40) tap', "x.y")


def test_canvas_rect_skips_the_toolbars():
    r = CV.canvas_rect(NOTES_TREE, [390, 844])
    assert r["source"] == "tree"
    assert r["y"] >= 91 and r["y"] + r["h"] <= 740        # below 日期 line, above the pen palette
    assert r["x"] >= 0 and r["x"] + r["w"] <= 390 and r["w"] > 300 and r["h"] > 550
    d = CV.canvas_rect("", [390, 844])
    assert d["source"] == "default" and 0.1 * 844 < d["y"] < 0.2 * 844


def test_canvas_state_announces_each_change_once():
    st = CV.CanvasState("打开设置")
    assert not st.on and st.transition() is None
    st.update(NOTES_TREE, "com.apple.mobilenotes", [390, 844])
    tr = st.transition()
    assert tr and tr["canvas_mode"] is True and "palette" in tr["reasons"] and tr["rect"]
    assert st.transition() is None
    st.update(SETTINGS_TREE, "com.apple.Preferences")
    assert st.transition()["canvas_mode"] is False
    sticky = CV.CanvasState(CHICK)
    assert sticky.on and sticky.transition()["canvas_mode"] is True
    sticky.update(SETTINGS_TREE, "com.apple.Preferences")
    assert sticky.on and sticky.transition() is None       # a drawing task stays in 画面模式


# ------------------------------------------------------------------ 2. draw: interpolation + coordinates
def _max_gap(poly):
    return max(math.dist(a, b) for a, b in zip(poly, poly[1:]))


def test_draw_canvas_relative_shapes_are_dense_and_inside_the_canvas():
    canvas = {"x": 10.0, "y": 100.0, "w": 370.0, "h": 600.0}
    r = CV.normalize_draw({"space": "canvas", "strokes": [[[0, 0], [1, 1]], [[0.5, 0.5]]],
                           "shapes": [{"type": "circle", "cx": 0.5, "cy": 0.4, "r": 0.2},
                                      {"type": "line", "x1": -0.5, "y1": 0.5, "x2": 1.5, "y2": 0.5}]},
                          (390, 844), canvas)
    s = r["strokes"]
    assert len(s) == 4 and r["canvas"] == [10.0, 100.0, 370.0, 600.0]
    assert s[0][0] == [10.0, 100.0] and s[0][-1] == [380.0, 700.0]          # 0-1 -> screen points
    assert all(_max_gap(p) <= CV.STEP_PT + 0.15 for p in s)                    # dense interpolation
    assert len(s[1]) == 2 and s[1][0] == [195.0, 400.0]                       # a dot becomes a tiny stroke
    circle = s[2]
    cx, cy = 10 + 0.5 * 370, 100 + 0.4 * 600
    radii = [math.dist(p, (cx, cy)) for p in circle]
    assert all(abs(v - 0.2 * 370) < 1.0 for v in radii)                       # r = fraction of the SHORT side: round
    assert math.dist(circle[0], circle[-1]) < 1.0                             # closed
    line = s[3]
    assert min(p[0] for p in line) >= 10 and max(p[0] for p in line) <= 380   # clamped into the canvas
    assert r["points"] == sum(len(p) for p in s) and r["est_ms"] > 0
    x, y, w, h = r["region"]
    assert x <= 10 and y <= 100 and x + w >= 380


def test_draw_screen_and_image_spaces_and_limits():
    r = CV.normalize_draw({"space": "image", "strokes": [[[100, 200], [300, 200]]]}, (390, 844), None, scale=2.0)
    assert r["strokes"][0][0] == [50.0, 100.0] and r["strokes"][0][-1] == [150.0, 100.0]
    assert "canvas" not in r
    with pytest.raises(ValueError):
        CV.normalize_draw({"strokes": []}, (390, 844))
    with pytest.raises(ValueError):
        CV.normalize_draw({"strokes": [[[0, 0], [1, 1]]] * 81}, (390, 844))
    with pytest.raises(ValueError):
        CV.normalize_draw({"space": "canvas", "strokes": [[[0, 0], [1, 1]]]}, (390, 844), None)
    # a huge drawing is thinned to the point cap and sped up to the time cap rather than refused
    big = {"strokes": [[[10, 10 + i], [380, 10 + i], [10, 12 + i]] for i in range(0, 800, 10)]}
    r = CV.normalize_draw(big, (390, 844))
    assert r["points"] <= CV.MAX_POINTS and r["est_ms"] <= CV.MAX_DRAW_S * 1000 + 1


def test_rect_of_accepts_dict_list_string_and_ratios():
    assert CV.rect_of("10,100,370,600") == {"x": 10.0, "y": 100.0, "w": 370.0, "h": 600.0}
    assert CV.rect_of({"x": 0, "y": 0.1, "w": 1, "h": 0.8}, (400, 800)) == {"x": 0.0, "y": 80.0, "w": 400.0, "h": 640.0}
    assert CV.rect_of([1, 2, 0, 3]) is None


# ------------------------------------------------------------------ 3. SVG path conversion
def test_svg_path_commands_and_scaling():
    subs = CV.svg_path("M 10 10 L 20 10 h 10 v 10 H 10 Z m 50 0 c 0 10 10 10 10 0 s 10 -10 10 0 Q 90 0 100 10 T 120 10")
    assert len(subs) == 2
    a, b = subs
    assert a[0] == (10, 10) and a[-1] == (10, 10) and (30, 20) in a           # closed square-ish, relative h / v
    assert b[0] == (60, 10) and abs(b[-1][0] - 120) < 1e-9 and abs(b[-1][1] - 10) < 1e-9
    arc = CV.svg_path("M0 0 A 5 5 0 0 1 10 0")[0]
    assert arc[0] == (0, 0) and arc[-1] == (10, 0)
    assert min(p[1] for p in arc) < -4.9                                      # sweep=1 in y-down space goes up
    # into a canvas: no viewbox = 0-1 canvas coordinates; a viewbox keeps the aspect, centered
    pts = CV.svg_to_points("M0 0 L1 1", {"x": 0, "y": 100, "w": 200, "h": 400})
    assert pts[0][0] == [0.0, 100.0] and pts[0][-1] == [200.0, 500.0]
    assert all(_max_gap(p) <= CV.STEP_PT + 0.15 for p in pts)
    vb = CV.svg_to_points("M0 0 L100 100", {"x": 0, "y": 100, "w": 200, "h": 400}, viewbox=[0, 0, 100, 100])
    assert vb[0][0] == [0.0, 200.0] and vb[0][-1] == [200.0, 400.0]          # 200x200 square centered in 200x400
    with pytest.raises(ValueError):
        CV.svg_path("L 1 2")
    r = CV.normalize_draw({"space": "canvas", "svg": "M0.2 0.5 C0.2 0.2 0.8 0.2 0.8 0.5 Z"}, (390, 844),
                          {"x": 0, "y": 0, "w": 390, "h": 844})
    assert len(r["strokes"]) == 1 and r["strokes"][0][0] == [78.0, 422.0]


# ------------------------------------------------------------------ hub: draw / drag / pinch / slider through the bridge
class FakeHub(DB.DeviceHub):
    def __init__(self, store, support=True, region_change=0.012, tree=NOTES_TREE, post_tree=None):
        super().__init__(store, ttl=5)
        self.support, self.rc, self.tree, self.post_tree, self.calls = support, region_change, tree, post_tree, []

    async def _call(self, tool, args, ttl, device_id, fast, cap=None):
        self.calls.append((tool, dict(args or {})))
        if tool == "ui_tree":
            return {"ok": True, "result": {"text": self.tree, "screen": [390, 844]}}
        if tool == "ui_screenshot":
            from PIL import Image
            buf = io.BytesIO()
            Image.new("RGB", (780, 1688), (255, 255, 255)).save(buf, "JPEG")
            return {"ok": True, "result": {"jpeg_b64": base64.b64encode(buf.getvalue()).decode(), "width": 780,
                                           "height": 1688, "scale": 2.0, "screen": [390, 844]}}
        if tool in ("ui_draw", "ui_drag", "ui_pinch") and not self.support:
            return {"ok": False, "error": f"不支持的界面工具 {tool}"}
        res = {"changed": False, "tree": self.post_tree or self.tree, "foreground": "com.apple.mobilenotes",
               "diff": {"tree": False, "screen": 0, "foreground": False}, "note": DB.NO_CHANGE_NOTE}
        if tool in ("ui_draw", "ui_drag", "ui_pinch"):
            res["region_change"] = self.rc
        return {"ok": True, "result": res}


def _store(tmp_path):
    return Store(str(tmp_path / "c.db"))


def test_hub_draw_resolves_canvas_auto_and_reports_pixel_change(tmp_path):
    hub = FakeHub(_store(tmp_path))
    hub.ui_trees[""] = NOTES_TREE
    r = asyncio.run(hub.call("ui_draw", {"space": "canvas", "canvas": "auto",
                                         "shapes": [{"type": "circle", "cx": 0.5, "cy": 0.5, "r": 0.3}]}))
    tool, sent = hub.calls[-1]
    assert tool == "ui_draw" and "shapes" not in sent and len(sent["strokes"]) == 1
    xs = [p[0] for p in sent["strokes"][0]]
    ys = [p[1] for p in sent["strokes"][0]]
    assert min(ys) > 91 and max(ys) < 740 and 0 < min(xs) and max(xs) < 390   # inside the auto canvas
    assert r["ok"] and r["result"]["canvas_rect"] and r["result"]["points"] == len(sent["strokes"][0])
    out = DB.ui_action_result("ui_draw", r["result"])
    assert out["changed"] is True and "warning" not in out and out.get("note") != DB.NO_CHANGE_NOTE
    bad = asyncio.run(hub.call("ui_draw", {"shapes": [{"type": "hexagon"}]}))
    assert not bad["ok"] and bad["bad_args"] and "hexagon" in bad["error"]


def test_hub_old_phone_app(tmp_path):
    hub = FakeHub(_store(tmp_path), support=False)
    r = asyncio.run(hub.call("ui_draw", {"strokes": [[[10, 10], [100, 100]]]}))
    assert not r["ok"] and "版本太旧" in r["error"]
    r = asyncio.run(hub.call("ui_drag", {"from": [50, 400], "to": [300, 400]}))
    assert r["ok"] and hub.calls[-1][0] == "ui_swipe" and "直线滑动" in r["result"]["note"]
    assert hub.calls[-1][1]["x1"] == 50 and hub.calls[-1][1]["x2"] == 300


def test_hub_pinch_and_drag_shapes(tmp_path):
    hub = FakeHub(_store(tmp_path))
    asyncio.run(hub.call("ui_pinch", {"center": [195, 400], "scale": 2, "rotation": 30}))
    _, sent = hub.calls[-1]
    f1, f2 = sent["fingers"]
    d0, d1 = math.dist(f1[0], f2[0]), math.dist(f1[-1], f2[-1])
    assert abs(d1 / d0 - 2) < 0.05
    mid = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in zip(f1, f2)]
    assert all(math.dist(m, (195, 400)) < 1 for m in mid)
    asyncio.run(hub.call("ui_drag", {"path": [[50, 300], [50, 600]], "hold_ms": 600, "duration_ms": 900}))
    _, sent = hub.calls[-1]
    assert sent["hold_ms"] == 600 and abs(sum(sent["dts"]) - 900) < 80 and _max_gap(sent["path"]) <= CV.STEP_PT + 0.15


def test_hub_slider_human_curve_and_verdict(tmp_path):
    pre = '[0] staticText "向右拖动滑块完成拼图" (20,500,350,20)\n[1] button "滑块" (30,560,50,50) tap'
    hub = FakeHub(_store(tmp_path), tree=pre, post_tree='[0] staticText "验证成功" (20,500,350,20)')
    hub.ui_trees[""] = pre
    r = asyncio.run(hub.call("ui_slider", {"handle": [55, 585], "piece_x": 60, "gap_x": 260}))
    tool, sent = hub.calls[-1]
    assert tool == "ui_drag" and sent["path"][0] == [55.0, 585.0] and sent["path"][-1] == [255.0, 585.0]
    assert r["result"]["passed"] is True and r["result"]["distance"] == 200.0
    xs = [p[0] for p in sent["path"]]
    # fast then slow: the first half of the time covers most of the distance; small vertical jitter only
    half = len(xs) // 2
    assert xs[half] - xs[0] > 0.7 * 200
    assert max(abs(p[1] - 585) for p in sent["path"]) <= 1.3
    assert len(set(sent["dts"])) > 1                                           # timing is not robotic
    assert CV.slider_verdict(pre, '[0] staticText "验证失败，请重试"') is False
    assert CV.slider_verdict(pre, pre) is False                                # widget still there
    assert CV.slider_verdict("", '[0] staticText "x"') is None


# ------------------------------------------------------------------ region crop with a grid
def test_screenshot_region_crop_with_grid(tmp_path):
    hub = FakeHub(_store(tmp_path))
    hub.ui_trees[""] = NOTES_TREE
    r = asyncio.run(hub.call("ui_screenshot", {"region": "canvas", "grid": True}))
    assert hub.calls[-1][1]["max_side"] == 2000
    res = r["result"]
    assert res["grid"] is True and res["region"][1] >= 91
    assert res["width"] == pytest.approx(res["region"][2] * 2, abs=3)
    shot = DB.ui_screenshot_result(res)
    assert shot["image_b64"] and "0-1 grid" in shot["image_note"] and "CROP" in shot["image_note"]
    r2 = asyncio.run(hub.call("ui_screenshot", {"region": "100,200,100,50"}))
    assert r2["result"]["region"] == [100.0, 200.0, 100.0, 50.0] and r2["result"]["grid"] is False


# ------------------------------------------------------------------ 3b. the no-change rule (task-716 replay)
def _chick_events():
    p = ROOT.parent.parent.parent / "files" / "uploads" / "aiw-task-task-716-a8a66ad2b820.json"
    p = Path("/workspace/files/uploads/aiw-task-task-716-a8a66ad2b820.json") if not p.exists() else p
    if p.exists():
        d = json.loads(p.read_text())
        dec, out = {}, []
        for e in d["events"]:
            if e["type"] == "agent.decision":
                dec[e["step"]] = e.get("args") or {}
            if e["type"] == "agent.action_result":
                out.append((e["tool"], bool(e["success"]), e.get("result") or {}, dec.get(e["step"], {})))
        return out
    # the shape of that task, inline (the file is only on the dev workspace)
    nc = {"changed": False, "diff": {"screen": 0, "tree": False, "foreground": False}, "note": DB.NO_CHANGE_NOTE,
          "foreground": "com.apple.mobilenotes", "tree": NOTES_TREE}
    ch = {"changed": True, "diff": {"screen": 0.001, "tree": True, "foreground": False}, "foreground": "com.apple.mobilenotes",
          "tree": NOTES_TREE}
    sw = {"x1": 195, "y1": 270, "x2": 260, "y2": 287, "duration_ms": 120}
    return [("device_ui_open_app", True, {**ch, "foreground": "com.apple.mobilenotes"}, {"bundle_id": "com.apple.mobilenotes"}),
            ("device_ui_tap", True, ch, {"index": 7}), ("device_ui_swipe", True, ch, sw),
            ("device_ui_swipe", True, nc, {**sw, "x1": 130}), ("device_ui_swipe", True, ch, {**sw, "x1": 140}),
            ("device_ui_screenshot", True, {"width": 462}, {}), ("device_ui_tap", True, ch, {"index": 1}),
            ("device_ui_screenshot", True, {"width": 462}, {}), ("device_ui_tap", True, nc, {"index": 1}),
            ("device_ui_swipe", True, nc, {**sw, "x1": 110}), ("device_ui_screenshot", True, {"width": 462}, {}),
            ("device_ui_swipe", True, nc, {**sw, "x1": 150})]


def test_chick_task_is_not_aborted_in_canvas_mode():
    ev = _chick_events()
    old = PH.Guard()                                           # 4.0.22 behaviour: killed at the last swipe
    stops = [old.feed(t, ok, r, args=a)[1] for t, ok, r, a in ev]
    assert stops[-1] and "连续 3 次" in stops[-1]
    g = PH.Guard(canvas=CV.CanvasState(CHICK))
    out = [g.feed(t, ok, r, args=a) for t, ok, r, a in ev]
    assert not any(stop for _, stop in out)
    assert g.nochange == 0 or g.nochange < g.stop_after
    notes = [n for n, _ in out if n]
    assert any("画面模式" in n for n in notes) and not any(n.startswith("STOP:") for n in notes)


def test_canvas_mode_still_stops_when_the_whole_screen_is_identical():
    g = PH.Guard(canvas=CV.CanvasState(CHICK))
    same = {"changed": False, "screen_identical": True, "region_change": 0, "diff": {"screen": 0, "tree": False}}
    stops = [g.feed("device_ui_draw", True, same, args={"strokes": [[[i, 1], [2, 2]]]})[1] for i in range(3)]
    assert stops[-1] and "连续 3 次" in stops[-1] and not stops[0]
    g2 = PH.Guard(canvas=CV.CanvasState(CHICK))
    drew = {"changed": False, "region_change": 0.004, "diff": {"screen": 0, "tree": False}}
    assert all(g2.feed("device_ui_draw", True, drew, args={"i": i}) == (None, None) for i in range(4))


# ------------------------------------------------------------------ undo guard
def test_undo_guard_blocks_repeats_and_undo_without_new_strokes():
    g = PH.Guard(canvas=CV.CanvasState(CHICK))
    g.feed("device_ui_tap", True, {"changed": True, "tree": NOTES_TREE}, args={"index": 9})
    assert g.precheck("device_ui_tap", {"index": 1}) is None                  # first undo: allowed
    g.feed("device_ui_swipe", True, {"changed": True, "tree": NOTES_TREE}, args={"x1": 1, "y1": 1, "x2": 2, "y2": 2})
    assert g.precheck("device_ui_tap", {"index": 1}) is None
    g.feed("device_ui_tap", True, {"changed": True, "tree": NOTES_TREE}, args={"index": 1})
    g.feed("device_ui_screenshot", True, {"width": 462}, args={})
    blk = g.precheck("device_ui_tap", {"index": 1})                            # task-716 step 9
    assert blk and "撤销" in blk
    assert g.precheck("device_ui_tap", {"x": 204, "y": 68}) and "撤销" in g.precheck("device_ui_tap", {"x": 204, "y": 68})
    assert g.precheck("device_ui_tap", {"index": 8}) is None                  # other buttons are fine
    g.feed("device_ui_tap", True, {"changed": True, "tree": NOTES_TREE}, args={"index": 9})
    blk2 = g.precheck("device_ui_tap", {"index": 1})                           # not consecutive, but nothing new drawn
    assert blk2 and "没有新的笔画" in blk2
    g.feed("device_ui_draw", True, {"changed": False, "region_change": 0.003, "tree": NOTES_TREE}, args={"s": 1})
    assert g.precheck("device_ui_tap", {"index": 1}) is None
    # a measured zero change does not count as something to undo
    g.feed("device_ui_tap", True, {"changed": True, "tree": NOTES_TREE}, args={"index": 1})
    g.feed("device_ui_tap", True, {"changed": True, "tree": NOTES_TREE}, args={"index": 8})
    g.feed("device_ui_draw", True, {"changed": False, "region_change": 0, "tree": NOTES_TREE}, args={"s": 2})
    assert g.precheck("device_ui_tap", {"index": 1})
    # outside 画面模式 nothing is blocked
    n = PH.Guard(canvas=CV.CanvasState("打开设置"))
    n.feed("device_ui_tap", True, {"changed": True, "tree": SETTINGS_TREE + '\n[10] button "删除" (0,600,80,44) tap'}, args={"index": 0})
    assert n.precheck("device_ui_tap", {"index": 10}) is None


# ------------------------------------------------------------------ slider retry ≤ 2
def test_solve_slider_retries_once_at_most():
    async def run(verdicts, locs=None):
        seen = {"locate": 0, "attempt": 0}

        async def locate(n):
            seen["locate"] += 1
            return (locs or {}).get(n, {"handle": [1, 1], "distance": 100 + n})

        async def attempt(a):
            seen["attempt"] += 1
            return {"passed": verdicts[min(seen["attempt"], len(verdicts)) - 1], "distance": a["distance"]}
        return await CV.solve_slider(locate, attempt), seen
    res, seen = asyncio.run(run([False, False, False]))
    assert res["passed"] is False and seen["attempt"] == 2 and len(res["tries"]) == 2
    res, seen = asyncio.run(run([False, True]))
    assert res["passed"] is True and seen == {"locate": 2, "attempt": 2} and res["tries"][1]["distance"] == 102
    res, seen = asyncio.run(run([None]))
    assert res["passed"] is None and seen["attempt"] == 1                     # cannot tell: look, don't guess
    res, seen = asyncio.run(run([False], {1: {"handle": [1, 1], "distance": 5}, 2: None}))
    assert res["passed"] is False and seen["attempt"] == 1                    # could not re-detect: stop
    res = asyncio.run(CV.solve_slider(lambda n: _none(), lambda a: _none()))
    assert res["passed"] is None and res["tries"] == []


async def _none():
    return None


def test_loop_slider_caps_two_drags_per_task():
    from agent_runtime.loop import AgentLoop
    calls = []

    async def fn(a):
        calls.append(a)
        return {"ok": True, "passed": False, "distance": 100}

    async def emit(*a, **k):
        return None
    fake = SimpleNamespace(_slider_used=0, extra_tools={}, vision_llm=None, emit=emit, cfg=SimpleNamespace(vision_timeout_s=5))
    r1 = asyncio.run(AgentLoop._phone_slider(fake, {"handle": [10, 10], "distance": 100}, fn))
    assert r1["passed"] is False and len(r1["tries"]) == 1 and "最后 1 次" in r1["note"]
    r2 = asyncio.run(AgentLoop._phone_slider(fake, {"handle": [10, 10], "distance": 120}, fn))
    assert r2["passed"] is False and "ask_user" in r2["note"] and fake._slider_used == 2
    r3 = asyncio.run(AgentLoop._phone_slider(fake, {"handle": [10, 10], "distance": 130}, fn))
    assert r3["ok"] is False and "2 次" in r3["error"] and len(calls) == 2


# ------------------------------------------------------------------ phone_steps: draw / drag replay
class ReplayPhone(FakeHub):
    def __init__(self, store, tree, screen, rc=0.01):
        super().__init__(store, region_change=rc, tree=tree)
        self.screen = screen

    async def call(self, tool, args, ttl=None, device_id="", fast=False):
        return await DB.DeviceHub.call(self, tool, args, ttl=ttl, device_id=device_id, fast=fast)

    async def _call(self, tool, args, ttl, device_id, fast, cap=None):
        if tool == "ui_tree":
            self.calls.append((tool, dict(args or {})))
            return {"ok": True, "result": {"text": self.tree, "screen": self.screen}}
        return await super()._call(tool, args, ttl, device_id, fast, cap)


def _big_notes_tree():
    # the same Notes drawing screen on a 430x932 phone (toolbars at other positions)
    return "\n".join(['[0] button "备忘录" (0,59,90,44) tap', '[1] button "撤销" (212,68,25,25) tap',
                      '[2] element "2026年12月5日 15:31" (20,90,390,18) tap',
                      '[3] textField "备忘录" value="\ufffc" (0,0,430,932) tap', '[4] button "笔" (20,820,34,70) tap'])


def test_phone_steps_draw_recorded_canvas_relative_and_replayed_on_another_screen(tmp_path):
    shapes = [{"type": "circle", "cx": 0.5, "cy": 0.5, "r": 0.25}, {"type": "line", "x1": 0.3, "y1": 0.9, "x2": 0.3, "y2": 1.0}]
    canvas = CV.canvas_rect(NOTES_TREE, [390, 844])
    ev = [{"type": "agent.decision", "data": {"tool": "device_ui_draw", "args": {"space": "canvas", "canvas": "auto", "shapes": shapes}}},
          {"type": "agent.action_result", "data": {"tool": "device_ui_draw", "success": True,
                                                   "result": {"changed": True, "region_change": 0.01, "tree": NOTES_TREE,
                                                              "canvas_rect": [canvas[k] for k in ("x", "y", "w", "h")]}}},
          {"type": "agent.decision", "data": {"tool": "device_ui_drag", "args": {"from": [39, 422], "to": [351, 422], "hold_ms": 500}}},
          {"type": "agent.action_result", "data": {"tool": "device_ui_drag", "success": True, "result": {"changed": True}}}]
    plan = PS.plan_from_events(ev)
    assert [s["op"] for s in plan] == ["draw", "drag"]
    d = plan[0]
    assert d["canvas"] == "auto" and len(d["strokes"]) == 2
    assert all(0 <= v <= 1 for s in d["strokes"] for p in s for v in p)
    c = d["strokes"][0]
    assert abs(min(p[0] for p in c) - (0.5 - 0.25 * min(canvas["w"], canvas["h"]) / canvas["w"])) < 0.02
    assert len(json.dumps(d)) < 20000                                          # decimated, not 6000 points
    assert plan[1]["path"][0] == [0.1, 0.5] and plan[1]["path"][-1] == [0.9, 0.5] and plan[1]["hold_ms"] == 500
    # text form round trip
    assert PS.parse_lines(PS.to_lines(plan)) == plan
    assert PS.describe(d).startswith("📱 画 2 笔")

    # replay on a bigger phone: the canvas is found again there, the strokes stay canvas-relative
    phone = ReplayPhone(_store(tmp_path), _big_notes_tree(), [430, 932])
    rp = PS.PhoneReplayer(PS.PhoneDriver(phone, "dev"), {}, {})
    res = asyncio.run(rp.run(plan))
    assert res["ok"], res
    draws = [a for t, a in phone.calls if t == "ui_draw"]
    assert len(draws) == 1
    big = CV.canvas_rect(_big_notes_tree(), [430, 932])
    xs = [p[0] for s in draws[0]["strokes"] for p in s]
    ys = [p[1] for s in draws[0]["strokes"] for p in s]
    assert big["x"] - 0.5 <= min(xs) and max(xs) <= big["x"] + big["w"] + 0.5
    assert min(ys) >= big["y"] - 0.5 and max(ys) <= big["y"] + big["h"] + 0.5 and max(ys) > 744   # uses the taller canvas
    drags = [a for t, a in phone.calls if t == "ui_drag"]
    assert drags and drags[0]["path"][0] == [43.0, 466.0] and drags[0]["hold_ms"] == 500

    # visual check: nothing changed on the canvas -> the step fails (and gets the normal repair path)
    flat = ReplayPhone(_store(tmp_path), _big_notes_tree(), [430, 932], rc=0)
    res = asyncio.run(PS.PhoneReplayer(PS.PhoneDriver(flat, "dev"), {}, {}).run(plan[:1]))
    assert not res["ok"] and "像素没有变化" in res["error"]


def test_phone_steps_normalize_draw_drag():
    assert PS.normalize({"op": "draw", "strokes": [[[0.1, 0.2], [2, 3]]]}) == {
        "kind": "phone", "op": "draw", "strokes": [[[0.1, 0.2]]], "canvas": "auto"}
    assert PS.normalize({"op": "draw", "strokes": []}) is None
    st = PS.normalize({"op": "drag", "path": [[0, 0], [1, 1]], "hold_ms": 99999, "human": True})
    assert st["hold_ms"] == 3000 and st["human"] is True and st["duration_ms"] == 700
    assert "draw" in PS.OPS and "drag" in PS.OPS


# ------------------------------------------------------------------ tools, prompt, iOS wiring
def test_tools_and_prompt_rules():
    for t in ("ui_draw", "ui_drag", "ui_pinch", "ui_slider"):
        assert t in DB.TOOLS and DB.TOOLS[t][0] == "ui.control" and DB.TOOLS[t][1] is True
        assert t in DB.UI_ACTIONS
        props = DB.TOOLS[t][3]
        assert all("type" in v for v in props.values()), t                     # every property typed (strict APIs)
    assert "region" in DB.TOOLS["ui_screenshot"][3] and "grid" in DB.TOOLS["ui_screenshot"][3]
    assert "device_ui_draw" in PH.ACTION_TOOLS and "device_ui_slider" in PH.ACTION_TOOLS
    assert "一次规划整幅画，不要一笔一笔地想" in PH.PROMPT and "device_ui_slider(auto=true)" in PH.PROMPT
    assert "画面模式例外" in PH.PROMPT
    ok, a = DB.validate_ui("ui_tap", {"index": 3, "region_check": True})
    assert ok is None and a["region_check"] is True
    ok, a = DB.validate_ui("ui_swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "region_check": 1})
    assert a["region_check"] is True


def _swift(name):
    return (ROOT / "apps" / "ios" / "Sources" / name).read_text()


def test_ios_canvas_gestures_wiring():
    src = _swift("CanvasGestures.swift")
    for f in ("func drawStrokes(", "func dragPath(", "func pinch(", "func touch2(", "func canvasPre(", "func canvasPost(",
              "region_change", "screen_identical", "moveInterval"):
        assert f in src, f
    code = re.sub(r'"(?:\\.|[^"\\])*"', '""', src)
    code = re.sub(r"//[^\n]*", "", code)
    assert code.count("{") == code.count("}") and code.count("(") == code.count(")")
    assert "fatalError" not in src and "try!" not in src
    ui = _swift("UIControl.swift")
    assert '"ui_draw", "ui_drag", "ui_pinch"]' in ui
    assert 'case "ui_draw": r = try drawStrokes(a)' in ui and "canvasPost(cpre, &r)" in ui
    assert "    func touch(_ phase: Phase" in ui and "    lazy var hid: HID" in ui
    assert '"canvas": 1' in ui
    br = _swift("DeviceBridge.swift")
    assert '"ui_draw", "ui_drag", "ui_pinch":' in br


# ------------------------------------------------------------------ the agent loop end to end (scripted model)
async def test_loop_canvas_mode_end_to_end():
    from agent_runtime import AgentLoop, LoopConfig
    from aiw_protocols import Task
    from llm_router import LLMRouter, ScriptedProvider
    from tool_router import ToolExecutor
    from aiw_api import phone_target as pt
    calls, events = [], []
    nc = {"changed": False, "diff": {"screen": 0, "tree": False}, "foreground": "com.apple.mobilenotes", "tree": NOTES_TREE}

    def mk(name, res):
        async def fn(a, _n=name):
            calls.append((_n, dict(a)))
            return dict(res(a)) if callable(res) else dict(res)
        return ({"name": name, "parameters": {}}, fn)

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (100, 160), (255, 255, 255)).save(buf, "JPEG")
    shot = base64.b64encode(buf.getvalue()).decode()
    extra = {
        "device_ui_open_app": mk("device_ui_open_app", {**nc, "changed": True, "opened": True, "bundle_id": "com.apple.mobilenotes"}),
        "device_ui_draw": mk("device_ui_draw", {**nc, "region_change": 0.01, "canvas_rect": [8, 99, 374, 633]}),
        "device_ui_tap": mk("device_ui_tap", nc),
        "device_ui_swipe": mk("device_ui_swipe", nc),
        "device_ui_screenshot": mk("device_ui_screenshot", lambda a: DB.ui_screenshot_result(
            {"jpeg_b64": shot, "width": 100, "height": 160, "scale": 0.25, "screen": [390, 844],
             **({"region": [8, 99, 374, 633], "grid": True} if a.get("region") else {})})),
    }
    script = [("device_ui_open_app", {"bundle_id": "com.apple.mobilenotes"}),
              ("device_ui_draw", {"space": "canvas", "canvas": "auto", "shapes": [{"type": "circle", "cx": 0.5, "cy": 0.5, "r": 0.2}]}),
              ("device_ui_tap", {"index": 1}), ("device_ui_tap", {"index": 1}),
              ("device_ui_swipe", {"x1": 100, "y1": 300, "x2": 200, "y2": 300}),
              ("device_ui_swipe", {"x1": 100, "y1": 320, "x2": 200, "y2": 320}),
              ("device_ui_swipe", {"x1": 100, "y1": 340, "x2": 200, "y2": 340}),
              ("done", {"summary": "画好了"})]
    comp = pt.computer("iphone:ts")

    async def emit(ev):
        events.append(ev)
    lp = AgentLoop(Task(prompt=CHICK, machine_id="iphone:ts"), "s1", comp, LLMRouter([ScriptedProvider(script)]),
                   ToolExecutor(comp), extra_tools=extra, config=LoopConfig(make_plan=False), emit=emit)
    t = await asyncio.wait_for(lp.run(), 30)
    assert t.status.value == "succeeded", t.result
    names = [c[0] for c in calls]
    assert names.count("device_ui_tap") == 1                                   # the second 撤销 was refused
    shots = [a for n, a in calls if n == "device_ui_screenshot"]
    assert shots and shots[0]["region"] == "8,99,374,633" and shots[0]["grid"] is True   # auto canvas verification
    assert all(a.get("region_check") for n, a in calls if n in ("device_ui_swipe", "device_ui_tap"))
    msgs = [e.data for e in events if e.type.value == "agent.message" and "canvas_mode" in e.data]
    assert msgs and msgs[0]["canvas_mode"] is True and "keyword:画" in msgs[0]["reasons"]
    refused = [e.data for e in events if e.type.value == "agent.action_result" and e.data.get("error") == "画面模式拦截"]
    assert len(refused) == 1
