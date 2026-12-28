"""v4.0.94 微信加密备份：加密格式（AWB1）的参考实现。

iPhone 端（apps/ios/Sources/WxBackupCrypto.swift）按同一格式加密，恢复工具（restore.py）用这里解密；
tests/data/wxbackup_vectors.json 由 make_vectors.py 生成，CI（.github/workflows/wxbackup-vectors.yml）在 macOS 上用
Swift 代码逐字节核对，保证两边一致。

根密钥 root（32 字节随机数）只存在 iPhone 钥匙串里，并以「恢复密钥」形式给用户抄写：
    AWB1-XXXX-XXXX-…    = "AWB1-" + base32(root ‖ sha256(root)[:2])（RFC 4648 字母表、无填充，55 个字符，每 4 个一组）

派生（HKDF-SHA256）：
    file_key = HKDF(ikm=root, salt=<文件头里的 16 字节随机盐>, info="aiw-wxbackup/file/v1", 32 字节)
    name_key = HKDF(ikm=root, salt=b"",                     info="aiw-wxbackup/name/v1", 32 字节)
    kcv      = HMAC-SHA256(name_key, "aiw-wxbackup/kcv")[:8] 的 hex  —— 密钥指纹，不泄露密钥

密文文件 = 64 字节文件头 + N 段：
    头  0  "AWB1"            4
        4  版本 = 1           1
        5  类型 0=文件 1=清单  1
        6  log2(段大小) = 16   1   （64 KiB）
        7  0                  1
        8  盐                 16
       24  nonce 前缀          8
       32  明文长度 u64 大端    8
       40  0                  24
    段 i（i 从 0 起，N = max(1, ceil(明文长度/段大小))，空文件也有 1 个空段）：
        AES-256-GCM(file_key, nonce = 前缀 ‖ be32(i), 明文段, AAD = 文件头 ‖ be32(i) ‖ 末段标记(1 字节，最后一段为 1))
        → 密文段 ‖ 16 字节 tag
    每段独立认证；文件头、段序号和末段标记都在 AAD 里，所以改头、调换段、截断都会解密失败。

115 上的文件名不含任何明文：blob = hex(HMAC-SHA256(name_key, 相对路径 ‖ 0x00 ‖ 版本))[:40] + ".awb"，
媒体的「版本」= "大小:mtime(整数秒)"，数据库快照的「版本」= 快照时间 "YYYYMMDDTHHMMSS"（UTC）。
放在「目标目录/前两位 hex/」下面，清单放在「目标目录/manifests/manifest-YYYYMMDDTHHMMSS.awb」。
清单 = raw DEFLATE（RFC 1951，iOS 的 NSData.compressed(using: .zlib) 就是这个）压缩的 UTF-8 JSON，再按同一格式加密
（类型 1），内容见 restore.py。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import struct
import zlib
from typing import BinaryIO, Callable, Iterator, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"AWB1"
VERSION = 1
KIND_FILE, KIND_MANIFEST = 0, 1
SEG_LOG2 = 16
SEG = 1 << SEG_LOG2
HEADER = 64
TAG = 16
INFO_FILE = b"aiw-wxbackup/file/v1"
INFO_NAME = b"aiw-wxbackup/name/v1"
KCV_MSG = b"aiw-wxbackup/kcv"
RK_PREFIX = "AWB1-"
B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


class WxCryptoError(ValueError):
    pass


# ------------------------------------------------------------------ keys
def hkdf(ikm: bytes, salt: bytes, info: bytes, n: int = 32) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt or None, info=info).derive(ikm)


def file_key(root: bytes, salt: bytes) -> bytes:
    return hkdf(root, salt, INFO_FILE)


def name_key(root: bytes) -> bytes:
    return hkdf(root, b"", INFO_NAME)


def kcv(root: bytes) -> str:
    return hmac.new(name_key(root), KCV_MSG, hashlib.sha256).hexdigest()[:16]


def b32encode(b: bytes) -> str:
    return base64.b32encode(b).decode("ascii").rstrip("=")


def b32decode(s: str) -> bytes:
    s = s.upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def recovery_key(root: bytes) -> str:
    if len(root) != 32:
        raise WxCryptoError("根密钥必须是 32 字节")
    body = b32encode(root + hashlib.sha256(root).digest()[:2])
    return RK_PREFIX + "-".join(body[i:i + 4] for i in range(0, len(body), 4))


def parse_recovery_key(text: str) -> bytes:
    """恢复密钥 -> 根密钥。允许空格、小写、省略 AWB1- 前缀；把容易抄错的 0/1/8 当成 O/I/B。"""
    t = "".join(ch for ch in (text or "").upper() if ch.isascii() and ch.isalnum())
    if len(t) == 59 and t.startswith("AWB1"):
        t = t[4:]
    t = t.replace("0", "O").replace("1", "I").replace("8", "B")
    if len(t) != 55 or any(ch not in B32 for ch in t):
        raise WxCryptoError("恢复密钥格式不对：应为 AWB1- 开头、55 个字母数字（不含分隔符）")
    raw = b32decode(t)
    root, chk = raw[:32], raw[32:34]
    if hashlib.sha256(root).digest()[:2] != chk:
        raise WxCryptoError("恢复密钥校验失败，可能抄错了某几位")
    return root


# ------------------------------------------------------------------ names
def blob_name(nkey: bytes, rel_path: str, version: str) -> str:
    mac = hmac.new(nkey, rel_path.encode("utf-8") + b"\x00" + version.encode("utf-8"), hashlib.sha256).hexdigest()
    return mac[:40] + ".awb"


def blob_dir(blob: str) -> str:
    return blob[:2]


def media_version(size: int, mtime: float) -> str:
    return f"{int(size)}:{int(mtime)}"


# ------------------------------------------------------------------ header / sizes
def make_header(kind: int, salt: bytes, prefix: bytes, size: int) -> bytes:
    if len(salt) != 16 or len(prefix) != 8:
        raise WxCryptoError("盐 16 字节、nonce 前缀 8 字节")
    h = MAGIC + bytes([VERSION, kind, SEG_LOG2, 0]) + salt + prefix + struct.pack(">Q", size) + b"\x00" * 24
    assert len(h) == HEADER
    return h


def parse_header(h: bytes) -> dict:
    if len(h) < HEADER or h[:4] != MAGIC:
        raise WxCryptoError("不是 AWB1 加密文件")
    if h[4] != VERSION:
        raise WxCryptoError(f"不支持的格式版本 {h[4]}")
    if h[6] < 10 or h[6] > 24:
        raise WxCryptoError("段大小不合法")
    return {"kind": h[5], "seg": 1 << h[6], "salt": h[8:24], "prefix": h[24:32],
            "size": struct.unpack(">Q", h[32:40])[0], "raw": h[:HEADER]}


def segments(size: int, seg: int = SEG) -> int:
    return max(1, math.ceil(size / seg))


def cipher_size(size: int, seg: int = SEG) -> int:
    return HEADER + size + TAG * segments(size, seg)


def _nonce(prefix: bytes, i: int) -> bytes:
    return prefix + struct.pack(">I", i)


def _aad(header: bytes, i: int, final: bool) -> bytes:
    return header + struct.pack(">I", i) + (b"\x01" if final else b"\x00")


# ------------------------------------------------------------------ encrypt / decrypt
def encrypt_stream(src: BinaryIO, dst: BinaryIO, root: bytes, size: int, kind: int = KIND_FILE,
                   salt: Optional[bytes] = None, prefix: Optional[bytes] = None,
                   on_plain: Optional[Callable[[bytes], None]] = None) -> dict:
    """明文流 -> 密文流。返回 {plain_sha1, cipher_sha1, preid(密文前 128 KiB 的 SHA1), cipher_size}，大写 hex。"""
    salt = salt if salt is not None else os.urandom(16)
    prefix = prefix if prefix is not None else os.urandom(8)
    header = make_header(kind, salt, prefix, size)
    aes = AESGCM(file_key(root, salt))
    ph, ch, pre = hashlib.sha1(), hashlib.sha1(), hashlib.sha1()
    written = [0]

    def out(b: bytes):
        dst.write(b)
        ch.update(b)
        left = 128 * 1024 - written[0]
        if left > 0:
            pre.update(b[:left])
        written[0] += len(b)

    out(header)
    n = segments(size)
    got = 0
    for i in range(n):
        want = min(SEG, size - got)
        buf = src.read(want) if want else b""
        if len(buf) != want:
            raise WxCryptoError("文件在加密过程中变短了（被修改？）")
        got += len(buf)
        ph.update(buf)
        if on_plain:
            on_plain(buf)
        out(aes.encrypt(_nonce(prefix, i), buf, _aad(header, i, i == n - 1)))
    return {"plain_sha1": ph.hexdigest().upper(), "cipher_sha1": ch.hexdigest().upper(),
            "preid": pre.hexdigest().upper(), "cipher_size": written[0]}


def encrypt_bytes(data: bytes, root: bytes, kind: int = KIND_FILE, salt: Optional[bytes] = None,
                  prefix: Optional[bytes] = None) -> bytes:
    import io
    out = io.BytesIO()
    encrypt_stream(io.BytesIO(data), out, root, len(data), kind, salt, prefix)
    return out.getvalue()


def decrypt_iter(src: BinaryIO, root: bytes) -> Iterator[bytes]:
    hd = parse_header(src.read(HEADER))
    aes = AESGCM(file_key(root, hd["salt"]))
    size, seg = hd["size"], hd["seg"]
    n = segments(size, seg)
    left = size
    for i in range(n):
        want = min(seg, left)
        blk = src.read(want + TAG)
        if len(blk) != want + TAG:
            raise WxCryptoError(f"密文被截断（第 {i + 1}/{n} 段不完整）")
        try:
            pt = aes.decrypt(_nonce(hd["prefix"], i), blk, _aad(hd["raw"], i, i == n - 1))
        except Exception:  # cryptography.exceptions.InvalidTag
            raise WxCryptoError(f"第 {i + 1}/{n} 段认证失败：恢复密钥不对，或文件损坏/被改过") from None
        left -= len(pt)
        yield pt
    if src.read(1):
        raise WxCryptoError("密文末尾有多余数据")


def decrypt_bytes(data: bytes, root: bytes) -> bytes:
    import io
    return b"".join(decrypt_iter(io.BytesIO(data), root))


def peek_kind(path: str) -> int:
    with open(path, "rb") as f:
        return parse_header(f.read(HEADER))["kind"]


# ------------------------------------------------------------------ manifest
def deflate(b: bytes) -> bytes:
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    return c.compress(b) + c.flush()


def inflate(b: bytes) -> bytes:
    return zlib.decompress(b, -15)


def manifest_bytes(doc: dict, root: bytes, salt: Optional[bytes] = None, prefix: Optional[bytes] = None) -> bytes:
    raw = deflate(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return encrypt_bytes(raw, root, KIND_MANIFEST, salt, prefix)


def read_manifest(data: bytes, root: bytes) -> dict:
    with_hdr = parse_header(data[:HEADER])
    if with_hdr["kind"] != KIND_MANIFEST:
        raise WxCryptoError("这不是清单文件")
    return json.loads(inflate(decrypt_bytes(data, root)).decode("utf-8"))
