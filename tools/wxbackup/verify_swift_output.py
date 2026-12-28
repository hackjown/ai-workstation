#!/usr/bin/env python3
"""CI: Python 解密 Swift（WxBackupCrypto.swift）写出的清单和文件，确认 iPhone 加密的东西恢复工具解得开。

    python3 tools/wxbackup/verify_swift_output.py tests/data/wxbackup_vectors.json /tmp/wxb-swift
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wxcrypto as W  # noqa: E402


def pattern(n: int) -> bytes:
    return bytes((i * 31 + 7) & 0xFF for i in range(n))


def main(vec: str, out: str) -> int:
    v = json.loads(Path(vec).read_text(encoding="utf-8"))
    root = bytes.fromhex(v["root"])
    m = W.read_manifest((Path(out) / "manifest.awb").read_bytes(), root)
    assert m == json.loads(v["manifest_json"]), "manifest differs"
    assert W.decrypt_bytes((Path(out) / "file.awb").read_bytes(), root) == pattern(150_001), "file differs"
    print("OK: Python decrypted the Swift manifest and file")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
