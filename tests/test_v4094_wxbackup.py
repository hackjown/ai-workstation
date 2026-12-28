"""v4.0.94 微信加密备份到 115 网盘。

1. 加密格式 AWB1（tools/wxbackup/wxcrypto.py）：往返、篡改/截断/换段/错钥匙都失败、恢复密钥（容错抄写）、向量文件一致。
2. 恢复工具（tools/wxbackup/restore.py）：加密 → 115 目录结构 → 解密还原原始目录、数据库多版本、缺文件报告。
3. 115 cookie 协议（aiw_api/pan115.py）：initupload 的 ECDH(P-224)+AES-CBC+LZ4 往返、k_ec token、签名。
4. 服务端接口（aiw_api/wxbackup.py）+ 假 115 + 假 OSS（httpx.MockTransport）：扫码登录（设备类型白名单）、秒传、
   二次校验、分片中断后续传（ListParts）、STS 过期换新、cookie 失效标红、断开、只删记过账的文件。
   手机端的上传流程用 Python 参考客户端 PhoneClient 按 WxBackup.swift 的同样步骤走一遍（OSS V1 签名由假 OSS 校验）。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "wxbackup"))
import osssign  # noqa: E402
import restore as R  # noqa: E402
import wxcrypto as W  # noqa: E402

from aiw_api import pan115 as P  # noqa: E402
from aiw_api import wxbackup as WX  # noqa: E402
from aiw_api.crypto import SecretBox  # noqa: E402
from aiw_api.oauth import manager  # noqa: E402
from aiw_api.store import Store  # noqa: E402

KEY = hashlib.sha256(b"test-root").digest()


# =============================================================================== 1. crypto
@pytest.mark.parametrize("n", [0, 1, 15, 16, 65535, 65536, 65537, 3 * 65536 + 5])
def test_roundtrip_sizes(n):
    data = os.urandom(n)
    ct = W.encrypt_bytes(data, KEY)
    assert len(ct) == W.cipher_size(n)
    assert W.decrypt_bytes(ct, KEY) == data
    h = W.parse_header(ct)
    assert h["size"] == n and h["kind"] == W.KIND_FILE and h["seg"] == 65536


def test_encrypt_stream_hashes():
    data = os.urandom(300_000)
    out = io.BytesIO()
    r = W.encrypt_stream(io.BytesIO(data), out, KEY, len(data))
    ct = out.getvalue()
    assert r["plain_sha1"] == hashlib.sha1(data).hexdigest().upper()
    assert r["cipher_sha1"] == hashlib.sha1(ct).hexdigest().upper()
    assert r["preid"] == hashlib.sha1(ct[:128 * 1024]).hexdigest().upper()
    assert r["cipher_size"] == len(ct)
    # same plaintext twice -> different ciphertext (random salt / nonce prefix)
    assert W.encrypt_bytes(data, KEY) != W.encrypt_bytes(data, KEY)


def test_tampering_is_detected():
    data = os.urandom(200_000)
    ct = bytearray(W.encrypt_bytes(data, KEY))
    with pytest.raises(W.WxCryptoError):
        W.decrypt_bytes(bytes(ct), hashlib.sha256(b"other").digest())   # wrong key
    bad = bytearray(ct)
    bad[100_000] ^= 1
    with pytest.raises(W.WxCryptoError, match="认证失败"):
        W.decrypt_bytes(bytes(bad), KEY)
    bad = bytearray(ct)
    bad[40] ^= 1   # header (reserved bytes) is authenticated through the AAD
    with pytest.raises(W.WxCryptoError):
        W.decrypt_bytes(bytes(bad), KEY)
    with pytest.raises(W.WxCryptoError, match="截断"):
        W.decrypt_bytes(bytes(ct[:-10]), KEY)
    # drop the last segment and lie about the size in the header: the new "last" segment was not sealed as final
    seg = W.SEG + W.TAG
    hdr = bytearray(ct[:64])
    hdr[32:40] = (2 * W.SEG).to_bytes(8, "big")
    with pytest.raises(W.WxCryptoError):
        W.decrypt_bytes(bytes(hdr) + bytes(ct[64:64 + 2 * seg]), KEY)
    # swap two segments
    s1, s2 = ct[64:64 + seg], ct[64 + seg:64 + 2 * seg]
    sw = bytes(ct[:64]) + s2 + s1 + bytes(ct[64 + 2 * seg:])
    with pytest.raises(W.WxCryptoError):
        W.decrypt_bytes(sw, KEY)
    with pytest.raises(W.WxCryptoError, match="多余"):
        W.decrypt_bytes(bytes(ct) + b"x", KEY)


def test_recovery_key_and_kcv():
    rk = W.recovery_key(KEY)
    assert rk.startswith("AWB1-") and len(rk.replace("-", "")) == 4 + 55
    assert W.parse_recovery_key(rk) == KEY
    messy = "  " + rk.lower().replace("-", " ").replace("o", "0").replace("i", "1") + "\n"
    assert W.parse_recovery_key(messy) == KEY
    body = rk[5:]
    flipped = "AWB1-" + ("B" if body[0] != "B" else "C") + body[1:]
    with pytest.raises(W.WxCryptoError, match="校验失败"):
        W.parse_recovery_key(flipped)
    with pytest.raises(W.WxCryptoError):
        W.parse_recovery_key("AWB1-ABCD")
    assert re.fullmatch(r"[0-9a-f]{16}", W.kcv(KEY)) and W.kcv(KEY) != W.kcv(os.urandom(32))


def test_blob_names_hide_paths():
    nk = W.name_key(KEY)
    a = W.blob_name(nk, "0123/DB/MM.sqlite", "20261228T000000")
    b = W.blob_name(nk, "0123/DB/MM.sqlite", "20261229T000000")
    assert re.fullmatch(r"[0-9a-f]{40}\.awb", a) and a != b
    assert "MM" not in a and WX.BLOB_RE.match(a)


def test_vectors_file_matches_reference():
    import make_vectors
    assert make_vectors.main(["--check"]) == 0
    v = json.loads((ROOT / "tests/data/wxbackup_vectors.json").read_text(encoding="utf-8"))
    root = bytes.fromhex(v["root"])
    for f in v["files"]:
        if "cipher_hex" in f:
            assert W.decrypt_bytes(bytes.fromhex(f["cipher_hex"]), root) == make_vectors.pattern(f["size"])
    assert W.parse_recovery_key(v["recovery_key_messy"]) == root


def test_manifest_roundtrip_raw_deflate():
    doc = {"v": 1, "entries": [{"p": "a/b", "b": "x" * 40 + ".awb"}], "kcv": W.kcv(KEY)}
    blob = W.manifest_bytes(doc, KEY)
    assert W.parse_header(blob)["kind"] == W.KIND_MANIFEST
    assert W.read_manifest(blob, KEY) == doc
    with pytest.raises(W.WxCryptoError):
        W.read_manifest(W.encrypt_bytes(b"{}", KEY), KEY)   # a data file is not a manifest


# =============================================================================== 2. restore tool
def _make_backup(tmp_path, files: dict, db_versions: dict, raw_db: dict | None = None):
    """files: {rel: bytes} (media); db_versions: {rel: [(stamp, bytes)]}; raw_db: {rel: (stamp, main, wal)}.
    Lays the blobs out like 115 (<folder>/<2 hex>/<blob>, <folder>/manifests/manifest-*.awb)."""
    nk = W.name_key(KEY)
    src = tmp_path / "115" / "aiw 微信备份"
    entries = []

    def put(rel, version, data, kind, method="file", mtime=1766880000.0):
        blob = W.blob_name(nk, rel, version)
        d = src / blob[:2]
        d.mkdir(parents=True, exist_ok=True)
        (d / blob).write_bytes(W.encrypt_bytes(data, KEY))
        entries.append({"p": rel, "t": kind, "s": len(data), "m": mtime, "h": hashlib.sha1(data).hexdigest().upper(),
                        "b": blob, "v": version, "x": method})

    for rel, data in files.items():
        put(rel, W.media_version(len(data), 1766880000.0), data, "media")
    for rel, vers in db_versions.items():
        for stamp, data in vers:
            put(rel, stamp, data, "db", "backup", time.time())
    for rel, (stamp, main, wal) in (raw_db or {}).items():
        put(rel, stamp, main, "db", "raw")
        put(rel + "-wal", stamp, wal, "db", "raw")
    (src / "manifests").mkdir(parents=True, exist_ok=True)
    for stamp, ents in (("20261227T000000", entries[:1]), ("20261228T000000", entries)):
        (src / "manifests" / f"manifest-{stamp}.awb").write_bytes(
            W.manifest_bytes({"v": 1, "created": stamp, "root": "Documents", "kcv": W.kcv(KEY), "entries": ents}, KEY))
    return src


def test_restore_rebuilds_documents_tree(tmp_path):
    acct = "0123456789abcdef0123456789abcdef"
    media = {f"{acct}/Img/ab/1.pic": os.urandom(5000), f"{acct}/Audio/x/2.aud": os.urandom(70_000),
             f"{acct}/OpenData/文件/合同.pdf": os.urandom(10)}
    dbs = {f"{acct}/DB/MM.sqlite": [("20261226T000000", b"old" * 100), ("20261228T000000", b"new" * 100)],
           f"{acct}/DB/message_1.sqlite": [("20261228T000000", os.urandom(4096))]}
    raw = {f"{acct}/DB/WCDB_Contact.sqlite": ("20261228T000000", b"main" * 50, b"wal" * 10)}
    src = _make_backup(tmp_path, media, dbs, raw)
    out = tmp_path / "out"
    rep = R.restore(src, out, KEY, all_versions=True, log=lambda *_: None)
    assert rep["manifest"] == "manifest-20261228T000000.awb"
    assert not rep["missing"] and not rep["bad"]
    docs = out / "Documents"
    for rel, data in media.items():
        assert (docs / rel).read_bytes() == data
    assert (docs / f"{acct}/DB/MM.sqlite").read_bytes() == b"new" * 100          # latest snapshot
    assert (out / "_versions" / f"{acct}/DB/MM.sqlite@20261226T000000").read_bytes() == b"old" * 100
    assert (docs / f"{acct}/DB/WCDB_Contact.sqlite").read_bytes() == b"main" * 50
    assert (docs / f"{acct}/DB/WCDB_Contact.sqlite-wal").read_bytes() == b"wal" * 10
    assert int((docs / f"{acct}/Img/ab/1.pic").stat().st_mtime) == 1766880000
    # verify-only mode writes nothing
    rep2 = R.restore(src, None, KEY, log=lambda *_: None)
    assert rep2["ok"] == rep["ok"] and rep2["bytes"] == rep["bytes"]


def test_restore_reports_missing_and_wrong_key(tmp_path, capsys):
    src = _make_backup(tmp_path, {"a/1.pic": b"1", "a/2.pic": b"22"}, {})
    victim = next(p for p in src.rglob("*.awb") if p.parent.name != "manifests" and p.stat().st_size > 0)
    victim.unlink()
    rep = R.restore(src, tmp_path / "o", KEY, log=lambda *_: None)
    assert len(rep["missing"]) == 1 and rep["ok"] == 1
    with pytest.raises(W.WxCryptoError):
        R.restore(src, tmp_path / "o2", hashlib.sha256(b"x").digest(), log=lambda *_: None)
    # CLI: --key / --verify / exit code 2 when something is missing
    assert R.main(["--src", str(src), "--verify", "--key", W.recovery_key(KEY)]) == 2
    assert R.main(["--src", str(src), "--verify", "--key", "AWB1-XXXX"]) == 1
    # a manifest path that tries to escape the output dir is refused
    with pytest.raises(W.WxCryptoError):
        R._safe_rel("../../..")
    assert R._safe_rel("../a/./b") == "a/b"


def test_restore_decrypt_single_file(tmp_path):
    p = tmp_path / "x.awb"
    p.write_bytes(W.encrypt_bytes(b"hello", KEY))
    assert R.main(["--decrypt-file", str(p), str(tmp_path / "x.out"), "--key", W.recovery_key(KEY)]) == 0
    assert (tmp_path / "x.out").read_bytes() == b"hello"


# =============================================================================== 3. 115 cipher
SERVER_PRIV = ec.generate_private_key(ec.SECP224R1())
_n = SERVER_PRIV.public_key().public_numbers()
SERVER_PUB = _n.x.to_bytes(28, "big") + _n.y.to_bytes(28, "big")


def _server_side(token: str):
    _ts, cpub = P.decode_token(token)
    pt = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP224R1(), cpub[1:])
    sec = SERVER_PRIV.exchange(ec.ECDH(), pt)
    return sec[:16], sec[-16:]


def _server_decrypt(token, body):
    k, iv = _server_side(token)
    d = Cipher(algorithms.AES(k), modes.CBC(iv)).decryptor()
    raw = d.update(body) + d.finalize()
    u = sym_padding.PKCS7(128).unpadder()
    return u.update(raw) + u.finalize()


def _server_encrypt(token, obj: dict) -> bytes:
    k, iv = _server_side(token)
    lz = P.lz4_block_literal(json.dumps(obj).encode())
    raw = len(lz).to_bytes(2, "little") + lz
    raw += b"\x00" * (-len(raw) % 16)
    e = Cipher(algorithms.AES(k), modes.CBC(iv)).encryptor()
    return e.update(raw) + e.finalize()


def test_real_remote_key_is_a_p224_point():
    c = P.EcdhCipher()   # REMOTE_PUBKEY must be on the curve (from_encoded_point validates)
    assert len(c.key) == 16 and len(c.iv) == 16 and len(c.pub) == 30 and c.pub[0] == 29


def test_ecdh_roundtrip_with_fake_server():
    c = P.EcdhCipher(remote_pub=SERVER_PUB)
    tok = c.token(1766880000)
    ts, pub = P.decode_token(tok)
    assert ts == 1766880000 and pub == c.pub
    assert _server_decrypt(tok, c.encrypt(b"a=1&b=2")) == b"a=1&b=2"
    assert json.loads(c.decrypt(_server_encrypt(tok, {"status": 2, "x": "y" * 300}))) == {"status": 2, "x": "y" * 300}
    with pytest.raises(P.Pan115Error):
        c.decrypt(b'{"state":false}')


def test_lz4_with_matches():
    # literal "abcd" then a match of 8 bytes at offset 4 -> "abcdabcdabcd", then 5 trailing literals
    blk = bytes([0x44]) + b"abcd" + (4).to_bytes(2, "little") + bytes([0x50]) + b"tail!"
    assert P.lz4_block_decompress(blk) == b"abcd" + b"abcdabcd" + b"tail!"


def test_upload_signatures_match_protocol():
    # sig = SHA1(userkey + hex(SHA1(userid+fileid+target+"0")) + "000000").upper()
    inner = hashlib.sha1(b"42ABCU_1_70").hexdigest()
    assert P.upload_sig("42", "KEY", "ABC", "U_1_7") == hashlib.sha1(f"KEY{inner}000000".encode()).hexdigest().upper()
    tok = P.upload_token("42", "ABC", 10, "", "", 1700000000)
    assert tok == hashlib.md5(f"{P.MD5_SALT}ABC10421700000000{hashlib.md5(b'42').hexdigest()}{P.APP_VER}".encode()).hexdigest()


# =============================================================================== 4. server + fakes
USERKEY = "UK123"
UID = "9988"


class Fake:
    """115 (qrcode/passport/webapi/proapi/uplb/my) + Aliyun OSS behind one MockTransport."""

    def __init__(self):
        self.auth_ok = True
        self.qr_states = [1, 2]
        self.login_app = None
        self.dirs = {"/": 0}
        self.next_id = 100
        self.files: dict[str, dict] = {}      # file_id -> {name, cid, sha1, size, pick_code, data}
        self.rapid: dict[str, bytes] = {}     # sha1 already on 115 -> bytes
        self.expect: dict[str, bytes] = {}    # sha1 -> bytes (for the second check)
        self.tokens: dict[str, dict] = {}
        self.expired: set[str] = set()
        self.uploads: dict[str, dict] = {}    # uploadId -> {object, parts}
        self.objects: dict[str, dict] = {}    # object -> init info
        self.calls: list[str] = []
        self.deleted: list[str] = []
        self.init_seen: list[dict] = []
        self.ua_seen: list[str] = []

    def _id(self):
        self.next_id += 1
        return self.next_id

    def j(self, obj, status=200):
        return httpx.Response(status, json=obj)

    def handler(self, req: httpx.Request) -> httpx.Response:
        u = req.url
        self.calls.append(f"{req.method} {u.host}{u.path}")
        if u.host.endswith("aliyuncs.com"):
            return self.oss(req)
        authed = "UID=" in req.headers.get("cookie", "")
        if u.host == "qrcodeapi.115.com" and u.path == "/api/1.0/web/1.0/token/":
            return self.j({"state": 1, "data": {"uid": "qr-uid-1", "time": 1766880000, "sign": "sg",
                                                "qrcode": "https://115.com/scan/dg-qr-uid-1"}})
        if u.host == "qrcodeapi.115.com" and u.path == "/get/status/":
            st = self.qr_states.pop(0) if self.qr_states else 2
            return self.j({"state": 1, "data": {"status": st, "msg": ""}})
        if u.host == "passportapi.115.com" and "/login/qrcode" in u.path:
            self.login_app = u.path.split("/")[3]
            form = parse_qs(req.content.decode())
            assert form["account"] == ["qr-uid-1"]
            return self.j({"state": 1, "data": {"user_id": int(UID), "user_name": "小林", "is_vip": 1,
                                                "cookie": {"UID": f"{UID}_A1_1766880000", "CID": "c", "SEID": "s", "KID": "k"}}})
        if not authed or not self.auth_ok:
            return self.j({"state": False, "errno": 990001, "error": "登录超时，请重新登录。"})
        if u.path == "/files/index_info":
            return self.j({"state": True, "data": {"space_info": {"all_total": {"size": 2e13}, "all_remain": {"size": "1.5e13"},
                                                                    "all_use": {"size": 5e12}}}})
        if u.host == "my.115.com":
            return self.j({"state": True, "data": {"user_id": UID, "user_name": "小林", "vip": 1}})
        if u.path == "/files/getid":
            return self.j({"state": True, "id": self.dirs.get(u.params["path"], 0)})
        if u.path == "/files/add":
            f = parse_qs(req.content.decode())
            pid, name = int(f["pid"][0]), f["cname"][0]
            parent = next(p for p, c in self.dirs.items() if c == pid)
            path = (parent.rstrip("/") + "/" + name)
            if path in self.dirs:
                return self.j({"state": False, "errno": 20004, "error": "该目录名称已存在。"})
            self.dirs[path] = self._id()
            return self.j({"state": True, "cid": str(self.dirs[path]), "cname": name})
        if u.path == "/app/uploadinfo":
            return self.j({"state": True, "user_id": int(UID), "userkey": USERKEY, "size_limit": 115 << 30})
        if u.path == "/4.0/initupload.php":
            return self.initupload(req)
        if u.path == "/3.0/gettoken.php":
            tid = f"STS.{len(self.tokens) + 1}"
            self.tokens[tid] = {"secret": f"sec-{tid}"}
            return self.j({"StatusCode": "200", "AccessKeyId": tid, "AccessKeySecret": f"sec-{tid}", "SecurityToken": f"tok-{tid}",
                           "Expiration": "2099-01-01T00:00:00Z"})
        if u.path == "/3.0/getuploadinfo.php":
            return self.j({"endpoint": "http://oss-cn-shenzhen.aliyuncs.com", "gettokenurl": "x"})
        if u.path == "/rb/delete":
            f = parse_qs(req.content.decode())
            ids = [v[0] for k, v in f.items() if k.startswith("fid[")]
            self.deleted += ids
            for i in ids:
                self.files.pop(i, None)
            return self.j({"state": True})
        return self.j({"state": False, "error": f"unknown {u}"}, 404)

    def initupload(self, req):
        tok = req.url.params["k_ec"]
        self.ua_seen.append(req.headers.get("user-agent", ""))
        form = {k: v[0] for k, v in parse_qs(_server_decrypt(tok, req.content).decode()).items()}
        self.init_seen.append(form)
        sha1, size, target = form["fileid"], int(form["filesize"]), form["target"]
        assert form["sig"] == P.upload_sig(UID, USERKEY, sha1, target)
        assert form["token"] == P.upload_token(UID, sha1, size, form.get("sign_key", ""), form.get("sign_val", ""), int(form["t"]))
        cid = int(target.split("_")[2])
        if sha1 in self.rapid:
            fid = str(self._id())
            self.files[fid] = {"name": form["filename"], "cid": cid, "sha1": sha1, "size": size, "pick_code": "pc" + fid,
                               "data": self.rapid[sha1]}
            return httpx.Response(200, content=_server_encrypt(tok, {"statuscode": 0, "status": 2, "pickcode": "pc" + fid,
                                                                    "fileid": sha1}))
        if size >= 1 << 20:
            if not form.get("sign_val"):
                return httpx.Response(200, content=_server_encrypt(tok, {"statuscode": 0, "status": 7, "sign_key": "sk1",
                                                                        "sign_check": "1000-1999"}))
            want = hashlib.sha1(self.expect[sha1][1000:2000]).hexdigest().upper()
            if form["sign_val"] != want or form["sign_key"] != "sk1":
                return httpx.Response(200, content=_server_encrypt(tok, {"statuscode": 402, "statusmsg": "校验失败"}))
        obj = f"obj/{uuid.uuid4().hex}"
        pc = f"pc{self._id()}"
        cbvar = {"x:sha1": sha1, "x:target": target, "x:pick_code": pc, "x:name": form["filename"], "x:size": str(size)}
        self.objects[obj] = cbvar
        return httpx.Response(200, content=_server_encrypt(tok, {
            "statuscode": 0, "status": 1, "bucket": "fhnfile", "object": obj, "pickcode": pc, "target": target,
            "callback": {"callback": json.dumps({"callbackUrl": "https://uplb.115.com/3.0/callback.php",
                                                 "callbackBody": "bucket=${bucket}&object=${object}"}),
                         "callback_var": json.dumps(cbvar)}}))

    # ------------------------------------------------------------------ OSS
    def oss(self, req):
        u = req.url
        assert u.host.startswith("fhnfile.")
        key = unquote(u.path.lstrip("/"))
        q = {k: v for k, v in u.params.multi_items()}
        auth = req.headers.get("authorization", "")
        tid = auth[4:].split(":")[0]
        if tid in self.expired:
            return httpx.Response(403, content=b"<Error><Code>SecurityTokenExpired</Code><Message>expired</Message></Error>")
        hdrs = {k: v for k, v in req.headers.items() if k.lower().startswith("x-oss-")}
        want = osssign.authorization(tid, self.tokens[tid]["secret"], req.method, req.headers.get("content-md5", ""),
                                     req.headers.get("content-type", ""), req.headers["date"], hdrs, "fhnfile", key, q)
        if auth != want or hdrs.get("x-oss-security-token") != f"tok-{tid}":
            return httpx.Response(403, content=b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        if req.method == "POST" and "uploads" in q:
            uid_ = uuid.uuid4().hex.upper()
            self.uploads[uid_] = {"object": key, "parts": {}}
            return httpx.Response(200, content=f"<InitiateMultipartUploadResult><UploadId>{uid_}</UploadId></InitiateMultipartUploadResult>".encode())
        up = self.uploads.get(q.get("uploadId", ""))
        if up is None:
            return httpx.Response(404, content=b"<Error><Code>NoSuchUpload</Code></Error>")
        if req.method == "PUT":
            data = req.content
            etag = '"' + hashlib.md5(data).hexdigest().upper() + '"'
            up["parts"][int(q["partNumber"])] = (etag, data)
            return httpx.Response(200, headers={"ETag": etag})
        if req.method == "GET":
            xml = "".join(f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag><Size>{len(d)}</Size></Part>"
                          for n, (e, d) in sorted(up["parts"].items()))
            return httpx.Response(200, content=f"<ListPartsResult><IsTruncated>false</IsTruncated>{xml}</ListPartsResult>".encode())
        if req.method == "POST":
            body = req.content.decode()
            nums = [int(x) for x in re.findall(r"<PartNumber>(\d+)</PartNumber>", body)]
            etags = re.findall(r"<ETag>(.*?)</ETag>", body)
            assert nums == sorted(nums)
            for n, e in zip(nums, etags):
                assert up["parts"][n][0] == e
            data = b"".join(up["parts"][n][1] for n in nums)
            cbvar = json.loads(base64.b64decode(req.headers["x-oss-callback-var"]))
            assert json.loads(base64.b64decode(req.headers["x-oss-callback"]))["callbackUrl"].startswith("https://uplb.115.com")
            if hashlib.sha1(data).hexdigest().upper() != cbvar["x:sha1"]:
                return httpx.Response(200, json={"state": False, "message": "sha1 不符"})
            fid = str(self._id())
            cid = int(cbvar["x:target"].split("_")[2])
            self.files[fid] = {"name": cbvar["x:name"], "cid": cid, "sha1": cbvar["x:sha1"], "size": len(data),
                               "pick_code": cbvar["x:pick_code"], "data": data}
            del self.uploads[q["uploadId"]]
            return httpx.Response(200, json={"state": True, "data": {"pick_code": cbvar["x:pick_code"], "file_id": fid,
                                                                     "file_size": len(data), "sha1": cbvar["x:sha1"],
                                                                     "cid": str(cid), "file_name": cbvar["x:name"]}})
        return httpx.Response(400)


class Killed(Exception):
    pass


class PhoneClient:
    """Python twin of WxBackup.swift's upload(): init (+ sign check) -> OSS multipart (persisted) -> complete."""

    def __init__(self, c: TestClient, fake: Fake, part_size: int = 256 * 1024):
        self.c, self.fake, self.part = c, fake, part_size
        self.oss = httpx.Client(transport=httpx.MockTransport(fake.handler))
        self.state: dict | None = None

    def _oss(self, method, target, creds, query, body=b"", ctype="", extra=None):
        date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        h = {"x-oss-security-token": creds["security_token"], **(extra or {})}
        auth = osssign.authorization(creds["access_key_id"], creds["access_key_secret"], method, "", ctype, date, h,
                                     target["bucket"], target["object"], query)
        host = target["bucket"] + "." + target["endpoint"].replace("https://", "")
        qs = "&".join(k if v == "" else f"{k}={v}" for k, v in sorted(query.items()))
        headers = {**h, "Date": date, "Authorization": auth, **({"Content-Type": ctype} if ctype else {})}
        r = self.oss.request(method, f"https://{host}/{target['object']}" + (f"?{qs}" if qs else ""), content=body,
                             headers=headers)
        if r.status_code == 403 and b"SecurityTokenExpired" in r.content:
            raise TimeoutError("expired")
        if r.status_code == 404:
            raise LookupError("NoSuchUpload")
        assert r.status_code < 300, r.content
        return r

    def upload(self, name: str, ct: bytes, kill_after_parts: int | None = None, expire_after_parts: int | None = None):
        sha1 = hashlib.sha1(ct).hexdigest().upper()
        st = self.state
        if st is None:
            body = {"name": name, "size": len(ct), "sha1": sha1, "preid": hashlib.sha1(ct[:131072]).hexdigest().upper()}
            r = self.c.post("/api/wxbackup/115/init", json=body)
            assert r.status_code == 200, r.text
            r = r.json()
            if r["status"] == "sign_check":
                a, b = map(int, r["sign_check"].split("-"))
                body.update(sign_key=r["sign_key"], sign_val=hashlib.sha1(ct[a:b + 1]).hexdigest().upper())
                r = self.c.post("/api/wxbackup/115/init", json=body).json()
            if r["status"] == "done":
                return r
            assert r["status"] == "upload" and r["token"]["access_key_id"]
            target = {k: r[k] for k in ("bucket", "object", "callback", "callback_var", "endpoint")}
            creds = r["token"]
            upload_id = re.search(r"<UploadId>(.*)</UploadId>",
                                  self._oss("POST", target, creds, {"uploads": ""}, ctype="application/octet-stream").text).group(1)
            st = self.state = {"target": target, "creds": creds, "upload_id": upload_id, "parts": {}}
        else:   # resume: fresh STS from the server, then trust only what OSS really has
            r = self.c.post("/api/wxbackup/115/resume", json={"bucket": st["target"]["bucket"], "object": st["target"]["object"],
                                                              "upload_id": st["upload_id"]}).json()
            st["creds"] = r["token"]
            xml = self._oss("GET", st["target"], st["creds"], {"uploadId": st["upload_id"], "max-parts": "1000"}).text
            have = {int(n): e for n, e in re.findall(r"<PartNumber>(\d+)</PartNumber><ETag>(.*?)</ETag>", xml)}
            st["parts"] = {n: e for n, e in st["parts"].items() if have.get(n) == e}
        n_parts = max(1, -(-len(ct) // self.part))
        sent = 0
        for n in range(1, n_parts + 1):
            if n in st["parts"]:
                continue
            if kill_after_parts is not None and sent >= kill_after_parts:
                raise Killed()
            if expire_after_parts is not None and sent == expire_after_parts:
                self.fake.expired.add(st["creds"]["access_key_id"])
            data = ct[(n - 1) * self.part:n * self.part]
            try:
                r = self._oss("PUT", st["target"], st["creds"], {"partNumber": str(n), "uploadId": st["upload_id"]}, data,
                              "application/octet-stream")
            except TimeoutError:   # STS expired -> /token -> retry the same part
                st["creds"] = self.c.post("/api/wxbackup/115/token").json()["token"]
                r = self._oss("PUT", st["target"], st["creds"], {"partNumber": str(n), "uploadId": st["upload_id"]}, data,
                              "application/octet-stream")
            st["parts"][n] = r.headers["etag"]
            sent += 1
        xml = "<CompleteMultipartUpload>" + "".join(f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag></Part>"
                                                     for n, e in sorted(st["parts"].items())) + "</CompleteMultipartUpload>"
        extra = {"x-oss-callback": base64.b64encode(st["target"]["callback"].encode()).decode(),
                 "x-oss-callback-var": base64.b64encode(st["target"]["callback_var"].encode()).decode()}
        cb = self._oss("POST", st["target"], st["creds"], {"uploadId": st["upload_id"]}, xml.encode(), "application/xml", extra).json()
        done = self.c.post("/api/wxbackup/115/complete", json={"name": name, "size": len(ct), "sha1": sha1, "callback": cb})
        assert done.status_code == 200, done.text
        self.state = None
        return done.json()


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = Fake()
    monkeypatch.setattr(P, "TRANSPORT", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(P, "REMOTE_PUBKEY", SERVER_PUB)
    store = Store(str(tmp_path / "w.db"))
    secrets = SecretBox(store, str(tmp_path))
    conns = manager(store, secrets)
    app = FastAPI()
    from aiw_api.oauth import routes as oroutes
    oroutes.mount(app, store, secrets, None, lambda: None)
    svc = WX.mount(app, store, secrets, None, lambda: None, conns=app.state.connections)
    with TestClient(app) as c:
        yield {"c": c, "fake": fake, "store": store, "secrets": secrets, "svc": svc, "conns": app.state.connections,
               "tmp": tmp_path}


def _login(c, app="tv"):
    r = c.post("/api/wxbackup/115/login", json={"app": app})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["uid"] == "qr-uid-1" and j["qrcode_png"].startswith("data:image/png;base64,") and j["app"] == app
    assert c.get("/api/wxbackup/115/login/qr-uid-1").json()["status"] == "scanned"
    ok = c.get("/api/wxbackup/115/login/qr-uid-1").json()
    assert ok["status"] == "ok", ok
    return ok


def test_qr_login_uses_a_side_device_slot(env):
    c, fake = env["c"], env["fake"]
    for bad in ("ios", "android", "web", "115ios", "whatever"):
        r = c.post("/api/wxbackup/115/login", json={"app": bad})
        assert r.status_code == 400 and "挤" in r.json()["detail"] or bad == "whatever"
    ok = _login(c, "tv")
    assert fake.login_app == "tv"
    acc = ok["account"]
    assert acc["status"] == "ok" and acc["account"]["user_name"] == "小林" and acc["account"]["is_vip"]
    assert acc["space_total"] == 2e13 and acc["space_remain"] == 1.5e13 and acc["login_app_label"].startswith("115生活")
    ck = env["secrets"].get_json(WX.SECRET)
    assert ck["UID"].startswith(UID) and ck["login_app"] == "tv"
    # the cookie never appears in any API answer
    st = c.get("/api/wxbackup/status").json()
    lst = c.get("/api/connections").json()
    assert "SEID" not in json.dumps(st) and '"s"' not in json.dumps(lst["connections"])
    rec = next(x for x in lst["connections"] if x["id"] == "pan115")
    assert rec["method"] == "qr_cookie" and lst["catalog"]["pan115"]["label"].startswith("扫码登录")
    # default slot is alipaymini
    assert P.DEFAULT_LOGIN_APP == "alipaymini" and st["default_login_app"] == "alipaymini"
    # the generic OAuth start refuses this connector
    assert c.post("/api/connections", json={"connector": "pan115"}).status_code == 400


def test_qr_expired_and_unknown(env):
    c, fake = env["c"], env["fake"]
    fake.qr_states = [-1]
    c.post("/api/wxbackup/115/login", json={})
    assert c.get("/api/wxbackup/115/login/qr-uid-1").json()["status"] == "expired"
    assert c.get("/api/wxbackup/115/login/nope").json()["status"] == "expired"
    assert env["conns"].get("pan115") is None


def _blob(seed: str) -> str:
    return hashlib.sha1(seed.encode()).hexdigest() + ".awb"


def test_upload_small_multipart_and_records(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(os.urandom(600_000), KEY)
    name = _blob("a")
    out = PhoneClient(c, fake).upload(name, ct)
    assert out["ok"] and out["pick_code"].startswith("pc")
    f = fake.files[out["file_id"]]
    assert f["data"] == ct and f["name"] == name
    # placed in <folder>/<first two hex chars>
    assert fake.dirs[f"/{WX.DEFAULT_FOLDER}/{name[:2]}"] == f["cid"]
    assert fake.ua_seen and "115wangpan_android" in fake.ua_seen[0]
    st = c.get("/api/wxbackup/status").json()
    assert st["files"]["count"] == 1 and st["files"]["bytes"] == len(ct)
    # the server never saw the ciphertext: only the OSS host got the bytes
    assert not any(k for k in env["tmp"].rglob("*") if k.is_file() and k.stat().st_size >= len(ct))


def test_rapid_upload_hits(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(b"x" * 1000, KEY)
    fake.rapid[hashlib.sha1(ct).hexdigest().upper()] = ct
    out = PhoneClient(c, fake).upload(_blob("r"), ct)
    assert out["status"] == "done" and out["rapid"] and out["pick_code"]
    assert not fake.uploads and not any("aliyuncs" in x for x in fake.calls)
    assert c.get("/api/wxbackup/status").json()["files"]["count"] == 1


def test_second_check_for_big_files(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(os.urandom(1_300_000), KEY)
    fake.expect[hashlib.sha1(ct).hexdigest().upper()] = ct
    out = PhoneClient(c, fake, part_size=512 * 1024).upload(_blob("big"), ct)
    assert fake.files[out["file_id"]]["data"] == ct
    assert [bool(x.get("sign_val")) for x in fake.init_seen] == [False, True]
    assert fake.init_seen[1]["sign_key"] == "sk1"
    # a wrong sign_val is refused with 115's message
    ct2 = W.encrypt_bytes(os.urandom(1_100_000), KEY)
    fake.expect[hashlib.sha1(ct2).hexdigest().upper()] = ct2
    r = c.post("/api/wxbackup/115/init", json={"name": _blob("b2"), "size": len(ct2), "sha1": hashlib.sha1(ct2).hexdigest(),
                                               "sign_key": "sk1", "sign_val": "0" * 40})
    assert r.status_code == 502 and "校验失败" in r.json()["detail"]


def test_interrupted_multipart_resumes_with_list_parts(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(os.urandom(900_000), KEY)
    phone = PhoneClient(c, fake, part_size=100 * 1024)
    with pytest.raises(Killed):
        phone.upload(_blob("k"), ct, kill_after_parts=4)
    up = next(iter(fake.uploads.values()))
    assert len(up["parts"]) == 4
    # "app killed": a new client with the persisted state (uploadId + parts) resumes; parts 1-4 are not sent again
    puts_before = sum(1 for x in fake.calls if x.startswith("PUT"))
    phone2 = PhoneClient(c, fake, part_size=100 * 1024)
    phone2.state = copy.deepcopy(phone.state)
    out = phone2.upload(_blob("k"), ct)
    puts = sum(1 for x in fake.calls if x.startswith("PUT")) - puts_before
    n_parts = -(-len(ct) // (100 * 1024))
    assert n_parts >= 8 and puts == n_parts - 4 and fake.files[out["file_id"]]["data"] == ct
    assert any("GET fhnfile" in x for x in fake.calls)   # ListParts


def test_resume_after_upload_vanished_needs_restart(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(os.urandom(300_000), KEY)
    phone = PhoneClient(c, fake, part_size=100 * 1024)
    with pytest.raises(Killed):
        phone.upload(_blob("v"), ct, kill_after_parts=1)
    fake.uploads.clear()   # OSS aborted the multipart upload meanwhile
    with pytest.raises(LookupError):
        phone.upload(_blob("v"), ct)
    phone.state = None     # WxBackup.swift: noSuchUpload -> drop upload_id/target, init again
    out = phone.upload(_blob("v"), ct)
    assert fake.files[out["file_id"]]["data"] == ct


def test_sts_expired_mid_upload_gets_a_new_token(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    ct = W.encrypt_bytes(os.urandom(500_000), KEY)
    out = PhoneClient(c, fake, part_size=100 * 1024).upload(_blob("e"), ct, expire_after_parts=2)
    assert fake.files[out["file_id"]]["data"] == ct
    assert len(fake.tokens) >= 2 and fake.expired


def test_cookie_invalid_marks_connector_red(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    fake.auth_ok = False
    r = c.get("/api/wxbackup/115/account")
    assert r.status_code == 409 and "重新" in r.json()["detail"]
    rec = env["conns"].get("pan115")
    assert rec["status"] == "needs_reauth"
    r = c.post("/api/wxbackup/115/init", json={"name": _blob("z"), "size": 10, "sha1": "A" * 40})
    assert r.status_code == 409
    lst = c.get("/api/connections").json()["connections"]
    assert next(x for x in lst if x["id"] == "pan115")["status"] == "needs_reauth"
    # scanning again turns it green
    fake.auth_ok, fake.qr_states = True, [1, 2]
    _login(c)
    assert env["conns"].get("pan115")["status"] == "ok"


def test_complete_rejects_failed_callback_and_bad_names(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    r = c.post("/api/wxbackup/115/complete", json={"name": _blob("q"), "callback": {"state": False, "message": "no"}})
    assert r.status_code == 502
    for bad in ("../x.awb", "MM.sqlite", "ABCDEF.awb"):
        assert c.post("/api/wxbackup/115/init", json={"name": bad, "size": 1, "sha1": "A" * 40}).status_code == 400
    assert c.post("/api/wxbackup/115/init", json={"name": _blob("f"), "size": 1, "sha1": "A" * 40,
                                                  "folder": "a/../b"}).status_code == 400


def test_manifest_goes_to_manifests_dir_and_delete_only_known(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    phone = PhoneClient(c, fake)
    m = phone.upload("manifest-20261228T010203.awb", W.manifest_bytes({"v": 1, "entries": []}, KEY))
    assert fake.files[m["file_id"]]["cid"] == fake.dirs[f"/{WX.DEFAULT_FOLDER}/manifests"]
    a = phone.upload(_blob("old"), W.encrypt_bytes(b"old", KEY))
    r = c.post("/api/wxbackup/115/delete", json={"names": [_blob("old"), _blob("never-uploaded"), "../../etc"]}).json()
    assert r["deleted"] == 1 and fake.deleted == [a["file_id"]]
    assert c.get("/api/wxbackup/status").json()["files"]["count"] == 1


def test_custom_folder_and_dir_cache(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    PhoneClient(c, fake).upload(_blob("c1"), W.encrypt_bytes(b"1", KEY))
    r = c.post("/api/wxbackup/115/init", json={"name": _blob("c1"), "size": 5, "sha1": "B" * 40, "folder": "备份/微信"})
    assert r.status_code == 200
    assert f"/备份/微信/{_blob('c1')[:2]}" in fake.dirs
    n_getid = sum(1 for x in fake.calls if x.endswith("/files/getid"))
    c.post("/api/wxbackup/115/init", json={"name": _blob("c1"), "size": 5, "sha1": "C" * 40, "folder": "备份/微信"})
    assert sum(1 for x in fake.calls if x.endswith("/files/getid")) == n_getid   # cached
    # v4.0.96: STS token & OSS endpoint cached across init calls; explicit /token forces refresh
    n_tok = sum(1 for x in fake.calls if x.endswith("/3.0/gettoken.php"))
    n_ep = sum(1 for x in fake.calls if x.endswith("/3.0/getuploadinfo.php"))
    c.post("/api/wxbackup/115/init", json={"name": _blob("c2"), "size": 5, "sha1": "D" * 40, "folder": "备份/微信"})
    assert sum(1 for x in fake.calls if x.endswith("/3.0/gettoken.php")) == n_tok
    assert sum(1 for x in fake.calls if x.endswith("/3.0/getuploadinfo.php")) == n_ep
    assert c.post("/api/wxbackup/115/token", json={}).status_code == 200
    assert sum(1 for x in fake.calls if x.endswith("/3.0/gettoken.php")) == n_tok + 1


def test_report_and_status_and_disconnect(env):
    c, fake = env["c"], env["fake"]
    _login(c)
    rep = {"device": "iPhone", "enabled": True, "state": "running", "progress": {"done_bytes": 1, "total_bytes": 2},
           "last_error": "x" * 1000, "secret": "nope", "kcv": "abcd"}
    assert c.post("/api/wxbackup/report", json=rep).json()["ok"]
    st = c.get("/api/wxbackup/status").json()
    assert st["device"]["state"] == "running" and len(st["device"]["last_error"]) == 300 and "secret" not in st["device"]
    assert c.delete("/api/wxbackup/115").json()["ok"]
    assert env["secrets"].get_json(WX.SECRET) is None and env["conns"].get("pan115") is None
    assert c.post("/api/wxbackup/115/init", json={"name": _blob("d"), "size": 1, "sha1": "A" * 40}).status_code == 409
    # disconnect through the generic connector route also removes the cookie
    fake.qr_states = [1, 2]
    _login(c)
    assert env["secrets"].get_json(WX.SECRET)
    c.delete("/api/connections/pan115")
    assert env["secrets"].get_json(WX.SECRET) is None


def test_routes_mounted_in_main_and_no_byte_upload_route():
    src = (ROOT / "services/api/aiw_api/main.py").read_text(encoding="utf-8")
    assert "_wxb.mount(app, store, secrets, notifier, auth, conns=app.state.connections)" in src
    wx = (ROOT / "services/api/aiw_api/wxbackup.py").read_text(encoding="utf-8")
    assert "UploadFile" not in wx and "request.body" not in wx and "stream()" not in wx


# =============================================================================== 5. apps wiring
def test_ios_wiring():
    S = ROOT / "apps/ios/Sources"
    eng = (S / "WxBackup.swift").read_text(encoding="utf-8")
    # battery first: no BGTask, no timers, no extra assertions of its own; only charging + Wi‑Fi
    assert "BGTaskScheduler" not in eng and "Timer.scheduledTimer" not in eng and "DispatchSource.makeTimerSource" not in eng
    assert "AIWAcquireNativeBackgroundAssertion" not in eng
    assert "allowsCellularAccess = false" in eng and "NWPathMonitor(requiredInterfaceType: .wifi)" in eng
    assert "sqlite3_backup_init" in eng and "SQLITE_OPEN_READONLY" in eng
    assert "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly" in eng and "deviceOwnerAuthentication" in eng
    assert '"/api/wxbackup/115/init"' in eng and '"/api/wxbackup/115/complete"' in eng and '"/api/wxbackup/115/resume"' in eng
    hb = (S / "UIControl.swift").read_text(encoding="utf-8")
    assert 'WxBackup.shared.opportunity("保活心跳")' in hb
    st = (S / "SettingsView.swift").read_text(encoding="utf-8")
    assert 'Text("进阶")' in st and "WxBackupView()" in st
    crypto = (S / "WxBackupCrypto.swift").read_text(encoding="utf-8")
    assert "import UIKit" not in crypto and '"aiw-wxbackup/file/v1"' in crypto and "AES.GCM.seal" in crypto
    oss = (S / "WxBackupOSS.swift").read_text(encoding="utf-8")
    assert "import UIKit" not in oss and "HMAC<Insecure.SHA1>" in oss


def test_web_wiring():
    ui = (ROOT / "apps/web/ui.js").read_text(encoding="utf-8")
    assert '{ id: "pan115"' in ui and "/api/wxbackup/115/login" in ui and "/api/wxbackup/status" in ui
