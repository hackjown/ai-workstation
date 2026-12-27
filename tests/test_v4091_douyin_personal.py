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
        if sub == "wf_upload":
            return {"ok": True, "phase": "upload", "steps": ["preflight:ok", "upload:1 file(s)"]}
        if sub == "wf_fill":
            return {"ok": True, "phase": "fill", "steps": ["preflight:ok", "upload:1 file(s)", "editor_ready:2.0s", "title:ok", "body+tags:0"], "tags_mounted": []}
        if sub == "wf_submit":
            return {
                "ok": True,
                "submitted": True,
                "verified": False,
                "status": "reviewing",
                "tags_mounted": [],
                "steps": ["preflight:ok", "upload:1 file(s)", "editor_ready:2.0s", "title:ok", "body+tags:0", "submit:发布", "verify:pending"],
            }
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
    assert s.job(j_vid["id"])["receipt"]["mode"] == "workflow"
    assert pushed == ["uploads/social-" + clip]
    assert submitted == []  # Deterministic workflow does NOT spawn an LLM browser task

    # Exercise task_tools + guard lifecycle
    task = SimpleNamespace(id="task-dy-1", machine_id="vm-local", source="douyin", prompt="")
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
    s.lib.render_with_meta = broken_render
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
    assert video_plan(10) == (1, 10, 34)
    assert video_plan(15) == (1, 15, 50)
    assert video_plan(30) == (3, 10, 34)
    assert video_plan(45) == (3, 15, 50)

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

    def fake_concat(raw_list, *, title="", spoken_lines=None, account_name=""):
        stitched.append((len(raw_list), title, list(spoken_lines or [])))
        return mp4()

    monkeypatch.setattr(video_gen, "generate", fake_vgen)
    monkeypatch.setattr(social_assets, "stitch_raw_mp4s", lambda clips, **kw: (mp4(), {"total_dur": 30.0, "segments": []}))
    monkeypatch.setattr(social_assets, "apply_video_overlay", lambda raw, meta, **kw: (stitched.append((len(calls), kw["title"], kw["spoken_lines"], kw["style"])), mp4())[1])
    s.lib.studio = SimpleNamespace(cfg=lambda: {"video": {"model": "omni-1.2-flash", "base_url": "http://mock/v1", "key": "k"}})

    # Simulate Audio QC catching a female voice insertion on clip 1 attempt 1 -> automatic single-clip retry!
    qc_hits = {"n": 0}
    async def fake_qc(raw, spoken, vp, store=None, secrets=None):
        qc_hits["n"] += 1
        if qc_hits["n"] == 1:
            return {"checked": True, "ok": False, "score": 10, "wrong_gender": True, "repeated": False, "mispronounced": [], "defect_start_s": None, "reason": "女声插入"}
        return {"checked": True, "ok": True, "score": 0, "wrong_gender": False, "repeated": False, "mispronounced": [], "defect_start_s": None, "reason": ""}

    monkeypatch.setattr(social_assets, "inspect_clip_audio", fake_qc)

    out_key, meta = await s.lib.render_with_meta("douyin", "琼港双城记", script, video_seconds=30, persona_photos=[face], style="auto", voice_profile="male")
    assert out_key.endswith(".mp4")
    assert meta["raw_asset"].endswith(".mp4") and meta["video_style"] in ("editorial", "cinema", "magazine", "highlight", "gallery", "minimal")
    assert len(calls) == 4  # 3 clips + 1 auto-retry for defective clip 1!
    assert len(stitched) == 1 and stitched[0][0] == 4 and stitched[0][1] == "琼港双城记"
    assert stitched[0][2] == [
        "早上还在海口吹海风喝早茶。",
        "直飞一小时出头，很快就能到香港。",
        "双城互补，你更喜欢哪一边？",
    ]
    for call in calls:
        assert call["model"] == "omni-1.2-flash-10s-portrait"
        assert len(call["refs"]) == 1 and call["refs"][0].startswith(b"\xff\xd8")
        assert "严格保持该真人的五官" in call["prompt"]
        assert "唯一人声锁定" in call["prompt"]
        assert "成年男性主角" in call["prompt"]
        assert "画面内不生成任何文字" in call["prompt"]
        assert "琼港双城记" not in call["prompt"]

    # Instant restyle endpoint switches style & custom cover title/CTA using raw_asset with 0 video_gen calls
    j = s.create(a, {"title": "原发布标题", "text": "正文", "script": script, "assets": [out_key]})
    s.s.update("social_jobs", j["id"], receipt=json.dumps(meta, ensure_ascii=False))
    restyled = (await c.post(f"jobs/{j['id']}/restyle", json={
        "style": "magazine",
        "cover_title": "海口飞香港只要一小时！",
        "cta_question": "你会怎么选？",
        "cta_label": "留言告诉我",
    })).raise_for_status().json()
    assert restyled["receipt"]["video_style"] == "magazine"
    assert restyled["receipt"]["cover_title"] == "海口飞香港只要一小时！"
    assert restyled["receipt"]["cta_label"] == "留言告诉我"
    assert len(calls) == 4  # Zero extra video_gen calls!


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
        # Original 10.0s had 5.6s of dead silence; trimmed + 2.1s outro hold should be ~6.5-7.4s
        assert 5.5 <= dur <= 7.8, f"expected trimmed duration with outro ~6.9s, got {dur}s"


async def test_surgical_repeat_splice_saves_retry(ctx, monkeypatch):
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from agent_runtime import video_gen
    from aiw_api.social import assets as social_assets
    from aiw_api.social.assets import splice_remove_ranges, _clip_duration

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg not installed locally")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        p = tmp / "rep.mp4"
        # 6s clip: 0.2-2.0s speech A, 2.2-3.4s repeated phrase, 3.6-5.5s speech B
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=navy:s=720x1280:d=6:r=30",
            "-f", "lavfi", "-i",
            "aevalsrc='if(between(t,0.2,2.0)+between(t,2.2,3.4)+between(t,3.6,5.5),0.3*sin(2*PI*440*t),0)':s=48000:d=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(p),
        ], check=True)
        raw_bytes = p.read_bytes()
        spliced, cuts = splice_remove_ranges(raw_bytes, [{"start_s": 2.2, "end_s": 3.4, "kind": "repeat"}])
        assert len(cuts) == 1
        out = tmp / "spliced.mp4"
        out.write_bytes(spliced)
        new_dur = _clip_duration(out, 0.0)
        assert 4.2 <= new_dur <= 5.2, f"expected ~4.7s after cutting 1.2s repeat, got {new_dur}s"

    # Verify render_with_meta accepts clean surgical cut with 0 extra video_gen retries
    app, s, c = ctx
    gen_calls = []

    async def fake_vgen(*args, **kwargs):
        gen_calls.append(1)
        return raw_bytes, "mock"

    qc_calls = []

    async def fake_qc(buf, spoken, vp, store=None, secrets=None):
        qc_calls.append(len(buf))
        if len(qc_calls) == 1:
            return {
                "checked": True, "ok": False, "score": 5, "wrong_gender": False,
                "repeated": True, "clipped_word": False, "mispronounced": [],
                "remove_ranges": [{"start_s": 2.2, "end_s": 3.4, "kind": "repeat", "text": "重复词"}],
                "reason": "重复词",
            }
        return {"checked": True, "ok": True, "score": 0, "wrong_gender": False, "repeated": False, "clipped_word": False, "mispronounced": [], "remove_ranges": []}

    monkeypatch.setattr(video_gen, "generate", fake_vgen)
    monkeypatch.setattr(social_assets, "inspect_clip_audio", fake_qc)
    s.lib.studio = SimpleNamespace(cfg=lambda: {"video": {"model": "omni-1.2-flash", "base_url": "http://mock/v1", "key": "k"}})
    key, meta = await s.lib.render_with_meta("douyin", "测试自动剪重复", "【第1段（10秒）】\n画面：测试\n口播：早上还在海口吹海风。", video_seconds=10)
    assert key.endswith(".mp4")
    assert len(gen_calls) == 1  # Zero extra video_gen calls!
    assert any("已自动剪除重复口播" in n for n in meta["qc_notes"])


async def test_douyin_auto_hashtags_and_browser_gate(ctx, monkeypatch):
    from aiw_api.social.content import extract_hashtags, strip_hashtags
    from aiw_api import uploads

    raw = "一小时飞香港，聊聊琼港双城的日常感受。\n#琼港双城 #海南生活 #香港日常 #琼港双城"
    assert extract_hashtags(raw) == ["琼港双城", "海南生活", "香港日常"]
    assert strip_hashtags(raw) == "一小时飞香港，聊聊琼港双城的日常感受。"

    app, s, c = ctx
    a = s.configure(Account(
        name="双城测试",
        platform="douyin",
        identity="583686879",
        mode="assist",
        machine="vm-local",
        publish=True,
    ))
    clip = s.lib.save(mp4(), True)
    job = s.create(a, {"title": "琼港双城记", "text": raw, "assets": [clip]}, "post")
    approve(s, job)

    async def fake_probe(comp, sub="state", extra="", timeout=20):
        if sub == "wf_upload":
            return {"ok": True, "phase": "upload", "steps": ["preflight:ok", "upload:1 file(s)"]}
        if sub == "wf_fill":
            return {"ok": True, "phase": "fill", "steps": ["preflight:ok", "upload:1 file(s)", "title:ok", "body+tags:3"], "tags_mounted": ["#琼港双城", "#海南生活", "#香港日常"]}
        if sub == "wf_submit":
            return {"ok": True, "submitted": True, "verified": False, "status": "reviewing", "steps": ["preflight:ok", "submit:发布"]}
        return {"url": dyb.CREATOR_HOME, "owner": "", "owner_name": "@双城测试", "alerts": [], "text": "首页"}

    # Verify SMS verification is classified as 'verify' (not 'captcha')
    assert dyb.classify({"url": dyb.CREATOR_UPLOAD_VIDEO, "title": "抖音创作者中心", "alerts": ["接收短信验证码 请输入当前手机号186******98收到的短信验证码"]}) == "verify"

    # Verify owner_matches accepts @nickname when subpage omits numeric Douyin ID
    assert dyb.owner_matches("583686879", {"owner": "", "owner_name": "@Joe的琼港双城记"}, "Joe的琼港双城记") is True
    assert dyb.owner_matches("583686879", {"owner": "", "owner_name": "@其他无关账号"}, "Joe的琼港双城记") is False

    async def fake_push(comp, path, dest):
        return None

    async def fake_submit(prompt, machine, **kw):
        return {"task": {"id": "task-dy-tag"}}

    monkeypatch.setattr(dyb, "probe", fake_probe)
    monkeypatch.setattr(uploads, "push_to_vm", fake_push)
    sessions = SimpleNamespace(busy_session=lambda m: None, computer=lambda m: object(), submit=fake_submit)
    s.channels.sessions = sessions

    assert await s.execute(job["id"])
    task = SimpleNamespace(id="task-dy-tag", machine_id="vm-local", source="douyin", prompt="")
    tools = dyb.task_tools(s.s, None, task, object(), None, sessions, s)
    st = dyb.task_state(task.id)

    begin_res = json.loads(await tools["douyin_begin"][1]({"job_id": job["id"]}))
    assert begin_res["body_without_tags"] == "一小时飞香港，聊聊琼港双城的日常感受。"
    assert begin_res["hashtags"] == ["#琼港双城", "#海南生活", "#香港日常"]
    assert "蓝色话题标签" in begin_res["how"]

    # Gate allows body without tags, individual #tag, tag without #, and blocks unrelated text
    assert dyb.gate(s.s, st, "type", {"text": begin_res["body_without_tags"]}) is None
    assert dyb.gate(s.s, st, "type", {"text": "#琼港双城 "}) is None
    assert dyb.gate(s.s, st, "type", {"text": "海南生活"}) is None
    assert dyb.gate(s.s, st, "type", {"text": "#随便加的违规词"}) is not None
    dyb.clear_task_state(task.id)

    # API endpoint: manual hashtag update + AI auto-generation on existing job
    clip2 = s.lib.save(mp4() + b"x", True)
    j2 = s.create(a, {"title": "双城通勤", "text": "周五下班飞香港，周日回海口。", "assets": [clip2]}, "post")
    r = await c.post(f"jobs/{j2['id']}/hashtags", json={"hashtags": "琼港双城, 海南生活 #周末去哪儿", "auto": False})
    r.raise_for_status()
    assert r.json()["text"].endswith("\n#琼港双城 #海南生活 #周末去哪儿")

    async def fake_complete(system, prompt, max_tokens=400):
        return '{"hashtags": ["海口飞香港", "双城日常", "琼港生活"]}'

    s.llm = lambda role="chat": SimpleNamespace(complete=fake_complete)
    r2 = await c.post(f"jobs/{j2['id']}/hashtags", json={"auto": True})
    r2.raise_for_status()
    assert r2.json()["text"].endswith("\n#海口飞香港 #双城日常 #琼港生活")

    # Reopen uncertain job back to pending so user can edit/re-approve
    s.s.update("social_jobs", j2["id"], status="uncertain")
    r3 = await c.post(f"jobs/{j2['id']}/reopen")
    r3.raise_for_status()
    assert r3.json()["status"] == "pending"

    # Deterministic 3-phase publish_workflow settles job directly to 'published' with mounted hashtags and 0 LLM tasks
    workflow_calls = []

    async def fake_workflow_probe(comp, sub="state", extra="", timeout=20):
        workflow_calls.append((sub, extra))
        if sub == "wf_upload":
            return {"ok": True, "phase": "upload", "steps": ["preflight:ok", "upload:1 file(s)"]}
        if sub == "wf_fill":
            import base64 as _b64
            pl = json.loads(_b64.b64decode(extra).decode("utf-8"))
            assert pl["hashtags"] == ["海口飞香港", "双城日常", "琼港生活"]
            assert pl["account_name"] == "双城测试"
            return {
                "ok": True, "phase": "fill",
                "tags_mounted": ["#海口飞香港", "#双城日常", "#琼港生活"],
                "steps": ["preflight:ok", "upload:1 file(s)", "editor_ready:3.1s", "title:ok", "body+tags:3"],
            }
        if sub == "wf_submit":
            return {
                "ok": True,
                "submitted": True,
                "verified": True,
                "status": "published",
                "tags_mounted": ["#海口飞香港", "#双城日常", "#琼港生活"],
                "work": {"item_id": "79998888", "url": "https://www.douyin.com/video/79998888", "title": "双城通勤新标题"},
                "steps": ["preflight:ok", "upload:1 file(s)", "editor_ready:3.1s", "title:ok", "body+tags:3", "submit:发布", "verify:found"],
            }
        if sub == "check_manage":
            return {
                "url": dyb.CREATOR_MANAGE, "owner": "", "owner_name": "@双城测试", "alerts": [], "text": "作品管理",
                "works": [{"item_id": "79998888", "url": "https://www.douyin.com/video/79998888", "title": "双城通勤新标题", "status": "published"}],
            }
        return {"url": dyb.CREATOR_UPLOAD_VIDEO, "owner": "", "owner_name": "@双城测试", "alerts": [], "text": "发布视频"}

    monkeypatch.setattr(dyb, "probe", fake_workflow_probe)
    # Test inline_edit right from Studio card
    r_inline = await c.put(f"jobs/{j2['id']}/inline", json={"title": "双城通勤新标题", "text": "周五下班飞香港，周日回海口。\n#海口飞香港 #双城日常 #琼港生活", "kind": "post"})
    r_inline.raise_for_status()
    assert r_inline.json()["title"] == "双城通勤新标题"

    s.s.update("social_jobs", job["id"], status="cancelled")
    approve(s, r_inline.json())
    assert await s.execute(j2["id"])
    done_j2 = s.job(j2["id"])
    assert done_j2["status"] == "published"
    assert done_j2["receipt"]["mode"] == "workflow"
    assert done_j2["receipt"]["item_id"] == "79998888"
    assert done_j2["receipt"]["tags_mounted"] == ["#海口飞香港", "#双城日常", "#琼港生活"]
    assert [sub for sub, _ in workflow_calls if sub.startswith("wf_")] == ["wf_upload", "wf_fill", "wf_submit"]

    # Test verify_resume clears pause & auto-verifies published work
    await dyb.trigger_pause(s.s, None, "verify", "短信验证", dyb.CREATOR_UPLOAD_VIDEO)
    s.s.update("social_jobs", j2["id"], status="manual")
    r_vr = await c.post(f"jobs/{j2['id']}/verify-resume")
    r_vr.raise_for_status()
    assert r_vr.json()["verified"] is True
    assert r_vr.json()["job"]["status"] == "published"
    assert dyb.pause_state(s.s) is None


async def test_xhs_carousel_render_and_deterministic_workflow(ctx, monkeypatch):
    from aiw_api import xhs, uploads
    from aiw_api.social.content import parse_xhs_slides
    from aiw_api.social.assets import render_xhs_cover_image, render_xhs_info_card

    script = (
        "【第1页·封面】\n标题：海口飞香港只要1小时\n副标题：琼港双城往返保姆级清单\n画面：海口与维港黄昏海岸\n"
        "【第2页】\n小标题：行前必备证件与通关\n- 港澳通行证提前确认签注有效\n- 过关小白条妥善保留别丢\n"
        "【第3页】\n小标题：两地交通与日常省心贴士\n- 手机钱包直接开八达通\n- 提前买好漫游流量包\n"
    )
    slides = parse_xhs_slides(script, "海口飞香港只要1小时")
    assert len(slides) == 3
    cov = render_xhs_cover_image(b"", slides[0]["title"], slides[0]["subtitle"], "Joe的琼港双城记", 3)
    card = render_xhs_info_card(2, 3, slides[1]["title"], slides[1]["bullets"], "Joe的琼港双城记")
    assert cov[:2] == b"\xff\xd8" and card[:2] == b"\xff\xd8"

    # owner_matches works for 24-char UID, red_id, or nickname
    assert xhs.owner_matches("joe_hk_hn", {"owner": "63a1b2c3d4e5f60708091011", "owner_red_id": "joe_hk_hn", "owner_name": "Joe的琼港双城记"}, "Joe的琼港双城记") is True
    assert xhs.owner_matches("63a1b2c3d4e5f60708091011", {"owner": "", "owner_name": "Joe的琼港双城记"}, "Joe的琼港双城记") is True
    assert xhs.owner_matches("other", {"owner": "63a1b2c3d4e5f60708091011", "owner_name": "别的号"}, "我自己的号") is False
    assert xhs.classify({"url": xhs.CREATOR_PUBLISH_IMAGE, "title": "小红书", "alerts": ["接收短信验证码 请输入当前手机号"]}) == "verify"

    app, s, c = ctx
    a = s.configure(Account(
        name="Joe的琼港双城记",
        platform="xhs",
        identity="joe_hk_hn",
        mode="assist",
        machine="vm-local",
        publish=True,
    ))
    k1, k2 = s.lib.save(cov), s.lib.save(card)
    j = s.create(a, {"title": "海口飞香港保姆级清单", "text": "周末往返双城。\n#琼港双城 #海南生活 #香港攻略", "assets": [k1, k2]}, "post")
    approve(s, j)

    calls = []
    async def fake_xhs_probe(comp, sub="state", extra="", timeout=20):
        calls.append(sub)
        if sub == "wf_upload":
            return {"ok": True, "phase": "upload", "steps": ["preflight:ok", "upload:2 file(s)"]}
        if sub == "wf_fill":
            return {"ok": True, "phase": "fill", "steps": ["preflight:ok", "upload:2 file(s)", "title:ok", "body+tags:3"], "tags_mounted": ["#琼港双城", "#海南生活", "#香港攻略"]}
        if sub == "wf_submit":
            return {"ok": True, "submitted": True, "verified": True, "status": "published",
                    "tags_mounted": ["#琼港双城", "#海南生活", "#香港攻略"],
                    "work": {"item_id": "6789abcd", "url": "https://www.xiaohongshu.com/explore/6789abcd", "title": "海口飞香港保姆级清单"},
                    "steps": ["preflight:ok", "upload:2 file(s)", "title:ok", "body+tags:3", "submit:发布", "verify:found"]}
        return {"url": xhs.CREATOR_PUBLISH_IMAGE, "owner_red_id": "joe_hk_hn", "owner_name": "Joe的琼港双城记", "alerts": [], "text": "发布图文"}

    async def fake_push(comp, path, dest):
        return None

    monkeypatch.setattr(xhs, "probe", fake_xhs_probe)
    monkeypatch.setattr(uploads, "push_to_vm", fake_push)
    s.channels.sessions = SimpleNamespace(busy_session=lambda m: None, computer=lambda m: object(), submit=None)

    assert await s.execute(j["id"])
    done = s.job(j["id"])
    assert done["status"] == "published"
    assert done["receipt"]["mode"] == "workflow"
    assert done["receipt"]["item_id"] == "6789abcd"
    assert calls == ["state", "wf_upload", "wf_fill", "wf_submit"]


async def test_social_research_critic_min_depth_and_experience_harvest(ctx, monkeypatch):
    from aiw_api.social import research as soc_research
    from aiw_api.social.content import (
        compose,
        merge_experience_into_knowledge,
        parse_xhs_slides,
        _local_depth_issues,
        EXPERIENCE_MARKER,
    )
    from aiw_api.social.assets import render_xhs_info_card

    _, s, _ = ctx
    # 1. Parse Exa MCP output cleanly
    exa_sample = (
        "Title: 城巴机场快线 A 线攻略\n"
        "URL: https://www.citybus.com.hk/routes\n"
        "Highlights: 香港国际机场一号客运大楼外地面运输中心乘坐城巴A线直达港九新界各区。\n"
    )
    parsed = soc_research._parse_exa_blocks(exa_sample)
    assert len(parsed) == 1 and "地面运输中心" in parsed[0]["snippet"]

    # 2. Compose triggers depth gate + critic audit and rewrites shallow/flawed XHS draft into rich 5-slide guide
    shallow = {
        "title": "海口飞香港清单",
        "text": "海口直飞香港1小时，周五下午飞周日回能办完大部分事，记得带港澳通行证。\n#琼港双城",
        "script": "【第1页·封面】\n标题：海口飞香港\n【第2页】\n小标题：准备\n- 带证件\n- 提前2小时到机场",
    }
    rich_body = (
        "常年往返海南和香港，很多人搜“保姆级攻略”却只看到“带好证件”这种口号，真正落地最容易踩坑的是路线选择、机场接驳位置、住宿性价比和办事时间。\n\n"
        "一、海口赴港两条路线怎么选\n"
        "1）海口美兰直飞香港：飞行约1小时10分，省去陆路口岸排队，适合赶工作日办事或带长辈同行；\n"
        "2）海口飞深圳宝安+口岸过关：旺季直飞机票贵时，先飞深圳再从深圳湾口岸坐跨境大巴或经福田口岸坐港铁东铁线过关，票价灵活、班次极密，适合时间充裕想控预算的行程。\n\n"
        "二、落地香港国际机场怎么进市区（具体上车点）\n"
        "1）赶时间选机场快线：取完行李出接机大堂正前方直走即可看到机场快线站台，约24分钟直达香港站，途中不堵车，适合落地直奔中环办事；\n"
        "2）不赶时间省预算选城巴/龙运A线机场巴士：出接机大堂向右沿「巴士/地面运输中心」指示牌步行约3分钟到达巴士总站，A21/A11/A31等直达油尖旺、港岛或荃湾，票价不到快线一半且可沿途看青马大桥。\n\n"
        "三、性价比住宿推荐（实测房间大、交通顺）\n"
        "如果不想花高价挤尖沙咀或中环的小房间，优先看荃湾区的如心酒店（Nina Hotel Tsuen Wan West）或悦来酒店（熊猫酒店）：房型明显宽敞、价格实惠，楼下周边吃饭购物齐全，去机场坐A31巴士直达，去中环坐荃湾线地铁也很方便。\n\n"
        "四、最重要避坑：办事必须排工作日！\n"
        "香港绝大多数银行网点、私立专科诊所和公共机构周六下午及周日休业，绝不能周五晚到周日走指望办完事。建议周四晚飞周五全天办事，或周日晚飞周一办事，周末只留给逛展看海。\n\n"
        "你平时往返琼港更习惯直飞还是经深圳过关？评论区聊聊。\n"
        "#琼港双城 #海口飞香港 #香港出行攻略 #香港住宿推荐 #双城生活"
    )
    rich_script = (
        "【第1页·封面】\n标题：海口往返香港保姆级清单\n副标题：直飞vs深圳过关·接驳点位·性价比住宿\n画面：香港国际机场与青马大桥日落实景\n"
        "【第2页】\n小标题：赴港双路线怎么选\n"
        "- 海口直飞香港：美兰直飞约1小时10分，省去陆路口岸换乘排队，适合工作日高效办事或带家人同行。\n"
        "- 飞深圳转口岸：直飞高价时段先飞深圳宝安，经深圳湾跨境巴或福田口岸港铁过关，班次多更省预算。\n"
        "- 购票避坑策略：往返拆开比价，去程看工作日早班，回程避开周日晚高峰价格和候机体验更好。\n"
        "【第3页】\n小标题：机场快线与巴士具体位置\n"
        "- 机场快线站台：出接机大堂正前方直走即达无需出楼，约24分钟直达香港站，赶中环会议首选。\n"
        "- 机场巴士A线：出接机大堂右转按地面运输中心指示牌步行3分钟，A21/A11/A31直达各区票价省一半。\n"
        "- 落地支付准备：iPhone钱包直接开通手机八达通即可刷地铁巴士，再备少量港币现金应付老字号。\n"
        "【第4页】\n小标题：高性价比住宿选区\n"
        "- 荃湾如心酒店：双塔高层房型宽敞视野好，步行接驳荃湾西地铁站，相比港岛同价位空间优势明显。\n"
        "- 荃湾悦来熊猫酒店：经典老牌性价比之选，房间大且机场A31巴士方便，楼下配套成熟适合家庭住。\n"
        "- 选房核心原则：办事选地铁沿线直达中环即可，不必死磕尖沙咀或铜锣湾高价袖珍房。\n"
        "【第5页】\n小标题：办事时间避坑铁律\n"
        "- 工作日才能办事：香港银行、私立专科和政务机构周六下午及周日多休业，切勿周末往返指望办事。\n"
        "- 黄金两日节奏：建议周四晚飞周五全天办正事，或周日晚飞周一办事，周末只留给逛展和休整。\n"
        "- 过关小白条保留：入境打印的小白条务必收好，香港银行开户及部分酒店入住登记都需要现场核验。\n"
    )
    rich = {"title": "海口往返香港保姆级攻略", "text": rich_body, "script": rich_script}
    assert _local_depth_issues("xhs", shallow)
    assert not _local_depth_issues("xhs", rich)
    slides = parse_xhs_slides(rich_script, rich["title"], rich_body)
    assert len(slides) == 5
    card_jpg = render_xhs_info_card(2, 5, slides[1]["title"], slides[1]["bullets"], "Joe的琼港双城记")
    assert card_jpg[:2] == b"\xff\xd8" and len(card_jpg) > 10000

    seq = [
        json.dumps(shallow, ensure_ascii=False),
        json.dumps({"ok": False, "issues": ["周末银行不开门不能写周五飞周日回办事", "缺少具体乘车位置和住宿推荐"]}, ensure_ascii=False),
        json.dumps(rich, ensure_ascii=False),
    ]
    llm_calls = []

    class FakeLlm:
        async def complete(self, system, prompt, max_tokens=2000):
            llm_calls.append((system[:40], max_tokens))
            return seq.pop(0)

    a = s.configure(Account(name="Joe的琼港双城记", platform="xhs", identity="joe_xhs", mode="assist",
                            publish=True, machine="", knowledge="基础背景：常年往返海南香港。"))
    out = await compose(lambda _: FakeLlm(), a, "海口往返香港保姆级清单", "", web_context="机场快线接机大堂直走；A31到荃湾")
    assert len(llm_calls) == 3  # initial -> critic -> rewrite
    assert len(out["text"]) >= 500 and "工作日" in out["text"]

    # 3. Published-post automatic experience harvest updates knowledge without bumping version & deduplicates
    j = s.create(a, {**out, "assets": []})
    s.s._x("UPDATE social_jobs SET status='published' WHERE id=?", (j["id"],))
    ver_before = s.account(a["id"])["version"]

    class ExtractLlm:
        async def complete(self, system, prompt, max_tokens=700):
            return json.dumps({
                "experiences": [
                    "海口赴港可按预算选美兰直飞或飞深圳宝安转深圳湾/福田口岸过关",
                    "香港机场赶时间在接机大堂正前方坐机场快线，不赶时间去地面运输中心坐A线巴士",
                    "香港住宿性价比推荐荃湾如心酒店或悦来熊猫酒店，房间大且A31巴士直达",
                    "香港银行与多数机构周末休业，办事行程必须安排在周一至周五工作日",
                ]
            }, ensure_ascii=False)

    s.llm = lambda _: ExtractLlm()
    learned = await s.harvest_published_experience(j["id"])
    assert len(learned) == 4
    a_after = s.account(a["id"])
    assert a_after["version"] == ver_before  # fence preserved!
    assert EXPERIENCE_MARKER in a_after["knowledge"]
    assert "如心酒店" in a_after["knowledge"]
    assert "工作日" in a_after["knowledge"]
    # Second call is idempotent (receipt.experience_learned already True)
    assert await s.harvest_published_experience(j["id"]) == []
    # Dedup helper ignores duplicates & compliance-flagged lines
    merged_again = merge_experience_into_knowledge(a_after["knowledge"], ["香港住宿性价比推荐荃湾如心酒店或悦来熊猫酒店，房间大且A31巴士直达", "加微信私信领资料"])
    assert merged_again == a_after["knowledge"]
