#!/usr/bin/env python3
"""v4.0.95 微信备份本地预览与还原提取工具（纯本机离线 · 127.0.0.1）。

用法：
    python3 tools/wxbackup/viewer.py
    python3 tools/wxbackup/viewer.py --src "~/Downloads/aiw 微信备份" --key-file ~/wx.key
    python3 tools/wxbackup/viewer.py --src ~/wx-restore/Documents

特点：
  1. 100% 本机离线运行（仅监听 127.0.0.1），密钥与聊天内容绝不联网。
  2. 支持直接打开 115 加密备份目录（AWB1）：启动仅解密清单和数据库，图片/视频/语音/文件在预览或导出时按需解密，无需先展开几十 GB。
  3. 同时支持直接打开已还原的明文 Documents 目录（无需密钥）。
  4. 支持会话预览、全文搜索、按类型/日期筛选、图片灯箱、视频拖拽播放（HTTP Range 206）、语音转码播放、以及一键导出离线 HTML 图文包 / TXT / JSON / 媒体文件 / 全量还原。
"""
from __future__ import annotations

import argparse
import html as _html
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import restore as _restore  # noqa: E402
import wechat_db as _wdb  # noqa: E402
import wxcrypto as W  # noqa: E402


def _has_pilk() -> bool:
    try:
        import pilk  # noqa: F401
        return True
    except Exception:
        return False


def _ascii_filename(name: str, fallback: str = "download") -> str:
    ext = Path(name or "").suffix
    ext_ascii = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:16]
    stem = Path(name or "").stem
    stem_ascii = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return (stem_ascii or fallback) + ext_ascii


class ViewerApp:
    """Thread-safe holder for the currently opened BackupSource & WeChatReader."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.source: Optional[_wdb.BackupSource] = None
        self.reader: Optional[_wdb.WeChatReader] = None
        self.active_account: str = ""
        self._last_key: str = ""
        self.restore_status: dict[str, Any] = {"running": False, "result": None, "error": ""}

    def close(self) -> None:
        with self._lock:
            if self.source is not None:
                try:
                    self.source.close()
                except Exception:
                    pass
                self.source = None
                self.reader = None
                self.active_account = ""

    def open_backup(self, src: str, key: str = "", manifest: str = "") -> dict[str, Any]:
        src_clean = (src or "").strip()
        if not src_clean:
            raise ValueError("请输入备份目录路径")
        key_use = (key or "").strip()
        with self._lock:
            if not key_use and self.source is not None and str(self.source.src) == str(Path(src_clean).expanduser().resolve()):
                key_use = self._last_key
        new_src = _wdb.BackupSource(Path(src_clean), recovery_key=key_use, manifest_name=(manifest or "").strip())
        try:
            new_reader = _wdb.WeChatReader(new_src)
        except Exception:
            new_src.close()
            raise
        if not new_reader.accounts:
            new_src.close()
            raise ValueError("该目录下未找到微信账号数据库（期望包含 <32位账号>/DB/message_*.sqlite 或 MM.sqlite）")
        with self._lock:
            old = self.source
            self.source = new_src
            self.reader = new_reader
            self.active_account = new_reader.accounts[0]["id"]
            self._last_key = key_use
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return self.state()

    def state(self) -> dict[str, Any]:
        with self._lock:
            base = {
                "opened": self.source is not None and self.reader is not None,
                "is_macos": platform.system() == "Darwin",
                "has_ffmpeg": bool(shutil.which("ffmpeg")),
                "has_pilk": _has_pilk(),
                "default_export_dir": str((Path.home() / "Desktop" / "wx-export").expanduser()),
                "restore_status": dict(self.restore_status),
            }
            if self.source is None or self.reader is None:
                return base
            base.update({
                "mode": self.source.mode,
                "src": str(self.source.src),
                "manifest_name": self.source.manifest_name,
                "manifest_created": self.source.manifest_created,
                "manifests": list(self.source.manifests),
                "accounts": list(self.reader.accounts),
                "active_account": self.active_account,
                "file_count": len(self.reader.all_paths),
            })
            return base

    def get_reader(self, account: str = "") -> tuple[_wdb.BackupSource, _wdb.WeChatReader, str]:
        with self._lock:
            if self.source is None or self.reader is None:
                raise ValueError("尚未打开任何微信备份")
            acct = (account or self.active_account or "").strip()
            valid_ids = {a["id"] for a in self.reader.accounts}
            if acct not in valid_ids:
                acct = self.reader.accounts[0]["id"]
            self.active_account = acct
            return self.source, self.reader, acct

    def full_restore(self, out_dir: str, all_versions: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.source is None:
                raise ValueError("尚未打开任何微信备份")
            if self.source.mode != "encrypted":
                raise ValueError("当前打开的是明文目录，无需再解密还原")
            if self.restore_status.get("running"):
                raise ValueError("已有全量还原任务正在进行中")
            src = self.source.src
            root_key = self.source._root_key
            manifest_name = self.source.manifest_name
            self.restore_status = {"running": True, "result": None, "error": ""}

        out_path = Path((out_dir or "").strip() or (Path.home() / "Desktop" / "wx-restore")).expanduser().resolve()
        mpath = None
        if manifest_name:
            for p in _restore.find_manifests(src):
                if p.name == manifest_name:
                    mpath = p
                    break
        try:
            assert root_key is not None
            rep = _restore.restore(src, out_path, root_key, manifest=mpath, all_versions=all_versions, log=lambda _s: None)
            rep["out_dir"] = str(out_path)
            with self._lock:
                self.restore_status = {"running": False, "result": rep, "error": ""}
            return rep
        except Exception as e:
            with self._lock:
                self.restore_status = {"running": False, "result": None, "error": str(e)}
            raise


# ---------------------------------------------------------------------- HTTP handler
def make_handler(app: ViewerApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep terminal quiet unless AIW_WXVIEW_VERBOSE=1
            if os.environ.get("AIW_WXVIEW_VERBOSE") == "1":
                super().log_message(fmt, *args)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_bytes(self, data: bytes, ctype: str, filename: str = "", status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                enc = quote(filename)
                self.send_header("Content-Disposition", f"attachment; filename=\"{_ascii_filename(filename)}\"; filename*=UTF-8''{enc}")
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, path: Path, ctype: str, *, download_name: str = "") -> None:
            size = path.stat().st_size
            range_hdr = self.headers.get("Range")
            start, end = 0, size - 1
            status = HTTPStatus.OK
            if range_hdr and size > 0:
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr.strip())
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str and e_str:
                        start, end = int(s_str), min(int(e_str), size - 1)
                    elif s_str:
                        start = int(s_str)
                    elif e_str:
                        suffix = int(e_str)
                        start = max(0, size - suffix)
                    if start > end or start >= size:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT

            length = max(0, end - start + 1) if size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if download_name:
                enc = quote(download_name)
                self.send_header("Content-Disposition", f"attachment; filename=\"{_ascii_filename(download_name)}\"; filename*=UTF-8''{enc}")
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()

            if length == 0:
                return
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            if n > 2_000_000:
                raise ValueError("请求体过大")
            raw = self.rfile.read(n)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            q1 = lambda k, d="": (qs.get(k, [d])[0] or d)

            try:
                if path == "/" or path == "/index.html":
                    self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/api/state":
                    self._send_json({"ok": True, **app.state()})
                    return
                if path == "/api/chats":
                    _, reader, acct = app.get_reader(q1("account"))
                    chats = reader.list_chats(acct, query=q1("q"))
                    self._send_json({"ok": True, "account": acct, "chats": chats})
                    return
                if path == "/api/messages":
                    _, reader, acct = app.get_reader(q1("account"))
                    chat = q1("chat").strip().lower()
                    if not chat:
                        self._send_json({"ok": False, "error": "缺少 chat 参数"}, 400)
                        return
                    res = reader.get_messages(
                        acct,
                        chat,
                        page=int(q1("page", "0") or 0),
                        limit=int(q1("limit", "80") or 80),
                        kind=q1("kind", "all"),
                        q=q1("q"),
                        from_ts=int(q1("from_ts", "0") or 0),
                        to_ts=int(q1("to_ts", "0") or 0),
                    )
                    self._send_json({"ok": True, **res})
                    return
                if path == "/api/search":
                    _, reader, acct = app.get_reader(q1("account"))
                    hits = reader.search_all(acct, q1("q"), limit=int(q1("limit", "80") or 80))
                    self._send_json({"ok": True, "account": acct, "hits": hits})
                    return
                if path == "/api/media":
                    source, _, _ = app.get_reader()
                    rel = q1("path").strip()
                    if not rel:
                        self._send_json({"ok": False, "error": "缺少 path 参数"}, 400)
                        return
                    transcode = q1("transcode") == "1"
                    download = q1("download") == "1"
                    dl_name = q1("filename")
                    if transcode:
                        wav = source.audio_wav(rel)
                        if not wav:
                            self._send_json({
                                "ok": False,
                                "need_pilk": True,
                                "error": "该条语音为微信 SILK 格式，当前环境未安装 pilk 解码库（可执行 pip install pilk 后重试，或直接下载原音频）。",
                            }, 415)
                            return
                        self._send_file(wav, "audio/wav", download_name=(dl_name or wav.name) if download else "")
                        return
                    fp = source.materialize(rel)
                    if not fp or not fp.is_file():
                        self._send_json({"ok": False, "error": "找不到该媒体文件（可能未下载完整）"}, 404)
                        return
                    ext = fp.suffix.lower()
                    ctype = _wdb.EXT_MIME.get(ext) or mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
                    if ext in (".pic", ".pic_hd", ".pic_thum", ".video_thum", ""):
                        try:
                            ctype = _wdb._detect_image_mime(fp.read_bytes()[:16], fallback=ctype)
                        except OSError:
                            pass
                    if download and not dl_name:
                        dl_name = fp.name
                    self._send_file(fp, ctype, download_name=dl_name if download else "")
                    return
                if path == "/api/download":
                    _, reader, acct = app.get_reader(q1("account"))
                    chat = q1("chat").strip().lower()
                    fmt = q1("format", "txt").lower()
                    if not chat:
                        self._send_json({"ok": False, "error": "缺少 chat 参数"}, 400)
                        return
                    if fmt == "json":
                        fn, txt = reader.export_chat_json(acct, chat)
                        self._send_bytes(txt.encode("utf-8"), "application/json; charset=utf-8", filename=fn)
                    else:
                        fn, txt = reader.export_chat_txt(acct, chat)
                        self._send_bytes(txt.encode("utf-8"), "text/plain; charset=utf-8", filename=fn)
                    return
                self._send_json({"ok": False, "error": "Not found"}, 404)
            except (ValueError, W.WxCryptoError) as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": f"内部错误：{e}"}, 500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
                if path == "/api/open":
                    st = app.open_backup(
                        src=str(body.get("src") or ""),
                        key=str(body.get("key") or ""),
                        manifest=str(body.get("manifest") or ""),
                    )
                    self._send_json({"ok": True, **st})
                    return
                if path == "/api/pick_folder":
                    if platform.system() != "Darwin":
                        self._send_json({"ok": False, "error": "仅 macOS 支持原生访达选目录，请直接粘贴路径"}, 400)
                        return
                    prompt = str(body.get("prompt") or "请选择微信备份文件夹（115 加密备份目录或已还原的 Documents 目录）")
                    r = subprocess.run(
                        ["osascript", "-e", f'POSIX path of (choose folder with prompt "{prompt.replace(chr(34), "")}")'],
                        capture_output=True, text=True, timeout=120,
                    )
                    if r.returncode != 0:
                        self._send_json({"ok": True, "cancelled": True, "path": ""})
                        return
                    self._send_json({"ok": True, "cancelled": False, "path": r.stdout.strip().rstrip("/")})
                    return
                if path == "/api/reveal":
                    if platform.system() != "Darwin":
                        self._send_json({"ok": False, "error": "仅 macOS 支持在访达中打开"}, 400)
                        return
                    target = Path(str(body.get("path") or "")).expanduser().resolve()
                    if not target.exists():
                        self._send_json({"ok": False, "error": "路径不存在"}, 404)
                        return
                    cmd = ["open", "-R", str(target)] if target.is_file() else ["open", str(target)]
                    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._send_json({"ok": True})
                    return
                if path == "/api/export":
                    mode = str(body.get("mode") or "html").strip()
                    out_dir = str(body.get("out_dir") or (Path.home() / "Desktop" / "wx-export")).strip()
                    if mode == "restore_all":
                        rep = app.full_restore(out_dir, all_versions=bool(body.get("all_versions")))
                        restored_n = rep.pop("ok", 0)
                        self._send_json({"ok": True, "mode": mode, "restored": restored_n, **rep})
                        return
                    _, reader, acct = app.get_reader(str(body.get("account") or ""))
                    chat = str(body.get("chat") or "").strip().lower()
                    if not chat:
                        self._send_json({"ok": False, "error": "请先选择要导出的聊天会话"}, 400)
                        return
                    info = reader.export_chat_bundle(
                        acct, chat, Path(out_dir), html_report=(mode == "html")
                    )
                    self._send_json({"ok": True, "mode": mode, **info})
                    return
                self._send_json({"ok": False, "error": "Not found"}, 404)
            except (ValueError, W.WxCryptoError) as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": f"内部错误：{e}"}, 500)

    return Handler


def start_server(app: ViewerApp, host: str = "127.0.0.1", port: int = 18115) -> ThreadingHTTPServer:
    handler_cls = make_handler(app)
    ports = [port] if port == 0 else list(range(port, port + 20)) + [0]
    last_err: Optional[Exception] = None
    for p in ports:
        try:
            srv = ThreadingHTTPServer((host, p), handler_cls)
            srv.daemon_threads = True
            return srv
        except OSError as e:
            last_err = e
    raise RuntimeError(f"无法启动本地端口：{last_err}")


# ---------------------------------------------------------------------- Embedded Offline Web UI
INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信备份预览与还原提取工具（本机离线）</title>
<style>
:root {
  --bg: #0f1115;
  --panel: #161920;
  --panel2: #1d212b;
  --border: #282d3a;
  --text: #eceef2;
  --muted: #8b93a5;
  --green: #07c160;
  --green-bubble: #1b5136;
  --green-border: #266f4b;
  --accent: #f0a146;
  --danger: #ef5350;
}
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text); font: 14px/1.5 -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif; overflow: hidden; }
button, input, select { font: inherit; color: inherit; }
button { cursor: pointer; border: 1px solid var(--border); background: var(--panel2); border-radius: 8px; padding: 6px 12px; transition: .15s; }
button:hover { border-color: #464e62; background: #262b38; }
button.primary { background: var(--green); color: #08150d; border-color: var(--green); font-weight: 600; }
button.primary:hover { filter: brightness(1.06); }
button.accent { background: var(--accent); color: #191208; border-color: var(--accent); font-weight: 600; }
button:disabled { opacity: .45; cursor: not-allowed; }
input, select { background: #101319; border: 1px solid var(--border); border-radius: 8px; padding: 7px 10px; outline: none; }
input:focus, select:focus { border-color: var(--green); }

.app { display: flex; flex-direction: column; height: 100vh; }
.topbar { height: 52px; flex: 0 0 52px; background: var(--panel); border-bottom: 1px solid var(--border); padding: 0 16px; display: flex; align-items: center; gap: 10px; }
.brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 15px; white-space: nowrap; }
.brand-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 10px rgba(7,193,96,.6); }
.pill { font-size: 12px; padding: 3px 9px; border-radius: 999px; background: #1f2430; border: 1px solid var(--border); color: var(--muted); white-space: nowrap; }
.pill.ok { color: #86efac; border-color: #26593c; background: rgba(7,193,96,.12); }
.spacer { flex: 1; }
.top-select { max-width: 210px; font-size: 12.5px; padding: 5px 8px; }

.main { flex: 1; min-height: 0; display: flex; }
.sidebar { width: 310px; flex: 0 0 310px; background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0; }
.side-tabs { display: flex; padding: 10px 10px 6px; gap: 6px; }
.side-tabs button { flex: 1; padding: 6px; font-size: 13px; }
.side-tabs button.active { background: #262c3b; border-color: var(--green); color: #fff; font-weight: 600; }
.side-search { padding: 4px 10px 10px; display: flex; gap: 6px; border-bottom: 1px solid var(--border); }
.side-search input { flex: 1; min-width: 0; font-size: 13px; }
.chat-list { flex: 1; overflow-y: auto; padding: 6px; }
.chat-item { display: flex; gap: 10px; padding: 10px; border-radius: 10px; cursor: pointer; align-items: center; transition: .12s; }
.chat-item:hover { background: #1e232e; }
.chat-item.active { background: #222b26; box-shadow: inset 0 0 0 1px #2b6447; }
.avatar { width: 38px; height: 38px; border-radius: 9px; flex: 0 0 38px; background: #252c3b; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 14px; color: #cbd5e1; }
.avatar.group { background: #29362f; color: #86efac; }
.chat-meta { flex: 1; min-width: 0; }
.chat-row1 { display: flex; justify-content: space-between; align-items: baseline; gap: 6px; }
.chat-name { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.chat-time { font-size: 11px; color: var(--muted); flex-shrink: 0; }
.chat-row2 { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-top: 2px; }
.chat-preview { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.chat-cnt { font-size: 11px; color: #9ca3af; background: #222735; padding: 1px 6px; border-radius: 99px; flex-shrink: 0; }

.chat-pane { flex: 1; min-width: 0; display: flex; flex-direction: column; background: var(--bg); }
.chat-header { padding: 11px 18px; background: var(--panel); border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.chat-title { font-size: 16px; font-weight: 700; }
.chat-sub { font-size: 12px; color: var(--muted); }
.export-bar { margin-left: auto; display: flex; gap: 6px; flex-wrap: wrap; }
.export-bar button { font-size: 12.5px; padding: 5px 10px; }

.filter-bar { padding: 8px 18px; background: #13161d; border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.kind-pills { display: flex; gap: 4px; flex-wrap: wrap; }
.kind-pills button { padding: 4px 9px; font-size: 12px; border-radius: 999px; background: transparent; }
.kind-pills button.active { background: var(--green); color: #07140c; border-color: var(--green); font-weight: 600; }
.filter-bar input { font-size: 12.5px; padding: 4px 8px; }
.pager { margin-left: auto; display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
.pager button { padding: 4px 8px; font-size: 12px; }

.msg-scroll { flex: 1; overflow-y: auto; padding: 18px 22px 40px; display: flex; flex-direction: column; gap: 14px; }
.msg { display: flex; flex-direction: column; max-width: 74%; }
.msg.me { align-self: flex-end; align-items: flex-end; }
.msg.other { align-self: flex-start; align-items: flex-start; }
.msg-meta { font-size: 11.5px; color: var(--muted); margin-bottom: 4px; padding: 0 2px; }
.bubble { background: var(--panel2); border: 1px solid var(--border); padding: 10px 13px; border-radius: 12px; word-break: break-word; white-space: pre-wrap; line-height: 1.55; }
.msg.me .bubble { background: var(--green-bubble); border-color: var(--green-border); }
.bubble.media-bubble { padding: 6px; background: #171b23; }
.bubble img.chat-img { max-width: 300px; max-height: 360px; border-radius: 8px; display: block; cursor: zoom-in; background: #0c0e12; }
.bubble video { max-width: 360px; max-height: 420px; border-radius: 8px; display: block; background: #000; }
.audio-box { display: flex; flex-direction: column; gap: 6px; min-width: 210px; }
.audio-row { display: flex; align-items: center; gap: 8px; }
.audio-box audio { max-width: 270px; height: 34px; }
.file-card { display: flex; align-items: center; gap: 10px; min-width: 220px; text-decoration: none; color: inherit; }
.file-icon { width: 38px; height: 38px; border-radius: 8px; background: #2a3142; display: flex; align-items: center; justify-content: center; font-size: 18px; flex-shrink: 0; }
.file-info { min-width: 0; }
.file-name { font-weight: 600; word-break: break-all; }
.file-sub { font-size: 11.5px; color: var(--muted); }
.quote-box { margin-top: 7px; padding: 6px 9px; border-left: 3px solid #64748b; background: rgba(0,0,0,.24); border-radius: 4px; font-size: 12px; color: #cbd5e1; white-space: pre-wrap; }
.link-card a { color: #93c5fd; text-decoration: none; font-weight: 600; }
.link-card a:hover { text-decoration: underline; }
.link-des { font-size: 12px; color: var(--muted); margin-top: 4px; }
.sys-msg { align-self: center; font-size: 12px; color: var(--muted); background: #161922; padding: 4px 12px; border-radius: 999px; border: 1px solid #232836; }

.empty-state { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; color: var(--muted); padding: 28px; gap: 12px; }
.empty-card { width: min(560px, 94vw); background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 22px 24px; text-align: left; }
.empty-card h2 { margin: 0 0 6px; font-size: 18px; color: var(--text); }
.empty-card p { margin: 0 0 14px; font-size: 13px; color: var(--muted); }
.field { margin-bottom: 12px; }
.field label { display: block; font-size: 12.5px; color: #cbd5e1; margin-bottom: 5px; font-weight: 600; }
.field-row { display: flex; gap: 8px; }
.field-row input { flex: 1; min-width: 0; }
.tip { font-size: 12px; color: var(--muted); background: #12151c; border: 1px solid #242936; border-radius: 8px; padding: 9px 11px; margin-top: 10px; line-height: 1.55; }
.err { color: #fca5a5; background: rgba(239,83,80,.14); border: 1px solid rgba(239,83,80,.35); padding: 8px 10px; border-radius: 8px; font-size: 12.5px; margin-top: 10px; display: none; }

.modal-mask { position: fixed; inset: 0; background: rgba(0,0,0,.68); display: none; align-items: center; justify-content: center; z-index: 50; padding: 16px; }
.modal-mask.show { display: flex; }
.lightbox-img { max-width: 92vw; max-height: 84vh; border-radius: 8px; box-shadow: 0 12px 40px rgba(0,0,0,.7); }
.lightbox-wrap { display: flex; flex-direction: column; align-items: center; gap: 10px; }

.toast { position: fixed; right: 20px; bottom: 20px; max-width: 440px; background: #1d2430; border: 1px solid #354155; border-radius: 12px; padding: 12px 15px; box-shadow: 0 10px 30px rgba(0,0,0,.45); z-index: 60; display: none; font-size: 13px; }
.toast.show { display: block; }
.toast-actions { margin-top: 8px; display: flex; gap: 8px; }
.search-hit { padding: 10px; border-radius: 9px; cursor: pointer; border-bottom: 1px solid #212633; }
.search-hit:hover { background: #1e232e; }
.search-hit-head { display: flex; justify-content: space-between; font-size: 12px; color: #86efac; margin-bottom: 3px; }
.search-hit-body { font-size: 12.5px; color: #dbe2ef; word-break: break-word; }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand"><span class="brand-dot"></span>微信备份预览与提取工具</div>
    <span class="pill" id="modePill">未加载备份</span>
    <select class="top-select" id="manifestSelect" style="display:none" title="切换历史快照清单"></select>
    <select class="top-select" id="accountSelect" style="display:none" title="切换微信账号"></select>
    <div class="spacer"></div>
    <button id="btnFullRestore" style="display:none" onclick="openExportModal('restore_all')">全量解密还原…</button>
    <button class="primary" onclick="openSetupModal()">打开 / 切换备份</button>
  </header>

  <div class="main">
    <aside class="sidebar" id="sidebar" style="display:none">
      <div class="side-tabs">
        <button id="tabChats" class="active" onclick="switchSideTab('chats')">会话列表</button>
        <button id="tabSearch" onclick="switchSideTab('search')">全局搜索</button>
      </div>
      <div class="side-search">
        <input id="sideQuery" placeholder="筛选联系人 / 群聊…" onkeydown="if(event.key==='Enter')runSideQuery()">
        <button id="sideSearchBtn" style="display:none" onclick="runSideQuery()">搜</button>
      </div>
      <div class="chat-list" id="chatList"></div>
    </aside>

    <section class="chat-pane" id="chatPane">
      <div class="empty-state" id="welcomePane">
        <div class="empty-card">
          <h2>打开微信备份（100% 本机离线）</h2>
          <p>直接预览从 115 网盘下载的加密备份，或已经还原好的明文 Documents 文件夹。图片、视频、语音和文件按需解密，无需先把几十 GB 全部展开。</p>
          <div id="welcomeFormMount"></div>
        </div>
      </div>

      <div id="activeChatView" style="display:none;flex:1;min-height:0;flex-direction:column;">
        <div class="chat-header">
          <div>
            <div class="chat-title" id="chatTitle">-</div>
            <div class="chat-sub" id="chatSub">-</div>
          </div>
          <div class="export-bar">
            <button class="accent" onclick="openExportModal('html')">导出离线图文包 (HTML+媒体)</button>
            <button onclick="downloadChat('txt')">下载 TXT</button>
            <button onclick="downloadChat('json')">下载 JSON</button>
            <button onclick="openExportModal('media')">仅提取媒体</button>
          </div>
        </div>

        <div class="filter-bar">
          <div class="kind-pills" id="kindPills">
            <button class="active" data-kind="all" onclick="setKind('all')">全部</button>
            <button data-kind="image" onclick="setKind('image')">图片</button>
            <button data-kind="video" onclick="setKind('video')">视频</button>
            <button data-kind="audio" onclick="setKind('audio')">语音</button>
            <button data-kind="file" onclick="setKind('file')">文件</button>
            <button data-kind="link" onclick="setKind('link')">链接</button>
          </div>
          <input id="inChatQ" placeholder="搜本会话内容…" style="width:155px" onkeydown="if(event.key==='Enter')loadMessages(0)">
          <input id="dateFrom" type="date" title="起始日期" onchange="loadMessages(0)">
          <span style="color:var(--muted);font-size:12px">~</span>
          <input id="dateTo" type="date" title="结束日期" onchange="loadMessages(0)">
          <button onclick="loadMessages(0)" style="padding:4px 9px;font-size:12px">筛选</button>
          <div class="pager">
            <button id="btnPrev" onclick="stepPage(-1)">上一页</button>
            <span id="pageInfo">1 / 1</span>
            <button id="btnNext" onclick="stepPage(1)">下一页</button>
            <button onclick="loadMessages(0)">最新</button>
          </div>
        </div>

        <div class="msg-scroll" id="msgScroll"></div>
      </div>
    </section>
  </div>
</div>

<!-- 打开/切换备份弹窗 -->
<div class="modal-mask" id="setupModal" onclick="if(event.target===this)closeSetupModal()">
  <div class="empty-card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
      <h2 style="margin:0">打开 / 切换微信备份</h2>
      <button onclick="closeSetupModal()" style="padding:3px 9px">✕</button>
    </div>
    <p>选择 115 下载的加密备份文件夹（含 manifests/ 与 00..ff/），或已解密还原的 Documents 目录。</p>
    <div id="modalFormMount"></div>
  </div>
</div>

<!-- 导出/全量还原弹窗 -->
<div class="modal-mask" id="exportModal" onclick="if(event.target===this)closeExportModal()">
  <div class="empty-card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
      <h2 id="exportTitle" style="margin:0">导出聊天记录</h2>
      <button onclick="closeExportModal()" style="padding:3px 9px">✕</button>
    </div>
    <p id="exportDesc"></p>
    <div class="field">
      <label>保存到本机目录</label>
      <div class="field-row">
        <input id="exportDir" placeholder="~/Desktop/wx-export">
        <button id="btnPickExport" onclick="pickFolder('exportDir','选择导出保存目录')">选择…</button>
      </div>
    </div>
    <label id="allVersionsWrap" style="display:none;align-items:center;gap:6px;font-size:12.5px;margin-bottom:12px;color:#cbd5e1">
      <input type="checkbox" id="chkAllVersions"> 同时还原所有历史数据库快照（到 _versions 目录）
    </label>
    <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
      <button onclick="closeExportModal()">取消</button>
      <button class="primary" id="btnDoExport" onclick="runExport()">开始导出</button>
    </div>
    <div class="err" id="exportErr"></div>
  </div>
</div>

<!-- 图片灯箱 -->
<div class="modal-mask" id="lightbox" onclick="if(event.target===this)closeLightbox()">
  <div class="lightbox-wrap">
    <img class="lightbox-img" id="lightboxImg" src="">
    <div style="display:flex;gap:8px">
      <a id="lightboxDl" download><button class="primary">下载原图</button></a>
      <button onclick="closeLightbox()">关闭 (ESC)</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<template id="openFormTpl">
  <div class="field">
    <label>备份目录路径</label>
    <div class="field-row">
      <input class="inp-src" placeholder="例如：~/Downloads/aiw 微信备份  或  ~/wx-restore/Documents">
      <button class="btn-pick" type="button" onclick="pickBackupFolder(this)">选择文件夹…</button>
    </div>
  </div>
  <div class="field">
    <label>恢复密钥（加密备份必填，明文目录可留空）</label>
    <div class="field-row">
      <input class="inp-key" type="password" placeholder="AWB1-XXXX-XXXX-…（在 iPhone aiw 设置 → 微信备份 → 查看恢复密钥）">
      <button type="button" onclick="toggleKeyVis(this)">显示</button>
    </div>
  </div>
  <div style="display:flex;gap:8px;align-items:center;margin-top:14px">
    <button class="primary btn-open" type="button" onclick="submitOpen(this)">打开备份</button>
    <span class="open-status" style="font-size:12.5px;color:var(--muted)"></span>
  </div>
  <div class="err open-err"></div>
  <div class="tip">
    🔒 <strong>完全离线安全</strong>：所有解密与预览均在本机 <code>127.0.0.1</code> 完成，密钥和聊天内容不会发送到任何外部服务器。<br>
    ⚡ <strong>按需解密</strong>：打开加密备份时只解密聊天数据库，图片 / 视频 / 语音在点击预览或导出时才实时解密。
  </div>
</template>

<script>
const S = {
  state: null,
  sideTab: 'chats',
  chats: [],
  activeChat: null,
  kind: 'all',
  page: 0,
  pages: 1,
  exportMode: 'html',
  filterTimer: null,
};

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtTime = (ts) => {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const fmtSize = (n) => {
  n = Number(n || 0);
  if (!n) return '';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n/1024).toFixed(1) + ' KB';
  return (n/1048576).toFixed(1) + ' MB';
};

async function api(url, opts) {
  const r = await fetch(url, opts);
  const data = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
  if (!r.ok || data.ok === false) throw new Error(data.error || `请求失败 (${r.status})`);
  return data;
}

function mountForms() {
  const tpl = document.getElementById('openFormTpl');
  ['welcomeFormMount', 'modalFormMount'].forEach(id => {
    const el = document.getElementById(id);
    el.innerHTML = '';
    el.appendChild(tpl.content.cloneNode(true));
  });
}

function toggleKeyVis(btn) {
  const inp = btn.parentElement.querySelector('.inp-key');
  inp.type = inp.type === 'password' ? 'text' : 'password';
  btn.textContent = inp.type === 'password' ? '显示' : '隐藏';
}

async function pickBackupFolder(btn) {
  const inp = btn.parentElement.querySelector('.inp-src');
  try {
    const res = await api('/api/pick_folder', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({prompt: '请选择微信备份目录（115 加密目录或已还原的 Documents）'}),
    });
    if (!res.cancelled && res.path) inp.value = res.path;
  } catch (e) {
    showToast(e.message);
  }
}

async function pickFolder(inputId, prompt) {
  try {
    const res = await api('/api/pick_folder', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({prompt}),
    });
    if (!res.cancelled && res.path) document.getElementById(inputId).value = res.path;
  } catch (e) {
    showToast(e.message);
  }
}

async function submitOpen(btn) {
  const box = btn.closest('.empty-card');
  const src = box.querySelector('.inp-src').value.trim();
  const key = box.querySelector('.inp-key').value.trim();
  const errEl = box.querySelector('.open-err');
  const stEl = box.querySelector('.open-status');
  errEl.style.display = 'none';
  btn.disabled = true;
  stEl.textContent = '正在读取索引并解密数据库…';
  try {
    const data = await api('/api/open', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({src, key}),
    });
    closeSetupModal();
    applyState(data);
    await loadChats();
    showToast(`已加载备份（${data.mode === 'encrypted' ? '加密按需解密' : '明文目录'}），共 ${data.file_count} 个文件`);
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = 'block';
  } finally {
    btn.disabled = false;
    stEl.textContent = '';
  }
}

function applyState(st) {
  S.state = st;
  document.querySelectorAll('.btn-pick').forEach(b => b.style.display = st.is_macos ? '' : 'none');
  document.getElementById('btnPickExport').style.display = st.is_macos ? '' : 'none';
  if (!st.opened) {
    document.getElementById('modePill').textContent = '未加载备份';
    document.getElementById('modePill').className = 'pill';
    document.getElementById('sidebar').style.display = 'none';
    document.getElementById('welcomePane').style.display = 'flex';
    document.getElementById('activeChatView').style.display = 'none';
    document.getElementById('manifestSelect').style.display = 'none';
    document.getElementById('accountSelect').style.display = 'none';
    document.getElementById('btnFullRestore').style.display = 'none';
    return;
  }
  const pill = document.getElementById('modePill');
  pill.textContent = st.mode === 'encrypted' ? `加密按需解密 · ${st.file_count} 文件` : `明文目录 · ${st.file_count} 文件`;
  pill.className = 'pill ok';
  document.getElementById('sidebar').style.display = 'flex';
  document.getElementById('btnFullRestore').style.display = st.mode === 'encrypted' ? '' : 'none';
  document.querySelectorAll('.inp-src').forEach(i => { if (!i.value) i.value = st.src || ''; });

  const msel = document.getElementById('manifestSelect');
  if (st.manifests && st.manifests.length > 1) {
    msel.style.display = '';
    msel.innerHTML = st.manifests.slice().reverse().map(m =>
      `<option value="${esc(m)}" ${m === st.manifest_name ? 'selected' : ''}>快照: ${esc(m.replace('manifest-','').replace('.awb',''))}</option>`
    ).join('');
    msel.onchange = async () => {
      try {
        showToast('正在切换历史快照…');
        const next = await api('/api/open', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({src: st.src, manifest: msel.value}),
        });
        applyState(next);
        S.activeChat = null;
        await loadChats();
        showToast('已切换快照：' + msel.value);
      } catch (e) { showToast('切换失败：' + e.message); }
    };
  } else {
    msel.style.display = 'none';
  }

  const asel = document.getElementById('accountSelect');
  if (st.accounts && st.accounts.length > 1) {
    asel.style.display = '';
    asel.innerHTML = st.accounts.map(a =>
      `<option value="${esc(a.id)}" ${a.id === st.active_account ? 'selected' : ''}>账号 ${esc(a.id.slice(0,8))}… (${a.dbs}库)</option>`
    ).join('');
    asel.onchange = async () => {
      S.state.active_account = asel.value;
      S.activeChat = null;
      await loadChats();
    };
  } else {
    asel.style.display = 'none';
  }
}

function switchSideTab(tab) {
  S.sideTab = tab;
  document.getElementById('tabChats').classList.toggle('active', tab === 'chats');
  document.getElementById('tabSearch').classList.toggle('active', tab === 'search');
  const inp = document.getElementById('sideQuery');
  document.getElementById('sideSearchBtn').style.display = tab === 'search' ? '' : 'none';
  inp.placeholder = tab === 'chats' ? '筛选联系人 / 群聊…' : '输入关键词搜索全部聊天记录，回车搜索…';
  if (tab === 'chats') loadChats();
  else document.getElementById('chatList').innerHTML = '<div style="padding:16px;color:var(--muted);font-size:12.5px">输入关键词后按回车，跨所有会话搜索历史消息。</div>';
}

document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'sideQuery' && S.sideTab === 'chats') {
    clearTimeout(S.filterTimer);
    S.filterTimer = setTimeout(loadChats, 180);
  }
});

async function runSideQuery() {
  if (S.sideTab === 'chats') return loadChats();
  const q = document.getElementById('sideQuery').value.trim();
  if (!q) return;
  const list = document.getElementById('chatList');
  list.innerHTML = '<div style="padding:16px;color:var(--muted)">正在全库搜索…</div>';
  try {
    const data = await api(`/api/search?account=${encodeURIComponent(S.state.active_account)}&q=${encodeURIComponent(q)}`);
    if (!data.hits.length) {
      list.innerHTML = '<div style="padding:16px;color:var(--muted)">没有找到匹配消息</div>';
      return;
    }
    list.innerHTML = data.hits.map(h => `
      <div class="search-hit" onclick="jumpToSearchHit('${esc(h.chat_hash)}', '${esc(q)}')">
        <div class="search-hit-head">
          <span>${esc(h.chat_display)}</span>
          <span style="color:var(--muted)">${esc(h.time_str.slice(0,16))}</span>
        </div>
        <div class="search-hit-body">${esc((h.sender ? h.sender + ': ' : '') + h.text).slice(0, 120)}</div>
      </div>
    `).join('');
  } catch (e) {
    list.innerHTML = `<div style="padding:16px;color:#fca5a5">${esc(e.message)}</div>`;
  }
}

async function jumpToSearchHit(chatHash, q) {
  const c = S.chats.find(x => x.chat_hash === chatHash) || {chat_hash: chatHash, display: chatHash.slice(0,8), count: 0, is_group: false};
  document.getElementById('inChatQ').value = q;
  await selectChat(c, true);
}

async function loadChats() {
  if (!S.state || !S.state.opened) return;
  const q = S.sideTab === 'chats' ? document.getElementById('sideQuery').value.trim() : '';
  const data = await api(`/api/chats?account=${encodeURIComponent(S.state.active_account)}&q=${encodeURIComponent(q)}`);
  S.chats = data.chats || [];
  const list = document.getElementById('chatList');
  if (!S.chats.length) {
    list.innerHTML = '<div style="padding:18px;color:var(--muted);font-size:13px">未找到匹配的聊天会话</div>';
    return;
  }
  list.innerHTML = S.chats.map(c => {
    const active = S.activeChat && S.activeChat.chat_hash === c.chat_hash ? 'active' : '';
    const ini = (c.display || '?').slice(0, 2);
    return `<div class="chat-item ${active}" onclick='selectChatByHash("${esc(c.chat_hash)}")'>
      <div class="avatar ${c.is_group ? 'group' : ''}">${c.is_group ? '群' : esc(ini)}</div>
      <div class="chat-meta">
        <div class="chat-row1">
          <span class="chat-name">${esc(c.display)}</span>
          <span class="chat-time">${esc(fmtTime(c.last_ts).slice(5))}</span>
        </div>
        <div class="chat-row2">
          <span class="chat-preview">${esc(c.last_preview || '')}</span>
          <span class="chat-cnt">${c.count}</span>
        </div>
      </div>
    </div>`;
  }).join('');
  if (!S.activeChat && S.chats.length) {
    selectChat(S.chats[0], false);
  }
}

function selectChatByHash(h) {
  const c = S.chats.find(x => x.chat_hash === h);
  if (c) selectChat(c, false);
}

async function selectChat(chat, keepQuery) {
  S.activeChat = chat;
  if (!keepQuery) {
    document.getElementById('inChatQ').value = '';
    document.getElementById('dateFrom').value = '';
    document.getElementById('dateTo').value = '';
    setKind('all', true);
  }
  document.getElementById('welcomePane').style.display = 'none';
  const view = document.getElementById('activeChatView');
  view.style.display = 'flex';
  document.getElementById('chatTitle').textContent = chat.display + (chat.is_group ? '（群聊）' : '');
  document.getElementById('chatSub').textContent = `${chat.username || chat.chat_hash} · 共 ${chat.count} 条消息`;
  document.querySelectorAll('.chat-item').forEach(el => {
    el.classList.toggle('active', el.getAttribute('onclick')?.includes(chat.chat_hash));
  });
  await loadMessages(0);
}

function setKind(k, silent) {
  S.kind = k;
  document.querySelectorAll('#kindPills button').forEach(b => b.classList.toggle('active', b.dataset.kind === k));
  if (!silent) loadMessages(0);
}

function stepPage(delta) {
  const target = Math.max(1, Math.min(S.pages, S.page + delta));
  if (target !== S.page) loadMessages(target);
}

async function loadMessages(page) {
  if (!S.activeChat) return;
  const q = document.getElementById('inChatQ').value.trim();
  const df = document.getElementById('dateFrom').value;
  const dt = document.getElementById('dateTo').value;
  const from_ts = df ? Math.floor(new Date(df + 'T00:00:00').getTime() / 1000) : 0;
  const to_ts = dt ? Math.floor(new Date(dt + 'T23:59:59').getTime() / 1000) : 0;
  const box = document.getElementById('msgScroll');
  box.innerHTML = '<div style="text-align:center;color:var(--muted);padding:30px">正在加载消息…</div>';
  try {
    const url = `/api/messages?account=${encodeURIComponent(S.state.active_account)}&chat=${encodeURIComponent(S.activeChat.chat_hash)}&page=${page}&limit=80&kind=${encodeURIComponent(S.kind)}&q=${encodeURIComponent(q)}&from_ts=${from_ts}&to_ts=${to_ts}`;
    const data = await api(url);
    S.page = data.page;
    S.pages = data.pages;
    document.getElementById('pageInfo').textContent = `第 ${data.page} / ${data.pages} 页（共 ${data.total} 条）`;
    document.getElementById('btnPrev').disabled = data.page <= 1;
    document.getElementById('btnNext').disabled = data.page >= data.pages;

    if (!data.items.length) {
      box.innerHTML = '<div style="text-align:center;color:var(--muted);padding:40px">当前筛选条件下没有消息</div>';
      return;
    }
    box.innerHTML = data.items.map(renderMessage).join('');
    if (page === 0) box.scrollTop = box.scrollHeight;
    else box.scrollTop = 0;
  } catch (e) {
    box.innerHTML = `<div style="text-align:center;color:#fca5a5;padding:30px">${esc(e.message)}</div>`;
  }
}

function mediaUrl(rel, extra = '') {
  return `/api/media?path=${encodeURIComponent(rel)}${extra}`;
}

function renderMessage(m) {
  if (m.kind === 'system') {
    return `<div class="sys-msg">${esc(m.time_str)} · ${esc(m.text)}</div>`;
  }
  const side = m.is_me ? 'me' : 'other';
  const who = m.is_me ? '我' : (m.sender || S.activeChat?.display || '');
  const ex = m.extra || {};
  let bubbleCls = 'bubble';
  let body = '';

  if (m.kind === 'image') {
    if (ex.path || ex.thumb) {
      bubbleCls += ' media-bubble';
      const full = mediaUrl(ex.path || ex.thumb);
      const th = mediaUrl(ex.thumb || ex.path);
      body = `<img class="chat-img" loading="lazy" src="${th}" onclick="openLightbox('${full}')" alt="图片">`;
    } else {
      body = '<span style="color:var(--muted)">[图片文件缺失或未下载]</span>';
    }
  } else if (m.kind === 'video') {
    if (ex.path) {
      bubbleCls += ' media-bubble';
      const poster = ex.thumb ? ` poster="${mediaUrl(ex.thumb)}"` : '';
      body = `<video controls preload="metadata"${poster} src="${mediaUrl(ex.path)}"></video>`;
    } else if (ex.thumb) {
      bubbleCls += ' media-bubble';
      body = `<img class="chat-img" src="${mediaUrl(ex.thumb)}" onclick="openLightbox('${mediaUrl(ex.thumb)}')"><div class="file-sub" style="padding:4px 6px">仅保留缩略图（原视频未下载）</div>`;
    } else {
      body = '<span style="color:var(--muted)">[视频文件缺失]</span>';
    }
  } else if (m.kind === 'audio') {
    if (ex.path) {
      const aid = 'aud_' + m.id;
      const dl = mediaUrl(ex.path, '&download=1');
      body = `<div class="audio-box" id="${aid}">
        <div class="audio-row">
          <button style="padding:4px 10px;font-size:12.5px" onclick="playAudio('${aid}','${esc(ex.path)}')">▶ 播放语音 ${ex.duration_s ? ex.duration_s + '″' : ''}</button>
          <a href="${dl}" download style="font-size:12px;color:#93c5fd">下载原文件</a>
        </div>
      </div>`;
    } else {
      body = esc(m.text);
    }
  } else if (m.kind === 'file') {
    const title = ex.title || m.text || '文件';
    if (ex.path) {
      const dl = mediaUrl(ex.path, `&download=1&filename=${encodeURIComponent(title)}`);
      body = `<a class="file-card" href="${dl}" download>
        <div class="file-icon">📎</div>
        <div class="file-info">
          <div class="file-name">${esc(title)}</div>
          <div class="file-sub">${esc(fmtSize(ex.size))} · 点击下载</div>
        </div>
      </a>`;
    } else {
      body = `📎 ${esc(title)} <span class="file-sub">（附件未在备份中）</span>`;
    }
  } else if (m.kind === 'quote') {
    body = `<div>${esc(m.text)}</div><div class="quote-box">${esc(ex.refer_name ? ex.refer_name + ': ' : '')}${esc(ex.refer_content || '')}</div>`;
  } else if (m.kind === 'link' || m.kind === 'transfer') {
    const titleH = ex.url ? `<a href="${esc(ex.url)}" target="_blank" rel="noreferrer">${esc(m.text)}</a>` : `<strong>${esc(m.text)}</strong>`;
    body = `<div class="link-card">${titleH}${ex.des ? `<div class="link-des">${esc(ex.des)}</div>` : ''}</div>`;
  } else {
    body = esc(m.text);
  }

  return `<div class="msg ${side}">
    <div class="msg-meta">${esc(who)} · ${esc(m.time_str)}</div>
    <div class="${bubbleCls}">${body}</div>
  </div>`;
}

async function playAudio(containerId, relPath) {
  const el = document.getElementById(containerId);
  const url = mediaUrl(relPath, '&transcode=1');
  el.innerHTML = '<div class="file-sub">正在转码语音…</div>';
  try {
    const r = await fetch(url);
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      const dl = mediaUrl(relPath, '&download=1');
      el.innerHTML = `<div class="file-sub" style="color:#fcd34d">${esc(j.error || '无法在线解码该语音')}</div>
        <div style="margin-top:4px"><a href="${dl}" download style="font-size:12px;color:#93c5fd">下载原始 .aud 语音文件</a></div>`;
      return;
    }
    const blob = await r.blob();
    const objUrl = URL.createObjectURL(blob);
    el.innerHTML = `<audio controls autoplay src="${objUrl}"></audio>`;
  } catch (e) {
    el.innerHTML = `<div class="file-sub" style="color:#fca5a5">${esc(e.message)}</div>`;
  }
}

function downloadChat(fmt) {
  if (!S.activeChat) return;
  window.location.href = `/api/download?account=${encodeURIComponent(S.state.active_account)}&chat=${encodeURIComponent(S.activeChat.chat_hash)}&format=${fmt}`;
}

function openSetupModal() { document.getElementById('setupModal').classList.add('show'); }
function closeSetupModal() { document.getElementById('setupModal').classList.remove('show'); }

function openExportModal(mode) {
  S.exportMode = mode;
  document.getElementById('exportErr').style.display = 'none';
  const dirInp = document.getElementById('exportDir');
  const title = document.getElementById('exportTitle');
  const desc = document.getElementById('exportDesc');
  const verWrap = document.getElementById('allVersionsWrap');
  verWrap.style.display = mode === 'restore_all' ? 'flex' : 'none';

  if (mode === 'html') {
    title.textContent = `导出离线图文包 · ${S.activeChat?.display || ''}`;
    desc.textContent = '把当前会话的全部文字、图片、视频、语音（自动转 WAV）和文件打包成一个离线文件夹，双击 index.html 即可永久浏览，不依赖任何工具。';
    dirInp.value = S.state?.default_export_dir || '~/Desktop/wx-export';
  } else if (mode === 'media') {
    title.textContent = `提取媒体文件 · ${S.activeChat?.display || ''}`;
    desc.textContent = '仅解密并提取当前会话中的所有图片、视频、语音和附件文件到本机目录。';
    dirInp.value = S.state?.default_export_dir || '~/Desktop/wx-export';
  } else {
    title.textContent = '全量解密还原到本机目录';
    desc.textContent = '调用 restore 引擎将整份 115 加密备份完整解密并核对 SHA1，还原为微信原始 Documents/ 目录结构（文件较多时可能需要几分钟）。';
    dirInp.value = (S.state?.default_export_dir || '~/Desktop/wx-export').replace(/wx-export$/, 'wx-restore');
  }
  document.getElementById('exportModal').classList.add('show');
}
function closeExportModal() { document.getElementById('exportModal').classList.remove('show'); }

async function runExport() {
  const btn = document.getElementById('btnDoExport');
  const errEl = document.getElementById('exportErr');
  errEl.style.display = 'none';
  btn.disabled = true;
  btn.textContent = '正在解密导出…';
  try {
    const payload = {
      mode: S.exportMode,
      out_dir: document.getElementById('exportDir').value.trim(),
      account: S.state?.active_account || '',
      chat: S.activeChat?.chat_hash || '',
      all_versions: document.getElementById('chkAllVersions').checked,
    };
    const res = await api('/api/export', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    closeExportModal();
    if (res.mode === 'restore_all') {
      const mb = ((res.bytes || 0) / 1048576).toFixed(1);
      showToast(`全量还原完成：${res.restored ?? 0}/${res.total} 个文件（${mb} MB）`, res.out_dir);
    } else if (res.mode === 'html') {
      showToast(`离线图文包已导出：${res.messages} 条消息，${res.media_files} 个媒体文件`, res.html || res.dir);
    } else {
      showToast(`媒体文件已提取：共 ${res.media_files} 个文件`, res.dir);
    }
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = 'block';
  } finally {
    btn.disabled = false;
    btn.textContent = '开始导出';
  }
}

function openLightbox(url) {
  document.getElementById('lightboxImg').src = url;
  document.getElementById('lightboxDl').href = url + (url.includes('?') ? '&download=1' : '?download=1');
  document.getElementById('lightbox').classList.add('show');
}
function closeLightbox() { document.getElementById('lightbox').classList.remove('show'); }
document.addEventListener('keydown', e => { if (e.key === 'Escape') { closeLightbox(); closeSetupModal(); closeExportModal(); } });

let toastTimer = null;
function showToast(msg, revealPath = '') {
  const el = document.getElementById('toast');
  const revBtn = (revealPath && S.state?.is_macos)
    ? `<div class="toast-actions"><button class="primary" onclick="revealPath('${esc(revealPath)}')">在访达中打开</button><button onclick="document.getElementById('toast').classList.remove('show')">关闭</button></div>`
    : '';
  el.innerHTML = `<div>${esc(msg)}</div>${revealPath ? `<div style="font-size:11.5px;color:var(--muted);margin-top:4px;word-break:break-all">${esc(revealPath)}</div>` : ''}${revBtn}`;
  el.classList.add('show');
  clearTimeout(toastTimer);
  if (!revealPath) toastTimer = setTimeout(() => el.classList.remove('show'), 5000);
}

async function revealPath(p) {
  try {
    await api('/api/reveal', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path: p})});
  } catch (e) {}
}

(async function init() {
  mountForms();
  try {
    const st = await api('/api/state');
    applyState(st);
    if (st.opened) await loadChats();
  } catch (e) {
    showToast('初始化失败：' + e.message);
  }
})();
</script>
</body>
</html>
"""


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="aiw 微信加密备份本地预览与提取工具（127.0.0.1 离线运行）")
    ap.add_argument("--src", help="预先打开的备份目录（115 加密目录或明文 Documents 目录）")
    ap.add_argument("--key", help="恢复密钥（AWB1-…；也可通过 --key-file 或环境变量 AIW_WXB_KEY 传入）")
    ap.add_argument("--key-file", help="存放恢复密钥的文本文件路径")
    ap.add_argument("--manifest", default="", help="指定历史清单文件名（默认最新）")
    ap.add_argument("--port", type=int, default=18115, help="本地监听端口（默认 18115，被占用自动顺延）")
    ap.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    args = ap.parse_args(argv)

    app = ViewerApp()
    if args.src:
        key = args.key or os.environ.get("AIW_WXB_KEY", "")
        if not key and args.key_file:
            key = Path(args.key_file).expanduser().read_text(encoding="utf-8").strip()
        try:
            app.open_backup(args.src, key=key, manifest=args.manifest)
        except Exception as e:
            print(f"打开备份失败：{e}", file=sys.stderr)
            return 1

    srv = start_server(app, host="127.0.0.1", port=args.port)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"微信备份本地预览工具已启动：{url}")
    print("所有解密与预览仅在本机完成，不联网。按 Ctrl+C 退出。")
    if not args.no_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在清理临时解密缓存并退出…")
    finally:
        srv.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
