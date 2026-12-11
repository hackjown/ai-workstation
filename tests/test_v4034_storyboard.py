"""v4.0.34: 故事看板 — a clip's 3 reference pictures are the lead, the scene and its storyboard sheet."""
import asyncio
import base64
import json

from agent_runtime import image_edit as IE
from agent_runtime import video_gen as VG
from tests.test_v4033_studio import DELIV, MP4, SLOTS, TEXT, _app, _png

FIVE = SLOTS + [{"slot": "@图片5", "id": "人物C", "role": "supporting", "desc": "墨绿长袍"}]
TEXT5 = TEXT + "\n@图片5在门口等候。"
ALL5 = {"@图片1", "@图片2", "@图片3", "@图片4", "@图片5"}


def test_board_refs_lead_scene_board():
    assert VG.board_refs(TEXT5, FIVE, ALL5) == ["@图片1", "@图片4", VG.BOARD]
    # the user's pick of lead / scene
    assert VG.board_refs(TEXT5, FIVE, ALL5, lead="@图片2") == ["@图片2", "@图片4", VG.BOARD]
    # no scene picture: the next slot pick_refs would choose takes the place
    assert VG.board_refs(TEXT5, FIVE, ALL5 - {"@图片4"}) == ["@图片1", "@图片2", VG.BOARD]
    # no lead: the first other character
    assert VG.board_refs(TEXT5, FIVE, {"@图片2", "@图片4"}) == ["@图片2", "@图片4", VG.BOARD]
    assert VG.board_refs("只有文字", FIVE, ALL5) == [VG.BOARD]


def test_bind_prompt_with_board():
    out = VG.bind_prompt(TEXT5, FIVE, ["@图片1", "@图片4", VG.BOARD])
    assert "@图片" not in out
    assert "参考图1 = 主角主角A：脸、发型" in out and "参考图2 = 场景场景1：空间结构" in out
    assert "参考图3 = 本段的故事看板" in out and "不要出现看板的版式" in out
    assert "配角B（黑西装，造型见故事看板）" in out and "人物C（墨绿长袍，造型见故事看板）" in out
    assert "无参考图" not in out


def test_board_prompt_layout():
    assert VG.board_panels(10) == 5 and VG.board_panels(15) == 6 and VG.board_panels(3) == 3
    p = VG.board_prompt(TEXT5, FIVE, ["@图片1", "@图片2", "@图片4"], 10, "portrait", "")
    assert "16:9" in p and "5 个竖版分镜" in p and "10-SECOND CINEMATIC STORYBOARD" in p
    assert "0-2s、2-4s、4-6s、6-8s、8-10s" in p
    assert "画面 / 动作 / 镜头" in p and "色彩方案" in p
    assert "参考图1 = 主角主角A（主角：" in p and "参考图2 = 配角配角B；参考图3 = 场景场景1（场景：" in p
    assert "主角A（参考图1）" in p and "群像1（三位酒客）" in p and "@图片" not in p
    assert "两行" in VG.board_prompt("x", FIVE, [], 8, "landscape")


def test_routes_board_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_VIDEOGEN_GAP", "0")
    src = tmp_path / "s1" / "复刻_a.json"
    src.parent.mkdir()
    src.write_text(json.dumps(DELIV, ensure_ascii=False), encoding="utf-8")
    cfg = {"chain": [{"name": "Flow2API", "base_url": "http://f2a/v1", "key": "k", "model": "gemini-nano-banana-3"}],
           "video": {"model": "omni-1.2-flash", "base_url": "http://f2a/v1", "key": "k", "name": "Flow2API", "proxy": ""}}
    c, app = _app(tmp_path, cfg)
    pid = c.post("/api/studio", json={"source": str(src)}).json()["id"]
    seen = {}

    async def fake_gen(cfg_, prompt, size=None, n=1, timeout=300, refs=None):
        seen.setdefault("img", []).append((prompt, size, len(refs or [])))
        return [_png((10, 20, 30), (160, 90))], cfg_["chain"][0]
    monkeypatch.setattr(IE, "generate_chain", fake_gen)

    async def fake_vid(base, key, model, prompt, refs=None, timeout=900, proxy=None):
        seen.setdefault("vid", []).append((model, prompt, len(refs or [])))
        return MP4, "http://f2a/tmp/x.mp4"
    monkeypatch.setattr(VG, "generate", fake_vid)

    async def slots():
        for s in ("@图片1", "@图片2", "@图片3"):
            await app.state.studio.gen_slot(pid, s)
    asyncio.run(slots())
    v = c.get(f"/api/studio/{pid}").json()
    g = v["segments"][1]
    assert g["board_image"] is None and g["boards"] == [] and g["lead"] is None

    # 生成故事看板: every slot picture the clip uses goes to the image model, 16:9
    r = c.post(f"/api/studio/{pid}/segments/{g['id']}/board/generate", json={})
    assert r.status_code == 200 and r.json()["segments"][1]["board_busy"]
    asyncio.run(asyncio.sleep(0.05))
    asyncio.run(app.state.studio.gen_board(pid, g["id"]))
    prompt, size, n = seen["img"][-1]
    assert size == "16:9" and n == 3 and "CINEMATIC STORYBOARD" in prompt
    v = c.get(f"/api/studio/{pid}").json()
    g = v["segments"][1]
    assert g["board_image"] and not g["board_busy"]
    # with a board: lead + scene + board (here the clip has a lead, a supporting role and a scene)
    assert g["send"] == ["@图片1", "@图片3", VG.BOARD] and g["missing"] == ["@图片2"]

    asyncio.run(app.state.studio.gen_segment(pid, g["id"]))
    model, vprompt, n = seen["vid"][-1]
    assert n == 3 and "参考图3 = 本段的故事看板" in vprompt and "造型见故事看板" in vprompt

    # 上传看板 + versions + 不用看板 + manual pick holding the board
    data = "data:image/png;base64," + base64.b64encode(_png()).decode()
    nb = len(c.get(f"/api/studio/{pid}").json()["segments"][1]["boards"])
    v = c.post(f"/api/studio/{pid}/segments/{g['id']}/board", json={"data": data}).json()
    assert len(v["segments"][1]["boards"]) == nb + 1 and v["segments"][1]["board"] == nb
    v = c.patch(f"/api/studio/{pid}/segments/{g['id']}", json={"board": -1}).json()
    assert v["segments"][1]["board_image"] is None and VG.BOARD not in v["segments"][1]["send"]
    v = c.patch(f"/api/studio/{pid}/segments/{g['id']}", json={"board": 0, "refs": ["@图片2", VG.BOARD]}).json()
    assert v["segments"][1]["send"] == ["@图片2", VG.BOARD]
    v = c.patch(f"/api/studio/{pid}/segments/{g['id']}", json={"refs": None, "lead": "@图片2"}).json()
    assert v["segments"][1]["send"] == ["@图片2", "@图片3", VG.BOARD]
    assert c.post(f"/api/studio/{pid}/segments/{g['id']}/board", json={"data": "data:image/png;base64,AAAA"}).status_code == 400

    # an old project (no board fields) still loads
    st = app.state.studio.load(pid)
    for k in ("boards", "board", "board_busy", "board_error", "lead", "scene"):
        st["segments"][0].pop(k, None)
    app.state.studio.save(st)
    assert c.get(f"/api/studio/{pid}").json()["segments"][0]["boards"] == []


# ------------------------------------------------------------------ v4.0.36: 1 lead -> 2 scene -> 3 storyboard

def test_plan_and_board_inputs_order():
    assert VG.plan_slots(TEXT5, FIVE) == ("@图片1", "@图片4")
    assert VG.plan_slots(TEXT5, FIVE, lead="@图片5") == ("@图片5", "@图片4")
    assert VG.plan_slots("只有文字", FIVE) == (None, None)
    # the storyboard is drawn from picture 1 (lead) and 2 (scene) first, then the other roles
    assert VG.board_inputs(TEXT5, FIVE, ALL5) == ["@图片1", "@图片4", "@图片2", "@图片5", "@图片3"]
    p = VG.board_prompt(TEXT5, FIVE, ["@图片1", "@图片4", "@图片2"], 10, "portrait")
    assert "参考图1 = 主角主角A（主角：" in p and "参考图2 = 场景场景1（场景：" in p


def test_board_needs_lead_and_scene_and_models(tmp_path, monkeypatch):
    cfg = {"chain": [{"id": "custom", "name": "自定义生图接口", "base_url": "http://g/v1", "key": "k1", "model": "gpt-image-2.6"},
                     {"id": "gateway", "name": "主网关", "base_url": "http://f2a/v1", "key": "k2", "model": "gemini-nano-banana-3"}]}
    c, app = _app(tmp_path, cfg)
    pid = c.post("/api/studio", json={"title": "t", "aspect": "9:16"}).json()["id"]
    for name, role in (("女主", "lead"), ("配角", "supporting"), ("地下通道", "scene")):
        c.post(f"/api/studio/{pid}/slots", json={"id": name, "role": role, "prompt": name})
    v = c.post(f"/api/studio/{pid}/segments", json={"prompt": "@图片2走向@图片1，场景@图片3", "seconds": 10}).json()
    g = v["segments"][0]
    assert (g["plan_lead"], g["plan_scene"]) == ("@图片1", "@图片3")
    assert g["board_needs"] == ["主角图（第 1 张）", "场景图（第 2 张）"]
    r = c.post(f"/api/studio/{pid}/segments/{g['id']}/board/generate", json={})
    assert r.status_code == 400 and "主角图" in r.json()["detail"]
    seen = []

    async def fake(cfg_, prompt, size=None, n=1, timeout=300, refs=None):
        seen.append((cfg_["chain"][0]["model"], len(refs or []), prompt[:40]))
        return [_png((len(seen) * 20 % 255, 0, 0))], cfg_["chain"][0]
    monkeypatch.setattr(IE, "generate_chain", fake)
    # each picture its own model: lead on gpt-image, scene on NB3 portrait, storyboard on NB3
    c.patch(f"/api/studio/{pid}/slots/@图片1", json={"image_pick": {"ep": "custom", "model": ""}})
    c.patch(f"/api/studio/{pid}/slots/@图片3", json={"image_pick": {"ep": "gateway", "model": "gemini-nano-banana-3-portrait"}})
    c.patch(f"/api/studio/{pid}/segments/{g['id']}", json={"board_pick": {"ep": "gateway", "model": ""}})
    asyncio.run(app.state.studio.gen_slot(pid, "@图片1"))
    g = c.get(f"/api/studio/{pid}").json()["segments"][0]
    assert g["board_needs"] == ["场景图（第 2 张）"]
    asyncio.run(app.state.studio.gen_slot(pid, "@图片3"))
    assert [x[0] for x in seen] == ["gpt-image-2.6", "gemini-nano-banana-3-portrait"]
    assert c.get(f"/api/studio/{pid}").json()["segments"][0]["board_needs"] == []
    asyncio.run(app.state.studio.gen_board(pid, g["id"]))
    assert seen[-1][0] == "gemini-nano-banana-3" and seen[-1][1] == 2   # lead + scene (配角 has no picture)
    st = app.state.studio.load(pid)
    b = st["segments"][0]["boards"][-1]
    assert b["refs"] == ["@图片1", "@图片3"]
    g = c.get(f"/api/studio/{pid}").json()["segments"][0]
    assert not g["board_stale"] and g["send"] == ["@图片1", "@图片3", VG.BOARD]
    # a new lead picture -> the board is stale
    asyncio.run(app.state.studio.gen_slot(pid, "@图片1"))
    assert c.get(f"/api/studio/{pid}").json()["segments"][0]["board_stale"]
