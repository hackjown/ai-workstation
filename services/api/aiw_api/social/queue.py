"""Persistent social outbox. All external writes pass an account fence and an exclusive claim."""
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from .content import Account, Draft, LIMITS, REVIEW, local


def pack(d):
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def key(*parts):
    return hashlib.sha256(pack(parts).encode()).hexdigest()


def job_view(row):
    return {**row, **{n: json.loads(row[n]) for n in ("assets", "metrics", "origin", "receipt")}}


def identity():
    return uuid.uuid4().hex


def allowed(a, kind, automatic=False):
    if a["paused"] or a["mode"] == "observe":
        return False
    if automatic and a["mode"] not in (("auto", "semi") if kind == "reply" else ("auto",)):
        return False
    return kind == "draft" or a["reply" if kind == "reply" else "publish"]


class Queue:
    def __init__(self, store, lib):
        self.s, self.lib = store, lib
        with store.lock, store.db:
            store.db.executescript("""
            CREATE TABLE IF NOT EXISTS social_accounts(
              id TEXT PRIMARY KEY, platform TEXT, identity TEXT, config TEXT, version INTEGER, created_at REAL,
              UNIQUE(platform,identity));
            CREATE TABLE IF NOT EXISTS social_jobs(
              id TEXT PRIMARY KEY, account TEXT, campaign TEXT, kind TEXT, title TEXT, text TEXT,
              script TEXT, source TEXT, topic TEXT, assets TEXT, origin TEXT, receipt TEXT DEFAULT '{}',
              metrics TEXT DEFAULT '{}', fingerprint TEXT UNIQUE, status TEXT, revision INTEGER DEFAULT 1,
              automatic INTEGER DEFAULT 0, due REAL, created_at REAL, updated REAL, claimed REAL, day TEXT,
              fence INTEGER, note TEXT DEFAULT '', next_check REAL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS social_due ON social_jobs(status,due,account);
            CREATE TABLE IF NOT EXISTS social_comments(
              id TEXT PRIMARY KEY, account TEXT, post TEXT, idx INTEGER, remote TEXT, author TEXT, text TEXT,
              category TEXT, suggestion TEXT, synced INTEGER, status TEXT, created_at REAL,
              UNIQUE(account,post,idx,remote));
            CREATE TABLE IF NOT EXISTS social_events(
              id TEXT PRIMARY KEY, created_at REAL, account TEXT, job TEXT, action TEXT, note TEXT);
            CREATE TABLE IF NOT EXISTS social_watches(
              id TEXT PRIMARY KEY, account TEXT, post TEXT, idx INTEGER, cursor INTEGER DEFAULT 0,
              next_poll REAL DEFAULT 0, note TEXT DEFAULT '', created_at REAL, UNIQUE(account,post,idx));
            CREATE TABLE IF NOT EXISTS social_runs(
              id TEXT PRIMARY KEY, account TEXT, kind TEXT, day TEXT, result TEXT, created_at REAL,
              UNIQUE(account,kind,day));
            """)

    @contextmanager
    def tx(self):
        with self.s.lock, self.s.db:
            self.s.db.execute("BEGIN IMMEDIATE")
            yield self.s.db

    @staticmethod
    def event(db, aid, jid, action, note=""):
        db.execute("INSERT INTO social_events VALUES(?,?,?,?,?,?)",
                   (identity(), time.time(), aid, jid, action, note[:250]))

    def account(self, aid):
        r = self.s.get("social_accounts", aid)
        if not r:
            raise ValueError("找不到账号")
        cfg = {"video_seconds": 30, "persona_photos": [], "video_style": "auto", "voice_profile": "male"}
        cfg.update(json.loads(r["config"]))
        return dict(cfg, id=aid, version=r["version"])

    def accounts(self):
        return [self.account(r["id"]) for r in self.s._x("SELECT id FROM social_accounts ORDER BY created_at")]

    def configure(self, data: Account, aid=None, version=None):
        self.lib.check(data.assets)
        self.lib.check(data.persona_photos)
        if any(not k.endswith(".jpg") for k in data.persona_photos):
            raise ValueError("真人出镜照片仅支持图片格式")
        if not data.identity:
            raise ValueError("请填写平台账号标识")
        if data.platform in ("xhs", "douyin") and data.machine and not self.s.get("machines", data.machine):
            raise ValueError("请选择已登记的电脑")
        with self.tx() as db:
            cfg = pack(data.model_dump())
            if aid:
                if not db.execute("UPDATE social_accounts SET config=?,version=version+1 "
                                  "WHERE id=? AND version=? AND platform=? AND identity=?",
                                  (cfg, aid, version, data.platform, data.identity)).rowcount:
                    raise ValueError("配置已变化或账号标识不一致，请刷新")
                # Never allow a permission change to revive a previously queued write.
                db.execute("UPDATE social_jobs SET status='pending',automatic=0,note='账号策略变化，请重新审核' "
                           "WHERE account=? AND status='scheduled'", (aid,))
                db.execute("UPDATE social_jobs SET revision=revision+1,automatic=0 "
                           "WHERE account=? AND status IN ('pending','manual','failed')", (aid,))
            else:
                aid = identity()
                try:
                    db.execute("INSERT INTO social_accounts VALUES (?,?,?,?,1,?)",
                               (aid, data.platform, data.identity, cfg, time.time()))
                except sqlite3.IntegrityError:
                    raise ValueError("此账号已经绑定")
            if data.platform == "douyin" and data.machine and data.read_comments:
                if not db.execute("SELECT 1 FROM social_watches WHERE account=? LIMIT 1", (aid,)).fetchone():
                    db.execute("INSERT OR IGNORE INTO social_watches(id,account,post,idx,created_at) VALUES(?,?,?,?,?)",
                               (identity(), aid, "all", 0, time.time()))
            self.event(db, aid, "", "配置更新", data.mode)
        return self.account(aid)

    def job(self, jid):
        row = self.s.get("social_jobs", jid)
        if not row:
            raise ValueError("找不到内容")
        return job_view(row)

    def validate(self, a, kind, d):
        self.lib.check(d["assets"])
        if kind == "reply":
            if a["mode"] == "observe":
                raise ValueError("观察模式仅查看和拟回复")
            if len(d["text"]) > 180 or d["assets"]:
                raise ValueError("回复限纯文字 180 字")
        else:
            title, body = LIMITS[a["platform"]]
            if not d["title"] or len(d["title"]) > title or len(d["text"]) > body:
                raise ValueError(f"标题限 1–{title} 字，正文限 {body} 字")
            if kind == "draft" and not (a["platform"] == "wechat" or (a["platform"] in ("douyin", "xhs") and a.get("machine"))):
                raise ValueError("仅微信、抖音个人号或小红书（浏览器模式）支持远端草稿箱")

    @staticmethod
    def fingerprint(aid, kind, d, origin):
        if kind == "reply":
            return key(aid, kind, origin["post"], origin["index"], origin["comment"])
        if any(asset.endswith(".mp4") for asset in d["assets"]):
            return key(aid, kind, d["assets"])
        return key(aid, kind, d["title"], d["text"], d["assets"])

    def create(self, a, content, kind="post", origin=None, campaign=None, auto=False):
        origin = origin or {}
        d = Draft.model_validate(content).model_dump()
        self.validate(a, kind, d)
        now, jid = time.time(), identity()
        auto = bool(auto and allowed(a, kind, True) and not REVIEW.search(d["title"] + d["text"])
                    and (kind == "reply" or (a["platform"] != "xhs" or a["machine"]) and d["assets"]))
        status = "scheduled" if auto else "pending"
        fp = self.fingerprint(a["id"], kind, d, origin)
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM social_accounts WHERE id=? AND version=?", (a["id"], a["version"])).fetchone():
                raise ValueError("账号策略已更新")
            if kind == "reply":
                if not db.execute("UPDATE social_comments SET status='queued' WHERE id=? AND account=? AND status='open'",
                                  (origin["local"], a["id"])).rowcount:
                    raise ValueError("此评论已经处理")
            try:
                db.execute("""INSERT INTO social_jobs
                  (id,account,campaign,kind,title,text,script,source,topic,assets,origin,fingerprint,status,automatic,
                   due,created_at,updated,fence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (jid, a["id"], campaign or jid, kind, d["title"], d["text"], d["script"], d["source"],
                   d["topic"], pack(d["assets"]), pack(origin), fp, status, int(auto), d["due"] or now, now, now, a["version"]))
            except sqlite3.IntegrityError:
                raise ValueError("该账号已有相同内容，已阻止重复投递")
            self.event(db, a["id"], jid, status, "规则自动批准" if auto else "等待审核")
        return self.job(jid)

    def edit(self, jid, rev, d: Draft):
        j = self.job(jid)
        a = self.account(j["account"])
        data = d.model_dump()
        self.validate(a, j["kind"], data)
        fp = self.fingerprint(a["id"], j["kind"], data, j["origin"])
        with self.tx() as db:
            try:
                n = db.execute("""UPDATE social_jobs SET title=?,text=?,script=?,topic=?,source=?,assets=?,due=?,
                    status='pending',automatic=0,revision=revision+1,updated=?,fingerprint=?,receipt='{}',note=''
                    WHERE id=? AND revision=? AND status IN ('pending','scheduled','manual','failed')""",
                    (d.title, d.text, d.script, d.topic, d.source, pack(d.assets), d.due or time.time(),
                     time.time(), fp, jid, rev)).rowcount
            except sqlite3.IntegrityError:
                raise ValueError("内容重复")
            if n != 1:
                raise ValueError("版本或状态已变化，不能覆盖")
            self.event(db, a["id"], jid, "重新送审")
        return self.job(jid)

    def decide(self, items, action):
        if not 1 <= len(items) <= 100:
            raise ValueError("请选择 1 至 100 条")
        with self.tx() as db:
            for item in items:
                row = db.execute("SELECT * FROM social_jobs WHERE id=? AND revision=?", (item.id, item.revision)).fetchone()
                if not row or row["status"] not in ("pending", "scheduled", "failed", "manual"):
                    raise ValueError("列表已变化，请刷新后重新操作")
                j = job_view(dict(row))
                acc = db.execute("SELECT * FROM social_accounts WHERE id=?", (j["account"],)).fetchone()
                a = json.loads(acc["config"])
                if action == "approve":
                    if j["status"] == "scheduled" or not allowed(a, j["kind"]):
                        raise ValueError("请先开启账号相应权限，或取消暂停")
                    status = "scheduled"
                elif action == "cancel":
                    status = "cancelled"
                else:
                    raise ValueError("未知审核动作")
                db.execute("UPDATE social_jobs SET status=?,revision=revision+1,automatic=0,updated=?,note='',fence=? WHERE id=?",
                           (status, time.time(), acc["version"], j["id"]))
                if status == "cancelled":
                    db.execute("UPDATE social_jobs SET fingerprint=NULL WHERE id=?", (j["id"],))
                    if j["kind"] == "reply":
                        db.execute("UPDATE social_comments SET status='open' WHERE id=? AND status='queued'", (j["origin"]["local"],))
                self.event(db, j["account"], j["id"], status)

    def claim(self, jid, now):
        with self.tx() as db:
            row = db.execute("""SELECT j.*,a.config,a.version FROM social_jobs j JOIN social_accounts a ON a.id=j.account
                WHERE j.id=? AND j.status='scheduled' AND j.due<=? AND j.fence=a.version""", (jid, now)).fetchone()
            if not row:
                return False
            a = json.loads(row["config"])
            if not allowed(a, row["kind"], row["automatic"]):
                return False
            day = local(a, now).date().isoformat()
            if now - row["due"] > 6 * 3600:
                db.execute("UPDATE social_jobs SET status='pending',note='错过排期，请重新安排',revision=revision+1 WHERE id=?", (jid,))
                return False
            count = db.execute("""SELECT count(*) FROM social_jobs WHERE account=? AND day=? AND kind=?
                AND status IN ('working','reviewing','uncertain','published','stored')""",
                (row["account"], day, row["kind"])).fetchone()[0]
            if count >= a["reply_cap" if row["kind"] == "reply" else "post_cap"]:
                db.execute("UPDATE social_jobs SET note='已达每日限额，等待重新排期' WHERE id=?", (jid,))
                return False
            if db.execute("SELECT 1 FROM social_jobs WHERE account=? AND status='working'", (row["account"],)).fetchone():
                return False
            db.execute("UPDATE social_jobs SET status='working',claimed=?,day=?,updated=?,revision=revision+1 WHERE id=?",
                       (now, day, now, jid))
            self.event(db, row["account"], jid, "working")
            return True

    def finish(self, jid, before, status, evidence=None, note="", revision=None):
        with self.tx() as db:
            row = db.execute("SELECT * FROM social_jobs WHERE id=? AND status=?", (jid, before)).fetchone()
            if not row or (revision is not None and row["revision"] != revision):
                return False
            receipt = json.loads(row["receipt"])
            receipt.update(evidence or {})
            now = time.time()
            db.execute("""UPDATE social_jobs SET status=?,receipt=?,note=?,updated=?,next_check=?,revision=revision+1
                          WHERE id=?""", (status, pack(receipt), note[:250], now, now+90, jid))
            if row["kind"] == "reply" and status == "published":
                db.execute("UPDATE social_comments SET status='answered' WHERE id=?", (json.loads(row["origin"])["local"],))
            self.event(db, row["account"], jid, status, note or receipt.get("evidence", ""))
            return True

