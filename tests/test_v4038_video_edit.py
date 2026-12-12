"""v4.0.38 参考视频: a segment with an uploaded clip goes to Omni video edit (flow2api omni-1.2-flash-edit-*)."""
import asyncio
import base64
import json

import httpx

from agent_runtime import video_gen as VG
from aiw_api import studio as ST
from test_v4033_studio import DELIV, MP4, _app, _fake, _png


def test_edit_model_and_credits():
    assert VG.edit_model_for("omni-1.2-flash", "portrait") == "omni-1.2-flash-edit-portrait"
    assert VG.edit_model_for("omni-1.2-flash-12s-landscape", "landscape") == "omni-1.2-flash-edit-landscape"
    assert VG.edit_model_for("veo-3.1-lite", "portrait") is None
    assert VG.flow_credits("omni-1.2-flash-edit-portrait", 10) == 30
    assert VG.flow_credits("omni-1.2-flash-edit-portrait", 15) == 30
    assert VG.flow_credits("omni-1.2-flash-edit-portrait", 5) == 15


def test_generate_sends_video_part_before_pictures(monkeypatch):
    seen = {}

    def h(req):
        if req.url.path.endswith("/chat/completions"):
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": "<video src='http://f2a/tmp/e.mp4'></video>"}}]})
        return httpx.Response(200, content=MP4)
    _fake(monkeypatch, VG, h)
    raw, _ = asyncio.run(VG.generate("http://f2a/v1", "k", "omni-1.2-flash-edit-portrait", "换人", [_png()], video=MP4))
    assert raw == MP4
    parts = seen["body"]["messages"][0]["content"]
    assert [p["type"] for p in parts] == ["text", "video_url", "image_url"]
    assert parts[1]["video_url"]["url"].startswith("data:video/mp4;base64,")
    # video alone still sends a list
    asyncio.run(VG.generate("http://f2a/v1", "k", "omni-1.2-flash-edit-portrait", "换人", None, video=MP4))
    assert isinstance(seen["body"]["messages"][0]["content"], list)


def test_studio_source_video_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_VIDEOGEN_GAP", "0")
    src = tmp_path / "s1" / "复刻_a.json"
    src.parent.mkdir()
    src.write_text(json.dumps(DELIV, ensure_ascii=False), encoding="utf-8")
    cfg = {"chain": [{"name": "Flow2API", "base_url": "http://f2a/v1", "key": "k", "model": "gemini-nano-banana-3"}],
           "video": {"model": "omni-1.2-flash", "base_url": "http://f2a/v1", "key": "k", "name": "Flow2API", "proxy": ""}}
    c, app = _app(tmp_path, cfg)
    v = c.post("/api/studio", json={"source": str(src)}).json()
    pid = v["id"]
    seen = {}

    async def fake_gen(cfg_, prompt, size=None, n=1, timeout=300, refs=None):
        return [_png((10, 20, 30), (80, 60))], cfg_["chain"][0]
    from agent_runtime import image_edit as IE
    monkeypatch.setattr(IE, "generate_chain", fake_gen)

    async def fake_vid(base, key, model, prompt, refs=None, timeout=900, proxy=None, video=None):
        seen["vid"] = (model, prompt, len(refs or []), video)
        return MP4, "http://f2a/tmp/x.mp4"
    monkeypatch.setattr(VG, "generate", fake_vid)

    async def run_all():
        for s in ("@图片1", "@图片2", "@图片3"):
            await app.state.studio.gen_slot(pid, s)
    asyncio.run(run_all())
    g = c.get(f"/api/studio/{pid}").json()["segments"][1]
    sid = g["id"]
    # not a video -> 400
    bad = "data:video/mp4;base64," + base64.b64encode(b"hello world, not a video").decode()
    assert c.post(f"/api/studio/{pid}/segments/{sid}/source", json={"data": bad}).status_code == 400
    data = "data:video/mp4;base64," + base64.b64encode(MP4).decode()
    r = c.post(f"/api/studio/{pid}/segments/{sid}/source", json={"data": data, "name": "a.mp4"})
    assert r.status_code == 200, r.text
    g = r.json()["segments"][1]
    assert g["edit"] and g["source_video"].endswith(".mp4")
    assert g["model"] == "omni-1.2-flash-edit-portrait" and g["credits"] == 30   # 12 s clip -> 10 s edit
    asyncio.run(app.state.studio.gen_segment(pid, sid))
    v = c.get(f"/api/studio/{pid}").json()
    g = v["segments"][1]
    assert g["status"] == "done", g["error"]
    model, prompt, n, video = seen["vid"]
    assert model == "omni-1.2-flash-edit-portrait" and video == MP4 and 1 <= n <= 3
    assert prompt.startswith("【视频编辑】") and "参考图1" in prompt
    assert g["videos"][0]["edit"] and g["videos"][0]["seconds"] == 10 and v["log"][-1]["credits"] == 30
    # remove -> back to a normal clip
    g = c.delete(f"/api/studio/{pid}/segments/{sid}/source").json()["segments"][1]
    assert not g["edit"] and g["model"] == "omni-1.2-flash-12s-portrait"


def test_studio_source_needs_omni(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_VIDEOGEN_GAP", "0")
    cfg = {"chain": [{"name": "x", "base_url": "u", "key": "k", "model": "m"}],
           "video": {"model": "veo-3.1-lite", "base_url": "http://f2a/v1", "key": "k", "name": "F", "proxy": ""}}
    c, app = _app(tmp_path, cfg)
    pid = c.post("/api/studio", json={"title": "t", "aspect": "9:16"}).json()["id"]
    g = c.post(f"/api/studio/{pid}/segments", json={"prompt": "换人"}).json()["segments"][0]
    data = "data:video/mp4;base64," + base64.b64encode(MP4).decode()
    c.post(f"/api/studio/{pid}/segments/{g['id']}/source", json={"data": data})
    asyncio.run(app.state.studio.gen_segment(pid, g["id"]))
    g = c.get(f"/api/studio/{pid}").json()["segments"][0]
    assert g["status"] == "failed" and "只支持 Omni" in g["error"]
