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


async def test_daily_plan_waits_for_slot_and_city_scope_guard(ctx):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from aiw_api.social.content import _local_depth_issues
    s, _c = ctx
    a = account(s, platform="xhs", mode="assist", generate=True, slot="18:00", tz="Asia/Shanghai")
    tz = ZoneInfo("Asia/Shanghai")
    # 00:01 and 17:59 must NOT trigger daily plan generation
    t_midnight = datetime(2026, 12, 28, 0, 1, 0, tzinfo=tz).timestamp()
    t_before = datetime(2026, 12, 28, 17, 59, 0, tzinfo=tz).timestamp()
    t_at_slot = datetime(2026, 12, 28, 18, 0, 5, tzinfo=tz).timestamp()
    spawned = []
    s.spawn = lambda k, fn, *args: spawned.append(k)
    s.last = 0
    await s.tick(t_midnight)
    s.last = 0
    await s.tick(t_before)
    assert not any(k.startswith("plan:") for k in spawned), spawned
    s.last = 0
    await s.tick(t_at_slot)
    assert ("plan:" + a["id"]) in spawned

    # General HK topic must flag hardcoded "回海口", while Haikou-specific topic allows it
    sample = {"title": "香港办卡清单", "text": "晚班机21:00回海口 " + "实操细节" * 160 + " #香港办卡 #香港银行卡 #香港出行 #港卡攻略", "script": ""}
    iss_gen = _local_depth_issues("xhs", sample, topic="第一次去香港办银行卡避坑清单")
    assert any("回海口" in x for x in iss_gen)
    iss_hk = _local_depth_issues("xhs", sample, topic="海口飞香港1小时往返攻略")
    assert not any("回海口" in x for x in iss_hk)


async def test_weekly_review_closed_loop_updates_creation_and_xhs_nurture(ctx, monkeypatch):
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from aiw_api import xhs
    from aiw_api.social import service as soc_service
    s, c = ctx
    s.s.upsert_machine(dict(id="me", name="me", provider="local", provider_vm_id="", agent_endpoint=""))
    a = account(s, platform="xhs", mode="assist", generate=True, slot="18:00", tz="Asia/Shanghai", machine="me")

    async def fake_research(*args, **kwargs):
        return {"summary": "本周小红书热议：2026香港储蓄险分红实现率公布、香港银行低额结存费调整", "queries": ["q"], "sources": []}

    class ReviewLLM:
        async def complete(self, system, prompt, limit):
            return json.dumps({
                "headline": "实操清单类收藏率高，下周聚焦香港储蓄险分红实现率与开户新规",
                "diagnosis": ["海口直飞清单曝光偏低但实操价值高，需强化通用痛点标题"],
                "hot_trends": ["2026香港储蓄险分红实现率", "汇丰One低额结存费避坑"],
                "next_week_topics": ["2026香港储蓄险分红实现率怎么看", "香港银行卡免管理费最新攻略"],
                "creation_adjustments": ["标题优先用具体数字+结果承诺", "正文强化香港与内地对比表格"],
                "nurture_keywords": ["港险分红实现率", "香港储蓄险", "香港开户", "AI编程"],
                "nurture_focus": "本周重点在港险分红实现率、香港开户最新政策的高赞新帖下用长期主义视角专业互动",
                "knowledge_additions": ["香港分红实现率在哪查 => 各家香港保司官网每年会公开历史分红实现率报告"],
            }, ensure_ascii=False)

    monkeypatch.setattr(soc_service, "research_topic", fake_research)
    s.llm = lambda mode: ReviewLLM()
    s.channels.xhs_browser_metrics = lambda acc: asyncio.sleep(0, result=[])

    res = (await c.post(f"accounts/{a['id']}/review", json={"auto_apply": True})).raise_for_status().json()
    assert res["applied"]["creation_updated"] is True
    assert res["applied"]["nurture_updated"] is True
    assert "2026香港储蓄险分红实现率怎么看" in res["applied"]["topics_added"]
    # Strategy brief persisted for compose()
    brief = s.s.kv_get(f"social_strategy_brief:{a['id']}")
    assert "标题优先用具体数字" in brief
    # XHS nurture focus + hot keywords updated, AND off-topic "AI编程" filtered out!
    xs = xhs.settings(s.s)
    assert "港险分红实现率" in xs["keywords"]
    assert "AI编程" not in xs["keywords"]
    assert "分红实现率" in xs["nurture_focus"]
    # Weekly schedule check: Monday 22:00 must NOT trigger weekly report; Sunday 21:05 MUST trigger it
    tz = ZoneInfo("Asia/Shanghai")
    spawned = []
    s.spawn = lambda k, fn, *args: spawned.append(k)
    s.last = 0
    await s.tick(datetime(2026, 12, 28, 22, 5, 0, tzinfo=tz).timestamp())   # Monday
    assert not any(k.startswith("report:") for k in spawned)
    s.last = 0
    await s.tick(datetime(2026, 12, 27, 21, 5, 0, tzinfo=tz).timestamp())   # Sunday 21:05
    assert ("report:" + a["id"]) in spawned


async def test_xhs_viral_radar_multi_format_and_instant_restyle(ctx, monkeypatch):
    import json
    from aiw_api.social import assets as soc_assets, service as soc_service, viral as soc_viral

    # 1. Verify all 6 distinct XHS visual themes render valid 1080x1440 JPEGs
    for st in soc_viral.VALID_STYLES:
        b1 = soc_assets.render_xhs_text_cover("为什么香港银行卡总被拒", "5个真实踩坑细节", ["地址证明：必须是住宅账单"], "Joe的琼港双城记", 4, style=st)
        b2 = soc_assets.render_xhs_cover_image(b"", "中环午后实拍", "周三·香港", "Joe的琼港双城记", 3, style=st, minimal=(st == "film_diary"))
        b3 = soc_assets.render_xhs_info_card(2, 4, "核心避坑清单", ["网点选择：优先荃湾或旺角分行，比中环好约得多"], "Joe的琼港双城记", style=st)
        assert b1[:2] == b"\xff\xd8" and b2[:2] == b"\xff\xd8" and b3[:2] == b"\xff\xd8"

    # 2. Verify format rotation never repeats last format and throttles short_video
    f1 = soc_viral.pick_xhs_format("auto", topic="香港银行卡开户避坑", recent_formats=["carousel_guide"], has_video_studio=True)
    assert f1 != "carousel_guide" and f1 != "short_video"
    f_no_vid = soc_viral.pick_xhs_format("auto", topic="为什么香港开户总被拒", recent_formats=["text_card", "photo_story", "short_video", "diary_note"], has_video_studio=True)
    assert f_no_vid != "short_video"

    # 3. End-to-end viral scan -> remix text_card -> 1s 0-credit restyle to obsidian_gold
    s, c = ctx
    s.s.upsert_machine(dict(id="me", name="me", provider="local", provider_vm_id="", agent_endpoint=""))
    a = account(s, platform="xhs", mode="assist", render=True, machine="me")

    async def fake_scrape(*args, **kwargs):
        return ([{
            "title": "在香港体检一次才明白，为什么大家愿意多跑一趟",
            "author": "港漂大表姐",
            "url": "https://www.xiaohongshu.com/explore/abc123",
            "likes": 2480,
            "collects": 1320,
            "comments_count": 96,
            "media_type": "image",
            "image_count": 4,
            "description": "纯文字备忘录把预约流程和隐形避坑讲透了…",
            "top_comments": ["请问怎么预约最省心？"],
        }], "已抓取模拟高赞热帖 1 篇")

    async def fake_research(*args, **kwargs):
        return {"summary": "香港私立医院体检需工作日提前预约", "queries": ["q"], "sources": []}

    class MultiLLM:
        async def complete(self, system, prompt, limit):
            if "爆款内容拆解师" in system:
                return json.dumps({"blueprints": [{
                    "ref_title": "在香港体检一次才明白，为什么大家愿意多跑一趟",
                    "ref_author": "港漂大表姐",
                    "likes": 2480,
                    "collects": 1320,
                    "format": "text_card",
                    "visual_style": "apple_memo",
                    "why_viral": "纯苹果备忘录大字报真实感极强，直接对比体验差异引发高收藏",
                    "hook_formula": "反差体验 + 真实细节数字",
                    "layout_structure": "首图备忘录金句封面 + 3张对比清单卡",
                    "tone_rhythm": "克制说人话，结尾问读者卡在哪步",
                    "adaptation_guide": "用苹果备忘录大字报拆解香港私立医院预约动线与避坑",
                    "suggested_topic": "带父母去香港私立医院体检：预约与当天动线实测",
                }]}, ensure_ascii=False)
            if "事实核查员" in system:
                return json.dumps({"ok": True, "issues": []})
            body = (
                "很多人第一次带父母去香港私立医院体检，最怕流程不透明、现场排队两小时也不知道找谁。"
                "我陪家人实地走过两次，把提前预约、工作日时间窗口、报告解读和当天交通动线整理成这份纯干货备忘录，照着走基本不踩坑。\n\n"
                "第一，预约一定要排周一到周五工作日，提前两周在官网或官方电话确认项目清单和空腹要求，周六下午和周日多数诊室不接综合体检。\n"
                "第二，当天动线建议早上九点前到达，空腹抽血和影像检查连着做，中午在附近清淡简餐，下午再听医生一对一解读指标，不要把行程塞太满。\n"
                "第三，资料准备带上过往两年的体检报告对照，医生能直接看出变化趋势，避免重复检查花冤枉钱；同时预留弹性返程时间，不要卡死最后一班返程航班或高铁。\n"
                "第四，沟通时重点问清楚哪些项目当场出结果、哪些需要几天后发电子报告，以及后续复查怎么衔接。\n\n"
                "你准备带家人去香港体检时，最担心哪一步流程？\n"
                "#香港体检 #香港私立医院 #家庭健康规划 #双城生活"
            )
            script = (
                "【第1页·大字封面】\n标题：带父母去香港体检：这4步别踩坑\n副标题：工作日预约+当天动线实测备忘录\n\n"
                "【第2页】\n小标题：提前两周预约要点\n"
                "- 工作日安排：务必选周一至周五上午，避开周末休诊与排队高峰\n"
                "- 带旧报告对照：携带近两年内地体检报告，方便医生横向对比趋势\n\n"
                "【第3页】\n小标题：当天动线与报告衔接\n"
                "- 上午空腹集中做：抽血与影像排在上午，下午从容听医生逐项解读\n"
                "- 留足返程缓冲：别卡最后一班返程航班或高铁，预留2小时机动时间"
            )
            return json.dumps({"title": "带父母去香港体检：4步避坑备忘录", "text": body, "script": script}, ensure_ascii=False)

    monkeypatch.setattr(soc_viral, "_scrape_live_xhs_top_notes", fake_scrape)
    monkeypatch.setattr(soc_service, "research_topic", fake_research)
    s.llm = lambda mode: MultiLLM()

    scan = (await c.post(f"accounts/{a['id']}/viral-scan", json={"keyword": "香港体检"})).raise_for_status().json()
    assert len(scan["added"]) == 1
    vid = scan["added"][0]["id"]
    assert scan["added"][0]["format"] == "text_card"
    assert scan["added"][0]["visual_style"] == "apple_memo"

    gen = (await c.post("generate", json={
        "accounts": [a["id"]],
        "topic": "带父母去香港私立医院体检：预约与当天动线实测",
        "viral_id": vid,
        "xhs_format": "auto",
        "xhs_style": "auto",
    })).raise_for_status().json()
    jid = gen["results"][0]["id"]
    j = s.job(jid)
    assert j["receipt"]["xhs_format"] == "text_card"
    assert j["receipt"]["xhs_visual_style"] == "apple_memo"
    assert j["receipt"]["viral_ref"]["id"] == vid
    assert len(j["assets"]) == 3 and all(k.endswith(".jpg") for k in j["assets"])

    # Instant 0-credit restyle to obsidian_gold
    restyled = (await c.post(f"jobs/{jid}/restyle", json={"style": "obsidian_gold", "cover_title": "香港体检4步避坑"})).raise_for_status().json()
    assert restyled["receipt"]["xhs_visual_style"] == "obsidian_gold"
    assert restyled["receipt"]["xhs_cover_title"] == "香港体检4步避坑"
    assert restyled["assets"] != j["assets"]

    # Edit images: delete last slide & reorder cover via PUT /jobs/{jid}/assets
    edited = (await c.put(f"jobs/{jid}/assets", json={"assets": [restyled["assets"][1], restyled["assets"][0]]})).raise_for_status().json()
    assert len(edited["assets"]) == 2
    assert edited["assets"][0] == restyled["assets"][1]
    assert edited["receipt"]["slide_count"] == 2


