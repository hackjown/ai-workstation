"""Tests for v4.0.91 personal Douyin account autonomous operation on local VM Chrome."""
import io
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from PIL import Image

os.environ["AIW_NO_AUTOAPP"] = "1"
from aiw_api import douyin_browser as dyb, uploads
from aiw_api.config import Settings
from aiw_api.main import build_app
from aiw_api.social.content import Account
from aiw_api.social.routes import Revision

pytestmark = pytest.mark.asyncio


def jpg():
    b = io.BytesIO()
    Image.new("RGB", (32, 32), color=(20, 80, 140)).save(b, "PNG")
    return b.getvalue()


def mp4():
    return b"\0\0\0\0ftypisommoovmdatvide"


def approve(s, *jobs):
    s.decide([Revision(id=j["id"], revision=j["revision"]) for j in jobs], "approve")


@pytest_asyncio.fixture
async def ctx(tmp_path):
    settings = Settings(
        api_token="k",
        agent_token="a",
        db_path=str(tmp_path / "db"),
        artifacts_dir=str(tmp_path / "art"),
    )
    app = build_app(settings)
    svc = app.state.social
    svc.notifier = None
    svc.s.upsert_machine(dict(id="vm-local", name="本地 VM", provider="local", provider_vm_id="", agent_endpoint=""))

    async def offline(*args, **kwargs):
        pytest.fail("enterprise API must not be called in personal browser mode")

    svc.channels.http = offline
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test/api/social/",
        headers={"Authorization": "Bearer k"},
    ) as c:
        yield app, svc, c
    await svc.close()


async def test_personal_douyin_account_setup_pause_and_probe(ctx, monkeypatch):
    app, s, c = ctx
    cfg = dict(
        name="伟少抖音",
        platform="douyin",
        identity="tuo_dy888",
        mode="auto",
        machine="vm-local",
        publish=True,
        reply=True,
        read_comments=True,
        generate=True,
        topics="AI工具日常\n效率技巧",
        knowledge="软件在哪下载 => 看主页置顶链接就行",
    )
    a = (await c.post("accounts", json=cfg)).raise_for_status().json()
    assert a["browser_mode"] is True
    assert a["bound"] is True
    assert a["authorized"] is True
    assert a["guard_paused"] is False

    # Default "all" comment watch is auto-created when read_comments=True
    dash = (await c.get("https://test/api/social")).raise_for_status().json()
    assert any(w["post"] == "all" for w in dash["watches"])
    assert any(m["id"] == "vm-local" and m["provider"] == "local" for m in dash["machines"])

    # Pause round-trip stripping computed public fields must succeed (no 422 extra_forbidden)
    stripped = {
        k: v for k, v in a.items()
        if k not in ("id", "version", "bound", "authorized", "scopes", "expires", "browser_mode", "guard_paused", "guard_reason")
    }
    stripped["paused"] = True
    paused = (await c.put(f"accounts/{a['id']}?version={a['version']}", json=stripped)).raise_for_status().json()
    assert paused["paused"] is True

    # Probe & open-login routes
    async def fake_probe(comp, sub="state", extra="", timeout=20):
        if sub == "open":
            return {"opened": True, "url": dyb.CREATOR_HOME}
        return {"url": dyb.CREATOR_HOME, "owner": "tuo_dy888", "owner_name": "伟少", "alerts": [], "text": "创作者首页"}

    monkeypatch.setattr(dyb, "probe", fake_probe)
    app.state.sessions.computer = lambda mid: object()
    pr = (await c.post(f"accounts/{a['id']}/probe")).raise_for_status().json()
    assert pr["state"] == "ok" and pr["matched"] is True and pr["owner"] == "tuo_dy888"

    op = (await c.post(f"accounts/{a['id']}/open-login")).raise_for_status().json()
    assert op["ok"] is True and "creator.douyin.com" in op["url"]


async def test_personal_douyin_autonomous_video_image_draft_and_guard(ctx, monkeypatch):
    app, s, c = ctx
    clip = s.lib.save(mp4(), True)
    img1 = s.lib.save(jpg())
    img2 = s.lib.save(jpg())

    a = s.configure(Account(
        name="个人抖音",
        platform="douyin",
        identity="tuo_dy888",
        mode="auto",
        machine="vm-local",
        publish=True,
        reply=True,
        read_comments=True,
        generate=True,
        assets=[clip],
        knowledge="怎么用 => 看简介步骤",
    ))

    # Supports MP4 post, multi-image post, AND browser draft
    j_vid = s.create(a, {"title": "今日分享", "text": "AI 办公效率提升", "assets": [clip]}, "post", auto=True)
    j_img = s.create(a, {"title": "图文攻略", "text": "三步搞定", "assets": [img1, img2]}, "post")
    j_draft = s.create(a, {"title": "草稿备忘", "text": "待补充素材", "assets": [img1]}, "draft")
    assert j_vid["status"] == "scheduled" and j_vid["automatic"]
    approve(s, j_img, j_draft)

    pushed = []
    submitted = []

    async def fake_probe(comp, sub="state", extra="", timeout=20):
        return {
            "url": dyb.CREATOR_MANAGE,
            "owner": "tuo_dy888",
            "alerts": [],
            "text": "作品管理",
            "works": [{"title": "今日分享", "item_id": "73889911", "url": "https://www.douyin.com/video/73889911",
                       "status": "published", "views": 1280, "likes": 95, "comments": 12, "favorites": 34}],
        }

    async def fake_push(comp, path, dest):
        pushed.append(dest)

    async def fake_submit(prompt, machine, **kw):
        assert machine == "vm-local" and kw["source"] == "douyin"
        submitted.append(prompt)
        return {"task": {"id": "task-dy-1"}}

    monkeypatch.setattr(dyb, "probe", fake_probe)
    monkeypatch.setattr(uploads, "push_to_vm", fake_push)
    sessions = SimpleNamespace(busy_session=lambda m: None, computer=lambda m: object(), submit=fake_submit)
    s.channels.sessions = sessions

    assert await s.execute(j_vid["id"])
    assert s.job(j_vid["id"])["status"] == "reviewing"
    assert pushed == ["uploads/social-" + clip]
    assert "【技能：douyin】" in submitted[0] and j_vid["id"] in submitted[0]

    # Exercise task_tools + guard lifecycle
    task = SimpleNamespace(id="task-dy-1", machine_id="vm-local", source="douyin", prompt=submitted[0])
    tools = dyb.task_tools(s.s, None, task, object(), None, sessions, s)
    st = dyb.task_state(task.id)

    # Before douyin_begin, typing or clicking publish must be refused by gate
    assert dyb.gate(s.s, st, "type", {"text": "随便写"}) is not None
    assert dyb.gate(s.s, st, "browser_click", {"text": "发布"}) is not None

    begin_res = json.loads(await tools["douyin_begin"][1]({"job_id": j_vid["id"]}))
    assert begin_res["id"] == j_vid["id"]
    assert begin_res["upload_url"] == dyb.CREATOR_UPLOAD_VIDEO
    assert begin_res["media"] == ["~/workspace/uploads/social-" + clip]

    # Exact text allowed, rewritten text blocked, wrong upload path blocked
    assert dyb.gate(s.s, st, "type", {"text": "改写后的文案"}) is not None
    assert dyb.gate(s.s, st, "type", {"text": "AI 办公效率提升"}) is None
    assert st["typed"] is True
    assert dyb.gate(s.s, st, "browser_upload", {"path": "/etc/passwd"}) is not None
    assert dyb.gate(s.s, st, "browser_upload", {"path": "~/workspace/uploads/social-" + clip}) is None

    # Guarded ToolExecutor allows one submit click and blocks a second duplicate submit click
    class DummyExec:
        async def run(self, name, args, intent=""):
            return SimpleNamespace(ok=True, name=name)

    ex = DummyExec()
    dyb.guard(ex, s.s, st, None, object(), sessions, task.id, s)
    first_click = await ex.run("browser_click", {"text": "发布"})
    assert first_click.ok is True and st["submitted"] is True
    second_click = await ex.run("browser_click", {"text": "发布"})
    assert second_click.success is False and "严禁重复" in (second_click.error or "")

    # douyin_done verifies and settles job + metrics
    done_msg = await tools["douyin_done"][1]({"job_id": j_vid["id"]})
    assert "OK" in done_msg
    done_job = s.job(j_vid["id"])
    assert done_job["status"] == "published"
    assert done_job["receipt"]["item_id"] == "73889911"
    assert done_job["metrics"] == {"views": 1280, "likes": 95, "comments": 12, "favorites": 34}

    dyb.clear_task_state(task.id)


async def test_personal_douyin_comments_metrics_and_captcha_pause(ctx, monkeypatch):
    app, s, c = ctx
    a = s.configure(Account(
        name="个人抖音B",
        platform="douyin",
        identity="tuo_b",
        mode="auto",
        machine="vm-local",
        publish=True,
        reply=True,
        read_comments=True,
        knowledge="怎么用 => 看主页置顶",
    ))

    # Visible comments scraped directly from creator.douyin.com trigger automatic KB reply
    async def comment_probe(comp, sub="state", extra="", timeout=20):
        return {
            "url": dyb.CREATOR_COMMENTS,
            "owner": "tuo_b",
            "alerts": [],
            "text": "评论管理",
            "visible_comments": [
                {"comment_id": "c1", "post": "all", "author": "粉丝甲", "content": "怎么用？", "answered": False},
                {"comment_id": "c2", "post": "all", "author": "粉丝乙", "content": "多少钱卖？", "answered": False},
            ],
        }

    monkeypatch.setattr(dyb, "probe", comment_probe)
    sessions = SimpleNamespace(busy_session=lambda m: None, computer=lambda m: object(), submit=None)
    s.channels.sessions = sessions
    watch = s.s._x("SELECT * FROM social_watches WHERE account=?", (a["id"],))[0]
    assert await s.sync(watch["id"]) == 2
    replies = [j for j in s.jobs(a["id"]) if j["kind"] == "reply"]
    assert len(replies) == 1 and replies[0]["automatic"] and replies[0]["text"] == "看主页置顶"

    # Captcha detected -> immediate 24h pause, blocks further ops until resume-guard
    assert dyb.classify({"url": dyb.CREATOR_HOME, "title": "安全验证", "alerts": ["拖动滑块"], "captcha_frame": True}) == "captcha"
    await dyb.trigger_pause(s.s, None, "captcha", "滑块验证", dyb.CREATOR_HOME)
    assert dyb.pause_state(s.s) is not None
    assert s.public(a)["guard_paused"] is True

    (await c.post(f"accounts/{a['id']}/resume-guard")).raise_for_status()
    assert dyb.pause_state(s.s) is None
    assert s.public(a)["guard_paused"] is False


async def test_generate_preserves_copy_when_render_fails(ctx):
    app, s, c = ctx
    a = s.configure(Account(
        name="个人抖音C",
        platform="douyin",
        identity="tuo_c",
        mode="assist",
        machine="vm-local",
        publish=True,
        render=True,
        knowledge="测试背景资料",
    ))

    class Writer:
        async def complete(self, system, prompt, limit):
            return '{"title":"琼港双城体验","text":"正文内容","script":"镜头1：海口出发"}'

    async def broken_render(*args, **kwargs):
        raise RuntimeError("flow2api 500: Failed to obtain reCAPTCHA token")

    s.llm = lambda role: Writer()
    s.lib.render = broken_render
    res = (await c.post("generate", json={"accounts": [a["id"]], "topic": "琼港双城"})).raise_for_status().json()
    assert len(res["results"]) == 1 and "id" in res["results"][0]
    assert "reCAPTCHA" in res["results"][0]["note"]
    j = s.job(res["results"][0]["id"])
    assert j["status"] == "pending" and j["title"] == "琼港双城体验" and "自动生成素材失败" in j["note"]


async def test_douyin_multi_clip_stitching_and_persona_photos(ctx, monkeypatch):
    from agent_runtime import video_gen
    from aiw_api.social import assets as social_assets
    from aiw_api.social.content import split_video_segments, video_plan

    app, s, c = ctx
    assert video_plan(10) == (1, 10, 30)
    assert video_plan(15) == (1, 15, 45)
    assert video_plan(30) == (3, 10, 30)
    assert video_plan(45) == (3, 15, 45)

    face = s.lib.save(jpg(), False)
    clip_asset = s.lib.save(mp4(), True)

    # Non-image persona photo must be rejected
    with pytest.raises(ValueError, match="图片"):
        s.configure(Account(
            name="拒绝视频当真人照", platform="douyin", identity="bad_face",
            machine="vm-local", persona_photos=[clip_asset],
        ))

    a = s.configure(Account(
        name="真人出镜30秒",
        platform="douyin",
        identity="joe_real",
        mode="assist",
        machine="vm-local",
        publish=True,
        render=True,
        video_seconds=30,
        persona_photos=[face],
        knowledge="常年往返海南和香港",
    ))
    assert a["video_seconds"] == 30 and a["persona_photos"] == [face]

    script = (
        "【第1段（10秒）】\n场景：海口早茶。\n服装：白色亚麻衬衫。\n口播：早上还在海口吹海风喝早茶。\n"
        "【第2段（10秒）】\n场景：美兰机场。\n服装：浅灰夹克。\n口播：直飞一小时出头，很快就能到香港。\n"
        "【第3段（10秒）】\n场景：香港维港。\n服装：深蓝休闲西装。\n口播：双城互补，你更喜欢哪一边？"
    )
    segs = split_video_segments(script, 3)
    assert len(segs) == 3 and "海口早茶" in segs[0] and "香港维港" in segs[2]

    calls = []

    async def fake_vgen(base_url, key, model, prompt, refs=None, timeout=900, proxy=None):
        calls.append({"model": model, "prompt": prompt, "refs": list(refs or [])})
        return mp4(), "mock"

    stitched = []

    def fake_concat(raw_list, *, title="", spoken_lines=None):
        stitched.append((len(raw_list), title, list(spoken_lines or [])))
        return mp4()

    monkeypatch.setattr(video_gen, "generate", fake_vgen)
    monkeypatch.setattr(social_assets, "concat_mp4s", fake_concat)
    s.lib.studio = SimpleNamespace(cfg=lambda: {"video": {"model": "omni-1.2-flash", "base_url": "http://mock/v1", "key": "k"}})

    out_key = await s.lib.render("douyin", "琼港双城记", script, video_seconds=30, persona_photos=[face])
    assert out_key.endswith(".mp4")
    assert len(calls) == 3
    assert len(stitched) == 1 and stitched[0][0] == 3 and stitched[0][1] == "琼港双城记"
    assert stitched[0][2] == [
        "早上还在海口吹海风喝早茶。",
        "直飞一小时出头，很快就能到香港。",
        "双城互补，你更喜欢哪一边？",
    ]
    for call in calls:
        assert call["model"] == "omni-1.2-flash-10s-portrait"
        assert len(call["refs"]) == 1 and call["refs"][0].startswith(b"\xff\xd8")
        assert "严格保持该真人的五官" in call["prompt"]
        assert "仅说一遍，严禁重复" in call["prompt"]
        assert "画面内严禁生成任何文字" in call["prompt"]
        # Title must NOT be dumped into video model prompt (prevents reading title aloud / repetition)
        assert "琼港双城记" not in call["prompt"]


async def test_real_ffmpeg_silence_trim_title_and_subtitles():
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from aiw_api.social.assets import concat_mp4s, _clip_duration

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg not installed locally")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        clips = []
        # Create two 5s clips: 0.6s silence + 2.2s tone (speech) + 2.2s dead silence tail (10.0s total)
        for i in range(2):
            p = tmp / f"in_{i}.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", f"color=c={'navy' if i == 0 else 'darkgreen'}:s=720x1280:d=5:r=30",
                "-f", "lavfi", "-i", "aevalsrc='if(between(t,0.6,2.8),0.3*sin(2*PI*440*t),0)':s=48000:d=5",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(p),
            ], check=True)
            clips.append(p.read_bytes())

        merged = concat_mp4s(
            clips,
            title="海口飞香港只要1小时？双城生活实测",
            spoken_lines=["早上还在海口吹海风，喝着早茶。", "中午已经站在维港，节奏瞬间拉满。"],
        )
        out = tmp / "out.mp4"
        out.write_bytes(merged)
        dur = _clip_duration(out, 0.0)
        # Original 10.0s had 5.6s of dead silence; trimmed result should be ~5.4s (both clips trimmed!)
        assert 4.8 <= dur <= 6.2, f"expected trimmed duration ~5.4s, got {dur}s"
