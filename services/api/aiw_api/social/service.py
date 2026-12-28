"""Scheduled operating loop. Reading, suggesting, approving and submitting are separate steps."""
import asyncio
import logging
import re
import time
from collections import Counter

from .assets import Library
from .channels import Channels, Manual, Rejected, VIDEO_DATA, is_douyin_browser
from .content import (
    classify,
    compose,
    extract_published_experience,
    local,
    agenda,
    merge_experience_into_knowledge,
    synthesize_weekly_review,
)
from .queue import Queue, allowed, pack, identity, job_view
from .research import research_topic

log = logging.getLogger("aiw.social")


class Social(Queue):
    def __init__(self, store, box, sessions, root, studio, llm, notifier):
        super().__init__(store, Library(root, studio, store=store, secrets=box))
        self.channels = Channels(store, box, sessions, self.lib)
        self.llm, self.notifier = llm, notifier
        self.tasks = {}
        self.last = 0

    def public(self, a):
        c = self.channels.credentials(a)
        dy_browser = is_douyin_browser(a)
        xhs_browser = a["platform"] == "xhs" and bool(a.get("machine"))
        browser = dy_browser or xhs_browser
        scopes = sorted(self.channels.scopes(a)) if a["platform"] == "douyin" and not dy_browser else []
        guard_pause = None
        if dy_browser:
            from .. import douyin_browser as dyb
            guard_pause = dyb.pause_state(self.s)
        elif xhs_browser:
            from .. import xhs
            guard_pause = xhs.pause_state(self.s)
        return {**a, "bound": bool(a["machine"]) if (a["platform"] == "xhs" or browser) else bool(c),
                "scopes": ",".join(scopes), "expires": c.get("expires", 0),
                "authorized": True if browser else bool(c.get("refresh") or c.get("token")),
                "browser_mode": browser,
                "guard_paused": bool(guard_pause),
                "guard_reason": (guard_pause or {}).get("reason", "")}

    async def notify(self, a, note, *, kind: str = "social", tab: str = "", title_hint: str = ""):
        if self.notifier:
            try:
                text = str(note or "")
                eff_kind = kind
                eff_tab = tab
                if not eff_tab:
                    if any(w in text for w in ("评论", "收件箱", "回复")):
                        eff_tab = "inbox"
                    elif any(w in text for w in ("近 7 天", "复盘", "本周目标")):
                        eff_tab = "report"
                    else:
                        eff_tab = "studio"
                if eff_kind == "social" and eff_tab == "inbox":
                    eff_kind = "social_comment"
                suffix = title_hint
                if not suffix:
                    if any(w in text for w in ("自动提交发布", "作品已核实", "发布成功")):
                        suffix = "作品已发布成功"
                    elif any(w in text for w in ("验证", "风控", "暂停", "滑块", "扫码", "未完成", "结果未知")):
                        suffix = "触发验证请处理"
                    elif eff_tab == "inbox":
                        suffix = "有新评论待审核"
                    elif eff_tab == "report":
                        suffix = "今日运营复盘"
                    elif "待审核" in text:
                        suffix = "新稿待审核"
                title = f"运营 · {a['name']}" + (f" · {suffix}" if suffix else "")
                deep = f"social/{a['id']}" + (f"?tab={eff_tab}" if eff_tab and eff_tab != "studio" else "")
                level = "timeSensitive" if (eff_kind == "social_comment" or suffix in ("触发验证请处理", "新稿待审核")) else None
                await self.notifier.notify(eff_kind, title, text[:180], deep=deep, level=level)
            except Exception:
                log.warning("social notification unavailable")

    def live(self, job):
        a = self.account(job["account"])
        if (a["version"] != job["fence"] or not allowed(a, job["kind"], job["automatic"])
                or self.job(job["id"])["status"] != "working"):
            raise Manual("账号已暂停或权限已变化")
        if job["kind"] == "reply":
            c = self.s.get("social_comments", job["origin"]["local"])
            if not c or c["status"] != "queued" or c["account"] != a["id"]:
                raise Manual("原评论已处理或已变化")
            if job["automatic"] and classify(c["text"], a["knowledge"]) != ("知识库", job["text"]):
                raise Manual("知识库或原问题变化，需人工确认")
        return a

    async def execute(self, jid, now=None):
        if not self.claim(jid, now or time.time()):
            return False
        j = self.job(jid)
        a = self.account(j["account"])

        def checkpoint(data):
            self.s._x("UPDATE social_jobs SET receipt=? WHERE id=? AND status='working'", (pack(data), jid))

        note, result = "", {}
        try:
            self.live(j)
            status, result = await asyncio.wait_for(
                self.channels.dispatch(a, j, lambda: self.live(j), checkpoint), 600)
        except Manual as exc:
            status, note = "manual", str(exc)
        except Rejected as exc:
            status, note = "failed", str(exc)
        except asyncio.CancelledError:
            self.finish(jid, "working", "uncertain", note="执行中断，请先核对平台")
            raise
        except Exception as exc:
            status, note = "uncertain", "结果未知，请先核对平台，禁止重发 · " + type(exc).__name__
        if self.finish(jid, "working", status, result, note):
            if status == "published" and j["kind"] == "post":
                self.schedule_experience_harvest(jid)
            await self.notify(a, note or result.get("evidence") or "已提交，等待平台结果")
        return True

    async def check(self, jid):
        j = self.job(jid)
        if j["status"] != "reviewing":
            raise ValueError("当前没有待查的发布记录")
        a = self.account(j["account"])
        try:
            status, data = await self.channels.check(a, j)
        except Exception as e:
            delay = 900
            self.s._x("UPDATE social_jobs SET next_check=?,note=? WHERE id=? AND status='reviewing'",
                      (time.time()+delay, "状态查询失败，保留回执 · " + type(e).__name__, jid))
            return
        if status == "reviewing":
            self.s._x("UPDATE social_jobs SET next_check=? WHERE id=?", (time.time()+120, jid))
        elif self.finish(jid, "reviewing", status, data):
            post = j["receipt"].get("post") or data.get("post") or (data.get("url", "").split("?")[0] if a["platform"] == "xhs" else "")
            if status == "published" and j["kind"] == "post":
                self.schedule_experience_harvest(jid)
            if status == "published" and post and a["read_comments"] and j["kind"] == "post":
                self.watch(a["id"], post, 0)
            await self.notify(a, "作品已核实" if status == "published" else "请查看发布结果")

    def comments(self, aid):
        return self.s._x("SELECT * FROM social_comments WHERE account=? ORDER BY created_at DESC LIMIT 300", (aid,))

    def jobs(self, aid):
        return [job_view(r) for r in self.s._x("SELECT * FROM social_jobs WHERE account=? ORDER BY created_at DESC LIMIT 300", (aid,))]

    def reply(self, cid, text, due=0, auto=False):
        c = self.s.get("social_comments", cid)
        if not c or c["status"] != "open":
            raise ValueError("找不到待处理的原评论")
        a = self.account(c["account"])
        origin = dict(post=c["post"], index=c["idx"], comment=c["remote"], local=cid, synced=bool(c["synced"]))
        if auto and (not c["synced"] or classify(c["text"], a["knowledge"]) != ("知识库", text)):
            raise ValueError("仅匹配核准知识库的原评论可自动回复")
        return self.create(a, {"text": text, "due": due}, "reply", origin, auto=auto)

    def ingest(self, a, post, idx, rows, synced=False):
        n = 0
        for row in rows:
            remote = str(row.get("user_comment_id") if row.get("user_comment_id") is not None
                         else row.get("comment_id") or "").strip()
            text = str(row.get("content") or row.get("text") or "").strip()[:2000]
            if not text or not remote or len(remote) > 512:
                continue
            category, suggestion = classify(text, a["knowledge"])
            answered = bool(row.get("reply") or row.get("answered") or row.get("is_reply"))
            cid = identity()
            with self.tx() as db:
                old = db.execute("SELECT * FROM social_comments WHERE account=? AND post=? AND idx=? AND remote=?",
                                 (a["id"], post, idx, remote)).fetchone()
                if old:
                    if synced and (answered or text != old["text"] or not old["synced"]):
                        db.execute("UPDATE social_comments SET status=?,synced=1,text=?,category=?,suggestion=? WHERE id=?",
                            ("answered" if answered or old["status"] == "answered" else "changed", text, category,
                             suggestion, old["id"]))
                        db.execute("UPDATE social_jobs SET status='cancelled',fingerprint=NULL,revision=revision+1,note='原评论已变化' "
                                   "WHERE account=? AND kind='reply' AND json_extract(origin,'$.local')=? "
                                   "AND status IN ('scheduled','pending','manual','failed')", (a["id"], old["id"]))
                        if not answered and old["status"] != "answered":
                            db.execute("UPDATE social_comments SET status='open' WHERE id=?", (old["id"],))
                    continue
                db.execute("INSERT INTO social_comments VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, a["id"], post, idx, remote, str(row.get("author") or row.get("nick_name") or "")[:80],
                     text, category, suggestion, int(synced), "answered" if answered else "open", time.time()))
            n += 1
            if synced and not answered and category == "知识库" and allowed(a, "reply", True):
                self.reply(cid, suggestion, auto=True)
        return n

    def watch(self, aid, post, idx):
        a = self.account(aid)
        post = str(post).strip()
        if not post or len(post) > 512 or (a["platform"] == "wechat" and not post.isdecimal()):
            raise ValueError("请填写有效的作品或消息 ID")
        if a["platform"] == "xhs" and not re.fullmatch(r"https://www\.xiaohongshu\.com/explore/[\w-]+", post):
            raise ValueError("请填写小红书笔记详情链接，不含查询参数")
        self.s._x("INSERT OR IGNORE INTO social_watches(id,account,post,idx,created_at) VALUES(?,?,?,?,?)",
                  (identity(), aid, post, idx, time.time()))
        return self.s._x("SELECT * FROM social_watches WHERE account=? AND post=? AND idx=?", (aid, post, idx))[0]

    async def sync(self, wid):
        w = self.s.get("social_watches", wid)
        if not w:
            raise ValueError("订阅不存在")
        a = self.account(w["account"])
        if a["paused"] or not a["read_comments"]:
            raise ValueError("账号已暂停或未开启评论同步")
        cursor = w["cursor"]
        try:
            if a["platform"] == "xhs":
                from .. import xhs
                if not a["machine"] or xhs.pause_state(self.s):
                    raise Manual("请检查小红书电脑及暂停状态")
                snap = await xhs.probe(self.channels.sessions.computer(a["machine"]))
                if (xhs.classify(snap) != "ok" or snap.get("author") != a["identity"] or
                        snap.get("owner") != a["identity"] or snap["url"].split("?")[0] != w["post"]):
                    raise Manual("请在绑定电脑打开该账号的笔记详情页")
                rows, cursor = snap.get("visible_comments", []), 0
            else:
                rows, cursor = await self.channels.comments(a, w["post"], w["idx"], cursor)
            current = self.account(a["id"])
            if current["version"] != a["version"] or not self.s.get("social_watches", wid):
                return 0
            n = self.ingest(a, w["post"], w["idx"], rows, True)
            self.s.update("social_watches", wid, cursor=cursor, next_poll=time.time()+(45 if cursor else 900),
                          note=f"上次新增 {n} 条")
            if n:
                await self.notify(a, f"收到 {n} 条新评论，请查看收件箱")
            return n
        except Exception as e:
            note = str(e) if isinstance(e, (Manual, Rejected)) else "同步失败，请核对权限和作品标识"
            self.s.update("social_watches", wid, next_poll=time.time()+3600, note=note)
            raise ValueError(note) from None

    def report(self, a, now):
        # Do not let a busy inbox evict recent posts from the report or the weekly goal.
        jobs = [job_view(r) for r in self.s._x(
            "SELECT * FROM social_jobs WHERE account=? AND (kind='post' OR updated>=?) AND status!='cancelled'",
            (a["id"], now-2*86400))]
        comments = self.s._x("SELECT * FROM social_comments WHERE account=? AND (status='open' OR created_at>=?)",
                             (a["id"], now-7*86400))
        ranking, trends = agenda(a, jobs, comments, now)
        posts = [j for j in jobs if j["status"] == "published" and j["kind"] == "post"]
        week = [j for j in posts if now - j["updated"] < 7*86400]
        today = local(a, now).date()
        recent = [j for j in jobs if local(a, j["updated"]).date() == today]
        counts = dict(Counter(j["status"] for j in recent))
        missing = [c for c in comments if c["status"] == "open" and c["category"] == "需人工"]
        metrics = {k: sum(j["metrics"][k] for j in week if k in j["metrics"])
                   for k in ("views", "likes", "favorites", "comments") if any(k in j["metrics"] for j in week)}
        tip = f"近 7 天已发 {len(week)}/{a['target']} 篇，待人工处理 {len(missing)} 条。"
        if metrics:
            names = {"views": "浏览", "likes": "点赞", "favorites": "收藏", "comments": "评论"}
            tip += "已获取" + "、".join(f"{names[k]} {v}" for k, v in metrics.items()) + "。"
        if ranking:
            tip += "下一选题建议「" + ranking[0]["topic"] + "」。"
        if trends:
            tip += f"有 {len(trends)} 类问题可补充到知识库。"
        review = self.s.kv_get(f"social_weekly_review:{a['id']}") or None
        strategy_brief = self.s.kv_get(f"social_strategy_brief:{a['id']}") or ""
        xhs_focus = ""
        xhs_kws: list[str] = []
        if a["platform"] == "xhs":
            try:
                from .. import xhs as _xhs
                xs = _xhs.settings(self.s)
                xhs_focus = xs.get("nurture_focus") or ""
                xhs_kws = list(xs.get("keywords") or [])
            except Exception:
                pass
        return {"day": str(today), "counts": counts, "week": len(week), "target": a["target"],
                "metrics": metrics, "summary": tip, "ranking": ranking[:12], "trends": trends,
                "weekly_review": review, "strategy_brief": strategy_brief,
                "xhs_nurture_focus": xhs_focus, "xhs_keywords": xhs_kws}

    async def generate(self, a, topic, source, due, campaign=None, daily=False, *,
                       style="", cover_title="", cta_question=None, cta_label="评论区聊聊",
                       xhs_format="auto", xhs_style="auto", viral_id=""):
        if a["paused"] or a["mode"] == "observe":
            raise ValueError("请退出观察模式并解除暂停")
        report = self.report(a, time.time())
        if not topic:
            ranking = report["ranking"]
            if not ranking or (daily and ranking[0]["score"] < 0):
                raise ValueError("请补充未覆盖的选题")
            topic = ranking[0]["topic"]
        # Resolve Xiaohongshu multi-format + multi-style rotation & viral blueprint remixing
        chosen_xhs_fmt = ""
        chosen_xhs_style = ""
        viral_ref = None
        recent_jobs = self.jobs(a["id"])[:8]
        if a["platform"] == "xhs":
            from . import viral as _viral
            recent_fmts = [
                (j["receipt"].get("xhs_format") or ("short_video" if any(k.endswith(".mp4") for k in j["assets"]) else "carousel_guide"))
                for j in recent_jobs if j.get("kind") == "post"
            ]
            recent_xhs_styles = [
                j["receipt"].get("xhs_visual_style") or j["receipt"].get("video_style") or ""
                for j in recent_jobs if j.get("kind") == "post"
            ]
            has_video = bool(self.lib.studio.cfg().get("video"))
            if viral_id:
                viral_ref = _viral.get_viral_ref(self.s, a["id"], viral_id)
            elif (xhs_format or "auto") == "auto":
                viral_ref = _viral.pick_unused_viral_ref(self.s, a["id"], topic=topic, recent_formats=recent_fmts)
            chosen_xhs_fmt = _viral.pick_xhs_format(
                xhs_format or "auto",
                topic=topic,
                recent_formats=recent_fmts,
                has_video_studio=has_video,
                viral_ref=viral_ref,
            )
            chosen_xhs_style = _viral.pick_xhs_style(
                xhs_style or "auto",
                fmt=chosen_xhs_fmt,
                recent_styles=recent_xhs_styles,
                viral_ref=viral_ref,
            )

        research: dict = {"summary": "", "queries": [], "sources": []}
        try:
            research = await asyncio.wait_for(
                research_topic(self.llm, self.s, self.lib.secrets, topic, a["platform"], a.get("persona") or "", source),
                30,
            )
        except Exception as e:
            log.warning("social topic web research skipped (%s): %s", topic[:30], type(e).__name__)
        strategy_brief = self.s.kv_get(f"social_strategy_brief:{a['id']}") or ""
        d = await asyncio.wait_for(
            compose(
                self.llm, a, topic, source, report["summary"],
                web_context=research.get("summary") or "",
                strategy_brief=strategy_brief,
                xhs_format=chosen_xhs_fmt or "carousel_guide",
                xhs_style=chosen_xhs_style or "warm_editorial",
                viral_ref=viral_ref,
            ),
            180,
        )
        d["due"] = due
        if self.account(a["id"])["version"] != a["version"]:
            raise ValueError("账号策略已更新")
        render_err = ""
        render_meta: dict = {}
        if research.get("queries"):
            render_meta["research_queries"] = research["queries"]
        if research.get("sources"):
            render_meta["research_sources"] = research["sources"][:8]
        if a["platform"] == "xhs":
            render_meta["xhs_format"] = chosen_xhs_fmt
            render_meta["xhs_visual_style"] = chosen_xhs_style
            if viral_ref:
                render_meta["viral_ref"] = {
                    "id": viral_ref.get("id", ""),
                    "ref_title": viral_ref.get("ref_title", ""),
                    "ref_url": viral_ref.get("ref_url", ""),
                    "ref_cover_asset": viral_ref.get("ref_cover_asset", ""),
                    "likes": int(viral_ref.get("likes") or 0),
                    "collects": int(viral_ref.get("collects") or 0),
                    "viral_tier": viral_ref.get("viral_tier", ""),
                    "render_mode": viral_ref.get("render_mode", ""),
                    "why_viral": viral_ref.get("why_viral", ""),
                    "keyword": viral_ref.get("keyword", ""),
                }
        if a["render"]:
            recent_styles = [
                j["receipt"].get("video_style")
                for j in recent_jobs[:6]
                if j["receipt"].get("video_style")
            ]
            # For XHS short_video, automatically reuse persona_photos & voice_profile from sibling Douyin account if unset
            eff_photos = list(a.get("persona_photos") or [])
            eff_voice = a.get("voice_profile") or "male"
            if a["platform"] == "xhs" and chosen_xhs_fmt == "short_video" and not eff_photos:
                for other in self.accounts():
                    if other.get("persona_photos"):
                        eff_photos = list(other["persona_photos"])
                        eff_voice = other.get("voice_profile") or eff_voice
                        break
            try:
                asset_key, media_meta = await self.lib.render_with_meta(
                    a["platform"], d["title"], d["script"] or d["text"],
                    video_seconds=20 if (a["platform"] == "xhs" and chosen_xhs_fmt == "short_video") else int(a.get("video_seconds") or 30),
                    persona_photos=eff_photos,
                    account_name=a.get("name") or "",
                    style=(style or a.get("video_style") or "auto"),
                    voice_profile=eff_voice,
                    topic=topic,
                    recent_styles=recent_styles,
                    cover_title=cover_title,
                    cta_question=cta_question,
                    cta_label=cta_label or "评论区聊聊",
                    xhs_format=chosen_xhs_fmt or "carousel_guide",
                    xhs_style=chosen_xhs_style or "warm_editorial",
                    visual_blueprint=(viral_ref or {}).get("visual_blueprint") or "",
                    ref_cover_key=(viral_ref or {}).get("ref_cover_asset") or "",
                    viral_render_mode=(viral_ref or {}).get("render_mode") or "",
                )
                render_meta.update(media_meta or {})
                d["assets"] = render_meta.get("carousel_assets") or [asset_key]
            except Exception as e:
                log.warning("social render failed for %s (%s): %s", a["name"], a["platform"], e)
                render_err = str(e)[:180] or type(e).__name__
                daily = False
        j = self.create(a, d, campaign=campaign, auto=daily)
        if render_meta:
            receipt = {**j["receipt"], **render_meta}
            self.s.update("social_jobs", j["id"], receipt=pack(receipt))
            j = self.job(j["id"])
        if viral_ref and a["platform"] == "xhs":
            from . import viral as _viral
            _viral.mark_viral_used(self.s, a["id"], viral_ref.get("id", ""))
        if render_err:
            self.s.update("social_jobs", j["id"], note=f"文案已生成，但自动生成素材失败（{render_err}），请手动上传素材或检查生视频服务")
            j = self.job(j["id"])
        await self.notify(a, "新稿已排期" if j["automatic"] else ("新稿待审核（素材生成失败）" if render_err else "新稿待审核"))
        return j

    async def scan_viral(self, aid: str, *, keyword: str = "", topic: str = "", limit: int = 3) -> dict:
        """Scan real trending Xiaohongshu posts (sorted by 最多点赞) and save reusable viral style blueprints."""
        from . import viral as _viral
        a = self.account(aid)
        res = await _viral.scan_xhs_viral_notes(
            self.s, self.channels.sessions, self.lib.secrets, self.llm, a,
            keyword=keyword, topic=topic, limit=limit, lib=self.lib,
        )
        with self.tx() as db:
            self.event(db, aid, "", "爆款拆解", f"抓取「{res['keyword']}」拆解 {len(res['added'])} 条爆款经验")
        return res

    async def restyle(self, jid, *, style="auto", cover_title=None, cta_question=None, cta_label=None):
        """Instantly re-render cover title & visual style on an existing video OR Xiaohongshu image/text post (0 credits)."""
        from .assets import apply_video_overlay
        from .content import extract_spoken_line, parse_xhs_slides, pick_video_style, split_video_segments, video_plan
        j = self.job(jid)
        if j["status"] not in ("pending", "scheduled", "manual", "failed"):
            raise ValueError("仅待审核或未发布的作品支持更换风格")
        a = self.account(j["account"])
        receipt = dict(j["receipt"])
        has_mp4 = any(k.endswith(".mp4") for k in (j.get("assets") or []))

        # Instant 0-credit restyle for Xiaohongshu image / text_card / photo_story / diary_note posts!
        if a["platform"] == "xhs" and not has_mp4:
            from . import viral as _viral
            fmt = receipt.get("xhs_format") or ("diary_note" if len(j.get("assets") or []) == 1 else "carousel_guide")
            prev_style = receipt.get("xhs_visual_style") or ""
            chosen_style = _viral.pick_xhs_style(style or "auto", fmt=fmt, recent_styles=[prev_style] if prev_style else [])
            slides = parse_xhs_slides(j.get("script") or "", j["title"], j.get("text") or "")
            if fmt == "diary_note":
                slides = slides[:1]
            elif fmt == "photo_story":
                slides = slides[:4]
            eff_cover = (
                cover_title.strip() if (cover_title is not None and cover_title.strip())
                else (receipt.get("xhs_cover_title") or (slides[0].get("title") if slides else "") or j["title"])
            ).strip()
            raw_photos = receipt.get("xhs_raw_photos") or []
            new_keys = await asyncio.to_thread(
                self.lib.rerender_xhs_slides,
                slides,
                fmt=fmt,
                style=chosen_style,
                cover_title=eff_cover,
                account_name=a.get("name") or "",
                raw_photos=raw_photos,
            )
            receipt.update(
                carousel_assets=new_keys,
                slide_count=len(new_keys),
                xhs_format=fmt,
                xhs_visual_style=chosen_style,
                xhs_cover_title=eff_cover,
            )
            fp = self.fingerprint(a["id"], j["kind"], {**j, "assets": new_keys}, j["origin"])
            with self.tx() as db:
                db.execute(
                    "UPDATE social_jobs SET assets=?,receipt=?,fingerprint=?,status='pending',automatic=0,"
                    "revision=revision+1,updated=?,note='' WHERE id=?",
                    (pack(new_keys), pack(receipt), fp, time.time(), jid),
                )
                self.event(db, a["id"], jid, "更换图文风格", chosen_style)
            return self.job(jid)

        raw_key = receipt.get("raw_asset")
        if not raw_key:
            mp4s = [k for k in j["assets"] if k.endswith(".mp4")]
            if not mp4s:
                raise ValueError("该稿件没有可重压制的 MP4 视频")
            raw_key = mp4s[0]
        raw_path = self.lib.path(raw_key)
        if not raw_path.is_file():
            raise ValueError("找不到原始视频底片")

        eff_title = (cover_title if cover_title is not None and cover_title.strip() else (receipt.get("cover_title") or j["title"])).strip()
        prev_style = receipt.get("video_style") or ""
        chosen_style = pick_video_style(style or "auto", topic=j.get("topic") or "", title=eff_title,
                                        recent_styles=[prev_style] if prev_style else [])
        spoken_lines = receipt.get("spoken_lines")
        if not spoken_lines:
            clips, _, _ = (2, 10, 34) if a["platform"] == "xhs" else video_plan(int(a.get("video_seconds") or 30))
            spoken_lines = [extract_spoken_line(seg) for seg in split_video_segments(j.get("script") or "", clips)]
        eff_q = cta_question.strip() if (cta_question is not None and cta_question.strip()) else receipt.get("cta_question")
        eff_cta = (cta_label.strip() if cta_label is not None and cta_label.strip() else (receipt.get("cta_label") or "评论区聊聊"))[:16]

        styled_bytes = await asyncio.to_thread(
            apply_video_overlay,
            raw_path.read_bytes(),
            receipt.get("video_meta"),
            title=eff_title,
            spoken_lines=spoken_lines,
            style=chosen_style,
            account_name=a.get("name") or "",
            cta_question=eff_q,
            cta_label=eff_cta,
        )
        new_key = await asyncio.to_thread(self.lib.save, styled_bytes, True)
        receipt.update(
            raw_asset=raw_key,
            video_style=chosen_style,
            cover_title=eff_title,
            cta_question=eff_q or "",
            cta_label=eff_cta,
            spoken_lines=spoken_lines,
        )
        fp = self.fingerprint(a["id"], j["kind"], {**j, "assets": [new_key]}, j["origin"])
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET assets=?,receipt=?,fingerprint=?,status='pending',automatic=0,"
                "revision=revision+1,updated=?,note='' WHERE id=?",
                (pack([new_key]), pack(receipt), fp, time.time(), jid),
            )
            self.event(db, a["id"], jid, "更换风格", chosen_style)
        return self.job(jid)

    async def update_hashtags(self, jid, *, hashtags: str = "", auto: bool = False):
        """Update or AI-generate #话题 tags on an existing post/draft without regenerating media."""
        from .content import apply_hashtags, generate_hashtags, normalize_hashtags
        j = self.job(jid)
        if j["kind"] not in ("post", "draft"):
            raise ValueError("仅作品或草稿支持设置话题")
        if j["status"] not in ("pending", "scheduled", "manual", "failed"):
            raise ValueError("当前状态不可修改话题")
        a = self.account(j["account"])
        if auto:
            tags = await asyncio.wait_for(
                generate_hashtags(self.llm, a, j["title"], j["text"], j.get("script") or ""),
                45,
            )
        else:
            tags = normalize_hashtags(hashtags)
        new_text = apply_hashtags(j["text"], tags)
        fp = self.fingerprint(a["id"], j["kind"], {**j, "text": new_text}, j["origin"])
        tag_str = " ".join("#" + t for t in tags) or "已清空"
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET text=?,fingerprint=?,status='pending',automatic=0,"
                "revision=revision+1,updated=?,note='' WHERE id=?",
                (new_text, fp, time.time(), jid),
            )
            self.event(db, a["id"], jid, "更新话题", tag_str)
        return self.job(jid)

    def update_assets(self, jid: str, assets: list[str]):
        """Add, delete, replace, or reorder image/video assets on an editable post/draft."""
        j = self.job(jid)
        if j["kind"] not in ("post", "draft"):
            raise ValueError("仅作品或草稿支持编辑素材")
        if j["status"] not in ("pending", "scheduled", "manual", "failed"):
            raise ValueError("当前状态不可编辑素材")
        clean = [str(k).strip() for k in (assets or []) if str(k).strip()]
        if not clean:
            raise ValueError("至少需要保留 1 张图片或 1 条视频")
        if len(clean) > 18:
            raise ValueError("最多支持 18 张图片")
        has_vid = any(k.endswith(".mp4") for k in clean)
        has_img = any(k.endswith(".jpg") for k in clean)
        if has_vid and has_img:
            raise ValueError("不支持同时混传视频与图片，请只保留一种素材类型")
        if has_vid and len(clean) != 1:
            raise ValueError("视频作品仅支持 1 条 MP4")
        self.lib.check(clean)
        a = self.account(j["account"])
        receipt = dict(j["receipt"] or {})
        if has_img:
            receipt["carousel_assets"] = clean
            receipt["slide_count"] = len(clean)
            receipt["xhs_raw_photos"] = clean
            if len(clean) == 1 and receipt.get("xhs_format") == "photo_story":
                receipt["xhs_format"] = "diary_note"
        fp = self.fingerprint(a["id"], j["kind"], {**j, "assets": clean}, j["origin"])
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET assets=?,receipt=?,fingerprint=?,status='pending',automatic=0,"
                "revision=revision+1,updated=?,note='' WHERE id=?",
                (pack(clean), pack(receipt), fp, time.time(), jid),
            )
            self.event(db, a["id"], jid, "编辑素材", f"共 {len(clean)} 个文件")
        return self.job(jid)

    def reopen(self, jid):
        """Return an unconfirmed / failed / manual / scheduled job back to pending so the user can edit, add tags, or restyle."""
        j = self.job(jid)
        if j["status"] not in ("uncertain", "failed", "manual", "reviewing", "scheduled"):
            raise ValueError("当前状态不支持退回重新编辑")
        tid = (j.get("receipt") or {}).get("task") or ""
        if j["status"] == "reviewing" and tid:
            trow = self.s.get("tasks", tid)
            if trow and trow.get("status") in ("queued", "running", "waiting", "pending"):
                raise ValueError("本地 VM 任务仍在运行中，请先查看或停止该任务后再退回编辑")
        receipt = dict(j.get("receipt") or {})
        receipt.pop("task", None)
        receipt.pop("evidence", None)
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET status='pending',automatic=0,receipt=?,revision=revision+1,updated=?,note='' WHERE id=?",
                (pack(receipt), time.time(), jid),
            )
            self.event(db, j["account"], jid, "退回编辑", f"原状态 {j['status']}")
        return self.job(jid)

    def inline_edit(self, jid, *, title: str, text: str, kind: str = ""):
        """Save title, body + #hashtags, and post/draft kind directly from the Studio workbench."""
        from .content import LIMITS
        j = self.job(jid)
        if j["status"] not in ("pending", "scheduled", "manual", "failed"):
            raise ValueError("当前状态不可修改文案")
        a = self.account(j["account"])
        new_kind = kind if kind in ("post", "draft") else j["kind"]
        tlim, blim = LIMITS[a["platform"]]
        title = (title or "").strip()
        text = (text or "").strip()
        if not title or len(title) > tlim or not text or len(text) > blim:
            raise ValueError(f"标题限 1–{tlim} 字，正文（含话题）限 1–{blim} 字")
        fp = self.fingerprint(a["id"], new_kind, {**j, "title": title, "text": text}, j["origin"])
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET kind=?,title=?,text=?,fingerprint=?,status='pending',automatic=0,"
                "revision=revision+1,updated=?,note='' WHERE id=?",
                (new_kind, title, text, fp, time.time(), jid),
            )
            self.event(db, a["id"], jid, "精修保存", title[:30])
        return self.job(jid)

    async def publish_now(self, jid):
        """One-click approve + immediately start the deterministic publish workflow in background."""
        from .queue import allowed
        j = self.job(jid)
        a = self.account(j["account"])
        if a["paused"]:
            raise ValueError("该账号已暂停，请先恢复运营")
        if j["status"] == "working":
            return j
        if j["status"] not in ("pending", "scheduled", "manual", "failed", "uncertain"):
            raise ValueError(f"当前状态（{j['status']}）不可立即发布")
        if not allowed(a, j["kind"], False):
            raise ValueError("当前账号设置未开启发布权限")
        if is_douyin_browser(a):
            from .. import douyin_browser as dyb
            p = dyb.pause_state(self.s)
            if p:
                raise ValueError(f"抖音风控暂停中（{p.get('reason') or '请先完成验证'}），请先点击「解除暂停」或完成验证")
        elif a["platform"] == "xhs" and a.get("machine"):
            from .. import xhs
            p = xhs.pause_state(self.s)
            if p:
                raise ValueError(f"小红书风控暂停中（{p.get('reason') or '请先完成验证'}），请先点击「解除暂停」或完成验证")
        now = time.time()
        receipt = {k: v for k, v in (j.get("receipt") or {}).items() if k not in ("task", "evidence", "verify_detail")}
        receipt.update(mode="workflow", wf_stage="starting", steps=[])
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET status='scheduled',automatic=0,due=?,receipt=?,revision=revision+1,"
                "updated=?,fence=?,note='' WHERE id=?",
                (now, pack(receipt), now, a["version"], jid),
            )
            self.event(db, a["id"], jid, "立即发布", "已审核通过并启动发布工作流")
        asyncio.create_task(self.execute(jid, now))
        return self.job(jid)

    def schedule_job(self, jid, due: float):
        """Approve and schedule a job for an explicit future timestamp."""
        from .queue import allowed
        j = self.job(jid)
        a = self.account(j["account"])
        if j["status"] not in ("pending", "scheduled", "manual", "failed"):
            raise ValueError("当前状态不可设置排期")
        if not allowed(a, j["kind"], False):
            raise ValueError("当前账号设置未开启发布权限")
        if not due or due <= time.time() + 15:
            raise ValueError("定时排期请选择未来的发布时间；如需马上发请点「立即发布」")
        with self.tx() as db:
            db.execute(
                "UPDATE social_jobs SET status='scheduled',automatic=0,due=?,revision=revision+1,"
                "updated=?,fence=?,note='' WHERE id=?",
                (due, time.time(), a["version"], jid),
            )
            self.event(db, a["id"], jid, "定时排期", time.strftime("%m-%d %H:%M", time.localtime(due)))
        return self.job(jid)

    async def verify_resume(self, jid):
        """User completed SMS/captcha verification on VM: clear pause, check creator.douyin.com manage list,
        mark published if found, otherwise return cleanly to pending for 1-click retry."""
        j = self.job(jid)
        a = self.account(j["account"])
        if is_douyin_browser(a):
            from .. import douyin_browser as dyb
            dyb.resume(self.s)
            if a.get("machine"):
                try:
                    computer = self.channels.sessions.computer(a["machine"])
                    snap = await dyb.probe(computer, "check_manage", timeout=25)
                    if dyb.classify(snap) == "ok" and dyb.owner_matches(a["identity"], snap, a.get("name", "")):
                        matched = dyb._match_work(j, snap.get("works") or [])
                        if matched:
                            ev = {
                                **dict(j.get("receipt") or {}),
                                "mode": "workflow",
                                "task": "",
                                "wf_stage": "done",
                                "url": matched.get("url") or "",
                                "item_id": matched.get("item_id") or "",
                                "post": matched.get("item_id") or "",
                                "evidence": "验证完成后已在创作者中心核实发布成功",
                            }
                            target_st = "stored" if (matched.get("status") == "draft" and j["kind"] == "draft") else "published"
                            with self.tx() as db:
                                db.execute(
                                    "UPDATE social_jobs SET status=?,receipt=?,note='',revision=revision+1,updated=? WHERE id=?",
                                    (target_st, pack(ev), time.time(), jid),
                                )
                                self.event(db, a["id"], jid, "核实发布", ev.get("url") or matched.get("title") or "")
                            if target_st == "published" and j["kind"] == "post":
                                self.schedule_experience_harvest(jid)
                            return {"job": self.job(jid), "verified": True, "message": "已解除暂停，并在抖音创作者中心核实该作品已发布！"}
                except Exception:
                    pass
        elif a["platform"] == "xhs" and a.get("machine"):
            from .. import xhs
            xhs.resume(self.s)
            try:
                computer = self.channels.sessions.computer(a["machine"])
                snap = await xhs.probe(computer, "check_manage", timeout=25)
                if xhs.classify(snap) == "ok" and xhs.owner_matches(a["identity"], snap, a.get("name", "")):
                    norm_t = "".join((j.get("title") or "").split())
                    matched = next((w for w in (snap.get("works") or [])
                                    if norm_t and (norm_t in "".join((w.get("title") or "").split())
                                                   or "".join((w.get("title") or "").split()) in norm_t)), None)
                    if matched:
                        ev = {
                            **dict(j.get("receipt") or {}),
                            "mode": "workflow", "task": "", "wf_stage": "done",
                            "url": matched.get("url") or "", "item_id": matched.get("item_id") or "",
                            "post": matched.get("item_id") or "",
                            "evidence": "验证完成后已在小红书创作者中心核实发布成功",
                        }
                        target_st = "stored" if (matched.get("status") == "draft" and j["kind"] == "draft") else "published"
                        with self.tx() as db:
                            db.execute(
                                "UPDATE social_jobs SET status=?,receipt=?,note='',revision=revision+1,updated=? WHERE id=?",
                                (target_st, pack(ev), time.time(), jid),
                            )
                            self.event(db, a["id"], jid, "核实发布", ev.get("url") or matched.get("title") or "")
                        if target_st == "published" and j["kind"] == "post":
                            self.schedule_experience_harvest(jid)
                        return {"job": self.job(jid), "verified": True, "message": "已解除暂停，并在小红书创作者中心核实该笔记已发布！"}
            except Exception:
                pass
        reopened = self.reopen(jid)
        return {"job": reopened, "verified": False, "message": "已解除风控暂停，未在作品列表检测到该作品，已退回「待精修」可直接点「立即发布」"}

    async def gather_metrics(self, a, now):
        if a["platform"] == "xhs" and a.get("machine"):
            try:
                works = await self.channels.xhs_browser_metrics(a)
                if works:
                    rows = self.s._x("SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' AND updated>=?",
                                     (a["id"], now - 30 * 86400))
                    updated = 0
                    for row in rows:
                        j = job_view(row)
                        norm_t = "".join((j.get("title") or "").split())
                        item_id = (j.get("receipt") or {}).get("item_id") or ""
                        m = next(
                            (w for w in works
                             if (item_id and w.get("item_id") == item_id)
                             or (norm_t and (norm_t in "".join((w.get("title") or "").split())
                                             or "".join((w.get("title") or "").split()) in norm_t))),
                            None,
                        )
                        if not m:
                            continue
                        for k in ("views", "likes", "comments", "favorites"):
                            if isinstance(m.get(k), int) and m[k] >= 0:
                                self.s._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?",
                                          ("$." + k, m[k], j["id"]))
                                updated += 1
                    if updated:
                        self.s.kv_set(f"social_metrics_synced:{a['id']}", now)
                return ""
            except Exception:
                return "小红书笔记数据同步失败，保留已有记录。"
        if a["platform"] != "douyin":
            return ""
        if is_douyin_browser(a):
            try:
                works = await self.channels.douyin_browser_metrics(a)
                if works:
                    from .. import douyin_browser as dyb
                    rows = self.s._x("SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' AND updated>=?",
                                     (a["id"], now - 30 * 86400))
                    updated = 0
                    for row in rows:
                        j = job_view(row)
                        m = dyb._match_work(j, works)
                        if not m:
                            continue
                        for k in ("views", "likes", "comments", "favorites"):
                            if isinstance(m.get(k), int) and m[k] >= 0:
                                self.s._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?",
                                          ("$." + k, m[k], j["id"]))
                                updated += 1
                    if updated:
                        self.s.kv_set(f"social_metrics_synced:{a['id']}", now)
            except Exception:
                return "浏览器视频数据同步失败，保留已有记录。"
            return ""
        if VIDEO_DATA not in self.channels.scopes(a):
            return ""
        rows = self.s._x("SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' AND updated>=?",
                         (a["id"], now-7*86400))
        for row in rows:
            j = job_view(row)
            item_id = j["receipt"].get("item_id")
            if not item_id:
                continue
            if self.account(a["id"])["version"] != a["version"]:
                return ""
            try:
                data = await self.channels.video_data(a, item_id)
                stats = (data or {}).get("statistics", {})
                for k, field in (("likes", "digg_count"), ("views", "play_count"), ("comments", "comment_count")):
                    if isinstance(stats.get(field), int) and stats[field] >= 0:
                        self.s._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?",
                                  ("$."+k, stats[field], j["id"]))
            except Exception:
                return "视频数据同步失败，保留已有记录。"
        return ""

    def _xhs_nurture_summary(self, now: float) -> dict:
        """Collect recent 7-day Xiaohongshu nurture activity & user-approved comment topics for weekly review."""
        try:
            from .. import xhs as _xhs
            s = _xhs.settings(self.s)
            since = now - 7 * 86400
            acts = self.s._x("SELECT kind, COUNT(*) AS n FROM xhs_actions WHERE created_at>=? GROUP BY kind", (since,))
            draft_rows = self.s._x(
                "SELECT status, target_title, substr(text,1,80) AS txt FROM xhs_drafts "
                "WHERE created_at>=? AND kind='comment' ORDER BY created_at DESC LIMIT 15",
                (since,),
            )
            return {
                "当前养号关键词": s.get("keywords") or [],
                "当前养号方向": s.get("nurture_focus") or "",
                "近7天养号互动统计": {r["kind"]: int(r["n"]) for r in acts},
                "近7天评论互动样本": [dict(r) for r in draft_rows],
            }
        except Exception:
            return {}

    async def run_weekly_review(self, aid: str, now: float | None = None, *, auto_apply: bool = True) -> dict:
        """Full closed-loop weekly review:
        1) Sync live metrics (Douyin + XHS),
        2) Scan live web hot trends in the vertical via Exa MCP,
        3) Synthesize AI diagnosis + next-week topics + creation adjustments + XHS nurture direction & hot keywords,
        4) Automatically apply next-week strategy & nurture adjustments so future drafts & sessions ride hot traffic!"""
        now = now or time.time()
        a = self.account(aid)
        warn = await self.gather_metrics(a, now)
        jobs = [job_view(r) for r in self.s._x(
            "SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' ORDER BY updated DESC LIMIT 20",
            (aid,),
        )]
        week_posts = [j for j in jobs if now - j["updated"] < 14 * 86400] or jobs[:6]
        comments = self.s._x(
            "SELECT * FROM social_comments WHERE account=? AND created_at>=? ORDER BY created_at DESC LIMIT 40",
            (aid, now - 14 * 86400),
        )
        xhs_stats = self._xhs_nurture_summary(now) if a["platform"] == "xhs" else {}
        hot_ctx = ""
        try:
            trend_topic = f"2026 {a.get('name', '')} 热门话题 流量趋势 评论痛点 {(a.get('topics') or '').splitlines()[0][:40] if a.get('topics') else ''}".strip()
            res = await asyncio.wait_for(
                research_topic(self.llm, self.s, self.lib.secrets, trend_topic, a["platform"], a.get("persona") or "", ""),
                30,
            )
            hot_ctx = res.get("summary") or ""
        except Exception as e:
            log.warning("weekly review hot-trend scan skipped: %s", type(e).__name__)
        review = await asyncio.wait_for(
            synthesize_weekly_review(
                self.llm, a, week_posts, comments,
                xhs_stats=xhs_stats, hot_trends=hot_ctx, now=now,
            ),
            90,
        )
        review["sync_warning"] = warn or ""
        review["applied_at"] = 0
        self.s.kv_set(f"social_weekly_review:{aid}", review)
        applied = {}
        if auto_apply:
            applied = self.apply_weekly_review(aid, apply_topics=True, apply_creation=True, apply_nurture=True, apply_knowledge=True)
            review = self.s.kv_get(f"social_weekly_review:{aid}") or review
        return {"review": review, "applied": applied}

    def apply_weekly_review(
        self,
        aid: str,
        *,
        apply_topics: bool = True,
        apply_creation: bool = True,
        apply_nurture: bool = True,
        apply_knowledge: bool = True,
    ) -> dict:
        """Apply the latest weekly review to next-week creation direction, topic queue, knowledge base,
        and (for XHS) nurture focus + hot vertical keywords."""
        review = self.s.kv_get(f"social_weekly_review:{aid}") or {}
        if not review:
            raise ValueError("尚未生成周复盘报告，请先点击「立即深度复盘」")
        a = self.account(aid)
        summary: dict = {"topics_added": [], "creation_updated": False, "nurture_updated": False, "knowledge_added": 0}
        now = time.time()

        # 1. Persist next-week creation brief -> automatically injected into compose()
        if apply_creation and (review.get("creation_adjustments") or review.get("hot_trends")):
            lines = []
            if review.get("headline"):
                lines.append("【本周结论】" + review["headline"])
            if review.get("creation_adjustments"):
                lines.append("【下周制作方向调整】\n" + "\n".join(f"- {x}" for x in review["creation_adjustments"]))
            if review.get("hot_trends"):
                lines.append("【可优先结合的本周热点】\n" + "\n".join(f"- {x}" for x in review["hot_trends"][:3]))
            self.s.kv_set(f"social_strategy_brief:{aid}", "\n".join(lines)[:2000])
            summary["creation_updated"] = True

        # 2. Prepend prioritized next-week topics + merge FAQ knowledge without breaking active job fences
        new_topics = [t.strip()[:250] for t in (review.get("next_week_topics") or []) if str(t).strip()] if apply_topics else []
        new_faqs = [q.strip() for q in (review.get("knowledge_additions") or []) if "=>" in str(q)] if apply_knowledge else []
        if new_topics or new_faqs:
            with self.tx() as db:
                row = db.execute("SELECT config FROM social_accounts WHERE id=?", (aid,)).fetchone()
                if row:
                    import json as _json
                    cfg = _json.loads(row["config"])
                    if new_topics:
                        existing = [ln.strip() for ln in (cfg.get("topics") or "").splitlines() if ln.strip()]
                        ex_norms = {"".join(x.split()).casefold() for x in existing}
                        to_add = [t for t in new_topics if "".join(t.split()).casefold() not in ex_norms]
                        if to_add:
                            cfg["topics"] = "\n".join(to_add + existing)[:4800]
                            summary["topics_added"] = to_add
                    if new_faqs:
                        base_k = (cfg.get("knowledge") or "").strip()
                        added_q = [q for q in new_faqs if q.split("=>")[0].strip() not in base_k]
                        if added_q:
                            cfg["knowledge"] = (base_k + "\n" + "\n".join(added_q)).strip()[-38000:]
                            summary["knowledge_added"] = len(added_q)
                    db.execute("UPDATE social_accounts SET config=? WHERE id=?", (pack(cfg), aid))

        # 3. For Xiaohongshu: update nurture_focus + merge hot vertical keywords (filtering out off-topic words!)
        if apply_nurture and a["platform"] == "xhs":
            from .. import xhs as _xhs
            xs = _xhs.settings(self.s)
            changed = False
            focus = (review.get("nurture_focus") or "").strip()
            if focus:
                xs["nurture_focus"] = focus[:600]
                changed = True
            rec_kws = [str(k).strip()[:16] for k in (review.get("nurture_keywords") or []) if 2 <= len(str(k).strip()) <= 16]
            # Strictly filter against OFF_TOPIC_KW_RE so hot-trend refresh NEVER introduces off-vertical noise
            rec_kws = [k for k in rec_kws if not _xhs.OFF_TOPIC_KW_RE.search(k)]
            if rec_kws:
                # Keep core anchor keywords and prioritize newly discovered hot vertical keywords at front
                merged: list[str] = []
                for k in rec_kws + list(xs.get("keywords") or []):
                    if k and k not in merged:
                        merged.append(k)
                    if len(merged) >= 12:
                        break
                xs["keywords"] = merged
                changed = True
            if changed:
                self.s.kv_set("xhs_settings", xs)
                summary["nurture_updated"] = True
                summary["nurture_keywords"] = xs.get("keywords") or []

        review["applied_at"] = now
        review["applied_summary"] = summary
        self.s.kv_set(f"social_weekly_review:{aid}", review)
        with self.tx() as db:
            parts = []
            if summary["topics_added"]:
                parts.append(f"新增 {len(summary['topics_added'])} 个下周热点选题")
            if summary["creation_updated"]:
                parts.append("已更新下周制作方向")
            if summary["nurture_updated"]:
                parts.append("已更新小红书养号热词与互动方向")
            self.event(db, aid, "", "周复盘调整", "、".join(parts) or "已应用复盘建议")
        return summary

    async def daily(self, aid, kind, now):
        a = self.account(aid)
        dt = local(a, now)
        iso_y, iso_w, _ = dt.isocalendar()
        run_day = f"{iso_y}-W{iso_w:02d}" if kind == "report" else str(dt.date())
        rid = identity()
        with self.tx() as db:
            if not db.execute("INSERT OR IGNORE INTO social_runs VALUES (?,?,?,?,?,?)",
                              (rid, aid, kind, run_day, "处理中", now)).rowcount:
                return
        try:
            if kind == "plan":
                due = dt.replace(hour=int(a["slot"][:2]), minute=int(a["slot"][3:]), second=0, microsecond=0)
                if self.report(a, now)["week"] >= a["target"]:
                    result = "本周目标已达到"
                elif due.timestamp() < now - 1800:
                    result = "今日排期已过，未补发"
                else:
                    j = await self.generate(a, "", "", due.timestamp(), daily=True)
                    result = "已生成 " + j["title"]
            else:
                res = await self.run_weekly_review(aid, now, auto_apply=True)
                rv = res.get("review") or {}
                ap = res.get("applied") or {}
                headline = rv.get("headline") or self.report(a, now)["summary"]
                extra = []
                if ap.get("topics_added"):
                    extra.append(f"已补充 {len(ap['topics_added'])} 个下周选题")
                if ap.get("nurture_updated"):
                    extra.append("已同步更新养号热词与方向")
                result = headline + (" · " + "、".join(extra) if extra else "")
                await self.notify(a, result, tab="report", title_hint="本周复盘与下周方向已更新")
        except Exception as e:
            result = str(e)[:140] if type(e) is ValueError else "生成失败，请检查素材与模型"
            await self.notify(a, result)
        self.s.update("social_runs", rid, result=result)

    def schedule_experience_harvest(self, jid: str):
        """Disabled: do not auto-harvest past published posts into account knowledge,
        otherwise specific details from one post (e.g. a hotel or route) leak repetitively into every future post."""
        return

    async def harvest_published_experience(self, jid: str) -> list[str]:
        """Extract concrete reusable tips from a published post and merge into the account knowledge base
        without bumping account version (so active scheduled jobs keep their fence intact)."""
        j = self.job(jid)
        if j.get("kind") != "post" or j.get("status") != "published":
            return []
        receipt = dict(j.get("receipt") or {})
        if receipt.get("experience_learned"):
            return []
        a = self.account(j["account"])
        items = await asyncio.wait_for(extract_published_experience(self.llm, a, j), 35)
        old_k = a.get("knowledge") or ""
        new_k = merge_experience_into_knowledge(old_k, items)
        added = bool(new_k != old_k and items)
        receipt["experience_learned"] = True
        receipt["learned_count"] = len(items) if added else 0
        with self.tx() as db:
            if added:
                row = db.execute("SELECT config FROM social_accounts WHERE id=?", (a["id"],)).fetchone()
                if row:
                    import json as _json
                    cfg = _json.loads(row["config"])
                    cfg["knowledge"] = merge_experience_into_knowledge(cfg.get("knowledge") or "", items)
                    db.execute("UPDATE social_accounts SET config=? WHERE id=?", (pack(cfg), a["id"]))
            db.execute("UPDATE social_jobs SET receipt=? WHERE id=?", (pack(receipt), jid))
            if added:
                self.event(db, a["id"], jid, "沉淀经验", f"已从已发布作品提取 {len(items)} 条实战经验写入知识库")
        return items if added else []

    def spawn(self, key, func, *args):
        if key in self.tasks or len(self.tasks) >= 12:
            return

        async def run():
            try:
                await func(*args)
            except Exception as e:
                log.warning("social worker %s: %s", key, type(e).__name__)
            finally:
                self.tasks.pop(key, None)
        self.tasks[key] = asyncio.create_task(run())

    async def tick(self, now):
        if now - self.last < 10:
            return
        self.last = now
        self.s._x("UPDATE social_jobs SET status='uncertain',revision=revision+1,note='执行中断，需人工核实' "
                  "WHERE status='working' AND claimed<?", (now - 1200,))
        for a in self.accounts():
            if a["paused"]:
                continue
            aid, dt = a["id"], local(a, now)
            done = {row["kind"] for row in self.s._x(
                "SELECT kind FROM social_runs WHERE account=? AND day=?", (aid, str(dt.date())))}
            iso_y, iso_w, _ = dt.isocalendar()
            week_key = f"{iso_y}-W{iso_w:02d}"
            week_done = {row["kind"] for row in self.s._x(
                "SELECT kind FROM social_runs WHERE account=? AND day=?", (aid, week_key))}
            # Silent background metrics refresh every 4 hours (no push noise; skips cleanly if VM busy)
            last_m = float(self.s.kv_get(f"social_metrics_synced:{aid}") or 0)
            if now - last_m >= 4 * 3600 and a["platform"] in ("douyin", "xhs") and a.get("machine"):
                self.spawn("metrics:"+aid, self.gather_metrics, a, now)
            # Weekly deep AI review + auto-adjust next-week creation & nurture direction (Sunday 21:00)
            if dt.weekday() == 6 and dt.hour >= 21 and "report" not in week_done:
                self.spawn("report:"+aid, self.daily, aid, "report", now)
            slot_due = dt.replace(hour=int(a["slot"][:2]), minute=int(a["slot"][3:]), second=0, microsecond=0)
            if ("plan" not in done and a["generate"] and dt.weekday() in a["weekdays"]
                    and a["mode"] != "observe" and now >= slot_due.timestamp()):
                self.spawn("plan:"+aid, self.daily, aid, "plan", now)
            if a["read_comments"]:
                rows = self.s._x("SELECT id FROM social_watches WHERE account=? AND next_poll<=? ORDER BY next_poll LIMIT 1",
                                 (aid, now))
                if rows:
                    self.spawn("sync:"+aid, self.sync, rows[0]["id"])
            if a["platform"] != "douyin" or is_douyin_browser(a) or VIDEO_DATA in self.channels.scopes(a):
                rows = self.s._x("SELECT id FROM social_jobs WHERE account=? AND status='reviewing' AND next_check<=? LIMIT 1", (aid, now))
                if rows:
                    self.spawn("check:"+aid, self.check, rows[0]["id"])
            rows = self.s._x("SELECT id FROM (SELECT id,due,row_number() OVER (PARTITION BY kind ORDER BY due) AS n "
                             "FROM social_jobs WHERE account=? AND status='scheduled' AND due<=?) WHERE n<=8 ORDER BY due",
                             (aid, now))
            if rows:
                self.spawn("send:"+aid, self.drain, rows, now)

    async def drain(self, rows, now):
        for row in rows:
            if await self.execute(row["id"], now):
                break

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

