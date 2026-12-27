"""Scheduled operating loop. Reading, suggesting, approving and submitting are separate steps."""
import asyncio
import logging
import re
import time
from collections import Counter

from .assets import Library
from .channels import Channels, Manual, Rejected, VIDEO_DATA, is_douyin_browser
from .content import classify, compose, local, agenda
from .queue import Queue, allowed, pack, identity, job_view

log = logging.getLogger("aiw.social")


class Social(Queue):
    def __init__(self, store, box, sessions, root, studio, llm, notifier):
        super().__init__(store, Library(root, studio))
        self.channels = Channels(store, box, sessions, self.lib)
        self.llm, self.notifier = llm, notifier
        self.tasks = {}
        self.last = 0

    def public(self, a):
        c = self.channels.credentials(a)
        browser = is_douyin_browser(a)
        scopes = sorted(self.channels.scopes(a)) if a["platform"] == "douyin" and not browser else []
        guard_pause = None
        if browser:
            from .. import douyin_browser as dyb
            guard_pause = dyb.pause_state(self.s)
        return {**a, "bound": bool(a["machine"]) if (a["platform"] == "xhs" or browser) else bool(c),
                "scopes": ",".join(scopes), "expires": c.get("expires", 0),
                "authorized": True if browser else bool(c.get("refresh") or c.get("token")),
                "browser_mode": browser,
                "guard_paused": bool(guard_pause),
                "guard_reason": (guard_pause or {}).get("reason", "")}

    async def notify(self, a, note):
        if self.notifier:
            try:
                await self.notifier.notify("social", "运营中心 · " + a["name"], note[:180], deep="social/" + a["id"])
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
        return {"day": str(today), "counts": counts, "week": len(week), "target": a["target"],
                "metrics": metrics, "summary": tip, "ranking": ranking[:12], "trends": trends}

    async def generate(self, a, topic, source, due, campaign=None, daily=False):
        if a["paused"] or a["mode"] == "observe":
            raise ValueError("请退出观察模式并解除暂停")
        report = self.report(a, time.time())
        if not topic:
            ranking = report["ranking"]
            if not ranking or (daily and ranking[0]["score"] < 0):
                raise ValueError("请补充未覆盖的选题")
            topic = ranking[0]["topic"]
        d = await asyncio.wait_for(compose(self.llm, a, topic, source, report["summary"]), 120)
        d["due"] = due
        if self.account(a["id"])["version"] != a["version"]:
            raise ValueError("账号策略已更新")
        render_err = ""
        if a["render"]:
            try:
                d["assets"] = [await self.lib.render(
                    a["platform"], d["title"], d["script"] or d["text"],
                    video_seconds=int(a.get("video_seconds") or 30),
                    persona_photos=a.get("persona_photos") or [],
                )]
            except Exception as e:
                log.warning("social render failed for %s (%s): %s", a["name"], a["platform"], e)
                render_err = str(e)[:180] or type(e).__name__
                # Keep the generated copy & script as a pending draft so the user doesn't lose it
                daily = False
        j = self.create(a, d, campaign=campaign, auto=daily)
        if render_err:
            self.s.update("social_jobs", j["id"], note=f"文案已生成，但自动生成素材失败（{render_err}），请手动上传素材或检查生视频服务")
            j = self.job(j["id"])
        await self.notify(a, "新稿已排期" if j["automatic"] else ("新稿待审核（素材生成失败）" if render_err else "新稿待审核"))
        return j

    async def gather_metrics(self, a, now):
        if a["platform"] != "douyin":
            return
        if is_douyin_browser(a):
            try:
                works = await self.channels.douyin_browser_metrics(a)
                if works:
                    from .. import douyin_browser as dyb
                    rows = self.s._x("SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' AND updated>=?",
                                     (a["id"], now - 7 * 86400))
                    for row in rows:
                        j = job_view(row)
                        m = dyb._match_work(j, works)
                        if not m:
                            continue
                        for k in ("views", "likes", "comments", "favorites"):
                            if isinstance(m.get(k), int) and m[k] >= 0:
                                self.s._x("UPDATE social_jobs SET metrics=json_set(metrics,?,?) WHERE id=?",
                                          ("$." + k, m[k], j["id"]))
            except Exception:
                return "浏览器视频数据同步失败，保留已有记录。"
            return ""
        if VIDEO_DATA not in self.channels.scopes(a):
            return
        rows = self.s._x("SELECT * FROM social_jobs WHERE account=? AND kind='post' AND status='published' AND updated>=?",
                         (a["id"], now-7*86400))
        for row in rows:
            j = job_view(row)
            item_id = j["receipt"].get("item_id")
            if not item_id:
                continue
            if self.account(a["id"])["version"] != a["version"]:
                return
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

    async def daily(self, aid, kind, now):
        a = self.account(aid)
        dt = local(a, now)
        day = str(dt.date())
        rid = identity()
        with self.tx() as db:
            if not db.execute("INSERT OR IGNORE INTO social_runs VALUES (?,?,?,?,?,?)",
                              (rid, aid, kind, day, "处理中", now)).rowcount:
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
                warning = await self.gather_metrics(a, now)
                result = self.report(a, now)["summary"] + (warning or "")
                await self.notify(a, result)
        except Exception as e:
            result = str(e)[:140] if type(e) is ValueError else "生成失败，请检查素材与模型"
            await self.notify(a, result)
        self.s.update("social_runs", rid, result=result)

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
            if dt.hour >= 22 and "report" not in done:
                self.spawn("report:"+aid, self.daily, aid, "report", now)
            if "plan" not in done and a["generate"] and dt.weekday() in a["weekdays"] and a["mode"] != "observe":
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

