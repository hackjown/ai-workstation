"""Fixed-host publishing adapters. A write timeout is ambiguous and never retried."""
import asyncio
import time
from collections import defaultdict

import httpx

from .content import article

WX = "https://api.weixin.qq.com/cgi-bin/"
DY = "https://open.douyin.com/"
COMMENTS = "ma.item.comment"
VIDEO_DATA = "ma.video.bind"


def is_douyin_browser(a):
    return a.get("platform") == "douyin" and bool(a.get("machine"))


class Manual(Exception):
    """No outbound submission took place."""


class Rejected(Exception):
    """Provider returned an explicit rejection."""


class Unknown(Exception):
    """Missing or ambiguous receipt."""


async def request(url, *, method="POST", **kwargs):
    # Use the transport directly. Client info logs would include WeChat's query credentials.
    req = httpx.Request(method, url, **kwargs)
    req.extensions["timeout"] = httpx.Timeout(100, connect=12).as_dict()
    async with httpx.AsyncHTTPTransport() as transport:
        resp = await transport.handle_async_request(req)
        try:
            await resp.aread()
            if not resp.is_success:
                raise Unknown("平台 HTTP 请求未正常完成")
            return resp.json()
        finally:
            await resp.aclose()


def unpack(res):
    if not isinstance(res, dict):
        raise Unknown("平台回执格式异常")
    data = res.get("data", res)
    for obj in (res, res.get("extra"), data):
        if isinstance(obj, dict):
            for key in ("error_code", "errcode", "err_no", "error"):
                if obj.get(key) not in (None, "", 0, "0"):
                    code = str(obj[key])
                    raise Rejected("平台拒绝请求，错误码 " + (code if code.isdecimal() else "未知"))
    if not isinstance(data, dict):
        raise Unknown("缺少回执")
    # The mini-app API wraps its result in a second data/extra envelope.
    if "extra" in data and "data" in data:
        return unpack(data)
    return data


def required(obj, key):
    if obj.get(key) in ("", None):
        raise Unknown("平台未返回 " + key)
    return str(obj[key])


class Channels:
    def __init__(self, store, box, sessions, library):
        self.store, self.box, self.sessions, self.lib = store, box, sessions, library
        self.locks = defaultdict(asyncio.Lock)
        self.http = request

    def key(self, a, scope=""):
        suffix = {COMMENTS: "_comments", VIDEO_DATA: "_video_data"}.get(scope, "")
        return "oauth_social_" + a["id"] + suffix

    def credentials(self, a, scope=""):
        if a["platform"] != "douyin":
            scope = ""
        return self.box.get_json(self.key(a, scope)) or {}

    def scopes(self, a):
        return {value for scope in ("", COMMENTS, VIDEO_DATA)
                for value in self.credentials(a, scope).get("scopes", "").replace(",", " ").split()}

    def connect(self, a, client, secret):
        if not secret or not client or a["platform"] == "xhs":
            raise ValueError("请填写应用凭据")
        if a["platform"] == "wechat" and client != a["identity"]:
            raise ValueError("AppID 必须匹配账号")
        for scope in (COMMENTS, VIDEO_DATA):
            self.box.put_json(self.key(a, scope), {})
        self.box.put_json(self.key(a), {"client": client, "secret": secret})

    def save_dy(self, a, cred, obj, scope="", exchange=False):
        data = unpack(obj)
        if required(data, "open_id") != a["identity"]:
            raise Manual("授权用户与所选账号的 open_id 不一致")
        if exchange and (scope or "video.create.bind") not in str(data.get("scope") or "").replace(",", " ").split():
            raise Manual("授权未返回所需权限")
        if cred != self.credentials(a, "" if exchange else scope):
            raise Manual("凭据已变化，请重新授权")
        if exchange:
            cred = {k: cred[k] for k in ("client", "secret")}
        cred.update(token=required(data, "access_token"), refresh=data.get("refresh_token") or cred.get("refresh"),
                    scopes=str(data.get("scope") or cred.get("scopes") or ""),
                    expires=time.time() + int(data.get("expires_in", 0)))
        self.box.put_json(self.key(a, scope), cred)

    async def authorize(self, a, code, scope=""):
        async with self.locks[a["id"]]:
            cred = self.credentials(a)
            if not cred:
                raise Manual("尚未绑定应用")
            obj = await self.http(DY + "oauth/access_token/", data={"client_key": cred["client"],
                "client_secret": cred["secret"], "code": code, "grant_type": "authorization_code"})
            self.save_dy(a, cred, obj, scope, exchange=True)

    async def token(self, a, scope=""):
        async with self.locks[a["id"]]:
            c = self.credentials(a, scope)
            if not c:
                raise Manual("请先绑定开发者应用")
            if c.get("token") and c.get("expires", 0) > time.time() + 120:
                return c["token"]
            if a["platform"] == "wechat":
                d = unpack(await self.http(WX + "stable_token", json={"grant_type": "client_credential",
                           "appid": a["identity"], "secret": c["secret"]}))
                if c != self.credentials(a):
                    raise Manual("凭据已变化")
                c.update(token=required(d, "access_token"), expires=time.time() + int(d["expires_in"]))
                self.box.put_json(self.key(a), c)
            else:
                if not c.get("refresh"):
                    raise Manual("请完成抖音 OAuth 授权")
                d = await self.http(DY + "oauth/refresh_token/", data={"client_key": c["client"],
                    "grant_type": "refresh_token", "refresh_token": c["refresh"]})
                self.save_dy(a, c, d, scope)
            return c["token"]

    async def wx(self, token, endpoint, **kwargs):
        params = {"access_token": token, **kwargs.pop("params", {})}
        return unpack(await self.http(WX + endpoint, params=params, **kwargs))

    async def dy(self, a, token, path, **kwargs):
        params = {"open_id": a["identity"], **kwargs.pop("params", {})}
        return unpack(await self.http(DY + path, params=params, headers={"access-token": token}, **kwargs))

    async def dispatch(self, a, job, live, checkpoint):
        p, kind = a["platform"], job["kind"]
        assets = job["assets"]
        await asyncio.to_thread(self.lib.check, assets, True)
        if kind == "reply" and not job["origin"].get("synced"):
            raise Manual("导入的评论仅供人工回复")
        if p == "xhs":
            return await self.xhs(a, job, live, checkpoint)
        if is_douyin_browser(a):
            return await self.douyin_browser(a, job, live, checkpoint)
        token = await self.token(a, COMMENTS if kind == "reply" else "")
        if kind == "reply":
            link = job["origin"]
            live()
            if p == "wechat":
                data = await self.wx(token, "comment/reply/add", json={
                    "msg_data_id": int(link["post"]), "index": link["index"],
                    "user_comment_id": int(link["comment"]), "content": job["text"]})
                if data.get("errcode") != 0:
                    raise Unknown("未确认回复")
            else:
                self.require_scope(a, "ma.item.comment")
                data = await self.dy(a, token, "api/apps/v1/item/reply_comment/", json={
                    "item_id": link["post"], "comment_id": link["comment"], "content": job["text"]})
                if not data.get("comment_id") and data.get("error_code") != 0:
                    raise Unknown("请核实评论回复")
            return "published", {"reply_to": link["comment"], "evidence": "平台接受回复"}
        if p == "wechat":
            if not assets or not all(x.endswith(".jpg") for x in assets):
                raise Manual("公众号需要封面图，第一张用作封面")
            media = job["receipt"].get("media_id")
            if not media:
                live()
                with self.lib.path(assets[0]).open("rb") as f:
                    cover = await self.wx(token, "material/add_material", params={"type": "image"},
                                         files={"media": ("cover.jpg", f, "image/jpeg")})
                html = article(job["text"])
                for key in assets[1:]:
                    live()
                    with self.lib.path(key).open("rb") as f:
                        image = await self.wx(token, "media/uploadimg", files={"media": ("article.jpg", f, "image/jpeg")})
                    from html import escape
                    html += '<p><img src="' + escape(required(image, "url")) + '" style="max-width:100%"></p>'
                live()
                draft = await self.wx(token, "draft/add", json={"articles": [{"title": job["title"],
                    "content": html, "thumb_media_id": required(cover, "media_id"),
                    "need_open_comment": int(a["read_comments"])}]})
                media = required(draft, "media_id")
                checkpoint({"media_id": media})
            if kind == "draft":
                return "stored", {"media_id": media, "evidence": "已保存至微信草稿箱"}
            live()
            out = await self.wx(token, "freepublish/submit", json={"media_id": media})
            return "reviewing", {"media_id": media, "publish_id": required(out, "publish_id"),
                                  "post": str(out.get("msg_data_id") or "")}
        if len(assets) != 1 or not assets[0].endswith(".mp4"):
            raise Manual("抖音需要一条 MP4 成片")
        self.require_scope(a, "video.create.bind")
        live()
        with self.lib.path(assets[0]).open("rb") as f:
            vid = await self.dy(a, token, "api/douyin/v1/video/upload_video/",
                                files={"video": ("video.mp4", f, "video/mp4")})
        vid_id = required(vid, "video_id")
        checkpoint({"upload_id": vid_id})
        live()
        out = await self.dy(a, token, "api/douyin/v1/video/create_video/",
            json={"video_id": vid_id, "text": job["title"] + "\n" + job["text"]})
        return "reviewing", {"item_id": required(out, "item_id"), "video_id": str(out.get("video_id") or ""),
                             "evidence": "已提交抖音，待核对公开状态"}

    def require_scope(self, a, scope):
        if scope not in self.credentials(a, scope).get("scopes", "").replace(",", " ").split():
            raise Manual("尚未获批 " + scope)

    async def check(self, a, job):
        receipt = job["receipt"]
        if a["platform"] == "xhs":
            row = self.store.get("xhs_drafts", receipt["draft"])
            status = {"sent": "published", "uncertain": "uncertain", "failed": "failed", "skipped": "cancelled"}
            return status.get(row["status"], "reviewing"), {"url": row["sent_url"] or "", "evidence": row["note"] or row["status"]}
        if a["platform"] == "douyin":
            if is_douyin_browser(a):
                return await self.check_douyin_browser(a, job)
            row = await self.video_data(a, receipt["item_id"])
            if not row:
                return "reviewing", {}
            return "published", {"post": row["item_id"], "url": row["share_url"], "evidence": "已核对公开视频数据"}
        data = await self.wx(await self.token(a), "freepublish/get", json={"publish_id": int(receipt["publish_id"])})
        status = int(required(data, "publish_status"))
        if status == 1:
            return "reviewing", {}
        if status != 0:
            return "failed", {"evidence": f"微信发布状态 {status}"}
        items = (data.get("article_detail") or {}).get("item") or []
        return "published", {"article_id": required(data, "article_id"), "url": items[0].get("article_url", "") if items else ""}

    async def video_data(self, a, item_id):
        self.require_scope(a, VIDEO_DATA)
        token = await self.token(a, VIDEO_DATA)
        data = await self.dy(a, token, "api/apps/v1/video/query/", json={"item_ids": [item_id]})
        for row in data.get("list", []):
            if row.get("item_id") == item_id and int(row.get("create_time") or 0) > 0 and row.get("share_url"):
                return row
        return None

    async def comments(self, a, post, index, cursor):
        if a["platform"] == "xhs":
            raise Manual("小红书请使用已绑定的浏览器导入可见评论")
        if is_douyin_browser(a):
            return await self.douyin_browser_comments(a, post)
        token = await self.token(a, COMMENTS)
        if a["platform"] == "wechat":
            data = await self.wx(token, "comment/list", json={"msg_data_id": int(post), "index": index,
                                                             "begin": cursor, "count": 50, "type": 0})
            rows = data.get("comment", [])
            nxt = cursor + len(rows)
            return rows, nxt if rows and nxt < int(data.get("total", 0)) else 0
        self.require_scope(a, "ma.item.comment")
        data = await self.dy(a, token, "api/apps/v1/item/list_comment/", method="GET",
                             params={"item_id": post, "cursor": cursor, "count": 30})
        return data.get("list", []), int(data.get("cursor", 0)) if data.get("has_more") else 0

    async def xhs(self, a, job, live, checkpoint=None):
        from .. import uploads, xhs
        if not a["machine"] or not a["identity"]:
            raise Manual("请绑定登录电脑与小红书账号标识")
        if xhs.pause_state(self.store) or self.sessions.busy_session(a["machine"]):
            raise Manual("小红书已暂停或电脑正忙")
        computer = self.sessions.computer(a["machine"])
        snap = await xhs.probe(computer)
        st = xhs.classify(snap)
        if st in xhs.WARN_KINDS:
            await xhs.trigger_pause(
                self.store, None, st,
                " ".join(snap.get("alerts") or [])[:200] or snap.get("title", ""),
                snap.get("url", ""), sessions=self.sessions,
            )
            raise Manual(f"小红书触发{xhs.WARN_CN.get(st, st)}，已暂停 24 小时，请在本地 VM 接管处理")
        if st == "no_browser":
            raise Manual("本地 VM 的 Chrome 未就绪，请确认 Chrome 已启动")
        if st == "login":
            raise Manual("请在本地 VM 的 Chrome 打开 https://creator.xiaohongshu.com 扫码登录小红书")
        if st == "ok" and not xhs.owner_matches(a["identity"], snap, a.get("name", "")):
            raise Manual(f"本地 VM Chrome 登录的小红书账号与 {a['name']} / {a['identity']} 不一致，请切换账号")

        paths = []
        assets = job.get("assets") or []
        for key in assets:
            live()
            name = "uploads/social-" + key
            await uploads.push_to_vm(computer, str(self.lib.path(key)), name)
            paths.append("~/workspace/" + name)
        live()

        if job["kind"] in ("post", "draft"):
            base_receipt = {k: v for k, v in (job.get("receipt") or {}).items() if k not in ("task", "evidence", "verify_detail")}
            def _on_step(stage: str, steps: list[str], extra: dict):
                if checkpoint:
                    checkpoint({**base_receipt, "mode": "workflow", "task": "", "wf_stage": stage, "steps": steps, **extra})

            res = await xhs.publish_workflow(computer, a, job, assets, on_step=_on_step)
            rstate = res.get("state") or ""
            if rstate in xhs.WARN_KINDS:
                detail = " ".join(res.get("alerts") or [])[:240] or res.get("error", "")
                await xhs.trigger_pause(
                    self.store, None, rstate, detail,
                    res.get("url", ""), sessions=self.sessions,
                )
                if checkpoint:
                    checkpoint({
                        **base_receipt, "mode": "workflow", "task": "", "wf_stage": rstate,
                        "steps": res.get("steps") or [], "verify_detail": detail,
                        "evidence": f"小红书触发{xhs.WARN_CN.get(rstate, rstate)}，等待你在本地 VM 完成验证",
                    })
                raise Manual(f"小红书触发{xhs.WARN_CN.get(rstate, rstate)}，请在本地 VM 桌面完成验证后点「我已完成验证」")
            if rstate == "login":
                raise Manual("请在本地 VM 的 Chrome 打开 https://creator.xiaohongshu.com 扫码登录小红书")
            if not res.get("ok"):
                err = res.get("error") or "小红书自动发布流程失败"
                if res.get("submitted"):
                    return "uncertain", {**base_receipt, "mode": "workflow", "task": "", "wf_stage": "uncertain",
                                         "steps": res.get("steps") or [], "evidence": err}
                if checkpoint:
                    checkpoint({**base_receipt, "mode": "workflow", "task": "", "wf_stage": "error",
                                "steps": res.get("steps") or [], "evidence": err})
                raise Manual(f"自动发布未完成（未点击发布，可重新编辑后重试）：{err}")

            work = res.get("work") or {}
            receipt = {
                **base_receipt,
                "mode": "workflow",
                "task": "",
                "wf_stage": "done",
                "steps": res.get("steps") or [],
                "tags_mounted": res.get("tags_mounted") or [],
                "evidence": res.get("toast") or ("已在小红书创作者中心核实" if work else "已通过固定工作流自动提交发布"),
            }
            if work.get("url"):
                receipt["url"] = work["url"]
            if work.get("item_id"):
                receipt["item_id"] = work["item_id"]
                receipt["post"] = work["item_id"]
            if res.get("status") == "published" and job["kind"] == "post":
                return "published", receipt
            if res.get("status") == "stored" and job["kind"] == "draft":
                return "stored", receipt
            return "reviewing", receipt

        origin = job["origin"]
        # Only an explicitly closed attempt may release the one-draft-per-job slot.
        self.store._x("UPDATE xhs_drafts SET social_id='' WHERE social_id=? AND status IN ('failed','skipped')", (job["id"],))
        d = xhs.create_draft(self.store, job["kind"], job["text"], title=job["title"], media=paths,
            approved=True, machine=a["machine"], owner_id=a["identity"], social_id=job["id"],
            target_url=origin.get("post", ""), parent_id=origin.get("comment", ""), source="social")
        if d.get("error"):
            raise Manual(d["error"])
        did = d["draft"]["id"]
        prompt = (f"【技能：xhs】仅执行运营中心草稿 {did}。核对当前账号，xhs_begin 后只提交一次。"
                  "提交后打开对应笔记详情页，再调用 xhs_sent 核验。无法核实请转人工，禁止重发。")
        if job["kind"] == "reply":
            prompt += f"先打开 {origin['post']} ，核对原评论 ID {origin['comment']} 。"
        task = await self.sessions.submit(
            prompt, a["machine"], source="xhs", max_steps=80, timeout_s=1200, title="小红书 · " + job["title"][:30])
        return "reviewing", {"draft": did, "task": task.get("task", {}).get("id")}

    async def douyin_browser(self, a, job, live, checkpoint=None):
        from .. import douyin_browser as dyb, uploads
        if not a.get("machine"):
            raise Manual("请先绑定登录了抖音创作者中心的本地 VM 电脑")
        if dyb.pause_state(self.store) or self.sessions.busy_session(a["machine"]):
            raise Manual("抖音个人号风控暂停中或本地 VM 电脑正忙")

        assets = job.get("assets") or []
        if job["kind"] in ("post", "draft"):
            has_video = any(k.endswith(".mp4") for k in assets)
            has_image = any(k.endswith(".jpg") for k in assets)
            if not assets or (has_video and has_image) or (has_video and len(assets) != 1):
                raise Manual("抖音个人号需要 1 条 MP4 视频，或 1–10 张图片（图文发布）")

        computer = self.sessions.computer(a["machine"])
        snap = await dyb.probe(computer)
        st = dyb.classify(snap)
        if st in dyb.WARN_KINDS:
            await dyb.trigger_pause(
                self.store, None, st,
                " ".join(snap.get("alerts") or [])[:200] or snap.get("title", ""),
                snap.get("url", ""), sessions=self.sessions,
            )
            raise Manual(f"抖音触发{dyb.WARN_CN.get(st, st)}，已暂停 24 小时，请在本地 VM 接管处理")
        if st == "no_browser":
            raise Manual("本地 VM 的 Chrome 未就绪，请确认 Chrome 已启动")
        if st == "login":
            raise Manual("请在本地 VM 的 Chrome 打开 https://creator.douyin.com 扫码登录个人抖音号")
        if st == "ok" and not dyb.owner_matches(a["identity"], snap, a.get("name", "")):
            raise Manual(f"本地 VM Chrome 登录的抖音号与账号 {a['name']} / {a['identity']} 不一致，请切换账号")

        for key in assets:
            live()
            await uploads.push_to_vm(computer, str(self.lib.path(key)), "uploads/social-" + key)
        live()

        jid = job["id"]
        if job["kind"] in ("post", "draft"):
            base_receipt = {k: v for k, v in (job.get("receipt") or {}).items() if k not in ("task", "evidence", "verify_detail")}
            def _on_step(stage: str, steps: list[str], extra: dict):
                if checkpoint:
                    checkpoint({**base_receipt, "mode": "workflow", "task": "", "wf_stage": stage, "steps": steps, **extra})

            res = await dyb.publish_workflow(computer, a, job, assets, on_step=_on_step)
            rstate = res.get("state") or ""
            if rstate in dyb.WARN_KINDS:
                detail = " ".join(res.get("alerts") or [])[:240] or res.get("error", "")
                await dyb.trigger_pause(
                    self.store, None, rstate, detail,
                    res.get("url", ""), sessions=self.sessions,
                )
                if checkpoint:
                    checkpoint({
                        **base_receipt,
                        "mode": "workflow",
                        "task": "",
                        "wf_stage": rstate,
                        "steps": res.get("steps") or [],
                        "verify_detail": detail,
                        "evidence": f"抖音触发{dyb.WARN_CN.get(rstate, rstate)}，等待你在本地 VM 完成验证",
                    })
                raise Manual(f"抖音触发{dyb.WARN_CN.get(rstate, rstate)}，请在本地 VM 桌面完成验证后点「我已完成验证」")
            if rstate == "login":
                raise Manual("请在本地 VM 的 Chrome 打开 https://creator.douyin.com 扫码登录个人抖音号")
            if not res.get("ok"):
                err = res.get("error") or "抖音自动发布流程失败"
                if res.get("submitted"):
                    return "uncertain", {**base_receipt, "mode": "workflow", "task": "", "wf_stage": "uncertain",
                                         "steps": res.get("steps") or [], "evidence": err}
                if checkpoint:
                    checkpoint({**base_receipt, "mode": "workflow", "task": "", "wf_stage": "error",
                                "steps": res.get("steps") or [], "evidence": err})
                raise Manual(f"自动发布未完成（未点击发布，可重新编辑后重试）：{err}")

            work = res.get("work") or {}
            receipt = {
                **base_receipt,
                "mode": "workflow",
                "task": "",
                "wf_stage": "done",
                "steps": res.get("steps") or [],
                "tags_mounted": res.get("tags_mounted") or [],
                "evidence": res.get("toast") or ("已在创作者中心核实" if work else "已通过固定工作流自动提交发布"),
            }
            if work.get("url"):
                receipt["url"] = work["url"]
            if work.get("item_id"):
                receipt["item_id"] = work["item_id"]
                receipt["post"] = work["item_id"]
            if res.get("status") == "published" and job["kind"] == "post":
                return "published", receipt
            if res.get("status") == "stored" and job["kind"] == "draft":
                return "stored", receipt
            return "reviewing", receipt
        else:
            origin = job.get("origin") or {}
            prompt = (
                f"【技能：douyin】执行运营中心评论回复任务 {jid}（账号 {a['name']} / {a['identity']}）。\n"
                f"1. 先调用 douyin_status 检查登录态，再打开 {dyb.CREATOR_COMMENTS}。\n"
                f"2. 调用 douyin_begin(job_id='{jid}') 获取核准的回复原文。\n"
                f"3. 找到原评论（标识 {origin.get('comment', '')} / 作品 {origin.get('post', 'all')}），原样输入回复并只发送一次。\n"
                f"4. 确认回复发出后调用 douyin_done(job_id='{jid}')；遇风控立即 douyin_warning 并结束。"
            )
            title = "抖音回复 · " + a["name"][:26]

        task = await self.sessions.submit(
            prompt, a["machine"], source=dyb.SOURCE, max_steps=80, timeout_s=1200, title=title)
        return "reviewing", {"mode": "browser", "task": (task.get("task") or {}).get("id", ""),
                             "evidence": "已派发本地 VM Chrome 执行"}

    async def check_douyin_browser(self, a, job):
        from .. import douyin_browser as dyb
        receipt = job.get("receipt") or {}
        tid = receipt.get("task") or ""
        if tid:
            trow = self.store.get("tasks", tid)
            if trow and trow.get("status") in ("queued", "running", "waiting", "pending"):
                return "reviewing", {}
        if a.get("machine"):
            try:
                snap = await dyb.probe(self.sessions.computer(a["machine"]))
                if dyb.classify(snap) == "ok" and dyb.owner_matches(a["identity"], snap, a.get("name", "")):
                    matched = dyb._match_work(job, snap.get("works") or [])
                    if matched:
                        ev = {"url": matched.get("url") or receipt.get("url", ""),
                              "evidence": "已在创作者中心作品列表核实"}
                        if matched.get("item_id"):
                            ev["item_id"] = matched["item_id"]
                            ev["post"] = matched["item_id"]
                        for k in ("views", "likes", "comments", "favorites"):
                            if isinstance(matched.get(k), int) and matched[k] >= 0:
                                self.store._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?",
                                              ("$." + k, matched[k], job["id"]))
                        if matched.get("status") == "draft" and job["kind"] == "draft":
                            return "stored", ev
                        if matched.get("status") == "published":
                            return "published", ev
                        return "reviewing", ev
            except Exception:
                pass
        return "uncertain", {"evidence": "本地 VM 任务已结束但未自动核实回执，请人工核对创作者中心，禁止自动重发"}

    async def douyin_browser_comments(self, a, post):
        """Pure 9222 Google Chrome CDP comment sync (never spawns LLM tasks, touches BrowserOS, or steals focus)."""
        from .. import douyin_browser as dyb
        if dyb.pause_state(self.store):
            raise Manual("抖音个人号风控暂停中")
        if self.sessions.busy_session(a["machine"]):
            return [], 0
        computer = self.sessions.computer(a["machine"])
        snap = await dyb.probe(computer, "check_comments", timeout=25)
        st = dyb.classify(snap)
        if st in dyb.WARN_KINDS:
            await dyb.trigger_pause(self.store, None, st, snap.get("title", ""), snap.get("url", ""), sessions=self.sessions)
            raise Manual(f"抖音触发{dyb.WARN_CN.get(st, st)}，已暂停 24 小时")
        if st == "login":
            raise Manual("本地 VM Chrome 尚未登录抖音创作者中心（请在运营工作台点「打开创作者中心扫码」）")
        if st == "no_browser":
            raise Manual("本地 VM Chrome 未运行或未开启调试端口")
        if st == "ok" and not dyb.owner_matches(a["identity"], snap, a.get("name", "")):
            raise Manual(f"本地 VM Chrome 登录账号与 {a['name']} / {a['identity']} 不一致")

        rows = snap.get("visible_comments") or []
        if rows and post and post != "all":
            filtered = [r for r in rows if post in str(r.get("post") or "")]
            if filtered:
                rows = filtered
        return rows, 0

    async def douyin_browser_metrics(self, a):
        """Pure 9222 Google Chrome CDP works metrics sync (never spawns LLM tasks or steals focus)."""
        from .. import douyin_browser as dyb
        if dyb.pause_state(self.store) or self.sessions.busy_session(a["machine"]):
            return []
        computer = self.sessions.computer(a["machine"])
        snap = await dyb.probe(computer, "check_manage", timeout=25)
        st = dyb.classify(snap)
        if st == "ok" and dyb.owner_matches(a["identity"], snap, a.get("name", "")):
            return snap.get("works") or []
        return []

    async def xhs_browser_metrics(self, a):
        """Pure 9222 Google Chrome CDP Xiaohongshu note-manager metrics sync."""
        from .. import xhs
        if not a.get("machine") or xhs.pause_state(self.store) or self.sessions.busy_session(a["machine"]):
            return []
        computer = self.sessions.computer(a["machine"])
        snap = await xhs.probe(computer, "check_manage", timeout=25)
        st = xhs.classify(snap)
        if st == "ok" and xhs.owner_matches(a["identity"], snap, a.get("name", "")):
            return snap.get("works") or []
        return []

