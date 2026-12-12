"""v4.0.38: 文生视频 / 图生视频 / 参考视频 right in the chat (generate_video), no computer, no skill."""
import asyncio
import os

import httpx
import pytest

from agent_runtime import video_gen as VG
from aiw_api import chat as C


def test_routing_regex():
    assert C.wants_video_gen("帮我生成一段 8 秒的猫咪跳舞视频")
    assert C.wants_video_gen("文生视频：海边日落")
    assert C.wants_video_gen("让这张图动起来", [{"name": "a.jpg"}])
    assert C.wants_video_gen("按这个视频把里面的人换成参考图里的人", [{"name": "src.mp4"}, {"name": "p1.png"}])
    assert not C.wants_video_gen("把这个视频剪成 10 秒", [{"name": "src.mp4"}])
    assert not C.wants_video_gen("给视频加字幕", [{"name": "src.mp4"}])
    assert not C.wants_video_gen("生成一段视频", [{"name": "a.mp4"}, {"name": "b.mp4"}])
    assert not C.wants_video_gen("复刻这个视频", [{"name": "src.mp4"}])
    assert not C.wants_video_gen("今天天气怎么样")


async def _app(tmp_path, fake):
    os.environ["AIW_NO_AUTOAPP"] = "1"
    from aiw_api.config import MachineConfig, Settings
    from aiw_api.main import build_app
    from llm_router import LLMRouter
    s = Settings(api_token="t", agent_token="a", db_path=str(tmp_path / "db.sqlite"), artifacts_dir=str(tmp_path / "art"))
    s.machines = [MachineConfig(id="m1", provider="proxmox", provider_vm_id="100", agent_endpoint="ws://127.0.0.1:1",
                                desktop_http="http://127.0.0.1:1")]
    app = build_app(s)
    chat = app.state.chat
    chat.llm_factory = lambda role: LLMRouter([fake])
    chat.tool_loader = None
    app.state.store.kv_set("models", {"videogen_model": "omni-1.2-flash", "base_url": "http://gw/v1"})
    app.state.secrets.put("openai_api_key", "k")
    return app, chat


async def _wait_files(c, n=40):
    for _ in range(n):
        msgs = (await c.get("/api/chat")).json()["messages"]
        if msgs and msgs[-1].get("data", {}).get("video_gen"):
            return msgs
        await asyncio.sleep(0.05)
    return (await c.get("/api/chat")).json()["messages"]


@pytest.mark.asyncio
async def test_text_to_video_in_chat(tmp_path, monkeypatch):
    from test_chat import FakeChat
    fake = FakeChat(route="task")   # the classifier would say task: the video shortcut must win
    app, chat = await _app(tmp_path, fake)
    seen = {}

    async def fake_gen(base, key, model, prompt, refs=None, timeout=900, proxy=None, video=None):
        seen.update(model=model, refs=refs, video=video, prompt=prompt)
        return b"\x00\x00\x00\x18ftypmp42" + b"0" * 2000, "x"
    monkeypatch.setattr(VG, "generate", fake_gen)
    fake.tool_first = ("generate_video", {"prompt": "海边日落，镜头慢慢推进", "seconds": 10})
    fake.replies = ["在生成了，好了发给你。"]
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers={"Authorization": "Bearer t"})
    await c.post("/api/chat/send", json={"text": "生成一段海边日落的视频", "stream": False})
    assert "generate_video" in fake.chats[0]["tools"]
    msgs = await _wait_files(c)
    last = msgs[-1]
    assert last["data"]["files"][0]["kind"] == "video" and os.path.isfile(last["data"]["files"][0]["path"])
    assert seen["model"] == "omni-1.2-flash-10s-portrait" and not seen["refs"] and seen["video"] is None
    assert not any(m.get("kind") == "task" for m in msgs)
    assert not any("offer_task" in (m.get("data") or {}) for m in msgs)
    for j in list(chat.jobs):
        j.cancel()
    await c.aclose()


@pytest.mark.asyncio
async def test_reference_video_uses_edit_model(tmp_path, monkeypatch):
    from test_chat import FakeChat
    fake = FakeChat(route="chat")
    app, chat = await _app(tmp_path, fake)
    up = tmp_path / "art" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    (up / "1-src.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + b"1" * 100)
    (up / "1-p1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"2" * 100)
    seen = {}

    async def fake_gen(base, key, model, prompt, refs=None, timeout=900, proxy=None, video=None):
        seen.update(model=model, refs=refs, video=video, prompt=prompt)
        return b"v" * 2000, "x"
    monkeypatch.setattr(VG, "generate", fake_gen)
    chat._cur_att = [{"name": "src.mp4"}, {"name": "p1.png"}]
    out = await chat._gen_video({"prompt": "把穿西装的人换成参考图1", "seconds": 15})
    assert "已开始" in out
    for _ in range(40):
        if seen:
            break
        await asyncio.sleep(0.05)
    assert seen["model"] == "omni-1.2-flash-edit-portrait" and seen["video"].startswith(b"\x00\x00\x00\x18ftyp")
    assert len(seen["refs"]) == 1 and seen["prompt"].startswith("【视频编辑】")
    for j in list(chat.jobs):
        j.cancel()


@pytest.mark.asyncio
async def test_failure_message_for_speech(tmp_path, monkeypatch):
    from test_chat import FakeChat
    app, chat = await _app(tmp_path, FakeChat())

    async def boom(*a, **k):
        raise VG.VideoGenError("PUBLIC_ERROR_SPEECH_EDIT")
    monkeypatch.setattr(VG, "generate", boom)
    await chat._video_job({"base_url": "x", "key": "k"}, "omni-1.2-flash-edit-portrait", "p", [], 10, {"video": b"1"})
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers={"Authorization": "Bearer t"})
    last = (await c.get("/api/chat")).json()["messages"][-1]
    assert last["data"].get("error") and "说话" in last["text"]
    await c.aclose()
