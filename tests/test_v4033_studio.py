"""v3.9.50: 生视频接口 (video_gen), reference pictures for generate_image, 视频工作台 (/api/studio)."""
import asyncio
import base64
import io
import json
import types

import httpx
from PIL import Image

from agent_runtime import image_edit as IE
from agent_runtime import video_gen as VG
from aiw_api import studio as ST


def _png(color=(255, 0, 0), size=(64, 48)):
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4000


# ------------------------------------------------------------------ video_gen helpers

def test_model_for_families():
    assert VG.model_for("omni-1.2-flash", 12, "portrait", 2) == "omni-1.2-flash-12s-portrait"
    assert VG.model_for("omni-1.2-flash-8s-landscape", 20, "landscape") == "omni-1.2-flash-15s-landscape"
    assert VG.model_for("omni-1.2-flash", 1, "landscape") == "omni-1.2-flash-3s-landscape"
    # v3.9.51: Veo 3.1 Fast / Quality left Flow on 2026-12-05 -> Lite
    assert VG.model_for("veo-3.1-lite", 12, "landscape", 1) == "veo-3.1-lite-r2v-8s-landscape"
    assert VG.model_for("veo-3.1-fast", 12, "landscape", 1) == "veo-3.1-lite-r2v-8s-landscape"
    assert VG.model_for("veo-3.1-quality", 6, "portrait", 0) == "veo-3.1-lite-6s-portrait"
    assert VG.model_for("veo-3.1-fast-8s-portrait", 8, "portrait", 2) == "veo-3.1-lite-r2v-8s-portrait"


def test_flow_credits(monkeypatch):
    assert VG.flow_credits("omni-1.2-flash-10s-portrait") == 30
    assert VG.flow_credits("omni-1.2-flash-15s-landscape") == 60
    assert VG.flow_credits("omni-1.2-flash-12s-portrait") == 42
    assert VG.flow_credits("omni-1.2-flash-3s-portrait") == 9
    assert VG.flow_credits("veo-3.1-lite-r2v-8s-portrait") == 10
    monkeypatch.setenv("AIW_FLOW_ULTRA", "1")
    assert VG.flow_credits("veo-3.1-lite-8s-portrait") == 5
    assert VG.flow_credits("kling-v3") is None
    assert VG.model_for("kling-v3", 10, "portrait") == "kling-v3"


def test_orientation_and_seconds():
    assert VG.orientation_of("9:16") == "portrait"
    assert VG.orientation_of("时长与画幅：12 秒，16:9，30 fps") == "landscape"
    assert VG.orientation_of("3:4") == "portrait"
    assert VG.orientation_of("竖屏") == "portrait"
    assert VG.seconds_of("时长与画幅：12 秒，9:16") == 12
    assert VG.seconds_of("没写", 10) == 10


SLOTS = [{"slot": "@图片1", "id": "主角A", "role": "lead", "desc": "红色丝绒长裙"},
         {"slot": "@图片2", "id": "配角B", "role": "supporting", "desc": "黑西装"},
         {"slot": "@图片3", "id": "群像1", "role": "group", "desc": "三位酒客"},
         {"slot": "@图片4", "id": "场景1", "role": "scene", "desc": "昏暗酒吧"}]
TEXT = ("参考图绑定\n@图片1是主角A（红色丝绒长裙）\n@图片2是配角B（黑西装）\n@图片3是群像1\n@图片4是场景1\n\n"
        "第 1 秒（0:00–0:01）· 进门\n场景@图片4，背景@图片3，@图片1看向@图片2。")


def test_pick_refs_leads_then_scene_max_three():
    have = {"@图片1", "@图片2", "@图片3", "@图片4"}
    assert VG.pick_refs(TEXT, SLOTS, have) == ["@图片1", "@图片2", "@图片4"]
    assert VG.pick_refs(TEXT, SLOTS, {"@图片3", "@图片4"}) == ["@图片4", "@图片3"]
    assert VG.pick_refs("只有文字", SLOTS, have) == []


def test_bind_prompt_maps_sent_and_describes_the_rest():
    out = VG.bind_prompt(TEXT, SLOTS, ["@图片1", "@图片2", "@图片4"])
    assert "@图片" not in out
    assert out.startswith("参考图对应关系")
    assert "参考图1 = 主角A" in out and "参考图3 = 场景1" in out
    assert "参考图1是主角A" in out and "场景参考图3" in out
    assert "群像1（三位酒客，无参考图，按文字描述）" in out
    assert out.count("无参考图") == 1


def test_video_in_shapes():
    assert VG._video_in({"content": "```html\n<video src='http://h:38000/tmp/a.mp4' controls></video>\n```"}) == \
        "http://h:38000/tmp/a.mp4"
    assert VG._video_in({"content": [{"type": "video_url", "video_url": {"url": "https://x/v.mp4"}}]}) == "https://x/v.mp4"
    assert VG._video_in({"content": "done: https://x/y/video?id=1"}) == "https://x/y/video?id=1"
    assert VG._video_in({"content": "no"}) is None


def _fake(monkeypatch, mod, handler):
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw.pop("proxy", None)
        return real(transport=httpx.MockTransport(handler), follow_redirects=True, timeout=30)
    monkeypatch.setattr(mod, "httpx", types.SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError,
                                                            Timeout=httpx.Timeout))


def test_generate_sends_pictures_and_downloads(monkeypatch):
    seen = {}

    def h(req):
        if req.url.path.endswith("/chat/completions"):
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"choices": [{"message": {"content":
                                  "```html\n<video src='http://f2a/tmp/c.mp4' controls></video>\n```"}}]})
        if req.url.path == "/tmp/c.mp4":
            return httpx.Response(200, content=MP4)
        return httpx.Response(404)
    _fake(monkeypatch, VG, h)
    raw, src = asyncio.run(VG.generate("http://f2a/v1/", "k", "omni-1.2-flash-10s-portrait", "跳舞", [_png(), _png((0, 0, 255))]))
    assert raw == MP4 and src == "http://f2a/tmp/c.mp4"
    b = seen["body"]
    assert b["model"] == "omni-1.2-flash-10s-portrait" and b["stream"] is False
    parts = b["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "跳舞"}
    assert [p["type"] for p in parts[1:]] == ["image_url", "image_url"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_generate_text_only_and_errors(monkeypatch):
    def h(req):
        b = json.loads(req.content)
        assert isinstance(b["messages"][0]["content"], str)
        return httpx.Response(200, json={"choices": [{"message": {"content": "账号没有权限 code=[5]"}}]})
    _fake(monkeypatch, VG, h)
    try:
        asyncio.run(VG.generate("http://f2a/v1", "k", "m", "x"))
        raise AssertionError("no error")
    except VG.VideoGenError as e:
        assert "without a video" in str(e) and "code=[5]" in str(e)


# ------------------------------------------------------------------ generate_image with refs + aspect

def test_image_generate_refs_go_through_chat_with_aspect(monkeypatch):
    seen = []

    def h(req):
        seen.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"choices": [{"message": {"content": "![x](data:image/png;base64,"
                                                                  + base64.b64encode(_png()).decode() + ")"}}]})
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw.pop("follow_redirects", None)
        return real(transport=httpx.MockTransport(h), follow_redirects=True, timeout=30)
    monkeypatch.setattr(IE, "httpx", types.SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError))
    outs = asyncio.run(IE.generate("http://f2a/v1", "k", "gemini-nano-banana-3", "主角设定图", "9:16", 1, 30, [_png()]))
    assert len(outs) == 1
    path, body = seen[0]
    assert path.endswith("/chat/completions")   # refs go through chat (v4.0.35: gpt-image ones through /images/edits)
    assert body["generationConfig"] == {"imageConfig": {"aspectRatio": "9:16"}}
    parts = body["messages"][0]["content"]
    assert parts[0]["type"] == "image_url" and parts[-1]["type"] == "text"   # v4.0.38: pictures first


def test_image_generate_drops_generation_config_when_refused(monkeypatch):
    calls = []

    def h(req):
        b = json.loads(req.content)
        calls.append(b)
        if "generationConfig" in b:
            return httpx.Response(400, json={"error": "unknown field generationConfig"})
        return httpx.Response(200, json={"choices": [{"message": {"images": [{"image_url": {"url": "data:image/png;base64,"
                                                                  + base64.b64encode(_png()).decode()}}]}}]})
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw.pop("follow_redirects", None)
        return real(transport=httpx.MockTransport(h), follow_redirects=True, timeout=30)
    monkeypatch.setattr(IE, "httpx", types.SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError))
    asyncio.run(IE.generate("http://g/v1", "k", "gemini-nano-banana-3", "猫", "1536x1024"))
    assert "generationConfig" in calls[0] and "generationConfig" not in calls[1]
    assert IE.aspect_of("1536x1024") == "16:9" or IE.aspect_of("1536x1024") == "4:3"
    assert IE.aspect_of("竖") == "9:16" and IE.aspect_of(None) is None


# ------------------------------------------------------------------ deliverable -> project

DELIV = {
    "title": "复刻视频：酒吧对峙", "duration": 24,
    "global": ["时长与画幅：24 秒，9:16，30 fps。"],
    "video": {"aspect": "9:16"},
    "slots": [
        {"slot": "@图片1", "id": "主角A", "type": "character", "desc": "红裙", "prompt": "角色设定参考图，女", "table_row": ["@图片1", "主角A", "主角"]},
        {"slot": "@图片2", "id": "人物B", "type": "character", "desc": "西装", "prompt": "角色设定参考图，男", "table_row": ["@图片2", "人物B", "配角"]},
        {"slot": "@图片3", "id": "场景1", "type": "scene", "desc": "酒吧", "prompt": "空场景参考图", "table_row": ["@图片3", "场景1", "场景"]}],
    "final_prompt": ("片段1（0–12 秒）\n参考图绑定\n@图片1是主角A\n@图片3是场景1\n\n全片统一设定\n时长与画幅：12 秒，9:16\n\n"
                     "逐秒提示词\n第 1 秒（0:00–0:01）· 进门\n场景@图片3，@图片1推门\n\n"
                     "片段2（12–24 秒）\n参考图绑定\n@图片1是主角A\n@图片2是人物B\n@图片3是场景1\n\n全片统一设定\n"
                     "时长与画幅：12 秒，9:16\n\n逐秒提示词\n第 1 秒（0:00–0:01）· 对视\n@图片1看向@图片2"),
}


def test_split_segments_and_roles():
    p = ST.project_from_deliverable(DELIV, "/x/复刻_a.json")
    assert p["title"] == "酒吧对峙" and p["aspect"] == "9:16"
    assert [s["role"] for s in p["slots"]] == ["lead", "supporting", "scene"]
    assert p["slots"][2]["aspect"] == "9:16" and p["slots"][0]["aspect"] == "16:9"
    segs = p["segments"]
    assert [g["title"] for g in segs] == ["片段1（0–12 秒）", "片段2（12–24 秒）"]
    assert all(g["seconds"] == 12 and g["orientation"] == "portrait" for g in segs)
    assert segs[0]["prompt"].startswith("参考图绑定") and "@图片2" not in segs[0]["prompt"]
    one = ST.split_segments("参考图绑定\n@图片1是A\n逐秒提示词\n第 1 秒（0:00–0:01）· x")
    assert len(one) == 1 and one[0][0] == "片段 1"


# ------------------------------------------------------------------ routes

class _Sessions:
    def __init__(self, cfg):
        self.cfg = cfg

    def _image_cfg(self):
        return self.cfg


def _app(tmp_path, cfg):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    st = types.SimpleNamespace(artifacts_dir=str(tmp_path))
    ST.mount(app, st, _Sessions(cfg), lambda: None)
    return TestClient(app), app


def test_routes_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_VIDEOGEN_GAP", "0")
    src = tmp_path / "s1" / "复刻_a.json"
    src.parent.mkdir()
    src.write_text(json.dumps(DELIV, ensure_ascii=False), encoding="utf-8")
    cfg = {"chain": [{"name": "Flow2API", "base_url": "http://f2a/v1", "key": "k", "model": "gemini-nano-banana-3"}],
           "video": {"model": "omni-1.2-flash", "base_url": "http://f2a/v1", "key": "k", "name": "Flow2API", "proxy": ""}}
    c, app = _app(tmp_path, cfg)
    r = c.post("/api/studio", json={"source": str(src)})
    assert r.status_code == 200, r.text
    v = r.json()
    pid = v["id"]
    assert v["video_ready"]["model"] == "omni-1.2-flash"
    assert v["segments"][1]["uses"] == ["@图片1", "@图片2", "@图片3"] and v["segments"][1]["send"] == []
    assert c.post("/api/studio", json={"source": str(src)}).json()["id"] == pid   # same file -> same project
    assert c.post("/api/studio", json={"source": "/etc/passwd"}).status_code == 404

    seen = {}

    async def fake_gen(cfg_, prompt, size=None, n=1, timeout=300, refs=None):
        seen.setdefault("img", []).append((prompt, size, len(refs or [])))
        return [_png((10, 20, 30), (80, 60))], cfg_["chain"][0]
    monkeypatch.setattr(IE, "generate_chain", fake_gen)

    async def fake_vid(base, key, model, prompt, refs=None, timeout=900, proxy=None):
        seen.setdefault("vid", []).append((model, prompt, len(refs or [])))
        return MP4, "http://f2a/tmp/x.mp4"
    monkeypatch.setattr(VG, "generate", fake_vid)

    # a reference photo for the lead, then generate all three slots
    data = "data:image/png;base64," + base64.b64encode(_png()).decode()
    assert c.post(f"/api/studio/{pid}/slots/@图片1/refs", json={"data": data}).status_code == 200
    assert c.post(f"/api/studio/{pid}/slots/@图片1/refs", json={"data": "data:image/png;base64,AAAA"}).status_code == 400
    import anyio  # noqa: F401

    async def run_all():
        for s in ("@图片1", "@图片2", "@图片3"):
            await app.state.studio.gen_slot(pid, s)
    asyncio.run(run_all())
    v = c.get(f"/api/studio/{pid}").json()
    assert all(s["image"] for s in v["slots"])
    assert seen["img"][0][0].startswith("【身份锁定】") and seen["img"][0][2] == 1
    assert seen["img"][2][1] == "9:16"   # the scene takes the video's aspect
    seg2 = v["segments"][1]
    assert seg2["send"] == ["@图片1", "@图片2", "@图片3"] and seg2["model"] == "omni-1.2-flash-12s-portrait"
    assert seg2["credits"] == 42 and v["credits_used"] == 0

    # the user keeps only the lead and the scene for clip 2
    c.patch(f"/api/studio/{pid}/segments/{seg2['id']}", json={"refs": ["@图片1", "@图片3"]})
    asyncio.run(app.state.studio.gen_segment(pid, seg2["id"]))
    v = c.get(f"/api/studio/{pid}").json()
    g = v["segments"][1]
    assert g["status"] == "done" and len(g["videos"]) == 1 and g["videos"][0]["refs"] == ["@图片1", "@图片3"]
    model, prompt, n = seen["vid"][0]
    assert model == "omni-1.2-flash-12s-portrait" and n == 2
    assert "参考图1 = 主角A" in prompt and "参考图2 = 场景1" in prompt and "人物B（西装，无参考图" in prompt
    assert [x["kind"] for x in v["log"]] == ["image", "image", "image", "video"] and all(x["ok"] for x in v["log"])
    assert v["log"][-1]["credits"] == 42 and v["credits_used"] == 42 and v["credits_unknown"] == 0
    with open(g["videos"][0]["path"], "rb") as f:
        assert f.read() == MP4


def test_routes_errors_and_standalone(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_VIDEOGEN_GAP", "0")
    c, app = _app(tmp_path, {"chain": [{"name": "x", "base_url": "u", "key": "k", "model": "m"}]})
    v = c.post("/api/studio", json={"title": "片段任务", "aspect": "9:16"}).json()
    pid = v["id"]
    v = c.post(f"/api/studio/{pid}/slots", json={"id": "女主", "role": "lead", "prompt": "红裙女孩"}).json()
    assert v["slots"][0]["slot"] == "@图片1" and v["slots"][0]["role_name"] == "主角"
    v = c.post(f"/api/studio/{pid}/segments", json={"prompt": "@图片1 转身看镜头", "seconds": 20}).json()
    g = v["segments"][0]
    assert g["seconds"] == 15 and g["orientation"] == "portrait"
    r = c.post(f"/api/studio/{pid}/segments/{g['id']}/generate")
    assert r.status_code == 400 and "生视频接口" in r.json()["detail"]

    async def boom(*a, **k):
        raise VG.VideoGenError("UNUSUAL_ACTIVITY")
    monkeypatch.setattr(VG, "generate", boom)
    app.state.studio.sessions.cfg["video"] = {"model": "omni-1.2-flash", "base_url": "u", "key": "k", "name": "F"}
    asyncio.run(app.state.studio.gen_segment(pid, g["id"]))
    g = c.get(f"/api/studio/{pid}").json()["segments"][0]
    assert g["status"] == "failed" and "UNUSUAL_ACTIVITY" in g["error"]
    # a job lost to a restart shows as failed, not running forever
    st = app.state.studio.load(pid)
    st["segments"][0]["status"] = "running"
    app.state.studio.save(st)
    assert app.state.studio.load(pid)["segments"][0]["status"] == "failed"
    assert c.get("/api/studio").json()["projects"][0]["id"] == pid
    assert c.delete(f"/api/studio/{pid}").json()["ok"]
    assert c.get(f"/api/studio/{pid}").status_code == 404


def test_video_cfg_from_provider():
    from aiw_api.sessions import image_cfg_from, video_cfg_from

    class Sec(dict):
        pass
    assert video_cfg_from({}, Sec(openai_api_key="k")) is None
    v = video_cfg_from({"videogen_model": "omni-1.2-flash", "base_url": "http://gw/v1/"}, Sec(openai_api_key="k"))
    assert v["model"] == "omni-1.2-flash" and v["base_url"] == "http://gw/v1" and v["key"] == "k"
    cfg = image_cfg_from({"videogen_model": "omni-1.2-flash"}, Sec(openai_api_key="k"))
    assert cfg["chain"] == [] and cfg["video"]["model"] == "omni-1.2-flash"
    assert IE.chain_of(cfg) == []


# ------------------------------------------------------------------ the task tool

def test_loop_generate_video_binds_slots_and_saves(monkeypatch):
    from agent_runtime.loop import AgentLoop
    up, emitted, seen = {}, [], {}
    files = {"remake/a/images/1.png": _png(), "remake/a/images/2.png": _png((0, 255, 0)),
             "remake/a/images/3.png": _png((0, 0, 255)), "remake/a/images/4.png": _png((9, 9, 9))}

    class R:
        def __init__(self, ok, result=None, error=None):
            self.success, self.result, self.error = ok, result, error

    async def run(name, args, **kw):
        p = args["path"]
        return R(True, {"content_b64": base64.b64encode(files[p]).decode()}) if p in files else R(False, error="nope")

    async def execute(action, args, **kw):
        up[args["path"]] = base64.b64decode(args["content_b64"])
        return R(True)

    async def emit(*a, **k):
        emitted.append(k)

    async def fake_vid(base, key, model, prompt, refs=None, timeout=900, proxy=None):
        seen.update(model=model, prompt=prompt, n=len(refs or []))
        return MP4, "x"
    monkeypatch.setattr(VG, "generate", fake_vid)
    fake = types.SimpleNamespace(image_cfg={"video": {"model": "omni-1.2-flash", "base_url": "u", "key": "k", "name": "F"}},
                                 tools=types.SimpleNamespace(run=run), computer=types.SimpleNamespace(execute=execute),
                                 emit=emit, _acted=False)
    fake._ws_bytes = lambda p: AgentLoop._ws_bytes(fake, p)
    slots = {f"@图片{i}": {"path": f"remake/a/images/{i}.png", "id": s["id"], "role": s["role"], "desc": s["desc"]}
             for i, s in enumerate(SLOTS, 1)}
    out = asyncio.run(AgentLoop._generate_video(fake, {"prompt": TEXT + "\n时长与画幅：12 秒，9:16", "slots": slots}))
    assert out.startswith("generate_video OK"), out
    assert seen["model"] == "omni-1.2-flash-12s-portrait" and seen["n"] == 3
    assert "@图片" not in seen["prompt"] and "群像1（三位酒客，无参考图" in seen["prompt"]
    [(path, data)] = up.items()
    assert path.startswith("videos/clip-") and data == MP4 and fake._acted
    # not set up -> refused, nothing generated
    fake.image_cfg = {}
    assert asyncio.run(AgentLoop._generate_video(fake, {"prompt": "x"})).startswith("REFUSED")
    from tool_router.registry import LOOP_TOOLS
    assert "generate_video" in LOOP_TOOLS
