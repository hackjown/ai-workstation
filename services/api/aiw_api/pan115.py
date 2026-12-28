"""v4.0.94: 115 网盘 cookie 版接口（扫码登录、账号/空间、目录、上传初始化 + 二次校验、OSS STS）。

只在 aiw 服务器上用 cookie；文件字节不经过服务器——iPhone 拿到 OSS 的 bucket/object/callback 和 STS 临时凭证后直接
把密文分片传到阿里云 OSS（见 wxbackup.py 和 apps/ios/Sources/WxBackup*.swift）。

协议参考（只参考、未拷贝代码）：
  - SheltonZhu/115driver（MIT）pkg/driver/{qrcode,upload,api}.go、pkg/crypto/ec115/cipher.go
  - ChenyangGao/p115client（MIT）P115Client.login_qrcode_* / upload_init / upload_gettoken 的接口说明
  p115client 依赖的 p115cipher 包实际授权是 GPLv3（LICENSE 文件与 __license__），所以既不引入它、也不照抄它。

扫码登录（不需要 115 开放平台 AppID）：
  GET  https://qrcodeapi.115.com/api/1.0/web/1.0/token/           -> {uid, time, sign, qrcode(二维码内容)}
  GET  https://qrcodeapi.115.com/get/status/?uid&time&sign        -> status 0 等待 / 1 已扫码 / 2 已确认 / -1 过期 / -2 取消
  POST https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode  account=uid  -> cookie {UID, CID, SEID, KID}
  {app} 决定这次登录占用哪个「设备槽」：115 同一类设备只允许一个在线，用 ios/android/web 登录会把用户自己的 115 App /
  网页挤下线。所以只允许 LOGIN_APPS 里的几种，默认 alipaymini（115生活_支付宝小程序）。

上传（cookie 版 4.0 接口）：
  GET  https://proapi.115.com/app/uploadinfo                        -> user_id, userkey
  POST https://uplb.115.com/4.0/initupload.php?k_ec=<token>         表单经 ECDH(P-224)+AES-128-CBC 加密，响应同样加密 + LZ4
       status 2 = 秒传完成（pickcode）；1 = 需要上传（bucket/object/callback）；7 = 二次校验（sign_key + sign_check 范围）
  GET  https://uplb.115.com/3.0/gettoken.php                        -> OSS STS（AccessKeyID/Secret/SecurityToken/Expiration）
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import struct
import time
import zlib
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

log = logging.getLogger("aiw.pan115")

TRANSPORT: Optional[httpx.AsyncBaseTransport] = None   # tests: httpx.MockTransport

# 登录设备类型：只用用户平时不用的端（不能是 ios / android / web，否则会把 115 App / 网页挤下线）
LOGIN_APPS: dict[str, str] = {
    "alipaymini": "115生活 · 支付宝小程序端",
    "wechatmini": "115生活 · 微信小程序端",
    "tv": "115生活 · 安卓电视端",
    "harmony": "115 · 鸿蒙端",
}
DEFAULT_LOGIN_APP = "alipaymini"
FORBIDDEN_APPS = {"web", "desktop", "ios", "115ios", "android", "115android", "ipad", "115ipad"}

QR_BASE = "https://qrcodeapi.115.com"
PASSPORT = "https://passportapi.115.com"
WEBAPI = "https://webapi.115.com"
PROAPI = "https://proapi.115.com"
UPLB = "https://uplb.115.com"
MY = "https://my.115.com"
OSS_ENDPOINT = "https://oss-cn-shenzhen.aliyuncs.com"
APP_VER = "36.2.28"
UA = f"Mozilla/5.0 115disk/{APP_VER} 115Browser/{APP_VER} 115wangpan_android/{APP_VER}"
WEB_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")

# initupload 的 ECDH：115 服务端 P-224 公钥（X‖Y，各 28 字节）和 token 的 CRC 盐、表单 token 的 MD5 盐（协议常量）
REMOTE_PUBKEY = bytes.fromhex(
    "57A29257CD2320E5D6D143322FA4BB8A3CF9D3CC623EF5EDAC62B7678A89C91A"
    "83BA800D6129F522D034C895DD2465243ADDC250953BEEBA")
CRC_SALT = b"^j>WD3Kr?J2gLFjD4W2y@"
MD5_SALT = "Qclm8MGWUv59TnrR0XPg"

# 这些 errno / 文案出现说明 cookie 失效（被挤下线、过期、改密码）
AUTH_ERRNOS = {990001, 990002, 99, 911, 40100000, 40101004}
AUTH_WORDS = ("重新登录", "登录超时", "未登录", "请登录", "login", "登录已失效")


class Pan115Error(Exception):
    pass


class Pan115AuthError(Pan115Error):
    """cookie 不能用了：连接器标红，提示重新扫码。"""


# ------------------------------------------------------------------ LZ4 block (115 的加密响应里用)
def lz4_block_decompress(src: bytes, limit: int = 32 << 20) -> bytes:
    dst = bytearray()
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        dst += src[i:i + lit]
        i += lit
        if i >= n:
            break
        off = src[i] | (src[i + 1] << 8)
        i += 2
        if off == 0 or off > len(dst):
            raise Pan115Error("LZ4 数据损坏")
        ml = token & 15
        if ml == 15:
            while True:
                b = src[i]
                i += 1
                ml += b
                if b != 255:
                    break
        ml += 4
        start = len(dst) - off
        for k in range(ml):
            dst.append(dst[start + k])
        if len(dst) > limit:
            raise Pan115Error("LZ4 数据过大")
    return bytes(dst)


def lz4_block_literal(data: bytes) -> bytes:
    """只有字面量的 LZ4 块（合法的 LZ4，测试里的假 115 用来回包）。"""
    n = len(data)
    if n < 15:
        return bytes([n << 4]) + data
    rest, ext = n - 15, bytearray()
    while rest >= 255:
        ext.append(255)
        rest -= 255
    ext.append(rest)
    return bytes([0xF0]) + bytes(ext) + data


# ------------------------------------------------------------------ ECDH cipher of initupload
class EcdhCipher:
    """P-224 ECDH 协商出 AES-128 key（共享密钥前 16 字节）和 iv（后 16 字节），请求 AES-CBC+PKCS7，
    响应 AES-CBC 后：2 字节小端长度 + LZ4 块。k_ec token 带上本端压缩公钥和时间戳。"""

    def __init__(self, remote_pub: bytes = None, private_key=None):
        remote_pub = remote_pub if remote_pub is not None else REMOTE_PUBKEY
        self._priv = private_key or ec.generate_private_key(ec.SECP224R1())
        nums = self._priv.public_key().public_numbers()
        self.pub = bytes([29, 0x03 if nums.y & 1 else 0x02]) + nums.x.to_bytes(28, "big")
        remote = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP224R1(), b"\x04" + remote_pub)
        secret = self._priv.exchange(ec.ECDH(), remote)
        self.key, self.iv = secret[:16], secret[-16:]

    def encrypt(self, data: bytes) -> bytes:
        p = sym_padding.PKCS7(128).padder()
        padded = p.update(data) + p.finalize()
        enc = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).encryptor()
        return enc.update(padded) + enc.finalize()

    def decrypt(self, data: bytes) -> bytes:
        data = data[:len(data) - len(data) % 16]
        if len(data) < 16:
            raise Pan115Error("115 返回的加密数据太短（可能是错误页）")
        dec = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).decryptor()
        raw = dec.update(data) + dec.finalize()
        n = raw[0] | (raw[1] << 8)
        if n == 0 or 2 + n > len(raw):
            raise Pan115Error("115 返回的不是加密数据（长度头不对）")
        return lz4_block_decompress(raw[2:2 + n])

    def token(self, ts: int, r1: Optional[int] = None, r2: Optional[int] = None) -> str:
        import base64
        r1 = os.urandom(1)[0] if r1 is None else r1
        r2 = os.urandom(1)[0] if r2 is None else r2
        t = struct.pack("<I", ts & 0xFFFFFFFF)
        b = bytearray(x ^ r1 for x in self.pub[:15])
        b += bytes([r1, 0x73 ^ r1, r1, r1, r1])
        b += bytes(r1 ^ x for x in t)
        b += bytes(x ^ r2 for x in self.pub[15:])
        b += bytes([r2, 0x01 ^ r2, r2, r2, r2])
        b += struct.pack("<I", zlib.crc32(CRC_SALT + bytes(b)) & 0xFFFFFFFF)
        return base64.b64encode(bytes(b)).decode("ascii")


def decode_token(tok: str) -> tuple[int, bytes]:
    """k_ec token -> (时间戳, 本端压缩公钥)。测试里的假 115 用。"""
    import base64
    d = base64.b64decode(tok)
    r1, r2 = d[15], d[39]
    if zlib.crc32(CRC_SALT + d[:44]) & 0xFFFFFFFF != struct.unpack("<I", d[44:48])[0]:
        raise Pan115Error("token CRC 不对")
    ts = struct.unpack("<I", bytes(x ^ r1 for x in d[20:24]))[0]
    pub = bytes(x ^ r1 for x in d[:15]) + bytes(x ^ r2 for x in d[24:39])
    return ts, pub


def upload_sig(userid: str, userkey: str, fileid: str, target: str) -> str:
    inner = hashlib.sha1(f"{userid}{fileid}{target}0".encode()).hexdigest()
    return hashlib.sha1(f"{userkey}{inner}000000".encode()).hexdigest().upper()


def upload_token(userid: str, fileid: str, filesize: int, sign_key: str, sign_val: str, t: int,
                 appver: str = APP_VER) -> str:
    uid_md5 = hashlib.md5(str(userid).encode()).hexdigest()
    return hashlib.md5(f"{MD5_SALT}{fileid}{filesize}{sign_key}{sign_val}{userid}{t}{uid_md5}{appver}".encode()).hexdigest()


def cookie_header(c: dict) -> str:
    return "; ".join(f"{k}={c[k]}" for k in ("UID", "CID", "SEID", "KID") if c.get(k))


def _looks_auth_fail(j: Any, status: int = 200) -> bool:
    if status in (401, 403) and not isinstance(j, dict):
        return True
    if not isinstance(j, dict):
        return False
    try:
        errno = int(j.get("errno") or j.get("errNo") or j.get("code") or 0)
    except (TypeError, ValueError):
        errno = 0
    if errno in AUTH_ERRNOS:
        return True
    msg = str(j.get("error") or j.get("message") or j.get("msg") or "").lower()
    return (j.get("state") in (False, 0)) and any(w in msg for w in AUTH_WORDS)


def _ok(j: Any) -> bool:
    return isinstance(j, dict) and j.get("state") in (True, 1, "1", "true")


def _size(v: Any) -> int:
    if isinstance(v, dict):
        v = v.get("size")
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


class Pan115:
    """一个 cookie 的 115 客户端（async）。cookie = {UID, CID, SEID, KID}。"""

    def __init__(self, cookie: Optional[dict] = None, proxy: str = "", timeout: float = 30,
                 http_client: Optional[httpx.AsyncClient] = None):
        self.cookie = dict(cookie or {})
        self.proxy = proxy or None
        self.timeout = timeout
        self._upinfo: Optional[dict] = None
        self._shared_client = http_client

    def _client(self, timeout: Optional[float] = None) -> httpx.AsyncClient:
        kw: dict = {"timeout": timeout or self.timeout, "follow_redirects": True}
        if TRANSPORT is not None:
            kw["transport"] = TRANSPORT
        elif self.proxy:
            kw["proxy"] = self.proxy
        return httpx.AsyncClient(**kw)

    async def _request(self, method: str, url: str, *, timeout: Optional[float] = None, **kw) -> httpx.Response:
        if TRANSPORT is None and self._shared_client is not None and not self.proxy:
            return await self._shared_client.request(method, url, timeout=timeout or self.timeout, **kw)
        async with self._client(timeout) as c:
            return await c.request(method, url, **kw)

    def _headers(self, ua: str = WEB_UA) -> dict:
        h = {"User-Agent": ua, "Accept": "application/json, text/plain, */*"}
        ck = cookie_header(self.cookie)
        if ck:
            h["Cookie"] = ck
        return h

    async def _json(self, method: str, url: str, *, params=None, data=None, auth=True, ua=WEB_UA,
                    timeout: Optional[float] = None) -> dict:
        r = await self._request(method, url, timeout=timeout, params=params, data=data,
                                headers=self._headers(ua) if auth else {"User-Agent": ua})
        try:
            j = r.json()
        except ValueError:
            j = None
        if auth and _looks_auth_fail(j, r.status_code):
            raise Pan115AuthError("115 登录已失效，请在 连接器 › 115 网盘 重新扫码")
        if r.status_code >= 400 and not isinstance(j, dict):
            raise Pan115Error(f"115 接口 HTTP {r.status_code}")
        if not isinstance(j, dict):
            raise Pan115Error("115 接口返回的不是 JSON")
        return j

    # -------------------------------------------------------------- QR login
    @staticmethod
    def check_app(app: str) -> str:
        app = (app or DEFAULT_LOGIN_APP).strip()
        if app in FORBIDDEN_APPS or app not in LOGIN_APPS:
            raise Pan115Error(f"不能用「{app}」登录：会挤掉你手机/网页上的 115。可选：" + "、".join(LOGIN_APPS))
        return app

    async def qr_token(self) -> dict:
        j = await self._json("GET", f"{QR_BASE}/api/1.0/web/1.0/token/", auth=False)
        d = j.get("data") or {}
        if not d.get("uid") or not d.get("qrcode"):
            raise Pan115Error(str(j.get("message") or j.get("error") or "115 没有返回二维码"))
        return {"uid": str(d["uid"]), "time": int(d.get("time") or 0), "sign": str(d.get("sign") or ""),
                "qrcode": str(d["qrcode"])}

    async def qr_status(self, uid: str, t: int, sign: str, timeout: float = 25) -> dict:
        """115 这个接口会挂起直到状态变化或超时；超时当作「还在等」。"""
        try:
            j = await self._json("GET", f"{QR_BASE}/get/status/", auth=False, timeout=timeout,
                                 params={"uid": uid, "time": t, "sign": sign, "_": int(time.time() * 1000)})
        except (httpx.TimeoutException, httpx.ReadTimeout):
            return {"status": 0, "msg": ""}
        d = j.get("data") or {}
        if not d and not _ok(j):
            raise Pan115Error(str(j.get("message") or j.get("error") or "二维码状态查询失败"))
        try:
            st = int(d.get("status") or 0)
        except (TypeError, ValueError):
            st = 0
        return {"status": st, "msg": str(d.get("msg") or "")}

    async def qr_login(self, uid: str, app: str) -> dict:
        app = self.check_app(app)
        last = ""
        for base in (PASSPORT, QR_BASE):
            try:
                j = await self._json("POST", f"{base}/app/1.0/{app}/1.0/login/qrcode/", data={"account": uid, "app": app},
                                     auth=False)
            except Pan115Error as e:
                last = str(e)
                continue
            d = j.get("data") or {}
            ck = d.get("cookie") or {}
            if _ok(j) and ck.get("UID") and ck.get("CID") and ck.get("SEID"):
                self.cookie = {k: str(ck.get(k) or "") for k in ("UID", "CID", "SEID", "KID")}
                self._upinfo = None
                return {"cookie": dict(self.cookie), "user_id": str(d.get("user_id") or ck["UID"].split("_")[0]),
                        "user_name": str(d.get("user_name") or ""), "is_vip": _vip(d.get("is_vip")),
                        "face": str(((d.get("face") or {}) if isinstance(d.get("face"), dict) else {}).get("face_m") or "")}
            last = str(j.get("message") or j.get("error") or "登录失败")
        raise Pan115Error(f"115 扫码登录失败：{last}")

    # -------------------------------------------------------------- account
    async def account(self) -> dict:
        """名字、VIP、空间。cookie 失效时抛 Pan115AuthError。"""
        info = await self._json("GET", f"{WEBAPI}/files/index_info")
        if not _ok(info):
            raise Pan115Error(str(info.get("error") or info.get("message") or "读取空间失败"))
        sp = ((info.get("data") or {}).get("space_info") or {})
        out = {"space_total": _size(sp.get("all_total")), "space_remain": _size(sp.get("all_remain")),
               "space_used": _size(sp.get("all_use"))}
        try:
            nav = await self._json("GET", f"{MY}/", params={"ct": "ajax", "ac": "nav", "_": int(time.time())})
            d = nav.get("data") or {}
            out["user_name"] = str(d.get("user_name") or "")
            out["user_id"] = str(d.get("user_id") or "")
            if "vip" in d or "is_vip" in d:
                out["is_vip"] = _vip(d.get("vip", d.get("is_vip")))
        except Pan115AuthError:
            raise
        except Exception as e:  # noqa: BLE001 - 名字拿不到不影响空间
            log.info("115 nav: %s", type(e).__name__)
        return out

    # -------------------------------------------------------------- dirs
    async def dir_id(self, path: str) -> int:
        j = await self._json("GET", f"{WEBAPI}/files/getid", params={"path": path})
        try:
            return int(j.get("id") or 0)
        except (TypeError, ValueError):
            return 0

    async def mkdir(self, pid: int, name: str) -> int:
        j = await self._json("POST", f"{WEBAPI}/files/add", data={"pid": pid, "cname": name})
        if _ok(j):
            return int(j.get("cid") or j.get("file_id") or 0)
        if int(j.get("errno") or 0) == 20004:   # 已存在
            return 0
        raise Pan115Error(f"建目录失败：{j.get('error') or j.get('errno')}")

    async def ensure_dirs(self, path: str, cache: Optional[dict] = None) -> int:
        """/a/b/c -> 最后一级的 cid，一级一级建；cache: {path: cid}。"""
        cache = cache if cache is not None else {}
        parts = [p for p in path.strip("/").split("/") if p]
        cid, cur = 0, ""
        for p in parts:
            cur += "/" + p
            if cur in cache:
                cid = cache[cur]
                continue
            got = await self.dir_id(cur)
            if not got:
                got = await self.mkdir(cid, p) or await self.dir_id(cur)
            if not got:
                raise Pan115Error(f"115 目录 {cur} 建不出来")
            cache[cur] = cid = got
        return cid

    async def delete(self, file_ids: list[str]) -> bool:
        if not file_ids:
            return True
        data = {f"fid[{i}]": str(f) for i, f in enumerate(file_ids)}
        j = await self._json("POST", f"{WEBAPI}/rb/delete", data=data)
        if not _ok(j):
            raise Pan115Error(f"删除失败：{j.get('error') or j.get('errno')}")
        return True

    # -------------------------------------------------------------- upload
    async def upload_info(self) -> dict:
        if self._upinfo:
            return self._upinfo
        j = await self._json("GET", f"{PROAPI}/app/uploadinfo", ua=UA)
        uid, key = j.get("user_id"), j.get("userkey")
        if not uid or not key:
            raise Pan115Error(str(j.get("error") or "拿不到上传参数（userkey）"))
        self._upinfo = {"user_id": str(uid), "userkey": str(key), "size_limit": _size(j.get("size_limit"))}
        return self._upinfo

    async def init_upload(self, *, filename: str, filesize: int, sha1: str, cid: int, sign_key: str = "",
                          sign_val: str = "", cipher: Optional[EcdhCipher] = None) -> dict:
        """-> {status: done|upload|sign_check, ...}。sha1 = 整个（密文）文件的 SHA1。"""
        up = await self.upload_info()
        uid, key = up["user_id"], up["userkey"]
        sha1 = sha1.upper()
        target = f"U_1_{cid}"
        t = int(time.time())
        form = {"appid": "0", "appversion": APP_VER, "userid": uid, "filename": filename, "filesize": str(filesize),
                "fileid": sha1, "target": target, "sig": upload_sig(uid, key, sha1, target), "topupload": "true",
                "t": str(t), "token": upload_token(uid, sha1, filesize, sign_key, sign_val, t)}
        if sign_key and sign_val:
            form["sign_key"], form["sign_val"] = sign_key, sign_val.upper()
        ec_ = cipher or EcdhCipher()
        body = ec_.encrypt(urlencode(sorted(form.items())).encode("utf-8"))
        r = await self._request("POST", f"{UPLB}/4.0/initupload.php", params={"k_ec": ec_.token(t)}, content=body,
                                headers={**self._headers(UA), "Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code in (401, 403):
            raise Pan115AuthError("115 拒绝了上传请求（登录可能失效），请重新扫码")
        if r.status_code >= 400:
            raise Pan115Error(f"115 上传初始化 HTTP {r.status_code}")
        try:
            j = json.loads(ec_.decrypt(r.content))
        except Pan115Error:
            try:
                j = r.json()
            except ValueError:
                raise Pan115Error("115 上传初始化返回无法解析") from None
            if _looks_auth_fail(j):
                raise Pan115AuthError("115 登录已失效，请重新扫码") from None
            raise Pan115Error(str(j.get("error") or j.get("statusmsg") or "上传初始化失败")) from None
        code = int(j.get("statuscode") or 0)
        if code not in (0, 701):
            msg = str(j.get("statusmsg") or j.get("error") or code)
            if _looks_auth_fail(j) or code in AUTH_ERRNOS:
                raise Pan115AuthError(f"115 登录已失效：{msg}")
            raise Pan115Error(f"115 上传初始化失败：{msg}")
        st = int(j.get("status") or 0)
        if st == 2:
            return {"status": "done", "pick_code": str(j.get("pickcode") or ""), "file_id": str(j.get("fileid") or ""),
                    "target": target}
        if st == 7:
            return {"status": "sign_check", "sign_key": str(j.get("sign_key") or ""),
                    "sign_check": str(j.get("sign_check") or "")}
        if st == 1:
            cb = j.get("callback") or {}
            if isinstance(cb, str):
                try:
                    cb = json.loads(cb)
                except ValueError:
                    cb = {}
            if not j.get("bucket") or not j.get("object") or not cb.get("callback"):
                raise Pan115Error("115 没给 OSS 上传参数")
            return {"status": "upload", "bucket": str(j["bucket"]), "object": str(j["object"]),
                    "callback": str(cb.get("callback") or ""), "callback_var": str(cb.get("callback_var") or ""),
                    "pick_code": str(j.get("pickcode") or ""), "target": target}
        raise Pan115Error(f"115 上传初始化返回了未知状态 {st}")

    async def oss_token(self) -> dict:
        j = await self._json("GET", f"{UPLB}/3.0/gettoken.php", ua=UA)
        if str(j.get("StatusCode") or "") != "200" or not j.get("AccessKeyId", j.get("AccessKeyID")):
            raise Pan115Error("拿不到 OSS 临时凭证")
        return {"access_key_id": str(j.get("AccessKeyId") or j.get("AccessKeyID")),
                "access_key_secret": str(j.get("AccessKeySecret") or ""),
                "security_token": str(j.get("SecurityToken") or ""), "expiration": str(j.get("Expiration") or "")}

    async def oss_endpoint(self) -> str:
        try:
            j = await self._json("GET", f"{UPLB}/3.0/getuploadinfo.php", ua=UA)
            ep = str(j.get("endpoint") or "")
            if re.match(r"^https?://[a-z0-9.-]+\.aliyuncs\.com/?$", ep):
                return ep.rstrip("/").replace("http://", "https://")
        except Pan115AuthError:
            raise
        except Exception:  # noqa: BLE001
            pass
        return OSS_ENDPOINT


def _vip(v: Any) -> bool:
    try:
        return int(v or 0) > 0
    except (TypeError, ValueError):
        return bool(v)
