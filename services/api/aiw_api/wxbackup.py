"""v4.0.94 微信加密备份到 115 网盘：服务端只做「115 连接器 + 代调 115 上传接口 + 存小清单」，不碰文件字节。

分工
  iPhone（apps/ios/Sources/WxBackup*.swift）：读微信数据容器（只读）→ 数据库用 sqlite3_backup 做一致性快照 → 流式
  AES-256-GCM 加密到临时文件（一次一个文件）并算出密文 SHA1 / preid / 大小 → 调下面的接口 → 自己把密文分片 PUT 到阿里云 OSS
  → 传完删临时文件。服务器硬盘上不落任何微信数据（明文和密文都不落），只有 115 cookie（SecretBox 加密）和
  wxbackup_files 这张小表（blob 名、密文大小/SHA1、pick_code、file_id；没有明文路径和文件名）。

接口（都要 aiw API token）
  GET    /api/wxbackup/status                 连接器 + 手机上报的进度/上次成功/失败原因 + 已传文件统计（网页设置只读展示）
  POST   /api/wxbackup/115/login              {app?} 开始扫码 -> {uid, qrcode, qrcode_png(data URI), app, app_label}
  GET    /api/wxbackup/115/login/{uid}        轮询（会挂起最多 ~25 s）-> {status: waiting|scanned|ok|expired|canceled, account?}
  GET    /api/wxbackup/115/account?refresh=1   账号名、VIP、空间；顺带检查 cookie（失效 -> 连接器 needs_reauth 标红）
  DELETE /api/wxbackup/115                    断开（删 cookie；也可以在 /api/connections/pan115 删）
  POST   /api/wxbackup/115/init               {name, size, sha1, preid?, folder?, sign_key?, sign_val?}
         -> {status:"done", pick_code, file_id}                         115 秒传命中，已记账
         -> {status:"sign_check", sign_key, sign_check:"起-止"}          手机算密文该字节范围的 SHA1 后带 sign_key/sign_val 再调一次
         -> {status:"upload", bucket, object, callback, callback_var, endpoint, token:{STS}, pick_code}
  POST   /api/wxbackup/115/token              新的 OSS STS（快过期/已过期时手机来换）
  POST   /api/wxbackup/115/resume             {bucket, object, upload_id} 续传：给新 STS + endpoint，手机自己 ListParts 接着传
  POST   /api/wxbackup/115/complete           {name, size, sha1, callback:<OSS 回调返回的 115 JSON>} -> 记账 {pick_code, file_id}
  POST   /api/wxbackup/115/delete             {names:[blob…]} 删旧的数据库快照 / 旧清单（只删这张表里记过的文件，不会碰用户别的文件）
  POST   /api/wxbackup/report                 手机上报状态（进度、当前文件、速度、上次成功、失败原因、条件）

115 返回「登录失效」时：连接器状态改 needs_reauth（设置里标红 + 推送一次），接口回 409 + 中文原因；手机停下等重新扫码，
已传的文件和分片都留着，扫码后从断点继续。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import re
import time
from typing import Any, Optional

import httpx
from fastapi import Body, Depends, HTTPException

from . import pan115 as P

log = logging.getLogger("aiw.wxbackup")
CID = "pan115"
SECRET = "pan115_cookie"
DEFAULT_FOLDER = "aiw 微信备份"
REPORT_KEY = "wxbackup_device"
DIRS_KEY = "wxbackup_dirs"
BLOB_RE = re.compile(r"^[0-9a-f]{40}\.awb$")
MANIFEST_RE = re.compile(r"^manifest-\d{8}T\d{6}\.awb$")
BAD_DIR_CH = re.compile(r'[\\:*?"<>|\x00-\x1f]')
QR_TTL = 300
REPORT_KEYS = ("device", "enabled", "state", "phase", "progress", "current", "speed_bps", "last_success", "last_error",
               "last_run_at", "kcv", "scope", "folder", "lock_only", "conditions", "app_found", "accounts", "version",
               "paused", "pending_files", "next_reason", "uploaded_total", "manifest")


def ensure_table(store) -> None:
    store._x("CREATE TABLE IF NOT EXISTS wxbackup_files (name TEXT PRIMARY KEY, kind TEXT, size INTEGER, sha1 TEXT, "
             "pick_code TEXT, file_id TEXT, cid TEXT, folder TEXT, created_at REAL, deleted_at REAL)")


def clean_folder(folder: str) -> str:
    f = (folder or DEFAULT_FOLDER).strip().strip("/")
    parts = [p.strip() for p in f.split("/") if p.strip()]
    if not parts or len(parts) > 4 or any(p in (".", "..") or BAD_DIR_CH.search(p) or len(p) > 60 for p in parts):
        raise HTTPException(400, "115 目录名不合法（最多 4 级，不能有 \\ : * ? \" < > |）")
    return "/".join(parts)


def kind_of(name: str) -> str:
    if BLOB_RE.match(name or ""):
        return "blob"
    if MANIFEST_RE.match(name or ""):
        return "manifest"
    raise HTTPException(400, "文件名不合法（只接受加密后的 blob 名或清单名）")


def target_path(folder: str, name: str) -> str:
    return f"/{folder}/manifests" if kind_of(name) == "manifest" else f"/{folder}/{name[:2]}"


class WxBackup:
    def __init__(self, store, secrets, conns, notifier=None):
        self.store, self.secrets, self.conns, self.notifier = store, secrets, conns, notifier
        self.qr: dict[str, dict] = {}
        self._upinfo: dict[str, dict] = {}
        self._oss_tok: dict[str, tuple[dict, float]] = {}   # uid -> (token_dict, expires_at_epoch)
        self._oss_ep: dict[str, tuple[str, float]] = {}     # uid -> (endpoint, expires_at_epoch)
        self._dir_lock = asyncio.Lock()
        self._tok_lock = asyncio.Lock()
        self._http: Optional[httpx.AsyncClient] = None
        ensure_table(store)

    def _shared_http(self) -> Optional[httpx.AsyncClient]:
        if P.TRANSPORT is not None:
            return None
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=30,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=24, max_keepalive_connections=16, keepalive_expiry=60),
            )
        return self._http

    @staticmethod
    def _parse_exp(exp_str: str) -> float:
        s = (exp_str or "").strip()
        if s:
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                return datetime.fromisoformat(s).timestamp()
            except ValueError:
                pass
        return time.time() + 1800.0

    def _clear_caches(self) -> None:
        self._upinfo.clear()
        self._oss_tok.clear()
        self._oss_ep.clear()

    # -------------------------------------------------------------- connector record
    def record(self) -> Optional[dict]:
        return self.conns.get(CID)

    def cookie(self) -> dict:
        return self.secrets.get_json(SECRET) or {}

    def client(self) -> P.Pan115:
        ck = self.cookie()
        if not ck.get("UID"):
            raise HTTPException(409, "还没连接 115 网盘：设置 › 连接器 › 115 网盘 › 扫码登录")
        cli = P.Pan115({k: ck.get(k, "") for k in ("UID", "CID", "SEID", "KID")}, http_client=self._shared_http())
        cli._upinfo = self._upinfo.get(ck["UID"])
        return cli

    def _keep_upinfo(self, cli: P.Pan115):
        if cli._upinfo and cli.cookie.get("UID"):
            self._upinfo[cli.cookie["UID"]] = cli._upinfo

    def mark_auth_failed(self, msg: str):
        rec = self.record()
        if rec:
            self.conns.set_status(CID, "needs_reauth", msg[:120] or "115 登录已失效，请重新扫码")
        self._clear_caches()

    def public(self) -> Optional[dict]:
        rec = self.record()
        if not rec:
            return None
        return {k: rec.get(k) for k in ("id", "name", "status", "status_msg", "account", "login_app", "login_app_label",
                                       "space_total", "space_remain", "space_used", "checked_at", "connected_at")}

    async def _call(self, coro_fn):
        cli = self.client()
        try:
            out = await coro_fn(cli)
        except P.Pan115AuthError as e:
            self.mark_auth_failed(str(e))
            raise HTTPException(409, str(e)) from None
        except P.Pan115Error as e:
            raise HTTPException(502, str(e)) from None
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 - network
            raise HTTPException(502, f"连不上 115：{type(e).__name__}") from None
        self._keep_upinfo(cli)
        rec = self.record()
        if rec and rec.get("status") != "ok":
            self.conns.set_status(CID, "ok", "")
        return out

    # -------------------------------------------------------------- QR login
    async def login_start(self, app: str = "") -> dict:
        try:
            app = P.Pan115.check_app(app or P.DEFAULT_LOGIN_APP)
            sess = await P.Pan115().qr_token()
        except P.Pan115Error as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"连不上 115：{type(e).__name__}") from None
        now = time.time()
        self.qr = {u: s for u, s in self.qr.items() if now - s["created"] < QR_TTL}
        self.qr[sess["uid"]] = {**sess, "app": app, "created": now}
        png = ""
        try:
            import segno
            png = segno.make(sess["qrcode"], error="m").png_data_uri(scale=6, border=2)
        except Exception as e:  # noqa: BLE001
            log.warning("qr render: %s", type(e).__name__)
        return {"uid": sess["uid"], "qrcode": sess["qrcode"], "qrcode_png": png, "app": app,
                "app_label": P.LOGIN_APPS[app], "expires_in": QR_TTL}

    async def login_poll(self, uid: str) -> dict:
        s = self.qr.get(uid)
        if not s or time.time() - s["created"] > QR_TTL:
            return {"status": "expired", "message": "二维码过期了，重新获取一个"}
        try:
            st = await P.Pan115().qr_status(s["uid"], s["time"], s["sign"])
        except P.Pan115Error as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"status": "waiting", "message": f"网络：{type(e).__name__}"}
        code = st["status"]
        if code == 0:
            return {"status": "waiting"}
        if code == 1:
            return {"status": "scanned", "message": "已扫码，请在 115 App 里点「确认登录」"}
        if code == -1:
            self.qr.pop(uid, None)
            return {"status": "expired", "message": "二维码过期了，重新获取一个"}
        if code == -2:
            self.qr.pop(uid, None)
            return {"status": "canceled", "message": "已在 115 App 里取消"}
        if code != 2:
            return {"status": "waiting", "message": st.get("msg") or ""}
        cli = P.Pan115()
        try:
            got = await cli.qr_login(uid, s["app"])
        except P.Pan115Error as e:
            self.qr.pop(uid, None)
            return {"status": "error", "message": str(e)}
        self.qr.pop(uid, None)
        self.secrets.put_json(SECRET, {**got["cookie"], "login_app": s["app"], "at": time.time()})
        self._clear_caches()
        rec = self.record() or {"id": CID, "connector": CID, "name": "115 网盘", "method": "qr_cookie",
                                "created_at": time.time()}
        rec.update(status="ok", status_msg="", method="qr_cookie", secret_names=[SECRET], login_app=s["app"],
                   login_app_label=P.LOGIN_APPS[s["app"]], connected_at=time.time(),
                   account={"user_id": got["user_id"], "user_name": got["user_name"], "is_vip": got["is_vip"]})
        self.conns.save(rec)
        try:   # 空间信息（拿不到也算登录成功）
            await self.account(refresh=True)
        except HTTPException:
            pass
        return {"status": "ok", "account": self.public()}

    async def account(self, refresh: bool = True) -> Optional[dict]:
        if not self.record():
            return None
        if refresh:
            info = await self._call(lambda c: c.account())
            rec = self.record() or {}
            acc = dict(rec.get("account") or {})
            for k in ("user_name", "user_id", "is_vip"):
                if info.get(k) not in (None, ""):
                    acc[k] = info[k]
            rec.update(account=acc, space_total=info["space_total"], space_remain=info["space_remain"],
                       space_used=info["space_used"], checked_at=time.time())
            self.conns.save(rec)
        return self.public()

    async def disconnect(self) -> bool:
        self.secrets.delete(SECRET)
        self._clear_caches()
        return await self.conns.disconnect(CID)

    # -------------------------------------------------------------- dirs
    async def _cid(self, cli: P.Pan115, path: str, fresh: bool = False) -> int:
        async with self._dir_lock:
            cache = dict(self.store.kv_get(DIRS_KEY, {}) or {})
            before = dict(cache)
            if fresh:
                cache = {k: v for k, v in cache.items() if not path.startswith(k) and not k.startswith(path)}
            cid = await cli.ensure_dirs(path, cache)
            if cache != before:
                self.store.kv_set(DIRS_KEY, cache)
            return cid

    async def _oss_creds(self, cli: P.Pan115, *, force: bool = False) -> tuple[dict, str]:
        uid = cli.cookie.get("UID") or "_"
        now = time.time()
        tok_entry = self._oss_tok.get(uid)
        ep_entry = self._oss_ep.get(uid)
        if not force and tok_entry and tok_entry[1] - now > 300 and ep_entry and ep_entry[1] > now:
            return tok_entry[0], ep_entry[0]
        async with self._tok_lock:
            now = time.time()
            tok_entry = self._oss_tok.get(uid)
            ep_entry = self._oss_ep.get(uid)
            if not force and tok_entry and tok_entry[1] - now > 300:
                tok = tok_entry[0]
            else:
                tok = await cli.oss_token()
                self._oss_tok[uid] = (tok, self._parse_exp(tok.get("expiration", "")))
            if not force and ep_entry and ep_entry[1] > now:
                ep = ep_entry[0]
            else:
                ep = await cli.oss_endpoint()
                self._oss_ep[uid] = (ep, now + 3600.0)
            return tok, ep

    # -------------------------------------------------------------- upload
    async def init(self, body: dict) -> dict:
        name = str(body.get("name") or "")
        kind = kind_of(name)
        folder = clean_folder(str(body.get("folder") or DEFAULT_FOLDER))
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError):
            raise HTTPException(400, "size 不对") from None
        sha1 = str(body.get("sha1") or "").upper()
        if size < 0 or not re.fullmatch(r"[0-9A-F]{40}", sha1):
            raise HTTPException(400, "sha1/size 不对")
        sign_key, sign_val = str(body.get("sign_key") or ""), str(body.get("sign_val") or "")
        path = target_path(folder, name)

        async def run(cli: P.Pan115):
            cid = await self._cid(cli, path)
            try:
                r = await cli.init_upload(filename=name, filesize=size, sha1=sha1, cid=cid, sign_key=sign_key,
                                          sign_val=sign_val)
            except P.Pan115AuthError:
                raise
            except P.Pan115Error as e:
                if "目录" not in str(e) and "target" not in str(e).lower():
                    raise
                cid = await self._cid(cli, path, fresh=True)   # 目录被用户删了：重建一次
                r = await cli.init_upload(filename=name, filesize=size, sha1=sha1, cid=cid, sign_key=sign_key,
                                          sign_val=sign_val)
            r["cid"] = str(cid)
            if r["status"] == "upload":
                tok, ep = await self._oss_creds(cli, force=False)
                r["token"] = tok
                r["endpoint"] = ep
            return r

        r = await self._call(run)
        if r["status"] == "done":
            self._record(name, kind, size, sha1, r.get("pick_code", ""), r.get("file_id", ""), r["cid"], folder)
            r["rapid"] = True
        return r

    async def token(self) -> dict:
        async def run(cli):
            tok, ep = await self._oss_creds(cli, force=True)
            return {"token": tok, "endpoint": ep}
        return await self._call(run)

    def _record(self, name, kind, size, sha1, pick_code, file_id, cid, folder):
        self.store._x("INSERT OR REPLACE INTO wxbackup_files (name, kind, size, sha1, pick_code, file_id, cid, folder, "
                      "created_at, deleted_at) VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                      (name, kind, int(size), sha1, pick_code or "", str(file_id or ""), str(cid or ""), folder,
                       time.time()))

    async def complete(self, body: dict) -> dict:
        name = str(body.get("name") or "")
        kind = kind_of(name)
        folder = clean_folder(str(body.get("folder") or DEFAULT_FOLDER))
        cb = body.get("callback")
        if isinstance(cb, str):
            import json as _j
            try:
                cb = _j.loads(cb)
            except ValueError:
                cb = {}
        cb = cb if isinstance(cb, dict) else {}
        if not P._ok(cb):
            msg = str(cb.get("message") or cb.get("error") or "115 回调没有成功")
            if P._looks_auth_fail(cb):
                self.mark_auth_failed(msg)
                raise HTTPException(409, msg)
            raise HTTPException(502, f"115 没有确认这个文件：{msg}")
        d = cb.get("data") or {}
        pick = str(d.get("pick_code") or d.get("pickcode") or body.get("pick_code") or "")
        fid = str(d.get("file_id") or d.get("fileid") or "")
        sha1 = str(d.get("sha1") or body.get("sha1") or "").upper()
        if body.get("sha1") and d.get("sha1") and str(d["sha1"]).upper() != str(body["sha1"]).upper():
            raise HTTPException(502, "115 收到的文件 SHA1 和手机算的不一致")
        try:
            size = int(d.get("file_size") or body.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        self._record(name, kind, size, sha1, pick, fid, str(d.get("cid") or body.get("cid") or ""), folder)
        return {"ok": True, "pick_code": pick, "file_id": fid}

    async def delete(self, names: list[str]) -> dict:
        names = [n for n in names if isinstance(n, str) and (BLOB_RE.match(n) or MANIFEST_RE.match(n))]
        if not names:
            return {"deleted": 0}
        rows = []
        for n in names[:200]:
            r = self.store._x("SELECT * FROM wxbackup_files WHERE name=? AND deleted_at IS NULL", (n,))
            if r:
                rows.append(r[0])
        ids = [r["file_id"] for r in rows if r.get("file_id")]
        if ids:
            await self._call(lambda c: c.delete(ids))
        now = time.time()
        for r in rows:
            if r.get("file_id"):
                self.store._x("UPDATE wxbackup_files SET deleted_at=? WHERE name=?", (now, r["name"]))
        return {"deleted": len(ids), "skipped": [r["name"] for r in rows if not r.get("file_id")]}

    # -------------------------------------------------------------- status
    def report(self, body: dict) -> dict:
        rep = {k: body[k] for k in REPORT_KEYS if k in body}
        if isinstance(rep.get("last_error"), str):
            rep["last_error"] = rep["last_error"][:300]
        if isinstance(rep.get("current"), str):
            rep["current"] = rep["current"][:120]
        rep["received_at"] = time.time()
        self.store.kv_set(REPORT_KEY, rep)
        return {"ok": True}

    def status(self) -> dict:
        r = self.store._x("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS b, MAX(created_at) AS last FROM wxbackup_files "
                          "WHERE deleted_at IS NULL")
        row = r[0] if r else {}
        return {"connector": self.public(), "device": self.store.kv_get(REPORT_KEY, None),
                "files": {"count": int(row.get("n") or 0), "bytes": int(row.get("b") or 0), "last": row.get("last")},
                "login_apps": [{"id": k, "label": v} for k, v in P.LOGIN_APPS.items()],
                "default_login_app": P.DEFAULT_LOGIN_APP, "default_folder": DEFAULT_FOLDER}


def mount(app, store, secrets, notifier, auth, conns=None) -> WxBackup:
    if conns is None:
        conns = getattr(app.state, "connections", None)
    if conns is None:
        from .oauth import manager
        conns = manager(store, secrets, notifier)
    svc = WxBackup(store, secrets, conns, notifier)
    app.state.wxbackup = svc
    dep = [Depends(auth)]

    @app.get("/api/wxbackup/status", dependencies=dep)
    async def st():
        return svc.status()

    @app.post("/api/wxbackup/115/login", dependencies=dep)
    async def login(body: dict = Body(default={})):
        return await svc.login_start(str((body or {}).get("app") or ""))

    @app.get("/api/wxbackup/115/login/{uid}", dependencies=dep)
    async def login_poll(uid: str):
        return await svc.login_poll(uid)

    @app.get("/api/wxbackup/115/account", dependencies=dep)
    async def account(refresh: int = 1):
        return {"connector": await svc.account(refresh=bool(refresh))}

    @app.delete("/api/wxbackup/115", dependencies=dep)
    async def disconnect():
        return {"ok": await svc.disconnect()}

    @app.post("/api/wxbackup/115/init", dependencies=dep)
    async def init(body: dict = Body(...)):
        return await svc.init(body)

    @app.post("/api/wxbackup/115/token", dependencies=dep)
    async def token(body: dict = Body(default={})):
        return await svc.token()

    @app.post("/api/wxbackup/115/resume", dependencies=dep)
    async def resume(body: dict = Body(...)):
        if not body.get("upload_id") or not body.get("bucket") or not body.get("object"):
            raise HTTPException(400, "续传要 bucket / object / upload_id")
        out = await svc.token()
        return {**out, "bucket": body["bucket"], "object": body["object"], "upload_id": body["upload_id"]}

    @app.post("/api/wxbackup/115/complete", dependencies=dep)
    async def complete(body: dict = Body(...)):
        return await svc.complete(body)

    @app.post("/api/wxbackup/115/delete", dependencies=dep)
    async def delete(body: dict = Body(...)):
        return await svc.delete(list(body.get("names") or []))

    @app.post("/api/wxbackup/report", dependencies=dep)
    async def report(body: dict = Body(...)):
        return svc.report(body)

    return svc
