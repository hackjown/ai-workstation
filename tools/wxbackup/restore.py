#!/usr/bin/env python3
"""v4.0.94 微信加密备份 · 恢复工具。

用法（先用 115 客户端把整个「aiw 微信备份」目录下载到本地，比如 ~/Downloads/aiw 微信备份）：

    python3 tools/wxbackup/restore.py --src "~/Downloads/aiw 微信备份" --out ~/wx-restore
        → 提示输入恢复密钥（AWB1-…），按最新的清单把文件还原成微信 Documents 的原始目录结构：
          ~/wx-restore/Documents/<账号目录>/DB/MM.sqlite …
    --key AWB1-…            直接给恢复密钥（会留在 shell 历史里，慎用；也可 --key-file 或环境变量 AIW_WXB_KEY）
    --manifest 路径         用指定的清单（默认：src 里时间最新的 manifests/manifest-*.awb）
    --all-versions          数据库的每个历史快照都还原到 _versions/<路径>@<快照时间>
    --verify                只解密校验，不写文件
    --decrypt-file IN OUT   单独解密一个 .awb 文件（清单文件会解出 JSON）

依赖：Python 3.9+ 和 cryptography（pip install cryptography）。全部在本机完成，不联网。
每个文件解密后都核对明文 SHA1；缺文件、密钥不对、文件损坏都会列出来，退出码非 0。
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wxcrypto as W  # noqa: E402


def _index(src: Path) -> dict[str, Path]:
    idx: dict[str, Path] = {}
    for dirpath, _dirs, files in os.walk(src):
        for fn in files:
            if fn.endswith(".awb"):
                idx.setdefault(fn, Path(dirpath) / fn)
    return idx


def find_manifests(src: Path) -> list[Path]:
    out = []
    for dirpath, _dirs, files in os.walk(src):
        for fn in files:
            if fn.startswith("manifest-") and fn.endswith(".awb"):
                out.append(Path(dirpath) / fn)
    return sorted(out, key=lambda p: p.name)


def load_manifest(path: Path, root: bytes) -> dict:
    return W.read_manifest(path.read_bytes(), root)


def _safe_rel(p: str) -> str:
    parts = [x for x in p.replace("\\", "/").split("/") if x not in ("", ".", "..")]
    if not parts:
        raise W.WxCryptoError(f"清单里的路径不合法：{p!r}")
    return "/".join(parts)


def latest_entries(entries: list[dict]) -> list[dict]:
    """媒体每个路径一条（最新）；数据库每个路径取最新快照（版本字符串是 UTC 时间，可直接比较）。"""
    best: dict[str, dict] = {}
    for e in entries:
        p = e["p"]
        cur = best.get(p)
        if cur is None or str(e.get("v", "")) > str(cur.get("v", "")):
            best[p] = e
    # raw 方式备份的数据库带 -wal 条目：只要和主库同一个快照版本
    out = []
    for p, e in best.items():
        if p.endswith("-wal") and e.get("t") == "db":
            main = best.get(p[:-4])
            if main and main.get("v") != e.get("v"):
                continue
        out.append(e)
    return sorted(out, key=lambda e: e["p"])


def decrypt_to(blob: Path, root: bytes, out: Path | None, want_sha1: str = "") -> tuple[int, str]:
    h = hashlib.sha1()
    n = 0
    tmp = None
    fo = None
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".part")
        fo = open(tmp, "wb")
    try:
        with open(blob, "rb") as fi:
            for pt in W.decrypt_iter(fi, root):
                h.update(pt)
                n += len(pt)
                if fo:
                    fo.write(pt)
    except Exception:
        if fo:
            fo.close()
            tmp.unlink(missing_ok=True)
        raise
    dig = h.hexdigest().upper()
    if want_sha1 and dig != want_sha1.upper():
        if fo:
            fo.close()
            tmp.unlink(missing_ok=True)
        raise W.WxCryptoError(f"明文 SHA1 不符（{dig} ≠ {want_sha1}）")
    if fo:
        fo.close()
        os.replace(tmp, out)
    return n, dig


def restore(src: Path, out: Path | None, root: bytes, manifest: Path | None = None, all_versions: bool = False,
            log=print) -> dict:
    manifests = [manifest] if manifest else find_manifests(src)
    if not manifests:
        raise W.WxCryptoError(f"{src} 里没找到清单（manifests/manifest-*.awb）")
    mpath = manifests[-1]
    doc = load_manifest(mpath, root)
    if doc.get("kcv") and doc["kcv"] != W.kcv(root):
        raise W.WxCryptoError("恢复密钥和这份清单不匹配")
    idx = _index(src)
    entries = doc.get("entries") or []
    todo = latest_entries(entries)
    report = {"manifest": mpath.name, "created": doc.get("created"), "total": len(todo), "ok": 0, "bytes": 0,
              "missing": [], "bad": [], "versions": 0}
    base = (out / (doc.get("root") or "Documents")) if out else None
    for e in todo:
        rel = _safe_rel(e["p"])
        blob = idx.get(e["b"])
        if blob is None:
            report["missing"].append(rel)
            continue
        try:
            n, _ = decrypt_to(blob, root, (base / rel) if base else None, e.get("h", ""))
            if base and e.get("m"):
                try:
                    os.utime(base / rel, (float(e["m"]), float(e["m"])))
                except OSError:
                    pass
            report["ok"] += 1
            report["bytes"] += n
        except W.WxCryptoError as ex:
            report["bad"].append(f"{rel}: {ex}")
    if all_versions:
        for e in entries:
            if e.get("t") != "db":
                continue
            blob = idx.get(e["b"])
            if blob is None:
                continue
            rel = _safe_rel(e["p"])
            target = (out / "_versions" / f"{rel}@{e.get('v', '')}") if out else None
            try:
                decrypt_to(blob, root, target, e.get("h", ""))
                report["versions"] += 1
            except W.WxCryptoError as ex:
                report["bad"].append(f"{rel}@{e.get('v')}: {ex}")
    log(f"清单 {report['manifest']}（{report['created']}）：{report['ok']}/{report['total']} 个文件"
        f"{'已还原' if out else '校验通过'}，共 {report['bytes'] / 1048576:.1f} MB")
    if report["missing"]:
        log(f"缺 {len(report['missing'])} 个文件（没下载全？）：" + "、".join(report["missing"][:10]))
    if report["bad"]:
        log(f"{len(report['bad'])} 个文件解密失败：" + "；".join(report["bad"][:10]))
    return report


def _read_key(a) -> bytes:
    txt = a.key or os.environ.get("AIW_WXB_KEY", "")
    if not txt and a.key_file:
        txt = Path(a.key_file).expanduser().read_text(encoding="utf-8")
    if not txt:
        txt = getpass.getpass("恢复密钥（AWB1-…）：")
    return W.parse_recovery_key(txt)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="aiw 微信加密备份恢复工具（AWB1）")
    ap.add_argument("--src", help="从 115 下载下来的备份目录")
    ap.add_argument("--out", help="还原到这个目录（会建 Documents/ 子目录）")
    ap.add_argument("--key")
    ap.add_argument("--key-file")
    ap.add_argument("--manifest")
    ap.add_argument("--all-versions", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--decrypt-file", nargs=2, metavar=("IN", "OUT"))
    a = ap.parse_args(argv)
    try:
        root = _read_key(a)
        if a.decrypt_file:
            src, dst = Path(a.decrypt_file[0]).expanduser(), Path(a.decrypt_file[1]).expanduser()
            if W.peek_kind(str(src)) == W.KIND_MANIFEST:
                dst.write_text(json.dumps(load_manifest(src, root), ensure_ascii=False, indent=1), encoding="utf-8")
            else:
                decrypt_to(src, root, dst)
            print(f"已解密到 {dst}")
            return 0
        if not a.src or (not a.out and not a.verify):
            ap.error("需要 --src，以及 --out 或 --verify")
        rep = restore(Path(a.src).expanduser(), None if a.verify else Path(a.out).expanduser(), root,
                      Path(a.manifest).expanduser() if a.manifest else None, a.all_versions)
        return 0 if not rep["missing"] and not rep["bad"] else 2
    except W.WxCryptoError as e:
        print(f"失败：{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
