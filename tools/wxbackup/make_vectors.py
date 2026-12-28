#!/usr/bin/env python3
"""生成 tests/data/wxbackup_vectors.json：Python 参考实现（wxcrypto.py / osssign.py）的结果，供 Swift 端逐字节核对。

    python3 tools/wxbackup/make_vectors.py            # 重写向量文件
    python3 tools/wxbackup/make_vectors.py --check    # 只检查现有文件和当前实现一致（tests 里也会跑）
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import osssign  # noqa: E402
import wxcrypto as W  # noqa: E402

OUT = HERE.parent.parent / "tests" / "data" / "wxbackup_vectors.json"
SIZES = [0, 1, 1000, 65535, 65536, 65537, 200000]


def pattern(n: int) -> bytes:
    return bytes((i * 31 + 7) & 0xFF for i in range(n))


def build() -> dict:
    root = hashlib.sha256(b"aiw-wxbackup test root").digest()
    nk = W.name_key(root)
    files = []
    for n in SIZES:
        salt = hashlib.sha256(b"salt%d" % n).digest()[:16]
        prefix = hashlib.sha256(b"prefix%d" % n).digest()[:8]
        import io
        out = io.BytesIO()
        r = W.encrypt_stream(io.BytesIO(pattern(n)), out, root, n, W.KIND_FILE, salt, prefix)
        ct = out.getvalue()
        assert W.decrypt_bytes(ct, root) == pattern(n)
        files.append({"size": n, "salt": salt.hex(), "prefix": prefix.hex(), "plain_sha1": r["plain_sha1"],
                      "cipher_sha1": r["cipher_sha1"], "preid": r["preid"], "cipher_size": r["cipher_size"],
                      **({"cipher_hex": ct.hex()} if n <= 1000 else {})})
    names = [{"path": p, "version": v, "blob": W.blob_name(nk, p, v)} for p, v in [
        ("0123456789abcdef0123456789abcdef/DB/MM.sqlite", "20261228T010203"),
        ("0123456789abcdef0123456789abcdef/Img/ab/cd.pic", W.media_version(12345, 1766880000.9)),
        ("微信/中文 路径/文件.txt", "1:2"),
    ]]
    rk = W.recovery_key(root)
    oss = []
    cases = [
        ("POST", "", "application/octet-stream", {"x-oss-security-token": "STS.tok"}, {"uploads": ""}),
        ("POST", "", "application/octet-stream", {"x-oss-security-token": "STS.tok"}, {"uploads": "", "sequential": ""}),
        ("PUT", "", "application/octet-stream", {"x-oss-security-token": "STS.tok", "x-oss-callback": "eyJjYWxsYmFja1VybCI6IjEifQ==",
                                                "x-oss-callback-var": "eyJ4OmEiOiJiIn0="}, {}),
        ("PUT", "", "application/octet-stream", {"x-oss-security-token": "STS.tok"}, {"partNumber": "3", "uploadId": "ABCDEF0123"}),
        ("GET", "", "", {"x-oss-security-token": "STS.tok"}, {"uploadId": "ABCDEF0123", "max-parts": "1000",
                                                              "part-number-marker": "2"}),
        ("POST", "", "application/xml", {"x-oss-security-token": "STS.tok", "x-oss-callback": "eyJjYWxsYmFja1VybCI6IjEifQ==",
                                         "x-oss-callback-var": "eyJ4OmEiOiJiIn0="}, {"uploadId": "ABCDEF0123"}),
    ]
    for verb, md5, ctype, headers, query in cases:
        date = "Mon, 28 Dec 2026 01:02:03 GMT"
        bucket, key = "fhnfile", "a1/b2/0123456789abcdef.awb"
        sts = osssign.string_to_sign(verb, md5, ctype, date, headers, bucket, key, query)
        oss.append({"verb": verb, "md5": md5, "ctype": ctype, "date": date, "headers": headers, "bucket": bucket, "key": key,
                    "query": query, "id": "STS.id", "secret": "s3cr3t/+=", "sts": sts,
                    "auth": osssign.authorization("STS.id", "s3cr3t/+=", verb, md5, ctype, date, headers, bucket, key, query)})
    manifest_doc = {"v": 1, "created": "2026-12-28T01:02:03Z", "root": "Documents", "kcv": W.kcv(root),
                    "entries": [{"p": names[0]["path"], "t": "db", "b": names[0]["blob"], "v": "20261228T010203", "s": 4096,
                                 "h": hashlib.sha1(b"x").hexdigest().upper()}]}
    return {"root": root.hex(), "recovery_key": rk, "recovery_key_messy": " " + rk.lower().replace("-", " ") + " ",
            "kcv": W.kcv(root), "names": names, "files": files, "oss": oss,
            "manifest_json": json.dumps(manifest_doc, ensure_ascii=False, separators=(",", ":"))}


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    v = build()
    if "--check" in argv:
        cur = json.loads(OUT.read_text(encoding="utf-8"))
        if cur != v:
            print("向量文件和当前实现不一致：重新运行 make_vectors.py", file=sys.stderr)
            return 1
        print("ok")
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(v, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
