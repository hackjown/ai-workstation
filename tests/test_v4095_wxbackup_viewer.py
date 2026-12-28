"""End-to-end tests for v4.0.95 WeChat backup local preview & extraction tool."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

import pytest

WXBACKUP_DIR = Path(__file__).resolve().parents[1] / "tools" / "wxbackup"
if str(WXBACKUP_DIR) not in sys.path:
    sys.path.insert(0, str(WXBACKUP_DIR))

import restore as _restore  # noqa: E402
import viewer as _viewer  # noqa: E402
import wechat_db as _wdb  # noqa: E402
import wxcrypto as W  # noqa: E402


# ---------------------------------------------------------------------- protobuf helper for test fixture
def _pb_str(field_no: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    tag = (field_no << 3) | 2
    out = bytearray([tag])
    n = len(raw)
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    out.extend(raw)
    return bytes(out)


def _tiny_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 1600, *([0] * 1600)))
    return buf.getvalue()


def _tiny_png_bytes() -> bytes:
    # Valid 1x1 PNG header + bytes (enough for magic detection + serving)
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _build_synthetic_wechat_docs(root: Path) -> tuple[str, str, str]:
    """Create a realistic iOS WeChat Documents/ tree and return (acct, dm_hash, grp_hash)."""
    acct = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    docs = root / "Documents"
    db_dir = docs / acct / "DB"
    db_dir.mkdir(parents=True, exist_ok=True)

    dm_user = "wxid_alice001"
    grp_user = "12345678@chatroom"
    bob_user = "wxid_bob002"
    dm_hash = hashlib.md5(dm_user.encode()).hexdigest().lower()
    grp_hash = hashlib.md5(grp_user.encode()).hexdigest().lower()

    # 1. WCDB_Contact.sqlite with protobuf remark/nickname
    c_conn = sqlite3.connect(str(db_dir / "WCDB_Contact.sqlite"))
    c_conn.execute(
        "CREATE TABLE Friend (userName TEXT PRIMARY KEY, dbContactRemark BLOB, dbContactHeadImage BLOB)"
    )
    c_conn.execute(
        "INSERT INTO Friend VALUES (?, ?, ?)",
        (dm_user, _pb_str(1, "爱丽丝昵称") + _pb_str(3, "Alice 备注"), _pb_str(2, "https://example.com/a.jpg")),
    )
    c_conn.execute(
        "INSERT INTO Friend VALUES (?, ?, ?)",
        (bob_user, _pb_str(1, "老王"), b""),
    )
    c_conn.execute(
        "INSERT INTO Friend VALUES (?, ?, ?)",
        (grp_user, _pb_str(1, "琼港双城交流群"), b""),
    )
    c_conn.commit()
    c_conn.close()

    # 2. message_1.sqlite with Chat_<md5> tables
    m_conn = sqlite3.connect(str(db_dir / "message_1.sqlite"))
    for ch in (dm_hash, grp_hash):
        m_conn.execute(
            f'CREATE TABLE "Chat_{ch}" ('
            "MesLocalID INTEGER PRIMARY KEY, MesSvrID INTEGER, CreateTime INTEGER, "
            "Message TEXT, Type INTEGER, Des INTEGER)"
        )

    base_ts = 1766800000
    quote_xml = (
        "<msg><appmsg><title>收到，明天上午十点中环见</title><type>57</type>"
        "<refermsg><displayname>Alice 备注</displayname><content>明天银行开户几点？</content></refermsg>"
        "</appmsg></msg>"
    )
    file_xml = (
        "<msg><appmsg><title>香港开户清单.pdf</title><type>6</type>"
        "<appattach><totallen>2048</totallen></appattach></appmsg></msg>"
    )
    link_xml = (
        "<msg><appmsg><title>香港汇丰预约指南</title><des>官方预约入口说明</des>"
        "<url>https://example.com/hsbc</url><type>5</type></appmsg></msg>"
    )

    m_conn.executemany(
        f'INSERT INTO "Chat_{dm_hash}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1, 1001, base_ts + 10, "明天银行开户几点？", 1, 1),
            (2, 1002, base_ts + 20, quote_xml, 49, 0),
            (3, 1003, base_ts + 30, "<msg><img length='100'/></msg>", 3, 1),
            (4, 1004, base_ts + 40, '<msg><voicemsg voicelength="3200"/></msg>', 34, 1),
            (5, 1005, base_ts + 50, '<msg><videomsg playlength="12"/></msg>', 43, 0),
            (6, 1006, base_ts + 60, file_xml, 49, 1),
            (7, 1007, base_ts + 70, link_xml, 49, 1),
            (8, 1008, base_ts + 80, "你已添加了Alice 备注，现在可以开始聊天了。", 10000, 1),
        ],
    )
    m_conn.executemany(
        f'INSERT INTO "Chat_{grp_hash}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1, 2001, base_ts + 100, f"{bob_user}:\n大家好，今天去荃湾如心酒店！", 1, 1),
            (2, 2002, base_ts + 110, "我也刚到香港西九龙", 1, 0),
        ],
    )
    m_conn.commit()
    m_conn.close()

    # 3. Media files: Image (.pic_hd + .pic_thum), Audio (.aud), Video (.mp4 + .video_thum), OpenData file
    img_dir = docs / acct / "Img" / dm_hash
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "3.pic_hd").write_bytes(_tiny_png_bytes())
    (img_dir / "3.pic_thum").write_bytes(_tiny_png_bytes())

    aud_dir = docs / acct / "Audio" / dm_hash
    aud_dir.mkdir(parents=True, exist_ok=True)
    (aud_dir / "4.aud").write_bytes(_tiny_wav_bytes())

    vid_dir = docs / acct / "Video" / dm_hash
    vid_dir.mkdir(parents=True, exist_ok=True)
    (vid_dir / "5.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"VIDEO_PAYLOAD_BYTES_" * 40)
    (vid_dir / "5.video_thum").write_bytes(_tiny_png_bytes())

    od_dir = docs / acct / "OpenData" / dm_hash / "6"
    od_dir.mkdir(parents=True, exist_ok=True)
    (od_dir / "香港开户清单.pdf").write_bytes(b"%PDF-1.4\n%synthetic pdf content\n")

    return acct, dm_hash, grp_hash


def _encrypt_docs_to_awb1(docs_parent: Path, enc_dir: Path) -> str:
    """Encrypt a synthetic Documents/ tree into an AWB1 115 backup folder and return AWB1 recovery key."""
    root_key = os.urandom(32)
    key_str = W.recovery_key(root_key)
    docs = docs_parent / "Documents"
    entries = []
    idx = 0
    for p in sorted(docs.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(docs).as_posix()
        pt = p.read_bytes()
        sha1 = hashlib.sha1(pt).hexdigest().upper()
        blob_name = f"b{idx:04d}_{sha1[:8].lower()}.awb"
        idx += 1
        bucket = enc_dir / blob_name[:2]
        bucket.mkdir(parents=True, exist_ok=True)
        with open(p, "rb") as fi, open(bucket / blob_name, "wb") as fo:
            W.encrypt_stream(fi, fo, root_key, len(pt), kind=W.KIND_FILE)
        entries.append({
            "p": rel,
            "b": blob_name,
            "s": len(pt),
            "h": sha1,
            "t": "db" if rel.endswith(".sqlite") else "media",
            "v": "2026-12-28T10:00:00Z",
            "m": int(p.stat().st_mtime),
        })

    manifest_doc = {
        "schema": 1,
        "created": "2026-12-28T10:00:00Z",
        "root": "Documents",
        "kcv": W.kcv(root_key),
        "entries": entries,
    }
    mdir = enc_dir / "manifests"
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "manifest-20261228-100000.awb").write_bytes(W.manifest_bytes(manifest_doc, root_key))
    return key_str


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read()


def _http_post_json(url: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


# ---------------------------------------------------------------------- tests
def test_encrypted_lazy_decryption_and_parsing(tmp_path: Path):
    plain_parent = tmp_path / "plain_src"
    enc_dir = tmp_path / "cloud_115"
    acct, dm_hash, grp_hash = _build_synthetic_wechat_docs(plain_parent)
    key_str = _encrypt_docs_to_awb1(plain_parent, enc_dir)

    # Wrong key must fail cleanly
    wrong_key = W.recovery_key(os.urandom(32))
    with pytest.raises((ValueError, W.WxCryptoError)):
        _wdb.BackupSource(enc_dir, recovery_key=wrong_key)

    # Correct key opens lazily
    src = _wdb.BackupSource(enc_dir, recovery_key=key_str)
    try:
        assert src.mode == "encrypted"
        reader = _wdb.WeChatReader(src)
        assert len(reader.accounts) == 1
        assert reader.accounts[0]["id"] == acct

        chats = reader.list_chats(acct)
        assert len(chats) == 2
        by_hash = {c["chat_hash"]: c for c in chats}
        assert by_hash[dm_hash]["display"] == "Alice 备注"
        assert by_hash[grp_hash]["display"] == "琼港双城交流群"
        assert by_hash[grp_hash]["is_group"] is True

        # Verify lazy decryption: DBs materialized, media blobs NOT decrypted yet!
        dec_root = src._tmp_dir / "files"
        assert (dec_root / acct / "DB" / "message_1.sqlite").is_file()
        assert not (dec_root / acct / "Video" / dm_hash / "5.mp4").exists()
        assert not (dec_root / acct / "Img" / dm_hash / "3.pic_hd").exists()

        # Verify rich message parsing
        dm_msgs = reader.get_messages(acct, dm_hash, page=0, limit=50)["items"]
        kinds = [m["kind"] for m in dm_msgs]
        assert kinds == ["text", "quote", "image", "audio", "video", "file", "link", "system"]
        assert dm_msgs[1]["extra"]["refer_name"] == "Alice 备注"
        assert dm_msgs[1]["extra"]["refer_content"] == "明天银行开户几点？"
        assert dm_msgs[2]["extra"]["path"].endswith("3.pic_hd")
        assert dm_msgs[3]["extra"]["duration_s"] == 3.2
        assert dm_msgs[4]["extra"]["duration_s"] == 12
        assert dm_msgs[5]["extra"]["title"] == "香港开户清单.pdf"

        # Group sender attribution via WCDB_Contact
        grp_msgs = reader.get_messages(acct, grp_hash, page=0, limit=50)["items"]
        assert grp_msgs[0]["sender"] == "老王"
        assert grp_msgs[0]["text"] == "大家好，今天去荃湾如心酒店！"
        assert grp_msgs[1]["is_me"] is True

        # Cross-chat search
        hits = reader.search_all(acct, "如心酒店")
        assert len(hits) == 1
        assert hits[0]["chat_hash"] == grp_hash
    finally:
        src.close()
        assert not src._tmp_dir.exists()


def test_plaintext_mode_no_key(tmp_path: Path):
    plain_parent = tmp_path / "restored"
    acct, dm_hash, _ = _build_synthetic_wechat_docs(plain_parent)

    src = _wdb.BackupSource(plain_parent)
    try:
        assert src.mode == "plain"
        reader = _wdb.WeChatReader(src)
        chats = reader.list_chats(acct)
        assert any(c["chat_hash"] == dm_hash and c["display"] == "Alice 备注" for c in chats)
    finally:
        src.close()


def test_viewer_http_server_preview_range_and_exports(tmp_path: Path):
    plain_parent = tmp_path / "plain_src"
    enc_dir = tmp_path / "cloud_115"
    acct, dm_hash, grp_hash = _build_synthetic_wechat_docs(plain_parent)
    key_str = _encrypt_docs_to_awb1(plain_parent, enc_dir)

    app = _viewer.ViewerApp()
    srv = _viewer.start_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    try:
        # 1. Index HTML loads cleanly
        st, hdrs, body = _http_get(f"{base}/")
        assert st == 200
        assert "微信备份预览与提取工具" in body.decode("utf-8")

        # 2. Open encrypted backup via POST /api/open
        st, res = _http_post_json(f"{base}/api/open", {"src": str(enc_dir), "key": key_str})
        assert st == 200 and res["ok"] is True
        assert res["mode"] == "encrypted"
        assert res["active_account"] == acct

        # 3. List chats & fetch messages with kind filter
        st, _, raw = _http_get(f"{base}/api/chats?account={acct}")
        assert st == 200
        chats = json.loads(raw)["chats"]
        assert len(chats) == 2

        st, _, raw = _http_get(f"{base}/api/messages?account={acct}&chat={dm_hash}&kind=video")
        assert st == 200
        v_items = json.loads(raw)["items"]
        assert len(v_items) == 1
        vid_path = v_items[0]["extra"]["path"]

        # 4. Stream video with HTTP Range (206 Partial Content)
        q_vid = urllib.parse.quote(vid_path)
        st, hdrs, chunk = _http_get(f"{base}/api/media?path={q_vid}", headers={"Range": "bytes=0-15"})
        assert st == 206
        assert len(chunk) == 16
        assert chunk.startswith(b"\x00\x00\x00\x18ftypmp42")
        assert hdrs.get("Accept-Ranges") == "bytes"
        assert hdrs.get("Content-Range", "").startswith("bytes 0-15/")

        # 5. Image MIME sniffing (.pic_hd -> image/png)
        img_path = f"{acct}/Img/{dm_hash}/3.pic_hd"
        st, hdrs, img_bytes = _http_get(f"{base}/api/media?path={urllib.parse.quote(img_path)}")
        assert st == 200
        assert hdrs.get("Content-Type") == "image/png"
        assert img_bytes.startswith(b"\x89PNG")

        # 6. Audio transcode endpoint (WAV passthrough via ffmpeg if available)
        aud_path = f"{acct}/Audio/{dm_hash}/4.aud"
        st, hdrs, aud_bytes = _http_get(f"{base}/api/media?path={urllib.parse.quote(aud_path)}&transcode=1")
        assert st == 200
        assert hdrs.get("Content-Type") == "audio/wav"
        assert aud_bytes.startswith(b"RIFF")

        # 7. Cross-chat search endpoint
        st, _, raw = _http_get(f"{base}/api/search?account={acct}&q={urllib.parse.quote('银行开户')}")
        assert st == 200
        assert len(json.loads(raw)["hits"]) >= 1

        # 8. Direct TXT & JSON downloads
        st, hdrs, txt_bytes = _http_get(f"{base}/api/download?account={acct}&chat={dm_hash}&format=txt")
        assert st == 200
        assert "收到，明天上午十点中环见" in txt_bytes.decode("utf-8")

        st, hdrs, js_bytes = _http_get(f"{base}/api/download?account={acct}&chat={dm_hash}&format=json")
        assert st == 200
        assert json.loads(js_bytes)["total"] == 8

        # 9. Export self-contained offline HTML bundle (HTML + media/)
        out_html = tmp_path / "export_html"
        st, exp = _http_post_json(f"{base}/api/export", {
            "mode": "html",
            "account": acct,
            "chat": dm_hash,
            "out_dir": str(out_html),
        })
        assert st == 200 and exp["ok"] is True
        assert exp["messages"] == 8
        assert exp["media_files"] == 4
        html_file = Path(exp["html"])
        assert html_file.is_file()
        html_text = html_file.read_text(encoding="utf-8")
        assert "Alice 备注" in html_text
        assert "media/3_image.png" in html_text
        assert "media/5_video.mp4" in html_text
        assert (html_file.parent / "media" / "5_video.mp4").is_file()
        assert (html_file.parent / "media" / "6_file.pdf").is_file()

        # 10. Full decrypt restore via POST /api/export (mode=restore_all)
        out_full = tmp_path / "full_restore"
        st, rep = _http_post_json(f"{base}/api/export", {
            "mode": "restore_all",
            "out_dir": str(out_full),
        })
        assert st == 200 and rep["ok"] is True
        assert rep["restored"] == rep["total"] == 8
        assert rep["missing"] == []
        assert rep["bad"] == []
        assert (out_full / "Documents" / acct / "DB" / "message_1.sqlite").is_file()
        assert (out_full / "Documents" / acct / "Video" / dm_hash / "5.mp4").is_file()
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()
