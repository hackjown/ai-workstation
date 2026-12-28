"""v4.0.95 微信加密备份（AWB1）与明文 Documents 的本地只读解析、按需解密与导出引擎。

支持两种数据源（全部本机离线，不联网）：
  1. 从 115 网盘下载的加密备份目录（含 manifests/manifest-*.awb + 00..ff/*.awb + 恢复密钥 AWB1-…）
     → 启动时仅解密清单和数据库（DB/*.sqlite），图片/视频/语音/文件在预览或导出时按需流式解密，无需先把几十 GB 全部展开。
  2. 已经用 restore.py 解密还原好的明文目录（含 Documents/<32位账号目录>/...），无需密钥直接读取。
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import restore as _restore  # noqa: E402
import wxcrypto as W  # noqa: E402

ACCOUNT_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
CHAT_TABLE_RE = re.compile(r"^Chat_([0-9a-f]{32})$", re.I)
ZERO_ACCOUNT = "0" * 32

# MIME fallback for WeChat custom extensions
EXT_MIME = {
    ".pic": "image/jpeg",
    ".pic_hd": "image/jpeg",
    ".pic_thum": "image/jpeg",
    ".video_thum": "image/jpeg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".aud": "application/octet-stream",
    ".silk": "application/octet-stream",
    ".amr": "audio/amr",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
}


# ---------------------------------------------------------------------- protobuf wire reader
def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 64:
            break
    return val, n


def parse_pb_strings(blob: bytes | memoryview | str | None) -> dict[int, str]:
    """Minimal zero-dependency protobuf wire reader extracting UTF-8 string fields from iOS WeChat contact blobs."""
    if not blob:
        return {}
    if isinstance(blob, str):
        return {1: blob}
    buf = bytes(blob)
    out: dict[int, str] = {}
    pos, n = 0, len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_no = tag >> 3
        wire = tag & 7
        if field_no <= 0:
            break
        if wire == 0:
            _, pos = _read_varint(buf, pos)
        elif wire == 1:
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            if length < 0 or pos + length > n:
                break
            chunk = buf[pos : pos + length]
            pos += length
            try:
                txt = chunk.decode("utf-8")
                if txt and field_no not in out:
                    out[field_no] = txt
            except UnicodeDecodeError:
                pass
        elif wire == 5:
            pos += 4
        else:
            break
    return out


def _detect_image_mime(head: bytes, fallback: str = "image/jpeg") -> str:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return fallback


# ---------------------------------------------------------------------- audio transcoding (SILK/AMR -> WAV)
def transcode_wechat_audio(raw_path: Path, out_wav: Path) -> bool:
    """Convert WeChat .aud (SILK v3 / AMR / MP3 / M4A) into browser-playable WAV when possible."""
    if out_wav.is_file() and out_wav.stat().st_size > 44:
        return True
    try:
        head = raw_path.read_bytes()[:16]
    except OSError:
        return False
    ffmpeg = shutil.which("ffmpeg")
    is_silk = head.startswith(b"\x02#!SILK_V3") or head.startswith(b"#!SILK_V3")
    if is_silk:
        # Try optional `pilk` Python decoder (pip install pilk) + ffmpeg PCM -> WAV
        try:
            import pilk  # type: ignore
            pcm = out_wav.with_suffix(".pcm")
            pilk.decode(str(raw_path), str(pcm))
            if ffmpeg and pcm.is_file():
                r = subprocess.run(
                    [ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm), str(out_wav)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                )
                pcm.unlink(missing_ok=True)
                if r.returncode == 0 and out_wav.is_file():
                    return True
            pcm.unlink(missing_ok=True)
        except Exception:
            pass
    # Try direct ffmpeg decode (works for AMR-NB/WB, MP3, M4A, OGG, WAV, etc.)
    if ffmpeg:
        try:
            r = subprocess.run(
                [ffmpeg, "-y", "-i", str(raw_path), "-ar", "24000", "-ac", "1", str(out_wav)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
            if r.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
                return True
        except Exception:
            pass
    return False


# ---------------------------------------------------------------------- virtual backup filesystem
class BackupSource:
    """Unified read-only source for either an encrypted AWB1 backup folder OR a plaintext Documents folder."""

    def __init__(self, src: Path, recovery_key: str = "", manifest_name: str = ""):
        self.src = Path(src).expanduser().resolve()
        if not self.src.exists():
            raise ValueError(f"找不到目录：{self.src}")
        self.mode = "plain"
        self.manifest_name = ""
        self.manifest_created = ""
        self.manifests: list[str] = []
        self._root_key: Optional[bytes] = None
        self._entries: dict[str, dict] = {}       # rel_path -> manifest entry
        self._blob_index: dict[str, Path] = {}    # blob_name -> .awb file path
        self._plain_root: Optional[Path] = None
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="aiw-wxview-"))
        self._lock = threading.Lock()

        manifests = _restore.find_manifests(self.src)
        if manifests:
            self.mode = "encrypted"
            self.manifests = [m.name for m in manifests]
            if not recovery_key.strip():
                raise ValueError("检测到加密的 115 微信备份，请输入恢复密钥（AWB1-…）")
            self._root_key = W.parse_recovery_key(recovery_key)
            chosen = next((m for m in manifests if m.name == manifest_name), manifests[-1])
            doc = _restore.load_manifest(chosen, self._root_key)
            if doc.get("kcv") and doc["kcv"] != W.kcv(self._root_key):
                raise ValueError("恢复密钥与该份备份清单不匹配，请检查密钥是否抄写有误")
            self.manifest_name = chosen.name
            self.manifest_created = str(doc.get("created") or "")
            self._blob_index = _restore._index(self.src)
            for e in _restore.latest_entries(doc.get("entries") or []):
                rel = _restore._safe_rel(e["p"])
                self._entries[rel] = e
        else:
            # Plaintext restored folder (either parent containing Documents/ or Documents/ itself)
            docs = self.src / "Documents"
            self._plain_root = docs if docs.is_dir() else self.src

    def close(self) -> None:
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def list_paths(self) -> list[str]:
        if self.mode == "encrypted":
            return sorted(self._entries.keys())
        assert self._plain_root is not None
        out: list[str] = []
        for dirpath, _dirs, files in os.walk(self._plain_root):
            base = Path(dirpath)
            for fn in files:
                rel = (base / fn).relative_to(self._plain_root).as_posix()
                out.append(rel)
        return sorted(out)

    def exists(self, rel_path: str) -> bool:
        rel = rel_path.lstrip("/")
        if self.mode == "encrypted":
            e = self._entries.get(rel)
            return bool(e and e.get("b") in self._blob_index)
        assert self._plain_root is not None
        return (self._plain_root / rel).is_file()

    def materialize(self, rel_path: str) -> Optional[Path]:
        """Return a readable local Path for `rel_path`, lazily decrypting once into temp cache if encrypted."""
        rel = rel_path.lstrip("/")
        if self.mode == "plain":
            assert self._plain_root is not None
            p = (self._plain_root / rel).resolve()
            try:
                p.relative_to(self._plain_root.resolve())
            except ValueError:
                return None
            return p if p.is_file() else None

        e = self._entries.get(rel)
        if not e:
            return None
        blob = self._blob_index.get(e.get("b", ""))
        if not blob or not blob.is_file():
            return None
        safe_dest = (self._tmp_dir / "files" / rel).resolve()
        try:
            safe_dest.relative_to((self._tmp_dir / "files").resolve())
        except ValueError:
            return None
        with self._lock:
            if safe_dest.is_file():
                return safe_dest
            assert self._root_key is not None
            _restore.decrypt_to(blob, self._root_key, safe_dest, e.get("h", ""))
            # If this is a raw-copied sqlite DB, also materialize matching -wal beside it if present
            if rel.endswith((".sqlite", ".sqlite3", ".db")):
                wal_rel = rel + "-wal"
                wal_e = self._entries.get(wal_rel)
                if wal_e and wal_e.get("v") == e.get("v"):
                    wal_blob = self._blob_index.get(wal_e.get("b", ""))
                    if wal_blob and wal_blob.is_file():
                        wal_dest = safe_dest.with_name(safe_dest.name + "-wal")
                        if not wal_dest.is_file():
                            _restore.decrypt_to(wal_blob, self._root_key, wal_dest, wal_e.get("h", ""))
            return safe_dest

    def audio_wav(self, rel_path: str) -> Optional[Path]:
        raw = self.materialize(rel_path)
        if not raw:
            return None
        key = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()
        wav = self._tmp_dir / "audio" / (key + ".wav")
        wav.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if transcode_wechat_audio(raw, wav):
                return wav
        return None


# ---------------------------------------------------------------------- iOS WeChat chat reader
class WeChatReader:
    """Indexes accounts, contacts, chats, and media from a BackupSource."""

    def __init__(self, source: BackupSource):
        self.source = source
        self.all_paths = source.list_paths()
        self.path_set = set(self.all_paths)
        self.accounts = self._discover_accounts()
        self._contacts_cache: dict[str, dict[str, dict]] = {}     # acct -> {md5_hash: contact_info}
        self._user_cache: dict[str, dict[str, dict]] = {}         # acct -> {username: contact_info}
        self._db_paths_cache: dict[str, list[str]] = {}           # acct -> [rel_path of message dbs]
        self._chat_index_cache: dict[str, list[dict]] = {}        # acct -> sorted chats list
        self._media_by_chat: dict[tuple[str, str], dict[str, list[str]]] = {}  # (acct, chat_hash) -> {local_id: [rels]}

    def _discover_accounts(self) -> list[dict]:
        seen: dict[str, dict] = {}
        for p in self.all_paths:
            parts = p.split("/")
            if len(parts) < 2:
                continue
            acct = parts[0]
            if not ACCOUNT_HEX_RE.match(acct) or acct == ZERO_ACCOUNT:
                continue
            st = seen.setdefault(acct, {"id": acct, "dbs": 0, "media": 0})
            if len(parts) >= 3 and parts[1] == "DB" and parts[-1].endswith((".sqlite", ".sqlite3", ".db")):
                st["dbs"] += 1
            else:
                st["media"] += 1
        # Keep accounts that actually have at least one DB
        valid = [v for v in seen.values() if v["dbs"] > 0]
        valid.sort(key=lambda x: (x["dbs"], x["media"]), reverse=True)
        return valid

    def _open_ro_db(self, rel_path: str) -> Optional[sqlite3.Connection]:
        p = self.source.materialize(rel_path)
        if not p or not p.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn
        except Exception:
            try:
                conn = sqlite3.connect(str(p), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                return conn
            except Exception:
                return None

    def _load_contacts(self, acct: str) -> tuple[dict[str, dict], dict[str, dict]]:
        if acct in self._contacts_cache:
            return self._contacts_cache[acct], self._user_cache[acct]
        by_hash: dict[str, dict] = {}
        by_user: dict[str, dict] = {}
        db_candidates = [
            f"{acct}/DB/WCDB_Contact.sqlite",
            f"{acct}/DB/MM.sqlite",
        ]
        for rel in db_candidates:
            if rel not in self.path_set:
                continue
            conn = self._open_ro_db(rel)
            if not conn:
                continue
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "Friend" not in tables:
                    continue
                cols = {r[1] for r in conn.execute("PRAGMA table_info(Friend)")}
                if "userName" not in cols:
                    continue
                sel = ["userName"]
                for c in ("dbContactRemark", "dbContactHeadImage", "type", "dbContactChatRoom"):
                    if c in cols:
                        sel.append(c)
                for row in conn.execute(f"SELECT {', '.join(sel)} FROM Friend"):
                    uname = str(row["userName"] or "").strip()
                    if not uname:
                        continue
                    rem = parse_pb_strings(row["dbContactRemark"]) if "dbContactRemark" in cols else {}
                    head = parse_pb_strings(row["dbContactHeadImage"]) if "dbContactHeadImage" in cols else {}
                    nickname = rem.get(1, "").strip()
                    alias = rem.get(2, "").strip()
                    remark = rem.get(3, "").strip()
                    display = remark or nickname or alias or uname
                    is_group = uname.endswith("@chatroom")
                    h = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
                    info = {
                        "username": uname,
                        "hash": h,
                        "remark": remark,
                        "nickname": nickname,
                        "alias": alias,
                        "display": display,
                        "is_group": is_group,
                        "avatar": head.get(2) or head.get(3) or "",
                    }
                    # Prefer WCDB_Contact info (loaded first)
                    if h not in by_hash or (not by_hash[h]["remark"] and remark):
                        by_hash[h] = info
                        by_user[uname] = info
            except Exception:
                pass
            finally:
                conn.close()
        self._contacts_cache[acct] = by_hash
        self._user_cache[acct] = by_user
        return by_hash, by_user

    def _message_dbs(self, acct: str) -> list[str]:
        if acct in self._db_paths_cache:
            return self._db_paths_cache[acct]
        prefix = f"{acct}/DB/"
        dbs = []
        for p in self.all_paths:
            if not p.startswith(prefix):
                continue
            fn = p[len(prefix):]
            if "/" in fn:
                continue
            if re.match(r"^(?:message_\d+|MM)\.sqlite$", fn, re.I):
                dbs.append(p)
        dbs.sort()
        self._db_paths_cache[acct] = dbs
        return dbs

    def _chat_media_index(self, acct: str, chat_hash: str) -> dict[str, list[str]]:
        key = (acct, chat_hash)
        if key in self._media_by_chat:
            return self._media_by_chat[key]
        out: dict[str, list[str]] = {}
        prefixes = (
            f"{acct}/Img/{chat_hash}/",
            f"{acct}/Video/{chat_hash}/",
            f"{acct}/Audio/{chat_hash}/",
            f"{acct}/OpenData/{chat_hash}/",
        )
        for p in self.all_paths:
            if not p.startswith(prefixes):
                continue
            rest = p.split(f"/{chat_hash}/", 1)[1]
            # Patterns: "<local_id>.pic", "<local_id>.pic_hd", "<local_id>.mp4", "<local_id>.aud", "<local_id>/filename.pdf"
            head = rest.split("/", 1)[0]
            lid = head.split(".", 1)[0]
            if lid.isdigit():
                out.setdefault(lid, []).append(p)
        self._media_by_chat[key] = out
        return out

    def list_chats(self, acct: str, query: str = "") -> list[dict]:
        if acct not in self._chat_index_cache:
            by_hash, _ = self._load_contacts(acct)
            agg: dict[str, dict] = {}
            for rel in self._message_dbs(acct):
                conn = self._open_ro_db(rel)
                if not conn:
                    continue
                try:
                    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    for tbl in tables:
                        m = CHAT_TABLE_RE.match(tbl)
                        if not m:
                            continue
                        ch = m.group(1).lower()
                        try:
                            row = conn.execute(
                                f'SELECT COUNT(*) AS n, MAX(CreateTime) AS last_ts FROM "{tbl}"'
                            ).fetchone()
                            cnt = int(row["n"] or 0) if row else 0
                            last_ts = int(row["last_ts"] or 0) if row else 0
                            if cnt <= 0:
                                continue
                            last_row = conn.execute(
                                f'SELECT Message, Type, Des FROM "{tbl}" ORDER BY CreateTime DESC, MesLocalID DESC LIMIT 1'
                            ).fetchone()
                        except Exception:
                            continue
                        prev = agg.get(ch)
                        contact = by_hash.get(ch) or {}
                        preview = _quick_preview(last_row["Type"] if last_row else 1, last_row["Message"] if last_row else "")
                        if prev is None:
                            agg[ch] = {
                                "chat_hash": ch,
                                "username": contact.get("username") or ch,
                                "display": contact.get("display") or f"未知联系人 ({ch[:8]})",
                                "remark": contact.get("remark") or "",
                                "nickname": contact.get("nickname") or "",
                                "is_group": bool(contact.get("is_group")),
                                "count": cnt,
                                "last_ts": last_ts,
                                "last_preview": preview,
                                "dbs": [rel],
                            }
                        else:
                            prev["count"] += cnt
                            prev["dbs"].append(rel)
                            if last_ts >= prev["last_ts"]:
                                prev["last_ts"] = last_ts
                                prev["last_preview"] = preview
                finally:
                    conn.close()
            chats = sorted(agg.values(), key=lambda x: (x["last_ts"], x["count"]), reverse=True)
            self._chat_index_cache[acct] = chats
        chats = self._chat_index_cache[acct]
        q = (query or "").strip().lower()
        if not q:
            return chats
        return [
            c for c in chats
            if q in c["display"].lower() or q in c["username"].lower() or q in c["remark"].lower() or q in c["nickname"].lower()
        ]

    def _raw_chat_rows(self, acct: str, chat_hash: str) -> list[dict]:
        chats = {c["chat_hash"]: c for c in self.list_chats(acct)}
        meta = chats.get(chat_hash)
        dbs = meta["dbs"] if meta else self._message_dbs(acct)
        rows: list[dict] = []
        for rel in dbs:
            conn = self._open_ro_db(rel)
            if not conn:
                continue
            try:
                tbls = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                        if r[0].lower() == f"chat_{chat_hash}"]
                for tbl in tbls:
                    cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")')}
                    q_cols = [c for c in ("MesLocalID", "MesSvrID", "CreateTime", "Message", "Type", "Des") if c in cols]
                    for r in conn.execute(f'SELECT {", ".join(q_cols)} FROM "{tbl}" ORDER BY CreateTime ASC, MesLocalID ASC'):
                        rows.append({
                            "local_id": int(r["MesLocalID"] or 0) if "MesLocalID" in cols else 0,
                            "svr_id": str(r["MesSvrID"] or "") if "MesSvrID" in cols else "",
                            "ts": int(r["CreateTime"] or 0) if "CreateTime" in cols else 0,
                            "raw": str(r["Message"] or "") if "Message" in cols else "",
                            "type": int(r["Type"] or 0) if "Type" in cols else 1,
                            "des": int(r["Des"] or 0) if "Des" in cols else 0,
                        })
            except Exception:
                pass
            finally:
                conn.close()
        rows.sort(key=lambda x: (x["ts"], x["local_id"]))
        return rows

    def parse_message(self, acct: str, chat_hash: str, is_group: bool, row: dict) -> dict:
        _, by_user = self._load_contacts(acct)
        media_map = self._chat_media_index(acct, chat_hash)
        mtype = row["type"]
        des = row["des"]
        is_me = (des == 0)
        raw = row["raw"]
        sender_id = ""
        sender_name = "我" if is_me else ""

        # Group chat messages from others start with `wxid_xxx:\n...`
        content = raw
        if is_group and not is_me and ":\n" in raw:
            cand, rest = raw.split(":\n", 1)
            if 2 <= len(cand) <= 64 and "\n" not in cand and not cand.startswith("<"):
                sender_id = cand.strip()
                content = rest
                cinfo = by_user.get(sender_id)
                sender_name = (cinfo or {}).get("display") or sender_id

        lid = str(row["local_id"])
        files = media_map.get(lid, [])

        kind = "text"
        text = ""
        extra: dict[str, Any] = {}

        if mtype == 1:
            kind = "text"
            text = content
        elif mtype == 3:
            kind = "image"
            # Pick best available image (hd -> normal -> thum)
            img = _pick_file(files, (".pic_hd", ".pic", ".jpg", ".png", ".pic_thum"))
            thum = _pick_file(files, (".pic_thum", ".pic", ".pic_hd"))
            extra = {"path": img or "", "thumb": thum or img or ""}
            text = "[图片]"
        elif mtype == 34:
            kind = "audio"
            aud = _pick_file(files, (".aud", ".silk", ".amr", ".mp3", ".wav", ".m4a"))
            dur_ms = _xml_attr_int(content, "voicelength")
            extra = {"path": aud or "", "duration_s": round(dur_ms / 1000.0, 1) if dur_ms else 0}
            text = f"[语音 {extra['duration_s']}秒]" if extra["duration_s"] else "[语音]"
        elif mtype in (43, 62):
            kind = "video"
            vid = _pick_file(files, (".mp4", ".mov"))
            thum = _pick_file(files, (".video_thum", ".jpg", ".pic_thum"))
            dur_s = _xml_attr_int(content, "playlength")
            extra = {"path": vid or "", "thumb": thum or "", "duration_s": dur_s}
            text = f"[视频 {dur_s}秒]" if dur_s else "[视频]"
        elif mtype == 47:
            kind = "sticker"
            cdn = _xml_attr_str(content, "cdnurl")
            extra = {"cdnurl": cdn}
            text = "[表情包]"
        elif mtype == 49:
            app_info = _parse_appmsg(content)
            sub_type = app_info.get("type", 0)
            if sub_type == 57 and app_info.get("refer_content"):
                kind = "quote"
                text = app_info.get("title") or ""
                extra = {
                    "refer_name": app_info.get("refer_name") or "",
                    "refer_content": app_info.get("refer_content") or "",
                }
            elif sub_type == 6:
                kind = "file"
                fpath = next((f for f in files if "/OpenData/" in f), files[0] if files else "")
                text = app_info.get("title") or (Path(fpath).name if fpath else "[文件]")
                extra = {"path": fpath, "title": text, "size": app_info.get("totallen") or 0}
            elif sub_type in (2000, 2001):
                kind = "transfer"
                text = app_info.get("title") or ("[红包]" if sub_type == 2001 else "[转账]")
                extra = {"des": app_info.get("des") or ""}
            else:
                kind = "link"
                text = app_info.get("title") or "[卡片消息]"
                extra = {"des": app_info.get("des") or "", "url": app_info.get("url") or "", "app_type": sub_type}
        elif mtype in (10000, 10002):
            kind = "system"
            text = _strip_xml_tags(content) or "[系统消息]"
        else:
            kind = "other"
            text = _strip_xml_tags(content)[:200] or f"[消息类型 {mtype}]"

        return {
            "id": row["local_id"],
            "svr_id": row["svr_id"],
            "ts": row["ts"],
            "time_str": datetime.fromtimestamp(row["ts"]).strftime("%Y-%m-%d %H:%M:%S") if row["ts"] else "",
            "is_me": is_me,
            "sender_id": sender_id,
            "sender": sender_name,
            "type": mtype,
            "kind": kind,
            "text": text,
            "extra": extra,
        }

    def get_messages(
        self,
        acct: str,
        chat_hash: str,
        *,
        page: int = 1,
        limit: int = 80,
        kind: str = "",
        q: str = "",
        from_ts: int = 0,
        to_ts: int = 0,
    ) -> dict:
        chats = {c["chat_hash"]: c for c in self.list_chats(acct)}
        meta = chats.get(chat_hash) or {"chat_hash": chat_hash, "display": chat_hash[:8], "is_group": False}
        raw_rows = self._raw_chat_rows(acct, chat_hash)
        if from_ts:
            raw_rows = [r for r in raw_rows if r["ts"] >= from_ts]
        if to_ts:
            raw_rows = [r for r in raw_rows if r["ts"] <= to_ts]
        parsed = [self.parse_message(acct, chat_hash, bool(meta.get("is_group")), r) for r in raw_rows]
        if kind and kind != "all":
            parsed = [m for m in parsed if m["kind"] == kind]
        q_low = (q or "").strip().lower()
        if q_low:
            parsed = [
                m for m in parsed
                if q_low in (m["text"] or "").lower()
                or q_low in (m["extra"].get("refer_content") or "").lower()
                or q_low in (m["extra"].get("des") or "").lower()
                or q_low in (m["sender"] or "").lower()
            ]
        total = len(parsed)
        limit = max(1, min(limit, 500))
        pages = max(1, (total + limit - 1) // limit)
        # Default page=1 shows the LATEST page (most recent messages at bottom, like WeChat!)
        if page <= 0:
            page = pages
        page = min(page, pages)
        start = (page - 1) * limit
        items = parsed[start : start + limit]
        return {"chat": meta, "total": total, "page": page, "pages": pages, "limit": limit, "items": items}

    def search_all(self, acct: str, q: str, limit: int = 80) -> list[dict]:
        q_low = (q or "").strip().lower()
        if not q_low:
            return []
        hits: list[dict] = []
        for c in self.list_chats(acct):
            if len(hits) >= limit:
                break
            rows = self._raw_chat_rows(acct, c["chat_hash"])
            for r in reversed(rows):
                if q_low not in (r["raw"] or "").lower():
                    continue
                msg = self.parse_message(acct, c["chat_hash"], bool(c["is_group"]), r)
                if q_low not in (msg["text"] or "").lower() and q_low not in (msg["extra"].get("des") or "").lower():
                    continue
                hits.append({
                    "chat_hash": c["chat_hash"],
                    "chat_display": c["display"],
                    "is_group": c["is_group"],
                    **msg,
                })
                if len(hits) >= limit:
                    break
        hits.sort(key=lambda x: x["ts"], reverse=True)
        return hits

    # ------------------------------------------------------------------ exporters
    def export_chat_txt(self, acct: str, chat_hash: str) -> tuple[str, str]:
        res = self.get_messages(acct, chat_hash, page=1, limit=1000000)
        chat = res["chat"]
        lines = [f"微信聊天记录导出：{chat['display']} ({chat.get('username', '')})", f"共 {res['total']} 条消息", "=" * 50, ""]
        for m in res["items"]:
            who = "我" if m["is_me"] else (m["sender"] or chat["display"])
            if m["kind"] == "system":
                lines.append(f"[{m['time_str']}] --- {m['text']} ---")
            elif m["kind"] == "quote":
                lines.append(f"[{m['time_str']}] {who}: {m['text']}")
                lines.append(f"    ↳ 引用 {m['extra'].get('refer_name', '')}: {m['extra'].get('refer_content', '')}")
            else:
                lines.append(f"[{m['time_str']}] {who}: {m['text']}")
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", chat["display"]).strip("_") or chat_hash[:8]
        return f"{safe}.txt", "\n".join(lines) + "\n"

    def export_chat_json(self, acct: str, chat_hash: str) -> tuple[str, str]:
        res = self.get_messages(acct, chat_hash, page=1, limit=1000000)
        chat = res["chat"]
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", chat["display"]).strip("_") or chat_hash[:8]
        return f"{safe}.json", json.dumps(res, ensure_ascii=False, indent=2)

    def export_chat_bundle(self, acct: str, chat_hash: str, out_dir: Path, *, html_report: bool = True) -> dict:
        """Export one chat's decrypted images/videos/audios/files (and optionally a standalone offline index.html)."""
        res = self.get_messages(acct, chat_hash, page=1, limit=1000000)
        chat = res["chat"]
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", chat["display"]).strip("_") or chat_hash[:8]
        target = Path(out_dir).expanduser().resolve() / safe
        media_dir = target / "media"
        media_dir.mkdir(parents=True, exist_ok=True)

        copied = 0
        rows_html: list[str] = []
        for m in res["items"]:
            ex = m["extra"]
            local_media = ""
            local_thumb = ""
            rel_media = ex.get("path") or ""
            if rel_media:
                src_p = self.source.materialize(rel_media)
                if src_p and src_p.is_file():
                    ext = src_p.suffix.lower()
                    if m["kind"] == "image":
                        mime = _detect_image_mime(src_p.read_bytes()[:16])
                        ext = ".png" if "png" in mime else (".gif" if "gif" in mime else (".webp" if "webp" in mime else ".jpg"))
                    elif m["kind"] == "audio":
                        wav = self.source.audio_wav(rel_media)
                        if wav:
                            src_p, ext = wav, ".wav"
                    elif m["kind"] == "file" and ex.get("title"):
                        ext = Path(ex["title"]).suffix or ext
                    fn = f"{m['id']}_{m['kind']}{ext}"
                    shutil.copy2(src_p, media_dir / fn)
                    local_media = f"media/{fn}"
                    copied += 1
            if not html_report:
                continue
            who = "我" if m["is_me"] else (m["sender"] or chat["display"])
            side = "me" if m["is_me"] else "other"
            ts = _html.escape(m["time_str"])
            if m["kind"] == "system":
                rows_html.append(f'<div class="sys">{ts} · {_html.escape(m["text"])}</div>')
                continue
            if m["kind"] == "image" and local_media:
                body_h = f'<a href="{_html.escape(local_media)}" target="_blank"><img src="{_html.escape(local_media)}" loading="lazy"></a>'
            elif m["kind"] == "video" and local_media:
                body_h = f'<video controls preload="metadata" src="{_html.escape(local_media)}"></video>'
            elif m["kind"] == "audio" and local_media:
                if local_media.endswith(".wav"):
                    body_h = f'<audio controls src="{_html.escape(local_media)}"></audio><div class="sub">{_html.escape(m["text"])}</div>'
                else:
                    body_h = f'<a href="{_html.escape(local_media)}" download>{_html.escape(m["text"])}（下载音频）</a>'
            elif m["kind"] == "file" and local_media:
                body_h = f'<a class="file" href="{_html.escape(local_media)}" download>📎 {_html.escape(ex.get("title") or m["text"])}</a>'
            elif m["kind"] == "quote":
                body_h = (f'<div>{_html.escape(m["text"]).replace(chr(10), "<br>")}</div>'
                          f'<div class="quote">{_html.escape(ex.get("refer_name") or "")}: {_html.escape(ex.get("refer_content") or "")}</div>')
            elif m["kind"] == "link":
                u = ex.get("url") or ""
                title_h = f'<a href="{_html.escape(u)}" target="_blank">{_html.escape(m["text"])}</a>' if u else _html.escape(m["text"])
                des_h = f'<div class="sub">{_html.escape(ex.get("des") or "")}</div>' if ex.get("des") else ""
                body_h = f'<div class="link">{title_h}{des_h}</div>'
            else:
                body_h = _html.escape(m["text"]).replace("\n", "<br>")
            rows_html.append(
                f'<div class="msg {side}"><div class="meta">{_html.escape(who)} · {ts}</div><div class="bubble">{body_h}</div></div>'
            )

        out_info = {"dir": str(target), "messages": res["total"], "media_files": copied}
        if html_report:
            page_html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_html.escape(chat['display'])} · 微信聊天记录离线存档</title>
<style>
body{{margin:0;background:#111317;color:#eceef2;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}}
header{{position:sticky;top:0;background:#181b22;border-bottom:1px solid #2b303b;padding:14px 20px;display:flex;justify-content:space-between;align-items:center}}
main{{max-width:860px;margin:0 auto;padding:20px 16px 60px;display:flex;flex-direction:column;gap:14px}}
.msg{{display:flex;flex-direction:column;max-width:78%}}.msg.me{{align-self:flex-end;align-items:flex-end}}.msg.other{{align-self:flex-start}}
.meta{{font-size:11.5px;color:#8e95a3;margin-bottom:4px}}
.bubble{{background:#222630;border:1px solid #2f3542;padding:10px 13px;border-radius:12px;word-break:break-word}}
.msg.me .bubble{{background:#1e4a35;border-color:#2a6b4b}}
.bubble img{{max-width:300px;max-height:360px;border-radius:8px;display:block}}
.bubble video{{max-width:340px;max-height:420px;border-radius:8px;display:block}}
.bubble audio{{max-width:280px}}
.quote{{margin-top:6px;padding:6px 8px;border-left:3px solid #6b7280;background:rgba(0,0,0,.22);border-radius:4px;font-size:12px;color:#cbd5e1}}
.sub{{font-size:12px;color:#9ca3af;margin-top:4px}}.sys{{text-align:center;font-size:12px;color:#8e95a3;margin:6px 0}}
a{{color:#93c5fd;text-decoration:none}}a:hover{{text-decoration:underline}}
</style></head><body>
<header><strong>{_html.escape(chat['display'])}</strong><span>共 {res['total']} 条消息 · {copied} 个媒体文件</span></header>
<main>{''.join(rows_html)}</main></body></html>"""
            html_file = target / "index.html"
            html_file.write_text(page_html, encoding="utf-8")
            out_info["html"] = str(html_file)
        return out_info


# ---------------------------------------------------------------------- XML / preview helpers
def _pick_file(files: list[str], suffixes: tuple[str, ...]) -> str:
    for suf in suffixes:
        for f in files:
            if f.lower().endswith(suf):
                return f
    return files[0] if files else ""


def _xml_attr_int(xml_str: str, attr: str) -> int:
    m = re.search(rf'{attr}\s*=\s*"(\d+)"', xml_str or "")
    return int(m.group(1)) if m else 0


def _xml_attr_str(xml_str: str, attr: str) -> str:
    m = re.search(rf'{attr}\s*=\s*"([^"]+)"', xml_str or "")
    return _html.unescape(m.group(1)) if m else ""


def _strip_xml_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _parse_appmsg(xml_str: str) -> dict:
    out: dict[str, Any] = {}
    s = (xml_str or "").strip()
    idx = s.find("<msg")
    if idx >= 0:
        s = s[idx:]
    try:
        root = ET.fromstring(s)
        am = root.find("appmsg")
        if am is not None:
            out["title"] = (am.findtext("title") or "").strip()
            out["des"] = (am.findtext("des") or "").strip()
            out["url"] = (am.findtext("url") or "").strip()
            try:
                out["type"] = int((am.findtext("type") or "0").strip())
            except ValueError:
                out["type"] = 0
            att = am.find("appattach")
            if att is not None:
                try:
                    out["totallen"] = int((att.findtext("totallen") or "0").strip())
                except ValueError:
                    out["totallen"] = 0
            ref = am.find("refermsg")
            if ref is not None:
                out["refer_name"] = (ref.findtext("displayname") or "").strip()
                out["refer_content"] = _strip_xml_tags(ref.findtext("content") or "")[:300]
            return out
    except Exception:
        pass
    for tag in ("title", "des", "url"):
        m = re.search(rf"<{tag}>(.*?)</{tag}>", s, re.S)
        if m:
            out[tag] = _html.unescape(re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip()))
    m = re.search(r"<type>(\d+)</type>", s)
    if m:
        out["type"] = int(m.group(1))
    return out


def _quick_preview(mtype: int, raw: str) -> str:
    s = str(raw or "")
    if ":\n" in s and not s.startswith("<"):
        cand, rest = s.split(":\n", 1)
        if 2 <= len(cand) <= 64 and "\n" not in cand:
            s = rest
    if mtype == 1:
        return s.replace("\n", " ")[:48]
    if mtype == 3:
        return "[图片]"
    if mtype == 34:
        return "[语音]"
    if mtype in (43, 62):
        return "[视频]"
    if mtype == 47:
        return "[表情包]"
    if mtype == 49:
        info = _parse_appmsg(s)
        return (info.get("title") or "[链接/文件]")[:48]
    if mtype in (10000, 10002):
        return _strip_xml_tags(s)[:48] or "[系统消息]"
    return f"[消息 {mtype}]"
