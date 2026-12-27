"""Durable claims and evidence for the original XHS browser worker."""
import json
import re
import time
import uuid


def migrate(store):
    with store.lock, store.db:
        if getattr(store, "_xhs_migrated", False):
            return
        db = store.db
        cols = {r[1] for r in db.execute("PRAGMA table_info(xhs_drafts)")}
        for name in ("parent_id", "owner_id", "machine", "claim", "claim_day", "social_id"):
            if name not in cols:
                db.execute(f"ALTER TABLE xhs_drafts ADD COLUMN {name} TEXT DEFAULT ''")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS xhs_social_job ON xhs_drafts(social_id) WHERE social_id!=''")
        db.execute("UPDATE xhs_drafts SET status='pending',auto=0 WHERE status='approved' AND auto=1 "
                   "AND (parent_id='' OR owner_id='')")
    store._xhs_migrated = True


def claim(store, d, task_id):
    from ..xhs import day_key, settings
    day, cap = day_key(), int(settings(store)["caps"][d["kind"]])
    with store.lock, store.db:
        return store.db.execute(
            "UPDATE xhs_drafts SET status='sending',claim=?,claim_day=?,decided_at=? "
            "WHERE id=? AND status='approved' AND text=? AND title=? AND media=? AND "
            "(SELECT count(*) FROM xhs_actions WHERE day=? AND kind=?) + "
            "(SELECT count(*) FROM xhs_drafts WHERE claim_day=? AND kind=? AND status IN ('sending','uncertain')) < ?",
            (task_id, day, time.time(), d["id"], d["text"], d["title"], d["media"],
             day, d["kind"], day, d["kind"], cap)).rowcount == 1


def settle(store, did, task_id, status, url="", note=""):
    from ..xhs import day_key
    with store.lock, store.db:
        db = store.db
        if not db.execute("UPDATE xhs_drafts SET status=?, sent_at=?, sent_url=?, note=? "
                          "WHERE id=? AND claim=? AND status=?",
                          (status, time.time() if status == "sent" else None, url[:500], note[:300],
                           did, task_id, "sending" if task_id else "uncertain")).rowcount:
            return False
        if status == "sent":
            db.execute("INSERT INTO xhs_actions(id,day,kind,draft_id,target_url,task_id,created_at) "
                       "SELECT ?,?,kind,id,target_url,claim,? FROM xhs_drafts WHERE id=?",
                       (uuid.uuid4().hex, day_key(), time.time(), did))
        elif status == "uncertain":
            db.execute("UPDATE xhs_drafts SET claim='' WHERE id=?", (did,))
        return True


def parent(snap, url, pid, owner):
    return bool(owner and pid and snap.get("owner") == owner and snap.get("author") == owner
                and snap.get("url", "").split("?")[0] == url.split("?")[0]
                and pid in snap.get("comments", []) and pid not in snap.get("answered", []))


def target(d, snap):
    if d.get("owner_id") and snap.get("owner") != d["owner_id"]:
        return False
    url = snap.get("url", "")
    if d["kind"] == "post":
        return url.startswith("https://creator.xiaohongshu.com/")
    if not url.startswith("https://www.xiaohongshu.com/") or url.split("?")[0] != d["target_url"].split("?")[0]:
        return False
    if d.get("auto") or d["kind"] == "reply":
        return parent(snap, url, d.get("parent_id"), d.get("owner_id")) and snap.get("replying") == d["parent_id"]
    return True


def verified(d, snap):
    own = snap.get("owner")
    if not own or (d.get("owner_id") and d["owner_id"] != own):
        return False
    url = snap.get("url", "").split("?")[0]
    same = lambda t: "".join(t.split()) == "".join(d["text"].split())
    if d["kind"] == "post":
        return (re.fullmatch(r"https://www\.xiaohongshu\.com/explore/[\w-]+", url)
                and own == snap.get("author") and same(snap.get("description", "")))
    return url == d["target_url"].split("?")[0] and any(
        same(r["text"]) and (d["kind"] != "reply" or (d.get("parent_id") and r["parent"] == d["parent_id"]))
        for r in snap.get("mine", []))



def managed(store, machine):
    if not machine or not store._x("SELECT 1 FROM sqlite_master WHERE type='table' AND name='social_accounts'"):
        return False
    return bool(store._x("SELECT 1 FROM social_accounts WHERE platform='xhs' AND json_extract(config,'$.machine')=? LIMIT 1",
                         (machine,)))


def active(store, draft, prompt):
    if not draft.get("social_id"):
        return "仅执行运营中心草稿" not in prompt
    from .queue import allowed
    j = store.get("social_jobs", draft["social_id"])
    if not j or j["status"] not in ("working", "reviewing") or draft["id"] not in prompt:
        return False
    a = store.get("social_accounts", j["account"])
    if not a or a["version"] != j["fence"] or not allowed(json.loads(a["config"]), j["kind"], j["automatic"]):
        return False
    if j["kind"] == "reply":
        c = store.get("social_comments", json.loads(j["origin"])["local"])
        return bool(c and c["status"] == "queued" and c["remote"] == draft["parent_id"])
    return True
