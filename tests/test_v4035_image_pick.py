"""v4.0.35: 视频工作台 picks its 生图模型; gpt-image models take reference pictures through /images/edits."""
import asyncio
import base64
import types

import httpx

from agent_runtime import image_edit as IE
from tests.test_v4033_studio import _app, _png

CFG = {"chain": [{"id": "custom", "name": "自定义生图接口", "base_url": "http://g/v1", "key": "k1", "model": "gpt-image-2.6"},
                 {"id": "gateway", "name": "主网关", "base_url": "http://f2a/v1", "key": "k2", "model": "gemini-nano-banana-3"}]}


def test_pick_chain():
    assert [p["model"] for p in IE.pick_chain(CFG)["chain"]] == ["gpt-image-2.6", "gemini-nano-banana-3"]
    assert [p["model"] for p in IE.pick_chain(CFG, "gateway")["chain"]] == ["gemini-nano-banana-3", "gpt-image-2.6"]
    ch = IE.pick_chain(CFG, "gateway", "gemini-nano-banana-3-portrait")["chain"]
    assert ch[0]["model"] == "gemini-nano-banana-3-portrait" and ch[0]["key"] == "k2"
    assert IE.pick_chain(CFG, "", "gpt-image-2")["chain"][0]["model"] == "gpt-image-2"
    assert CFG["chain"][1]["model"] == "gemini-nano-banana-3"   # not changed in place


def _client(monkeypatch, h):
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw.pop("follow_redirects", None)
        return real(transport=httpx.MockTransport(h), follow_redirects=True, timeout=30)
    monkeypatch.setattr(IE, "httpx", types.SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError))


def test_gpt_image_refs_use_images_edits(monkeypatch):
    seen = []

    def h(req):
        seen.append((req.url.path, req.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
    _client(monkeypatch, h)
    outs = asyncio.run(IE.generate("http://g/v1", "k", "gpt-image-2.6", "看板", "16:9", 1, 30, [_png(), _png((0, 9, 0))]))
    assert len(outs) == 1
    path, body = seen[0]
    assert path.endswith("/images/edits")
    assert body.count(b'name="image[]"') == 2 and b"1536x1024" in body and b"input_fidelity" in body


def test_gpt_image_text_only_size_normalised(monkeypatch):
    seen = []

    def h(req):
        seen.append((req.url.path, req.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
    _client(monkeypatch, h)
    asyncio.run(IE.generate("http://g/v1", "k", "gpt-image-2.6", "猫", "9:16"))
    assert seen[0][0].endswith("/images/generations") and b'"1024x1536"' in seen[0][1]


def test_studio_image_pick(tmp_path, monkeypatch):
    c, app = _app(tmp_path, CFG)
    v = c.post("/api/studio", json={"title": "t", "aspect": "9:16"}).json()
    pid = v["id"]
    assert [e["id"] for e in v["image_eps"]] == ["custom", "gateway"] and v["image_pick"] == {}
    c.post(f"/api/studio/{pid}/slots", json={"id": "女主", "role": "lead", "prompt": "红裙"})
    seen = []

    async def fake(cfg_, prompt, size=None, n=1, timeout=300, refs=None):
        seen.append(cfg_["chain"][0]["model"])
        return [_png()], cfg_["chain"][0]
    monkeypatch.setattr(IE, "generate_chain", fake)
    v = c.patch(f"/api/studio/{pid}", json={"image_pick": {"ep": "gateway", "model": "gemini-nano-banana-3-portrait"}}).json()
    assert v["image_pick"] == {"ep": "gateway", "model": "gemini-nano-banana-3-portrait"}
    assert v["image_ready"][0] == "gemini-nano-banana-3-portrait"
    asyncio.run(app.state.studio.gen_slot(pid, "@图片1"))
    assert seen[-1] == "gemini-nano-banana-3-portrait"
    c.patch(f"/api/studio/{pid}", json={"image_pick": {"ep": "custom", "model": ""}})
    asyncio.run(app.state.studio.gen_slot(pid, "@图片1"))
    assert seen[-1] == "gpt-image-2.6"
    v = c.get(f"/api/studio/{pid}").json()
    assert [x["model"] for x in v["slots"][0]["images"]] == ["gemini-nano-banana-3-portrait", "gpt-image-2.6"]
