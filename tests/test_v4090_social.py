"""Isolated social operations tests. No platform, device, model or notification traffic."""
import asyncio
import io
import os
import time
from urllib.parse import parse_qs, urlparse
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from PIL import Image

os.environ["AIW_NO_AUTOAPP"] = "1"
from aiw_api.main import build_app
from aiw_api.config import Settings
from aiw_api.social.content import Account, Draft
from aiw_api.social.routes import Revision
from aiw_api.social import ledger


@pytest_asyncio.fixture
async def ctx(tmp_path):
    settings = Settings(api_token="k", agent_token="a", db_path=str(tmp_path / "db"),
                        artifacts_dir=str(tmp_path / "art"))
    app = build_app(settings)
    svc = app.state.social
    svc.notifier = None

    async def offline(*args, **kwargs):
        pytest.fail("unexpected platform call")
    svc.channels.http = offline
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test/api/social/",
                                 headers={"Authorization": "Bearer k"}) as c:
        yield svc, c
    await svc.close()


pytestmark = pytest.mark.asyncio


def account(s, platform="wechat", **options):
    cfg = dict(name="频道 A", platform=platform, identity="acct", mode="assist",
               publish=True, reply=True, read_comments=True, knowledge="怎么保存 => 点击右上角")
    return s.configure(Account(**{**cfg, **options}))


def approve(s, *jobs):
    s.decide([Revision(id=j["id"], revision=j["revision"]) for j in jobs], "approve")


def jpg():
    b = io.BytesIO()
    Image.new("RGB", (32, 32)).save(b, "PNG")
    return b.getvalue()


async def test_console_and_revision_fences(ctx):
    s, c = ctx
    assert (await c.get("https://test/api/social", headers={"Authorization": "Bearer invalid"})).status_code == 401
    cfg = dict(name="写作", platform="wechat", identity="abc", mode="assist", publish=True)
    assert (await c.post("accounts", json={**cfg, "slot": "24:00"})).status_code == 422
    a = (await c.post("accounts", json=cfg)).raise_for_status().json()
    assert (await c.post("accounts", json=cfg)).status_code == 409
    asset = (await c.post("assets", content=jpg())).raise_for_status().json()["asset"]
    assert (await c.get("assets/"+asset)).content.startswith(b"\xff\xd8")
    payload = {"account": a["id"], "content": {"title": "A", "text": "hello", "assets": [asset]}}
    j = (await c.post("jobs", json=payload)).raise_for_status().json()
    assert (await c.post("jobs", json=payload)).status_code == 409
    batch = {"items": [{"id": j["id"], "revision": 1}], "action": "approve"}
    assert (await c.post("batch", json=batch)).is_success
    edit = await c.put("jobs/"+j["id"]+"?revision=2", json={"title": "新内容", "text": "hello"})
    assert edit.json()["status"] == "pending"
    assert (await c.post("batch", json=batch)).status_code == 409
    j2 = s.create(a, {"title": "B", "text": "a"})
    with pytest.raises(ValueError):
        approve(s, j2, j)
    assert s.job(j2["id"])["status"] == "pending"
    approve(s, j2)
    assert (await c.put("accounts/"+a["id"]+"?version=1", json={**cfg, "paused": True})).is_success
    assert not await s.execute(j2["id"])
    d = (await c.get("https://test/api/social")).raise_for_status().json()
    assert len(d["jobs"]) == 2 and all(x["status"] == "pending" for x in d["jobs"])


async def test_wx_pipeline_metrics_and_sync(ctx):
    s, c = ctx
    a = account(s, mode="semi")
    (await c.post("accounts/"+a["id"]+"/bind", json={"client": "acct", "secret": "hidden-abc"})).raise_for_status()
    calls = []

    async def wx(url, **kw):
        p = url.split("cgi-bin/")[1]
        calls.append(p)
        if p == "draft/add":
            assert "&lt;script&gt;" in kw["json"]["articles"][0]["content"]
        if p == "comment/reply/add":
            assert kw["json"] == dict(user_comment_id=0, msg_data_id=112, index=0, content="点击右上角")
        return {"stable_token": dict(access_token="hidden-xyz", expires_in=600),
                "material/add_material": {"media_id": "cover"}, "draft/add": {"media_id": "article"},
                "freepublish/submit": {"publish_id": 10, "msg_data_id": 112},
                "freepublish/get": {"article_id": "a", "publish_status": 0},
                "comment/list": {"comment": [{"user_comment_id": 0, "content": "怎么保存？"},
                                              {"user_comment_id": 2, "content": "投诉，退款"}]},
                "comment/reply/add": {"errcode": 0}}[p]
    s.channels.http = wx
    content = {"title": "本周", "text": "## 进展\n<script>", "assets": [s.lib.save(jpg())]}
    j, draft = s.create(a, content), s.create(a, content, "draft")
    approve(s, draft, j)
    await s.execute(draft["id"])
    assert s.job(draft["id"])["status"] == "stored" and "freepublish/submit" not in calls
    assert sum(await asyncio.gather(s.execute(j["id"]), s.execute(j["id"]))) == 1
    assert s.job(j["id"])["status"] == "reviewing"
    assert s.report(a, time.time())["week"] == 0
    await s.check(j["id"])
    assert s.job(j["id"])["status"] == "published"
    w = s.s._x("SELECT * FROM social_watches")[0]
    assert await s.sync(w["id"]) == 2 and await s.sync(w["id"]) == 0
    replies = [x for x in s.jobs(a["id"]) if x["kind"] == "reply"]
    assert len(replies) == 1 and replies[0]["automatic"]
    await s.execute(replies[0]["id"])
    assert {x["status"] for x in s.comments(a["id"])} == {"answered", "open"}
    assert (await c.put("jobs/"+j["id"]+"/metrics", json={"views": 17})).is_success
    res = (await c.get("https://test/api/social")).raise_for_status()
    assert "hidden-" not in res.text and res.json()["report"]["metrics"] == {"views": 17}
    assert calls.count("freepublish/submit") == 1 and calls.count("comment/reply/add") == 1


async def test_douyin_separate_authorization_and_verification(ctx):
    s, c = ctx
    a = account(s, "douyin")
    s.channels.connect(a, "client", "secret")

    async def dy(url, **kw):
        if "oauth" in url:
            code = kw["data"]["code"]
            return {"data": {"access_token": code, "open_id": "acct", "expires_in": 7200, "scope": code}}
        if "video/query" in url:
            assert kw["headers"]["access-token"] == "ma.video.bind"
            return {"data": {"extra": {"error_code": 0}, "data": {"list": [
                {"item_id": "it", "create_time": 1, "share_url": "https://example.org/video",
                 "statistics": {"play_count": 40, "digg_count": 3}}]}}}
        if "comment" in url:
            assert kw["headers"]["access-token"] == "ma.item.comment"
            return {"data": {"extra": {"error_code": 0}, "data": {"list": [{"comment_id": "xyz"}]}}}
        assert kw["headers"]["access-token"] == "video.create.bind"
        return {"data": {"video_id": "v", "item_id": "it"}}
    s.channels.http = dy
    resp = await c.post("accounts/"+a["id"]+"/authorize")
    args = parse_qs(urlparse(resp.raise_for_status().json()["url"]).query)
    params = {"code": "video.create.bind", "state": args["state"][0]}
    (await c.get("oauth/callback", params=params)).raise_for_status()
    assert (await c.get("oauth/callback", params=params)).status_code == 400
    for scope in ["ma.item.comment", "ma.video.bind"]:
        (await c.post("accounts/"+a["id"]+"/mini-grant", json={"code": scope, "scope": scope})).raise_for_status()
    assert await s.channels.comments(a, "it", 0, 0) == ([{"comment_id": "xyz"}], 0)
    clip = s.lib.save(b"\0\0\0\0ftypisommoovmdatvide", True)
    j = s.create(a, {"title": "预告", "text": "短片", "assets": [clip]})
    approve(s, j)
    await s.execute(j["id"])
    current = s.job(j["id"])
    assert current["status"] == "reviewing" and current["receipt"]["item_id"] == "it"
    await s.check(j["id"])
    assert s.job(j["id"])["status"] == "published"
    await s.daily(a["id"], "report", time.time())
    assert s.report(a, time.time())["metrics"] == {"views": 40, "likes": 3}
    assert s.s._x("SELECT post FROM social_watches")[0]["post"] == "it"


async def test_imported_comments_and_changed_targets(ctx):
    s, c = ctx
    a = account(s, mode="auto")
    b = account(s, identity="other")
    rows = [{"comment_id": "a", "content": "怎么保存"}]
    assert s.ingest(a, "3", 0, rows) == 1 and not s.jobs(a["id"])
    assert not s.comments(b["id"])
    j = s.reply(s.comments(a["id"])[0]["id"], "建议")
    approve(s, j)
    await s.execute(j["id"])
    assert s.job(j["id"])["status"] == "manual"
    assert s.ingest(a, "4", 0, rows, True) == 1
    pending = s.jobs(a["id"])[0]
    assert pending["automatic"]
    s.ingest(a, "4", 0, [{"comment_id": "a", "content": "多少钱？"}], True)
    assert not await s.execute(pending["id"])
    assert s.comments(a["id"])[0]["category"] == "需人工"


async def test_daily_generation_distribution_and_recovery(ctx):
    s, c = ctx
    a = account(s, mode="auto", topics="笔记\n写作", generate=True, assets=[s.lib.save(jpg())])
    b = account(s, "xhs")
    class Model:
        async def complete(self, *args):
            return '{"title":"标题","text":"正文","script":"第一幕"}'
    s.llm = lambda role: Model()
    now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=9).timestamp()
    await asyncio.gather(s.daily(a["id"], "plan", now), s.daily(a["id"], "plan", now))
    j, = s.jobs(a["id"])
    assert j["status"] == "scheduled" and j["automatic"]
    assert s.report(a, now)["ranking"][0]["topic"] == "写作"
    assert not await s.execute(j["id"], now)
    assert s.claim(j["id"], j["due"])
    await s.tick(j["due"] + 1201)
    assert s.job(j["id"])["status"] == "uncertain" and not await s.execute(j["id"])
    r = await c.post("generate", json={"accounts": [a["id"], b["id"]], "topic": "笔记"})
    assert "error" in r.json()["results"][0] and s.jobs(b["id"])[0]["status"] == "pending"


async def test_timeout_and_caps(ctx):
    s, _ = ctx
    a = account(s)
    async def timeout(*args):
        raise TimeoutError
    s.channels.dispatch = timeout
    j, other = [s.create(a, dict(title=t, text="正文")) for t in "AB"]
    approve(s, j, other)
    await s.execute(j["id"])
    assert s.job(j["id"])["status"] == "uncertain"
    assert not await s.execute(j["id"]) and not await s.execute(other["id"])
    with pytest.raises(ValueError):
        s.edit(j["id"], s.job(j["id"])["revision"], Draft(title="换", text="稿"))


async def test_xhs_parent_and_identity(ctx):
    d = dict(kind="reply", owner_id="owner", parent_id="a", target_url="https://www.xiaohongshu.com/explore/1", text="回复")
    snap = dict(url=d["target_url"], author="owner", owner="owner", replying="a", comments=["a"])
    assert ledger.target(d, snap)
    assert not ledger.target(d, {**snap, "author": "other"})
    assert not ledger.target(d, {**snap, "replying": "b"})
    assert not ledger.verified(d, {**snap, "mine": [{"text": "回复", "parent": "b"}]})
    assert ledger.verified(d, {**snap, "mine": [{"text": "回复", "parent": "a"}]})



async def test_xhs_social_handoff_lease_and_manual_receipt(ctx, monkeypatch):
    from aiw_api import xhs, uploads
    from types import SimpleNamespace
    s, c = ctx
    s.s.upsert_machine(dict(id="me", name="电脑", provider="local", provider_vm_id="", agent_endpoint=""))
    a = account(s, "xhs", machine="me")
    j = s.create(a, {"title": "笔记", "text": "整理我的工作台", "assets": [s.lib.save(jpg())]})
    approve(s, j)
    prompts = []
    async def probe(comp, sub="state", extra="", timeout=20):
        if sub == "wf_upload":
            return {"ok": True, "phase": "upload", "steps": ["preflight:ok", "upload:1 file(s)"]}
        if sub == "wf_fill":
            return {"ok": True, "phase": "fill", "steps": ["preflight:ok", "upload:1 file(s)", "title:ok", "body+tags:0"], "tags_mounted": []}
        if sub == "wf_submit":
            return {"ok": True, "submitted": True, "verified": False, "status": "reviewing", "steps": ["preflight:ok", "submit:发布", "verify:pending"]}
        return dict(url="https://www.xiaohongshu.com/explore", owner="acct")
    async def push(comp, path, dest):
        assert dest.startswith("uploads/social-")
    async def submit(prompt, machine, **args):
        assert machine == "me" and args["source"] == "xhs"
        prompts.append(prompt)
        return {"task": {"id": "t"}}
    monkeypatch.setattr(xhs, "probe", probe)
    monkeypatch.setattr(uploads, "push_to_vm", push)
    sessions = SimpleNamespace(busy_session=lambda m: None, computer=lambda m: object(), submit=submit)
    s.channels.sessions = sessions
    assert await s.execute(j["id"])
    out = s.job(j["id"])
    assert out["status"] == "reviewing", out["note"]
    assert out["receipt"]["mode"] == "workflow"
    assert prompts == []  # Deterministic CDP workflow does not spawn an LLM browser task

    # Verify ledger lease + manual resolve still work cleanly for XHS comment reply handoffs
    s.s.update("social_jobs", j["id"], status="uncertain")
    u = s.job(j["id"])
    assert u["status"] == "uncertain" and not await s.execute(j["id"])
    resolve = {"published": True, "evidence": "创作者中心已核实笔记", "revision": u["revision"]}
    url = "jobs/"+j["id"]+"/resolve"
    assert (await c.post(url, json=resolve)).raise_for_status().json()["status"] == "published"
    assert (await c.post(url, json=resolve)).status_code == 409


async def test_campaign_three_independent_versions(ctx):
    s, c = ctx
    aa = [account(s, platform=p) for p in ("wechat", "xhs", "douyin")]
    class Writer:
        async def complete(self, system, prompt, limit):
            assert "记录" in prompt
            return '{"title":"我的日常","text":"今天的工作记录","script":"镜头一"}'
    s.llm = lambda mode: Writer()
    body = {"accounts": [a["id"] for a in aa], "topic": "记录", "due": time.time()+3600}
    res = (await c.post("generate", json=body)).raise_for_status().json()
    jobs = [s.job(x["id"]) for x in res["results"]]
    comparison = (await c.get("campaigns/"+res["campaign"])).raise_for_status().json()
    assert {j["id"] for j in comparison["jobs"]} == {j["id"] for j in jobs}
    assert len(jobs) == 3 and {j["campaign"] for j in jobs} == {res["campaign"]}
    approve(s, *jobs)
    s.edit(jobs[0]["id"], 2, Draft(title="新标题", text="另一天"))
    assert [s.job(j["id"])["status"] for j in jobs] == ["pending", "scheduled", "scheduled"]


async def test_pause_during_wx_upload_and_stale_approval(ctx):
    s, c = ctx
    a = account(s)
    s.channels.connect(a, "acct", "secret")
    j = s.create(a, {"title": "短讯", "text": "今天", "assets": [s.lib.save(jpg())]})
    j2 = s.create(a, {"title": "明日", "text": "明天"})
    approve(s, j)
    async def wx(url, **kwargs):
        if url.endswith("stable_token"):
            return dict(access_token="token", expires_in=7200)
        if url.endswith("add_material"):
            config = {k: v for k, v in a.items() if k in Account.model_fields}
            config["paused"] = True
            s.configure(Account(**config), a["id"], a["version"])
            return {"media_id": "cover"}
        pytest.fail("must not continue to submit once paused")
    s.channels.http = wx
    await s.execute(j["id"])
    assert s.job(j["id"])["status"] == "manual"
    with pytest.raises(ValueError, match="列表已变化"):
        approve(s, j2)


async def test_missed_slot_and_bad_material(ctx):
    s, c = ctx
    a = account(s, mode="auto")
    assert (await c.post("assets?video=true", content=b"not a video")).status_code == 409
    j = s.create(a, {"title": "早报", "text": "今天", "due": time.time()-7*3600})
    approve(s, j)
    assert not await s.execute(j["id"]) and s.job(j["id"])["status"] == "pending"
    k = s.lib.save(jpg())
    urgent = s.create(a, {"title": "费用", "text": "退款", "assets": [k]}, auto=True)
    assert not urgent["automatic"]
    s.lib.path(k).write_bytes(b"replacement")
    with pytest.raises(ValueError, match="素材已变化"):
        s.lib.check([k], verify=True)

